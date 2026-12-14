import Foundation
#if canImport(onnxruntime_objc)
import onnxruntime_objc
#elseif canImport(onnxruntime)
import onnxruntime
#endif

/// 策略推理候选动作评分
struct PolicyCandidateScore {
    let actionId: Int
    let actionType: String
    let tile: String?
    let qValue: Float
    let probability: Float
}

/// 策略网络单步决策结果（与 Android/PC 同构）
struct PolicyDecision {
    let actionType: String
    let tile: String?
    let reachDahaiTile: String?
    let inferMs: Double
    let topCandidates: [PolicyCandidateScore]
}

/// iOS 端侧离线 ONNX 双模型推理桥接器（BeliefNet 旁路雷达 + ZC211 Policy 决策）
///
/// 关键工程保障：
/// 1. 在后台串行队列异步加载 Bundle 内 `models/*.onnx`，彻底避免阻塞主线程启动；
/// 2. 缺失模型（例如基础校验 IPA）时自动优雅降级，不崩溃且状态面板清晰展示；
/// 3. 输入输出张量命名与数学后处理严格对齐 `BeliefOnnxRunner.kt` 与 `PolicyOnnxRunner.kt`。
final class OnnxInferenceBridge {
    private let loadQueue = DispatchQueue(label: "com.mahjongcopilot.ios.onnx.load", qos: .userInitiated)
    private let stateLock = NSLock()

    private var ortEnv: ORTEnv?
    private var beliefSession: ORTSession?
    private var policySession: ORTSession?
    private var loadingFlag: Bool = true

    var isLoading: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return loadingFlag
    }

    var isBeliefAvailable: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return beliefSession != nil
    }

    var isPolicyAvailable: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return policySession != nil
    }

    /// 异步加载离线双模型，加载完成后通过回调通知上层刷新状态快照
    func loadModelsAsync(completion: @escaping () -> Void) {
        loadQueue.async { [weak self] in
            guard let self = self else { return }
            let env = try? ORTEnv(loggingLevel: .warning)
            let bSession = env.flatMap { self.createSession(env: $0, filename: MobileConfig.beliefModelFilename) }
            let pSession = env.flatMap { self.createSession(env: $0, filename: MobileConfig.policyModelFilename) }

            self.stateLock.lock()
            self.ortEnv = env
            self.beliefSession = bSession
            self.policySession = pSession
            self.loadingFlag = false
            self.stateLock.unlock()

            completion()
        }
    }

    /// 执行 BeliefNet 旁路读牌推理，输出与 `/api/state -> belief` 100% 同构的字典
    func inferBelief(
        obsFlat: [Float],
        opponentRiichi: [Bool],
        handTiles: [String]
    ) -> [String: Any]? {
        stateLock.lock()
        let session = beliefSession
        stateLock.unlock()

        guard let activeSession = session, obsFlat.count == MobileConfig.obsFlatSize else {
            return nil
        }

        let t0 = CFAbsoluteTimeGetCurrent()
        do {
            let obsTensor = try makeFloatTensor(
                obsFlat,
                shape: [1, NSNumber(value: MobileConfig.obsChannels), NSNumber(value: MobileConfig.obsTiles)]
            )
            let outputNames: Set<String> = [
                MobileConfig.tensorShantenProb,
                MobileConfig.tensorWaitsProb,
                MobileConfig.tensorFuritenProb
            ]
            let outputs = try activeSession.run(
                withInputs: [MobileConfig.tensorObs: obsTensor],
                outputNames: outputNames,
                runOptions: nil
            )
            guard let shantenVal = outputs[MobileConfig.tensorShantenProb],
                  let waitsVal = outputs[MobileConfig.tensorWaitsProb],
                  let furitenVal = outputs[MobileConfig.tensorFuritenProb] else {
                return nil
            }
            let shantenFlat = try extractFloatArray(from: shantenVal)
            let waitsFlat = try extractFloatArray(from: waitsVal)
            let furitenFlat = try extractFloatArray(from: furitenVal)

            let expectedShantenLen = MobileConfig.numOpponents * MobileConfig.shantenClasses
            let expectedWaitsLen = MobileConfig.numOpponents * MobileConfig.obsTiles
            guard shantenFlat.count >= expectedShantenLen,
                  waitsFlat.count >= expectedWaitsLen,
                  furitenFlat.count >= MobileConfig.numOpponents else {
                return nil
            }

            let inferMs = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
            return buildContractBeliefDict(
                shantenFlat: shantenFlat,
                waitsFlat: waitsFlat,
                furitenFlat: furitenFlat,
                opponentRiichi: opponentRiichi,
                handTiles: handTiles,
                inferMs: inferMs
            )
        } catch {
            return nil
        }
    }

    /// 执行 ZC211 Policy 推理，完整支持立直听牌掩码跟切与暗杠/加杠二次推理
    func decidePolicy(
        encoder: NativeEncoder,
        canAnkan: Bool,
        canKakan: Bool,
        canDaiminkan: Bool
    ) -> PolicyDecision? {
        stateLock.lock()
        let session = policySession
        stateLock.unlock()

        guard let activeSession = session,
              let encoded = encoder.encodeObsAndMask(atKanSelect: false) else {
            return nil
        }

        let t0 = CFAbsoluteTimeGetCurrent()
        guard let qValues = runPolicySession(activeSession, obsFlat: encoded.obs, mask: encoded.mask),
              let bestAction = argmaxLegal(qValues: qValues, mask: encoded.mask) else {
            return nil
        }
        let topCandidates = buildTopCandidates(
            qValues: qValues,
            mask: encoded.mask,
            limit: MobileConfig.topPolicyCandidates
        )

        let decoded = decodeActionId(bestAction, canDaiminkan: canDaiminkan)
        var resolvedType = decoded.actionType
        var resolvedTile = decoded.tile
        var reachDahaiTile: String? = nil

        // 暗杠 / 加杠二次选牌推理（atKanSelect = true）
        if bestAction == MobileConfig.actionKan && (canAnkan || canKakan) {
            if let kanEnc = encoder.encodeObsAndMask(atKanSelect: true),
               let kanQ = runPolicySession(activeSession, obsFlat: kanEnc.obs, mask: kanEnc.mask),
               let kanIdx = argmaxLegal(qValues: kanQ, mask: kanEnc.mask),
               kanIdx >= 0 && kanIdx < MobileConfig.actionTileCount {
                resolvedTile = MobileConfig.mjaiTiles37[kanIdx]
                resolvedType = (canKakan && !canAnkan) ? "kakan" : "ankan"
            }
        }

        // 立直宣言时调用 libriichi 真实听牌掩码过滤非听牌切牌
        if bestAction == MobileConfig.actionRiichi {
            let effectiveMask = encoder.riichiDiscardMask() ?? encoded.mask
            if let bestDiscard = argmaxLegalTile(qValues: qValues, mask: effectiveMask) {
                reachDahaiTile = MobileConfig.mjaiTiles37[bestDiscard]
            }
        }

        let inferMs = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
        return PolicyDecision(
            actionType: resolvedType,
            tile: resolvedTile,
            reachDahaiTile: reachDahaiTile,
            inferMs: inferMs,
            topCandidates: topCandidates
        )
    }

    // MARK: - 内部推理与张量工具

    private func createSession(env: ORTEnv, filename: String) -> ORTSession? {
        guard let modelURL = resolveModelURL(filename: filename) else {
            return nil
        }
        do {
            let options = try ORTSessionOptions()
            try options.setIntraOpNumThreads(MobileConfig.ortIntraOpThreads)
            try options.setGraphOptimizationLevel(.all)
            return try ORTSession(env: env, modelPath: modelURL.path, sessionOptions: options)
        } catch {
            return nil
        }
    }

    private func resolveModelURL(filename: String) -> URL? {
        guard let resURL = Bundle.main.resourceURL else { return nil }
        let candidate = resURL
            .appendingPathComponent(MobileConfig.modelsBundleFolder, isDirectory: true)
            .appendingPathComponent(filename)
        if FileManager.default.fileExists(atPath: candidate.path) {
            return candidate
        }
        return nil
    }

    private func runPolicySession(
        _ session: ORTSession,
        obsFlat: [Float],
        mask: [Float]
    ) -> [Float]? {
        guard obsFlat.count == MobileConfig.obsFlatSize,
              mask.count == MobileConfig.actionSpace else {
            return nil
        }
        do {
            let obsTensor = try makeFloatTensor(
                obsFlat,
                shape: [1, NSNumber(value: MobileConfig.obsChannels), NSNumber(value: MobileConfig.obsTiles)]
            )
            let maskTensor = try makeFloatTensor(
                mask,
                shape: [1, NSNumber(value: MobileConfig.actionSpace)]
            )
            let outputs = try session.run(
                withInputs: [
                    MobileConfig.tensorObs: obsTensor,
                    MobileConfig.tensorMask: maskTensor
                ],
                outputNames: [MobileConfig.tensorQValues],
                runOptions: nil
            )
            guard let qTensor = outputs[MobileConfig.tensorQValues] else { return nil }
            let qArr = try extractFloatArray(from: qTensor)
            return qArr.count >= MobileConfig.actionSpace ? Array(qArr.prefix(MobileConfig.actionSpace)) : nil
        } catch {
            return nil
        }
    }

    private func makeFloatTensor(_ values: [Float], shape: [NSNumber]) throws -> ORTValue {
        let byteCount = values.count * MemoryLayout<Float>.stride
        let mutableData = NSMutableData(capacity: byteCount) ?? NSMutableData()
        values.withUnsafeBytes { rawBuf in
            if let base = rawBuf.baseAddress {
                mutableData.append(base, length: byteCount)
            }
        }
        return try ORTValue(tensorData: mutableData, elementType: .float, shape: shape)
    }

    private func extractFloatArray(from value: ORTValue) throws -> [Float] {
        let data = try value.tensorData() as Data
        let count = data.count / MemoryLayout<Float>.stride
        var result = [Float](repeating: 0, count: count)
        _ = result.withUnsafeMutableBytes { dst in
            data.copyBytes(to: dst)
        }
        return result
    }

    // MARK: - 契约 JSON 组装与后处理

    private func buildContractBeliefDict(
        shantenFlat: [Float],
        waitsFlat: [Float],
        furitenFlat: [Float],
        opponentRiichi: [Bool],
        handTiles: [String],
        inferMs: Double
    ) -> [String: Any] {
        var opponentsArr: [[String: Any]] = []
        var jointNoHit = [Float](repeating: 1.0, count: MobileConfig.obsTiles)

        for o in 0..<MobileConfig.numOpponents {
            let riichi = o < opponentRiichi.count ? opponentRiichi[o] : false
            let shantenBase = o * MobileConfig.shantenClasses
            let tenpaiProb = clamp01(shantenFlat[shantenBase])

            var expectedShanten: Float = 0
            for k in 0..<MobileConfig.shantenClasses {
                expectedShanten += Float(k) * shantenFlat[shantenBase + k]
            }
            let weight: Float = riichi ? 1.0 : tenpaiProb

            let waitsBase = o * MobileConfig.obsTiles
            var indexedWaits: [(Int, Float)] = []
            indexedWaits.reserveCapacity(MobileConfig.obsTiles)
            for t in 0..<MobileConfig.obsTiles {
                let rawWait = clamp01(waitsFlat[waitsBase + t])
                let effWait = clamp01(rawWait * weight)
                jointNoHit[t] *= (1.0 - effWait)
                indexedWaits.append((t, rawWait))
            }
            indexedWaits.sort { $0.1 > $1.1 }

            let topWaits: [[String: Any]] = indexedWaits.prefix(MobileConfig.topWaitsPerOpponent).map { item in
                [
                    "tile": MobileConfig.mjaiTiles34[item.0],
                    "prob": round4(item.1)
                ]
            }

            opponentsArr.append([
                "rel_seat": o + 1,
                "label": MobileConfig.opponentLabels[o],
                "riichi": riichi,
                "tenpai_prob": round4(tenpaiProb),
                "expected_shanten": round3(expectedShanten),
                "furiten_prob": round4(clamp01(furitenFlat[o])),
                "top_waits": topWaits
            ])
        }

        let jointRisk34: [Float] = jointNoHit.map { clamp01(1.0 - $0) }
        var handRisks: [String: Double] = [:]
        var candidateDanger: [(String, Float)] = []

        if !handTiles.isEmpty {
            var seen = Set<String>()
            for tile in handTiles where !seen.contains(tile) {
                seen.insert(tile)
                if let idx = tileToIndex34(tile) {
                    let risk = jointRisk34[idx]
                    handRisks[tile] = round4(risk)
                    if risk >= MobileConfig.dangerTileThreshold {
                        candidateDanger.append((tile, risk))
                    }
                }
            }
        } else {
            for t in 0..<MobileConfig.obsTiles {
                let risk = jointRisk34[t]
                if risk >= MobileConfig.dangerTileThreshold {
                    candidateDanger.append((MobileConfig.mjaiTiles34[t], risk))
                }
            }
        }
        candidateDanger.sort { $0.1 > $1.1 }

        let dangerTiles: [[String: Any]] = candidateDanger.prefix(MobileConfig.maxDangerTiles).map { item in
            ["tile": item.0, "prob": round4(item.1)]
        }

        return [
            "enabled": true,
            "mode": "4P",
            "infer_ms": round2(inferMs),
            "opponents": opponentsArr,
            "joint_risk_34": jointRisk34.map { round4($0) },
            "hand_risks": handRisks,
            "danger_tiles": dangerTiles
        ]
    }

    private func argmaxLegal(qValues: [Float], mask: [Float]) -> Int? {
        var bestIdx = -1
        var bestVal = -Float.greatestFiniteMagnitude
        let limit = min(qValues.count, mask.count)
        for i in 0..<limit {
            if mask[i] > 0.5 && qValues[i] > bestVal {
                bestVal = qValues[i]
                bestIdx = i
            }
        }
        return bestIdx >= 0 ? bestIdx : nil
    }

    private func argmaxLegalTile(qValues: [Float], mask: [Float]) -> Int? {
        var bestIdx = -1
        var bestVal = -Float.greatestFiniteMagnitude
        let limit = min(MobileConfig.actionTileCount, min(qValues.count, mask.count))
        for i in 0..<limit {
            if mask[i] > 0.5 && qValues[i] > bestVal {
                bestVal = qValues[i]
                bestIdx = i
            }
        }
        return bestIdx >= 0 ? bestIdx : nil
    }

    private func buildTopCandidates(qValues: [Float], mask: [Float], limit: Int) -> [PolicyCandidateScore] {
        let legalIndices = (0..<MobileConfig.actionSpace).filter { mask[$0] > 0.5 }
        guard !legalIndices.isEmpty else { return [] }

        let maxQ = legalIndices.map { qValues[$0] }.max() ?? 0
        let expSum = max(
            legalIndices.reduce(0.0) { $0 + exp(Double(qValues[$1] - maxQ)) },
            1e-9
        )

        return legalIndices
            .sorted { qValues[$0] > qValues[$1] }
            .prefix(limit)
            .map { idx in
                let prob = Float(exp(Double(qValues[idx] - maxQ)) / expSum)
                let decoded = decodeActionId(idx, canDaiminkan: false)
                return PolicyCandidateScore(
                    actionId: idx,
                    actionType: decoded.actionType,
                    tile: decoded.tile,
                    qValue: qValues[idx],
                    probability: prob
                )
            }
    }

    private func decodeActionId(_ actionId: Int, canDaiminkan: Bool) -> (actionType: String, tile: String?) {
        switch actionId {
        case 0..<MobileConfig.actionTileCount:
            return ("dahai", MobileConfig.mjaiTiles37[actionId])
        case MobileConfig.actionRiichi:
            return ("reach", nil)
        case MobileConfig.actionChiLow, MobileConfig.actionChiMid, MobileConfig.actionChiHigh:
            return ("chi", nil)
        case MobileConfig.actionPon:
            return ("pon", nil)
        case MobileConfig.actionKan:
            return (canDaiminkan ? "daiminkan" : "ankan", nil)
        case MobileConfig.actionAgari:
            return ("hora", nil)
        case MobileConfig.actionRyukyoku:
            return ("ryukyoku", nil)
        default:
            return ("none", nil)
        }
    }

    private func tileToIndex34(_ tile: String) -> Int? {
        let norm: String
        switch tile {
        case "5mr": norm = "5m"
        case "5pr": norm = "5p"
        case "5sr": norm = "5s"
        default: norm = tile
        }
        return MobileConfig.mjaiTiles34.firstIndex(of: norm)
    }

    private func clamp01(_ v: Float) -> Float { min(max(v, 0.0), 1.0) }
    private func round2(_ v: Double) -> Double { (v * 100.0).rounded() / 100.0 }
    private func round3(_ v: Float) -> Double { (Double(v) * 1000.0).rounded() / 1000.0 }
    private func round4(_ v: Float) -> Double { (Double(v) * 10000.0).rounded() / 10000.0 }
}
