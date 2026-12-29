import Foundation
import MJCIosEncoder

/// Rust C-ABI 观测编码器（`libmjc_ios_encoder.a`）的线程安全 Swift 封装
///
/// 通过 RAII 在 `deinit` 时自动调用 `mjc_ios_destroy` 释放原生堆内存，避免泄漏。
final class NativeEncoder {
    private let lock = NSLock()
    private var handle: UnsafeMutableRawPointer?
    let seat: UInt8

    /// 当前编码器是否已成功初始化
    var isReady: Bool {
        lock.lock()
        defer { lock.unlock() }
        return handle != nil
    }

    init?(seat: UInt8) {
        guard let ptr = mjc_ios_create(seat) else {
            return nil
        }
        self.seat = seat
        self.handle = ptr
    }

    deinit {
        close()
    }

    /// 显式销毁底层 Rust 句柄
    func close() {
        lock.lock()
        let ptr = handle
        handle = nil
        lock.unlock()
        if let ptr = ptr {
            mjc_ios_destroy(ptr)
        }
    }

    /// 喂入一条 MJAI JSON 事件并返回完整状态摘要字典
    func update(mjaiJson: String) -> [String: Any]? {
        lock.lock()
        defer { lock.unlock() }
        guard let ptr = handle else { return nil }

        let rawPtr: UnsafeMutablePointer<CChar>? = mjaiJson.withCString { cstr in
            mjc_ios_update_json(ptr, cstr)
        }
        guard let jsonPtr = rawPtr else { return nil }
        defer { mjc_ios_free_string(jsonPtr) }

        let jsonStr = String(cString: jsonPtr)
        guard let data = jsonStr.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return obj
    }

    /// 一次编码 v4 观测张量（34408）与 46 维合法动作掩码
    func encodeObsAndMask(atKanSelect: Bool = false) -> (obs: [Float], mask: [Float])? {
        lock.lock()
        defer { lock.unlock() }
        guard let ptr = handle else { return nil }

        var obs = [Float](repeating: 0, count: MobileConfig.obsFlatSize)
        var mask = [Float](repeating: 0, count: MobileConfig.actionSpace)

        let rc: Int32 = obs.withUnsafeMutableBufferPointer { obsBuf in
            mask.withUnsafeMutableBufferPointer { maskBuf in
                guard let obsBase = obsBuf.baseAddress,
                      let maskBase = maskBuf.baseAddress else {
                    return -1
                }
                return mjc_ios_encode_obs(ptr, atKanSelect ? 1 : 0, obsBase, maskBase)
            }
        }
        guard rc == 0 else { return nil }
        return (obs, mask)
    }

    /// 推演立直宣言后的 37 维合法听牌切牌掩码（底层克隆推演，绝不污染原状态）
    func riichiDiscardMask() -> [Float]? {
        lock.lock()
        defer { lock.unlock() }
        guard let ptr = handle else { return nil }

        var mask37 = [Float](repeating: 0, count: MobileConfig.actionTileCount)
        let rc: Int32 = mask37.withUnsafeMutableBufferPointer { buf in
            guard let base = buf.baseAddress else { return -1 }
            return mjc_ios_riichi_discard_mask(ptr, base)
        }
        guard rc == 0 else { return nil }
        return mask37
    }
}
