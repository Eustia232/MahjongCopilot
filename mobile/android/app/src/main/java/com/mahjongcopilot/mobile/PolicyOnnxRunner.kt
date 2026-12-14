package com.mahjongcopilot.mobile

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.Context
import android.util.Log
import java.io.FileNotFoundException
import java.nio.FloatBuffer
import kotlin.math.exp

/**
 * 端侧离线策略网络推理器（ZC211 B+1 S3 FP16 ONNX）
 *
 * 严格对齐 `docs/API_AND_ONNX_CONTRACT.md` 第 4.2 节：
 * - 模型路径：`assets/models/zc211_bplus1_S3_fp16.onnx`
 * - Inputs：`obs [1, 1012, 34]`、`mask [1, 46]`（FP32，`1.0` 合法，`0.0` 非法）
 * - Output：`q_values [1, 46]`（非法动作掩码为 `-1e4`）
 *
 * 完整支持：
 * 1. 普通切牌 / 吃 / 碰 / 大明杠 / 和牌 / 流局 / 跳过；
 * 2. 立直宣言与立直跟切 `reach_dahai`（选中立直后继续决策立直宣言牌）；
 * 3. 暗杠 / 加杠二次 `encodeObs(atKanSelect = true)` 推理选出具体杠牌；
 * 4. 集中配置 `MobileConfig.ACTION_PRIORITY` 排序按钮槽位。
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
        val actionType: String,         // dahai / reach / chi / pon / daiminkan / ankan / kakan / hora / ryukyoku / none
        val tile: String? = null,       // 切牌或选杠目标牌
        val reachDahaiTile: String? = null, // 立直宣言后的跟切牌
        val chiVariant: Int? = null,    // 0: low, 1: mid, 2: high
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
     * 完整单步决策：支持普通动作、立直跟切 `reach_dahai` 与暗杠/加杠二次 `atKanSelect` 推理
     */
    fun decide(
        encoder: NativeEncoder,
        canAnkan: Boolean,
        canKakan: Boolean,
        canDaiminkan: Boolean
    ): PolicyDecision? {
        val activeSession = session ?: return null
        val obs = encoder.encodeObs(atKanSelect = false) ?: return null
        val mask = encoder.legalMask(atKanSelect = false) ?: return null

        val t0 = System.nanoTime()
        val qValues = runInference(activeSession, obs, mask) ?: return null
        val bestAction = argmaxLegal(qValues, mask) ?: return null
        val topCandidates = buildTopCandidates(qValues, mask, limit = 3)

        var decision = decodeActionId(bestAction, canDaiminkan)

        // 场景 A：暗杠 / 加杠二次推理（atKanSelect = true）选出具体要杠的牌
        if (bestAction == MobileConfig.ACTION_KAN && (canAnkan || canKakan)) {
            val kanObs = encoder.encodeObs(atKanSelect = true)
            val kanMask = encoder.legalMask(atKanSelect = true)
            if (kanObs != null && kanMask != null) {
                val kanQ = runInference(activeSession, kanObs, kanMask)
                val kanTileAction = if (kanQ != null) argmaxLegal(kanQ, kanMask) else null
                val kanTile = kanTileAction?.takeIf { it in 0 until MobileConfig.ACTION_TILE_COUNT }
                    ?.let { MobileConfig.MJAI_TILES_37[it] }
                decision = decision.copy(
                    actionType = if (canKakan && !canAnkan) "kakan" else "ankan",
                    tile = kanTile
                )
            }
        }

        // 场景 B：立直宣言时，从合法切牌子掩码中同步选出最优立直跟切牌（reach_dahai）
        if (bestAction == MobileConfig.ACTION_RIICHI) {
            val bestDiscardIdx = argmaxLegalTile(qValues, mask)
            val reachTile = bestDiscardIdx?.let { MobileConfig.MJAI_TILES_37[it] }
            decision = decision.copy(reachDahaiTile = reachTile)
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
        for (i in 0 until MobileConfig.ACTION_TILE_COUNT) {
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

    private fun loadModelFromAssets(context: Context, assetPath: String): OrtSession? {
        return try {
            val bytes = context.assets.open(assetPath).use { it.readBytes() }
            val opts = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(MobileConfig.ORT_INTRA_OP_THREADS)
                setInterOpNumThreads(MobileConfig.ORT_INTER_OP_THREADS)
                setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT)
            }
            Log.i(TAG, "已离线加载策略 ONNX 模型 ($assetPath, ${bytes.size / 1024} KB)")
            env.createSession(bytes, opts)
        } catch (_: FileNotFoundException) {
            Log.w(TAG, "未内置 $assetPath，PolicyOnnxRunner 进入优雅降级模式")
            null
        } catch (e: Exception) {
            Log.e(TAG, "加载策略 ONNX 模型失败，降级运行: ${e.message}")
            null
        }
    }

    override fun close() {
        runCatching { session?.close() }
        session = null
    }

    companion object {
        private const val TAG = "PolicyOnnxRunner"
    }
}
