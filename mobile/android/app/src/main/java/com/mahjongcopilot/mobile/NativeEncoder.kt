package com.mahjongcopilot.mobile

import android.util.Log

/**
 * Rust JNI 观测编码器桥接类（对应 `libmjc_encoder.so`）
 *
 * 严格对齐 `mobile/android/rust-encoder/src/lib.rs` 的原生方法签名。
 * 线程安全由 Rust 侧 `Mutex<PlayerState>` 保障，并在 Kotlin 侧妥善管理生命周期释放。
 */
class NativeEncoder(private val seat: Int) : AutoCloseable {

    private var handle: Long = 0L

    init {
        if (isNativeLoaded) {
            handle = nativeCreate(seat)
        } else {
            Log.w(TAG, "libmjc_encoder.so 未加载，NativeEncoder 处于降级占位模式")
        }
    }

    val isReady: Boolean
        get() = isNativeLoaded && handle != 0L

    /** 喂入 MJAI JSON 事件并返回 `UpdateSummary` JSON 字符串 */
    fun update(mjaiJson: String): String {
        if (!isReady) return """{"ok":false,"error":"native encoder not loaded"}"""
        return nativeUpdate(handle, mjaiJson)
    }

    /** 编码 v4 观测张量，返回 `float[1012 * 34]` */
    fun encodeObs(atKanSelect: Boolean = false): FloatArray? {
        if (!isReady) return null
        return nativeEncodeObs(handle, atKanSelect)
    }

    /** 获取默认状态 46 维合法动作掩码（`1.0` 合法，`0.0` 非法） */
    fun legalMask(): FloatArray? {
        if (!isReady) return null
        return nativeLegalMask(handle)
    }

    /** 获取指定 `atKanSelect` 状态的 46 维合法动作掩码（暗杠/加杠二次推理） */
    fun legalMask(atKanSelect: Boolean): FloatArray? {
        if (!isReady) return null
        return if (!atKanSelect) {
            nativeLegalMask(handle)
        } else {
            nativeLegalMaskWithKanSelect(handle, true)
        }
    }

    /** 获取立直宣言后的 37 维合法听牌切牌掩码（不污染当前 PlayerState） */
    fun riichiDiscardMask(): FloatArray? {
        if (!isReady) return null
        return nativeRiichiDiscardMask(handle)
    }

    override fun close() {
        val ptr = handle
        handle = 0L
        if (isNativeLoaded && ptr != 0L) {
            nativeDestroy(ptr)
        }
    }

    companion object {
        private const val TAG = "NativeEncoder"

        @Volatile
        var isNativeLoaded: Boolean = false
            private set

        init {
            try {
                System.loadLibrary("mjc_encoder")
                isNativeLoaded = true
            } catch (e: UnsatisfiedLinkError) {
                Log.w(TAG, "无法加载 libmjc_encoder.so（基础校验 APK 降级模式）: ${e.message}")
                isNativeLoaded = false
            }
        }

        @JvmStatic
        private external fun nativeCreate(seat: Int): Long

        @JvmStatic
        private external fun nativeUpdate(handle: Long, mjaiJson: String): String

        @JvmStatic
        private external fun nativeEncodeObs(handle: Long, atKanSelect: Boolean): FloatArray?

        @JvmStatic
        private external fun nativeLegalMask(handle: Long): FloatArray?

        @JvmStatic
        private external fun nativeLegalMaskWithKanSelect(
            handle: Long,
            atKanSelect: Boolean
        ): FloatArray?

        @JvmStatic
        private external fun nativeRiichiDiscardMask(handle: Long): FloatArray?

        @JvmStatic
        private external fun nativeDestroy(handle: Long)
    }
}
