package com.mahjongcopilot.mobile

import android.content.Context
import android.util.Base64
import android.util.Log
import com.google.protobuf.CodedInputStream
import com.google.protobuf.MessageLite
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap

/**
 * 雀魂 WebSocket 二进制协议（Liqi Protobuf）端侧解码器与 MJAI 事件转换器
 *
 * 严格对齐仓库根目录 `liqi.py` 与 `game/game_state.py`：
 * 1. 包头分发：`0x01` NOTIFY、`0x02` REQ（2 字节小端 msg_id）、`0x03` RES（2 字节小端 msg_id）；
 * 2. 使用 `assets/rpc_map.json` 维护 `msg_id -> (method, responseType)` 映射；
 * 3. 支持 9 字节 XOR 解密 `ActionPrototype.data` 与 `syncGame/enterGame` 的 `gameRestore` 断线重连恢复；
 * 4. 严格维护延迟 `reach_accepted`、宝牌增量去重、非庄家首巡 `tsumo`、雀魂标准理牌排序、真实局况与吃/杠候选透传。
 */
class LiqiDecoder(context: Context) {

    enum class MsgType(val code: Int) {
        NOTIFY(1),
        REQ(2),
        RES(3);

        companion object {
            fun fromByte(b: Byte): MsgType? = entries.firstOrNull { it.code == (b.toInt() and 0xFF) }
        }
    }

    /** 不可变局况快照（供 MainActivity 线程安全渲染真实场风/局数/本场/自风/立直态） */
    data class RoundMeta(
        val bakaze: String = "E",
        val kyoku: Int = 1,
        val honba: Int = 0,
        val jikaze: String = "E",
        val oya: Int = 0,
        val playerReached: List<Boolean> = listOf(false, false, false, false)
    )

    /** 雀魂单条操作候选（如吃/碰/暗杠/加杠的真实 combination 列表，已转标准 MJAI 牌名并排序） */
    data class OperationCandidate(
        val msType: Int,
        val combinations: List<List<String>>
    )

    /** 解码结果：可能产生 0..N 条 MJAI 事件，以及可选的局况/手牌/候选操作/生命周期快照 */
    data class DecodeResult(
        val method: String,
        val msgType: MsgType,
        val mjaiEvents: List<String> = emptyList(),
        val seatUpdate: Int? = null,
        val handTilesSnapshot: List<String>? = null,
        val roundMetaSnapshot: RoundMeta? = null,
        val operationCandidates: List<OperationCandidate> = emptyList(),
        val lastDiscardTile: String = "",
        val lifecycleHint: GameLifecycleHint? = null
    )

    enum class GameLifecycleHint {
        IN_LOBBY,
        GAME_STARTED,
        GAME_ENDED,
        GAME_TERMINATED
    }

    private data class RpcMeta(val requestType: String, val responseType: String)
    private data class PendingRpc(val method: String, val responseType: String)

    // 严格对齐 liqi.py 的 9 字节 XOR 密钥
    private val xorKeys = intArrayOf(0x84, 0x5e, 0x4e, 0x42, 0x39, 0xa2, 0x1f, 0x60, 0x1c)
    private val rpcMap: Map<String, RpcMeta> = loadRpcMap(context)
    private val pendingResMap = ConcurrentHashMap<Int, PendingRpc>()

    // 对局上下文（严格由单线程 inferenceExecutor 顺序访问）
    @Volatile
    var mySeat: Int = 0
        private set
    private var accountId: Long = 0L
    private var lastDiscardActor: Int = 0
    private var lastDiscardTile: String = ""

    // P0-1: 延迟补发 reach_accepted 状态（严禁同帧补发，待下一条非 ActionHule 动作到来前补发）
    private var pendingReachAcceptedActor: Int? = null

    // P0-2: 已广播宝牌指示牌计数，用于全动作增量去重
    private var seenDoraCount: Int = 0

    // P1-3: 真实局况字段
    private var currentBakaze: String = "E"
    private var currentKyoku: Int = 1
    private var currentHonba: Int = 0
    private var currentOya: Int = 0
    private val playerReached = BooleanArray(4)

    // P0-4(a): 有序手牌（前 13 张按雀魂规则排序，摸牌时刚摸进的牌位于最右端）
    private val currentHand = mutableListOf<String>()

    // P0-5: 最近一次操作提示中的合法吃/杠组合
    private var lastOperationCandidates: List<OperationCandidate> = emptyList()

    /** 获取当前不可变局况快照 */
    fun currentRoundMeta(): RoundMeta = RoundMeta(
        bakaze = currentBakaze,
        kyoku = currentKyoku,
        honba = currentHonba,
        jikaze = windFromIndex((mySeat - currentOya + 4) % 4),
        oya = currentOya,
        playerReached = playerReached.toList()
    )

    /** 重置会话级状态（断线重连或重新开局时调用） */
    fun resetSession() {
        pendingResMap.clear()
        pendingReachAcceptedActor = null
        seenDoraCount = 0
        playerReached.fill(false)
        currentHand.clear()
        lastOperationCandidates = emptyList()
    }

    /** 入口：接收来自 `liqi_ws_hook.js` 按序传回的 Base64 二进制帧 */
    fun decodeBase64Frame(base64Payload: String): DecodeResult? {
        if (base64Payload.isBlank()) return null
        val bytes = try {
            Base64.decode(base64Payload, Base64.DEFAULT)
        } catch (e: IllegalArgumentException) {
            Log.w(TAG, "Base64 解码失败: ${e.message}")
            return null
        }
        return decodeRawFrame(bytes)
    }

    /** 解码单帧原始 WebSocket 二进制字节流 */
    fun decodeRawFrame(buf: ByteArray): DecodeResult? {
        if (buf.size < 2) return null
        val msgType = MsgType.fromByte(buf[0]) ?: return null

        return when (msgType) {
            MsgType.NOTIFY -> handleNotify(buf.copyOfRange(1, buf.size))
            MsgType.REQ -> {
                if (buf.size < 4) return null
                val msgId = readUint16LE(buf, 1)
                handleReq(msgId, buf.copyOfRange(3, buf.size))
            }
            MsgType.RES -> {
                if (buf.size < 4) return null
                val msgId = readUint16LE(buf, 1)
                handleRes(msgId, buf.copyOfRange(3, buf.size))
            }
        }
    }

    /** 9 字节 XOR 解密（与 `liqi.py::decode` 逐字节等价） */
    fun xorDecode(data: ByteArray): ByteArray {
        val out = data.copyOf()
        val len = out.size
        for (i in 0 until len) {
            val u = ((23 xor len) + 5 * i + xorKeys[i % xorKeys.size]) and 0xFF
            out[i] = ((out[i].toInt() and 0xFF) xor u).toByte()
        }
        return out
    }

    private fun handleNotify(payload: ByteArray): DecodeResult? {
        val (methodName, bodyBytes) = parseWrapper(payload) ?: return null
        return when (methodName) {
            METHOD_ACTION_PROTOTYPE -> {
                val proto = parseProtoByName("ActionPrototype", bodyBytes) ?: return null
                val actionName = invokeStringGetter(proto, "getName")
                val encryptedBytes = invokeBytesGetter(proto, "getData")
                val decodedBytes = xorDecode(encryptedBytes)
                val mjaiEvents = convertActionToMjai(actionName, decodedBytes)
                DecodeResult(
                    method = "$methodName:$actionName",
                    msgType = MsgType.NOTIFY,
                    mjaiEvents = mjaiEvents,
                    handTilesSnapshot = currentHand.toList(),
                    roundMetaSnapshot = currentRoundMeta(),
                    operationCandidates = lastOperationCandidates,
                    lastDiscardTile = lastDiscardTile
                )
            }
            METHOD_NOTIFY_GAME_END -> DecodeResult(
                method = methodName,
                msgType = MsgType.NOTIFY,
                lifecycleHint = GameLifecycleHint.GAME_ENDED
            )
            METHOD_NOTIFY_GAME_TERMINATE -> DecodeResult(
                method = methodName,
                msgType = MsgType.NOTIFY,
                lifecycleHint = GameLifecycleHint.GAME_TERMINATED
            )
            else -> DecodeResult(method = methodName, msgType = MsgType.NOTIFY)
        }
    }

    private fun handleReq(msgId: Int, payload: ByteArray): DecodeResult? {
        val (methodName, bodyBytes) = parseWrapper(payload) ?: return null
        val meta = rpcMap[methodName]
        if (meta != null) {
            pendingResMap[msgId] = PendingRpc(methodName, meta.responseType)
        }
        // 在 authGame / enterGame / syncGame 请求中提前捕获玩家 accountId，便于后续识别自身座次
        if ((methodName == METHOD_AUTH_GAME || methodName == METHOD_ENTER_GAME || methodName == METHOD_SYNC_GAME) && meta != null) {
            val reqObj = parseProtoByName(meta.requestType, bodyBytes)
            if (reqObj != null) {
                val acc = invokeLongGetter(reqObj, "getAccountId")
                if (acc > 0L) accountId = acc
            }
        }
        return DecodeResult(method = methodName, msgType = MsgType.REQ)
    }

    private fun handleRes(msgId: Int, payload: ByteArray): DecodeResult? {
        val pending = pendingResMap.remove(msgId) ?: return null
        val (_, bodyBytes) = parseWrapper(payload) ?: return null
        val resObj = parseProtoByName(pending.responseType, bodyBytes)

        return when (pending.method) {
            METHOD_OAUTH2_LOGIN, METHOD_FETCH_ACCOUNT_INFO -> {
                if (resObj != null) {
                    val acc = invokeLongGetter(resObj, "getAccountId")
                    if (acc > 0L) accountId = acc
                }
                DecodeResult(
                    method = pending.method,
                    msgType = MsgType.RES,
                    lifecycleHint = GameLifecycleHint.IN_LOBBY
                )
            }
            METHOD_AUTH_GAME -> {
                val detectedSeat = detectSeatFromResponse(resObj)
                if (detectedSeat != null) mySeat = detectedSeat
                DecodeResult(
                    method = pending.method,
                    msgType = MsgType.RES,
                    seatUpdate = detectedSeat,
                    roundMetaSnapshot = currentRoundMeta(),
                    lifecycleHint = GameLifecycleHint.GAME_STARTED
                )
            }
            METHOD_SYNC_GAME, METHOD_ENTER_GAME -> {
                // P1-5: 断线重连响应中同步识别 seat，恢复 snapshot 局况并重放 actions
                val detectedSeat = detectSeatFromResponse(resObj)
                if (detectedSeat != null) mySeat = detectedSeat
                val restoredEvents = extractSyncGameRestoreEvents(resObj)
                DecodeResult(
                    method = pending.method,
                    msgType = MsgType.RES,
                    mjaiEvents = restoredEvents,
                    seatUpdate = detectedSeat,
                    handTilesSnapshot = currentHand.toList(),
                    roundMetaSnapshot = currentRoundMeta(),
                    operationCandidates = lastOperationCandidates,
                    lastDiscardTile = lastDiscardTile,
                    lifecycleHint = GameLifecycleHint.GAME_STARTED
                )
            }
            else -> DecodeResult(method = pending.method, msgType = MsgType.RES)
        }
    }

    /**
     * P1-5: 断线重连恢复
     * 解析 `syncGame/enterGame` 响应中的 `gameRestore.snapshot`（恢复初始局况/宝牌数/手牌）
     * 并顺序重放 `gameRestore.actions`（未 XOR 加密）。
     */
    private fun extractSyncGameRestoreEvents(resObj: MessageLite?): List<String> {
        if (resObj == null) return emptyList()
        val events = mutableListOf<String>()
        try {
            val restoreObj = invokeObjectGetter(resObj, "getGameRestore") ?: return emptyList()

            // 若包含 snapshot，先按快照恢复基础局况（避免 actions 为空或部分缺失时局况失真）
            val snapshotObj = invokeObjectGetter(restoreObj, "getSnapshot")
            if (snapshotObj != null) {
                restoreFromSnapshot(snapshotObj)
            }

            val actionsList = invokeListGetter(restoreObj, "getActionsList")
            for (actionItem in actionsList) {
                val actionMsg = actionItem as? MessageLite ?: continue
                val actionName = invokeStringGetter(actionMsg, "getName")
                val rawBytes = invokeBytesGetter(actionMsg, "getData")
                if (actionName.isNotEmpty() && rawBytes.isNotEmpty()) {
                    events.addAll(convertActionToMjai(actionName, rawBytes))
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "解析 gameRestore 失败: ${e.message}")
        }
        return events
    }

    /** 从 `gameRestore.snapshot` 恢复基础局况字段 */
    private fun restoreFromSnapshot(snapshotObj: Any) {
        val chang = invokeIntGetter(snapshotObj, "getChang")
        val ju = invokeIntGetter(snapshotObj, "getJu")
        val ben = invokeIntGetter(snapshotObj, "getBen")
        currentBakaze = windFromChang(chang)
        currentOya = ju % 4
        currentKyoku = ju + 1
        currentHonba = ben
        pendingReachAcceptedActor = null
        playerReached.fill(false)

        val doras = invokeStringListGetter(snapshotObj, "getDorasList")
        if (doras.isNotEmpty()) {
            seenDoraCount = doras.size
        }

        // 若 snapshot 内带 players 列表，同步恢复立直状态与自家手牌（后续 actions 重放会继续推进）
        val players = invokeListGetter(snapshotObj, "getPlayersList")
        for ((idx, player) in players.withIndex()) {
            if (player == null || idx !in 0..3) continue
            val isLiqi = invokeBoolGetter(player, "getIsLiqi") || invokeBoolGetter(player, "getIsWliqi")
            playerReached[idx] = isLiqi
            if (idx == mySeat) {
                val tiles = invokeStringListGetter(player, "getTilesList").map(::msTileToMjai)
                if (tiles.isNotEmpty()) {
                    currentHand.clear()
                    currentHand.addAll(sortMjaiTiles(tiles))
                }
            }
        }
    }

    /** 将解密后的雀魂 Action Protobuf 转换为标准 MJAI JSON 事件序列 */
    private fun convertActionToMjai(actionName: String, rawProtoBytes: ByteArray): List<String> {
        val msg = parseProtoByName(actionName, rawProtoBytes) ?: return emptyList()
        val out = mutableListOf<String>()

        // 解析当前动作携带的操作候选（供吃/暗杠/加杠多候选精准点击）
        lastOperationCandidates = parseOperationCandidates(msg)

        // P0-1: 严格对齐 game/game_state.py:478-481
        // 仅当下一条非 ActionHule / 非 ActionNewRound 的对局动作到来前，才补发 reach_accepted；
        // 若为 ActionHule（放铳荣和）或 ActionNewRound（新局开始），则直接清空不补发。
        if (actionName == "ActionNewRound") {
            pendingReachAcceptedActor = null
        } else if (pendingReachAcceptedActor != null) {
            val actor = pendingReachAcceptedActor!!
            pendingReachAcceptedActor = null
            if (actionName != "ActionHule") {
                playerReached[actor] = true
                out.add(
                    JSONObject().apply {
                        put("type", "reach_accepted")
                        put("actor", actor)
                    }.toString()
                )
            }
        }

        when (actionName) {
            "ActionNewRound" -> {
                pendingReachAcceptedActor = null
                playerReached.fill(false)

                val chang = invokeIntGetter(msg, "getChang")
                val ju = invokeIntGetter(msg, "getJu")
                val ben = invokeIntGetter(msg, "getBen")
                val liqibang = invokeIntGetter(msg, "getLiqibang")
                val scores = invokeIntListGetter(msg, "getScoresList")
                val doras = invokeStringListGetter(msg, "getDorasList")
                val doraMarker = if (doras.isNotEmpty()) {
                    msTileToMjai(doras[0])
                } else {
                    msTileToMjai(invokeStringGetter(msg, "getDora"))
                }

                // P0-2: 初始化已见宝牌指示牌计数（start_kyoku 携带第 1 张）
                seenDoraCount = if (doras.isNotEmpty()) 1 else if (doraMarker.isNotEmpty()) 1 else 0

                // P1-3: 更新真实局况
                val oyaSeat = ju % 4
                currentBakaze = windFromChang(chang)
                currentOya = oyaSeat
                currentKyoku = ju + 1
                currentHonba = ben

                // P0-4(a): 起手牌严格按雀魂规则排序
                val rawTiles = invokeStringListGetter(msg, "getTilesList").map(::msTileToMjai)
                val sortedTiles = sortMjaiTiles(rawTiles)

                currentHand.clear()
                currentHand.addAll(sortedTiles)

                // P0-3: 对齐 game/game_state.py:433-451
                // 庄家 14 张拆出最后 1 张作为首巡自家 tsumo；非庄家 13 张补发庄家首巡 tsumo ("?")
                val initial13 = if (sortedTiles.size == 14) sortedTiles.subList(0, 13) else sortedTiles
                val extraTsumo = if (sortedTiles.size == 14) sortedTiles[13] else null

                val tehais = JSONArray()
                for (s in 0..3) {
                    val arr = JSONArray()
                    if (s == mySeat) {
                        initial13.forEach { arr.put(it) }
                    } else {
                        repeat(13) { arr.put("?") }
                    }
                    tehais.put(arr)
                }

                val startKyoku = JSONObject().apply {
                    put("type", "start_kyoku")
                    put("bakaze", currentBakaze)
                    put("dora_marker", doraMarker.ifEmpty { "1m" })
                    put("kyoku", currentKyoku)
                    put("honba", currentHonba)
                    put("kyotaku", liqibang)
                    put("oya", oyaSeat)
                    put(
                        "scores",
                        JSONArray(if (scores.size >= 4) scores.take(4) else listOf(25000, 25000, 25000, 25000))
                    )
                    put("tehais", tehais)
                }
                out.add(startKyoku.toString())

                // 若开局即携带多张宝牌指示牌，按增量补发
                if (doras.size > seenDoraCount) {
                    for (i in seenDoraCount until doras.size) {
                        out.add(
                            JSONObject().apply {
                                put("type", "dora")
                                put("dora_marker", msTileToMjai(doras[i]))
                            }.toString()
                        )
                    }
                    seenDoraCount = doras.size
                }

                if (extraTsumo != null) {
                    out.add(
                        JSONObject().apply {
                            put("type", "tsumo")
                            put("actor", mySeat)
                            put("pai", extraTsumo)
                        }.toString()
                    )
                } else if (sortedTiles.size == 13) {
                    out.add(
                        JSONObject().apply {
                            put("type", "tsumo")
                            put("actor", oyaSeat)
                            put("pai", "?")
                        }.toString()
                    )
                }
            }

            "ActionDealTile" -> {
                // P0-2: 增量补发新增宝牌（杜绝重复发送导致 libriichi 报错）
                emitNewDoras(msg, out)

                val seat = invokeIntGetter(msg, "getSeat")
                val tile = msTileToMjai(invokeStringGetter(msg, "getTile"))
                if (seat == mySeat && tile.isNotEmpty()) {
                    // P0-4(a): 保持手牌前部有序，刚摸进的牌放在最右端（对齐雀魂摸牌位）
                    val sortedBase = sortMjaiTiles(currentHand)
                    currentHand.clear()
                    currentHand.addAll(sortedBase)
                    currentHand.add(tile)
                }
                out.add(
                    JSONObject().apply {
                        put("type", "tsumo")
                        put("actor", seat)
                        put("pai", if (seat == mySeat && tile.isNotEmpty()) tile else "?")
                    }.toString()
                )
            }

            "ActionDiscardTile" -> {
                // P0-2: 增量补发新增宝牌
                emitNewDoras(msg, out)

                val seat = invokeIntGetter(msg, "getSeat")
                val tile = msTileToMjai(invokeStringGetter(msg, "getTile"))
                val isLiqi = invokeBoolGetter(msg, "getIsLiqi") || invokeBoolGetter(msg, "getIsWliqi")
                val moqie = invokeBoolGetter(msg, "getMoqie")

                if (isLiqi) {
                    playerReached[seat] = true
                    // P0-1: 仅发 reach 并记录 pendingReachAcceptedActor，严禁同帧补发 reach_accepted
                    pendingReachAcceptedActor = seat
                    out.add(
                        JSONObject().apply {
                            put("type", "reach")
                            put("actor", seat)
                        }.toString()
                    )
                }
                if (seat == mySeat) {
                    currentHand.remove(tile)
                    sortCurrentHandInPlace()
                }
                lastDiscardActor = seat
                lastDiscardTile = tile
                out.add(
                    JSONObject().apply {
                        put("type", "dahai")
                        put("actor", seat)
                        put("pai", tile)
                        put("tsumogiri", moqie)
                    }.toString()
                )
            }

            "ActionChiPengGang" -> {
                // P0-2: 增量补发新增宝牌
                emitNewDoras(msg, out)

                val seat = invokeIntGetter(msg, "getSeat")
                val type = invokeIntGetter(msg, "getType") // 0: chi, 1: pon, 2: daiminkan
                val tiles = invokeStringListGetter(msg, "getTilesList").map(::msTileToMjai)
                val froms = invokeIntListGetter(msg, "getFromsList")
                val consumed = mutableListOf<String>()
                var target = lastDiscardActor
                var pai = lastDiscardTile
                for (i in tiles.indices) {
                    val fromSeat = froms.getOrElse(i) { seat }
                    if (fromSeat != seat) {
                        target = fromSeat
                        pai = tiles[i]
                    } else {
                        consumed.add(tiles[i])
                    }
                }
                if (seat == mySeat) {
                    consumed.forEach { currentHand.remove(it) }
                    sortCurrentHandInPlace()
                }
                val mjaiType = when (type) {
                    0 -> "chi"
                    1 -> "pon"
                    else -> "daiminkan"
                }
                out.add(
                    JSONObject().apply {
                        put("type", mjaiType)
                        put("actor", seat)
                        put("target", target)
                        put("pai", pai)
                        put("consumed", JSONArray(consumed))
                    }.toString()
                )
            }

            "ActionAnGangAddGang" -> {
                // P0-2: 增量补发新增宝牌
                emitNewDoras(msg, out)

                val seat = invokeIntGetter(msg, "getSeat")
                val type = invokeIntGetter(msg, "getType") // 2: kakan, 3: ankan
                val tile = msTileToMjai(invokeStringGetter(msg, "getTiles"))
                val baseTile = deaka(tile)
                if (type == 2) {
                    if (seat == mySeat) {
                        currentHand.remove(tile)
                        sortCurrentHandInPlace()
                    }
                    val consumed = buildKakanConsumed(tile, baseTile)
                    out.add(
                        JSONObject().apply {
                            put("type", "kakan")
                            put("actor", seat)
                            put("pai", tile)
                            put("consumed", JSONArray(consumed))
                        }.toString()
                    )
                } else {
                    val consumed = buildAnkanConsumed(baseTile)
                    if (seat == mySeat) {
                        consumed.forEach { currentHand.remove(it) }
                        sortCurrentHandInPlace()
                    }
                    out.add(
                        JSONObject().apply {
                            put("type", "ankan")
                            put("actor", seat)
                            put("consumed", JSONArray(consumed))
                        }.toString()
                    )
                }
            }

            "ActionHule" -> {
                out.add(JSONObject().apply { put("type", "end_kyoku") }.toString())
            }

            "ActionNoTile", "ActionLiuJu" -> {
                out.add(JSONObject().apply { put("type", "ryukyoku") }.toString())
                out.add(JSONObject().apply { put("type", "end_kyoku") }.toString())
            }
        }
        return out
    }

    /** P0-2: 按 `seenDoraCount` 增量补发新增宝牌指示牌 */
    private fun emitNewDoras(msg: MessageLite, out: MutableList<String>) {
        val doras = invokeStringListGetter(msg, "getDorasList")
        if (doras.size > seenDoraCount) {
            for (i in seenDoraCount until doras.size) {
                val marker = msTileToMjai(doras[i])
                if (marker.isNotEmpty()) {
                    out.add(
                        JSONObject().apply {
                            put("type", "dora")
                            put("dora_marker", marker)
                        }.toString()
                    )
                }
            }
            seenDoraCount = doras.size
        }
    }

    /** P0-5: 提取当前动作携带的 `operation.operationList` 合法候选组合 */
    private fun parseOperationCandidates(msg: MessageLite): List<OperationCandidate> {
        val opObj = invokeObjectGetter(msg, "getOperation") ?: return emptyList()
        val opList = invokeListGetter(opObj, "getOperationListList")
        if (opList.isEmpty()) return emptyList()
        val result = ArrayList<OperationCandidate>(opList.size)
        for (item in opList) {
            if (item == null) continue
            val msType = invokeIntGetter(item, "getType")
            val rawCombs = invokeStringListGetter(item, "getCombinationList")
            val parsedCombs = rawCombs.map { comb ->
                sortMjaiTiles(
                    comb.split('|')
                        .filter { it.isNotBlank() }
                        .map(::msTileToMjai)
                )
            }
            result.add(OperationCandidate(msType = msType, combinations = parsedCombs))
        }
        return result
    }

    /** 将 `currentHand` 就地按雀魂规则排序 */
    private fun sortCurrentHandInPlace() {
        val sorted = sortMjaiTiles(currentHand)
        currentHand.clear()
        currentHand.addAll(sorted)
    }

    /** 解析外层 Wrapper（Protobuf field 1 = name: string, field 2 = data: bytes） */
    private fun parseWrapper(payload: ByteArray): Pair<String, ByteArray>? {
        return try {
            val input = CodedInputStream.newInstance(payload)
            var name = ""
            var data = ByteArray(0)
            while (!input.isAtEnd) {
                val tag = input.readTag()
                when (tag ushr 3) {
                    1 -> name = input.readString()
                    2 -> data = input.readByteArray()
                    0 -> break
                    else -> input.skipField(tag)
                }
            }
            name to data
        } catch (e: Exception) {
            Log.w(TAG, "Wrapper 解析失败: ${e.message}")
            null
        }
    }

    /** 通过类名反射调用 `protobuf-javalite` 生成类的 `parseFrom(byte[])` */
    private fun parseProtoByName(simpleName: String, bytes: ByteArray): MessageLite? {
        if (simpleName.isBlank()) return null
        return try {
            val clazz = Class.forName("$PROTO_PACKAGE.$simpleName")
            val method = clazz.getMethod("parseFrom", ByteArray::class.java)
            method.invoke(null, bytes) as? MessageLite
        } catch (e: Exception) {
            Log.d(TAG, "忽略未映射或解析失败的 Protobuf 类型 $simpleName: ${e.message}")
            null
        }
    }

    /** 从 `authGame / syncGame / enterGame` 响应中识别自身座次 */
    private fun detectSeatFromResponse(resObj: MessageLite?): Int? {
        if (resObj == null) return null
        return try {
            // 1. 优先读取顶层 seatList
            val seatList = invokeIntListGetter(resObj, "getSeatListList")
            if (accountId > 0L && seatList.isNotEmpty()) {
                val idx = seatList.indexOf(accountId.toInt())
                if (idx in 0..3) return idx
            }
            // 2. 兼容 gameConfig / gameRestore.snapshot.players 中的 accountId
            val restoreObj = invokeObjectGetter(resObj, "getGameRestore")
            val snapshotObj = restoreObj?.let { invokeObjectGetter(it, "getSnapshot") }
            if (snapshotObj != null && accountId > 0L) {
                val players = invokeListGetter(snapshotObj, "getPlayersList")
                for ((idx, player) in players.withIndex()) {
                    if (player == null || idx !in 0..3) continue
                    val pid = invokeLongGetter(player, "getAccountId")
                    if (pid == accountId) return idx
                }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    private fun buildAnkanConsumed(baseTile: String): List<String> = when (baseTile) {
        "5m" -> listOf("5mr", "5m", "5m", "5m")
        "5p" -> listOf("5pr", "5p", "5p", "5p")
        "5s" -> listOf("5sr", "5s", "5s", "5s")
        else -> listOf(baseTile, baseTile, baseTile, baseTile)
    }

    private fun buildKakanConsumed(tile: String, baseTile: String): List<String> {
        val list = mutableListOf(baseTile, baseTile, baseTile)
        if ((baseTile == "5m" || baseTile == "5p" || baseTile == "5s") && !tile.endsWith("r")) {
            list[0] = "${baseTile}r"
        }
        return list
    }

    private fun deaka(tile: String): String = when (tile) {
        "5mr" -> "5m"
        "5pr" -> "5p"
        "5sr" -> "5s"
        else -> tile
    }

    private fun windFromChang(chang: Int): String = windFromIndex(chang)

    private fun windFromIndex(index: Int): String = when (index and 3) {
        0 -> "E"
        1 -> "S"
        2 -> "W"
        else -> "N"
    }

    /** 雀魂牌名（0m/1z..7z）转标准 MJAI 牌名（5mr/E..C） */
    fun msTileToMjai(ms: String): String = when (ms) {
        "0m" -> "5mr"
        "0p" -> "5pr"
        "0s" -> "5sr"
        "1z" -> "E"
        "2z" -> "S"
        "3z" -> "W"
        "4z" -> "N"
        "5z" -> "P"
        "6z" -> "F"
        "7z" -> "C"
        else -> ms
    }

    private fun readUint16LE(buf: ByteArray, offset: Int): Int {
        return (buf[offset].toInt() and 0xFF) or ((buf[offset + 1].toInt() and 0xFF) shl 8)
    }

    private fun loadRpcMap(context: Context): Map<String, RpcMeta> {
        return try {
            val text = context.assets.open(MobileConfig.RPC_MAP_ASSET_PATH).bufferedReader().use { it.readText() }
            val json = JSONObject(text)
            val result = HashMap<String, RpcMeta>(json.length())
            val keys = json.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                val obj = json.getJSONObject(key)
                result[key] = RpcMeta(
                    requestType = obj.optString("requestType", ""),
                    responseType = obj.optString("responseType", "")
                )
            }
            result
        } catch (e: Exception) {
            Log.e(TAG, "加载 rpc_map.json 失败: ${e.message}")
            emptyMap()
        }
    }

    // 轻量反射读取器（兼容 protobuf-javalite 无反射描述器的轻量特性）
    private fun invokeStringGetter(target: Any, method: String): String =
        runCatching { target.javaClass.getMethod(method).invoke(target) as? String }.getOrNull().orEmpty()

    private fun invokeIntGetter(target: Any, method: String): Int =
        runCatching { (target.javaClass.getMethod(method).invoke(target) as? Number)?.toInt() }.getOrNull() ?: 0

    private fun invokeLongGetter(target: Any, method: String): Long =
        runCatching { (target.javaClass.getMethod(method).invoke(target) as? Number)?.toLong() }.getOrNull() ?: 0L

    private fun invokeBoolGetter(target: Any, method: String): Boolean =
        runCatching { target.javaClass.getMethod(method).invoke(target) as? Boolean }.getOrNull() ?: false

    private fun invokeBytesGetter(target: Any, method: String): ByteArray =
        runCatching {
            val byteString = target.javaClass.getMethod(method).invoke(target)
            val toByteArray = byteString.javaClass.getMethod("toByteArray")
            toByteArray.invoke(byteString) as ByteArray
        }.getOrNull() ?: ByteArray(0)

    private fun invokeObjectGetter(target: Any, method: String): Any? =
        runCatching { target.javaClass.getMethod(method).invoke(target) }.getOrNull()

    private fun invokeListGetter(target: Any, method: String): List<*> =
        runCatching { target.javaClass.getMethod(method).invoke(target) as? List<*> }.getOrNull().orEmpty()

    private fun invokeIntListGetter(target: Any, method: String): List<Int> =
        invokeListGetter(target, method).mapNotNull { (it as? Number)?.toInt() }

    private fun invokeStringListGetter(target: Any, method: String): List<String> =
        invokeListGetter(target, method).mapNotNull { it as? String }

    companion object {
        private const val TAG = "LiqiDecoder"
        private const val PROTO_PACKAGE = "com.mahjongcopilot.mobile.proto"
        private const val METHOD_ACTION_PROTOTYPE = ".lq.ActionPrototype"
        private const val METHOD_NOTIFY_GAME_END = ".lq.NotifyGameEndResult"
        private const val METHOD_NOTIFY_GAME_TERMINATE = ".lq.NotifyGameTerminate"
        private const val METHOD_AUTH_GAME = ".lq.FastTest.authGame"
        private const val METHOD_SYNC_GAME = ".lq.FastTest.syncGame"
        private const val METHOD_ENTER_GAME = ".lq.FastTest.enterGame"
        private const val METHOD_OAUTH2_LOGIN = ".lq.Lobby.oauth2Login"
        private const val METHOD_FETCH_ACCOUNT_INFO = ".lq.Lobby.fetchAccountInfo"

        // P0-4(a): 严格对齐 common/mj_helper.py::MJAI_TILES_SORTED 的标准日麻理牌顺序
        private val MJAI_TILE_ORDER: Map<String, Int> = listOf(
            "1m", "2m", "3m", "4m", "5mr", "5m", "6m", "7m", "8m", "9m",
            "1p", "2p", "3p", "4p", "5pr", "5p", "6p", "7p", "8p", "9p",
            "1s", "2s", "3s", "4s", "5sr", "5s", "6s", "7s", "8s", "9s",
            "E", "S", "W", "N", "P", "F", "C", "?"
        ).withIndex().associate { (idx, tile) -> tile to idx }

        /** 标准日麻理牌排序（与雀魂桌面手牌排序 100% 一致） */
        fun sortMjaiTiles(tiles: List<String>): List<String> {
            return tiles.sortedBy { MJAI_TILE_ORDER[it] ?: Int.MAX_VALUE }
        }
    }
}
