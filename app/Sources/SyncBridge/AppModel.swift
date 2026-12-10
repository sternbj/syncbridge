import AppKit
import Foundation
import UserNotifications

/// Which action produced an active error, so one action succeeding never hides another's error.
enum ErrorSource: Hashable {
    case status
    case sync
    case interval
    case preview
    case conflicts
    case ruleSuggestions
    case deletions
}

/// Tracks active errors per action source and suppresses duplicate notifications while the same
/// error repeats for that source until it recovers.
struct ErrorMessageTracker {
    private var active: [ErrorSource: String] = [:]
    private var order: [ErrorSource] = []
    private var lastNotified: [ErrorSource: String] = [:]

    /// The most recently reported active error, or nil when all sources are healthy.
    var current: String? {
        order.last.flatMap { active[$0] }
    }

    /// Records a new error for `source`; returns the text to notify if it changed since the last
    /// notice for that source.
    mutating func record(_ raw: String, for source: ErrorSource) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        active[source] = trimmed
        order.removeAll { $0 == source }
        order.append(source)
        guard lastNotified[source] != trimmed else { return nil }
        lastNotified[source] = trimmed
        return trimmed
    }

    /// Clears only `source`'s active error after it succeeds, so a future recurrence notifies again.
    mutating func clear(for source: ErrorSource) {
        active.removeValue(forKey: source)
        order.removeAll { $0 == source }
        lastNotified.removeValue(forKey: source)
    }
}

/// Shared app state: engine status, open conflicts, pending deletions and the sync schedule.
@MainActor
final class AppModel: ObservableObject {
    @Published var status: EngineStatus?
    @Published var conflicts: [Conflict] = []
    @Published var deletionGroups: [DeletionGroup] = []
    @Published var isSyncing = false
    @Published var isWorking = false
    @Published var message: String?
    @Published var preview: PreviewPayload?
    @Published var isComparing = false
    /// Rules the engine suggests from the user's own decisions; shown in the Conflicts window.
    @Published var ruleSuggestions: [RuleSuggestion] = []
    /// The rule approved last in the Conflicts window, so an open Settings window takes it over.
    @Published var approvedRule: ApprovedRule?

    static let realtimeKey = "realtimeSync"
    static let realtimeDelayKey = "realtimeDelaySeconds"

    let engine = Engine()
    private var scheduleTimer: Timer?
    private var statusTimer: Timer?
    private var modelCheckTimer: Timer?
    private var checkingModels = false
    private var watcher: FolderWatcher?
    private var watchedPairs: [PairInfo] = []
    private var changedPairs: Set<String> = []
    private var realtimeTimer: Timer?
    private var lastSyncEnd = Date.distantPast
    private var wakeObserver: NSObjectProtocol?
    private var mountObserver: NSObjectProtocol?
    private let notificationDelegate = NotificationDelegate()
    private var errorTracker = ErrorMessageTracker()

    /// Records an error for `source` and posts a notification once per distinct message until it recovers.
    private func reportError(_ text: String, for source: ErrorSource) {
        if let notifyText = errorTracker.record(text, for: source) {
            post(EngineNotification(title: "SyncBridge", message: notifyText, open: nil))
        }
        message = errorTracker.current
    }

    private func clearError(for source: ErrorSource) {
        errorTracker.clear(for: source)
        message = errorTracker.current
    }

    init() {
        UNUserNotificationCenter.current().delegate = notificationDelegate
        WindowActivation.shared.start()
        AppDelegate.onReopen = { [weak self] in self?.show("settings") }
        notificationDelegate.onOpen = { [weak self] target in
            Task { @MainActor in self?.show(target) }
        }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
        Task {
            await refreshStatus()
            scheduleSyncs()
            // Opened by the user (not at login): show a window, since the menu bar icon is easy to miss.
            if !LoginItem.launchedInBackground {
                for _ in 0..<20 where windowOpener == nil {
                    try? await Task.sleep(nanoseconds: 100_000_000)
                }
                show("settings")
            }
            // First run shortly after launch, like the old login job.
            try? await Task.sleep(nanoseconds: 30 * 1_000_000_000)
            await syncNow()
        }
        statusTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { await self?.refreshStatus() }
        }
        // The model lists are downloaded once a week; looking every few hours catches a Mac that slept.
        Task { await checkModels() }
        modelCheckTimer = Timer.scheduledTimer(withTimeInterval: 6 * 3600, repeats: true) { [weak self] _ in
            Task { await self?.checkModels() }
        }
    }

    /// Tells the user when a newer version of the model they use is out; switching is their choice.
    /// An upgrade counts as told only once macOS accepted the notification.
    private func checkModels() async {
        guard !checkingModels else { return }
        checkingModels = true
        defer { checkingModels = false }
        for upgrade in await ModelCatalog.refresh()
        where upgrade.provider == AIAssistant.provider && ModelCatalog.isNew(upgrade) {
            let delivered = await deliver(EngineNotification(
                title: "Newer AI model available",
                message: "\(upgrade.newer) is out (you use \(upgrade.current)). Switch in Settings › AI.",
                open: "ai"
            ))
            if delivered { ModelCatalog.markNotified(upgrade) }
        }
    }

    var intervalMinutes: Int { max(status?.syncIntervalMinutes ?? 60, 5) }

    static let intervalChoices: [(minutes: Int, label: String)] = [
        (15, "15 minutes"), (30, "30 minutes"), (60, "Hour"), (120, "2 hours"), (240, "4 hours"),
    ]

    /// Tab the Settings window shows ("folders", "conflicts", "deletions", "exclusions", "general").
    @Published var settingsTab = UserDefaults.standard.string(forKey: "settingsTab") ?? "folders" {
        didSet { UserDefaults.standard.set(settingsTab, forKey: "settingsTab") }
    }

    /// Changes how often the scheduled sync runs (saved in the config). Waits while a suggested
    /// rule is added or Settings saves, so neither change overwrites the other.
    func setInterval(_ minutes: Int) async {
        while isWorking { try? await Task.sleep(nanoseconds: 200_000_000) }
        isWorking = true
        defer { isWorking = false }
        do {
            var config = try await engine.loadConfig()
            config["sync_interval_minutes"] = minutes
            let errors = try await engine.saveConfig(config)
            if errors.isEmpty {
                clearError(for: .interval)
            } else {
                reportError(errors.joined(separator: "\n"), for: .interval)
            }
        } catch {
            reportError(error.localizedDescription, for: .interval)
        }
        await refreshStatus()
    }

    /// The engine writes local time without a zone, e.g. "2026-11-17T04:03:48".
    private static let engineDateParser: DateFormatter = {
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.timeZone = .current
        parser.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return parser
    }()

    var lastSyncDate: Date? { status?.lastSync.flatMap(Self.engineDateParser.date(from:)) }

    var lastSyncText: String {
        guard let raw = status?.lastSync else { return "Never synced" }
        guard let date = lastSyncDate else { return "Last sync: \(raw)" }
        let relative = RelativeDateTimeFormatter()
        relative.unitsStyle = .full
        return "Last sync \(relative.localizedString(for: date, relativeTo: Date()))"
    }

    /// Checks the wall clock every minute and after wake. A repeating timer of
    /// `interval` minutes does not count time the Mac sleeps, so on a laptop that
    /// sleeps often the next sync could be many hours late.
    func scheduleSyncs() {
        scheduleTimer?.invalidate()
        scheduleTimer = Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in
            Task { await self?.syncIfDue() }
        }
        if wakeObserver == nil {
            wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
            ) { [weak self] _ in
                Task { @MainActor in
                    // Give the network and cloud apps a moment after wake.
                    try? await Task.sleep(nanoseconds: 60 * 1_000_000_000)
                    await self?.syncIfDue()
                }
            }
        }
        if mountObserver == nil {
            mountObserver = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.didMountNotification, object: nil, queue: .main
            ) { [weak self] note in
                guard let volume = note.userInfo?[NSWorkspace.volumeURLUserInfoKey] as? URL else { return }
                Task { @MainActor in await self?.driveConnected(volume) }
            }
        }
    }

    /// A USB stick or drive was plugged in: sync the pairs that use it.
    private func driveConnected(_ volume: URL) async {
        let pairs = (status?.pairs ?? [])
            .filter { ExternalDrives.contains(volume, $0.local) || ExternalDrives.contains(volume, $0.onedrive) }
            .map(\.name)
        guard !pairs.isEmpty else { return }
        // Give Spotlight and the file system a moment after mounting.
        try? await Task.sleep(nanoseconds: 5 * 1_000_000_000)
        await syncNow(pairs: pairs)
    }

    func syncIfDue() async {
        let last = max(lastSyncDate ?? .distantPast, lastSyncEnd)
        guard !isSyncing, Date().timeIntervalSince(last) >= TimeInterval(intervalMinutes * 60) else { return }
        await syncNow()
    }

    // MARK: Engine calls

    func refreshStatus() async {
        do {
            status = try await engine.decode(EngineStatus.self, ["--status", "--json"])
            clearError(for: .status)
            if status?.running == true && !isSyncing { isSyncing = true } else if status?.running == false { isSyncing = false }
            updateWatcher()
        } catch {
            reportError(error.localizedDescription, for: .status)
        }
    }

    /// Syncs all pairs, or only `pairs`; `overrides` are per-file choices from the preview.
    func syncNow(pairs: [String]? = nil, overrides: [PreviewOverride] = []) async {
        guard !isSyncing else { return }
        isSyncing = true
        defer {
            isSyncing = false
            lastSyncEnd = Date()
        }
        var arguments = ["--auto-delete"]
        if let pairs { arguments += ["--pairs"] + pairs }
        do {
            let (code, output) = overrides.isEmpty
                ? try await engine.run(arguments)
                : try await engine.withJSONFile(overrides) { path in
                    try await engine.run(arguments + ["--overrides", path])
                }
            clearError(for: .sync)
            if code == 1, String(decoding: output, as: UTF8.self).contains("already running") {
                post(EngineNotification(
                    title: "Sync didn't start",
                    message: "Another sync was running. It runs at the next scheduled time.",
                    open: nil
                ))
            }
            Engine.notifications(in: output).forEach(post)
            StarPrompt.syncSucceeded()
        } catch {
            reportError(error.localizedDescription, for: .sync)
        }
        await refreshStatus()
        if !conflicts.isEmpty { await loadConflicts() }
        await loadRuleSuggestions()
    }

    /// Plans a sync without changing anything (FreeFileSync's Compare).
    func loadPreview() async {
        isComparing = true
        defer { isComparing = false }
        do {
            preview = try await engine.decode(PreviewPayload.self, ["--preview"])
            if let error = preview?.error {
                reportError(error, for: .preview)
            } else {
                clearError(for: .preview)
            }
        } catch {
            reportError(error.localizedDescription, for: .preview)
        }
    }

    private func post(_ notification: EngineNotification) {
        Task { await deliver(notification) }
    }

    /// Hands the notification to macOS; false if it was refused.
    @discardableResult
    private func deliver(_ notification: EngineNotification) async -> Bool {
        let content = UNMutableNotificationContent()
        content.title = notification.title
        content.body = notification.message
        content.sound = .default
        content.userInfo = ["open": notification.open ?? "summary"]
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        do {
            try await UNUserNotificationCenter.current().add(request)
            return true
        } catch {
            return false
        }
    }

    // MARK: Real-time sync

    /// Watches all pair folders; a change syncs that pair after a quiet period.
    func updateWatcher() {
        let pairs = UserDefaults.standard.bool(forKey: Self.realtimeKey) ? (status?.pairs ?? []) : []
        guard pairs != watchedPairs else { return }
        watchedPairs = pairs
        watcher = FolderWatcher(paths: pairs.flatMap { [$0.local, $0.onedrive] }) { [weak self] paths in
            Task { @MainActor in self?.foldersChanged(paths) }
        }
    }

    private static func isInside(_ path: String, _ root: String) -> Bool {
        let folder = root.hasSuffix("/") ? root : root + "/"
        return path == root || path.hasPrefix(folder)
    }

    private func foldersChanged(_ paths: [String]) {
        // Ignore the echo of SyncBridge's own copies.
        guard !isSyncing, Date().timeIntervalSince(lastSyncEnd) > 10 else { return }
        for pair in watchedPairs where paths.contains(where: { Self.isInside($0, pair.local) || Self.isInside($0, pair.onedrive) }) {
            changedPairs.insert(pair.name)
        }
        guard !changedPairs.isEmpty else { return }
        let delay = UserDefaults.standard.object(forKey: Self.realtimeDelayKey) as? Int ?? 30
        realtimeTimer?.invalidate()
        realtimeTimer = Timer.scheduledTimer(withTimeInterval: TimeInterval(max(delay, 5)), repeats: false) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                let pairs = Array(self.changedPairs)
                self.changedPairs.removeAll()
                await self.syncNow(pairs: pairs)
            }
        }
    }

    func loadConflicts() async {
        do {
            conflicts = try await engine.decode([Conflict].self, ["--list-conflicts"])
            clearError(for: .conflicts)
        } catch {
            reportError(error.localizedDescription, for: .conflicts)
        }
    }

    func loadConflictTexts(_ conflict: Conflict) async throws -> ConflictTexts {
        let limit = String(AIAssistant.provider.maxCharsPerVersion)
        return try await engine.decode(
            ConflictTexts.self, ["--conflict-texts", conflict.pair, conflict.file, "--max-chars", limit]
        )
    }

    // MARK: AI help (only on request)

    /// Explanation and deletions/name conflicts: there are two versions to compare only here.
    static func aiCanExplain(_ conflict: Conflict) -> Bool {
        conflict.local != nil && conflict.onedrive != nil && !conflict.isNameConflict
    }

    /// Returns a user-facing reason when AI merge cannot run safely on `texts`, or nil when allowed.
    nonisolated static func mergeBlockReason(_ texts: ConflictTexts) -> String? {
        if !texts.mergeable || texts.localChecksum == nil || texts.onedriveChecksum == nil {
            return "This file can't be merged right now. Keep one version instead."
        }
        if texts.truncated {
            return "This file is too long to merge safely with AI. Keep one version instead."
        }
        return nil
    }

    /// The AI's view of one conflict: what each side changed and which version it would keep,
    /// with the texts it saw. Asked for by the user, not saved, and never applied without the user's choice.
    func explain(_ conflict: Conflict) async throws -> (texts: ConflictTexts, decision: AIDecision) {
        let texts = try await loadConflictTexts(conflict)
        return (texts, try await AIAssistant().explain(texts, local: conflict.local, onedrive: conflict.onedrive))
    }

    /// True when both versions still read exactly as the AI saw them.
    func isUnchanged(_ conflict: Conflict, since texts: ConflictTexts) async -> Bool {
        guard let now = try? await loadConflictTexts(conflict) else { return false }
        return now.localChecksum == texts.localChecksum && now.onedriveChecksum == texts.onedriveChecksum
            && now.localText == texts.localText && now.onedriveText == texts.onedriveText
    }

    // MARK: Rule suggestions

    func loadRuleSuggestions() async {
        do {
            ruleSuggestions = try await engine.ruleSuggestions()
            clearError(for: .ruleSuggestions)
        } catch {
            reportError(error.localizedDescription, for: .ruleSuggestions)
        }
    }

    /// Approves or rejects a suggestion; an approved rule closes matching conflicts on the next sync
    /// of its pair, which starts right away. Returns an error text, or nil.
    func answer(_ suggestion: RuleSuggestion, approve: Bool) async -> String? {
        isWorking = true
        defer { isWorking = false }
        do {
            let result = try await engine.answer(suggestion, approve: approve)
            if let error = result.error ?? result.errors?.first {
                await loadRuleSuggestions() // the list may be stale
                return error
            }
        } catch {
            return error.localizedDescription
        }
        if !approve { await loadRuleSuggestions() } // after Add Rule, the sync below reloads them
        if approve {
            approvedRule = ApprovedRule(suggestion: suggestion)
            // The status check may have seen the approval's lock as a running sync; wait it out.
            for _ in 0..<900 where isSyncing { // at most 15 minutes, like the engine's wait for the lock
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                await refreshStatus()
            }
            await syncNow(pairs: [suggestion.pair])
            await loadConflicts()
        }
        return nil
    }

    func loadDeletions() async {
        do {
            deletionGroups = try await engine.decode([DeletionGroup].self, ["--list-deletions"])
            clearError(for: .deletions)
        } catch {
            reportError(error.localizedDescription, for: .deletions)
        }
    }

    /// Applies conflict decisions in one batch; returns a short result text.
    func resolve(_ decisions: [ConflictDecision]) async -> String {
        isWorking = true
        defer { isWorking = false }
        do {
            let result = try await engine.runWithFile("--resolve-batch", payload: decisions)
            await loadConflicts()
            await refreshStatus()
            return summary(result, verb: "Resolved")
        } catch {
            return error.localizedDescription
        }
    }

    func applyDeletions(_ items: [DeletionItem], restore: Bool) async -> String {
        isWorking = true
        defer { isWorking = false }
        do {
            let result = try await engine.runWithFile(
                restore ? "--restore-deletions" : "--apply-deletions",
                payload: items,
                extra: ["--confirmed"]
            )
            await loadDeletions()
            await refreshStatus()
            return summary(result, verb: restore ? "Restored" : "Deleted")
        } catch {
            return error.localizedDescription
        }
    }

    private func summary(_ result: BatchResult, verb: String) -> String {
        if let error = result.error { return error }
        var text = "\(verb) \(result.done?.count ?? 0) file(s)."
        if let failed = result.failed, !failed.isEmpty {
            text += "\n\(failed.count) could not be processed:\n"
            text += failed.prefix(5).map(\.text).joined(separator: "\n")
        }
        if let activated = result.activated, !activated.isEmpty {
            text += "\nNow excluded: " + activated.joined(separator: ", ")
        }
        return text
    }

    // MARK: Helpers

    func open(_ path: String?) {
        guard let path else { return }
        NSWorkspace.shared.open(URL(fileURLWithPath: path))
    }

    /// Set by the menu bar icon, which is always on screen, so windows can be
    /// opened from outside SwiftUI views (e.g. a notification click).
    var windowOpener: ((String) -> Void)?

    /// Shows an app window ("conflicts", "deletions", "preview", "settings"), the suggested
    /// rules ("rules", in the Conflicts window) or the last summary.
    func show(_ target: String) {
        if target == "rules" {
            Task { await loadRuleSuggestions() }
            show("conflicts")
            return
        }
        if target == "ai" {
            settingsTab = "ai"
            show("settings")
            return
        }
        if target == "summary" {
            open(status?.summaryFile)
            return
        }
        windowOpener?(target)
        NSApp.activate(ignoringOtherApps: true)
    }
}

/// Shows notifications even while a SyncBridge window is in front, and opens
/// the matching window when one is clicked.
final class NotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    var onOpen: ((String) -> Void)?

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let target = response.notification.request.content.userInfo["open"] as? String ?? "summary"
        DispatchQueue.main.async { self.onOpen?(target) }
        completionHandler()
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }
}
