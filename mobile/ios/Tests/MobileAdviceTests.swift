import XCTest
@testable import LiqiWire

final class MobileAdviceTests: XCTestCase {
    private let discard = PolicyDecision(actionType: "dahai", tile: "2m", reachDahaiTile: nil,
                                         inferMs: 1, topCandidates: [])

    func testLossOfTurnClearsDecisionAndRejectsPreviousInference() {
        var advice = MobileAdviceState()
        let turn = advice.advance(inGame: true, incomplete: false, rebuild: false)
        advice.publishDecision(discard, version: turn)
        XCTAssertEqual(advice.decision?.tile, "2m")
        _ = advice.advance(inGame: true, incomplete: false, rebuild: false)
        advice.publishDecision(discard, version: turn)
        XCTAssertNil(advice.decision)
    }

    func testDisconnectDuringBeliefBlocksPolicyAndLateResultsUntilRecovery() {
        var advice = MobileAdviceState()
        let turn = advice.advance(inGame: true, incomplete: false, rebuild: true)
        advice.publishBelief(["ready": true], version: turn)
        let disconnected = advice.advance(inGame: true, incomplete: true, rebuild: false)
        XCTAssertFalse(advice.allowsInference(turn))
        XCTAssertFalse(advice.allowsInference(disconnected))
        advice.publishBelief(["ready": true], version: turn)
        advice.publishDecision(discard, version: disconnected)
        XCTAssertNil(advice.belief)
        XCTAssertNil(advice.decision)

        let restored = advice.advance(inGame: true, incomplete: false, rebuild: true)
        XCTAssertTrue(advice.allowsInference(restored))
        advice.publishDecision(discard, version: restored)
        advice.publishBelief(["ready": true], version: restored)
        let ended = advice.advance(inGame: false, incomplete: false, rebuild: false)
        XCTAssertFalse(advice.allowsInference(ended))
        XCTAssertNil(advice.decision)
        XCTAssertNil(advice.belief)
    }

    func testAutomationCapabilitiesAreExplicitWithAndWithoutModels() {
        for ready in [false, true] {
            let caps = MobileAdviceState.capabilities(policy: ready, belief: ready, encoder: ready)
            XCTAssertEqual(caps["automation"], false)
            XCTAssertEqual(caps["auto_join"], false)
            XCTAssertEqual(caps["policy_model"], ready)
            XCTAssertEqual(caps["belief_radar"], ready)
        }
    }
}
