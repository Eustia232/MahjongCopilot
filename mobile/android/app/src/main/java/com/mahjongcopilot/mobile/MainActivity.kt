package com.mahjongcopilot.mobile

import android.annotation.SuppressLint
import android.content.Context
import android.content.SharedPreferences
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.abs

/**
 * MahjongCopilot Android 主入口 Activity（端侧离线闭环版）
 *
 * 界面层级架构：
 * 1. **底层全屏游戏 WebView**：加载雀魂页面，并在首包前通过 `WebViewCompat.addDocumentStartJavaScript()`
 *    注入 `assets/liqi_ws_hook.js`，实现严格单调序号 FIFO 保序抓包；
 * 2. **右侧可上下拖动半透明悬浮小药丸**：高 DPI 防抖动阈值 + 明确 elevation + 按下态反馈，轻点展开右侧抽屉；
 * 3. **右侧滑出抽屉 + 半透明空白遮罩**：自定义 `SwipeCloseDrawerLayout` 拦截明显水平右滑收起，
 *    顶部附带滑动把手条，抽屉内嵌仓库共享前端 `assets/web/index.html` 与 `window.AndroidBridge`；
 * 4. **零 ANR 异步模型加载 + 不可变线程安全状态快照 + 全事件实时 BeliefNet 读牌雷达**。
 */
class MainActivity : AppCompatActivity() {

    /** P1-2: 不可变运行时对局快照，消除 inferenceExecutor 与 WebView JavaBridge 线程数据竞争 */
    private data class RuntimeSnapshot(
        val handTiles: List<String> = emptyList(),
        val roundMeta: LiqiDecoder.RoundMeta = LiqiDecoder.RoundMeta(),
        val mySeat: Int = -1,
        val recoveryIncomplete: Boolean = false,
        val turn: WebViewAutoTouch.TurnState? = null,
        val summaryJson: JSONObject? = null,
        val decision: PolicyOnnxRunner.PolicyDecision? = null,
        val beliefJson: JSONObject? = null
    )

    private lateinit var prefs: SharedPreferences
    private lateinit var rootContainer: FrameLayout
    private lateinit var gameWebView: WebView
    private lateinit var scrimView: View
    private lateinit var drawerContainer: SwipeCloseDrawerLayout
    private lateinit var panelWebView: WebView
    private lateinit var floatingPill: TextView

    private lateinit var liqiDecoder: LiqiDecoder
    private lateinit var autoTouch: WebViewAutoTouch

    // P1-1: 后台单线程异步初始化双 ONNX 模型，避免主线程阻塞 ANR
    private val modelLoadExecutor = Executors.newSingleThreadExecutor()
    private val beliefRunnerRef = AtomicReference<BeliefOnnxRunner?>(null)
    private val policyRunnerRef = AtomicReference<PolicyOnnxRunner?>(null)
    @Volatile private var botLoading: Boolean = true

    private var encoder: NativeEncoder? = null
    private val protocolExecutor = Executors.newSingleThreadExecutor()
    private val inferenceExecutor = Executors.newSingleThreadExecutor()

    // P1-2: 线程安全状态快照与 UI 偏好
    private val runtimeSnapshot = AtomicReference(RuntimeSnapshot())
    private val stateSnapshot = AtomicReference<String>(buildInitialStateJson())
    @Volatile private var uiTheme: String = "linear"
    @Volatile private var uiColorMode: String = "dark"
    @Volatile private var uiShowTooltips: Boolean = false
    @Volatile private var enableOverlay: Boolean = true
    @Volatile private var enableBeliefRadar: Boolean = true
    @Volatile private var enableBeliefOverlay: Boolean = true
    @Volatile private var overlayFollowTheme: Boolean = false
    @Volatile private var drawerOpen: Boolean = false

    private var drawerWidthPx: Int = 0

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableImmersiveFullscreen()

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        loadPersistedSettings()

        liqiDecoder = LiqiDecoder(applicationContext)

        buildUiHierarchy()
        autoTouch = WebViewAutoTouch(this, gameWebView).apply {
            currentTurn = { runtimeSnapshot.get().turn }
            applyPersistedAutoTouchSettings(this)
        }
        refreshStateSnapshot()

        // P1-1: 异步加载双 ONNX 模型（cacheDir 路径加载防 OOM），加载完无缝刷新 UI 状态
        startAsyncModelLoading()

        setupGameWebView()
        setupPanelWebView()
    }

    override fun onDestroy() {
        autoTouch.cancelAllPending()
        protocolExecutor.execute {
            inferenceExecutor.execute {
                encoder?.close()
                modelLoadExecutor.execute {
                    beliefRunnerRef.getAndSet(null)?.close()
                    policyRunnerRef.getAndSet(null)?.close()
                }
                modelLoadExecutor.shutdown()
            }
            inferenceExecutor.shutdown()
        }
        protocolExecutor.shutdown()
        gameWebView.destroy()
        panelWebView.destroy()
        super.onDestroy()
    }

    private fun startAsyncModelLoading() {
        botLoading = true
        refreshStateSnapshot()
        val appCtx = applicationContext
        modelLoadExecutor.execute {
            try {
                Log.i(TAG, "后台开始加载 BeliefNet 与 Policy ONNX 模型...")
                val belief = BeliefOnnxRunner(appCtx)
                beliefRunnerRef.set(belief)
                val policy = PolicyOnnxRunner(appCtx)
                policyRunnerRef.set(policy)
                Log.i(
                    TAG,
                    "后台模型加载完成: belief=${belief.isAvailable}, policy=${policy.isAvailable}"
                )
            } catch (e: Exception) {
                Log.e(TAG, "后台模型加载异常: ${e.message}")
            } finally {
                botLoading = false
                refreshStateSnapshot()
            }
        }
    }

    private fun enableImmersiveFullscreen() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.hide(WindowInsetsCompat.Type.systemBars())
        controller.systemBarsBehavior =
            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun buildUiHierarchy() {
        rootContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
        }

        // 1. 底层全屏雀魂 WebView
        gameWebView = WebView(this)
        rootContainer.addView(
            gameWebView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        )

        // 2. 抽屉空白区遮罩（点击收起抽屉，明确高 elevation 防止被游戏 WebView 遮挡）
        scrimView = View(this).apply {
            setBackgroundColor(Color.parseColor("#66000000"))
            visibility = View.GONE
            elevation = dp(24).toFloat()
            isClickable = true
            setOnClickListener { setDrawerVisible(false) }
        }
        rootContainer.addView(
            scrimView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        )

        // 3. 右侧控制台抽屉（响应式宽度，横竖屏均不溢出；支持水平右滑收起与顶部把手条）
        val screenWidth = resources.displayMetrics.widthPixels
        drawerWidthPx = minOf(
            dp(MobileConfig.OverlayUi.DRAWER_MIN_WIDTH_DP),
            (screenWidth * 0.82f).toInt()
        ).coerceAtLeast(dp(260))

        drawerContainer = SwipeCloseDrawerLayout(this).apply {
            setBackgroundColor(Color.parseColor("#EE14161D"))
            visibility = View.GONE
            elevation = dp(32).toFloat()
            onSwipeClose = { setDrawerVisible(false) }
        }

        val drawerContent = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }

        // P1-4: 抽屉顶部精致滑动把手条（轻点或右滑均可收起）
        val handleBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(6), dp(12), dp(6))
            setBackgroundColor(Color.parseColor("#FF1B1F2A"))
            isClickable = true
            isFocusable = true
            setOnClickListener { setDrawerVisible(false) }
        }
        val handlePill = View(this).apply {
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dp(3).toFloat()
                setColor(Color.parseColor("#88A8B5CC"))
            }
        }
        val handleLabel = TextView(this).apply {
            text = "  右滑或点此收起控制台 ❯"
            textSize = 11f
            setTextColor(Color.parseColor("#B8C4DC"))
        }
        handleBar.addView(handlePill, LinearLayout.LayoutParams(dp(28), dp(4)))
        handleBar.addView(
            handleLabel,
            LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        )
        drawerContent.addView(
            handleBar,
            LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        )

        panelWebView = WebView(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
        }
        drawerContent.addView(
            panelWebView,
            LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
        )

        drawerContainer.addView(
            drawerContent,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        )

        rootContainer.addView(
            drawerContainer,
            FrameLayout.LayoutParams(drawerWidthPx, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.END)
        )

        // 4. P0-6: 侧边常驻可上下拖动半透明悬浮小药丸（高 elevation + 可点击 + 明确描边与按压反馈）
        floatingPill = TextView(this).apply {
            text = "AI"
            textSize = 14f
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
            alpha = MobileConfig.OverlayUi.PILL_ALPHA
            elevation = dp(36).toFloat()
            isClickable = true
            isFocusable = true
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadii = floatArrayOf(
                    dp(22).toFloat(), dp(22).toFloat(),
                    0f, 0f,
                    0f, 0f,
                    dp(22).toFloat(), dp(22).toFloat()
                )
                setColor(Color.parseColor("#DD1E2636"))
                setStroke(dp(1) + 1, Color.parseColor("#AA8AB4F8"))
            }
        }
        val pillLp = FrameLayout.LayoutParams(
            dp(MobileConfig.OverlayUi.PILL_WIDTH_DP),
            dp(MobileConfig.OverlayUi.PILL_HEIGHT_DP),
            Gravity.END or Gravity.CENTER_VERTICAL
        )
        installPillDragAndTap(floatingPill)
        rootContainer.addView(floatingPill, pillLp)
        floatingPill.bringToFront()

        setContentView(rootContainer)
    }

    /**
     * P0-6: 悬浮小药丸触控处理
     * - 采用 `maxOf(ViewConfiguration.scaledTouchSlop, dp(16))` 兼容高 DPI 真机点击抖动；
     * - 提供按下态高亮反馈（`alpha = 0.78f -> 1.0f`）；
     * - 未超拖动阈值时显式调用 `performClick()` 展开右侧控制台抽屉。
     */
    @SuppressLint("ClickableViewAccessibility")
    private fun installPillDragAndTap(pill: View) {
        var downRawX = 0f
        var downRawY = 0f
        var startTranslationY = 0f
        var moved = false
        val systemSlop = ViewConfiguration.get(this).scaledTouchSlop
        val effectiveSlop = maxOf(systemSlop, dp(16))

        pill.setOnClickListener {
            Log.i(TAG, "点击悬浮小药丸 -> 切换抽屉 drawerOpen=$drawerOpen -> ${!drawerOpen}")
            setDrawerVisible(!drawerOpen)
        }

        pill.setOnTouchListener { v, event ->
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    downRawX = event.rawX
                    downRawY = event.rawY
                    startTranslationY = v.translationY
                    moved = false
                    v.alpha = 1.0f
                    v.parent?.requestDisallowInterceptTouchEvent(true)
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    val dx = event.rawX - downRawX
                    val dy = event.rawY - downRawY
                    if (abs(dx) > effectiveSlop || abs(dy) > effectiveSlop) {
                        moved = true
                    }
                    if (moved) {
                        val maxOffset = (rootContainer.height / 2f - v.height).coerceAtLeast(0f)
                        v.translationY = (startTranslationY + dy).coerceIn(-maxOffset, maxOffset)
                    }
                    true
                }
                MotionEvent.ACTION_UP -> {
                    v.alpha = MobileConfig.OverlayUi.PILL_ALPHA
                    if (!moved) {
                        v.performClick()
                    }
                    true
                }
                MotionEvent.ACTION_CANCEL -> {
                    v.alpha = MobileConfig.OverlayUi.PILL_ALPHA
                    true
                }
                else -> false
            }
        }
    }

    /** P0-6: 展开/收起右侧抽屉（显式 bringToFront + 复位 translationX + 平滑动画 + 日志埋点） */
    private fun setDrawerVisible(visible: Boolean) {
        drawerOpen = visible
        Log.i(TAG, "setDrawerVisible(visible=$visible, drawerWidthPx=$drawerWidthPx)")
        drawerContainer.animate().cancel()

        if (visible) {
            refreshStateSnapshot()
            scrimView.visibility = View.VISIBLE
            drawerContainer.visibility = View.VISIBLE
            floatingPill.visibility = View.GONE

            // 显式置顶并复位位移，杜绝硬件加速 WebView 遮挡或残余 translationX 卡死
            scrimView.bringToFront()
            drawerContainer.bringToFront()
            drawerContainer.translationX = drawerWidthPx.toFloat()
            drawerContainer.requestLayout()
            drawerContainer.animate()
                .translationX(0f)
                .setDuration(180L)
                .withEndAction { drawerContainer.translationX = 0f }
                .start()
        } else {
            scrimView.visibility = View.GONE
            drawerContainer.translationX = 0f
            drawerContainer.visibility = View.GONE
            floatingPill.visibility = View.VISIBLE
            floatingPill.bringToFront()
        }
    }

    /**
     * P1-4: 支持水平右滑拦截收起的抽屉容器
     * 仅在明确水平右滑（`dx > touchSlop && dx > abs(dy) * 1.5f`）时拦截事件，
     * 不干扰内部 `panelWebView` 纵向滚动与手牌横向滑动。
     */
    private class SwipeCloseDrawerLayout(context: Context) : FrameLayout(context) {
        var onSwipeClose: (() -> Unit)? = null

        private val touchSlop = ViewConfiguration.get(context).scaledTouchSlop
        private val closeThreshold = (MobileConfig.OverlayUi.SWIPE_CLOSE_THRESHOLD_DP * context.resources.displayMetrics.density)
        private var downX = 0f
        private var downY = 0f
        private var intercepting = false

        override fun onInterceptTouchEvent(ev: MotionEvent): Boolean {
            when (ev.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    downX = ev.rawX
                    downY = ev.rawY
                    intercepting = false
                }
                MotionEvent.ACTION_MOVE -> {
                    val dx = ev.rawX - downX
                    val dy = ev.rawY - downY
                    if (dx > touchSlop && dx > abs(dy) * 1.5f) {
                        intercepting = true
                        return true
                    }
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    intercepting = false
                }
            }
            return super.onInterceptTouchEvent(ev)
        }

        @SuppressLint("ClickableViewAccessibility")
        override fun onTouchEvent(event: MotionEvent): Boolean {
            if (!intercepting) return super.onTouchEvent(event)
            when (event.actionMasked) {
                MotionEvent.ACTION_MOVE -> {
                    val dx = (event.rawX - downX).coerceAtLeast(0f)
                    translationX = dx
                    return true
                }
                MotionEvent.ACTION_UP -> {
                    val dx = event.rawX - downX
                    intercepting = false
                    if (dx > closeThreshold) {
                        translationX = 0f
                        onSwipeClose?.invoke()
                    } else {
                        animate().translationX(0f).setDuration(120L).start()
                    }
                    return true
                }
                MotionEvent.ACTION_CANCEL -> {
                    intercepting = false
                    animate().translationX(0f).setDuration(120L).start()
                    return true
                }
            }
            return super.onTouchEvent(event)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupGameWebView() {
        gameWebView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            useWideViewPort = true
            loadWithOverviewMode = true
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
        }
        gameWebView.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                super.onPageStarted(view, url, favicon)
                autoTouch.onDisconnected()
                if (!protocolExecutor.isShutdown) protocolExecutor.execute {
                    gameSocketId?.let { processWsFrame(it, "CLOSE", "") }
                }
            }
        }
        gameWebView.webChromeClient = WebChromeClient()
        gameWebView.addJavascriptInterface(WsHookBridge(), "AndroidWsHook")

        // 首包前注入 WebSocket Hook（严格对齐防乱序契约）
        val hookJs = runCatching {
            assets.open(MobileConfig.WS_HOOK_ASSET_PATH).bufferedReader().use { it.readText() }
        }.getOrNull()

        if (!hookJs.isNullOrBlank() &&
            WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)
        ) {
            WebViewCompat.addDocumentStartJavaScript(gameWebView, hookJs, setOf("*"))
            Log.i(TAG, "已通过 addDocumentStartJavaScript 注入首包前 liqi_ws_hook.js")
        } else {
            Log.w(TAG, "当前 WebView 不支持 DOCUMENT_START_SCRIPT 或脚本缺失")
        }

        gameWebView.loadUrl(MobileConfig.DEFAULT_MAJSOUL_URL)
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Suppress("DEPRECATION")
    private fun setupPanelWebView() {
        panelWebView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = true
            allowContentAccess = true
            allowFileAccessFromFileURLs = true
            allowUniversalAccessFromFileURLs = true
        }
        panelWebView.webViewClient = WebViewClient()
        panelWebView.webChromeClient = WebChromeClient()
        panelWebView.addJavascriptInterface(AndroidUiBridge(), "AndroidBridge")
        panelWebView.loadUrl(MobileConfig.CONTROL_PANEL_ASSET_URL)
    }

    /** 底层游戏 WebView 的 WebSocket 帧接收桥接（严格单线程保序消费） */
    private var gameSocketId: Long? = null
    private var encoderFailed = false

    inner class WsHookBridge {
        @JavascriptInterface
        fun onWsFrame(seq: Long, direction: String, socketId: Long, base64Payload: String) {
            if (protocolExecutor.isShutdown) return
            protocolExecutor.execute {
                processWsFrame(socketId, direction, base64Payload)
            }
        }
    }

    private fun processWsFrame(socketId: Long, direction: String, base64Payload: String) {
        if (direction == "CLOSE") {
            if (socketId == gameSocketId) {
                gameSocketId = null
                liqiDecoder.onDisconnect()
                autoTouch.onDisconnected()
                runtimeSnapshot.set(RuntimeSnapshot(recoveryIncomplete = true))
                refreshStateSnapshot()
            }
            return
        }
        val decoded = liqiDecoder.decodeBase64Frame(base64Payload, socketId) ?: return
        val sessionRequest = decoded.msgType == LiqiDecoder.MsgType.REQ &&
            decoded.method in setOf(".lq.FastTest.authGame", ".lq.FastTest.enterGame", ".lq.FastTest.syncGame")
        if (sessionRequest || decoded.handTilesSnapshot != null) gameSocketId = socketId
        if (!sessionRequest && decoded.handTilesSnapshot == null && decoded.lifecycleHint == null) return

        val previous = runtimeSnapshot.get()
        val hint = decoded.lifecycleHint
        val outside = hint == LiqiDecoder.GameLifecycleHint.IN_LOBBY ||
            hint == LiqiDecoder.GameLifecycleHint.GAME_ENDED || hint == LiqiDecoder.GameLifecycleHint.GAME_TERMINATED
        val incomplete = !outside && (sessionRequest || decoded.recoveryIncomplete)
        val hand = if (outside || sessionRequest) emptyList() else decoded.handTilesSnapshot.orEmpty()
        val rebuilding = !outside && decoded.seatUpdate != null && decoded.mjaiEvents.isNotEmpty()
        val snapshot = RuntimeSnapshot(
            handTiles = hand,
            roundMeta = decoded.roundMetaSnapshot ?: LiqiDecoder.RoundMeta(),
            mySeat = if (outside) -1 else liqiDecoder.mySeat,
            recoveryIncomplete = incomplete || rebuilding
        )
        runtimeSnapshot.set(snapshot)
        if (sessionRequest || incomplete || previous.turn?.let { it.roundId != decoded.roundId || it.step != decoded.step } == true) {
            autoTouch.cancelAllPending()
        }
        if (hint != null) autoTouch.onLifecycleHint(hint)
        else if (decoded.roundId != null && autoTouch.stage != WebViewAutoTouch.AutoNextStage.IN_GAME && !sessionRequest) {
            autoTouch.onLifecycleHint(LiqiDecoder.GameLifecycleHint.GAME_STARTED)
        }
        refreshStateSnapshot()
        if (outside) gameSocketId = null
        val epoch = autoTouch.actionEpoch
        inferenceExecutor.execute { updateEncoder(decoded, snapshot, outside, epoch) }
    }

    private fun updateEncoder(decoded: LiqiDecoder.DecodeResult, snapshot: RuntimeSnapshot, outside: Boolean, epoch: Long) {
        if (outside) {
            encoder?.close()
            encoder = null
            return
        }
        decoded.seatUpdate?.let { seat ->
            encoder?.close()
            encoder = NativeEncoder(seat)
            encoderFailed = false
        }
        if (decoded.recoveryIncomplete || decoded.mjaiEvents.isEmpty()) return
        val activeEncoder = encoder ?: return
        var summary: JSONObject? = null
        var lastEvent: JSONObject? = null
        for (event in decoded.mjaiEvents) {
            lastEvent = JSONObject(event)
            if (lastEvent.optString("type") == "start_kyoku") encoderFailed = false
            if (encoderFailed) continue
            summary = runCatching { JSONObject(activeEncoder.update(event)) }.getOrNull()
            encoderFailed = summary?.optBoolean("ok") != true
        }
        if (runtimeSnapshot.get() !== snapshot) return
        if (encoderFailed) {
            if (runtimeSnapshot.compareAndSet(snapshot, snapshot.copy(recoveryIncomplete = true))) {
                autoTouch.cancelAllPending()
                refreshStateSnapshot()
            }
            return
        }
        val update = summary ?: return
        val type = lastEvent?.optString("type")
        if (type == "end_kyoku" || type == "end_game") {
            runtimeSnapshot.compareAndSet(snapshot, snapshot.copy(recoveryIncomplete = false))
            refreshStateSnapshot()
            return
        }
        val incomplete = decoded.recoveryIncomplete
        val hand = snapshot.handTiles
        val hasOperation = decoded.operationCandidates.any { it.msType > 0 }
        val canAct = mayRecommend(update.optBoolean("can_act") && hasOperation, incomplete, type,
            lastEvent?.optInt("actor", -1) ?: -1, snapshot.mySeat)
        val turn = WebViewAutoTouch.TurnState(decoded.roundId.orEmpty(), decoded.step ?: -1, canAct, incomplete, hand)
        val actionableSnapshot = snapshot.copy(summaryJson = update, turn = turn, recoveryIncomplete = false)
        if (!runtimeSnapshot.compareAndSet(snapshot, actionableSnapshot)) return
        val belief = beliefRunnerRef.get()?.takeIf { enableBeliefRadar && it.isAvailable }?.let { runner ->
            val flags = update.optJSONArray("riichi_declared")
            activeEncoder.encodeObs(false)?.let { obs ->
                runner.inferBeliefJson(obs, BooleanArray(3) { flags?.optBoolean(it + 1) == true }, hand)
            }
        }
        val policy = policyRunnerRef.get()
        val decision = if (canAct && policy?.isAvailable == true && runtimeSnapshot.get() === actionableSnapshot) {
            policy.decide(activeEncoder, update.optBoolean("can_ankan"), update.optBoolean("can_kakan"),
                update.optBoolean("can_daiminkan"), decoded.operationCandidates, decoded.lastDiscardTile)
        } else null
        if (runtimeSnapshot.compareAndSet(actionableSnapshot, actionableSnapshot.copy(decision = decision, beliefJson = belief))) {
            refreshStateSnapshot()
            if (decision != null && policy != null) {
                autoTouch.executeDecision(decision, hand, collectAvailableButtons(update), policy, turn, epoch)
            }
        }
    }

    private fun collectAvailableButtons(summary: JSONObject): List<String> {
        val list = mutableListOf("none")
        if (summary.optBoolean("can_tsumo_agari") || summary.optBoolean("can_ron_agari")) list.add("hora")
        if (summary.optBoolean("can_riichi")) list.add("reach")
        if (summary.optBoolean("can_daiminkan")) list.add("daiminkan")
        if (summary.optBoolean("can_pon")) list.add("pon")
        if (summary.optBoolean("can_ankan")) list.add("ankan")
        if (summary.optBoolean("can_kakan")) list.add("kakan")
        if (summary.optBoolean("can_chi_low") || summary.optBoolean("can_chi_mid") || summary.optBoolean("can_chi_high")) {
            list.add("chi")
        }
        if (summary.optBoolean("can_ryukyoku")) list.add("ryukyoku")
        return list
    }

    /**
     * 控制台抽屉 WebView 的 `window.AndroidBridge`（严格对齐契约第 5 节）
     */
    inner class AndroidUiBridge {
        @JavascriptInterface
        fun getStateJson(): String = stateSnapshot.get()

        @JavascriptInterface
        fun postAction(action: String, payloadJson: String): String {
            val payload = runCatching { JSONObject(payloadJson) }.getOrElse { JSONObject() }
            var ok = true
            when (action) {
                "set_theme" -> {
                    val v = payload.optString("value", uiTheme)
                    if (v in setOf("linear", "wa", "native")) {
                        uiTheme = v
                        persistSettings()
                    }
                }
                "set_color_mode" -> {
                    val v = payload.optString("value", uiColorMode)
                    if (v in setOf("dark", "light", "auto")) {
                        uiColorMode = v
                        persistSettings()
                    }
                }
                "toggle_tooltips" -> {
                    uiShowTooltips = payload.optBoolean("value", !uiShowTooltips)
                    persistSettings()
                }
                "toggle_overlay" -> {
                    enableOverlay = payload.optBoolean("value", !enableOverlay)
                    persistSettings()
                }
                "toggle_belief_radar" -> {
                    enableBeliefRadar = payload.optBoolean("value", !enableBeliefRadar)
                    persistSettings()
                }
                "toggle_belief_overlay" -> {
                    enableBeliefOverlay = payload.optBoolean("value", !enableBeliefOverlay)
                    persistSettings()
                }
                "toggle_overlay_follow_theme" -> {
                    overlayFollowTheme = payload.optBoolean("value", !overlayFollowTheme)
                    persistSettings()
                }
                "toggle_automation", "toggle_auto_play", "auto_play" -> {
                    autoTouch.autoPlayEnabled = payload.optBoolean("value", !autoTouch.autoPlayEnabled)
                    persistSettings()
                }
                "toggle_autojoin", "toggle_auto_next", "auto_join" -> {
                    autoTouch.autoNextEnabled = payload.optBoolean("value", !autoTouch.autoNextEnabled)
                    persistSettings()
                }
                // P1-3: 补齐 save_settings 批量保存并持久化用户修改的开关、延迟与主题设置
                "save_settings" -> {
                    applySettingsPayload(payload)
                    persistSettings()
                }
                "close_drawer" -> runOnUiThread { setDrawerVisible(false) }
                "reload_game" -> runOnUiThread { gameWebView.reload() }
                else -> ok = false
            }
            refreshStateSnapshot()
            return JSONObject().apply {
                put("ok", ok)
                put("action", action)
            }.toString()
        }
    }

    private fun applySettingsPayload(payload: JSONObject) {
        val data = payload.optJSONObject("settings") ?: payload
        data.optString("ui_theme", "").takeIf { it in setOf("linear", "wa", "native") }?.let { uiTheme = it }
        data.optString("ui_color_mode", "").takeIf { it in setOf("dark", "light", "auto") }?.let { uiColorMode = it }
        if (data.has("ui_show_tooltips")) uiShowTooltips = data.optBoolean("ui_show_tooltips", uiShowTooltips)
        if (data.has("enable_overlay")) enableOverlay = data.optBoolean("enable_overlay", enableOverlay)
        if (data.has("enable_belief_radar")) enableBeliefRadar = data.optBoolean("enable_belief_radar", enableBeliefRadar)
        if (data.has("enable_belief_overlay")) enableBeliefOverlay = data.optBoolean("enable_belief_overlay", enableBeliefOverlay)
        if (data.has("overlay_follow_theme")) overlayFollowTheme = data.optBoolean("overlay_follow_theme", overlayFollowTheme)
        if (data.has("enable_automation")) autoTouch.autoPlayEnabled = data.optBoolean("enable_automation", autoTouch.autoPlayEnabled)
        if (data.has("auto_play")) autoTouch.autoPlayEnabled = data.optBoolean("auto_play", autoTouch.autoPlayEnabled)
        if (data.has("auto_join_game")) autoTouch.autoNextEnabled = data.optBoolean("auto_join_game", autoTouch.autoNextEnabled)
        if (data.has("auto_join")) autoTouch.autoNextEnabled = data.optBoolean("auto_join", autoTouch.autoNextEnabled)
        if (data.has("delay_random_lower")) {
            val sec = data.optDouble("delay_random_lower", autoTouch.thinkDelayLowerMs / 1000.0)
            if (sec.isFinite() && sec >= 0.1) {
                autoTouch.thinkDelayLowerMs = (sec * 1000.0).toLong().coerceIn(100L, 10_000L)
            }
        }
        if (data.has("delay_random_upper")) {
            val sec = data.optDouble("delay_random_upper", autoTouch.thinkDelayUpperMs / 1000.0)
            if (sec.isFinite() && sec >= 0.1) {
                autoTouch.thinkDelayUpperMs = (sec * 1000.0).toLong().coerceIn(autoTouch.thinkDelayLowerMs + 50L, 15_000L)
            }
        }
    }

    private fun loadPersistedSettings() {
        uiTheme = prefs.getString("ui_theme", "linear") ?: "linear"
        uiColorMode = prefs.getString("ui_color_mode", "dark") ?: "dark"
        uiShowTooltips = prefs.getBoolean("ui_show_tooltips", false)
        enableOverlay = prefs.getBoolean("enable_overlay", true)
        enableBeliefRadar = prefs.getBoolean("enable_belief_radar", true)
        enableBeliefOverlay = prefs.getBoolean("enable_belief_overlay", true)
        overlayFollowTheme = prefs.getBoolean("overlay_follow_theme", false)
    }

    private fun applyPersistedAutoTouchSettings(touch: WebViewAutoTouch) {
        touch.autoPlayEnabled = prefs.getBoolean("auto_play", false)
        touch.autoNextEnabled = prefs.getBoolean("auto_join", false)
        touch.thinkDelayLowerMs = prefs.getLong("delay_lower_ms", MobileConfig.HumanTouch.MIN_THINK_DELAY_MS)
        touch.thinkDelayUpperMs = prefs.getLong("delay_upper_ms", MobileConfig.HumanTouch.MAX_THINK_DELAY_MS)
    }

    private fun persistSettings() {
        prefs.edit()
            .putString("ui_theme", uiTheme)
            .putString("ui_color_mode", uiColorMode)
            .putBoolean("ui_show_tooltips", uiShowTooltips)
            .putBoolean("enable_overlay", enableOverlay)
            .putBoolean("enable_belief_radar", enableBeliefRadar)
            .putBoolean("enable_belief_overlay", enableBeliefOverlay)
            .putBoolean("overlay_follow_theme", overlayFollowTheme)
            .putBoolean("auto_play", autoTouch.autoPlayEnabled)
            .putBoolean("auto_join", autoTouch.autoNextEnabled)
            .putLong("delay_lower_ms", autoTouch.thinkDelayLowerMs)
            .putLong("delay_upper_ms", autoTouch.thinkDelayUpperMs)
            .apply()
    }

    @Synchronized
    private fun refreshStateSnapshot() {
        val snap = runtimeSnapshot.get()
        val policyAvail = policyRunnerRef.get()?.isAvailable == true
        val beliefAvail = beliefRunnerRef.get()?.isAvailable == true
        val loading = botLoading
        val inGame = autoTouch.stage == WebViewAutoTouch.AutoNextStage.IN_GAME

        val recoveryHint = if (snap.recoveryIncomplete) "对局恢复中，等待完整同步或下一局" else null
        val state = JSONObject().apply {
            // 与 `gui/web_ui.py::build_state_snapshot()` 严格同构的 status/settings/game/reaction 字段
            put("status", JSONObject().apply {
                put("mitm_running", true)
                put("bot_created", policyAvail)
                put("bot_loading", loading)
                put("bot_modes", JSONArray(listOf("4P")))
                put(
                    "bot_info",
                    when {
                        loading -> "Loading ONNX Models..."
                        policyAvail -> "ZC211-B+1-S3 (ORT)"
                        else -> "Verify-Only (No Model)"
                    }
                )
                put("browser_running", true)
                put("client_type", "ANDROID_WEBVIEW")
                put("in_game", inGame)
                put("calculating", false)
                put("syncing", snap.recoveryIncomplete)
                put("recovery_incomplete", snap.recoveryIncomplete)
                put("recovery_hint", recoveryHint ?: JSONObject.NULL)
                put("error", recoveryHint ?: JSONObject.NULL)
            })
            put("settings", JSONObject().apply {
                put("ui_theme", uiTheme)
                put("ui_color_mode", uiColorMode)
                put("ui_show_tooltips", uiShowTooltips)
                put("enable_overlay", enableOverlay)
                put("enable_belief_radar", enableBeliefRadar)
                put("enable_belief_overlay", enableBeliefOverlay)
                put("overlay_follow_theme", overlayFollowTheme)
                put("enable_lan_companion", false)
                put("enable_automation", autoTouch.autoPlayEnabled)
                put("auto_join_game", autoTouch.autoNextEnabled)
                put("auto_play", autoTouch.autoPlayEnabled)
                put("auto_join", autoTouch.autoNextEnabled)
                put("mitm_port", 0)
                put("model_file", "zc211_bplus1_S3_fp16.onnx")
                put("delay_random_lower", autoTouch.thinkDelayLowerMs / 1000.0)
                put("delay_random_upper", autoTouch.thinkDelayUpperMs / 1000.0)
            })
            put("models", JSONArray().apply {
                put(JSONObject().apply {
                    put("name", "zc211_bplus1_S3_fp16.onnx")
                    put("badge", if (policyAvail) "ORT" else if (loading) "LOAD" else "NONE")
                    put("size_mb", 21.0)
                })
            })
            put("meta", JSONObject().apply {
                put("platform", JSONObject().apply {
                    put("os", "android")
                    put("device", "onnxruntime-arm64")
                    put("lan_enabled", false)
                    put("lan_pin", JSONObject.NULL)
                    put("capabilities", JSONObject().apply {
                        put("automation", true)
                        put("auto_join", true)
                        put("browser_control", true)
                        put("overlay", true)
                        put("proxinject", false)
                        put("belief_radar", beliefAvail)
                        put("policy_model", policyAvail)
                        put("native_encoder", NativeEncoder.isNativeLoaded)
                    })
                })
            })
            put("game", buildGameJson(snap))
            put("reaction", buildReactionJson(snap))
            put("belief", if (enableBeliefRadar && snap.beliefJson != null) snap.beliefJson else JSONObject.NULL)
            // 保留旧字段兼容外部探测
            put("hand", JSONArray(snap.handTiles))
            put("decision", buildDecisionJson(snap))
            put("game_stage", autoTouch.stage.name)
        }
        stateSnapshot.set(state.toString())
    }

    /** 构造与 `gui/web/index.html::renderHandIfChanged` 同构的 `game` 对象（使用真实局况字段） */
    private fun buildGameJson(snap: RuntimeSnapshot): Any {
        val handTiles = snap.handTiles
        if (handTiles.isEmpty()) return JSONObject.NULL
        val hasTsumo = handTiles.size % 3 == 2
        val tehaiList = if (hasTsumo) handTiles.dropLast(1) else handTiles
        val tsumoTile = if (hasTsumo) handTiles.last() else ""
        val meta = snap.roundMeta

        val riichiArr = snap.summaryJson?.optJSONArray("riichi_declared")
        val playerReached = JSONArray(mergedReachedByAbsoluteSeat(snap.mySeat, meta.playerReached,
            List(4) { riichiArr?.optBoolean(it) == true }))
        return JSONObject().apply {
            put("my_tehai", JSONArray(tehaiList))
            put("my_tsumohai", tsumoTile)
            put("bakaze", meta.bakaze)
            put("jikaze", meta.jikaze)
            put("kyoku", meta.kyoku)
            put("honba", meta.honba)
            put("self_seat", snap.mySeat)
            put("self_reached", snap.summaryJson?.optBoolean("is_riichi_self", false) ?: false)
            put("player_reached", playerReached)
        }
    }

    /** 构造与 `gui/web_ui.py::_extract_reaction_payload` 及 `index.html::renderReactionIfChanged` 同构的 `reaction` 对象 */
    private fun buildReactionJson(snap: RuntimeSnapshot): Any {
        val d = snap.decision ?: return JSONObject.NULL
        val primaryTile = when (d.actionType) {
            "reach" -> d.reachDahaiTile ?: d.tile
            else -> d.tile
        }
        val title = when (d.actionType) {
            "dahai" -> "切 ${primaryTile ?: ""}"
            "reach" -> "立直 · 切 ${primaryTile ?: ""}"
            "hora" -> "和牌"
            "pon" -> "碰"
            "chi" -> "吃"
            "daiminkan", "ankan", "kakan" -> "杠 ${primaryTile ?: ""}"
            "ryukyoku" -> "流局"
            else -> "跳过"
        }
        val optionsArr = JSONArray()
        for (c in d.topCandidates) {
            val isTile = !c.tile.isNullOrEmpty()
            val code = c.tile ?: c.actionType
            val label = if (isTile) c.tile!! else c.actionType.uppercase()
            val probPct = kotlin.math.round(c.probability * 1000.0) / 10.0 // 0.0 ~ 100.0
            optionsArr.put(
                JSONObject().apply {
                    put("code", code)
                    put("label", label)
                    put("is_tile", isTile)
                    put("prob", probPct)
                }
            )
        }
        return JSONObject().apply {
            put("type", d.actionType)
            put("title", title)
            put("primary_tile", primaryTile ?: JSONObject.NULL)
            put("consumed", JSONArray(d.consumedTiles))
            put("options", optionsArr)
        }
    }

    private fun buildDecisionJson(snap: RuntimeSnapshot): Any {
        val d = snap.decision ?: return JSONObject.NULL
        val topArr = JSONArray()
        for (c in d.topCandidates) {
            topArr.put(
                JSONObject().apply {
                    put("action", c.actionType)
                    put("tile", c.tile ?: JSONObject.NULL)
                    put("q", c.qValue)
                    put("prob", c.probability)
                }
            )
        }
        return JSONObject().apply {
            put("type", d.actionType)
            put("tile", d.tile ?: JSONObject.NULL)
            put("reach_dahai", d.reachDahaiTile ?: JSONObject.NULL)
            put("consumed", JSONArray(d.consumedTiles))
            put("candidate_index", d.candidateIndex ?: JSONObject.NULL)
            put("candidate_count", d.candidateCount)
            put("infer_ms", d.inferMs)
            put("candidates", topArr)
        }
    }

    private fun buildInitialStateJson(): String = JSONObject().apply {
        put("status", JSONObject().apply {
            put("bot_created", false)
            put("bot_loading", true)
            put("client_type", "ANDROID_WEBVIEW")
        })
        put("belief", JSONObject.NULL)
        put("meta", JSONObject().apply {
            put("platform", JSONObject().apply {
                put("os", "android")
                put("device", "onnxruntime-arm64")
                put("capabilities", JSONObject().put("automation", true).put("auto_join", true))
                put("lan_enabled", false)
                put("lan_pin", JSONObject.NULL)
            })
        })
    }.toString()

    companion object {
        private const val TAG = "MainActivity"
        private const val PREFS_NAME = "mahjong_copilot_prefs"
    }
}
