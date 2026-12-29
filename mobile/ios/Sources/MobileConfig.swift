import UIKit
import WebKit

/// MahjongCopilot iOS 端侧集中配置与常量注册表
///
/// 所有入口 URL、Bundle 资源路径、ONNX 张量名/维度及悬浮交互尺寸均集中管理，禁止在业务代码中硬编码魔数。
enum MobileConfig {
    // 雀魂默认入口 URL
    static let defaultMajsoulURL = "https://game.maj-soul.com/1/"

    // Bundle 资源名称与目录
    static let wsHookResourceName = "liqi_ws_hook"
    static let wsHookResourceExt = "js"
    static let webBundleFolder = "web"
    static let webEntryFile = "index.html"
    static let modelsBundleFolder = "models"

    // 离线 FP16 ONNX 双模型文件名
    static let beliefModelFilename = "akasha_v3_belief_net_fp16.onnx"
    static let policyModelFilename = "zc211_bplus1_S3_fp16.onnx"

    // WKWebView ScriptMessageHandler 通道名
    static let wsMessageHandlerName = "liqiWs"
    static let uiBridgeHandlerName = "mjcBridge"

    // ONNX 契约张量名（与 PC / Android 100% 一致）
    static let tensorObs = "obs"
    static let tensorMask = "mask"
    static let tensorQValues = "q_values"
    static let tensorShantenProb = "shanten_prob"
    static let tensorWaitsProb = "waits_prob"
    static let tensorFuritenProb = "furiten_prob"

    // 张量形状与推理超参
    static let obsChannels = 1012
    static let obsTiles = 34
    static let obsFlatSize = obsChannels * obsTiles
    static let actionSpace = 46
    static let actionTileCount = 37
    static let numOpponents = 3
    static let shantenClasses = 7
    static let dangerTileThreshold: Float = 0.08
    static let maxDangerTiles = 3
    static let topWaitsPerOpponent = 3
    static let topPolicyCandidates = 3
    static let ortIntraOpThreads: Int32 = 2

    // 46 维动作索引常量
    static let actionRiichi = 37
    static let actionChiLow = 38
    static let actionChiMid = 39
    static let actionChiHigh = 40
    static let actionPon = 41
    static let actionKan = 42
    static let actionAgari = 43
    static let actionRyukyoku = 44
    static let actionPass = 45

    // 34 种标准 MJAI 牌名
    static let mjaiTiles34: [String] = [
        "1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m",
        "1p", "2p", "3p", "4p", "5p", "6p", "7p", "8p", "9p",
        "1s", "2s", "3s", "4s", "5s", "6s", "7s", "8s", "9s",
        "E", "S", "W", "N", "P", "F", "C"
    ]

    // 37 种含赤宝牌名（对应 libriichi Tile ID 0..36）
    static let mjaiTiles37: [String] = mjaiTiles34 + ["5mr", "5pr", "5sr"]

    // 对手相对座次标签（固定顺序 rel_seat = 1, 2, 3）
    static let opponentLabels: [String] = ["下家", "对家", "上家"]
    static let windNames: [String] = ["E", "S", "W", "N"]

    // 悬浮小药丸与右侧抽屉 UI 布局参数
    enum OverlayUI {
        static let pillWidth: CGFloat = 46
        static let pillHeight: CGFloat = 58
        static let pillCornerRadius: CGFloat = 20
        static let pillAlpha: CGFloat = 0.82
        static let pillEdgeMargin: CGFloat = 0
        static let pillVerticalSafeInset: CGFloat = 18

        static let drawerWidthRatio: CGFloat = 0.46
        static let drawerMinWidth: CGFloat = 320
        static let drawerMaxWidthRatio: CGFloat = 0.86
        static let drawerHandleBarHeight: CGFloat = 32
        static let swipeCloseThreshold: CGFloat = 68
        static let animationDuration: TimeInterval = 0.28
        static let animationSpringDamping: CGFloat = 0.88
    }
}

/// 防止 `WKUserContentController` 强引用 `UIViewController` 导致内存泄漏的弱代理包装器
final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    private weak var delegate: WKScriptMessageHandler?

    init(delegate: WKScriptMessageHandler) {
        self.delegate = delegate
        super.init()
    }

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage
    ) {
        delegate?.userContentController(userContentController, didReceive: message)
    }
}
