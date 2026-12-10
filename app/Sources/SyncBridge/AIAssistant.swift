import Foundation
import Security
#if canImport(FoundationModels)
import FoundationModels
#endif

/// Where AI help for conflicts comes from. Cloud providers use the user's own API key.
enum AIProvider: String, CaseIterable, Identifiable {
    case off, chatgpt, claudeCode, apple, local, anthropic, openai, openrouter

    var id: String { rawValue }

    var label: String {
        switch self {
        case .off: return "Off"
        case .chatgpt: return "ChatGPT (subscription)"
        case .claudeCode: return "Claude (subscription, via Claude Code)"
        case .apple: return "Apple (on this Mac)"
        case .local: return "Local model (Ollama, LM Studio)"
        case .anthropic: return "Anthropic (API key)"
        case .openai: return "OpenAI (API key)"
        case .openrouter: return "OpenRouter (API key)"
        }
    }

    /// Short name for messages.
    var name: String {
        switch self {
        case .chatgpt: return "ChatGPT"
        case .claudeCode: return "Claude"
        case .apple: return "Apple's model"
        case .local: return "Your local model"
        case .anthropic: return "Anthropic"
        case .openai: return "OpenAI"
        case .openrouter: return "OpenRouter"
        case .off: return "AI"
        }
    }

    /// Name of the service that receives the text.
    var serviceName: String {
        switch self {
        case .chatgpt, .openai: return "OpenAI"
        case .claudeCode, .anthropic: return "Anthropic"
        case .openrouter: return "OpenRouter"
        case .local: return LocalModel.serverName
        default: return "nobody"
        }
    }

    var needsKey: Bool { self == .anthropic || self == .openai || self == .openrouter }
    var isCloud: Bool { self != .off && self != .apple }

    var defaultModel: String {
        switch self {
        case .anthropic: return "claude-sonnet-5-5"
        default: return ""
        }
    }

    var modelHint: String {
        switch self {
        case .anthropic: return "e.g. claude-sonnet-5-5"
        case .openai: return "model name from your OpenAI account"
        case .openrouter: return "e.g. anthropic/… or openai/… (see openrouter.ai/models)"
        default: return ""
        }
    }

    var keyURL: String {
        switch self {
        case .anthropic: return "https://console.anthropic.com/settings/keys"
        case .openai: return "https://platform.openai.com/api-keys"
        case .openrouter: return "https://openrouter.ai/keys"
        default: return ""
        }
    }

    /// Apple's model has a small context window, so long files are cut shorter.
    /// Local models usually run with a context of a few thousand tokens.
    var maxCharsPerVersion: Int {
        switch self {
        case .apple: return 5_000
        case .local: return 6_000
        default: return 60_000
        }
    }
}

/// API keys and sign-in sessions live in the macOS Keychain, never in the config or UserDefaults.
enum KeychainStore {
    private static let service = "io.github.sternbj.syncbridge.ai"

    private static func query(_ account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    static func read(_ account: String) -> Data? {
        var lookup = query(account)
        lookup[kSecReturnData as String] = true
        lookup[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(lookup as CFDictionary, &item) == errSecSuccess else { return nil }
        return item as? Data
    }

    /// Replaces the stored value; nil removes it.
    static func write(_ data: Data?, account: String) {
        SecItemDelete(query(account) as CFDictionary)
        guard let data, !data.isEmpty else { return }
        var item = query(account)
        item[kSecValueData as String] = data
        SecItemAdd(item as CFDictionary, nil)
    }

    static func key(for provider: AIProvider) -> String? {
        read(provider.rawValue).flatMap { String(data: $0, encoding: .utf8) }
    }

    static func setKey(_ key: String, for provider: AIProvider) {
        write(Data(key.trimmingCharacters(in: .whitespacesAndNewlines).utf8), account: provider.rawValue)
    }
}

enum AIError: LocalizedError {
    case notConfigured(String)
    case failed(String)

    var errorDescription: String? {
        switch self {
        case .notConfigured(let text), .failed(let text): return text
        }
    }
}

/// What the AI would do with one conflict, shown when the user asks.
struct AIDecision: Codable, Hashable {
    /// "local", "onedrive" or "ask" (the AI is not sure).
    var keep: String
    var reason: String
    /// What only each side has, in a few words.
    var changes: String = ""
}

/// Sends prompts to the chosen provider.
struct AIAssistant {
    static let providerKey = "aiProvider"
    static let modelKeyPrefix = "aiModel."

    static var provider: AIProvider {
        AIProvider(rawValue: UserDefaults.standard.string(forKey: providerKey) ?? "") ?? .off
    }

    static func model(for provider: AIProvider) -> String {
        let saved = UserDefaults.standard.string(forKey: modelKeyPrefix + provider.rawValue) ?? ""
        return saved.isEmpty ? provider.defaultModel : saved
    }

    static var appleModelStatus: String {
        #if canImport(FoundationModels)
        if #available(macOS 26.0, *) {
            switch SystemLanguageModel.default.availability {
            case .available: return "Available"
            case .unavailable(.deviceNotEligible): return "This Mac does not support Apple Intelligence."
            case .unavailable(.appleIntelligenceNotEnabled): return "Turn on Apple Intelligence in System Settings."
            case .unavailable(.modelNotReady): return "The model is still downloading. Try again later."
            case .unavailable: return "Not available on this Mac."
            }
        }
        #endif
        return "Needs macOS 26 or later."
    }

    let provider: AIProvider

    init(provider: AIProvider = AIAssistant.provider) {
        self.provider = provider
    }

    /// quick: the answer needs little thinking (a conflict decision); faster where the provider allows it.
    func complete(system: String, prompt: String, quick: Bool = false) async throws -> String {
        switch provider {
        case .off:
            throw AIError.notConfigured("AI help is off. Choose a provider in Settings › AI.")
        case .chatgpt:
            return try await ChatGPTAccount.shared.complete(
                system: system, prompt: prompt, model: Self.model(for: provider), quick: quick
            )
        case .claudeCode:
            return try await ClaudeCode.complete(system: system, prompt: prompt, model: Self.model(for: provider))
        case .apple:
            return try await completeWithApple(system: system, prompt: prompt)
        case .anthropic, .openai, .openrouter, .local:
            return try await completeInCloud(system: system, prompt: prompt)
        }
    }

    private func completeWithApple(system: String, prompt: String) async throws -> String {
        #if canImport(FoundationModels)
        if #available(macOS 26.0, *) {
            guard case .available = SystemLanguageModel.default.availability else {
                throw AIError.notConfigured(Self.appleModelStatus)
            }
            let session = LanguageModelSession(instructions: system)
            return try await session.respond(to: prompt).content
        }
        #endif
        throw AIError.notConfigured(Self.appleModelStatus)
    }

    private func completeInCloud(system: String, prompt: String) async throws -> String {
        let key = KeychainStore.key(for: provider)
        if provider.needsKey, key == nil {
            throw AIError.notConfigured("Add your \(provider.name) API key in Settings › AI.")
        }
        let model = Self.model(for: provider)
        guard !model.isEmpty else {
            throw AIError.notConfigured("Choose a model for \(provider.name) in Settings › AI.")
        }
        var request: URLRequest
        let body: [String: Any]
        if provider == .anthropic {
            request = URLRequest(url: URL(string: "https://api.anthropic.com/v1/messages")!)
            request.setValue(key ?? "", forHTTPHeaderField: "x-api-key")
            request.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
            body = [
                "model": model, "max_tokens": 16_000, "system": system,
                "messages": [["role": "user", "content": prompt]],
            ]
        } else {
            request = URLRequest(url: try chatCompletionsURL())
            if let key { request.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
            body = [
                "model": model,
                "messages": [["role": "system", "content": system], ["role": "user", "content": prompt]],
            ]
        }
        request.httpMethod = "POST"
        request.timeoutInterval = provider == .local ? 600 : 180
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)

        let json = try await APICall.send(request, provider: provider)
        let text: String?
        if provider == .anthropic {
            text = (json?["content"] as? [[String: Any]])?
                .compactMap { $0["type"] as? String == "text" ? $0["text"] as? String : nil }
                .joined()
        } else {
            text = ((json?["choices"] as? [[String: Any]])?.first?["message"] as? [String: Any])?["content"] as? String
        }
        guard let text, !text.isEmpty else { throw AIError.failed("\(provider.name) returned no text.") }
        return text
    }

    private func chatCompletionsURL() throws -> URL {
        switch provider {
        case .openai: return URL(string: "https://api.openai.com/v1/chat/completions")!
        case .openrouter: return URL(string: "https://openrouter.ai/api/v1/chat/completions")!
        default:
            guard let base = LocalModel.baseURL else {
                throw AIError.notConfigured("Enter your local model server's address in Settings › AI.")
            }
            return base.appendingPathComponent("chat/completions")
        }
    }

    // MARK: Conflict prompts

    private func versions(_ texts: ConflictTexts) -> String {
        let limit = provider.maxCharsPerVersion
        func cut(_ text: String?) -> String {
            guard let text else { return "(this version was deleted or has no readable text)" }
            return text.count > limit ? String(text.prefix(limit)) + "\n[… shortened]" : text
        }
        let sides = texts.sides
        var info = "File: \(texts.file)\n"
        info += "The local version is from \(sides.local); the other version is from \(sides.onedrive).\n"
        if let local = texts.analysis.localInfo?.author { info += "Local version last saved by: \(local)\n" }
        if let other = texts.analysis.onedriveInfo?.author { info += "Other version last saved by: \(other)\n" }
        info += "Automatic check: \(texts.analysis.reason)\n"
        return """
        \(info)
        === LOCAL VERSION ===
        \(cut(texts.localText))
        === END LOCAL VERSION ===

        === OTHER VERSION ===
        \(cut(texts.onedriveText))
        === END OTHER VERSION ===
        """
    }

    /// What each side changed, which version the AI would keep and why. Only shown to the user.
    func explain(_ texts: ConflictTexts, local: FileVersion?, onedrive: FileVersion?) async throws -> AIDecision {
        func when(_ version: FileVersion?) -> String {
            version.map { $0.date.formatted(date: .abbreviated, time: .shortened) } ?? "deleted"
        }
        let system = """
        You help a user resolve a file sync conflict: the same file was changed in two synced \
        folders, the local one and the other one. Compare the two versions and decide which one \
        to keep. In "reason" and "changes", name each version by where it is from, as given in the \
        prompt (for example "the version from this Mac"). Answer with JSON \
        only, no code fences: {"keep": "local" | "other" | "ask", "reason": "one sentence", \
        "changes": "what only the local version has, then what only the other version has, \
        at most 80 words"}. Use "ask" when both versions have their own important changes or when \
        you are not sure. Never invent content. Answer in English.
        """
        let header = "Local version saved: \(when(local)). Other version saved: \(when(onedrive)).\n\n"
        let prompt = header + versions(texts)
        return Self.parseDecision(try await complete(system: system, prompt: prompt, quick: true))
    }

    static func parseDecision(_ answer: String) -> AIDecision {
        guard let start = answer.firstIndex(of: "{"), let end = answer.lastIndex(of: "}"), start < end,
              let data = String(answer[start...end]).data(using: .utf8),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            return AIDecision(keep: "ask", reason: "The AI gave no clear answer.", changes: answer)
        }
        // The prompt calls the second version "other"; the app's side for it is "onedrive".
        let keep = ["other": "onedrive", "local": "local"][json["keep"] as? String ?? ""] ?? "ask"
        return AIDecision(
            keep: keep,
            reason: json["reason"] as? String ?? "",
            changes: json["changes"] as? String ?? ""
        )
    }

    /// A merged file that keeps the changes of both versions. The user reviews it before it is used.
    func merge(_ texts: ConflictTexts) async throws -> String {
        let system = """
        You merge two versions of the same text file that were edited separately. Keep every change \
        from both versions. If both changed the same passage in contradicting ways, keep both variants \
        one after the other. Keep the original format, language and line endings. Output only the \
        complete merged file content, with no explanation and no code fences.
        """
        let answer = try await complete(system: system, prompt: versions(texts))
        return Self.stripCodeFence(answer)
    }

    static func stripCodeFence(_ text: String) -> String {
        var lines = text.components(separatedBy: "\n")
        guard lines.first?.hasPrefix("```") == true, lines.last?.trimmingCharacters(in: .whitespaces) == "```" else {
            return text
        }
        lines.removeFirst()
        lines.removeLast()
        return lines.joined(separator: "\n") + "\n"
    }
}
