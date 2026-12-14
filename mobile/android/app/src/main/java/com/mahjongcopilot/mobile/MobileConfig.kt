package com.mahjongcopilot.mobile

/**
 * Android 端侧集中配置与常量注册表
 *
 * 严格遵循 `docs/API_AND_ONNX_CONTRACT.md` 契约，禁止在业务代码中散落魔数。
 * 扩展点：更换模型文件名、调整 16:9 雀魂界面按钮坐标或拟人点击延迟时，仅需修改本文件。
 */
object MobileConfig {
    // 雀魂默认入口 URL（国服/国际服可按需切换）
    const val DEFAULT_MAJSOUL_URL = "https://game.maj-soul.com/1/"
    const val CONTROL_PANEL_ASSET_URL = "file:///android_asset/web/index.html"
    const val WS_HOOK_ASSET_PATH = "liqi_ws_hook.js"
    const val RPC_MAP_ASSET_PATH = "rpc_map.json"

    // 离线 ONNX 模型资源路径与契约张量名（严格对齐契约第 4 节）
    const val BELIEF_MODEL_ASSET = "models/akasha_v3_belief_net_fp16.onnx"
    const val POLICY_MODEL_ASSET = "models/zc211_bplus1_S3_fp16.onnx"

    const val TENSOR_OBS = "obs"
    const val TENSOR_MASK = "mask"
    const val TENSOR_Q_VALUES = "q_values"
    const val TENSOR_SHANTEN_PROB = "shanten_prob"
    const val TENSOR_WAITS_PROB = "waits_prob"
    const val TENSOR_FURITEN_PROB = "furiten_prob"

    // 张量形状常量
    const val OBS_CHANNELS = 1012
    const val OBS_TILES = 34
    const val OBS_FLAT_SIZE = OBS_CHANNELS * OBS_TILES
    const val ACTION_SPACE = 46
    const val NUM_OPPONENTS = 3
    const val SHANTEN_CLASSES = 7
    const val INVALID_Q_FILL = -1e4f
    const val DANGER_TILE_THRESHOLD = 0.08f
    const val MAX_DANGER_TILES = 3
    const val TOP_WAITS_PER_OPPONENT = 3

    // ORT Mobile 线程配置
    const val ORT_INTRA_OP_THREADS = 2
    const val ORT_INTER_OP_THREADS = 1

    // 46 维动作索引区间
    const val ACTION_TILE_COUNT = 37        // 0..36: 34 普通牌 + 5mr(34), 5pr(35), 5sr(36)
    const val ACTION_RIICHI = 37
    const val ACTION_CHI_LOW = 38
    const val ACTION_CHI_MID = 39
    const val ACTION_CHI_HIGH = 40
    const val ACTION_PON = 41
    const val ACTION_KAN = 42
    const val ACTION_AGARI = 43
    const val ACTION_RYUKYOKU = 44
    const val ACTION_PASS = 45

    // 34 种标准 MJAI 牌名顺序（严格对齐 MJAI_TILES_34）
    val MJAI_TILES_34 = listOf(
        "1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m",
        "1p", "2p", "3p", "4p", "5p", "6p", "7p", "8p", "9p",
        "1s", "2s", "3s", "4s", "5s", "6s", "7s", "8s", "9s",
        "E", "S", "W", "N", "P", "F", "C"
    )

    // 37 种含赤宝牌名顺序（与 libriichi Tile ID 一一对应）
    val MJAI_TILES_37 = MJAI_TILES_34 + listOf("5mr", "5pr", "5sr")

    // 对手相对座次标签（固定顺序 rel_seat = 1, 2, 3）
    val OPPONENT_LABELS = listOf("下家", "对家", "上家")

    /**
     * 雀魂操作按钮优先级表（严格对齐 `game/automation.py` ACTION_PIORITY）
     * 数值越小优先级越高，排在按钮槽位越靠右下角；none 恒为 0 固定在槽位 0。
     */
    val ACTION_PRIORITY: Map<String, Int> = mapOf(
        "none" to 0,
        "hora" to 1,
        "zimo" to 1,
        "reach" to 2,
        "daiminkan" to 2,
        "pon" to 3,
        "ankan" to 3,
        "kakan" to 3,
        "chi" to 4,
        "nukidora" to 4,
        "ryukyoku" to 5,
        "dahai" to 99
    )

    /**
     * 雀魂 16:9 基准逻辑坐标系（范围 x ∈ [0, 16], y ∈ [0, 9]）
     * 直接对齐 `game/automation.py` Positions，经由 Letterbox 换算到任意 19.5:9 / 20:9 手机屏幕。
     */
    object Coords16x9 {
        const val LOGIC_WIDTH = 16.0f
        const val LOGIC_HEIGHT = 9.0f

        val TEHAI_X = floatArrayOf(
            2.23125f, 3.021875f, 3.8125f, 4.603125f, 5.39375f, 6.184375f, 6.975f,
            7.765625f, 8.55625f, 9.346875f, 10.1375f, 10.928125f, 11.71875f, 12.509375f
        )
        const val TEHAI_Y = 8.3625f
        const val TSUMO_GAP_X = 0.246875f

        // 鸣牌/立直/和牌按钮槽位（0 为跳过，右下角起排列）
        val BUTTONS = listOf(
            10.875f to 7.0f,  // 0 (none)
            8.6375f to 7.0f,  // 1
            6.4f to 7.0f,     // 2
            10.875f to 5.9f,  // 3
            8.6375f to 5.9f,  // 4
            6.4f to 5.9f      // 5
        )

        // 吃/碰/大明杠候选组合坐标
        val CANDIDATES = listOf(
            3.6625f to 6.3f, 4.49625f to 6.3f, 5.33f to 6.3f,
            6.16375f to 6.3f, 6.9975f to 6.3f, 7.83125f to 6.3f,
            8.665f to 6.3f, 9.49875f to 6.3f, 10.3325f to 6.3f,
            11.16625f to 6.3f, 12.0f to 6.3f
        )

        // 暗杠/加杠候选组合坐标
        val CANDIDATES_KAN = listOf(
            4.325f to 6.3f, 5.4915f to 6.3f, 6.6583f to 6.3f,
            7.825f to 6.3f, 8.9917f to 6.3f, 10.1583f to 6.3f,
            11.325f to 6.3f
        )

        // 结算与大厅自动续局坐标
        val GAMEOVER_CONFIRM = 14.35f to 8.12f
        val GAMEOVER_BOND_GIFT = 6.825f to 6.8f
        val LOBBY_RANKED_MENU = 11.5f to 2.75f
        val LOBBY_LEVELS = listOf(
            11.5f to 3.375f, // 铜之间
            11.5f to 4.825f, // 银之间
            11.5f to 6.15f,  // 金之间
            11.5f to 5.425f, // 玉之间
            11.5f to 6.825f  // 王座之间
        )
        val LOBBY_MODES = listOf(
            11.6f to 3.325f, // 四人东
            11.6f to 4.675f, // 四人南
            11.6f to 6.1f,   // 三人东
            11.6f to 7.35f   // 三人南
        )
    }

    /** 拟人化触控随机延迟与抖动参数（毫秒 / 逻辑像素） */
    object HumanTouch {
        const val MIN_THINK_DELAY_MS = 450L
        const val MAX_THINK_DELAY_MS = 1350L
        const val DOUBLE_TAP_GAP_MS = 180L
        const val TOUCH_HOLD_MIN_MS = 45L
        const val TOUCH_HOLD_MAX_MS = 110L
        const val JITTER_LOGIC_RADIUS = 0.08f
        const val AUTO_NEXT_STEP_DELAY_MS = 1600L
    }

    /** 悬浮小药丸与右侧抽屉 UI 参数（dp） */
    object OverlayUi {
        const val PILL_WIDTH_DP = 44
        const val PILL_HEIGHT_DP = 56
        const val PILL_ALPHA = 0.78f
        const val DRAWER_WIDTH_RATIO = 0.44f
        const val DRAWER_MIN_WIDTH_DP = 320
        const val SWIPE_CLOSE_THRESHOLD_DP = 72
    }
}
