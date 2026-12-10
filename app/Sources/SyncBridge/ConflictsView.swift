import SwiftUI

/// Per-conflict choices, approved merges and AI results collected in the Conflicts window.
struct ConflictReviewState {
    var decisions: [Conflict.ID: String] = [:]
    var mergedTexts: [Conflict.ID: (text: String, seen: SeenVersions)] = [:]
    /// The versions an AI answer or merge taken over was made for (none for choices made by hand).
    var seen: [Conflict.ID: SeenVersions] = [:]
    var aiAnswers: [Conflict.ID: String] = [:]
    /// AI answers with the conflict as it was when asked; shown only while it is unchanged.
    var aiViews: [Conflict.ID: (asked: Conflict, texts: ConflictTexts, decision: AIDecision)] = [:]

    /// Drops choices, merges, checksums and AI results for conflicts that are no longer open.
    mutating func prune(keeping open: Set<Conflict.ID>) {
        decisions = decisions.filter { open.contains($0.key) }
        seen = seen.filter { open.contains($0.key) }
        mergedTexts = mergedTexts.filter { open.contains($0.key) }
        aiAnswers = aiAnswers.filter { open.contains($0.key) }
        aiViews = aiViews.filter { open.contains($0.key) }
    }
}

/// Lists open conflicts. Decisions are collected first (one by one or for all
/// at once) and then applied in a single engine call.
struct ConflictsView: View {
    @EnvironmentObject var model: AppModel
    @State private var selection: Conflict.ID?
    @State private var review = ConflictReviewState()
    @State private var result: String?
    @State private var aiBusy: Conflict.ID?
    @State private var proposal: MergeProposal?
    @AppStorage(AppModel.realtimeKey) private var realtime = false
    @AppStorage(AIAssistant.providerKey) private var aiProvider = AIProvider.off.rawValue

    private var selected: Conflict? { model.conflicts.first { $0.id == selection } }

    var body: some View {
        VStack(spacing: 0) {
            if !model.ruleSuggestions.isEmpty {
                RuleSuggestionsPanel()
                Divider()
            }
            bulkBar
            Divider()
            HSplitView {
                list.frame(minWidth: 320, idealWidth: 380)
                detail.frame(minWidth: 380)
            }
            Divider()
            applyBar
        }
        .task {
            await model.loadConflicts()
            await model.loadRuleSuggestions()
        }
        .sheet(item: $proposal) { proposal in
            MergeReviewView(proposal: proposal) { text in
                review.mergedTexts[proposal.id] = (text, proposal.seen)
                choose(proposal.id, "merged", seen: proposal.seen)
                self.proposal = nil
            } onCancel: {
                self.proposal = nil
            }
        }
        .alert("Conflicts", isPresented: Binding(get: { result != nil }, set: { if !$0 { result = nil } })) {
            Button("OK") { result = nil }
        } message: {
            Text(result ?? "")
        }
    }

    // MARK: Bulk actions

    private var provider: AIProvider { AIProvider(rawValue: aiProvider) ?? .off }

    private var bulkBar: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("\(model.conflicts.count) open conflict(s)").font(.headline).fixedSize()
                if !realtime {
                    Button("Fewer conflicts: sync when files change") {
                        model.settingsTab = "general"
                        model.show("settings")
                    }
                    .buttonStyle(.link)
                    .help("Opens Settings › Schedule & General, where you turn on syncing when files change and choose how often to sync.")
                }
                Spacer()
            }
            HStack {
                Text("For all:").foregroundStyle(.secondary)
                Button("Keep Suggested") {
                    decideAll { $0.analysis?.confidence == "low" ? nil : $0.analysis?.keepSide }
                }
                .help("Uses the suggestion wherever it is clear (high or medium confidence). Conflicts that need a merge stay undecided.")
                Button("Keep Newer") { decideAll { $0.newer ?? defaultForDeleted($0) } }
                    .help("Keeps the version changed last. If one side was deleted, the remaining file is kept. Same-time edits stay undecided.")
                Button("Accept Deletions") { decideAll { $0.deletedSide } }
                    .disabled(!model.conflicts.contains { $0.deletedSide != nil })
                    .help("Where a file was deleted on one side and edited on the other, deletes it on the other side too. The removed file is kept as set under Deletions & Versions.")
                Button("Keep Local") { decideAll { $0.local != nil ? "local" : nil } }
                Button("Keep Cloud or Drive") { decideAll { $0.onedrive != nil ? "onedrive" : nil } }
                Button("Clear") { review.decisions.removeAll(); review.seen.removeAll() }
                    .disabled(review.decisions.isEmpty)
            }
            .fixedSize()
        }
        .padding(10)
    }

    /// For a delete-vs-edit conflict, "newer" keeps the file that still exists.
    private func defaultForDeleted(_ conflict: Conflict) -> String? {
        conflict.deletedSide.map { $0 == "local" ? "onedrive" : "local" }
    }

    private func decideAll(_ rule: (Conflict) -> String?) {
        for conflict in model.conflicts {
            if let keep = rule(conflict) { choose(conflict.id, keep) }
        }
    }

    // MARK: List and detail

    private var list: some View {
        List(model.conflicts, selection: $selection) { conflict in
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text((conflict.file as NSString).lastPathComponent).lineLimit(1)
                    Text((conflict.file as NSString).deletingLastPathComponent)
                        .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.head)
                }
                Spacer()
                if let keep = review.decisions[conflict.id] {
                    Text(conflict.keepBadge(keep))
                        .font(.caption.bold())
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(Capsule().fill(Color.accentColor.opacity(0.2)))
                }
            }
            .tag(conflict.id)
        }
    }

    @ViewBuilder private var detail: some View {
        if let conflict = selected {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text(conflict.file).font(.headline).textSelection(.enabled)
                    Text("\(conflict.pair) · \(conflict.reason)").foregroundStyle(.secondary)
                    Grid(alignment: .leading, horizontalSpacing: 16, verticalSpacing: 6) {
                        versionRow(conflict.sides.title("local"), conflict.local, isNewer: conflict.newer == "local")
                        versionRow(conflict.sides.title("onedrive"), conflict.onedrive, isNewer: conflict.newer == "onedrive")
                    }
                    if conflict.isNameConflict {
                        Text("""
                        The names look the same but are stored differently (capitalisation, or how a letter \
                        like "ä" is encoded). The version you keep also sets the name on both sides.
                        """)
                        .foregroundStyle(.secondary)
                    }
                    if let analysis = conflict.analysis { suggestionBox(conflict, analysis) }
                    HStack {
                        Button(conflict.keepTitle("local")) { decide(conflict, "local") }
                            .disabled(conflict.local == nil && conflict.onedrive == nil)
                        Button(conflict.keepTitle("onedrive")) { decide(conflict, "onedrive") }
                        if let merge = review.mergedTexts[conflict.id] {
                            Button(conflict.keepTitle("merged")) { decide(conflict, "merged", seen: merge.seen) }
                        }
                        Button("Skip") { choose(conflict.id, nil); selectNext(after: conflict) }
                    }
                    aiSection(conflict)
                    if conflict.isText, !conflict.diffPreview.isEmpty {
                        Text("Changes (\(conflict.sides.local) vs. \(conflict.sides.onedrive))").font(.subheadline.bold())
                        Text(conflict.diffPreview)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(8)
                            .background(RoundedRectangle(cornerRadius: 6).fill(Color.secondary.opacity(0.1)))
                    }
                }
                .padding()
            }
        } else {
            Text(model.conflicts.isEmpty ? "No open conflicts 🎉" : "Select a conflict")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    // MARK: Suggestion and AI help

    private func suggestionBox(_ conflict: Conflict, _ analysis: ConflictAnalysis) -> some View {
        let title: String
        switch analysis.suggestion {
        case "local", "onedrive": title = "Suggested: \(conflict.keepTitle(analysis.suggestion ?? ""))"
        case "merge": title = "Suggested: Merge — both sides have their own changes"
        default: title = "No suggestion"
        }
        let color: Color = analysis.confidence == "high" ? .green : analysis.confidence == "medium" ? .orange : .secondary
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Image(systemName: "lightbulb")
                Text(title).bold()
                if let confidence = analysis.confidence {
                    Text("\(confidence) confidence").font(.caption.bold()).foregroundStyle(color)
                }
                Spacer()
                if let side = analysis.keepSide {
                    Button("Use Suggestion") { decide(conflict, side) }
                }
            }
            Text(analysis.reason).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 8).fill(color.opacity(0.08)))
    }

    @ViewBuilder private func aiSection(_ conflict: Conflict) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("AI help").font(.subheadline.bold())
                Spacer()
                if aiBusy == conflict.id {
                    ProgressView().controlSize(.small)
                    Text("AI is reading both versions…").font(.caption).foregroundStyle(.secondary)
                }
                if provider == .off {
                    Button("Set Up AI…") {
                        model.settingsTab = "ai"
                        model.show("settings")
                    }
                } else {
                    Button("Explain") { Task { await explain(conflict) } }
                        .disabled(aiBusy != nil || !AppModel.aiCanExplain(conflict))
                        .help(AppModel.aiCanExplain(conflict)
                              ? "The AI reads both versions and says what each side changed. Nothing is changed."
                              : "Deletions and name conflicts have only one version to read.")
                    if conflict.analysis?.mergeable == true {
                        Button("Propose Merge…") { Task { await proposeMerge(conflict) } }
                            .disabled(aiBusy != nil)
                    }
                }
            }
            if provider.isCloud {
                Text("Asking sends the text of both versions of this file to \(provider.serviceName).")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if provider != .off, conflict.analysis?.mergeable != true, conflict.analysis?.suggestion == "merge" {
                Text("Word, Excel and PowerPoint files can't be merged automatically. Ask what each side changed, keep one version, then copy the other side's changes over by hand.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let answer = review.aiViews[conflict.id], answer.asked == conflict {
                let view = answer.decision
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("AI would \(view.keep == "ask" ? "leave it to you" : "choose " + conflict.keepTitle(view.keep))")
                            .bold()
                        Spacer()
                        if view.keep != "ask" {
                            Button("Use") { Task { await use(answer, for: conflict) } }
                        }
                    }
                    if !view.reason.isEmpty { Text(view.reason) }
                    if !view.changes.isEmpty {
                        Text(view.changes).font(.callout).foregroundStyle(.secondary)
                    }
                }
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 6).fill(Color.accentColor.opacity(0.08)))
            }
            if let answer = review.aiAnswers[conflict.id] {
                Text(answer)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.accentColor.opacity(0.08)))
            }
        }
    }

    private func explain(_ conflict: Conflict) async {
        aiBusy = conflict.id
        defer { aiBusy = nil }
        review.aiAnswers[conflict.id] = nil
        do {
            let (texts, decision) = try await model.explain(conflict)
            review.aiViews[conflict.id] = (conflict, texts, decision)
        } catch {
            review.aiAnswers[conflict.id] = "AI help failed: \(error.localizedDescription)"
        }
    }

    /// Takes over the AI's choice only if both versions still read as the AI saw them.
    private func use(_ answer: (asked: Conflict, texts: ConflictTexts, decision: AIDecision), for conflict: Conflict) async {
        guard await model.isUnchanged(conflict, since: answer.texts) else {
            review.aiViews[conflict.id] = nil
            review.aiAnswers[conflict.id] = "The file changed since the AI read it. Ask again."
            return
        }
        decide(conflict, answer.decision.keep, seen: SeenVersions(answer.texts))
    }

    private func proposeMerge(_ conflict: Conflict) async {
        aiBusy = conflict.id
        defer { aiBusy = nil }
        do {
            let texts = try await model.loadConflictTexts(conflict)
            if let reason = AppModel.mergeBlockReason(texts) {
                review.aiAnswers[conflict.id] = reason
                return
            }
            let merged = try await AIAssistant().merge(texts)
            proposal = MergeProposal(id: conflict.id, file: conflict.file, sides: texts.sides, seen: SeenVersions(texts),
                                     local: texts.localText ?? "", onedrive: texts.onedriveText ?? "", merged: merged)
        } catch {
            review.aiAnswers[conflict.id] = "AI merge failed: \(error.localizedDescription)"
        }
    }

    private func versionRow(_ label: String, _ version: FileVersion?, isNewer: Bool) -> some View {
        GridRow {
            Text(label).bold()
            if let version {
                Text(version.date.formatted(date: .abbreviated, time: .shortened))
                Text(ByteCountFormatter.string(fromByteCount: Int64(version.size), countStyle: .file))
                if isNewer {
                    Text("newer").font(.caption.bold()).foregroundStyle(.green)
                }
            } else {
                Text("deleted").foregroundStyle(.red)
            }
        }
    }

    /// Sets the decision for a conflict; `seen` only for an AI answer or merge, so a choice made
    /// by hand afterwards is never tied to the versions the AI saw.
    private func choose(_ id: Conflict.ID, _ keep: String?, seen versions: SeenVersions? = nil) {
        review.decisions[id] = keep
        review.seen[id] = keep == nil ? nil : versions
    }

    private func decide(_ conflict: Conflict, _ keep: String, seen versions: SeenVersions? = nil) {
        choose(conflict.id, keep, seen: versions)
        selectNext(after: conflict)
    }

    private func selectNext(after conflict: Conflict) {
        guard let index = model.conflicts.firstIndex(of: conflict),
              index + 1 < model.conflicts.count else { return }
        selection = model.conflicts[index + 1].id
    }

    // MARK: Apply

    private var applyBar: some View {
        HStack {
            Text(model.isWorking && model.isSyncing
                 ? "Waiting for the running sync to finish, then your decisions are applied…"
                 : "Overwritten versions are kept in the sync trash. Merges are only applied after you approve them.")
                .font(.caption).foregroundStyle(.secondary)
            Spacer()
            if model.isWorking { ProgressView().controlSize(.small) }
            Button("Apply \(review.decisions.count) Decision(s)") {
                let batch = model.conflicts.compactMap { conflict in
                    review.decisions[conflict.id].map { keep in
                        ConflictDecision(pair: conflict.pair, file: conflict.file, keep: keep,
                                         mergedText: keep == "merged" ? review.mergedTexts[conflict.id]?.text : nil,
                                         expected: review.seen[conflict.id])
                    }
                }
                Task {
                    result = await model.resolve(batch)
                    await model.loadRuleSuggestions()
                    // Keep state only for conflicts that are still open (e.g. after an error).
                    review.prune(keeping: Set(model.conflicts.map(\.id)))
                }
            }
            .keyboardShortcut(.defaultAction)
            .disabled(review.decisions.isEmpty || model.isWorking)
        }
        .padding(10)
    }
}

/// Rules suggested from the user's own decisions. Each is added only when the user approves it;
/// "Don't Suggest" means it is never suggested again.
struct RuleSuggestionsPanel: View {
    @EnvironmentObject var model: AppModel
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("Suggested rules", systemImage: "wand.and.stars").font(.headline)
            ForEach(model.ruleSuggestions) { suggestion in
                HStack(alignment: .top) {
                    Image(systemName: suggestion.kind == "exclude" ? "eye.slash" : "folder.badge.gearshape")
                        .foregroundStyle(.secondary)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(suggestion.title).bold()
                        Text(suggestion.detail).font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Text(suggestion.pattern).font(.system(.caption, design: .monospaced))
                            .foregroundStyle(.secondary).textSelection(.enabled)
                    }
                    Spacer()
                    Button("Don't Suggest") { answer(suggestion, approve: false) }
                        .help("This rule is not added and never suggested again.")
                    Button("Add Rule") { answer(suggestion, approve: true) }
                        .buttonStyle(.borderedProminent)
                        .help("Adds the rule to Settings › Conflicts, where you can change or remove it, and syncs now.")
                }
                .disabled(model.isWorking || model.isSyncing)
            }
            if let problem { Text(problem).font(.caption).foregroundStyle(.orange) }
        }
        .padding(10)
        .background(Color.accentColor.opacity(0.06))
    }

    private func answer(_ suggestion: RuleSuggestion, approve: Bool) {
        problem = nil
        Task { problem = await model.answer(suggestion, approve: approve) }
    }
}

/// An AI merge waiting for the user's approval.
struct MergeProposal: Identifiable {
    let id: Conflict.ID
    let file: String
    let sides: SideNames
    let seen: SeenVersions
    let local: String
    let onedrive: String
    let merged: String
}

/// Shows both versions next to the AI merge; nothing is written until "Use This Merge".
struct MergeReviewView: View {
    let proposal: MergeProposal
    let onAccept: (String) -> Void
    let onCancel: () -> Void
    @State private var merged = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Review the merge").font(.title3.bold())
            Text(proposal.file).foregroundStyle(.secondary).lineLimit(1).truncationMode(.head)
            HSplitView {
                column(proposal.sides.title("local"), text: .constant(proposal.local), editable: false)
                column(proposal.sides.title("onedrive"), text: .constant(proposal.onedrive), editable: false)
                column("Merged (you can edit it)", text: $merged, editable: true)
            }
            .frame(minHeight: 380)
            HStack {
                Text("Both old versions are kept in the sync trash when the merge is applied.")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("Cancel", action: onCancel).keyboardShortcut(.cancelAction)
                Button("Use This Merge") { onAccept(merged) }
                    .keyboardShortcut(.defaultAction)
                    .disabled(merged.isEmpty)
            }
        }
        .padding()
        .frame(minWidth: 1100, minHeight: 520)
        .onAppear { merged = proposal.merged }
    }

    @ViewBuilder private func column(_ title: String, text: Binding<String>, editable: Bool) -> some View {
        VStack(alignment: .leading) {
            Text(title).font(.subheadline.bold())
            if editable {
                TextEditor(text: text).font(.system(.caption, design: .monospaced))
            } else {
                ScrollView {
                    Text(text.wrappedValue)
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
        .frame(minWidth: 280)
    }
}
