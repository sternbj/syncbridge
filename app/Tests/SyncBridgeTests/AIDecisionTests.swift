import Testing
@testable import SyncBridge

/// The AI's answer is read safely, also when it is malformed.
@Suite struct AIDecisionTests {
    @Test func aClosingBraceBeforeTheOpeningOneIsNoAnswer() {
        #expect(AIAssistant.parseDecision("done} {").keep == "ask")
    }

    @Test func aClearAnswerIsRead() {
        #expect(AIAssistant.parseDecision(#"Sure: {"keep": "other", "reason": "newer"}"#).keep == "onedrive")
    }
}
