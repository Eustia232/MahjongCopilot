package com.mahjongcopilot.mobile

import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.DigestInputStream
import java.security.MessageDigest

internal object ModelAssetCache {
    @Synchronized
    fun <T> load(directory: File, asset: String, open: (String) -> InputStream, loadSession: (File) -> T): T {
        val sidecar = try {
            open("$asset.sha256")
        } catch (_: FileNotFoundException) {
            null
        }
        val expected = sidecar?.bufferedReader()?.use {
            val hex = it.readLine().orEmpty().trim().takeWhile { c -> !c.isWhitespace() }
            if (!hex.matches(Regex("[0-9a-fA-F]{64}"))) throw IOException("Invalid digest for $asset")
            hex.chunked(2).map { pair -> pair.toInt(16).toByte() }.toByteArray()
        } ?: open(asset).use { it.sha256() }

        Files.createDirectories(directory.toPath())
        val target = File(directory, asset.substringAfterLast('/'))
        if (!target.isFile || !expected.contentEquals(target.inputStream().use { it.sha256() })) {
            extract(target, asset, open, expected)
        }
        try {
            return loadSession(target)
        } catch (first: Exception) {
            Files.deleteIfExists(target.toPath())
            extract(target, asset, open, expected)
            try {
                return loadSession(target)
            } catch (retry: Exception) {
                Files.deleteIfExists(target.toPath())
                if (retry !== first) retry.addSuppressed(first)
                throw retry
            }
        }
    }

    private fun extract(target: File, asset: String, open: (String) -> InputStream, expected: ByteArray) {
        val tmp = File.createTempFile("model-", ".tmp", target.parentFile)
        try {
            val digest = MessageDigest.getInstance("SHA-256")
            open(asset).use { input ->
                tmp.outputStream().use { output ->
                    DigestInputStream(input, digest).copyTo(output)
                }
            }
            if (!expected.contentEquals(digest.digest())) throw IOException("Digest mismatch for $asset")
            Files.move(tmp.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } finally {
            tmp.delete()
        }
    }

    private fun InputStream.sha256(): ByteArray {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(DEFAULT_BUFFER_SIZE)
        while (true) {
            val count = read(buffer)
            if (count < 0) break
            digest.update(buffer, 0, count)
        }
        return digest.digest()
    }
}
