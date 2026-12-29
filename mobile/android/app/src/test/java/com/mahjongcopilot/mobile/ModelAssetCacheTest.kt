package com.mahjongcopilot.mobile

import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class ModelAssetCacheTest {
    @get:Rule val temp = TemporaryFolder()
    private val asset = "models/policy.onnx"
    private val cache get() = File(temp.root, "policy.onnx")
    private var model = "aaaa"
    private var modelReads = 0
    private var sidecar: String? = digest(model)

    private fun digest(text: String) = MessageDigest.getInstance("SHA-256")
        .digest(text.toByteArray()).joinToString("") { "%02x".format(it) }

    private fun open(path: String): InputStream = when (path) {
        asset -> { modelReads++; model.byteInputStream() }
        "$asset.sha256" -> sidecar?.byteInputStream() ?: throw FileNotFoundException(path)
        else -> throw AssertionError(path)
    }

    private fun readModel() = ModelAssetCache.load(temp.root, asset, ::open) { it.readText() }

    @Test fun equalLengthUpgradeRefreshesAndUnchangedCacheIsReused() {
        assertEquals("aaaa", readModel())
        model = "bbbb"
        sidecar = digest(model) + "  policy.onnx"
        assertEquals("bbbb", readModel())
        assertEquals("bbbb", readModel())
        assertEquals(2, modelReads)
    }

    @Test fun missingSidecarStillDetectsSameSizeChanges() {
        sidecar = null
        assertEquals("aaaa", readModel())
        model = "bbbb"
        assertEquals("bbbb", readModel())
    }

    @Test fun corruptCacheIsReplacedBeforeLoading() {
        cache.writeText("xxxx")
        assertEquals("aaaa", readModel())
    }

    @Test fun failedSessionIsRetriedFromFreshAsset() {
        readModel()
        var attempts = 0
        val result = ModelAssetCache.load(temp.root, asset, ::open) {
            if (++attempts == 1) {
                it.writeText("xxxx")
                throw IOException("bad cache")
            }
            it.readText()
        }
        assertEquals("aaaa", result)
        assertEquals(2, attempts)
        assertEquals(2, modelReads)
    }

    @Test fun secondSessionFailureClearsCacheAndStops() {
        var attempts = 0
        assertThrows(IOException::class.java) {
            ModelAssetCache.load(temp.root, asset, ::open) {
                attempts++
                throw IOException("session failure")
            }
        }
        assertFalse(cache.exists())
        assertEquals(2, attempts)
    }

    @Test fun badPackagedDigestPreservesPreviousCache() {
        cache.writeText("previous")
        sidecar = digest("different")
        assertThrows(IOException::class.java) { readModel() }
        assertEquals("previous", cache.readText())
        assertEquals(listOf(cache), temp.root.listFiles()!!.toList())
    }
}
