import Foundation
import Testing
@testable import SyncBridge

/// The Settings draft keeps rules approved in the Conflicts window and their pair.
@Suite struct ConfigDraftTests {
    static let pair: [String: Any] = ["name": "Arbeit", "local": "~/A", "onedrive": "~/B"]

    @Test func aFolderRuleKeepsItsPair() {
        let rules: [[String: Any]] = [
            ["pattern": "Projects/**", "rule": "keep_local", "pair": "Arbeit"],
            ["pattern": "Clients/**", "rule": "protect"],
        ]
        let draft = ConfigDraft(raw: ["pairs": [Self.pair], "folder_rules": rules])

        let saved = draft.payload["folder_rules"] as? [[String: String]]
        #expect(saved == [
            ["pattern": "Projects/**", "rule": "keep_local", "pair": "Arbeit"],
            ["pattern": "Clients/**", "rule": "protect"],
        ])
    }

    static func suggestion(kind: String, pattern: String, rule: String = "") throws -> RuleSuggestion {
        let json = """
        {"id": "x", "kind": "\(kind)", "pair": "Arbeit", "pattern": "\(pattern)", "rule": "\(rule)",
         "title": "", "detail": "", "decisions": 10, "open_conflicts": 0}
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(RuleSuggestion.self, from: Data(json.utf8))
    }

    @Test func anOpenDraftTakesOverTheApprovedRuleOnly() throws {
        var filteredPair = Self.pair
        filteredPair["filter"] = ["exclude": ["Old/**"]]
        var open = ConfigDraft(raw: [
            "pairs": [filteredPair],
            "folder_rules": [["pattern": "Clients/**", "rule": "protect"]],
        ])
        open.syncIntervalMinutes = 15 // unsaved edits, removals too
        open.folderRules.removeAll()
        open.pairs[0].exclude = ""

        let rule = try Self.suggestion(kind: "folder_rule", pattern: "Projects/**", rule: "keep_local")
        let exclusion = try Self.suggestion(kind: "exclude", pattern: "Tool/logs/**")
        for approved in [rule, exclusion, rule, exclusion] { open.adopt(approved) } // twice adds nothing more

        #expect(open.syncIntervalMinutes == 15)
        #expect(open.folderRules.map(\.pattern) == ["Projects/**"])
        #expect(open.folderRules.first?.pair == "Arbeit")
        #expect(open.pairs.first?.exclude == "Tool/logs/**")
    }

    @Test func approvingTheSameRuleAgainIsANewApproval() throws {
        let rule = try Self.suggestion(kind: "folder_rule", pattern: "Projects/**", rule: "keep_local")

        // An open Settings window reacts to a change; removing the rule there and approving it
        // again must reach it too.
        #expect(ApprovedRule(suggestion: rule) != ApprovedRule(suggestion: rule))
    }
}
