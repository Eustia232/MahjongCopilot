package com.mahjongcopilot.mobile

import android.annotation.SuppressLint
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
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
 * 2. **右侧可上下拖动半透明悬浮小药丸**：不遮挡手牌与鸣牌区，点击展开右侧控制台抽屉；
 * 3. **右侧滑出抽屉 + 半透明空白遮罩**：抽屉内嵌同一套仓库共享前端 `assets/web/index.html`，
 *    注入 `window.AndroidBridge`（对齐契约第 5 节），支持右滑或点击空白遮罩快速收起。
 */
class MainActivity : AppCompatActivity() {

    private lateinit var rootContainer: FrameLayout
    private lateinit var gameWebView: WebView
    private lateinit var scrimView: View
    private lateinit var drawerContainer: FrameLayout
    private lateinit var panelWebView: WebView
    private lateinit var floatingPill: TextView

    private lateinit var liqiDecoder: LiqiDecoder
    private lateinit var beliefRunner: BeliefOnnxRunner
    private lateinit var policyRunner: PolicyOnnxRunner
    private lateinit var autoTouch: WebViewAutoTouch

    private var encoder: NativeEncoder? = null
    private val inferenceExecutor = Executors.newSingleThreadExecutor()

    // 端侧 UI 偏好与实时状态快照（供 `window.AndroidBridge.getStateJson()` 零阻塞读取）
    private val stateSnapshot = AtomicReference<String>(buildInitialStateJson())
    @Volatile private var uiTheme: String = "linear"
    @Volatile private var uiColorMode: String = "dark"
    @Volatile private var uiShowTooltips: Boolean = false
    @Volatile private var enableOverlay: Boolean = true
    @Volatile private var enableBeliefRadar: Boolean = true
    @Volatile private var enableBeliefOverlay: Boolean = true
    @Volatile private var overlayFollowTheme: Boolean = false

    private var lastBeliefJson: JSONObject? = null
    private var lastDecision: PolicyOnnxRunner.PolicyDecision? = null
    private var lastHandTiles: List<String> = emptyList()
    private var lastSummaryJson: JSONObject? = null
    private var drawerOpen: Boolean = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableImmersiveFullscreen()

        liqiDecoder = LiqiDecoder(applicationContext)
        beliefRunner = BeliefOnnxRunner(applicationContext)
        policyRunner = PolicyOnnxRunner(applicationContext)
        encoder = NativeEncoder(seat = 0)

        buildUiHierarchy()
        autoTouch = WebViewAutoTouch(this, gameWebView)
        refreshStateSnapshot()

        setupGameWebView()
        setupPanelWebView()
    }

    override fun onDestroy() {
        autoTouch.cancelAllPending()
        inferenceExecutor.shutdownNow()
        encoder?.close()
        beliefRunner.close()
        policyRunner.close()
        gameWebView.destroy()
        panelWebView.destroy()
        super.onDestroy()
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

        // 2. 抽屉空白区遮罩（点击收起抽屉）
        scrimView = View(this).apply {
            setBackgroundColor(Color.parseColor("#66000000"))
            visibility = View.GONE
            setOnClickListener { setDrawerVisible(false) }
        }
        rootContainer.addView(
            scrimView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        )

        // 3. 右侧控制台抽屉（加载共享 `assets/web/index.html`）
        val screenWidth = resources.displayMetrics.widthPixels
        val drawerWidth = maxOf(
            (screenWidth * MobileConfig.OverlayUi.DRAWER_WIDTH_RATIO).toInt(),
            dp(MobileConfig.OverlayUi.DRAWER_MIN_WIDTH_DP)
        ).coerceAtMost((screenWidth * 0.85f).toInt())

        drawerContainer = FrameLayout(this).apply {
            setBackgroundColor(Color.parseColor("#EE14161D"))
            visibility = View.GONE
            elevation = dp(12).toFloat()
        }
        panelWebView = WebView(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
        }
        drawerContainer.addView(
            panelWebView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        )
        installDrawerRightSwipeToClose(drawerContainer)

        rootContainer.addView(
            drawerContainer,
            FrameLayout.LayoutParams(drawerWidth, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.END)
        )

        // 4. 侧边常驻可上下拖动半透明悬浮小药丸
        floatingPill = TextView(this).apply {
            text = "AI"
            textSize = 13f
            setTextColor(Color.WHITE)
            gravity = Gravity.CENTER
            alpha = MobileConfig.OverlayUi.PILL_ALPHA
            elevation = dp(14).toFloat()
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadii = floatArrayOf(
                    dp(20).toFloat(), dp(20).toFloat(),
                    0f, 0f,
                    0f, 0f,
                    dp(20).toFloat(), dp(20).toFloat()
                )
                setColor(Color.parseColor("#CC1E2430"))
                setStroke(dp(1), Color.parseColor("#668AB4F8"))
            }
        }
        val pillLp = FrameLayout.LayoutParams(
            dp(MobileConfig.OverlayUi.PILL_WIDTH_DP),
            dp(MobileConfig.OverlayUi.PILL_HEIGHT_DP),
            Gravity.END or Gravity.CENTER_VERTICAL
        )
        installPillDragAndTap(floatingPill)
        rootContainer.addView(floatingPill, pillLp)

        setContentView(rootContainer)
    }

    /** 悬浮小药丸：支持垂直拖动调整贴边高度，轻点展开/收起右侧抽屉 */
    @SuppressLint("ClickableViewAccessibility")
    private fun installPillDragAndTap(pill: View) {
        var downRawY = 0f
        var startTranslationY = 0f
        var moved = false
        val touchSlop = dp(8)

        pill.setOnTouchListener { v, event ->
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    downRawY = event.rawY
                    startTranslationY = v.translationY
                    moved = false
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    val dy = event.rawY - downRawY
                    if (abs(dy) > touchSlop) moved = true
                    val maxOffset = (rootContainer.height / 2f - v.height).coerceAtLeast(0f)
                    v.translationY = (startTranslationY + dy).coerceIn(-maxOffset, maxOffset)
                    true
                }
                MotionEvent.ACTION_UP -> {
                    if (!moved) {
                        setDrawerVisible(!drawerOpen)
                    }
                    true
                }
                else -> false
            }
        }
    }

    /** 抽屉右滑手势收起 */
    @SuppressLint("ClickableViewAccessibility")
    private fun installDrawerRightSwipeToClose(drawer: ViewGroup) {
        var downX = 0f
        val thresholdPx = dp(MobileConfig.OverlayUi.SWIPE_CLOSE_THRESHOLD_DP)
        drawer.setOnTouchListener { _, event ->
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> downX = event.rawX
                MotionEvent.ACTION_UP -> {
                    if (event.rawX - downX > thresholdPx) {
                        setDrawerVisible(false)
                    }
                }
            }
            false
        }
    }

    private fun setDrawerVisible(visible: Boolean) {
        drawerOpen = visible
        scrimView.visibility = if (visible) View.VISIBLE else View.GONE
        drawerContainer.visibility = if (visible) View.VISIBLE else View.GONE
        floatingPill.visibility = if (visible) View.GONE else View.VISIBLE
        if (visible) {
            refreshStateSnapshot()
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
        gameWebView.webViewClient = WebViewClient()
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
    private fun setupPanelWebView() {
        panelWebView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = true
            allowFileAccessFromFileURLs = true
        }
        panelWebView.webViewClient = WebViewClient()
        panelWebView.addJavascriptInterface(AndroidUiBridge(), "AndroidBridge")
        panelWebView.loadUrl(MobileConfig.CONTROL_PANEL_ASSET_URL)
    }

    /** 底层游戏 WebView 的 WebSocket 帧接收桥接（严格单线程保序消费） */
    inner class WsHookBridge {
        @JavascriptInterface
        fun onWsFrame(seq: Long, direction: String, url: String, base64Payload: String) {
            inferenceExecutor.execute {
                processWsFrame(seq, direction, base64Payload)
            }
        }
    }

    private fun processWsFrame(seq: Long, direction: String, base64Payload: String) {
        val decoded = liqiDecoder.decodeBase64Frame(base64Payload) ?: return

        decoded.seatUpdate?.let { newSeat ->
            encoder?.close()
            encoder = NativeEncoder(newSeat)
            Log.i(TAG, "检测到玩家座次 seat=$newSeat，已重建 NativeEncoder")
        }

        decoded.lifecycleHint?.let { hint ->
            autoTouch.onLifecycleHint(hint)
        }

        decoded.handTilesSnapshot?.let { snapshot ->
            if (snapshot.isNotEmpty()) lastHandTiles = snapshot
        }

        val activeEncoder = encoder ?: return
        var lastUpdate: JSONObject? = null
        for (mjaiJson in decoded.mjaiEvents) {
            val summaryStr = activeEncoder.update(mjaiJson)
            lastUpdate = runCatching { JSONObject(summaryStr) }.getOrNull()
        }

        if (lastUpdate != null && lastUpdate.optBoolean("ok", false)) {
            lastSummaryJson = lastUpdate
            val canAct = lastUpdate.optBoolean("can_act", false)
            if (canAct) {
                runEndToEndInference(activeEncoder, lastUpdate)
            }
            refreshStateSnapshot()
        } else if (decoded.lifecycleHint != null) {
            refreshStateSnapshot()
        }
    }

    /** 端侧闭环推理：BeliefNet 旁路雷达 + ZC211 Policy 决策 + 拟人触控 */
    private fun runEndToEndInference(activeEncoder: NativeEncoder, summary: JSONObject) {
        val obs = activeEncoder.encodeObs(atKanSelect = false)
        if (obs != null && enableBeliefRadar && beliefRunner.isAvailable) {
            val riichiArr = summary.optJSONArray("riichi_declared")
            val oppRiichi = booleanArrayOf(
                riichiArr?.optBoolean(1, false) ?: false,
                riichiArr?.optBoolean(2, false) ?: false,
                riichiArr?.optBoolean(3, false) ?: false
            )
            lastBeliefJson = beliefRunner.inferBeliefJson(obs, oppRiichi, lastHandTiles)
        }

        if (policyRunner.isAvailable) {
            val canAnkan = summary.optBoolean("can_ankan", false)
            val canKakan = summary.optBoolean("can_kakan", false)
            val canDaiminkan = summary.optBoolean("can_daiminkan", false)
            val decision = policyRunner.decide(activeEncoder, canAnkan, canKakan, canDaiminkan)
            lastDecision = decision

            if (decision != null && autoTouch.autoPlayEnabled) {
                val buttons = collectAvailableButtons(summary)
                autoTouch.executeDecision(decision, lastHandTiles, buttons, policyRunner)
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
                    if (v in setOf("linear", "wa", "native")) uiTheme = v
                }
                "set_color_mode" -> {
                    val v = payload.optString("value", uiColorMode)
                    if (v in setOf("dark", "light", "auto")) uiColorMode = v
                }
                "toggle_tooltips" -> uiShowTooltips = payload.optBoolean("value", !uiShowTooltips)
                "toggle_overlay" -> enableOverlay = payload.optBoolean("value", !enableOverlay)
                "toggle_belief_radar" -> enableBeliefRadar = payload.optBoolean("value", !enableBeliefRadar)
                "toggle_belief_overlay" -> enableBeliefOverlay = payload.optBoolean("value", !enableBeliefOverlay)
                "toggle_overlay_follow_theme" -> overlayFollowTheme = payload.optBoolean("value", !overlayFollowTheme)
                "toggle_automation", "toggle_auto_play", "auto_play" -> {
                    autoTouch.autoPlayEnabled = payload.optBoolean("value", !autoTouch.autoPlayEnabled)
                }
                "toggle_autojoin", "toggle_auto_next", "auto_join" -> {
                    autoTouch.autoNextEnabled = payload.optBoolean("value", !autoTouch.autoNextEnabled)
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

    private fun refreshStateSnapshot() {
        val inGame = autoTouch.stage == WebViewAutoTouch.AutoNextStage.IN_GAME || lastHandTiles.isNotEmpty()
        val state = JSONObject().apply {
            // 与 `gui/web_ui.py::build_state_snapshot()` 严格同构的 status/settings/game/reaction 字段
            put("status", JSONObject().apply {
                put("mitm_running", true)
                put("bot_created", policyRunner.isAvailable)
                put("bot_loading", false)
                put("bot_modes", JSONArray(listOf("4P")))
                put("bot_info", if (policyRunner.isAvailable) "ZC211-B+1-S3 (ORT)" else "Verify-Only (No Model)")
                put("browser_running", true)
                put("client_type", "ANDROID_WEBVIEW")
                put("in_game", inGame)
                put("calculating", false)
                put("syncing", false)
                put("error", JSONObject.NULL)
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
                put("delay_random_lower", MobileConfig.HumanTouch.MIN_THINK_DELAY_MS / 1000.0)
                put("delay_random_upper", MobileConfig.HumanTouch.MAX_THINK_DELAY_MS / 1000.0)
            })
            put("models", JSONArray().apply {
                put(JSONObject().apply {
                    put("name", "zc211_bplus1_S3_fp16.onnx")
                    put("badge", if (policyRunner.isAvailable) "ORT" else "NONE")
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
                        put("browser_control", true)
                        put("overlay", true)
                        put("proxinject", false)
                        put("belief_radar", beliefRunner.isAvailable)
                        put("policy_model", policyRunner.isAvailable)
                        put("native_encoder", NativeEncoder.isNativeLoaded)
                    })
                })
            })
            put("game", buildGameJson())
            put("reaction", buildReactionJson())
            put("belief", if (enableBeliefRadar && lastBeliefJson != null) lastBeliefJson else JSONObject.NULL)
            // 保留旧字段兼容外部探测
            put("hand", JSONArray(lastHandTiles))
            put("decision", buildDecisionJson())
            put("game_stage", autoTouch.stage.name)
        }
        stateSnapshot.set(state.toString())
    }

    /** 构造与 `gui/web/index.html::renderHandIfChanged` 同构的 `game` 对象 */
    private fun buildGameJson(): Any {
        if (lastHandTiles.isEmpty()) return JSONObject.NULL
        val hasTsumo = lastHandTiles.size % 3 == 2
        val tehaiList = if (hasTsumo) lastHandTiles.dropLast(1) else lastHandTiles
        val tsumoTile = if (hasTsumo) lastHandTiles.last() else ""
        val riichiArr = lastSummaryJson?.optJSONArray("riichi_declared")
        val playerReached = JSONArray().apply {
            for (i in 0..3) put(riichiArr?.optBoolean(i, false) ?: false)
        }
        return JSONObject().apply {
            put("my_tehai", JSONArray(tehaiList))
            put("my_tsumohai", tsumoTile)
            put("bakaze", "E")
            put("jikaze", listOf("E", "S", "W", "N").getOrElse(liqiDecoder.mySeat) { "E" })
            put("kyoku", 1)
            put("honba", 0)
            put("self_seat", liqiDecoder.mySeat)
            put("self_reached", lastSummaryJson?.optBoolean("is_riichi_self", false) ?: false)
            put("player_reached", playerReached)
        }
    }

    /** 构造与 `gui/web_ui.py::_extract_reaction_payload` 及 `index.html::renderReactionIfChanged` 同构的 `reaction` 对象 */
    private fun buildReactionJson(): Any {
        val d = lastDecision ?: return JSONObject.NULL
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
            put("consumed", JSONArray())
            put("options", optionsArr)
        }
    }

    private fun buildDecisionJson(): Any {
        val d = lastDecision ?: return JSONObject.NULL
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
            put("infer_ms", d.inferMs)
            put("candidates", topArr)
        }
    }

    private fun buildInitialStateJson(): String = JSONObject().apply {
        put("belief", JSONObject.NULL)
        put("meta", JSONObject().apply {
            put("platform", JSONObject().apply {
                put("os", "android")
                put("device", "onnxruntime-arm64")
                put("lan_enabled", false)
                put("lan_pin", JSONObject.NULL)
            })
        })
    }.toString()

    companion object {
        private const val TAG = "MainActivity"
    }
}
