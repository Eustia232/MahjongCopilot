import Foundation
import XCTest
@testable import LiqiWire

final class LiqiWireTests: XCTestCase {
    typealias Bytes = [UInt8]
    let decoder = LiqiWireDecoder()
    let sync = ".lq.FastTest.syncGame"
    let enter = ".lq.FastTest.enterGame"
    let auth = ".lq.FastTest.authGame"

    func varint(_ value: Int) -> Bytes {
        var remaining = value
        var bytes: Bytes = []
        while remaining >= 128 {
            bytes.append(UInt8(remaining & 127) | 128)
            remaining >>= 7
        }
        return bytes + [UInt8(remaining)]
    }

    func int(_ key: Int, _ value: Int) -> Bytes { varint(key * 8) + varint(value) }
    func blob(_ key: Int, _ value: Bytes) -> Bytes { varint(key * 8 + 2) + varint(value.count) + value }
    func string(_ key: Int, _ value: String) -> Bytes { blob(key, Array(value.utf8)) }

    @discardableResult
    func send(_ bytes: Bytes) -> LiqiWireDecoder.DecodedFrame? {
        decoder.decodeBase64Frame(Data(bytes).base64EncodedString())
    }

    func request(_ method: String, _ body: Bytes = []) {
        send([2, 42, 0] + string(1, method) + blob(2, body))
    }

    func response(_ body: Bytes) -> LiqiWireDecoder.DecodedFrame? {
        send([3, 42, 0] + blob(2, body))
    }

    func action(_ name: String, _ step: Int, _ body: Bytes, live: Bool = false) -> Bytes {
        let keys = [0x84, 0x5e, 0x4e, 0x42, 0x39, 0xa2, 0x1f, 0x60, 0x1c]
        let payload = live ? body.enumerated().map { i, byte in
            byte ^ UInt8(truncatingIfNeeded: (23 ^ body.count) + 5 * i + keys[i % 9])
        } : body
        let proto = int(1, step) + string(2, name) + blob(3, payload)
        return live ? [1] + string(1, ".lq.ActionPrototype") + blob(2, proto) : proto
    }

    func opening(_ id: String = "round-a", operation: Bytes = []) -> Bytes {
        let hand = ["1m","2m","3m","4m","5m","6m","7m","8m","9m","1p","2p","3p","4p"]
        let scores = Array(repeating: varint(25000), count: 4).flatMap { $0 }
        return hand.flatMap { string(4, $0) } + string(5, "1z") + blob(6, scores)
            + blob(7, operation) + string(12, id)
    }

    func testUnencryptedRestoreLocksPrivateSeatAndDeduplicatesLiveFrames() throws {
        request(enter)
        let discard = int(1, 0) + string(2, "1m") + int(3, 1)
        let draw = int(1, 2) + string(2, "9s")
        let history = blob(2, action("ActionNewRound", 0, opening()))
            + blob(2, action("ActionDiscardTile", 1, discard))
            + blob(2, action("ActionDealTile", 2, draw))
        let restored = try XCTUnwrap(response(int(3, 2) + blob(4, history)))
        XCTAssertEqual(restored.encoderResetSeat, 2)
        XCTAssertEqual(restored.handTilesSnapshot?.count, 14)
        XCTAssertTrue(restored.handTilesSnapshot?.contains("1m") == true)
        XCTAssertEqual(restored.handTilesSnapshot?.last, "9s")
        XCTAssertEqual(restored.roundMeta.playerReached, [true, false, false, false])
        let events = try restored.mjaiEvents.map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])
        }
        XCTAssertEqual(events.compactMap { $0["type"] as? String },
                       ["start_kyoku", "tsumo", "reach", "dahai", "reach_accepted", "tsumo"])
        XCTAssertFalse(decoder.recoveryIncomplete)
        XCTAssertNil(send(action("ActionDealTile", 2, draw, live: true)))
        send(action("ActionDealTile", 4, draw, live: true))
        XCTAssertTrue(decoder.recoveryIncomplete)
        send(action("ActionNewRound", 0, opening("round-b"), live: true))
        XCTAssertFalse(decoder.recoveryIncomplete)
        XCTAssertNil(send(action("ActionNewRound", 0, opening(), live: true)))
        send(action("ActionNoTile", 1, [], live: true))
        XCTAssertFalse(decoder.inGame)
    }

    func testSnapshotOnlyAndUnknownSeatCannotResume() throws {
        request(enter)
        let snapshot = int(2, 2) + string(6, "1z") + blob(9, int(1, 25000))
        let result = try XCTUnwrap(response(int(3, 3) + blob(4, blob(1, snapshot))))
        XCTAssertEqual(result.handTilesSnapshot, ["E"])
        XCTAssertEqual(result.roundMeta.kyoku, 3)
        XCTAssertEqual(decoder.snapshotScores, [25000])
        XCTAssertFalse(decoder.seatLocked)
        XCTAssertTrue(decoder.recoveryIncomplete)
        send(action("ActionDealTile", 4, int(1, 2) + string(2, "4s"), live: true))
        XCTAssertTrue(decoder.recoveryIncomplete)
    }

    func testNestedAccountAndCachedSeatSurviveDisconnect() throws {
        request(".lq.Lobby.fetchAccountInfo")
        _ = response(blob(2, int(1, 77)))
        request(auth, string(3, "synthetic-game"))
        XCTAssertEqual(response(blob(3, [1, 2, 3, 77]))?.encoderResetSeat, 3)
        send(action("ActionNewRound", 0, opening(), live: true))
        XCTAssertFalse(decoder.recoveryIncomplete)
        _ = decoder.onDisconnect()
        XCTAssertTrue(decoder.seatLocked)
        XCTAssertTrue(decoder.recoveryIncomplete)
        request(sync, string(1, "round-a"))
        let replay = blob(2, action("ActionNewRound", 0, opening()))
        XCTAssertEqual(response(blob(4, replay))?.encoderResetSeat, 3)
        XCTAssertFalse(decoder.recoveryIncomplete)
        request(auth, string(3, "another-game"))
        XCTAssertFalse(decoder.seatLocked)
    }

    func testIncrementalSyncReplaysInterleavedNotificationExactlyOnce() throws {
        let op = int(1, 1) + blob(2, int(1, 1))
        send(action("ActionNewRound", 0, opening(operation: op), live: true))
        let discard = int(1, 0) + string(2, "1p")
        send(action("ActionDiscardTile", 1, discard, live: true))
        request(sync, string(1, "round-a") + int(2, 1))
        XCTAssertTrue(decoder.recoveryIncomplete)
        let draw = int(1, 1) + string(2, "7p")
        send(action("ActionDealTile", 2, draw, live: true))
        let actions = blob(2, action("ActionDiscardTile", 1, discard)) + blob(2, action("ActionDealTile", 2, draw))
        let frame = try XCTUnwrap(response(int(3, 2) + blob(4, actions)))
        XCTAssertEqual(frame.mjaiEvents.count, 1)
        XCTAssertEqual(frame.handTilesSnapshot?.count, 14)
        XCTAssertFalse(decoder.recoveryIncomplete)

        request(sync, string(1, "round-a"))
        _ = response(int(3, 4) + blob(4, actions))
        XCTAssertTrue(decoder.recoveryIncomplete)
    }

    func testSuccessfulAccountInfoAloneEndsGameAndInvalidatesAdvice() {
        let op = int(1, 1) + blob(2, int(1, 1))
        send(action("ActionNewRound", 0, opening(operation: op), live: true))
        var advice = MobileAdviceState()
        let turn = advice.advance(inGame: decoder.inGame, incomplete: decoder.recoveryIncomplete, rebuild: true)
        let discard = PolicyDecision(actionType: "dahai", tile: "1m", reachDahaiTile: nil,
                                     inferMs: 1, topCandidates: [])
        advice.publishDecision(discard, version: turn)
        advice.publishBelief(["ready": true], version: turn)

        request(".lq.Lobby.fetchAccountInfo")
        XCTAssertNil(response(blob(1, int(1, 1))))
        XCTAssertTrue(decoder.inGame)
        request(".lq.Lobby.fetchAccountInfo")
        let lobby = response(blob(2, int(1, 77)))
        XCTAssertEqual(lobby?.handTilesSnapshot, [])
        XCTAssertFalse(decoder.inGame)
        XCTAssertFalse(decoder.seatLocked)
        _ = advice.advance(inGame: decoder.inGame, incomplete: decoder.recoveryIncomplete, rebuild: false)
        advice.publishDecision(discard, version: turn)
        XCTAssertNil(advice.decision)
        XCTAssertNil(advice.belief)
    }

    func testNewRoundRebuildsFailedEncoderAtUnchangedSeat() throws {
        let op = int(1, 2) + blob(2, int(1, 1))
        send(action("ActionNewRound", 0, opening(operation: op), live: true))
        XCTAssertEqual(decoder.mySeat, 2)
        decoder.invalidateHistory()
        XCTAssertTrue(decoder.recoveryIncomplete)
        let next = try XCTUnwrap(send(action("ActionNewRound", 0, opening("round-b"), live: true)))
        XCTAssertEqual(next.encoderResetSeat, 2)
        XCTAssertFalse(decoder.recoveryIncomplete)
        let start = try XCTUnwrap(next.mjaiEvents.first)
        let event = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(start.utf8)) as? [String: Any])
        XCTAssertEqual(event["type"] as? String, "start_kyoku")
    }

    func testEmptyOperationDoesNotLockDefaultSeat() {
        send(action("ActionNewRound", 0, opening(operation: int(1, 2)), live: true))
        XCTAssertFalse(decoder.seatLocked)
        XCTAssertTrue(decoder.recoveryIncomplete)
        let valid = blob(4, int(1, 0) + blob(2, int(1, 1)))
        let frame = send(action("ActionDiscardTile", 1, int(1, 2) + string(2, "2m") + valid, live: true))
        XCTAssertEqual(frame?.encoderResetSeat, 0)
        XCTAssertFalse(decoder.recoveryIncomplete)
    }
}
