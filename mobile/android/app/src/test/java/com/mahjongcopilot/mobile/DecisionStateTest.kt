package com.mahjongcopilot.mobile

import org.junit.Assert.*
import org.junit.Test

class DecisionStateTest {
    @Test fun absoluteAndRelativeReportsAgreeForEverySeat() {
        for (self in 0..3) for (reached in 0..3) {
            val absolute = List(4) { it == reached }
            val relative = List(4) { (it + self) % 4 == reached }
            assertEquals(absolute, mergedReachedByAbsoluteSeat(self, absolute, relative))
            assertEquals(absolute, mergedReachedByAbsoluteSeat(self, emptyList(), relative))
        }
    }

    @Test fun expireAdviceAtTurnAndRoundBoundaries() {
        assertFalse(mayRecommend(true, false, "dahai", 2, 2))
        assertFalse(mayRecommend(true, false, "tsumo", 3, 2))
        for (type in listOf("end_kyoku", "end_game", "start_kyoku")) {
            assertFalse(mayRecommend(true, false, type, -1, 2))
        }
        assertFalse(mayRecommend(false, false, "tsumo", 2, 2))
        assertFalse(mayRecommend(true, true, "tsumo", 2, 2))
        assertTrue(mayRecommend(true, false, "dahai", 3, 2))
    }
}
