package com.mahjongcopilot.mobile

import android.view.MotionEvent
import com.mahjongcopilot.mobile.WebViewAutoTouch.AutoNextStage
import com.mahjongcopilot.mobile.WebViewAutoTouch.TurnState
import org.junit.Assert.*
import org.junit.Test

class WebViewAutoTouchTest {
    private val game = AutoNextStage.IN_GAME
    private val turn = TurnState("r1", 8, true, false, listOf("5m", "5mr", "3p"))
    private var live: TurnState? = turn
    private var next = false
    private var play = true
    private val tasks = mutableListOf<Runnable>()
    private var clock = 42L
    private val deadlines = mutableMapOf<Runnable, Long>()
    private val events = mutableListOf<Pair<Int, TouchQueue.Down>>()
    private val queue = TouchQueue({ task, delay ->
        deadlines[task] = clock + delay
        tasks.add(task)
        tasks.sortBy { deadlines.getValue(it) }
    }, { task -> tasks.remove(task); deadlines.remove(task) }, { clock }) {
        action, down -> events.add(action to down)
    }

    private fun tap(x: Float = 8f, delay: Long = 500) = queue.schedule(queue.epoch, delay, 50, { x to 9f }, true) {
        permitsTouch(game, game, play, next, turn, live)
    }

    private fun tick() {
        val task = tasks.removeAt(0)
        clock = maxOf(clock, deadlines.remove(task)!!)
        task.run()
    }

    @Test fun disablingPlayDuringDelaySuppressesDequeuedTask() {
        tap()
        val stale = tasks.single()
        play = false
        queue.invalidate { it() }
        play = true
        stale.run()
        assertTrue(tasks.isEmpty())
        assertTrue(events.isEmpty())
    }

    @Test fun handOrAuthorityChangeDuringDelaySuppressesDown() {
        for (changed in listOf(turn.copy(handTiles = turn.handTiles.reversed()), turn.copy(step = 9),
                turn.copy(roundId = "r2"), turn.copy(canAct = false), turn.copy(recoveryIncomplete = true), null)) {
            live = turn
            tap()
            live = changed
            tick()
            assertTrue(events.isEmpty())
        }
    }

    @Test fun missingTargetHasNoDiscardSlot() {
        assertNull(discardSlot("1m", turn.handTiles))
        assertNull(discardSlot("5m", emptyList()))
        assertEquals(0, discardSlot("5m", turn.handTiles))
        assertEquals(1, discardSlot("5mr", turn.handTiles))
    }

    @Test fun cancellationBalancesDownAndSuppressesStaleUp() {
        tap()
        tick()
        val staleUp = tasks.single()
        queue.invalidate { it() }
        queue.invalidate { it() }
        staleUp.run()
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_CANCEL), events.map { it.first })
        assertSame(events.first().second, events.last().second)
        assertTrue(tasks.isEmpty())
    }

    @Test fun lateUiCleanupCannotCancelANewerGesture() {
        tap()
        tick()
        lateinit var cleanup: () -> Unit
        queue.invalidate { cleanup = it }
        tap()
        tick()
        cleanup()
        tick()
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_CANCEL,
            MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP), events.map { it.first })
    }

    @Test fun losingTurnDuringHoldSendsCancelInsteadOfUp() {
        tap()
        tick()
        live = turn.copy(canAct = false)
        tick()
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_CANCEL), events.map { it.first })
    }

    @Test fun playCompletesWithAutoNextDisabled() {
        tap()
        tick()
        tick()
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP), events.map { it.first })
    }

    @Test fun switchingOffAutoNextCancelsHeldPressAndReplaysGameplayInOrder() {
        next = true
        tap()
        tap(10f, 520)
        tick()
        val oldEpoch = queue.epoch
        val oldTasks = tasks.toList()
        next = false
        queue.cancelAutoNext(game) { it() }
        assertEquals(oldEpoch + 1, queue.epoch)
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_CANCEL), events.map { it.first })
        assertSame(events[0].second, events[1].second)
        assertTrue(oldTasks.none { it in tasks })
        oldTasks.forEach { it.run() }
        assertEquals(2, events.size)
        while (tasks.isNotEmpty()) tick()
        val replay = events.drop(2)
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP,
            MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP), replay.map { it.first })
        assertEquals(listOf(8f, 8f, 10f, 10f), replay.map { it.second.x })
        assertTrue(replay.all { it.second.epoch == queue.epoch })
    }

    @Test fun replayChecksTurnAtRearmAndAgainAtDispatch() {
        for (staleAtRearm in listOf(true, false)) {
            live = turn
            tap()
            lateinit var cleanup: () -> Unit
            queue.cancelAutoNext(game) { cleanup = it }
            if (staleAtRearm) live = null
            cleanup()
            live = if (staleAtRearm) turn else null
            while (tasks.isNotEmpty()) tick()
            assertTrue(events.isEmpty())
        }
    }
    @Test fun disablingAutoNextOnWorkerCancelsHeldLobbyPressOnUiThread() {
        val stage = AutoNextStage.LOBBY_MATCHING
        queue.schedule(queue.epoch, 500, 50, { 1f to 2f }, false) { true }
        tick()
        val staleUp = tasks.single()
        lateinit var cleanup: () -> Unit
        val worker = Thread { queue.cancelAutoNext(stage) { cleanup = it } }
        worker.start()
        worker.join()
        staleUp.run()
        assertEquals(listOf(MotionEvent.ACTION_DOWN), events.map { it.first })
        cleanup()
        assertEquals(listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_CANCEL), events.map { it.first })
        assertSame(events.first().second, events.last().second)
    }

    @Test fun settlementAndLobbyRequireTheirOwnStageAndAutoNext() {
        for (stage in listOf(AutoNextStage.GAME_OVER_CONFIRMING, AutoNextStage.LOBBY_MATCHING)) {
            for (actual in AutoNextStage.values()) {
                assertEquals(actual == stage, permitsTouch(stage, actual, false, true, null, null))
            }
            assertFalse(permitsTouch(stage, stage, true, false, null, turn))
            assertFalse(permitsTouch(stage, stage, false, true, null, turn.copy(recoveryIncomplete = true)))
        }
        assertFalse(permitsTouch(game, game, false, true, turn, turn))
    }
}
