import Foundation
import Testing
@testable import SyncBridge

/// Covers review fixes: preview override binding, conflict review state pruning,
/// mergeability checks, config version handling, and deduplicated error reporting.
@Suite struct ReviewFixesTests {
    @Test func previewOverridesCarryRootsAndExpectedChecksums() throws {
        let json = """
        {
          "actions": [
            {
              "pair": "Work",
              "file": "doc.txt",
              "action": "copy_onedrive_to_local",
              "roots": ["/a", "/b", "uuid1", "uuid2"],
              "expected": {"local": "h1", "onedrive": "h2"}
            }
          ],
          "conflicts": [
            {
              "pair": "Work",
              "file": "both.txt",
              "reason": "Modified in both locations",
              "roots": ["/a", "/b", "uuid1", "uuid2"],
              "expected": {"local": "h3", "onedrive": "h4"}
            }
          ],
          "skipped_pairs": []
        }
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let preview = try decoder.decode(PreviewPayload.self, from: Data(json.utf8))

        let overrides = PreviewView.makeOverrides(
            from: preview,
            choices: [
                "Work|doc.txt": "copy_local_to_onedrive",
                "Work|both.txt": "skip",
            ]
        )
        let byFile = Dictionary(uniqueKeysWithValues: overrides.map { ($0.file, $0) })
        #expect(byFile["doc.txt"]?.roots == ["/a", "/b", "uuid1", "uuid2"])
        #expect(byFile["doc.txt"]?.expected == SeenVersions(local: "h1", onedrive: "h2"))
        #expect(byFile["both.txt"]?.roots == ["/a", "/b", "uuid1", "uuid2"])
        #expect(byFile["both.txt"]?.expected == SeenVersions(local: "h3", onedrive: "h4"))
    }

    @Test func pruningConflictReviewStateDropsResolvedMergesAndSeenVersions() {
        var state = ConflictReviewState()
        let oldSeen = SeenVersions(local: "a", onedrive: "b")
        let keptSeen = SeenVersions(local: "c", onedrive: "d")
        state.decisions["Work|resolved.txt"] = "merged"
        state.seen["Work|resolved.txt"] = oldSeen
        state.mergedTexts["Work|resolved.txt"] = ("old merge", oldSeen)
        state.aiAnswers["Work|resolved.txt"] = "old answer"

        state.decisions["Work|still-open.txt"] = "local"
        state.seen["Work|still-open.txt"] = keptSeen
        state.mergedTexts["Work|still-open.txt"] = ("kept merge", keptSeen)

        state.prune(keeping: ["Work|still-open.txt"])

        #expect(state.decisions["Work|resolved.txt"] == nil)
        #expect(state.seen["Work|resolved.txt"] == nil)
        #expect(state.mergedTexts["Work|resolved.txt"] == nil)
        #expect(state.aiAnswers["Work|resolved.txt"] == nil)

        #expect(state.decisions["Work|still-open.txt"] == "local")
        #expect(state.seen["Work|still-open.txt"] == keptSeen)
        #expect(state.mergedTexts["Work|still-open.txt"]?.text == "kept merge")
    }

    @Test func mergeIsBlockedWhenTextsAreNotMergeableOrMissingChecksums() throws {
        let json = """
        {
          "pair": "Work",
          "file": "a.txt",
          "local_text": null,
          "onedrive_text": null,
          "truncated": false,
          "local_checksum": null,
          "onedrive_checksum": null,
          "mergeable": false,
          "analysis": {"suggestion": null, "confidence": null, "reason": "", "mergeable": false}
        }
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let unreadable = try decoder.decode(ConflictTexts.self, from: Data(json.utf8))
        #expect(AppModel.mergeBlockReason(unreadable) != nil)

        let mergeableJSON = """
        {
          "pair": "Work",
          "file": "a.txt",
          "local_text": "hello",
          "onedrive_text": "world",
          "truncated": false,
          "local_checksum": "h1",
          "onedrive_checksum": "h2",
          "mergeable": true,
          "analysis": {"suggestion": "merge", "confidence": "medium", "reason": "", "mergeable": true}
        }
        """
        let mergeable = try decoder.decode(ConflictTexts.self, from: Data(mergeableJSON.utf8))
        #expect(AppModel.mergeBlockReason(mergeable) == nil)
    }

    @Test func configDraftAdvancesVersionAfterAdoptedRuleAndIntervalChangeAndClearsOptionalKeys() throws {
        let pair: [String: Any] = ["name": "Work", "local": "~/A", "onedrive": "~/B"]
        var draft = ConfigDraft(raw: [
            "pairs": [pair],
            "sync_interval_minutes": 60,
            "trash_dir": "/tmp/versions",
            "run_after_sync": "echo done",
            "_config_version": "v1",
        ])

        // 1. Only sync_interval_minutes changed in the menu bar -> safe to advance _config_version.
        let okInterval = draft.takeOverUnedited(from: [
            "pairs": [pair],
            "sync_interval_minutes": 30,
            "trash_dir": "/tmp/versions",
            "run_after_sync": "echo done",
            "_config_version": "v2",
        ])
        #expect(okInterval)
        #expect(draft.syncIntervalMinutes == 30)
        #expect(draft.payload["_config_version"] as? String == "v2")

        // 2. A folder rule AND an exclusion rule are approved while Settings is open,
        //    then the menu bar also changes the interval -> Save must still advance _config_version.
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let folderRule = try decoder.decode(RuleSuggestion.self, from: Data("""
            {"id":"r1","kind":"folder_rule","pair":"Work","roots":["/A","/B"],
             "pattern":"Projects/**","rule":"keep_local","title":"","detail":"","decisions":10,"open_conflicts":0}
            """.utf8))
        let excludeRule = try decoder.decode(RuleSuggestion.self, from: Data("""
            {"id":"r2","kind":"exclude","pair":"Work","roots":["/A","/B"],
             "pattern":"Logs/**","rule":"","title":"","detail":"","decisions":2,"open_conflicts":0}
            """.utf8))
        draft.adopt(folderRule)
        draft.adopt(excludeRule)

        var updatedPair = pair
        updatedPair["filter"] = ["exclude": ["Logs/**"]]
        let afterApproveAndInterval: [String: Any] = [
            "pairs": [updatedPair],
            "folder_rules": [["pattern": "Projects/**", "rule": "keep_local", "pair": "Work", "roots": ["/A", "/B"]]],
            "sync_interval_minutes": 15,
            "trash_dir": "/tmp/versions",
            "run_after_sync": "echo done",
            "_config_version": "v3",
        ]
        let okApproved = draft.takeOverUnedited(from: afterApproveAndInterval)
        #expect(okApproved)
        #expect(draft.syncIntervalMinutes == 15)
        #expect(draft.payload["_config_version"] as? String == "v3")

        // 3. Clearing optional keys emits NSNull so --set-config removes them; markSaved strips NSNull.
        draft.versioningFolder = ""
        draft.runAfterSync = ""
        #expect(draft.payload["trash_dir"] is NSNull)
        #expect(draft.payload["run_after_sync"] is NSNull)
        draft.markSaved()
        #expect(draft.raw["trash_dir"] == nil)
        #expect(draft.raw["run_after_sync"] == nil)

        // After saving cleared keys, a later menu bar interval change still advances _config_version.
        var savedDisk = draft.payload.filter { !($0.value is NSNull) }
        savedDisk["sync_interval_minutes"] = 120
        savedDisk["_config_version"] = "v4"
        let okAfterClear = draft.takeOverUnedited(from: savedDisk)
        #expect(okAfterClear)
        #expect(draft.payload["_config_version"] as? String == "v4")

        // 4. An unrelated external change on disk must be refused (version does NOT advance).
        var externalEdit = savedDisk
        externalEdit["conflict_rule"] = "local"
        externalEdit["_config_version"] = "v5"
        let okExternal = draft.takeOverUnedited(from: externalEdit)
        #expect(!okExternal)
        #expect(draft.payload["_config_version"] as? String == "v4")
    }

    @Test func errorMessageTrackerIsolatesSourcesAndDeduplicatesUntilSourceRecovers() {
        var tracker = ErrorMessageTracker()

        // Sync fails once -> notifies once.
        #expect(tracker.record("Sync failed", for: .sync) == "Sync failed")
        #expect(tracker.current == "Sync failed")

        // Periodic refreshStatus succeeds -> must NOT clear the sync error!
        tracker.clear(for: .status)
        #expect(tracker.current == "Sync failed")

        // Next sync fails with the same error -> still deduplicated (no repeat notification).
        #expect(tracker.record("Sync failed", for: .sync) == nil)
        #expect(tracker.current == "Sync failed")

        // Preview fails -> notifies once and becomes the most recent active error.
        #expect(tracker.record("Preview failed", for: .preview) == "Preview failed")
        #expect(tracker.current == "Preview failed")

        // Preview succeeds -> clears only preview; sync error remains visible.
        tracker.clear(for: .preview)
        #expect(tracker.current == "Sync failed")

        // Sync finally succeeds -> clears sync error; future recurrence notifies once again.
        tracker.clear(for: .sync)
        #expect(tracker.current == nil)
        #expect(tracker.record("Sync failed", for: .sync) == "Sync failed")
    }
}
