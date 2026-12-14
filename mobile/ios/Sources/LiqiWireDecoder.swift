import Foundation

/// 不可变局况快照（绝对座次 `playerReached[0..3]`，直接供 UI 渲染真实场风/局数/本场/自风/立直态）
struct RoundMeta {
    let bakaze: String
    let kyoku: Int
    let honba: Int
    let jikaze: String
    let oya: Int
    let playerReached: [Bool]

    static let initial = RoundMeta(
        bakaze: "E",
        kyoku: 1,
        honba: 0,
        jikaze: "E",
        oya: 0,
        playerReached: [false, false, false, false]
    )
}

/// 精简内置 Protobuf Wire 解析器与雀魂 WebSocket 帧解码器（对齐 `liqi.proto` 与二审通过的 `LiqiDecoder.kt`）
///
/// 完整覆盖：
/// 1. 帧头分发：`0x01` NOTIFY、`0x02` REQ（2 字节小端 msg_id）、`0x03` RES（2 字节小端 msg_id）；
/// 2. 座次锁定：优先通过 `.lq.FastTest.authGame` / `enterGame` / `syncGame` 的 REQ(`account_id`) + RES(`seat_list`)
///    精确锁定 `mySeat`；若开局尚未锁座次，则缓存本局 `ActionNewRound` 与后续事件，修正座次时重放绝不丢 `start_kyoku`；
/// 3. 完整状态机：`ActionNewRound`、`ActionDealTile`、`ActionDiscardTile`、`ActionChiPengGang`、`ActionAnGangAddGang`、
///    `ActionHule`、`ActionNoTile`、`ActionLiuJu`、延迟 `reach_accepted`、全动作 `doras` 增量去重与日麻标准理牌排序。
final class LiqiWireDecoder {
    struct DecodedFrame {
        let seatUpdate: UInt8?
        /// 座次修正重建编码器后，需优先重放的本局前置事件（含 `start_kyoku`）
        let replayEvents: [String]
        let mjaiEvents: [String]
        let handTilesSnapshot: [String]?
        let roundMeta: RoundMeta
        let methodName: String
    }

    private struct CachedRoundStart {
        let bakaze: String
        let doraMarker: String
        let kyoku: Int
        let honba: Int
        let kyotaku: Int
        let oya: Int
        let scores: [Int]
        let initial13: [String]
        let extraTsumo: String?
        let extraDoras: [String]
    }

    private(set) var mySeat: UInt8 = 0
    private var seatLocked: Bool = false
    private var accountId: UInt64 = 0
    private var pendingRpcByMsgId: [UInt16: String] = [:]

    private var currentHand: [String] = []
    private var lastDiscardActor: Int = 0
    private var lastDiscardTile: String = ""

    // 延迟补发 reach_accepted 状态（严禁与 ActionDiscardTile 同帧发，待下一条非 ActionHule/非 ActionNewRound 动作到来前补发）
    private var pendingReachAcceptedActor: Int? = nil

    // 已广播宝牌指示牌计数，用于全动作增量去重
    private var seenDoraCount: Int = 0

    // 真实局况状态（绝对座次 0..3）
    private var currentBakaze: String = "E"
    private var currentKyoku: Int = 1
    private var currentHonba: Int = 0
    private var currentOya: Int = 0
    private var playerReached: [Bool] = [false, false, false, false]

    // 未锁座次时的本局事件缓存，防止后续修正座次重建编码器时丢失 start_kyoku
    private var cachedRoundStart: CachedRoundStart? = nil
    private var cachedPostStartEvents: [String] = []

    /// 雀魂 `ActionPrototype` 9 字节 XOR 密钥表
    private static let xorKeys: [UInt8] = [0x84, 0x5E, 0x4E, 0x42, 0x39, 0xA2, 0x1F, 0x60, 0x1C]

    /// 标准日麻理牌顺序（严格对齐 `common/mj_helper.py::MJAI_TILES_SORTED`）
    private static let mjaiTileOrder: [String: Int] = {
        let ordered = [
            "1m", "2m", "3m", "4m", "5mr", "5m", "6m", "7m", "8m", "9m",
            "1p", "2p", "3p", "4p", "5pr", "5p", "6p", "7p", "8p", "9p",
            "1s", "2s", "3s", "4s", "5sr", "5s", "6s", "7s", "8s", "9s",
            "E", "S", "W", "N", "P", "F", "C", "?"
        ]
        var dict: [String: Int] = [:]
        for (idx, tile) in ordered.enumerated() {
            dict[tile] = idx
        }
        return dict
    }()

    /// 获取当前不可变局况快照
    func currentRoundMeta() -> RoundMeta {
        let seatInt = Int(mySeat)
        let jikazeIdx = (seatInt - currentOya + 4) % 4
        return RoundMeta(
            bakaze: currentBakaze,
            kyoku: currentKyoku,
            honba: currentHonba,
            jikaze: windFromIndex(jikazeIdx),
            oya: currentOya,
            playerReached: playerReached
        )
    }

    /// 解码来自 `liqi_ws_hook.js` 的 Base64 二进制帧
    func decodeBase64Frame(_ base64: String) -> DecodedFrame? {
        guard let raw = Data(base64Encoded: base64), raw.count >= 2 else {
            return nil
        }
        let msgType = raw[0]
        switch msgType {
        case 0x01: // NOTIFY
            return handleNotify(raw.subdata(in: 1..<raw.count))
        case 0x02: // REQ (2 字节小端 msgId + Wrapper)
            guard raw.count >= 4 else { return nil }
            let msgId = readUint16LE(raw, offset: 1)
            return handleReq(msgId: msgId, payload: raw.subdata(in: 3..<raw.count))
        case 0x03: // RES (2 字节小端 msgId + Wrapper)
            guard raw.count >= 4 else { return nil }
            let msgId = readUint16LE(raw, offset: 1)
            return handleRes(msgId: msgId, payload: raw.subdata(in: 3..<raw.count))
        default:
            return nil
        }
    }

    // MARK: - NOTIFY / REQ / RES 分发

    private func handleNotify(_ payload: Data) -> DecodedFrame? {
        guard let (methodName, bodyData) = parseWrapper(payload) else { return nil }
        if methodName == ".lq.ActionPrototype" {
            return decodeActionPrototype(bodyData)
        }
        return DecodedFrame(
            seatUpdate: nil,
            replayEvents: [],
            mjaiEvents: [],
            handTilesSnapshot: nil,
            roundMeta: currentRoundMeta(),
            methodName: methodName
        )
    }

    private func handleReq(msgId: UInt16, payload: Data) -> DecodedFrame? {
        guard let (methodName, bodyData) = parseWrapper(payload) else { return nil }
        pendingRpcByMsgId[msgId] = methodName

        // ReqAuthGame { uint32 account_id = 1; }（同构兼容 enterGame / syncGame）
        if methodName == ".lq.FastTest.authGame"
            || methodName == ".lq.FastTest.enterGame"
            || methodName == ".lq.FastTest.syncGame" {
            let fields = parseProtoFields(bodyData)
            if let acc = fields[1]?.first?.varint, acc > 0 {
                accountId = acc
            }
        }
        return DecodedFrame(
            seatUpdate: nil,
            replayEvents: [],
            mjaiEvents: [],
            handTilesSnapshot: nil,
            roundMeta: currentRoundMeta(),
            methodName: methodName
        )
    }

    private func handleRes(msgId: UInt16, payload: Data) -> DecodedFrame? {
        let methodName = pendingRpcByMsgId.removeValue(forKey: msgId) ?? ""
        guard let (wrapperName, bodyData) = parseWrapper(payload) else { return nil }
        let resolvedMethod = methodName.isEmpty ? wrapperName : methodName

        // 登录 / 账户信息响应补捕 account_id
        if resolvedMethod == ".lq.Lobby.oauth2Login" || resolvedMethod == ".lq.Lobby.fetchAccountInfo" {
            let fields = parseProtoFields(bodyData)
            if let acc = fields[2]?.first?.varint, acc > 0, accountId == 0 {
                accountId = acc
            }
        }

        // ResAuthGame { repeated uint32 seat_list = 3; }
        if resolvedMethod == ".lq.FastTest.authGame"
            || resolvedMethod == ".lq.FastTest.enterGame"
            || resolvedMethod == ".lq.FastTest.syncGame" {
            let fields = parseProtoFields(bodyData)
            let seatList = readUInt64List(fields, fieldNumber: 3)
            if accountId > 0, let idx = seatList.firstIndex(of: accountId), idx < 4 {
                let newSeat = UInt8(idx)
                let changed = (newSeat != mySeat) || !seatLocked
                mySeat = newSeat
                seatLocked = true
                let replay = changed ? buildReplayEventsForCurrentRound() : []
                return DecodedFrame(
                    seatUpdate: changed ? newSeat : nil,
                    replayEvents: replay,
                    mjaiEvents: [],
                    handTilesSnapshot: currentHand.isEmpty ? nil : currentHand,
                    roundMeta: currentRoundMeta(),
                    methodName: resolvedMethod
                )
            }
        }

        return DecodedFrame(
            seatUpdate: nil,
            replayEvents: [],
            mjaiEvents: [],
            handTilesSnapshot: nil,
            roundMeta: currentRoundMeta(),
            methodName: resolvedMethod
        )
    }

    // MARK: - ActionPrototype 状态机

    /// 解析 `.lq.ActionPrototype { uint32 step = 1; string name = 2; bytes data = 3; }`
    private func decodeActionPrototype(_ data: Data) -> DecodedFrame? {
        let fields = parseProtoFields(data)
        guard let nameBytes = fields[2]?.first?.bytes,
              let actionName = String(data: nameBytes, encoding: .utf8),
              let encryptedBytes = fields[3]?.first?.bytes else {
            return nil
        }
        let plain = decryptMajsoulPayload(encryptedBytes)
        let actionFields = parseProtoFields(plain)

        var outEvents: [String] = []
        var seatUpdate: UInt8? = nil
        var replayEvents: [String] = []

        // 延迟补发 reach_accepted：仅当下一条非 ActionHule / 非 ActionNewRound 动作到来前补发
        if actionName == "ActionNewRound" {
            pendingReachAcceptedActor = nil
        } else if let pendingActor = pendingReachAcceptedActor {
            pendingReachAcceptedActor = nil
            if actionName != "ActionHule" {
                if pendingActor >= 0 && pendingActor < 4 {
                    playerReached[pendingActor] = true
                }
                if let ev = serializeJson(["type": "reach_accepted", "actor": pendingActor]) {
                    outEvents.append(ev)
                }
            }
        }

        switch actionName {
        case "ActionNewRound":
            outEvents.append(contentsOf: handleNewRound(actionFields))

        case "ActionDealTile":
            let (dealEvents, detectedSeat, dealReplay) = handleDealTile(actionFields)
            seatUpdate = detectedSeat
            replayEvents = dealReplay
            outEvents.append(contentsOf: dealEvents)

        case "ActionDiscardTile":
            outEvents.append(contentsOf: handleDiscardTile(actionFields))

        case "ActionChiPengGang":
            outEvents.append(contentsOf: handleChiPengGang(actionFields))

        case "ActionAnGangAddGang":
            outEvents.append(contentsOf: handleAnGangAddGang(actionFields))

        case "ActionHule":
            if let ev = serializeJson(["type": "end_kyoku"]) {
                outEvents.append(ev)
            }
            cachedRoundStart = nil
            cachedPostStartEvents.removeAll()

        case "ActionNoTile", "ActionLiuJu":
            if let ryu = serializeJson(["type": "ryukyoku"]) {
                outEvents.append(ryu)
            }
            if let end = serializeJson(["type": "end_kyoku"]) {
                outEvents.append(end)
            }
            cachedRoundStart = nil
            cachedPostStartEvents.removeAll()

        default:
            break
        }

        // 若座次尚未通过 authGame 锁定，记录本局 start_kyoku 之后的所有事件供座次修正时重放
        if !seatLocked && actionName != "ActionNewRound" && cachedRoundStart != nil && !outEvents.isEmpty {
            cachedPostStartEvents.append(contentsOf: outEvents)
        }

        return DecodedFrame(
            seatUpdate: seatUpdate,
            replayEvents: replayEvents,
            mjaiEvents: outEvents,
            handTilesSnapshot: currentHand.isEmpty ? nil : currentHand,
            roundMeta: currentRoundMeta(),
            methodName: actionName
        )
    }

    /// `ActionNewRound`:
    /// `1=chang, 2=ju, 3=ben, 4=repeated string tiles, 5=string dora, 6=repeated int32 scores, 8=uint32 liqibang, 14=repeated string doras`
    private func handleNewRound(_ fields: [Int: [ProtoValue]]) -> [String] {
        pendingReachAcceptedActor = nil
        playerReached = [false, false, false, false]
        cachedPostStartEvents.removeAll()

        let chang = Int(fields[1]?.first?.varint ?? 0)
        let ju = Int(fields[2]?.first?.varint ?? 0)
        let ben = Int(fields[3]?.first?.varint ?? 0)
        let rawTiles = readStringList(fields, fieldNumber: 4).map(majsoulTileToMjai)
        let singleDora = readString(fields, fieldNumber: 5).map(majsoulTileToMjai) ?? ""
        let rawScores = readSignedIntList(fields, fieldNumber: 6)
        let liqibang = Int(fields[8]?.first?.varint ?? 0)
        let doras = readStringList(fields, fieldNumber: 14).map(majsoulTileToMjai)

        let doraMarker: String
        if let firstDora = doras.first, !firstDora.isEmpty {
            doraMarker = firstDora
        } else if !singleDora.isEmpty {
            doraMarker = singleDora
        } else {
            doraMarker = "1m"
        }

        // 初始化已见宝牌指示牌计数（start_kyoku 携带第 1 张）
        seenDoraCount = (!doras.isEmpty || !singleDora.isEmpty) ? 1 : 0

        let oyaSeat = ju % 4
        currentBakaze = windFromIndex(chang)
        currentOya = oyaSeat
        currentKyoku = ju + 1
        currentHonba = ben

        let sortedTiles = sortMjaiTiles(rawTiles)
        currentHand = sortedTiles

        // 庄家 14 张拆出最后 1 张作为首巡自家 tsumo；非庄家 13 张补发庄家首巡 tsumo ("?")
        let initial13: [String]
        let extraTsumo: String?
        if sortedTiles.count == 14 {
            initial13 = Array(sortedTiles.prefix(13))
            extraTsumo = sortedTiles[13]
        } else {
            initial13 = sortedTiles
            extraTsumo = nil
        }

        let scores = rawScores.count >= 4 ? Array(rawScores.prefix(4)) : [25000, 25000, 25000, 25000]
        var extraDoras: [String] = []
        if doras.count > seenDoraCount {
            extraDoras = Array(doras[seenDoraCount..<doras.count]).filter { !$0.isEmpty }
            seenDoraCount = doras.count
        }

        let roundStart = CachedRoundStart(
            bakaze: currentBakaze,
            doraMarker: doraMarker,
            kyoku: currentKyoku,
            honba: currentHonba,
            kyotaku: liqibang,
            oya: oyaSeat,
            scores: scores,
            initial13: initial13,
            extraTsumo: extraTsumo,
            extraDoras: extraDoras
        )
        cachedRoundStart = roundStart

        return buildStartKyokuEvents(from: roundStart, seat: Int(mySeat))
    }

    /// `ActionDealTile`: `1=seat, 2=tile, 6=repeated string doras`
    private func handleDealTile(_ fields: [Int: [ProtoValue]]) -> ([String], UInt8?, [String]) {
        let seat = Int(fields[1]?.first?.varint ?? 0)
        let tileRaw = readString(fields, fieldNumber: 2) ?? ""
        let pai = tileRaw.isEmpty ? "?" : majsoulTileToMjai(tileRaw)

        var seatUpdate: UInt8? = nil
        var replayEvents: [String] = []

        // 兜底座次修正：若 authGame 未捕获到，首次收到带明牌 tile 的摸牌即精确锁定 mySeat 并重放本局前置事件
        if !tileRaw.isEmpty && seat >= 0 && seat < 4 {
            let newSeat = UInt8(seat)
            if newSeat != mySeat {
                mySeat = newSeat
                seatLocked = true
                seatUpdate = newSeat
                replayEvents = buildReplayEventsForCurrentRound()
            } else {
                seatLocked = true
            }
        }

        var events: [String] = []
        emitNewDoras(fields, fieldNumber: 6, into: &events)

        if seat == Int(mySeat) && pai != "?" {
            // 保持手牌前部按日麻顺序排序，刚摸进的牌置于最右端
            currentHand = sortMjaiTiles(currentHand)
            currentHand.append(pai)
        }

        let tsumoPai = (seat == Int(mySeat) && pai != "?") ? pai : "?"
        if let ev = serializeJson(["type": "tsumo", "actor": seat, "pai": tsumoPai]) {
            events.append(ev)
        }
        return (events, seatUpdate, replayEvents)
    }

    /// `ActionDiscardTile`: `1=seat, 2=tile, 3=is_liqi, 5=moqie, 8=doras, 9=is_wliqi`
    private func handleDiscardTile(_ fields: [Int: [ProtoValue]]) -> [String] {
        var events: [String] = []
        emitNewDoras(fields, fieldNumber: 8, into: &events)

        let seat = Int(fields[1]?.first?.varint ?? 0)
        let tileRaw = readString(fields, fieldNumber: 2) ?? "1m"
        let isLiqi = (fields[3]?.first?.varint ?? 0) != 0
        let moqie = (fields[5]?.first?.varint ?? 0) != 0
        let isWliqi = (fields[9]?.first?.varint ?? 0) != 0
        let pai = majsoulTileToMjai(tileRaw)

        if isLiqi || isWliqi {
            if seat >= 0 && seat < 4 {
                playerReached[seat] = true
            }
            // 仅发 reach 并挂起 pendingReachAcceptedActor，严禁同帧补发 reach_accepted
            pendingReachAcceptedActor = seat
            if let reachEv = serializeJson(["type": "reach", "actor": seat]) {
                events.append(reachEv)
            }
        }

        if seat == Int(mySeat), let idx = currentHand.firstIndex(of: pai) {
            currentHand.remove(at: idx)
            currentHand = sortMjaiTiles(currentHand)
        }

        lastDiscardActor = seat
        lastDiscardTile = pai

        if let dahaiEv = serializeJson([
            "type": "dahai",
            "actor": seat,
            "pai": pai,
            "tsumogiri": moqie
        ]) {
            events.append(dahaiEv)
        }
        return events
    }

    /// `ActionChiPengGang`: `1=seat, 2=type(0:chi,1:pon,2:daiminkan), 3=repeated string tiles, 4=repeated uint32 froms`
    private func handleChiPengGang(_ fields: [Int: [ProtoValue]]) -> [String] {
        let seat = Int(fields[1]?.first?.varint ?? 0)
        let actionType = Int(fields[2]?.first?.varint ?? 0)
        let tiles = readStringList(fields, fieldNumber: 3).map(majsoulTileToMjai)
        let froms = readUInt64List(fields, fieldNumber: 4).map { Int($0) }

        var consumed: [String] = []
        var target = lastDiscardActor
        var pai = lastDiscardTile

        for i in 0..<tiles.count {
            let fromSeat = i < froms.count ? froms[i] : seat
            if fromSeat != seat {
                target = fromSeat
                pai = tiles[i]
            } else {
                consumed.append(tiles[i])
            }
        }

        if seat == Int(mySeat) {
            for tile in consumed {
                if let idx = currentHand.firstIndex(of: tile) {
                    currentHand.remove(at: idx)
                }
            }
            currentHand = sortMjaiTiles(currentHand)
        }

        let mjaiType: String
        switch actionType {
        case 0: mjaiType = "chi"
        case 1: mjaiType = "pon"
        default: mjaiType = "daiminkan"
        }

        let obj: [String: Any] = [
            "type": mjaiType,
            "actor": seat,
            "target": target,
            "pai": pai,
            "consumed": consumed
        ]
        return serializeJson(obj).map { [$0] } ?? []
    }

    /// `ActionAnGangAddGang`: `1=seat, 2=type(2:kakan,3:ankan), 3=string tiles, 6=repeated string doras`
    private func handleAnGangAddGang(_ fields: [Int: [ProtoValue]]) -> [String] {
        var events: [String] = []
        emitNewDoras(fields, fieldNumber: 6, into: &events)

        let seat = Int(fields[1]?.first?.varint ?? 0)
        let actionType = Int(fields[2]?.first?.varint ?? 3)
        let tile = majsoulTileToMjai(readString(fields, fieldNumber: 3) ?? "1m")
        let baseTile = deaka(tile)

        if actionType == 2 { // 加杠 kakan
            if seat == Int(mySeat), let idx = currentHand.firstIndex(of: tile) {
                currentHand.remove(at: idx)
                currentHand = sortMjaiTiles(currentHand)
            }
            let consumed = buildKakanConsumed(tile: tile, baseTile: baseTile)
            if let ev = serializeJson([
                "type": "kakan",
                "actor": seat,
                "pai": tile,
                "consumed": consumed
            ]) {
                events.append(ev)
            }
        } else { // 暗杠 ankan
            let consumed = buildAnkanConsumed(baseTile: baseTile)
            if seat == Int(mySeat) {
                for t in consumed {
                    if let idx = currentHand.firstIndex(of: t) {
                        currentHand.remove(at: idx)
                    }
                }
                currentHand = sortMjaiTiles(currentHand)
            }
            if let ev = serializeJson([
                "type": "ankan",
                "actor": seat,
                "consumed": consumed
            ]) {
                events.append(ev)
            }
        }
        return events
    }

    // MARK: - 辅助工具：重放、宝牌去重、理牌排序、XOR 解密

    private func buildStartKyokuEvents(from start: CachedRoundStart, seat: Int) -> [String] {
        let unknownHand = Array(repeating: "?", count: 13)
        var tehais = Array(repeating: unknownHand, count: 4)
        if seat >= 0 && seat < 4 && start.initial13.count == 13 {
            tehais[seat] = start.initial13
        }

        var events: [String] = []
        let startObj: [String: Any] = [
            "type": "start_kyoku",
            "bakaze": start.bakaze,
            "dora_marker": start.doraMarker,
            "kyoku": start.kyoku,
            "honba": start.honba,
            "kyotaku": start.kyotaku,
            "oya": start.oya,
            "scores": start.scores,
            "tehais": tehais
        ]
        if let json = serializeJson(startObj) {
            events.append(json)
        }

        for marker in start.extraDoras {
            if let ev = serializeJson(["type": "dora", "dora_marker": marker]) {
                events.append(ev)
            }
        }

        if let extra = start.extraTsumo {
            if let ev = serializeJson(["type": "tsumo", "actor": seat, "pai": extra]) {
                events.append(ev)
            }
        } else if start.initial13.count == 13 {
            if let ev = serializeJson(["type": "tsumo", "actor": start.oya, "pai": "?"]) {
                events.append(ev)
            }
        }
        return events
    }

    private func buildReplayEventsForCurrentRound() -> [String] {
        guard let start = cachedRoundStart else { return [] }
        var replay = buildStartKyokuEvents(from: start, seat: Int(mySeat))
        replay.append(contentsOf: cachedPostStartEvents)
        return replay
    }

    private func emitNewDoras(_ fields: [Int: [ProtoValue]], fieldNumber: Int, into out: inout [String]) {
        let doras = readStringList(fields, fieldNumber: fieldNumber)
        if doras.count > seenDoraCount {
            for i in seenDoraCount..<doras.count {
                let marker = majsoulTileToMjai(doras[i])
                if !marker.isEmpty, let ev = serializeJson(["type": "dora", "dora_marker": marker]) {
                    out.append(ev)
                }
            }
            seenDoraCount = doras.count
        }
    }

    private func sortMjaiTiles(_ tiles: [String]) -> [String] {
        return tiles.sorted { lhs, rhs in
            let l = Self.mjaiTileOrder[lhs] ?? Int.max
            let r = Self.mjaiTileOrder[rhs] ?? Int.max
            return l < r
        }
    }

    private func buildAnkanConsumed(baseTile: String) -> [String] {
        switch baseTile {
        case "5m": return ["5mr", "5m", "5m", "5m"]
        case "5p": return ["5pr", "5p", "5p", "5p"]
        case "5s": return ["5sr", "5s", "5s", "5s"]
        default: return [baseTile, baseTile, baseTile, baseTile]
        }
    }

    private func buildKakanConsumed(tile: String, baseTile: String) -> [String] {
        var list = [baseTile, baseTile, baseTile]
        if (baseTile == "5m" || baseTile == "5p" || baseTile == "5s") && !tile.hasSuffix("r") {
            list[0] = "\(baseTile)r"
        }
        return list
    }

    private func deaka(_ tile: String) -> String {
        switch tile {
        case "5mr": return "5m"
        case "5pr": return "5p"
        case "5sr": return "5s"
        default: return tile
        }
    }

    private func windFromIndex(_ idx: Int) -> String {
        return MobileConfig.windNames[(idx % 4 + 4) % 4]
    }

    private func decryptMajsoulPayload(_ encrypted: Data) -> Data {
        let count = encrypted.count
        var out = Data(count: count)
        let keys = Self.xorKeys
        for i in 0..<count {
            let u = (23 ^ count) + 5 * i + Int(keys[i % keys.count])
            out[i] = encrypted[i] ^ UInt8(u & 0xFF)
        }
        return out
    }

    private func majsoulTileToMjai(_ tile: String) -> String {
        switch tile {
        case "0m": return "5mr"
        case "0p": return "5pr"
        case "0s": return "5sr"
        case "1z": return "E"
        case "2z": return "S"
        case "3z": return "W"
        case "4z": return "N"
        case "5z": return "P"
        case "6z": return "F"
        case "7z": return "C"
        default: return tile
        }
    }

    private func serializeJson(_ obj: [String: Any]) -> String? {
        guard let data = try? JSONSerialization.data(withJSONObject: obj) else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private func readUint16LE(_ data: Data, offset: Int) -> UInt16 {
        return UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
    }

    // MARK: - 极简 Protobuf Wire 解析器

    private struct ProtoValue {
        let varint: UInt64?
        let bytes: Data?
    }

    private func parseWrapper(_ payload: Data) -> (String, Data)? {
        let fields = parseProtoFields(payload)
        guard let nameBytes = fields[1]?.first?.bytes,
              let name = String(data: nameBytes, encoding: .utf8) else {
            return nil
        }
        let body = fields[2]?.first?.bytes ?? Data()
        return (name, body)
    }

    private func readString(_ fields: [Int: [ProtoValue]], fieldNumber: Int) -> String? {
        guard let b = fields[fieldNumber]?.first?.bytes else { return nil }
        return String(data: b, encoding: .utf8)
    }

    private func readStringList(_ fields: [Int: [ProtoValue]], fieldNumber: Int) -> [String] {
        return (fields[fieldNumber] ?? []).compactMap { val in
            guard let b = val.bytes else { return nil }
            return String(data: b, encoding: .utf8)
        }
    }

    /// 兼容 Protobuf 3 packed（wireType=2）与 unpacked（wireType=0）的无符号整数列表
    private func readUInt64List(_ fields: [Int: [ProtoValue]], fieldNumber: Int) -> [UInt64] {
        var result: [UInt64] = []
        for item in fields[fieldNumber] ?? [] {
            if let v = item.varint {
                result.append(v)
            } else if let b = item.bytes {
                result.append(contentsOf: parsePackedVarints(b))
            }
        }
        return result
    }

    /// 兼容 Protobuf 3 packed 与 unpacked 的有符号 int32 列表（如 scores）
    private func readSignedIntList(_ fields: [Int: [ProtoValue]], fieldNumber: Int) -> [Int] {
        return readUInt64List(fields, fieldNumber: fieldNumber).map {
            Int(Int32(truncatingIfNeeded: $0))
        }
    }

    private func parseProtoFields(_ data: Data) -> [Int: [ProtoValue]] {
        var result: [Int: [ProtoValue]] = [:]
        var offset = 0
        let count = data.count

        while offset < count {
            guard let tag = readVarint(data, offset: &offset) else { break }
            let fieldNumber = Int(tag >> 3)
            let wireType = Int(tag & 0x07)

            switch wireType {
            case 0: // Varint
                guard let val = readVarint(data, offset: &offset) else { return result }
                result[fieldNumber, default: []].append(ProtoValue(varint: val, bytes: nil))
            case 1: // 64-bit
                guard offset + 8 <= count else { return result }
                offset += 8
            case 2: // Length-delimited
                guard let lenU64 = readVarint(data, offset: &offset) else { return result }
                let len = Int(lenU64)
                guard len >= 0, offset + len <= count else { return result }
                let slice = data.subdata(in: offset..<(offset + len))
                offset += len
                result[fieldNumber, default: []].append(ProtoValue(varint: nil, bytes: slice))
            case 5: // 32-bit
                guard offset + 4 <= count else { return result }
                offset += 4
            default:
                return result
            }
        }
        return result
    }

    private func parsePackedVarints(_ data: Data) -> [UInt64] {
        var values: [UInt64] = []
        var offset = 0
        while offset < data.count {
            guard let v = readVarint(data, offset: &offset) else { break }
            values.append(v)
        }
        return values
    }

    private func readVarint(_ data: Data, offset: inout Int) -> UInt64? {
        var result: UInt64 = 0
        var shift: UInt64 = 0
        while offset < data.count && shift < 64 {
            let byte = data[offset]
            offset += 1
            result |= UInt64(byte & 0x7F) << shift
            if (byte & 0x80) == 0 {
                return result
            }
            shift += 7
        }
        return nil
    }
}
