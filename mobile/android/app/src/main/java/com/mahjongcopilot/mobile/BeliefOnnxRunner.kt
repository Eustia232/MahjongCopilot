package com.mahjongcopilot.mobile

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import android.content.Context
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileNotFoundException
import java.io.FileOutputStream
import java.nio.FloatBuffer
import kotlin.math.round

/**
 * 端侧离线 BeliefNet 读牌雷达推理器（ORT Mobile）
 *
 * 严格对齐 `docs/API_AND_ONNX_CONTRACT.md` 第 3.1 节与第 4.1 节：
 * - 模型路径：`assets/models/akasha_v3_belief_net_fp16.onnx`（FP32 I/O + Weight-only FP16）
 * - Input：`obs` `float32[1, 1012, 34]`
 * - Outputs：`shanten_prob [1, 3, 7]`、`waits_prob [1, 3, 34]`、`furiten_prob [1, 3]`
 * - 若离线资产缺失（如 Push 基础校验 APK），自动优雅降级不崩，返回 `null`。
 */
class BeliefOnnxRunner(context: Context) : AutoCloseable {

    private val env: OrtEnvironment = OrtEnvironment.getEnvironment()
    private var session: OrtSession? = null

    val isAvailable: Boolean
        get() = session != null

    init {
        session = loadModelFromAssets(context, MobileConfig.BELIEF_MODEL_ASSET)
    }

    /**
     * 执行单次旁路读牌推理，直接输出与 PC 端 `/api/state -> belief` 100% 同构的 JSON
     *
     * @param obsFlat 长度 `1012 * 34` 的行主序观测数组
     * @param opponentRiichi 长度 3，分别对应下家/对家/上家是否已立直
     * @param handTiles 当前自家手牌列表（含赤宝 `5mr/5pr/5sr`）
     */
    fun inferBeliefJson(
        obsFlat: FloatArray,
        opponentRiichi: BooleanArray,
        handTiles: List<String>
    ): JSONObject? {
        val activeSession = session ?: return null
        if (obsFlat.size != MobileConfig.OBS_FLAT_SIZE) {
            Log.w(TAG, "obs 长度不匹配: ${obsFlat.size}")
            return null
        }

        val t0 = System.nanoTime()
        return try {
            val shape = longArrayOf(1L, MobileConfig.OBS_CHANNELS.toLong(), MobileConfig.OBS_TILES.toLong())
            OnnxTensor.createTensor(env, FloatBuffer.wrap(obsFlat), shape).use { obsTensor ->
                activeSession.run(mapOf(MobileConfig.TENSOR_OBS to obsTensor)).use { outputs ->
                    @Suppress("UNCHECKED_CAST")
                    val shantenArr = (outputs.get(MobileConfig.TENSOR_SHANTEN_PROB).get().value as Array<Array<FloatArray>>)[0]
                    @Suppress("UNCHECKED_CAST")
                    val waitsArr = (outputs.get(MobileConfig.TENSOR_WAITS_PROB).get().value as Array<Array<FloatArray>>)[0]
                    @Suppress("UNCHECKED_CAST")
                    val furitenArr = (outputs.get(MobileConfig.TENSOR_FURITEN_PROB).get().value as Array<FloatArray>)[0]

                    val inferMs = (System.nanoTime() - t0) / 1_000_000.0
                    buildContractBeliefJson(shantenArr, waitsArr, furitenArr, opponentRiichi, handTiles, inferMs)
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "BeliefNet 推理异常: ${e.message}")
            null
        }
    }

    /** 严格按契约第 3.1 节数学定义组装 `belief` JSON */
    private fun buildContractBeliefJson(
        shantenProb: Array<FloatArray>,
        waitsProb: Array<FloatArray>,
        furitenProb: FloatArray,
        opponentRiichi: BooleanArray,
        handTiles: List<String>,
        inferMs: Double
    ): JSONObject {
        val opponentsJson = JSONArray()
        val jointNoHit = FloatArray(MobileConfig.OBS_TILES) { 1.0f }

        for (o in 0 until MobileConfig.NUM_OPPONENTS) {
            val riichi = opponentRiichi.getOrElse(o) { false }
            val tenpaiProb = shantenProb[o][0].coerceIn(0.0f, 1.0f)
            var expectedShanten = 0.0f
            for (k in 0 until MobileConfig.SHANTEN_CLASSES) {
                expectedShanten += k * shantenProb[o][k]
            }
            val weight = if (riichi) 1.0f else tenpaiProb

            val indexedWaits = ArrayList<Pair<Int, Float>>(MobileConfig.OBS_TILES)
            for (t in 0 until MobileConfig.OBS_TILES) {
                val rawWait = waitsProb[o][t].coerceIn(0.0f, 1.0f)
                val effWait = (rawWait * weight).coerceIn(0.0f, 1.0f)
                jointNoHit[t] *= (1.0f - effWait)
                indexedWaits.add(t to rawWait)
            }
            indexedWaits.sortByDescending { it.second }

            val topWaitsJson = JSONArray()
            for (i in 0 until minOf(MobileConfig.TOP_WAITS_PER_OPPONENT, indexedWaits.size)) {
                val (tileIdx, prob) = indexedWaits[i]
                topWaitsJson.put(
                    JSONObject().apply {
                        put("tile", MobileConfig.MJAI_TILES_34[tileIdx])
                        put("prob", round4(prob))
                    }
                )
            }

            opponentsJson.put(
                JSONObject().apply {
                    put("rel_seat", o + 1)
                    put("label", MobileConfig.OPPONENT_LABELS[o])
                    put("riichi", riichi)
                    put("tenpai_prob", round4(tenpaiProb))
                    put("expected_shanten", round3(expectedShanten))
                    put("furiten_prob", round4(furitenProb[o].coerceIn(0.0f, 1.0f)))
                    put("top_waits", topWaitsJson)
                }
            )
        }

        val jointRisk34 = FloatArray(MobileConfig.OBS_TILES) { t ->
            (1.0f - jointNoHit[t]).coerceIn(0.0f, 1.0f)
        }

        val jointRiskJson = JSONArray()
        jointRisk34.forEach { jointRiskJson.put(round4(it)) }

        // 手牌放铳风险（赤宝 5mr/5pr/5sr 归一化映射至 5m/5p/5s）
        val handRisksJson = JSONObject()
        val candidateDanger = mutableListOf<Pair<String, Float>>()
        if (handTiles.isNotEmpty()) {
            val seenHand = LinkedHashSet<String>(handTiles)
            for (tile in seenHand) {
                val normIdx = tileToIndex34(tile)
                if (normIdx in 0 until MobileConfig.OBS_TILES) {
                    val risk = jointRisk34[normIdx]
                    handRisksJson.put(tile, round4(risk))
                    if (risk >= MobileConfig.DANGER_TILE_THRESHOLD) {
                        candidateDanger.add(tile to risk)
                    }
                }
            }
        } else {
            for (t in 0 until MobileConfig.OBS_TILES) {
                val risk = jointRisk34[t]
                if (risk >= MobileConfig.DANGER_TILE_THRESHOLD) {
                    candidateDanger.add(MobileConfig.MJAI_TILES_34[t] to risk)
                }
            }
        }
        candidateDanger.sortByDescending { it.second }

        val dangerTilesJson = JSONArray()
        for (i in 0 until minOf(MobileConfig.MAX_DANGER_TILES, candidateDanger.size)) {
            dangerTilesJson.put(
                JSONObject().apply {
                    put("tile", candidateDanger[i].first)
                    put("prob", round4(candidateDanger[i].second))
                }
            )
        }

        return JSONObject().apply {
            put("enabled", true)
            put("mode", "4P")
            put("infer_ms", round2(inferMs))
            put("opponents", opponentsJson)
            put("joint_risk_34", jointRiskJson)
            put("hand_risks", handRisksJson)
            put("danger_tiles", dangerTilesJson)
        }
    }

    private fun tileToIndex34(tile: String): Int {
        val norm = when (tile) {
            "5mr" -> "5m"
            "5pr" -> "5p"
            "5sr" -> "5s"
            else -> tile
        }
        return MobileConfig.MJAI_TILES_34.indexOf(norm)
    }

    /**
     * P1-1 + P2-3: 将模型流式解压缓存至 `context.cacheDir/onnx_models/`，
     * 通过文件路径调用 `env.createSession(path, opts)`，彻底消除 Java 堆 ByteArray OOM 峰值。
     */
    private fun loadModelFromAssets(context: Context, assetPath: String): OrtSession? {
        return try {
            val modelFile = extractAssetToCache(context, assetPath)
            val opts = OrtSession.SessionOptions().apply {
                setIntraOpNumThreads(MobileConfig.ORT_INTRA_OP_THREADS)
                setInterOpNumThreads(MobileConfig.ORT_INTER_OP_THREADS)
                setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT)
            }
            Log.i(TAG, "已离线加载 BeliefNet ONNX 模型 (${modelFile.name}, ${modelFile.length() / 1024} KB)")
            env.createSession(modelFile.absolutePath, opts)
        } catch (_: FileNotFoundException) {
            Log.w(TAG, "未内置 $assetPath，BeliefNet 进入优雅降级模式")
            null
        } catch (e: Exception) {
            Log.e(TAG, "加载 BeliefNet 模型失败，降级运行: ${e.message}")
            null
        }
    }

    private fun extractAssetToCache(context: Context, assetPath: String): File {
        val cacheDir = File(context.cacheDir, "onnx_models").apply { mkdirs() }
        val fileName = assetPath.substringAfterLast('/')
        val targetFile = File(cacheDir, fileName)

        // 先尝试获取未压缩 asset 长度，用于体积校验避免重复拷贝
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

    private fun round2(v: Double): Double = round(v * 100.0) / 100.0
    private fun round3(v: Float): Double = round(v * 1000.0) / 1000.0
    private fun round4(v: Float): Double = round(v * 10000.0) / 10000.0

    override fun close() {
        runCatching { session?.close() }
        session = null
    }

    companion object {
        private const val TAG = "BeliefOnnxRunner"
    }
}
