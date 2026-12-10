import Foundation
import Testing
@testable import SyncBridge

/// Buttons and labels name the real places of a pair, never a fixed device or cloud provider.
@Suite struct SideNamesTests {
    static func conflict(names: String?, local: Bool = true, onedrive: Bool = true) throws -> Conflict {
        let version = #"{"modified": 1700000000, "size": 10}"#
        let json = """
        {"pair": "Work", "file": "a.txt", "reason": "Modified in both locations",
         "local": \(local ? version : "null"), "onedrive": \(onedrive ? version : "null"),
         "newer": null, "is_text": true, "diff_preview": "", "analysis": null
         \(names.map { #", "names": \#($0)"# } ?? "")}
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(Conflict.self, from: Data(json.utf8))
    }

    static let drive = #"{"local": "this Mac", "onedrive": "external drive \"Backup\""}"#

    @Test func buttonsUseThePlaceNames() throws {
        let conflict = try Self.conflict(names: Self.drive)
        #expect(conflict.keepTitle("local") == "Keep this Mac")
        #expect(conflict.keepTitle("onedrive") == "Keep external drive \"Backup\"")
        #expect(conflict.keepBadge("local") == "This Mac")
    }

    @Test func deletedSideButtonsUseThePlaceNames() throws {
        let conflict = try Self.conflict(names: Self.drive, onedrive: false)
        #expect(conflict.keepTitle("local") == "Restore to external drive \"Backup\"")
        #expect(conflict.keepTitle("onedrive") == "Delete from this Mac")
    }

    @Test func withoutNamesTheSidesAreLocalAndOther() throws {
        let conflict = try Self.conflict(names: nil)
        #expect(conflict.keepTitle("onedrive") == "Keep the other folder")
        #expect(!conflict.keepTitle("local").localizedCaseInsensitiveContains("laptop"))
    }
}
