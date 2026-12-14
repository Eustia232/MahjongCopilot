package com.mahjongcopilot.mobile

import android.app.Activity
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.MotionEvent
import android.view.WindowManager
import android.webkit.WebView
import kotlin.random.Random

/**
 * 端侧拟人自动触控与自动续局状态机（零无障碍依赖，原生 `WebView.dispatchTouchEvent`）
 *
 * 核心特性：
 * 1. **居中最大 16:9 Letterbox 视口换算**：自动扣除 19.5:9 / 20:9 全面屏左右黑边或折叠屏上下黑边，
 *    将 `MobileConfig.Coords16x9` 逻辑坐标精确映射到 WebView 渲染像素坐标；
 * 2. **拟人化触控**：内置思考延迟、按压时长随机分布与微小落点抖动；
 * 3. **防息屏控制**：按自动托管状态动态开关 `FLAG_KEEP_SCREEN_ON`；
 * 4. **基于 `liqi` 协议的自动续局状态机**：在收到 `NotifyGameEndResult` / 大厅响应后自动推进确认结算与匹配下一局。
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

    @Volatile
    var autoPlayEnabled: Boolean = false
        set(value) {
            field = value
            updateKeepScreenOn()
        }

    @Volatile
    var autoNextEnabled: Boolean = false
        set(value) {
            field = value
            updateKeepScreenOn()
        }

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

    /** 根据 AI 策略决策调度拟人化点击（支持普通切牌、立直跟切 `reach_dahai`、鸣牌/杠/和牌） */
    fun executeDecision(
        decision: PolicyOnnxRunner.PolicyDecision,
        handTiles: List<String>,
        availableButtons: List<String>,
        policyRunner: PolicyOnnxRunner
    ) {
        if (!autoPlayEnabled) return
        val thinkDelay = rng.nextLong(
            MobileConfig.HumanTouch.MIN_THINK_DELAY_MS,
            MobileConfig.HumanTouch.MAX_THINK_DELAY_MS
        )

        when (decision.actionType) {
            "dahai" -> {
                val tile = decision.tile ?: return
                scheduleDiscardTile(tile, handTiles, thinkDelay)
            }
            "reach" -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, "reach")
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[1] }
                scheduleTap(btnCoord.first, btnCoord.second, thinkDelay)
                // 立直按钮按下后，延迟跟切最优宣言牌
                val followTile = decision.reachDahaiTile
                if (!followTile.isNullOrEmpty()) {
                    scheduleDiscardTile(
                        followTile,
                        handTiles,
                        thinkDelay + MobileConfig.HumanTouch.MIN_THINK_DELAY_MS
                    )
                }
            }
            "ankan", "kakan" -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, decision.actionType)
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[1] }
                scheduleTap(btnCoord.first, btnCoord.second, thinkDelay)
                // 多杠候选时补点居中候选槽位
                val midKan = MobileConfig.Coords16x9.CANDIDATES_KAN[MobileConfig.Coords16x9.CANDIDATES_KAN.size / 2]
                scheduleTap(midKan.first, midKan.second, thinkDelay + MobileConfig.HumanTouch.MIN_THINK_DELAY_MS)
            }
            else -> {
                val slot = policyRunner.resolveButtonSlotIndex(availableButtons, decision.actionType)
                val btnCoord = MobileConfig.Coords16x9.BUTTONS.getOrElse(slot) { MobileConfig.Coords16x9.BUTTONS[0] }
                scheduleTap(btnCoord.first, btnCoord.second, thinkDelay)
            }
        }
    }

    /** 协议状态机回调：由 `LiqiDecoder` 驱动大厅与结算自动续局 */
    fun onLifecycleHint(hint: LiqiDecoder.GameLifecycleHint) {
        when (hint) {
            LiqiDecoder.GameLifecycleHint.GAME_STARTED -> {
                stage = AutoNextStage.IN_GAME
            }
            LiqiDecoder.GameLifecycleHint.GAME_ENDED,
            LiqiDecoder.GameLifecycleHint.GAME_TERMINATED -> {
                stage = AutoNextStage.GAME_OVER_CONFIRMING
                if (autoNextEnabled) {
                    scheduleGameOverConfirmSequence()
                }
            }
            LiqiDecoder.GameLifecycleHint.IN_LOBBY -> {
                stage = AutoNextStage.LOBBY_MATCHING
                if (autoNextEnabled) {
                    scheduleLobbyMatchSequence()
                }
            }
        }
    }

    /** 切牌点击：雀魂端需双击/点击选中并打出目标手牌，含摸切右侧间隙处理 */
    private fun scheduleDiscardTile(targetTile: String, handTiles: List<String>, delayMs: Long) {
        if (handTiles.isEmpty()) return
        val idx = handTiles.indexOf(targetTile).takeIf { it >= 0 } ?: (handTiles.size - 1)
        val safeIdx = idx.coerceIn(0, MobileConfig.Coords16x9.TEHAI_X.lastIndex)
        val isLastTsumo = (handTiles.size % 3 == 2) && (idx == handTiles.lastIndex)
        val lx = MobileConfig.Coords16x9.TEHAI_X[safeIdx] +
            if (isLastTsumo) MobileConfig.Coords16x9.TSUMO_GAP_X else 0f
        val ly = MobileConfig.Coords16x9.TEHAI_Y

        scheduleTap(lx, ly, delayMs)
        scheduleTap(lx, ly, delayMs + MobileConfig.HumanTouch.DOUBLE_TAP_GAP_MS)
    }

    private fun scheduleGameOverConfirmSequence() {
        val step = MobileConfig.HumanTouch.AUTO_NEXT_STEP_DELAY_MS
        val confirm = MobileConfig.Coords16x9.GAMEOVER_CONFIRM
        val bond = MobileConfig.Coords16x9.GAMEOVER_BOND_GIFT
        // 依次推进结算确认 -> 羁绊/礼盒弹窗 -> 返回大厅确认
        scheduleTap(confirm.first, confirm.second, step)
        scheduleTap(bond.first, bond.second, step * 2)
        scheduleTap(confirm.first, confirm.second, step * 3)
        scheduleTap(confirm.first, confirm.second, step * 4)
    }

    private fun scheduleLobbyMatchSequence() {
        val step = MobileConfig.HumanTouch.AUTO_NEXT_STEP_DELAY_MS
        val ranked = MobileConfig.Coords16x9.LOBBY_RANKED_MENU
        val level = MobileConfig.Coords16x9.LOBBY_LEVELS.getOrElse(autoNextLevelIndex) {
            MobileConfig.Coords16x9.LOBBY_LEVELS[2]
        }
        val mode = MobileConfig.Coords16x9.LOBBY_MODES.getOrElse(autoNextModeIndex) {
            MobileConfig.Coords16x9.LOBBY_MODES[1]
        }
        scheduleTap(ranked.first, ranked.second, step)
        scheduleTap(level.first, level.second, step * 2)
        scheduleTap(mode.first, mode.second, step * 3)
    }

    /** 调度单次拟人触摸（`ACTION_DOWN` + 随机按压时长 + `ACTION_UP`） */
    fun scheduleTap(lx: Float, ly: Float, delayMs: Long) {
        mainHandler.postDelayed({
            if (webView.width <= 0 || webView.height <= 0) return@postDelayed
            val (px, py) = logicToPixel(lx, ly, withJitter = true)
            dispatchSyntheticTap(px, py)
        }, delayMs.coerceAtLeast(0L))
    }

    private fun dispatchSyntheticTap(px: Float, py: Float) {
        val downTime = SystemClock.uptimeMillis()
        val holdMs = rng.nextLong(
            MobileConfig.HumanTouch.TOUCH_HOLD_MIN_MS,
            MobileConfig.HumanTouch.TOUCH_HOLD_MAX_MS
        )
        val downEvent = MotionEvent.obtain(downTime, downTime, MotionEvent.ACTION_DOWN, px, py, 0)
        webView.dispatchTouchEvent(downEvent)
        downEvent.recycle()

        mainHandler.postDelayed({
            val upTime = SystemClock.uptimeMillis()
            val upEvent = MotionEvent.obtain(downTime, upTime, MotionEvent.ACTION_UP, px, py, 0)
            webView.dispatchTouchEvent(upEvent)
            upEvent.recycle()
        }, holdMs)
        Log.d(TAG, "dispatchSyntheticTap: (${px.toInt()}, ${py.toInt()})")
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
        mainHandler.removeCallbacksAndMessages(null)
    }

    companion object {
        private const val TAG = "WebViewAutoTouch"
    }
}
