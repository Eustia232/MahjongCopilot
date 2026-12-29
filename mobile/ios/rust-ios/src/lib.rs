//! MahjongCopilot iOS 端侧观测编码器（Rust C-ABI 静态库）
//!
//! 直接复用仓库内自包含 `../../android/rust-encoder/vendor/libriichi` 的 `PlayerState`，
//! 为 iOS Swift + ONNX Runtime 提供与 PC/Android 端 100% 数值一致的 v4 特征张量与合法动作掩码：
//! - `obs`: `float32[1012 * 34]`（行主序展平，对应 `[1, 1012, 34]`）
//! - `mask`: `float32[46]`（`1.0` 合法，`0.0` 非法，对应 `[1, 46]`）
//! - `riichi_discard_mask`: `float32[37]`（克隆状态模拟立直宣言后的合法听牌切牌掩码）

use riichi::mjai::Event;
use riichi::state::{ActionCandidate, PlayerState};
use serde::Serialize;
use std::ffi::{CStr, CString, c_char, c_void};
use std::slice;
use std::sync::{Mutex, Once};

/// 编码器集中配置常量（严格对齐 v4 观测与 46 维动作契约）
pub struct EncoderConfig;

impl EncoderConfig {
    /// Mortal / ZC211 v4 观测版本
    pub const OBS_VERSION: u32 = 4;
    /// 观测特征通道数
    pub const OBS_CHANNELS: usize = 1012;
    /// 34 种标准麻将牌面
    pub const OBS_TILES: usize = 34;
    /// 展平后观测总长度（1012 * 34 = 34408）
    pub const OBS_FLAT_LEN: usize = Self::OBS_CHANNELS * Self::OBS_TILES;
    /// 动作空间维度（37 切牌/选杠 + 1 立直 + 3 吃 + 1 碰 + 1 杠 + 1 和 + 1 流局 + 1 跳过 = 46）
    pub const ACTION_SPACE: usize = 46;
    /// 切牌动作维度（34 普通牌 + 3 赤宝 = 37）
    pub const TILE_ACTION_COUNT: usize = 37;
    /// 合法座次范围 `[0, 4)`
    pub const NUM_SEATS: u8 = 4;
}

static INIT_TABLES: Once = Once::new();

/// 确保向听/和牌查表全局仅初始化一次
fn ensure_riichi_tables() {
    INIT_TABLES.call_once(|| {
        riichi::algo::shanten::ensure_init();
        riichi::algo::agari::ensure_init();
    });
}

/// 每次 `update` 后返回给 Swift 层的轻量状态摘要（与 Android/PC 同构）
#[derive(Debug, Serialize)]
pub struct UpdateSummary {
    pub ok: bool,
    pub error: Option<String>,
    pub can_act: bool,
    pub can_discard: bool,
    pub can_chi_low: bool,
    pub can_chi_mid: bool,
    pub can_chi_high: bool,
    pub can_pon: bool,
    pub can_daiminkan: bool,
    pub can_kakan: bool,
    pub can_ankan: bool,
    pub can_riichi: bool,
    pub can_tsumo_agari: bool,
    pub can_ron_agari: bool,
    pub can_ryukyoku: bool,
    pub can_pass: bool,
    pub target_actor: u8,
    pub shanten: i8,
    pub at_turn: u8,
    pub tiles_left: u8,
    pub is_riichi_self: bool,
    pub riichi_declared: [bool; 4],
}

impl UpdateSummary {
    fn from_state(state: &PlayerState, cans: ActionCandidate) -> Self {
        let riichi_arr = state.riichi_declared();
        Self {
            ok: true,
            error: None,
            can_act: cans.can_act(),
            can_discard: cans.can_discard,
            can_chi_low: cans.can_chi_low,
            can_chi_mid: cans.can_chi_mid,
            can_chi_high: cans.can_chi_high,
            can_pon: cans.can_pon,
            can_daiminkan: cans.can_daiminkan,
            can_kakan: cans.can_kakan,
            can_ankan: cans.can_ankan,
            can_riichi: cans.can_riichi,
            can_tsumo_agari: cans.can_tsumo_agari,
            can_ron_agari: cans.can_ron_agari,
            can_ryukyoku: cans.can_ryukyoku,
            can_pass: cans.can_pass(),
            target_actor: cans.target_actor,
            shanten: state.shanten(),
            at_turn: state.at_turn(),
            tiles_left: state.tiles_left(),
            is_riichi_self: riichi_arr[0],
            riichi_declared: riichi_arr,
        }
    }

    fn err(msg: impl Into<String>) -> Self {
        Self {
            ok: false,
            error: Some(msg.into()),
            can_act: false,
            can_discard: false,
            can_chi_low: false,
            can_chi_mid: false,
            can_chi_high: false,
            can_pon: false,
            can_daiminkan: false,
            can_kakan: false,
            can_ankan: false,
            can_riichi: false,
            can_tsumo_agari: false,
            can_ron_agari: false,
            can_ryukyoku: false,
            can_pass: false,
            target_actor: 0,
            shanten: 8,
            at_turn: 0,
            tiles_left: 70,
            is_riichi_self: false,
            riichi_declared: [false; 4],
        }
    }
}

/// 线程安全的端侧编码会话
pub struct EncoderSession {
    inner: Mutex<PlayerState>,
}

impl EncoderSession {
    /// 创建指定座次（0~3）的编码会话
    pub fn new(seat: u8) -> Result<Self, String> {
        if seat >= EncoderConfig::NUM_SEATS {
            return Err(format!("invalid seat: {seat}, expected 0..4"));
        }
        ensure_riichi_tables();
        Ok(Self {
            inner: Mutex::new(PlayerState::new(seat)),
        })
    }

    /// 喂入一条 MJAI JSON 事件并返回更新后的候选动作摘要
    pub fn update_json(&self, mjai_json: &str) -> UpdateSummary {
        let event: Event = match serde_json::from_str(mjai_json) {
            Ok(ev) => ev,
            Err(e) => return UpdateSummary::err(format!("mjai json parse error: {e}")),
        };
        let mut guard = match self.inner.lock() {
            Ok(g) => g,
            Err(_) => return UpdateSummary::err("encoder mutex poisoned"),
        };
        match guard.update(&event) {
            Ok(cans) => UpdateSummary::from_state(&guard, cans),
            Err(e) => UpdateSummary::err(format!("state update error: {e}")),
        }
    }

    /// 一次编码观测张量 `obs`（34408）与合法动作掩码 `mask`（46），避免重复计算
    pub fn encode_obs_and_mask(&self, at_kan_select: bool) -> Result<(Vec<f32>, Vec<f32>), String> {
        let guard = self
            .inner
            .lock()
            .map_err(|_| "encoder mutex poisoned".to_string())?;
        let (obs, mask) = guard.encode_obs(EncoderConfig::OBS_VERSION, at_kan_select);
        let (obs_vec, offset) = obs.into_raw_vec_and_offset();
        if offset != Some(0) || obs_vec.len() != EncoderConfig::OBS_FLAT_LEN {
            return Err(format!(
                "unexpected obs layout: len={}, offset={:?}",
                obs_vec.len(),
                offset
            ));
        }
        let mask_vec: Vec<f32> = mask
            .iter()
            .map(|&legal| if legal { 1.0_f32 } else { 0.0_f32 })
            .collect();
        if mask_vec.len() != EncoderConfig::ACTION_SPACE {
            return Err(format!("unexpected mask len: {}", mask_vec.len()));
        }
        Ok((obs_vec, mask_vec))
    }

    /// 在克隆状态上模拟立直宣言，获取 37 维合法听牌切牌掩码（绝不污染原会话）
    pub fn encode_riichi_discard_mask(&self) -> Result<Vec<f32>, String> {
        let mut cloned = {
            let guard = self
                .inner
                .lock()
                .map_err(|_| "encoder mutex poisoned".to_string())?;
            guard.clone()
        };
        let reach_event = Event::Reach {
            actor: cloned.player_id(),
        };
        cloned
            .update(&reach_event)
            .map_err(|e| format!("riichi simulation update error: {e}"))?;
        let (_obs, mask) = cloned.encode_obs(EncoderConfig::OBS_VERSION, false);
        if mask.len() < EncoderConfig::TILE_ACTION_COUNT {
            return Err(format!("unexpected riichi mask len: {}", mask.len()));
        }
        let out: Vec<f32> = mask
            .iter()
            .take(EncoderConfig::TILE_ACTION_COUNT)
            .map(|&legal| if legal { 1.0_f32 } else { 0.0_f32 })
            .collect();
        Ok(out)
    }
}

/// 将原始 C 指针安全转换为不可变引用
unsafe fn session_from_ptr<'a>(ptr: *mut c_void) -> Option<&'a EncoderSession> {
    if ptr.is_null() {
        None
    } else {
        // SAFETY: 句柄由 `mjc_ios_create` 通过 `Box::into_raw` 创建，直到 `mjc_ios_destroy` 前有效
        Some(unsafe { &*(ptr as *const EncoderSession) })
    }
}

// ============================================================================
// C-ABI 导出接口（供 Swift 通过 module.modulemap 无缝调用）
// ============================================================================

/// 创建编码器实例，返回不透明指针句柄（非法座次返回 NULL）
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_create(seat: u8) -> *mut c_void {
    match EncoderSession::new(seat) {
        Ok(session) => Box::into_raw(Box::new(session)) as *mut c_void,
        Err(_) => std::ptr::null_mut(),
    }
}

/// 喂入一条 MJAI JSON 事件：
/// - 返回 `1`：更新成功且 `can_act == true`
/// - 返回 `0`：更新成功且 `can_act == false`
/// - 返回 `-1`：空指针或无效 UTF-8
/// - 返回 `-2`：JSON 解析失败或状态机更新失败
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_update(ptr: *mut c_void, json_cstr: *const c_char) -> i32 {
    let Some(session) = (unsafe { session_from_ptr(ptr) }) else {
        return -1;
    };
    if json_cstr.is_null() {
        return -1;
    }
    let Ok(json_str) = (unsafe { CStr::from_ptr(json_cstr) }).to_str() else {
        return -1;
    };
    let summary = session.update_json(json_str);
    if !summary.ok {
        return -2;
    }
    if summary.can_act { 1 } else { 0 }
}

/// 喂入一条 MJAI JSON 事件并返回完整 `UpdateSummary` JSON（需配合 `mjc_ios_free_string` 释放）
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_update_json(ptr: *mut c_void, json_cstr: *const c_char) -> *mut c_char {
    let summary = match unsafe { session_from_ptr(ptr) } {
        None => UpdateSummary::err("null encoder handle"),
        Some(session) => {
            if json_cstr.is_null() {
                UpdateSummary::err("null json_cstr")
            } else {
                match unsafe { CStr::from_ptr(json_cstr) }.to_str() {
                    Ok(s) => session.update_json(s),
                    Err(e) => UpdateSummary::err(format!("invalid utf-8: {e}")),
                }
            }
        }
    };
    let json_text = serde_json::to_string(&summary)
        .unwrap_or_else(|_| r#"{"ok":false,"error":"serialize failed"}"#.to_string());
    match CString::new(json_text) {
        Ok(cstr) => cstr.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 释放由 `mjc_ios_update_json` 返回的堆分配 C 字符串
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_free_string(cstr: *mut c_char) {
    if !cstr.is_null() {
        // SAFETY: 仅接受由 `CString::into_raw` 创建的指针
        unsafe {
            drop(CString::from_raw(cstr));
        }
    }
}

/// 编码 v4 观测张量（`out_obs[34408]`）与 46 维合法动作掩码（`out_mask[46]`）
///
/// 返回 `0` 表示成功；`-1` 表示空指针；`-2` 表示编码异常。
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_encode_obs(
    ptr: *mut c_void,
    at_kan_select: i32,
    out_obs: *mut f32,
    out_mask: *mut f32,
) -> i32 {
    let Some(session) = (unsafe { session_from_ptr(ptr) }) else {
        return -1;
    };
    if out_obs.is_null() || out_mask.is_null() {
        return -1;
    }
    match session.encode_obs_and_mask(at_kan_select != 0) {
        Ok((obs_vec, mask_vec)) => {
            // SAFETY: 调用方承诺 `out_obs` 至少有 34408 个 f32、`out_mask` 至少有 46 个 f32
            unsafe {
                let dst_obs = slice::from_raw_parts_mut(out_obs, EncoderConfig::OBS_FLAT_LEN);
                dst_obs.copy_from_slice(&obs_vec);
                let dst_mask = slice::from_raw_parts_mut(out_mask, EncoderConfig::ACTION_SPACE);
                dst_mask.copy_from_slice(&mask_vec);
            }
            0
        }
        Err(_) => -2,
    }
}

/// 获取立直宣言后的 37 维合法听牌切牌掩码（写入 `out_mask37[37]`，不污染原状态）
///
/// 返回 `0` 表示成功；`-1` 表示空指针；`-2` 表示推演失败。
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_riichi_discard_mask(ptr: *mut c_void, out_mask37: *mut f32) -> i32 {
    let Some(session) = (unsafe { session_from_ptr(ptr) }) else {
        return -1;
    };
    if out_mask37.is_null() {
        return -1;
    }
    match session.encode_riichi_discard_mask() {
        Ok(mask37) => {
            // SAFETY: 调用方承诺 `out_mask37` 至少有 37 个 f32
            unsafe {
                let dst = slice::from_raw_parts_mut(out_mask37, EncoderConfig::TILE_ACTION_COUNT);
                dst.copy_from_slice(&mask37);
            }
            0
        }
        Err(_) => -2,
    }
}

/// 销毁原生编码器句柄并释放内存
#[unsafe(no_mangle)]
pub extern "C" fn mjc_ios_destroy(ptr: *mut c_void) {
    if !ptr.is_null() {
        // SAFETY: 句柄由 `mjc_ios_create` 通过 `Box::into_raw` 创建，调用方保证只释放一次
        unsafe {
            drop(Box::from_raw(ptr as *mut EncoderSession));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CString;

    fn sample_start_kyoku() -> &'static str {
        r#"{
            "type": "start_kyoku",
            "bakaze": "E",
            "dora_marker": "5m",
            "kyoku": 1,
            "honba": 0,
            "kyotaku": 0,
            "oya": 0,
            "scores": [25000, 25000, 25000, 25000],
            "tehais": [
                ["1m","1m","1m","2p","3p","4p","5s","6s","7s","E","E","S","W"],
                ["?","?","?","?","?","?","?","?","?","?","?","?","?"],
                ["?","?","?","?","?","?","?","?","?","?","?","?","?"],
                ["?","?","?","?","?","?","?","?","?","?","?","?","?"]
            ]
        }"#
    }

    #[test]
    fn test_c_abi_lifecycle_encode_obs_and_kan_select() {
        // 非法座次返回空指针
        assert!(mjc_ios_create(4).is_null());

        let ptr = mjc_ios_create(0);
        assert!(!ptr.is_null(), "seat 0 encoder must be created");

        let start_c = CString::new(sample_start_kyoku()).unwrap();
        let rc_start = mjc_ios_update(ptr, start_c.as_ptr());
        assert_eq!(rc_start, 0, "start_kyoku should succeed without immediate action");

        // 摸入第四张 1m，可切牌且可暗杠
        let tsumo_c = CString::new(r#"{"type":"tsumo","actor":0,"pai":"1m"}"#).unwrap();
        let rc_tsumo = mjc_ios_update(ptr, tsumo_c.as_ptr());
        assert_eq!(rc_tsumo, 1, "tsumo on self seat must return can_act=1");

        let mut obs = vec![0.0_f32; EncoderConfig::OBS_FLAT_LEN];
        let mut mask = vec![0.0_f32; EncoderConfig::ACTION_SPACE];
        let rc_enc = mjc_ios_encode_obs(ptr, 0, obs.as_mut_ptr(), mask.as_mut_ptr());
        assert_eq!(rc_enc, 0);
        assert!(obs.iter().all(|v| v.is_finite()), "obs must not contain NaN/Inf");
        assert!(obs.iter().any(|&v| v != 0.0), "obs should be non-trivial");
        assert!(mask.iter().all(|&v| v == 0.0 || v == 1.0));
        assert_eq!(mask[0], 1.0, "1m discard must be legal");
        assert_eq!(mask[42], 1.0, "kan decision bit must be legal");

        // 暗杠二次选牌模式（at_kan_select = 1）
        let mut kan_obs = vec![0.0_f32; EncoderConfig::OBS_FLAT_LEN];
        let mut kan_mask = vec![0.0_f32; EncoderConfig::ACTION_SPACE];
        let rc_kan = mjc_ios_encode_obs(ptr, 1, kan_obs.as_mut_ptr(), kan_mask.as_mut_ptr());
        assert_eq!(rc_kan, 0);
        assert_eq!(kan_mask[0], 1.0, "1m must be legal kan choice");
        assert_eq!(kan_mask[42], 0.0, "kan decide bit must be masked off during kan_select");

        mjc_ios_destroy(ptr);
        // 再次传入 NULL 不应 panic
        mjc_ios_destroy(std::ptr::null_mut());
    }

    #[test]
    fn test_c_abi_riichi_discard_mask_and_update_json() {
        let ptr = mjc_ios_create(0);
        assert!(!ptr.is_null());

        let start_c = CString::new(
            r#"{
                "type": "start_kyoku",
                "bakaze": "E",
                "dora_marker": "5m",
                "kyoku": 1,
                "honba": 0,
                "kyotaku": 0,
                "oya": 0,
                "scores": [25000, 25000, 25000, 25000],
                "tehais": [
                    ["1m","2m","3m","4p","5p","6p","7s","8s","9s","E","E","S","W"],
                    ["?","?","?","?","?","?","?","?","?","?","?","?","?"],
                    ["?","?","?","?","?","?","?","?","?","?","?","?","?"],
                    ["?","?","?","?","?","?","?","?","?","?","?","?","?"]
                ]
            }"#,
        )
        .unwrap();
        assert_eq!(mjc_ios_update(ptr, start_c.as_ptr()), 0);

        // 通过 mjc_ios_update_json 验证完整 JSON 摘要返回与内存释放
        let tsumo_c = CString::new(r#"{"type":"tsumo","actor":0,"pai":"E"}"#).unwrap();
        let json_ptr = mjc_ios_update_json(ptr, tsumo_c.as_ptr());
        assert!(!json_ptr.is_null());
        let json_str = unsafe { CStr::from_ptr(json_ptr) }.to_str().unwrap().to_owned();
        mjc_ios_free_string(json_ptr);

        let parsed: serde_json::Value = serde_json::from_str(&json_str).unwrap();
        assert_eq!(parsed["ok"], true);
        assert_eq!(parsed["can_act"], true);
        assert_eq!(parsed["can_riichi"], true);

        // 验证立直听牌掩码（S=28, W=29 合法；1m=0, E=27 非法）
        let mut riichi_mask = vec![0.0_f32; EncoderConfig::TILE_ACTION_COUNT];
        let rc_r = mjc_ios_riichi_discard_mask(ptr, riichi_mask.as_mut_ptr());
        assert_eq!(rc_r, 0);
        assert_eq!(riichi_mask[28], 1.0, "S(28) keeps tenpai");
        assert_eq!(riichi_mask[29], 1.0, "W(29) keeps tenpai");
        assert_eq!(riichi_mask[0], 0.0, "1m(0) breaks tenpai");
        assert_eq!(riichi_mask[27], 0.0, "E(27) breaks tenpai");

        // 确认原状态未被污染：普通掩码仍允许切 1m(0) 且立直位(37)合法
        let mut obs = vec![0.0_f32; EncoderConfig::OBS_FLAT_LEN];
        let mut normal_mask = vec![0.0_f32; EncoderConfig::ACTION_SPACE];
        assert_eq!(mjc_ios_encode_obs(ptr, 0, obs.as_mut_ptr(), normal_mask.as_mut_ptr()), 0);
        assert_eq!(normal_mask[0], 1.0);
        assert_eq!(normal_mask[37], 1.0);

        mjc_ios_destroy(ptr);
    }

    #[test]
    fn test_c_abi_null_and_invalid_inputs_safe() {
        let mut obs = vec![0.0_f32; EncoderConfig::OBS_FLAT_LEN];
        let mut mask = vec![0.0_f32; EncoderConfig::ACTION_SPACE];
        let mut mask37 = vec![0.0_f32; EncoderConfig::TILE_ACTION_COUNT];

        assert_eq!(mjc_ios_update(std::ptr::null_mut(), std::ptr::null()), -1);
        assert_eq!(
            mjc_ios_encode_obs(std::ptr::null_mut(), 0, obs.as_mut_ptr(), mask.as_mut_ptr()),
            -1
        );
        assert_eq!(mjc_ios_riichi_discard_mask(std::ptr::null_mut(), mask37.as_mut_ptr()), -1);

        let ptr = mjc_ios_create(1);
        assert!(!ptr.is_null());
        let bad_json = CString::new("{invalid json}").unwrap();
        assert_eq!(mjc_ios_update(ptr, bad_json.as_ptr()), -2);
        assert_eq!(mjc_ios_encode_obs(ptr, 0, std::ptr::null_mut(), mask.as_mut_ptr()), -1);
        assert_eq!(mjc_ios_encode_obs(ptr, 0, obs.as_mut_ptr(), std::ptr::null_mut()), -1);
        mjc_ios_destroy(ptr);
    }
}
