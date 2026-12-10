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
        {"id": "x", "kind": "\(kind)", "pair": "Arbeit", "roots": ["/A", "/B"], "pattern": "\(pattern)", "rule": "\(rule)",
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
        #expect(open.folderRules.first?.roots == ["/A", "/B"])
        #expect(open.pairs.first?.exclude == "Tool/logs/**")
    }

    @Test func approvingTheSameRuleAgainIsANewApproval() throws {
        let rule = try Self.suggestion(kind: "folder_rule", pattern: "Projects/**", rule: "keep_local")

        // An open Settings window reacts to a change; removing the rule there and approving it
        // again must reach it too.
        #expect(ApprovedRule(suggestion: rule) != ApprovedRule(suggestion: rule))
    }

    @Test func aLearnedRuleKeepsItsFoldersUntilItsPairIsChanged() {
        let rules: [[String: Any]] = [
            ["pattern": "Projects/**", "rule": "keep_local", "pair": "Arbeit", "roots": ["/A", "/B"]],
        ]
        var draft = ConfigDraft(raw: ["pairs": [Self.pair], "folder_rules": rules])
        #expect(draft.payload["folder_rules"] as? [NSDictionary] == rules as [NSDictionary])

        draft.folderRules[0].pair = ""

        #expect(draft.folderRules[0].roots.isEmpty)
    }

    @Test func savingSettingsKeepsAnIntervalChangedElsewhere() {
        var draft = ConfigDraft(raw: ["pairs": [Self.pair], "sync_interval_minutes": 60])

        draft.takeOverUnedited(from: ["sync_interval_minutes": 30]) // changed in the Sync menu

        #expect(draft.syncIntervalMinutes == 30)
        draft.syncIntervalMinutes = 120 // changed here: this one wins
        draft.takeOverUnedited(from: ["sync_interval_minutes": 15])
        #expect(draft.syncIntervalMinutes == 120)

        draft.markSaved() // saved with 120; a later change elsewhere is kept again
        draft.takeOverUnedited(from: ["sync_interval_minutes": 15])
        #expect(draft.syncIntervalMinutes == 15)
    }

    @Test func editsSurviveWhenSettingsChangedElsewhere() {
        var draft = ConfigDraft(raw: ["pairs": [Self.pair], "exclude_dirs": ["node_modules"], "_config_version": "v1"])
        draft.excludeDirs = "node_modules\nbuild" // edited here, not saved yet
        let elsewhere: [String: Any] = ["pairs": [Self.pair], "exclude_dirs": ["node_modules", ".cache"],
                                        "_config_version": "v2"]

        let firstSave = draft.takeOverUnedited(from: elsewhere)
        #expect(!firstSave)
        draft.keepEditsOnNewerBase(elsewhere)

        #expect(draft.excludeDirs == "node_modules\nbuild")
        let secondSave = draft.takeOverUnedited(from: elsewhere) // a second Save goes through
        #expect(secondSave)
        #expect(draft.payload["_config_version"] as? String == "v2")
    }

    @Test func aRuleForTheSameFolderButOtherFoldersOfThePairIsANewRule() throws {
        let old: [[String: Any]] = [ // learned while the pair had other folders, inactive now
            ["pattern": "Projects/**", "rule": "keep_local", "pair": "Arbeit", "roots": ["/Old", "/B"]],
        ]
        var open = ConfigDraft(raw: ["pairs": [Self.pair], "folder_rules": old])

        open.adopt(try Self.suggestion(kind: "folder_rule", pattern: "Projects/**", rule: "keep_local"))

        #expect(open.folderRules.map(\.roots) == [["/Old", "/B"], ["/A", "/B"]])
    }
}
