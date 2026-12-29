package com.mahjongcopilot.mobile

import android.content.Context
import android.util.Base64
import android.util.Log
import com.google.protobuf.CodedInputStream
import com.google.protobuf.MessageLite
import com.mahjongcopilot.mobile.proto.*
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
class LiqiDecoder internal constructor(rpcMapJson: String) {
    constructor(context: Context) : this(
        context.assets.open(MobileConfig.RPC_MAP_ASSET_PATH).bufferedReader().use { it.readText() }
    )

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
        val lifecycleHint: GameLifecycleHint? = null,
        val seatLocked: Boolean = false,
        val recoveryIncomplete: Boolean = true,
        val roundId: String? = null,
        val step: Int? = null
    )

    enum class GameLifecycleHint {
        IN_LOBBY,
        GAME_STARTED,
        GAME_ENDED,
        GAME_TERMINATED
    }

    private data class PendingRpc(val method: String, val responseType: String, val round: String?)

    // 严格对齐 liqi.py 的 9 字节 XOR 密钥
    private val xorKeys = intArrayOf(0x84, 0x5e, 0x4e, 0x42, 0x39, 0xa2, 0x1f, 0x60, 0x1c)
    private val rpcMap = loadRpcMap(rpcMapJson)
    private data class RpcId(val socket: Long, val id: Int)
    private val pendingResMap = ConcurrentHashMap<RpcId, PendingRpc>()

    // 对局上下文（严格由单线程 inferenceExecutor 顺序访问）
    @Volatile
    var mySeat: Int = -1
        private set
    val seatLocked get() = mySeat in 0..3
    private var roundId: String? = null
    private var step: Int? = null
    private var historyComplete = false
    private var syncPending: RpcId? = null
    val recoveryIncomplete get() = !historyComplete || !seatLocked || syncPending != null
    private val buffered = mutableListOf<Pair<String, MessageLite>>()
    private val retiredRounds = mutableSetOf<String>()
    private var gameUuid = ""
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
        jikaze = if (seatLocked) windFromIndex((mySeat - currentOya + 4) % 4) else "?",
        oya = currentOya,
        playerReached = playerReached.toList()
    )

    /** 重置会话级状态（断线重连或重新开局时调用） */
    fun resetSession() {
        onDisconnect()
        gameUuid = ""
        mySeat = -1
        retiredRounds.clear()
        roundId = null
        step = null
    }

    /** Socket closed. The seat belongs to the game, but its action stream needs a new baseline. */
    fun onDisconnect() {
        pendingResMap.clear()
        syncPending = null
        val lastSeenStep = step
        clearRound()
        step = lastSeenStep
        if (gameUuid.isBlank()) mySeat = -1
    }

    private fun clearRound() {
        step = null
        historyComplete = false
        buffered.clear()
        currentBakaze = "E"
        currentKyoku = 1
        currentOya = 0
        currentHonba = 0
        lastDiscardTile = ""
        lastDiscardActor = 0
        pendingReachAcceptedActor = null
        seenDoraCount = 0
        playerReached.fill(false)
        currentHand.clear()
        lastOperationCandidates = emptyList()
    }

    /** 入口：接收来自 `liqi_ws_hook.js` 按序传回的 Base64 二进制帧 */
    fun decodeBase64Frame(base64Payload: String, socketId: Long = 0): DecodeResult? {
        if (base64Payload.isBlank()) return null
        val bytes = try {
            Base64.decode(base64Payload, Base64.DEFAULT)
        } catch (e: IllegalArgumentException) {
            Log.w(TAG, "Base64 解码失败: ${e.message}")
            return null
        }
        return decodeRawFrame(bytes, socketId)
    }

    /** 解码单帧原始 WebSocket 二进制字节流 */
    fun decodeRawFrame(buf: ByteArray, socketId: Long = 0): DecodeResult? {
        if (buf.size < 2) return null
        val msgType = MsgType.fromByte(buf[0]) ?: return null

        val result = when (msgType) {
            MsgType.NOTIFY -> handleNotify(buf.copyOfRange(1, buf.size))
            MsgType.REQ -> {
                if (buf.size < 4) return null
                val msgId = RpcId(socketId, readUint16LE(buf, 1))
                handleReq(msgId, buf.copyOfRange(3, buf.size))
            }
            MsgType.RES -> {
                if (buf.size < 4) return null
                val msgId = RpcId(socketId, readUint16LE(buf, 1))
                handleRes(msgId, buf.copyOfRange(3, buf.size))
            }
        } ?: return null
        return result.copy(seatLocked = seatLocked, recoveryIncomplete = recoveryIncomplete, roundId = roundId, step = step)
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
                val proto = parseProtoByName("ActionPrototype", bodyBytes) as? ActionPrototype
                val method = "$methodName:${proto?.name.orEmpty()}"
                val oldSeat = mySeat
                val needsBaseline = !historyComplete
                val events = mutableListOf<String>()
                if (proto == null) invalidateHistory()
                else if (!acceptAction(proto, encrypted = true, events)) return null
                result(method, MsgType.NOTIFY, events, oldSeat != mySeat || (needsBaseline && historyComplete))
            }
            METHOD_NOTIFY_GAME_END, METHOD_NOTIFY_GAME_TERMINATE -> {
                resetSession()
                val hint = if (methodName == METHOD_NOTIFY_GAME_END) GameLifecycleHint.GAME_ENDED else GameLifecycleHint.GAME_TERMINATED
                result(methodName, MsgType.NOTIFY, hint = hint)
            }
            else -> DecodeResult(method = methodName, msgType = MsgType.NOTIFY)
        }
    }

    private fun handleReq(msgId: RpcId, payload: ByteArray): DecodeResult? {
        val (methodName, bodyBytes) = parseWrapper(payload) ?: return null
        val meta = rpcMap[methodName]
        var requestRound = roundId
        when (methodName) {
            METHOD_AUTH_GAME -> {
                val auth = parseProtoByName("ReqAuthGame", bodyBytes) as? ReqAuthGame
                if (auth == null || gameUuid.isEmpty() || auth.gameUuid != gameUuid ||
                    (auth.accountId != 0 && auth.accountId.toUInt().toLong() != accountId)) resetSession()
                gameUuid = auth?.gameUuid.orEmpty()
                if (auth != null && auth.accountId != 0) accountId = auth.accountId.toUInt().toLong()
            }
            METHOD_SYNC_GAME, METHOD_ENTER_GAME -> {
                syncPending = msgId
                if (methodName == METHOD_SYNC_GAME) {
                    val sync = parseProtoByName("ReqSyncGame", bodyBytes) as? ReqSyncGame
                    requestRound = sync?.roundId?.ifEmpty { roundId }
                }
            }
        }
        if (meta != null) pendingResMap[msgId] = PendingRpc(methodName, meta, requestRound)
        return DecodeResult(method = methodName, msgType = MsgType.REQ)
    }

    private fun handleRes(msgId: RpcId, payload: ByteArray): DecodeResult? {
        val pending = pendingResMap.remove(msgId) ?: return null
        val body = parseWrapper(payload)?.second
        val resObj = body?.let { parseProtoByName(pending.responseType, it) }

        return when (pending.method) {
            METHOD_OAUTH2_LOGIN -> lobbyResponse(pending.method, (resObj as? ResLogin)?.accountId)
            METHOD_FETCH_ACCOUNT_INFO -> lobbyResponse(pending.method, (resObj as? ResAccountInfo)?.account?.accountId)
            METHOD_AUTH_GAME -> {
                val seat = (resObj as? ResAuthGame)?.seatListList?.indexOf(accountId.toInt())
                if (seat != null && seat in 0..3 && accountId != 0L) {
                    if (seatLocked && seat != mySeat) clearRound()
                    val changed = mySeat != seat
                    mySeat = seat
                    val events = drainBuffered()
                    result(pending.method, MsgType.RES, events, changed, GameLifecycleHint.GAME_STARTED)
                } else {
                    clearRound()
                    mySeat = -1
                    result(pending.method, MsgType.RES)
                }
            }
            METHOD_SYNC_GAME, METHOD_ENTER_GAME -> {
                if (syncPending != msgId) return null
                syncPending = null
                val restore = when (resObj) {
                    is ResSyncGame -> resObj.gameRestore.takeIf { resObj.hasGameRestore() && !resObj.hasError() }
                    is ResEnterGame -> resObj.gameRestore.takeIf { resObj.hasGameRestore() && !resObj.hasError() }
                    else -> null
                }
                val end = when (resObj) {
                    is ResSyncGame -> resObj.isEnd
                    is ResEnterGame -> resObj.isEnd
                    else -> false
                }
                if (end) {
                    resetSession()
                    result(pending.method, MsgType.RES, hint = GameLifecycleHint.GAME_ENDED)
                } else restore(pending, restore, resObj?.let { invokeIntGetter(it, "getStep") } ?: 0)
            }
            else -> DecodeResult(pending.method, MsgType.RES)
        }
    }

    private fun lobbyResponse(method: String, id: Int?): DecodeResult {
        if (id == null || id == 0) return DecodeResult(method, MsgType.RES)
        resetSession()
        accountId = id.toUInt().toLong()
        return DecodeResult(method, MsgType.RES, lifecycleHint = GameLifecycleHint.IN_LOBBY)
    }

    private fun result(method: String, type: MsgType, events: List<String> = emptyList(),
                       rebuild: Boolean = false, hint: GameLifecycleHint? = null) = DecodeResult(
        method, type, events, mySeat.takeIf { rebuild && seatLocked }, currentHand.toList(),
        currentRoundMeta(), lastOperationCandidates, lastDiscardTile, hint
    )

    private fun invalidateHistory() {
        historyComplete = false
        buffered.clear()
        lastOperationCandidates = emptyList()
        pendingReachAcceptedActor = null
    }

    private fun restore(pending: PendingRpc, restore: GameRestore?, serverStep: Int): DecodeResult {
        val actions = restore?.actionsList.orEmpty()
        val oldSeat = mySeat
        val events = mutableListOf<String>()
        var rebuild = false
        var requiredStep = serverStep
        val firstRound = actions.indexOfLast { it.name == "ActionNewRound" }
        if (firstRound >= 0) {
            val opening = parseProtoByName("ActionNewRound", actions[firstRound].data.toByteArray()) as? ActionNewRound
            val id = opening?.let(::roundKey)
            if (id in retiredRounds) return result(pending.method, MsgType.RES, drainBuffered())
            if (id == roundId) requiredStep = maxOf(requiredStep, step ?: 0)
            // A healthy encoder already contains the overlapping prefix.
            if (id != roundId || !historyComplete) {
                if (id != roundId) roundId?.let(retiredRounds::add)
                clearRound()
                roundId = null
                rebuild = true
            }
        } else if (pending.round != null && pending.round != roundId) {
            if (pending.round in retiredRounds) return result(pending.method, MsgType.RES, drainBuffered())
            roundId?.let(retiredRounds::add)
            clearRound()
            roundId = pending.round
        }
        if (restore == null || (actions.isEmpty() && restore.hasSnapshot())) {
            clearRound()
        }
        if (restore != null && restore.hasSnapshot() && !historyComplete && firstRound < 0) {
            val snapshot = restore.snapshot
            currentHand.clear()
            currentHand.addAll(sortMjaiTiles(snapshot.handsList.map(::msTileToMjai)))
            currentBakaze = windFromChang(snapshot.chang)
            currentKyoku = snapshot.ju + 1
            currentOya = snapshot.ju % 4
            currentHonba = snapshot.ben
        }
        for (action in actions.drop(firstRound.coerceAtLeast(0))) acceptAction(action, false, events)
        if ((step ?: -1) < requiredStep) {
            invalidateHistory()
            step = requiredStep
        }
        if (historyComplete) events.addAll(drainBuffered()) else events.clear()
        return result(pending.method, MsgType.RES, events, rebuild || oldSeat != mySeat, GameLifecycleHint.GAME_STARTED)
    }

    private fun roundKey(round: ActionNewRound): String =
        round.md5.ifEmpty { round.sha256 }.ifEmpty { "${round.chang}-${round.ju}-${round.ben}" }

    private fun privateSeat(msg: MessageLite): Int? {
        val operation = invokeObjectGetter(msg, "getOperation") as? OptionalOperationList
        val seat = when {
            operation != null && operation.seat in 0..3 && operation.operationListList.any { it.type > 0 } ->
                operation.seat
            msg is ActionDealTile && isPrivateTile(msg.tile) -> msg.seat
            msg is ActionNewRound && msg.tilesCount == 14 && msg.tilesList.all(::isPrivateTile) -> msg.ju
            else -> null
        }
        return seat?.takeIf { it in 0..3 }
    }

    private fun isPrivateTile(tile: String) = tile != "?" && msTileToMjai(tile) in MJAI_TILE_ORDER

    private fun drainBuffered(): List<String> {
        if (recoveryIncomplete) return emptyList()
        val events = buffered.flatMap { (name, msg) -> convertActionToMjai(name, msg) }
        buffered.clear()
        return events
    }

    /** Returns false for duplicate or retired actions, which must not trigger another decision. */
    private fun acceptAction(action: ActionPrototype, encrypted: Boolean, events: MutableList<String>): Boolean {
        val name = action.name
        if (name != "ActionNewRound" && step?.let { action.step <= it } == true) return false
        val bytes = action.data.toByteArray()
        val msg = parseProtoByName(name, if (encrypted) xorDecode(bytes) else bytes)
        if (msg is ActionNewRound) {
            val id = roundKey(msg)
            if (id in retiredRounds || (id == roundId && step != null)) return false
            if (roundId != id) roundId?.let(retiredRounds::add)
            clearRound()
            roundId = id
            historyComplete = msg.ju in 0..3 && msg.scoresCount == 4 &&
                msg.tilesCount in 13..14 && msg.tilesList.all(::isPrivateTile) &&
                isPrivateTile(msg.dorasList.firstOrNull() ?: msg.dora)
        } else if (step?.let { action.step != it + 1 } == true) {
            invalidateHistory()
        }
        step = action.step
        if (msg == null || name !in SUPPORTED_ACTIONS || invokeIntGetter(msg, "getSeat") !in 0..3) {
            invalidateHistory()
            return true
        }
        val seat = privateSeat(msg)
        if (seat != null) {
            if (seatLocked && mySeat != seat) invalidateHistory()
            mySeat = seat
        }
        if (historyComplete) {
            buffered.add(name to msg)
            events.addAll(drainBuffered())
        }
        return true
    }

    private fun convertActionToMjai(actionName: String, msg: MessageLite): List<String> {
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
                val initial13 = sortMjaiTiles(rawTiles.take(13))
                val extraTsumo = rawTiles.getOrNull(13)

                currentHand.clear()
                currentHand.addAll(initial13)
                extraTsumo?.let(currentHand::add)

                // P0-3: 对齐 game/game_state.py:433-451
                // 庄家 14 张拆出最后 1 张作为首巡自家 tsumo；非庄家 13 张补发庄家首巡 tsumo ("?")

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
                    put("dora_marker", doraMarker)
                    put("kyoku", currentKyoku)
                    put("honba", currentHonba)
                    put("kyotaku", liqibang)
                    put("oya", oyaSeat)
                    put("scores", JSONArray(scores))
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
                } else {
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

    private fun loadRpcMap(text: String): Map<String, String> {
        return try {
            val json = JSONObject(text)
            val result = HashMap<String, String>(json.length())
            val keys = json.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                val obj = json.getJSONObject(key)
                result[key] = obj.getString("responseType")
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

    private fun invokeBoolGetter(target: Any, method: String): Boolean =
        runCatching { target.javaClass.getMethod(method).invoke(target) as? Boolean }.getOrNull() ?: false

    private fun invokeObjectGetter(target: Any, method: String): Any? =
        runCatching { target.javaClass.getMethod(method).invoke(target) }.getOrNull()

    private fun invokeListGetter(target: Any, method: String): List<*> =
        runCatching { target.javaClass.getMethod(method).invoke(target) as? List<*> }.getOrNull().orEmpty()

    private fun invokeIntListGetter(target: Any, method: String): List<Int> =
        invokeListGetter(target, method).mapNotNull { (it as? Number)?.toInt() }

    private fun invokeStringListGetter(target: Any, method: String): List<String> =
        invokeListGetter(target, method).mapNotNull { it as? String }

    companion object {
        private val SUPPORTED_ACTIONS = setOf("ActionNewRound", "ActionDealTile", "ActionDiscardTile",
            "ActionChiPengGang", "ActionAnGangAddGang", "ActionHule", "ActionNoTile", "ActionLiuJu")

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
