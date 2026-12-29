package com.mahjongcopilot.mobile

/** The shared web panel indexes by absolute seat, while Rust indexes from self. */
internal fun mergedReachedByAbsoluteSeat(
    mySeat: Int,
    decodedAbsolute: List<Boolean>,
    encoderRelative: List<Boolean>
): List<Boolean> = (0..3).map { absolute ->
    val relative = (absolute - mySeat + 4) % 4
    decodedAbsolute.getOrNull(absolute) == true ||
        (mySeat in 0..3 && encoderRelative.getOrNull(relative) == true)
}

internal fun mayRecommend(
    canAct: Boolean,
    recoveryIncomplete: Boolean,
    lastEventType: String?,
    lastActor: Int,
    mySeat: Int
): Boolean {
    if (!canAct || recoveryIncomplete || mySeat !in 0..3) return false
    return when (lastEventType) {
        "dahai" -> lastActor != mySeat
        "tsumo" -> lastActor == mySeat
        "start_kyoku", "end_kyoku", "end_game", null -> false
        else -> true
    }
}
