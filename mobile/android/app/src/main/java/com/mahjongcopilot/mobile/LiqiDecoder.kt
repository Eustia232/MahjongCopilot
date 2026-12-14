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
 * 严格对齐仓库根目录 `liqi.py`：
 * 1. 包头分发：`0x01` NOTIFY、`0x02` REQ（2 字节小端 msg_id）、`0x03` RES（2 字节小端 msg_id）；
 * 2. 使用 `assets/rpc_map.json` 维护 `msg_id -> (method, responseType)` 映射；
 * 3. 支持 9 字节 XOR 解密 `ActionPrototype.data` 与 `syncGame/enterGame` 的 `gameRestore` 断线重连恢复；
 * 4. 使用 `protobuf-javalite` 生成类（`com.mahjongcopilot.mobile.proto.*`）反射解析具体 Protobuf 负载，
 *    输出标准 MJAI JSON 事件流与大厅/结算协议生命周期事件。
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

    /** 解码结果：可能产生 0..N 条 MJAI 事件，以及可选的局外状态机提示 */
    data class DecodeResult(
        val method: String,
        val msgType: MsgType,
        val mjaiEvents: List<String> = emptyList(),
        val seatUpdate: Int? = null,
        val handTilesSnapshot: List<String>? = null,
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

    // 对局上下文（用于在 liqi 动作转 MJAI 时补全 seat/dora/reach 等字段）
    @Volatile
    var mySeat: Int = 0
        private set
    private var accountId: Long = 0L
    private var lastDiscardActor: Int = 0
    private var lastDiscardTile: String = ""
    private val pendingReachDeclared = BooleanArray(4)
    private val currentHand = mutableListOf<String>()

    /** 重置会话级请求映射表（断线重连时调用） */
    fun resetSession() {
        pendingResMap.clear()
        pendingReachDeclared.fill(false)
        currentHand.clear()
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
                    handTilesSnapshot = currentHand.toList()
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
        // 在 authGame 请求中提前捕获玩家 accountId，便于后续识别自身座次
        if (methodName == METHOD_AUTH_GAME && meta != null) {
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
                val detectedSeat = detectSeatFromAuthGame(resObj)
                if (detectedSeat != null) mySeat = detectedSeat
                DecodeResult(
                    method = pending.method,
                    msgType = MsgType.RES,
                    seatUpdate = detectedSeat,
                    lifecycleHint = GameLifecycleHint.GAME_STARTED
                )
            }
            METHOD_SYNC_GAME, METHOD_ENTER_GAME -> {
                val restoredEvents = extractSyncGameRestoreEvents(resObj)
                DecodeResult(
                    method = pending.method,
                    msgType = MsgType.RES,
                    mjaiEvents = restoredEvents,
                    handTilesSnapshot = currentHand.toList(),
                    lifecycleHint = GameLifecycleHint.GAME_STARTED
                )
            }
            else -> DecodeResult(method = pending.method, msgType = MsgType.RES)
        }
    }

    /** 断线重连恢复：`syncGame/enterGame` 响应中的 `gameRestore.actions`（未 XOR 加密） */
    private fun extractSyncGameRestoreEvents(resObj: MessageLite?): List<String> {
        if (resObj == null) return emptyList()
        val events = mutableListOf<String>()
        try {
            val restoreObj = invokeObjectGetter(resObj, "getGameRestore") ?: return emptyList()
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

    /** 将解密后的雀魂 Action Protobuf 转换为标准 MJAI JSON 事件序列 */
    private fun convertActionToMjai(actionName: String, rawProtoBytes: ByteArray): List<String> {
        val msg = parseProtoByName(actionName, rawProtoBytes) ?: return emptyList()
        val out = mutableListOf<String>()

        when (actionName) {
            "ActionNewRound" -> {
                pendingReachDeclared.fill(false)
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
                val tiles = invokeStringListGetter(msg, "getTilesList").map(::msTileToMjai)

                currentHand.clear()
                currentHand.addAll(tiles)

                // 若庄家起手 14 张，拆分为 13 张配牌 + 1 张首巡摸牌，严格对齐 MJAI 规范
                val initial13 = if (tiles.size == 14) tiles.subList(0, 13) else tiles
                val extraTsumo = if (tiles.size == 14) tiles[13] else null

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
                    put("bakaze", windFromChang(chang))
                    put("dora_marker", doraMarker.ifEmpty { "1m" })
                    put("kyoku", ju + 1)
                    put("honba", ben)
                    put("kyotaku", liqibang)
                    put("oya", ju % 4)
                    put("scores", JSONArray(if (scores.size >= 4) scores.take(4) else listOf(25000, 25000, 25000, 25000)))
                    put("tehais", tehais)
                }
                out.add(startKyoku.toString())

                if (extraTsumo != null) {
                    out.add(
                        JSONObject().apply {
                            put("type", "tsumo")
                            put("actor", mySeat)
                            put("pai", extraTsumo)
                        }.toString()
                    )
                }
            }

            "ActionDealTile" -> {
                val seat = invokeIntGetter(msg, "getSeat")
                val tile = msTileToMjai(invokeStringGetter(msg, "getTile"))
                val doras = invokeStringListGetter(msg, "getDorasList")
                if (doras.size > 1) {
                    out.add(
                        JSONObject().apply {
                            put("type", "dora")
                            put("dora_marker", msTileToMjai(doras.last()))
                        }.toString()
                    )
                }
                if (seat == mySeat && tile.isNotEmpty()) {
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
                val seat = invokeIntGetter(msg, "getSeat")
                val tile = msTileToMjai(invokeStringGetter(msg, "getTile"))
                val isLiqi = invokeBoolGetter(msg, "getIsLiqi") || invokeBoolGetter(msg, "getIsWliqi")
                val moqie = invokeBoolGetter(msg, "getMoqie")

                if (isLiqi) {
                    pendingReachDeclared[seat] = true
                    out.add(
                        JSONObject().apply {
                            put("type", "reach")
                            put("actor", seat)
                        }.toString()
                    )
                }
                if (seat == mySeat) {
                    currentHand.remove(tile)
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
                // 立直宣言且未被荣和时，紧跟发送 reach_accepted
                if (pendingReachDeclared[seat]) {
                    pendingReachDeclared[seat] = false
                    out.add(
                        JSONObject().apply {
                            put("type", "reach_accepted")
                            put("actor", seat)
                        }.toString()
                    )
                }
            }

            "ActionChiPengGang" -> {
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
                val seat = invokeIntGetter(msg, "getSeat")
                val type = invokeIntGetter(msg, "getType") // 2: kakan, 3: ankan
                val tile = msTileToMjai(invokeStringGetter(msg, "getTiles"))
                val baseTile = deaka(tile)
                if (type == 2) {
                    if (seat == mySeat) currentHand.remove(tile)
                    val consumed = listOf(baseTile, baseTile, baseTile)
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
                    if (seat == mySeat) consumed.forEach { currentHand.remove(it) }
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

    private fun detectSeatFromAuthGame(resObj: MessageLite?): Int? {
        if (resObj == null) return null
        return try {
            val seatList = invokeIntListGetter(resObj, "getSeatListList")
            if (accountId > 0L) {
                val idx = seatList.indexOf(accountId.toInt())
                if (idx in 0..3) return idx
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

    private fun deaka(tile: String): String = when (tile) {
        "5mr" -> "5m"
        "5pr" -> "5p"
        "5sr" -> "5s"
        else -> tile
    }

    private fun windFromChang(chang: Int): String = when (chang) {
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
    }
}
