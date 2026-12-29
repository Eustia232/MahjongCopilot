package com.mahjongcopilot.mobile

import com.google.protobuf.ByteString
import com.google.protobuf.MessageLite
import com.mahjongcopilot.mobile.proto.*
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class LiqiDecoderTest {
    private val decoder = LiqiDecoder("""
        {
          ".lq.FastTest.enterGame":{"responseType":"ResEnterGame"},
          ".lq.FastTest.syncGame":{"responseType":"ResSyncGame"},
          ".lq.FastTest.authGame":{"responseType":"ResAuthGame"},
          ".lq.Lobby.fetchAccountInfo":{"responseType":"ResAccountInfo"}
        }
    """.trimIndent())

    private fun frame(type: Int, method: String, msg: MessageLite, socketId: Long = 0): LiqiDecoder.DecodeResult? {
        val wrapper = Wrapper.newBuilder().setName(method).setData(msg.toByteString()).build()
        val header = if (type == 1) byteArrayOf(1) else byteArrayOf(type.toByte(), 42, 0)
        return decoder.decodeRawFrame(header + wrapper.toByteArray(), socketId)
    }

    private fun rpc(method: String, request: MessageLite, response: MessageLite): LiqiDecoder.DecodeResult {
        frame(2, ".lq.$method", request)
        return frame(3, "", response)!!
    }

    private fun action(step: Int, msg: MessageLite): ActionPrototype = ActionPrototype.newBuilder()
        .setStep(step).setName(msg.javaClass.simpleName).setData(msg.toByteString()).build()

    private fun live(action: ActionPrototype): LiqiDecoder.DecodeResult? {
        val encrypted = ByteString.copyFrom(decoder.xorDecode(action.data.toByteArray()))
        return frame(1, ".lq.ActionPrototype", action.toBuilder().setData(encrypted).build())
    }

    private fun opening(id: String = "round-a", seat: Int? = null): ActionPrototype {
        val round = ActionNewRound.newBuilder().setMd5(id).setJu(1).setDora("1p")
            .addAllTiles(listOf("1m","2m","3m","4m","5m","6m","7m","8m","9m","1p","2p","3p","4p"))
            .addAllScores(List(4) { 25000 })
        if (seat != null) round.operation = OptionalOperationList.newBuilder().setSeat(seat)
            .addOperationList(OptionalOperation.newBuilder().setType(1)).build()
        return action(0, round.build())
    }

    private fun discard(step: Int) = action(step, ActionDiscardTile.newBuilder()
        .setSeat(1).setTile("2s").setIsWliqi(true).build())
    private fun draw(step: Int) = action(step, ActionDealTile.newBuilder().setSeat(2).setTile("5z").build())
    private fun types(result: LiqiDecoder.DecodeResult) = result.mjaiEvents.map { JSONObject(it).getString("type") }
    private fun sync(step: Int, vararg actions: ActionPrototype, id: String = "round-a") =
        rpc("FastTest.syncGame", ReqSyncGame.newBuilder().setRoundId(id).build(),
            ResSyncGame.newBuilder().setStep(step)
                .setGameRestore(GameRestore.newBuilder().addAllActions(actions.toList())).build())

    @Test fun fullPlainRestoreLocksNonDealerAndReplaysOnce() {
        val result = sync(2, opening(), discard(1), draw(2))
        assertEquals(2, result.seatUpdate)
        assertFalse(result.recoveryIncomplete)
        assertEquals("round-a", result.roundId)
        assertEquals(2, result.step)
        assertEquals(listOf("start_kyoku","tsumo","reach","dahai","reach_accepted","tsumo"), types(result))
        assertEquals(listOf(false,true,false,false), result.roundMetaSnapshot!!.playerReached)
        val hands = JSONObject(result.mjaiEvents.first()).getJSONArray("tehais")
        assertEquals("1m", hands.getJSONArray(2).getString(0))
        assertEquals("?", hands.getJSONArray(0).getString(0))
        assertEquals("P", result.handTilesSnapshot!!.last())
        assertNull(live(draw(2)))
        val repeated = sync(2, opening(), discard(1), draw(2))
        assertTrue(repeated.mjaiEvents.isEmpty())
        assertNull(repeated.seatUpdate)
    }

    @Test fun snapshotShowsPrivateHandButCannotSeedEncoderOrRiichi() {
        val snapshot = GameSnapshot.newBuilder().setChang(1).setJu(2).addHands("1z")
            .addAllPlayers(List(4) { GameSnapshot.PlayerSnapshot.getDefaultInstance() })
        val result = rpc("FastTest.enterGame", ReqCommon.getDefaultInstance(), ResEnterGame.newBuilder()
            .setGameRestore(GameRestore.newBuilder().setSnapshot(snapshot)).setStep(9).build())
        assertFalse(result.seatLocked)
        assertTrue(result.recoveryIncomplete)
        assertEquals(9, result.step)
        assertEquals(listOf("E"), result.handTilesSnapshot)
        assertEquals(List(4) { false }, result.roundMetaSnapshot!!.playerReached)
        val next = live(draw(10))!!
        assertTrue(next.seatLocked)
        assertTrue(next.recoveryIncomplete)
        assertTrue(next.mjaiEvents.isEmpty())
        assertFalse(live(opening("next"))!!.recoveryIncomplete)
    }

    @Test fun privateHandWaitsForSeatBeforeAnyEncoderEvents() {
        val first = live(opening())!!
        assertFalse(first.seatLocked)
        assertTrue(first.mjaiEvents.isEmpty())
        assertTrue(live(discard(1))!!.mjaiEvents.isEmpty())
        val unlocked = live(draw(2))!!
        assertEquals(2, unlocked.seatUpdate)
        assertFalse(unlocked.recoveryIncomplete)
        assertEquals("start_kyoku", types(unlocked).first())
        decoder.resetSession()
        assertFalse(decoder.seatLocked)
        assertTrue(decoder.recoveryIncomplete)
    }

    @Test fun gapBlocksUntilCompleteReplayAndRetiredRoundCannotRollBack() {
        live(opening(seat = 2))
        assertTrue(live(draw(2))!!.recoveryIncomplete)
        assertTrue(sync(3, draw(3)).recoveryIncomplete)
        val fixed = sync(3, opening(seat = 2), discard(1), draw(2), discard(3))
        assertEquals(2, fixed.seatUpdate)
        assertFalse(fixed.recoveryIncomplete)
        val incremental = sync(4, discard(3), draw(4))
        assertEquals(listOf("reach_accepted", "tsumo"), types(incremental))
        assertNull(incremental.seatUpdate)
        live(opening("round-b"))
        assertNull(live(opening()))
        assertEquals("round-b", sync(4, draw(4)).roundId)
    }

    @Test fun responseOnDifferentSocketCannotClaimPendingRestore() {
        frame(2, ".lq.FastTest.enterGame", ReqCommon.getDefaultInstance(), 7)
        val reply = ResEnterGame.newBuilder().setGameRestore(
            GameRestore.newBuilder().addActions(opening(seat = 2))
        ).build()
        assertNull(frame(3, "", reply, 4))
        assertFalse(frame(3, "", reply, 7)!!.recoveryIncomplete)
    }

    @Test fun nestedAccountMatchesAuthSeatAndNewGameDropsCache() {
        rpc("Lobby.fetchAccountInfo", ReqCommon.getDefaultInstance(), ResAccountInfo.newBuilder()
            .setAccount(Account.newBuilder().setAccountId(79)).build())
        val auth = rpc("FastTest.authGame", ReqAuthGame.newBuilder().setGameUuid("first").build(),
            ResAuthGame.newBuilder().addAllSeatList(listOf(11,22,33,79)).build())
        assertEquals(3, auth.seatUpdate)
        assertFalse(live(opening())!!.recoveryIncomplete)
        decoder.onDisconnect()
        assertEquals(3, decoder.mySeat)
        assertTrue(decoder.recoveryIncomplete)
        val selfDraw = action(2, ActionDealTile.newBuilder().setSeat(3).setTile("6z").build())
        assertTrue(sync(2, selfDraw).recoveryIncomplete)
        val recovered = sync(2, opening(), discard(1), selfDraw)
        assertFalse(recovered.recoveryIncomplete)
        assertEquals(3, recovered.seatUpdate)
        frame(2, ".lq.FastTest.authGame", ReqAuthGame.newBuilder().setGameUuid("second").build())
        assertFalse(decoder.seatLocked)
    }

    @Test fun emptyOperationCannotImpersonateSeatZero() {
        val opening = opening()
        val round = ActionNewRound.parseFrom(opening.data).toBuilder()
            .setOperation(OptionalOperationList.getDefaultInstance()).build()
        val first = live(action(0, round))!!
        assertFalse(first.seatLocked)
        assertEquals(-1, decoder.mySeat)
        assertTrue(first.mjaiEvents.isEmpty())
        assertEquals(2, live(draw(1))!!.seatUpdate)
    }

    @Test fun liveFramesDuringSyncAreDeliveredOnceAfterResponse() {
        live(opening(seat = 2))
        val req = frame(2, ".lq.FastTest.syncGame", ReqSyncGame.newBuilder().setRoundId("round-a").build())!!
        assertTrue(req.recoveryIncomplete)
        assertTrue(live(discard(1))!!.mjaiEvents.isEmpty())
        val response = ResSyncGame.newBuilder().setStep(2)
            .setGameRestore(GameRestore.newBuilder().addActions(discard(1)).addActions(draw(2))).build()
        val result = frame(3, "", response)!!
        assertFalse(result.recoveryIncomplete)
        assertEquals(listOf("reach","dahai","reach_accepted","tsumo"), types(result))
    }

    @Test fun shortReplayCannotCloseKnownGap() {
        live(opening(seat = 2))
        live(draw(3))
        val short = sync(1, opening(seat = 2), discard(1))
        assertTrue(short.recoveryIncomplete)
        assertEquals(3, short.step)
        assertTrue(short.mjaiEvents.isEmpty())
        assertFalse(sync(3, opening(seat = 2), discard(1), draw(2), discard(3)).recoveryIncomplete)
    }

    @Test fun dealerHandIdentifiesSeatAndPreservesActualFirstDraw() {
        val round = ActionNewRound.parseFrom(opening().data).toBuilder().addTiles("1m").build()
        val result = live(action(0, round))!!
        assertEquals(1, result.seatUpdate)
        assertEquals("1m", result.handTilesSnapshot!!.last())
        assertEquals("1m", JSONObject(result.mjaiEvents.last()).getString("pai"))
    }

    @Test fun unauthenticatedSeatDoesNotCarryAcrossSockets() {
        live(opening(seat = 3))
        decoder.onDisconnect()
        assertFalse(decoder.seatLocked)
        val replay = sync(0, opening())
        assertTrue(replay.recoveryIncomplete)
        assertTrue(replay.mjaiEvents.isEmpty())
    }

    @Test fun missingRoundFieldsCannotSeedEncoder() {
        val round = ActionNewRound.parseFrom(opening(seat = 2).data).toBuilder().clearScores().build()
        val result = live(action(0, round))!!
        assertTrue(result.seatLocked)
        assertTrue(result.recoveryIncomplete)
        assertTrue(result.mjaiEvents.isEmpty())
    }

    @Test fun liveAndRestoredRoundsAgreeForEachNonzeroSeat() {
        for (seat in 1..3) {
            decoder.resetSession()
            val id = "seat-$seat"
            val dealer = seat - 1
            val tile = "${seat}s"
            val base = ActionNewRound.parseFrom(opening(id, seat).data).toBuilder()
                .setJu(dealer).setTiles(12, tile).build()
            val offered = OptionalOperationList.newBuilder().setSeat(seat).addOperationList(
                OptionalOperation.newBuilder().setType(1)
            )
            val actions = listOf(
                action(0, base),
                action(1, ActionDiscardTile.newBuilder().setSeat(dealer).setTile("3z").setIsLiqi(true).build()),
                action(2, ActionDealTile.newBuilder().setSeat(seat).setTile(tile).setOperation(offered).build())
            )
            val liveResults = actions.map { live(it)!! }
            val last = liveResults.last()
            assertEquals(seat, liveResults.first().seatUpdate)
            assertEquals(seat, decoder.mySeat)
            assertFalse(last.recoveryIncomplete)
            assertEquals(tile, last.handTilesSnapshot!!.last())
            assertEquals(List(4) { it == dealer }, last.roundMetaSnapshot!!.playerReached)
            assertEquals(listOf(LiqiDecoder.OperationCandidate(1, emptyList())), last.operationCandidates)

            decoder.resetSession()
            val replay = sync(2, *actions.toTypedArray(), id = id)
            assertEquals(liveResults.flatMap { it.mjaiEvents }, replay.mjaiEvents)
            assertEquals(liveResults.first().seatUpdate, replay.seatUpdate)
            assertEquals(seat, decoder.mySeat)
            assertEquals(last.seatLocked, replay.seatLocked)
            assertEquals(last.recoveryIncomplete, replay.recoveryIncomplete)
            assertEquals(last.roundId, replay.roundId)
            assertEquals(last.step, replay.step)
            assertEquals(last.handTilesSnapshot, replay.handTilesSnapshot)
            assertEquals(last.roundMetaSnapshot, replay.roundMetaSnapshot)
            assertEquals(last.operationCandidates, replay.operationCandidates)
        }
    }
}
