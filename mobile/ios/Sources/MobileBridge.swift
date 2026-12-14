import Foundation
import WebKit

/// 端侧专业战情前端与 iOS 原生内核之间的状态桥接层
///
/// 核心职责：
/// 1. 在后台串行队列中消费 `liqiWs` 抓包帧，驱动 `LiqiWireDecoder` -> `NativeEncoder` -> `OnnxInferenceBridge`；
/// 2. 任意有效 4P 事件（即使 `can_act == false`）均刷新 BeliefNet 读牌雷达；轮到自家决策时触发 ZC211 Policy 推理；
/// 3. 维护线程安全同构状态快照（真实局况 + 绝对座次 `player_reached`），并通过 `UserDefaults` 持久化全部设置。
final class MobileBridge {
    private enum PrefKey {
        static let uiTheme = "mjc.ios.ui_theme"
        static let uiColorMode = "mjc.ios.ui_color_mode"
        static let uiShowTooltips = "mjc.ios.ui_show_tooltips"
        static let enableOverlay = "mjc.ios.enable_overlay"
        static let enableBeliefRadar = "mjc.ios.enable_belief_radar"
        static let enableBeliefOverlay = "mjc.ios.enable_belief_overlay"
        static let overlayFollowTheme = "mjc.ios.overlay_follow_theme"
        static let autoPlayEnabled = "mjc.ios.auto_play"
        static let autoJoinEnabled = "mjc.ios.auto_join"
    }

    private let inferenceQueue = DispatchQueue(label: "com.mahjongcopilot.ios.inference", qos: .userInitiated)
    private let stateLock = NSLock()
    private let defaults = UserDefaults.standard

    private let decoder = LiqiWireDecoder()
    private let onnxBridge: OnnxInferenceBridge
    private var encoder: NativeEncoder?

    // UI 偏好状态（启动时从 UserDefaults 恢复）
    private var uiTheme: String = "linear"
    private var uiColorMode: String = "dark"
    private var uiShowTooltips: Bool = false
    private var enableOverlay: Bool = true
    private var enableBeliefRadar: Bool = true
    private var enableBeliefOverlay: Bool = true
    private var overlayFollowTheme: Bool = false
    private var autoPlayEnabled: Bool = false
    private var autoJoinEnabled: Bool = false

    // 实时对局推理状态与真实局况快照
    private var lastHandTiles: [String] = []
    private var lastRoundMeta: RoundMeta = .initial
    private var lastSummary: [String: Any]?
    private var lastDecision: PolicyDecision?
    private var lastBelief: [String: Any]?
    private var cachedStateJson: String = "{}"

    weak var panelWebView: WKWebView?
    var onRequestCloseDrawer: (() -> Void)?
    var onRequestReloadGame: (() -> Void)?

    init(onnxBridge: OnnxInferenceBridge) {
        self.onnxBridge = onnxBridge
        self.encoder = NativeEncoder(seat: 0)
        loadPersistedSettings()
        rebuildAndCacheSnapshot(pushToWeb: false)
    }

    /// 异步加载离线 ONNX 模型，完成后刷新快照并主动推送至前端
    func startModelLoading() {
        onnxBridge.loadModelsAsync { [weak self] in
            self?.rebuildAndCacheSnapshot(pushToWeb: true)
        }
    }

    /// 接收来自底层雀魂 `WKWebView` 的保序 WebSocket 二进制帧（Base64）
    func handleWsFrame(base64Payload: String) {
        inferenceQueue.async { [weak self] in
            self?.processWsFrameOnQueue(base64Payload: base64Payload)
        }
    }

    /// 响应来自战情抽屉 `WKWebView` 的 `mjcBridge` 消息
    func handleUiBridgeMessage(_ body: Any) {
        guard let dict = body as? [String: Any],
              let reqId = dict["id"] as? Int,
              let msgType = dict["type"] as? String else {
            return
        }

        switch msgType {
        case "getState":
            let snapshot = currentStateJson()
            let respJson = "{\"ok\":true,\"data\":\(snapshot)}"
            sendResponse(reqId: reqId, jsonLiteral: respJson)

        case "postAction":
            let action = dict["action"] as? String ?? ""
            let payload = dict["payload"] as? [String: Any] ?? [:]
            let ok = applyAction(action: action, payload: payload)
            rebuildAndCacheSnapshot(pushToWeb: true)
            let respDict: [String: Any] = ["ok": ok, "action": action]
            sendResponse(reqId: reqId, jsonLiteral: serializeJson(respDict))

        default:
            sendResponse(reqId: reqId, jsonLiteral: "{\"ok\":false,\"error\":\"unsupported message type\"}")
        }
    }

    /// 主动向战情抽屉前端推送最新状态快照（`window.__mjcOnNativeState(...)`）
    func pushCurrentStateToPanel() {
        let snapshot = currentStateJson()
        DispatchQueue.main.async { [weak self] in
            guard let webView = self?.panelWebView else { return }
            let js = "if (window.__mjcOnNativeState) { window.__mjcOnNativeState(\(snapshot)); }"
            webView.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    func currentStateJson() -> String {
        stateLock.lock()
        defer { stateLock.unlock() }
        return cachedStateJson
    }

    // MARK: - 对局帧处理与端侧推理闭环

    private func processWsFrameOnQueue(base64Payload: String) {
        guard let decoded = decoder.decodeBase64Frame(base64Payload) else { return }

        // P0-2: 座次修正重建 NativeEncoder 后，先重放本局前置缓存事件（含 start_kyoku），绝不丢失对局起点
        if let newSeat = decoded.seatUpdate {
            encoder?.close()
            encoder = NativeEncoder(seat: newSeat)
            if let activeEncoder = encoder, !decoded.replayEvents.isEmpty {
                for replayJson in decoded.replayEvents {
                    _ = activeEncoder.update(mjaiJson: replayJson)
                }
            }
        }

        stateLock.lock()
        lastRoundMeta = decoded.roundMeta
        if let snapshot = decoded.handTilesSnapshot, !snapshot.isEmpty {
            lastHandTiles = snapshot
        }
        stateLock.unlock()

        guard let activeEncoder = encoder, !decoded.mjaiEvents.isEmpty else {
            if decoded.seatUpdate != nil {
                rebuildAndCacheSnapshot(pushToWeb: true)
            }
            return
        }

        var latestSummary: [String: Any]?
        for eventJson in decoded.mjaiEvents {
            if let summary = activeEncoder.update(mjaiJson: eventJson) {
                latestSummary = summary
            }
        }

        guard let summary = latestSummary, (summary["ok"] as? Bool) == true else {
            return
        }

        stateLock.lock()
        lastSummary = summary
        let beliefEnabled = enableBeliefRadar
        let handSnapshot = lastHandTiles
        stateLock.unlock()

        // P1-1: 任意有效 4P 事件（即使 can_act == false）均刷新 BeliefNet 读牌雷达
        if beliefEnabled && onnxBridge.isBeliefAvailable,
           let encoded = activeEncoder.encodeObsAndMask(atKanSelect: false) {
            let riichiList = summary["riichi_declared"] as? [Bool] ?? [false, false, false, false]
            let oppRiichi = [
                riichiList.count > 1 ? riichiList[1] : false,
                riichiList.count > 2 ? riichiList[2] : false,
                riichiList.count > 3 ? riichiList[3] : false
            ]
            let belief = onnxBridge.inferBelief(
                obsFlat: encoded.obs,
                opponentRiichi: oppRiichi,
                handTiles: handSnapshot
            )
            stateLock.lock()
            lastBelief = belief
            stateLock.unlock()
        }

        // 仅当轮到自家行动（can_act == true）时触发 ZC211 Policy 决策推理
        if (summary["can_act"] as? Bool) == true && onnxBridge.isPolicyAvailable {
            let canAnkan = summary["can_ankan"] as? Bool ?? false
            let canKakan = summary["can_kakan"] as? Bool ?? false
            let canDaiminkan = summary["can_daiminkan"] as? Bool ?? false
            let decision = onnxBridge.decidePolicy(
                encoder: activeEncoder,
                canAnkan: canAnkan,
                canKakan: canKakan,
                canDaiminkan: canDaiminkan
            )
            stateLock.lock()
            lastDecision = decision
            stateLock.unlock()
        }

        rebuildAndCacheSnapshot(pushToWeb: true)
    }

    // MARK: - 动作处理与 UserDefaults 持久化

    private func loadPersistedSettings() {
        stateLock.lock()
        if let v = defaults.string(forKey: PrefKey.uiTheme), ["linear", "wa", "native"].contains(v) {
            uiTheme = v
        }
        if let v = defaults.string(forKey: PrefKey.uiColorMode), ["dark", "light", "auto"].contains(v) {
            uiColorMode = v
        }
        if defaults.object(forKey: PrefKey.uiShowTooltips) != nil {
            uiShowTooltips = defaults.bool(forKey: PrefKey.uiShowTooltips)
        }
        if defaults.object(forKey: PrefKey.enableOverlay) != nil {
            enableOverlay = defaults.bool(forKey: PrefKey.enableOverlay)
        }
        if defaults.object(forKey: PrefKey.enableBeliefRadar) != nil {
            enableBeliefRadar = defaults.bool(forKey: PrefKey.enableBeliefRadar)
        }
        if defaults.object(forKey: PrefKey.enableBeliefOverlay) != nil {
            enableBeliefOverlay = defaults.bool(forKey: PrefKey.enableBeliefOverlay)
        }
        if defaults.object(forKey: PrefKey.overlayFollowTheme) != nil {
            overlayFollowTheme = defaults.bool(forKey: PrefKey.overlayFollowTheme)
        }
        if defaults.object(forKey: PrefKey.autoPlayEnabled) != nil {
            autoPlayEnabled = defaults.bool(forKey: PrefKey.autoPlayEnabled)
        }
        if defaults.object(forKey: PrefKey.autoJoinEnabled) != nil {
            autoJoinEnabled = defaults.bool(forKey: PrefKey.autoJoinEnabled)
        }
        stateLock.unlock()
    }

    /// 须在持有 `stateLock` 时调用，将当前偏好立即落盘至 `UserDefaults`
    private func persistSettingsLocked() {
        defaults.set(uiTheme, forKey: PrefKey.uiTheme)
        defaults.set(uiColorMode, forKey: PrefKey.uiColorMode)
        defaults.set(uiShowTooltips, forKey: PrefKey.uiShowTooltips)
        defaults.set(enableOverlay, forKey: PrefKey.enableOverlay)
        defaults.set(enableBeliefRadar, forKey: PrefKey.enableBeliefRadar)
        defaults.set(enableBeliefOverlay, forKey: PrefKey.enableBeliefOverlay)
        defaults.set(overlayFollowTheme, forKey: PrefKey.overlayFollowTheme)
        defaults.set(autoPlayEnabled, forKey: PrefKey.autoPlayEnabled)
        defaults.set(autoJoinEnabled, forKey: PrefKey.autoJoinEnabled)
    }

    private func applyAction(action: String, payload: [String: Any]) -> Bool {
        stateLock.lock()
        var ok = true
        switch action {
        case "save_settings":
            // P1-3: 兼容前端批量保存设置表单并持久化到 UserDefaults
            let source = (payload["settings"] as? [String: Any]) ?? payload
            if let v = source["ui_theme"] as? String, ["linear", "wa", "native"].contains(v) {
                uiTheme = v
            }
            if let v = source["ui_color_mode"] as? String, ["dark", "light", "auto"].contains(v) {
                uiColorMode = v
            }
            if let v = source["ui_show_tooltips"] as? Bool { uiShowTooltips = v }
            if let v = source["enable_overlay"] as? Bool { enableOverlay = v }
            if let v = source["enable_belief_radar"] as? Bool { enableBeliefRadar = v }
            if let v = source["enable_belief_overlay"] as? Bool { enableBeliefOverlay = v }
            if let v = source["overlay_follow_theme"] as? Bool { overlayFollowTheme = v }
            if let v = (source["enable_automation"] as? Bool) ?? (source["auto_play"] as? Bool) {
                autoPlayEnabled = v
            }
            if let v = (source["auto_join_game"] as? Bool) ?? (source["auto_join"] as? Bool) {
                autoJoinEnabled = v
            }
            persistSettingsLocked()

        case "set_theme":
            if let v = payload["value"] as? String, ["linear", "wa", "native"].contains(v) {
                uiTheme = v
                persistSettingsLocked()
            }
        case "set_color_mode":
            if let v = payload["value"] as? String, ["dark", "light", "auto"].contains(v) {
                uiColorMode = v
                persistSettingsLocked()
            }
        case "toggle_tooltips":
            uiShowTooltips = (payload["value"] as? Bool) ?? !uiShowTooltips
            persistSettingsLocked()
        case "toggle_overlay":
            enableOverlay = (payload["value"] as? Bool) ?? !enableOverlay
            persistSettingsLocked()
        case "toggle_belief_radar":
            enableBeliefRadar = (payload["value"] as? Bool) ?? !enableBeliefRadar
            persistSettingsLocked()
        case "toggle_belief_overlay":
            enableBeliefOverlay = (payload["value"] as? Bool) ?? !enableBeliefOverlay
            persistSettingsLocked()
        case "toggle_overlay_follow_theme":
            overlayFollowTheme = (payload["value"] as? Bool) ?? !overlayFollowTheme
            persistSettingsLocked()
        case "toggle_automation", "toggle_auto_play", "auto_play":
            autoPlayEnabled = (payload["value"] as? Bool) ?? !autoPlayEnabled
            persistSettingsLocked()
        case "toggle_autojoin", "toggle_auto_next", "auto_join":
            autoJoinEnabled = (payload["value"] as? Bool) ?? !autoJoinEnabled
            persistSettingsLocked()
        case "close_drawer":
            stateLock.unlock()
            DispatchQueue.main.async { [weak self] in self?.onRequestCloseDrawer?() }
            return true
        case "reload_game":
            stateLock.unlock()
            DispatchQueue.main.async { [weak self] in self?.onRequestReloadGame?() }
            return true
        default:
            ok = false
        }
        stateLock.unlock()
        return ok
    }

    // MARK: - 同构状态快照构造

    private func rebuildAndCacheSnapshot(pushToWeb: Bool) {
        let policyReady = onnxBridge.isPolicyAvailable
        let beliefReady = onnxBridge.isBeliefAvailable
        let botLoading = onnxBridge.isLoading
        let encoderReady = encoder?.isReady ?? false
        let mySeat = Int(decoder.mySeat)

        stateLock.lock()
        let theme = uiTheme
        let colorMode = uiColorMode
        let tooltips = uiShowTooltips
        let overlay = enableOverlay
        let beliefRadar = enableBeliefRadar
        let beliefOverlay = enableBeliefOverlay
        let followTheme = overlayFollowTheme
        let autoPlay = autoPlayEnabled
        let autoJoin = autoJoinEnabled
        let hand = lastHandTiles
        let roundMeta = lastRoundMeta
        let decision = lastDecision
        let belief = lastBelief
        stateLock.unlock()

        let inGame = !hand.isEmpty
        let botInfo: String
        if botLoading {
            botInfo = "Loading ONNX..."
        } else if policyReady {
            botInfo = "ZC211-B+1-S3 (ORT iOS)"
        } else {
            botInfo = "Verify-Only (No Model)"
        }

        let state: [String: Any] = [
            "status": [
                "mitm_running": true,
                "bot_created": policyReady,
                "bot_loading": botLoading,
                "bot_modes": ["4P"],
                "bot_info": botInfo,
                "browser_running": true,
                "client_type": "IOS_WKWEBVIEW",
                "in_game": inGame,
                "calculating": false,
                "syncing": false,
                "error": NSNull()
            ],
            "settings": [
                "ui_theme": theme,
                "ui_color_mode": colorMode,
                "ui_show_tooltips": tooltips,
                "enable_overlay": overlay,
                "enable_belief_radar": beliefRadar,
                "enable_belief_overlay": beliefOverlay,
                "overlay_follow_theme": followTheme,
                "enable_lan_companion": false,
                "enable_automation": autoPlay,
                "auto_join_game": autoJoin,
                "auto_play": autoPlay,
                "auto_join": autoJoin,
                "mitm_port": 0,
                "model_file": MobileConfig.policyModelFilename,
                "delay_random_lower": 0.45,
                "delay_random_upper": 1.35
            ],
            "models": [
                [
                    "name": MobileConfig.policyModelFilename,
                    "badge": policyReady ? "ORT" : "NONE",
                    "size_mb": 21.0
                ]
            ],
            "meta": [
                "platform": [
                    "os": "ios",
                    "device": "onnxruntime-ios-arm64",
                    "lan_enabled": false,
                    "lan_pin": NSNull(),
                    "capabilities": [
                        "browser_control": true,
                        "overlay": true,
                        "proxinject": false,
                        "belief_radar": beliefReady,
                        "policy_model": policyReady,
                        "native_encoder": encoderReady
                    ]
                ]
            ],
            "game": buildGameObject(hand: hand, roundMeta: roundMeta, mySeat: mySeat),
            "reaction": buildReactionObject(decision: decision),
            "belief": (beliefRadar && belief != nil) ? belief! : NSNull()
        ]

        let jsonStr = serializeJson(state)
        stateLock.lock()
        cachedStateJson = jsonStr
        stateLock.unlock()

        if pushToWeb {
            pushCurrentStateToPanel()
        }
    }

    /// P1-2: 透传 `LiqiWireDecoder` 维护的真实局况（`bakaze/kyoku/honba/jikaze`）与绝对座次 `player_reached`
    private func buildGameObject(hand: [String], roundMeta: RoundMeta, mySeat: Int) -> Any {
        guard !hand.isEmpty else { return NSNull() }
        let hasTsumo = (hand.count % 3 == 2)
        let tehai = hasTsumo ? Array(hand.dropLast()) : hand
        let tsumohai = hasTsumo ? (hand.last ?? "") : ""
        let selfReached = (mySeat >= 0 && mySeat < roundMeta.playerReached.count)
            ? roundMeta.playerReached[mySeat]
            : false

        return [
            "my_tehai": tehai,
            "my_tsumohai": tsumohai,
            "bakaze": roundMeta.bakaze,
            "jikaze": roundMeta.jikaze,
            "kyoku": roundMeta.kyoku,
            "honba": roundMeta.honba,
            "self_seat": mySeat,
            "self_reached": selfReached,
            "player_reached": roundMeta.playerReached
        ]
    }

    private func buildReactionObject(decision: PolicyDecision?) -> Any {
        guard let d = decision else { return NSNull() }
        let primaryTile = (d.actionType == "reach") ? (d.reachDahaiTile ?? d.tile) : d.tile
        let title: String
        switch d.actionType {
        case "dahai": title = "切 \(primaryTile ?? "")"
        case "reach": title = "立直 · 切 \(primaryTile ?? "")"
        case "hora": title = "和牌"
        case "pon": title = "碰"
        case "chi": title = "吃"
        case "daiminkan", "ankan", "kakan": title = "杠 \(primaryTile ?? "")"
        case "ryukyoku": title = "流局"
        default: title = "跳过"
        }

        let options: [[String: Any]] = d.topCandidates.map { c in
            let isTile = (c.tile != nil && !(c.tile!.isEmpty))
            let code = c.tile ?? c.actionType
            let label = isTile ? (c.tile ?? "") : c.actionType.uppercased()
            let probPct = (Double(c.probability) * 1000.0).rounded() / 10.0
            return [
                "code": code,
                "label": label,
                "is_tile": isTile,
                "prob": probPct
            ]
        }

        return [
            "type": d.actionType,
            "title": title,
            "primary_tile": primaryTile ?? NSNull(),
            "consumed": [],
            "options": options
        ]
    }

    private func sendResponse(reqId: Int, jsonLiteral: String) {
        DispatchQueue.main.async { [weak self] in
            guard let webView = self?.panelWebView else { return }
            let js = "if (window.__mjcOnNativeResponse) { window.__mjcOnNativeResponse(\(reqId), \(jsonLiteral)); }"
            webView.evaluateJavaScript(js, completionHandler: nil)
        }
    }

    private func serializeJson(_ obj: [String: Any]) -> String {
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let str = String(data: data, encoding: .utf8) else {
            return "{}"
        }
        return str
    }
}
