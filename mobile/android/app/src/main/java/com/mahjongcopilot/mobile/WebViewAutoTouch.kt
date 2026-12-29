package com.mahjongcopilot.mobile

import android.app.Activity
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.View
import android.view.MotionEvent
import android.view.WindowManager
import android.webkit.WebView
import java.util.concurrent.atomic.AtomicLong
import kotlin.random.Random

/**
 * 端侧拟人自动触控与自动续局状态机（零无障碍依赖，原生 `WebView.dispatchTouchEvent`）
 *
 * 核心特性：
 * 1. **居中最大 16:9 Letterbox 视口换算**：自动扣除 19.5:9 / 20:9 全面屏左右黑边或折叠屏上下黑边，
 *    将 `MobileConfig.Coords16x9` 逻辑坐标精确映射到 WebView 渲染像素坐标；
 * 2. **拟人化触控**：支持动态思考延迟区间、按压时长随机分布与微小落点抖动；
 * 3. **P0-5 吃/暗杠/加杠多候选精准点击**：严格对齐 `game/automation.py:666-674` 的候选槽位公式；
 * 4. **防息屏控制与自动续局状态机**：按托管状态动态开关 `FLAG_KEEP_SCREEN_ON`。
 */
class WebViewAutoTouch(
    private val activity: Activity,
    private val webView: WebView
) {

    enum class AutoNextStage {
        IDLE,
        IN_GAME,
        GAME_OVER_CONFIRMING,
        LOBBY_MATCHING
    }

    /** 16:9 居中 Letterbox 视口几何描述 */
    data class Viewport16x9(
        val offsetX: Float,
        val offsetY: Float,
        val contentWidth: Float,
        val contentHeight: Float
    )

    private val mainHandler = Handler(Looper.getMainLooper())
    private val rng = Random(System.currentTimeMillis())

    data class TurnState(
        val roundId: String,
        val step: Int,
        val canAct: Boolean,
        val recoveryIncomplete: Boolean,
        val handTiles: List<String>
    ) {
        internal fun actionable() = roundId.isNotBlank() && step >= 0 && canAct && !recoveryIncomplete
    }

    /** Return an immutable snapshot from the protocol thread. Read again before DOWN and UP. */
    @Volatile var currentTurn: () -> TurnState? = { null }

    private val gestures = TouchQueue(
        post = { task, delay -> mainHandler.postDelayed(task, delay) },
        remove = { mainHandler.removeCallbacks(it) },
        now = { SystemClock.uptimeMillis() },
        dispatch = ::dispatchTouch
    )
    val actionEpoch: Long get() = gestures.epoch
    private var syntheticEvent: MotionEvent? = null

    init {
        webView.setOnTouchListener { _, event ->
            if (event !== syntheticEvent && event.actionMasked == MotionEvent.ACTION_DOWN) cancelAllPending()
            false
        }
        webView.addOnAttachStateChangeListener(object : View.OnAttachStateChangeListener {
            override fun onViewAttachedToWindow(view: View) {}
            override fun onViewDetachedFromWindow(view: View) = cancelAllPending()
        })
    }
    @Volatile
    var autoPlayEnabled: Boolean = false
        set(value) {
            synchronized(gestures) {
                if (field == value) return
                field = value
                if (!value) cancelAllPending()
            }
            updateKeepScreenOn()
        }

    @Volatile
    var autoNextEnabled: Boolean = false
        set(value) {
            synchronized(gestures) {
                if (field == value) return
                field = value
                if (!value) gestures.cancelAutoNext(stage, ::onUiThread)
            }
            updateKeepScreenOn()
        }
    @Volatile
    var thinkDelayLowerMs: Long = MobileConfig.HumanTouch.MIN_THINK_DELAY_MS

    @Volatile
    var thinkDelayUpperMs: Long = MobileConfig.HumanTouch.MAX_THINK_DELAY_MS

    @Volatile
    var autoNextLevelIndex: Int = 2 // 默认金之间（索引见 MobileConfig.Coords16x9.LOBBY_LEVELS）

    @Volatile
    var autoNextModeIndex: Int = 1 // 默认四人南（索引见 MobileConfig.Coords16x9.LOBBY_MODES）

    @Volatile
    var stage: AutoNextStage = AutoNextStage.IDLE
        private set

    /**
     * 计算 WebView 内居中最大 16:9 渲染区域（扣除 19.5:9 / 20:9 左右黑边）
     */
    fun computeLetterboxViewport(viewWidth: Int, viewHeight: Int): Viewport16x9 {
        val w = viewWidth.toFloat().coerceAtLeast(1f)
        val h = viewHeight.toFloat().coerceAtLeast(1f)
        val targetAspect = MobileConfig.Coords16x9.LOGIC_WIDTH / MobileConfig.Coords16x9.LOGIC_HEIGHT
        val currentAspect = w / h

        return if (currentAspect >= targetAspect) {
            val contentH = h
            val contentW = h * targetAspect
            Viewport16x9(
                offsetX = (w - contentW) / 2f,
                offsetY = 0f,
                contentWidth = contentW,
                contentHeight = contentH
            )
        } else {
            val contentW = w
            val contentH = w / targetAspect
            Viewport16x9(
                offsetX = 0f,
                offsetY = (h - contentH) / 2f,
                contentWidth = contentW,
                contentHeight = contentH
            )
        }
    }

    /** 将 16:9 逻辑坐标 `(lx, ly)` 换算为 WebView 实际像素坐标 `(px, py)`（附带可选微小抖动） */
    fun logicToPixel(lx: Float, ly: Float, withJitter: Boolean = true): Pair<Float, Float> {
        val vp = computeLetterboxViewport(webView.width, webView.height)
        val jx = if (withJitter) (rng.nextFloat() * 2f - 1f) * MobileConfig.HumanTouch.JITTER_LOGIC_RADIUS else 0f
        val jy = if (withJitter) (rng.nextFloat() * 2f - 1f) * MobileConfig.HumanTouch.JITTER_LOGIC_RADIUS else 0f
        val normX = ((lx + jx) / MobileConfig.Coords16x9.LOGIC_WIDTH).coerceIn(0f, 1f)
        val normY = ((ly + jy) / MobileConfig.Coords16x9.LOGIC_HEIGHT).coerceIn(0f, 1f)
        return (vp.offsetX + normX * vp.contentWidth) to (vp.offsetY + normY * vp.contentHeight)
    }

    /** 根据 AI 策略决策调度拟人化点击（支持普通切牌、立直跟切、吃/暗杠/加杠多候选精准点击） */
    fun executeDecision(
        decision: PolicyOnnxRunner.PolicyDecision,
        handTiles: List<String>,
        availableButtons: List<String>,
        policyRunner: PolicyOnnxRunner,
        expectedTurn: TurnState,
        expectedEpoch: Long
    ): Unit = synchronized(gestures) {
        val turn = expectedTurn.copy(handTiles = expectedTurn.handTiles.toList())
        if (!autoPlayEnabled || !turn.actionable() || turn.handTiles != handTiles) return
        val target = when (decision.actionType) {
            "reach" -> decision.reachDahaiTile ?: return
            "dahai" -> decision.tile ?: return
            "ankan", "kakan" -> decision.tile
            else -> null
        }
        if (target != null && discardSlot(target, turn.handTiles) == null) {
            Log.d(TAG, "Skipping touch: target tile absent")
            return
        }
        if (decision.actionType != "dahai" && decision.actionType !in availableButtons) return
        val tap = tapScheduler(AutoNextStage.IN_GAME, expectedEpoch, turn)
        val lower = thinkDelayLowerMs.coerceAtLeast(100L)
        val upper = thinkDelayUpperMs.coerceAtLeast(lower + 50L)
        val thinkDelay = rng.nextLong(lower, upper)

        when (decision.actionType) {
            "dahai" -> {
                val tile = decision.tile ?: return
                scheduleDiscardTile(tile, turn.handTiles, thinkDelay, tap)
            }
            "reach" -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, "reach")
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[1] }
                tap(btnCoord.first, btnCoord.second, thinkDelay)
                // 立直按钮按下后，延迟跟切经 libriichi 立直掩码验证的最优宣言牌
                val followTile = decision.reachDahaiTile
                if (!followTile.isNullOrEmpty()) {
                    scheduleDiscardTile(
                        followTile,
                        turn.handTiles,
                        thinkDelay + maxOf(lower, MobileConfig.HumanTouch.TOUCH_HOLD_MAX_MS),
                        tap
                    )
                }
            }
            "chi" -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, "chi")
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[1] }
                tap(btnCoord.first, btnCoord.second, thinkDelay)

                // P0-5: 仅在存在多组合候选时二次点击对应 CANDIDATES 槽位（对齐 game/automation.py:668）
                val count = decision.candidateCount
                val idx = decision.candidateIndex
                if (count > 1 && idx != null) {
                    val slotIdx = (((-count / 2.0) + idx + 0.5) * 2.0 + 5.0).toInt()
                        .coerceIn(0, MobileConfig.Coords16x9.CANDIDATES.lastIndex)
                    val candCoord = MobileConfig.Coords16x9.CANDIDATES[slotIdx]
                    val chooseDelay = (count * rng.nextLong(450L, 900L)).coerceIn(500L, 2600L)
                    tap(candCoord.first, candCoord.second, thinkDelay + chooseDelay)
                }
            }
            "ankan", "kakan" -> {
                val slot = resolveKanButtonSlot(availableButtons, decision.actionType, policyRunner)
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[1] }
                tap(btnCoord.first, btnCoord.second, thinkDelay)

                // P0-5: 仅在存在多杠候选时二次点击对应 CANDIDATES_KAN 槽位（对齐 game/automation.py:672）
                val count = decision.candidateCount
                val idx = decision.candidateIndex
                if (count > 1 && idx != null) {
                    val slotIdx = (((-count / 2.0) + idx + 0.5) * 2.0 + 3.0).toInt()
                        .coerceIn(0, MobileConfig.Coords16x9.CANDIDATES_KAN.lastIndex)
                    val kanCoord = MobileConfig.Coords16x9.CANDIDATES_KAN[slotIdx]
                    val chooseDelay = (count * rng.nextLong(450L, 900L)).coerceIn(500L, 2400L)
                    tap(kanCoord.first, kanCoord.second, thinkDelay + chooseDelay)
                }
            }
            else -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, decision.actionType)
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[0] }
                tap(btnCoord.first, btnCoord.second, thinkDelay)
            }
        }
    }

    /** 暗杠与加杠在雀魂 UI 中共用同一个「杠」按钮，合并去重后计算槽位避免偏位 */
    private fun resolveKanButtonSlot(
        availableButtons: List<String>,
        targetAction: String,
        policyRunner: PolicyOnnxRunner
    ): Int {
        val merged = availableButtons.map { if (it == "ankan" || it == "kakan") targetAction else it }.distinct()
        return policyRunner.resolveButtonSlotIndex(merged, targetAction)
    }

    /** 协议状态机回调：由 `LiqiDecoder` 驱动大厅与结算自动续局 */
    fun onLifecycleHint(hint: LiqiDecoder.GameLifecycleHint): Unit = synchronized(gestures) {
        val next = when (hint) {
            LiqiDecoder.GameLifecycleHint.GAME_STARTED -> AutoNextStage.IN_GAME
            LiqiDecoder.GameLifecycleHint.GAME_ENDED,
            LiqiDecoder.GameLifecycleHint.GAME_TERMINATED -> AutoNextStage.GAME_OVER_CONFIRMING
            LiqiDecoder.GameLifecycleHint.IN_LOBBY -> AutoNextStage.LOBBY_MATCHING
        }
        if (stage == next && next != AutoNextStage.IN_GAME) return
        val epoch = invalidateGestures()
        stage = next
        if (!autoNextEnabled) return
        val tap = tapScheduler(next, epoch)
        when (next) {
            AutoNextStage.GAME_OVER_CONFIRMING -> scheduleGameOverConfirmSequence(tap)
            AutoNextStage.LOBBY_MATCHING -> scheduleLobbyMatchSequence(tap)
            else -> Unit
        }
    }

    fun onDisconnected(): Unit = synchronized(gestures) {
        stage = AutoNextStage.IDLE
        cancelAllPending()
    }
    /** 切牌点击：雀魂端需双击/点击选中并打出目标手牌，含摸切右侧间隙处理 */
    private fun scheduleDiscardTile(targetTile: String, handTiles: List<String>, delayMs: Long, tap: TapScheduler) {
        val idx = discardSlot(targetTile, handTiles) ?: run {
            Log.d(TAG, "Skipping discard: target has no hand slot")
            return
        }
        val isLastTsumo = (handTiles.size % 3 == 2) && (idx == handTiles.lastIndex)
        val lx = MobileConfig.Coords16x9.TEHAI_X[idx] +
            if (isLastTsumo) MobileConfig.Coords16x9.TSUMO_GAP_X else 0f
        val ly = MobileConfig.Coords16x9.TEHAI_Y

        tap(lx, ly, delayMs)
        tap(lx, ly, delayMs + MobileConfig.HumanTouch.DOUBLE_TAP_GAP_MS)
    }

    private fun scheduleGameOverConfirmSequence(tap: TapScheduler) {
        val step = MobileConfig.HumanTouch.AUTO_NEXT_STEP_DELAY_MS
        val confirm = MobileConfig.Coords16x9.GAMEOVER_CONFIRM
        val bond = MobileConfig.Coords16x9.GAMEOVER_BOND_GIFT
        // 依次推进结算确认 -> 羁绊/礼盒弹窗 -> 返回大厅确认
        tap(confirm.first, confirm.second, step)
        tap(bond.first, bond.second, step * 2)
        tap(confirm.first, confirm.second, step * 3)
        tap(confirm.first, confirm.second, step * 4)
    }

    private fun scheduleLobbyMatchSequence(tap: TapScheduler) {
        val step = MobileConfig.HumanTouch.AUTO_NEXT_STEP_DELAY_MS
        val ranked = MobileConfig.Coords16x9.LOBBY_RANKED_MENU
        val level = MobileConfig.Coords16x9.LOBBY_LEVELS.getOrElse(autoNextLevelIndex) {
            MobileConfig.Coords16x9.LOBBY_LEVELS[2]
        }
        val mode = MobileConfig.Coords16x9.LOBBY_MODES.getOrElse(autoNextModeIndex) {
            MobileConfig.Coords16x9.LOBBY_MODES[1]
        }
        tap(ranked.first, ranked.second, step)
        tap(level.first, level.second, step * 2)
        tap(mode.first, mode.second, step * 3)
    }

    private fun tapScheduler(
        expectedStage: AutoNextStage,
        epoch: Long,
        turn: TurnState? = null
    ): TapScheduler = { x, y, delay ->
        gestures.schedule(epoch, delay, rng.nextLong(MobileConfig.HumanTouch.TOUCH_HOLD_MIN_MS,
            MobileConfig.HumanTouch.TOUCH_HOLD_MAX_MS), { logicToPixel(x, y) }, expectedStage == AutoNextStage.IN_GAME) {
            !activity.isFinishing && !activity.isDestroyed && webView.isAttachedToWindow &&
                webView.width > 0 && webView.height > 0 &&
                permitsTouch(expectedStage, stage, autoPlayEnabled, autoNextEnabled, turn, currentTurn())
        }
    }

    private fun dispatchTouch(action: Int, down: TouchQueue.Down) {
        val event = MotionEvent.obtain(down.time, SystemClock.uptimeMillis(), action, down.x, down.y, 0)
        syntheticEvent = event
        try {
            webView.dispatchTouchEvent(event)
        } finally {
            syntheticEvent = null
            event.recycle()
        }
    }
    private fun updateKeepScreenOn() {
        activity.runOnUiThread {
            if (autoPlayEnabled || autoNextEnabled) {
                activity.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            } else {
                activity.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }
    }

    fun cancelAllPending() {
        invalidateGestures()
    }

    private fun invalidateGestures(): Long =
        gestures.invalidate(::onUiThread)

    private fun onUiThread(cleanup: () -> Unit) {
        if (Looper.myLooper() == mainHandler.looper) cleanup()
        else mainHandler.postAtFrontOfQueue { cleanup() }
    }

    companion object {
        private const val TAG = "WebViewAutoTouch"
    }
}

internal fun discardSlot(target: String, hand: List<String>): Int? =
    hand.indexOf(target).takeIf { it in MobileConfig.Coords16x9.TEHAI_X.indices }

private typealias TapScheduler = (Float, Float, Long) -> Unit

internal fun permitsTouch(
    expected: WebViewAutoTouch.AutoNextStage, actual: WebViewAutoTouch.AutoNextStage,
    play: Boolean, next: Boolean, turn: WebViewAutoTouch.TurnState?, live: WebViewAutoTouch.TurnState?
): Boolean {
    if (expected != actual || live?.recoveryIncomplete == true) return false
    return when (expected) {
        WebViewAutoTouch.AutoNextStage.IN_GAME -> play && turn != null && turn.actionable() && turn == live
        WebViewAutoTouch.AutoNextStage.GAME_OVER_CONFIRMING, WebViewAutoTouch.AutoNextStage.LOBBY_MATCHING -> next
        WebViewAutoTouch.AutoNextStage.IDLE -> false
    }
}

internal class TouchQueue(
    private val post: (Runnable, Long) -> Unit,
    private val remove: (Runnable) -> Unit,
    private val now: () -> Long,
    private val dispatch: (Int, Down) -> Unit
) {
    data class Down(val epoch: Long, val time: Long, val x: Float, val y: Float)

    private class Tap(
        val due: Long, val hold: Long, val point: () -> Pair<Float, Float>, val valid: () -> Boolean
    )
    private data class Press(val down: Down, val tap: Tap)

    private val gameplay = linkedSetOf<Tap>()
    private val actionEpoch = AtomicLong()
    val epoch: Long get() = actionEpoch.get()
    private val pending = mutableSetOf<Runnable>()
    private var activeDownState: Press? = null

    @Synchronized
    private fun enqueue(token: Long, delay: Long, block: () -> Unit) {
        if (token != epoch) return
        val task = object : Runnable {
            override fun run() = synchronized(this@TouchQueue) {
                if (pending.remove(this) && token == epoch) block()
            }
        }
        pending.add(task)
        post(task, delay)
    }

    @Synchronized
    fun schedule(token: Long, delay: Long, hold: Long, point: () -> Pair<Float, Float>,
                 isGameplay: Boolean, valid: () -> Boolean) {
        if (token != epoch) return
        val tap = Tap(now() + delay, hold, point, valid)
        if (isGameplay) gameplay.add(tap)
        arm(token, tap, delay)
    }

    private fun arm(token: Long, tap: Tap, delay: Long) {
        enqueue(token, delay) {
            if (!tap.valid()) {
                gameplay.remove(tap)
                return@enqueue
            }
            finish(MotionEvent.ACTION_CANCEL)
            val (x, y) = tap.point()
            val down = Down(token, now(), x, y)
            activeDownState = Press(down, tap)
            dispatch(MotionEvent.ACTION_DOWN, down)
            enqueue(token, tap.hold) {
                if (activeDownState?.down === down) {
                    finish(if (tap.valid()) MotionEvent.ACTION_UP else MotionEvent.ACTION_CANCEL)
                }
            }
        }
    }

    private fun finish(action: Int) {
        val press = activeDownState ?: return
        activeDownState = null
        // A stale press may already have a replacement registered under the new epoch.
        if (press.down.epoch == epoch) gameplay.remove(press.tap)
        dispatch(action, press.down)
    }

    fun cancelAutoNext(stage: WebViewAutoTouch.AutoNextStage, onUi: (() -> Unit) -> Unit) =
        reset(stage == WebViewAutoTouch.AutoNextStage.IN_GAME, onUi)

    fun invalidate(onUi: (() -> Unit) -> Unit): Long = reset(false, onUi)

    @Synchronized
    private fun reset(resumeGameplay: Boolean, onUi: (() -> Unit) -> Unit): Long {
        val newEpoch = actionEpoch.incrementAndGet()
        pending.forEach(remove)
        pending.clear()
        val replay = if (resumeGameplay) gameplay.sortedBy { it.due } else emptyList()
        if (!resumeGameplay) gameplay.clear()
        onUi {
            synchronized(this) {
                if (activeDownState?.down?.epoch != epoch) finish(MotionEvent.ACTION_CANCEL)
                if (newEpoch == epoch) {
                    val start = now()
                    var earliest = start
                    for (tap in replay) {
                        if (tap.valid()) {
                            val due = maxOf(tap.due, earliest)
                            arm(newEpoch, tap, due - start)
                            // Leave time for a fresh UP even if multiple old deadlines have passed.
                            earliest = due + tap.hold + 1
                        } else {
                            gameplay.remove(tap)
                        }
                    }
                }
            }
        }
        return newEpoch
    }
}
