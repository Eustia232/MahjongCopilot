package com.mahjongcopilot.mobile

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.Context
import android.util.Log
import java.io.File
import java.io.FileNotFoundException
import java.io.FileOutputStream
import java.nio.FloatBuffer
import kotlin.math.exp

/**
 * 端侧离线策略网络推理器（ZC211 B+1 S3 FP16 ONNX）
 *
 * 严格对齐 `docs/API_AND_ONNX_CONTRACT.md` 第 4.2 节：
 * - 模型路径：`assets/models/zc211_bplus1_S3_fp16.onnx`（通过 cacheDir 路径加载防 OOM）
 * - Inputs：`obs [1, 1012, 34]`、`mask [1, 46]`（FP32，`1.0` 合法，`0.0` 非法）
 * - Output：`q_values [1, 46]`（非法动作掩码为 `-1e4`）
 *
 * 完整支持：
 * 1. 普通切牌 / 吃 / 碰 / 大明杠 / 和牌 / 流局 / 跳过；
 * 2. 立直宣言与真实 `libriichi` 听牌掩码过滤立直跟切 `reach_dahai`（P0-4(b)）；
 * 3. 暗杠 / 加杠二次 `encodeObs(atKanSelect = true)` 推理选出具体杠牌，并精确匹配多候选索引（P0-5）；
 * 4. 吃牌多组合精确匹配 `consumedTiles` 与候选索引（P0-5）。
 */
class PolicyOnnxRunner(context: Context) : AutoCloseable {

    data class ActionCandidateScore(
        val actionId: Int,
        val actionType: String,
        val tile: String?,
        val qValue: Float,
        val probability: Float
    )

    data class PolicyDecision(
        val actionType: String,             // dahai / reach / chi / pon / daiminkan / ankan / kakan / hora / ryukyoku / none
        val tile: String? = null,           // 切牌或选杠目标牌
        val reachDahaiTile: String? = null, // 立直宣言后的跟切牌
        val chiVariant: Int? = null,        // 0: low, 1: mid, 2: high
        val consumedTiles: List<String> = emptyList(), // 吃/杠消耗牌组
        val candidateIndex: Int? = null,    // 多候选组中的目标索引（对齐雀魂 UI 槽位）
        val candidateCount: Int = 0,        // 当前动作的合法候选组总数
        val inferMs: Double = 0.0,
        val topCandidates: List<ActionCandidateScore> = emptyList()
    )

    private val env: OrtEnvironment = OrtEnvironment.getEnvironment()
    private var session: OrtSession? = null

    val isAvailable: Boolean
        get() = session != null

    init {
        session = loadModelFromAssets(context, MobileConfig.POLICY_MODEL_ASSET)
    }

    /**
     * 完整单步决策：支持普通动作、真实立直听牌掩码跟切 `reach_dahai`、
     * 暗杠/加杠二次 `atKanSelect` 推理以及吃/杠多候选精准索引解析。
     */
    fun decide(
        encoder: NativeEncoder,
        canAnkan: Boolean,
        canKakan: Boolean,
        canDaiminkan: Boolean,
        operationCandidates: List<LiqiDecoder.OperationCandidate> = emptyList(),
        lastDiscardTile: String = ""
    ): PolicyDecision? {
        val activeSession = session ?: return null
        val obs = encoder.encodeObs(atKanSelect = false) ?: return null
        val mask = encoder.legalMask(atKanSelect = false) ?: return null

        val t0 = System.nanoTime()
        val qValues = runInference(activeSession, obs, mask) ?: return null
        val bestAction = argmaxLegal(qValues, mask) ?: return null
        val topCandidates = buildTopCandidates(qValues, mask, limit = 3)

        var decision = decodeActionId(bestAction, canDaiminkan)

        // 场景 A：暗杠 / 加杠二次推理（atKanSelect = true）选出具体要杠的牌，并解析多杠候选索引
        if (bestAction == MobileConfig.ACTION_KAN && (canAnkan || canKakan)) {
            val kanObs = encoder.encodeObs(atKanSelect = true)
            val kanMask = encoder.legalMask(atKanSelect = true)
            if (kanObs != null && kanMask != null) {
                val kanQ = runInference(activeSession, kanObs, kanMask)
                val kanTileAction = if (kanQ != null) argmaxLegal(kanQ, kanMask) else null
                val kanTile = kanTileAction?.takeIf { it in 0 until MobileConfig.ACTION_TILE_COUNT }
                    ?.let { MobileConfig.MJAI_TILES_37[it] }

                // 对齐 PC 基线 game/automation.py::_process_oplist_for_kan：加杠(6)候选在前，暗杠(4)候选在后
                val kakanCombs = operationCandidates.firstOrNull { it.msType == MS_TYPE_KAKAN }?.combinations.orEmpty()
                val ankanCombs = operationCandidates.firstOrNull { it.msType == MS_TYPE_ANKAN }?.combinations.orEmpty()
                val mergedKanCombs = kakanCombs + ankanCombs

                val matchedIdx = if (!kanTile.isNullOrEmpty() && mergedKanCombs.isNotEmpty()) {
                    val normKan = deaka(kanTile)
                    mergedKanCombs.indexOfFirst { comb ->
                        comb.any { deaka(it) == normKan }
                    }.takeIf { it >= 0 }
                } else {
                    null
                }
                val resolvedType = when {
                    matchedIdx != null && matchedIdx < kakanCombs.size -> "kakan"
                    matchedIdx != null -> "ankan"
                    canKakan && !canAnkan -> "kakan"
                    else -> "ankan"
                }
                val consumed = matchedIdx?.let { mergedKanCombs.getOrNull(it) }.orEmpty()

                decision = decision.copy(
                    actionType = resolvedType,
                    tile = kanTile,
                    consumedTiles = consumed,
                    candidateIndex = matchedIdx,
                    candidateCount = mergedKanCombs.size
                )
            }
        }

        // 场景 B（P0-4(b)）：立直宣言时，调用 libriichi 真实立直合法切牌掩码过滤非听牌切牌
        if (bestAction == MobileConfig.ACTION_RIICHI) {
            val riichiMask = encoder.riichiDiscardMask()
            val effectiveMask = if (riichiMask != null && riichiMask.size >= MobileConfig.ACTION_TILE_COUNT) {
                riichiMask
            } else {
                Log.w(TAG, "立直掩码不可用，降级回退至常规切牌掩码")
                mask
            }
            val bestDiscardIdx = argmaxLegalTile(qValues, effectiveMask)
            val reachTile = bestDiscardIdx?.let { MobileConfig.MJAI_TILES_37[it] }
            decision = decision.copy(reachDahaiTile = reachTile)
        }

        // 场景 C（P0-5）：吃牌时根据 chiVariant 与 lastDiscardTile 精确匹配多候选组合索引
        if (decision.actionType == "chi" && decision.chiVariant != null) {
            val chiCombs = operationCandidates.firstOrNull { it.msType == MS_TYPE_CHI }?.combinations.orEmpty()
            if (chiCombs.isNotEmpty()) {
                val matchedIdx = matchChiCombinationIndex(chiCombs, lastDiscardTile, decision.chiVariant)
                val consumed = matchedIdx?.let { chiCombs.getOrNull(it) }.orEmpty()
                decision = decision.copy(
                    consumedTiles = consumed,
                    candidateIndex = matchedIdx,
                    candidateCount = chiCombs.size
                )
            }
        }

        val inferMs = (System.nanoTime() - t0) / 1_000_000.0
        return decision.copy(inferMs = inferMs, topCandidates = topCandidates)
    }

    /** 按集中配置 `MobileConfig.ACTION_PRIORITY` 计算当前操作集合在雀魂按钮栏中的槽位索引 */
    fun resolveButtonSlotIndex(availableActions: List<String>, targetAction: String): Int {
        val ordered = availableActions
            .distinct()
            .sortedBy { MobileConfig.ACTION_PRIORITY[it] ?: 50 }
        return ordered.indexOf(targetAction).coerceAtLeast(0)
    }

    /**
     * P0-5: 根据 `chiVariant`（0: low=[+1,+2], 1: mid=[-1,+1], 2: high=[-2,-1]）与上家舍牌，
     * 在雀魂下发的 `combination` 列表中匹配精确索引；同档位存在赤宝组合时优先选含赤宝组合。
     */
    private fun matchChiCombinationIndex(
        chiCombs: List<List<String>>,
        discardTile: String,
        chiVariant: Int
    ): Int? {
        if (chiCombs.size == 1) return 0
        val normDiscard = deaka(discardTile)
        if (normDiscard.length < 2) return 0
        val num = normDiscard[0].digitToIntOrNull() ?: return 0
        val suit = normDiscard[1]
        if (suit != 'm' && suit != 'p' && suit != 's') return 0

        val expectedPair = when (chiVariant) {
            0 -> listOf("${num + 1}$suit", "${num + 2}$suit") // chi_low: 吃最小牌，手牌出 +1, +2
            1 -> listOf("${num - 1}$suit", "${num + 1}$suit") // chi_mid: 吃中间牌，手牌出 -1, +1
            2 -> listOf("${num - 2}$suit", "${num - 1}$suit") // chi_high: 吃最大牌，手牌出 -2, -1
            else -> return 0
        }

        var fallbackIdx: Int? = null
        for ((idx, comb) in chiCombs.withIndex()) {
            val normComb = comb.map(::deaka).sorted()
            if (normComb == expectedPair.sorted()) {
                // 若存在赤宝组合则优先选用，否则记录第一个命中项
                if (comb.any { it.endsWith("r") }) return idx
                if (fallbackIdx == null) fallbackIdx = idx
            }
        }
        return fallbackIdx ?: 0
    }

    private fun deaka(tile: String): String = when (tile) {
        "5mr" -> "5m"
        "5pr" -> "5p"
        "5sr" -> "5s"
        else -> tile
    }

    private fun runInference(
        activeSession: OrtSession,
        obsFlat: FloatArray,
        mask: FloatArray
    ): FloatArray? {
        if (obsFlat.size != MobileConfig.OBS_FLAT_SIZE || mask.size != MobileConfig.ACTION_SPACE) {
            Log.w(TAG, "输入张量维度异常: obs=${obsFlat.size}, mask=${mask.size}")
            return null
        }
        return try {
            val obsShape = longArrayOf(1L, MobileConfig.OBS_CHANNELS.toLong(), MobileConfig.OBS_TILES.toLong())
            val maskShape = longArrayOf(1L, MobileConfig.ACTION_SPACE.toLong())
            OnnxTensor.createTensor(env, FloatBuffer.wrap(obsFlat), obsShape).use { obsTensor ->
                OnnxTensor.createTensor(env, FloatBuffer.wrap(mask), maskShape).use { maskTensor ->
                    val inputs = mapOf(
                        MobileConfig.TENSOR_OBS to obsTensor,
                        MobileConfig.TENSOR_MASK to maskTensor
                    )
                    activeSession.run(inputs).use { outputs ->
                        @Suppress("UNCHECKED_CAST")
                        val rawQ = (outputs.get(MobileConfig.TENSOR_Q_VALUES).get().value as Array<FloatArray>)[0]
                        rawQ.copyOf()
                    }
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Policy ONNX 推理失败: ${e.message}")
            null
        }
    }

    private fun argmaxLegal(qValues: FloatArray, mask: FloatArray): Int? {
        var bestIdx = -1
        var bestVal = Float.NEGATIVE_INFINITY
        for (i in 0 until minOf(qValues.size, mask.size)) {
            if (mask[i] > 0.5f && qValues[i] > bestVal) {
                bestVal = qValues[i]
                bestIdx = i
            }
        }
        return if (bestIdx >= 0) bestIdx else null
    }

    private fun argmaxLegalTile(qValues: FloatArray, mask: FloatArray): Int? {
        var bestIdx = -1
        var bestVal = Float.NEGATIVE_INFINITY
        val limit = minOf(MobileConfig.ACTION_TILE_COUNT, qValues.size, mask.size)
        for (i in 0 until limit) {
            if (mask[i] > 0.5f && qValues[i] > bestVal) {
                bestVal = qValues[i]
                bestIdx = i
            }
        }
        return if (bestIdx >= 0) bestIdx else null
    }

    private fun buildTopCandidates(
        qValues: FloatArray,
        mask: FloatArray,
        limit: Int
    ): List<ActionCandidateScore> {
        val legalIndices = (0 until MobileConfig.ACTION_SPACE).filter { mask[it] > 0.5f }
        if (legalIndices.isEmpty()) return emptyList()

        val maxQ = legalIndices.maxOf { qValues[it] }
        val expSum = legalIndices.sumOf { exp((qValues[it] - maxQ).toDouble()) }.coerceAtLeast(1e-9)

        return legalIndices
            .sortedByDescending { qValues[it] }
            .take(limit)
            .map { idx ->
                val prob = (exp((qValues[idx] - maxQ).toDouble()) / expSum).toFloat()
                val decoded = decodeActionId(idx, canDaiminkan = false)
                ActionCandidateScore(
                    actionId = idx,
                    actionType = decoded.actionType,
                    tile = decoded.tile,
                    qValue = qValues[idx],
                    probability = prob
                )
            }
    }

    private fun decodeActionId(actionId: Int, canDaiminkan: Boolean): PolicyDecision {
        return when {
            actionId in 0 until MobileConfig.ACTION_TILE_COUNT -> PolicyDecision(
                actionType = "dahai",
                tile = MobileConfig.MJAI_TILES_37[actionId]
            )
            actionId == MobileConfig.ACTION_RIICHI -> PolicyDecision(actionType = "reach")
            actionId == MobileConfig.ACTION_CHI_LOW -> PolicyDecision(actionType = "chi", chiVariant = 0)
            actionId == MobileConfig.ACTION_CHI_MID -> PolicyDecision(actionType = "chi", chiVariant = 1)
            actionId == MobileConfig.ACTION_CHI_HIGH -> PolicyDecision(actionType = "chi", chiVariant = 2)
            actionId == MobileConfig.ACTION_PON -> PolicyDecision(actionType = "pon")
            actionId == MobileConfig.ACTION_KAN -> PolicyDecision(
                actionType = if (canDaiminkan) "daiminkan" else "ankan"
            )
            actionId == MobileConfig.ACTION_AGARI -> PolicyDecision(actionType = "hora")
            actionId == MobileConfig.ACTION_RYUKYOKU -> PolicyDecision(actionType = "ryukyoku")
            else -> PolicyDecision(actionType = "none")
        }
    }

    /**
     * P1-1 + P2-3: 将策略 ONNX 模型流式解压缓存至 `context.cacheDir/onnx_models/`，
     * 通过文件路径调用 `env.createSession(path, opts)`，避免 21MB Java 堆峰值 OOM。
     */
    private fun loadModelFromAssets(context: Context, assetPath: String): OrtSession? {
        return try {
            val modelFile = extractAssetToCache(context, assetPath)
            val opts = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(MobileConfig.ORT_INTRA_OP_THREADS)
                setInterOpNumThreads(MobileConfig.ORT_INTER_OP_THREADS)
                setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT)
            }
            Log.i(TAG, "已离线加载策略 ONNX 模型 (${modelFile.name}, ${modelFile.length() / 1024} KB)")
            env.createSession(modelFile.absolutePath, opts)
        } catch (_: FileNotFoundException) {
            Log.w(TAG, "未内置 $assetPath，PolicyOnnxRunner 进入优雅降级模式")
            null
        } catch (e: Exception) {
            Log.e(TAG, "加载策略 ONNX 模型失败，降级运行: ${e.message}")
            null
        }
    }

    private fun extractAssetToCache(context: Context, assetPath: String): File {
        val cacheDir = File(context.cacheDir, "onnx_models").apply { mkdirs() }
        val fileName = assetPath.substringAfterLast('/')
        val targetFile = File(cacheDir, fileName)

        val expectedLength = runCatching {
            context.assets.openFd(assetPath).use { it.length }
        }.getOrDefault(-1L)

        if (targetFile.exists() && targetFile.length() > 0L &&
            (expectedLength <= 0L || targetFile.length() == expectedLength)
        ) {
            return targetFile
        }

        val tmpFile = File(cacheDir, "$fileName.tmp")
        context.assets.open(assetPath).use { input ->
            FileOutputStream(tmpFile).use { output ->
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val read = input.read(buffer)
                    if (read <= 0) break
                    output.write(buffer, 0, read)
                }
                output.flush()
            }
        }
        if (targetFile.exists()) targetFile.delete()
        if (!tmpFile.renameTo(targetFile)) {
            tmpFile.copyTo(targetFile, overwrite = true)
            tmpFile.delete()
        }
        return targetFile
    }

    override fun close() {
        runCatching { session?.close() }
        session = null
    }

    companion object {
        private const val TAG = "PolicyOnnxRunner"
        private const val MS_TYPE_CHI = 2
        private const val MS_TYPE_ANKAN = 4
        private const val MS_TYPE_KAKAN = 6
    }
}
