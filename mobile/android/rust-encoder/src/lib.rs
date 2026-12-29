//! MahjongCopilot Android 端侧观测编码器（Rust JNI）
//!
//! 本模块直接封装自包含 `vendor/libriichi` 中的 `PlayerState`，为 Android 端侧
//! ONNX Runtime 推理提供与 PC 端 100% 数值一致的 v4 特征张量与合法动作掩码：
//! - `obs`: `float32[1012 * 34]`（行主序展平，对应 `[1, 1012, 34]`）
//! - `mask`: `float32[46]`（`1.0` 合法，`0.0` 非法，对应 `[1, 46]`）
//!
//! 扩展点：若未来模型升级观测版本，只需调整集中常量 `EncoderConfig::OBS_VERSION` 与对应形状。

use jni::JNIEnv;
use jni::objects::{JClass, JString};
use jni::sys::{jboolean, jfloat, jfloatArray, jint, jlong, jstring};
use riichi::mjai::Event;
use riichi::state::{ActionCandidate, PlayerState};
use serde::Serialize;
use std::sync::{Mutex, Once};

/// 编码器集中配置表（严格对齐 `docs/API_AND_ONNX_CONTRACT.md` 第 4 节）
pub struct EncoderConfig;

impl EncoderConfig {
    /// Mortal / ZC211 v4 观测版本
    pub const OBS_VERSION: u32 = 4;
    /// 观测特征通道数
    pub const OBS_CHANNELS: usize = 1012;
    /// 34 种麻将牌面
    pub const OBS_TILES: usize = 34;
    /// 展平后观测总长度（1012 * 34 = 34408）
    pub const OBS_FLAT_LEN: usize = Self::OBS_CHANNELS * Self::OBS_TILES;
    /// 动作空间维度（37 切牌/选杠 + 1 立直 + 3 吃 + 1 碰 + 1 杠 + 1 和 + 1 流局 + 1 跳过 = 46）
    pub const ACTION_SPACE: usize = 46;
    /// 切牌动作维度（34 种牌 + 3 种赤宝 = 37）
    pub const TILE_ACTION_COUNT: usize = 37;
    /// 合法座次范围 `[0, 4)`
    pub const NUM_SEATS: u8 = 4;
}

static INIT_TABLES: Once = Once::new();

/// 确保向听/和牌查表只初始化一次
fn ensure_riichi_tables() {
    INIT_TABLES.call_once(|| {
        riichi::algo::shanten::ensure_init();
        riichi::algo::agari::ensure_init();
    });
}

/// 每次 `update` 后返回给 Kotlin 层的轻量状态摘要（JSON 序列化）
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

/// 线程安全的端侧编码会话，持有 `PlayerState` 与最近一次合法掩码缓存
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

    /// 编码观测张量 `obs`（行主序 `float32[1012 * 34]`）
    pub fn encode_obs_flat(&self, at_kan_select: bool) -> Result<Vec<f32>, String> {
        let guard = self
            .inner
            .lock()
            .map_err(|_| "encoder mutex poisoned".to_string())?;
        let (obs, _mask) = guard.encode_obs(EncoderConfig::OBS_VERSION, at_kan_select);
        let (vec, offset) = obs.into_raw_vec_and_offset();
        if offset != Some(0) || vec.len() != EncoderConfig::OBS_FLAT_LEN {
            return Err(format!(
                "unexpected obs layout: len={}, offset={:?}",
                vec.len(),
                offset
            ));
        }
        Ok(vec)
    }

    /// 编码合法动作掩码 `mask`（`float32[46]`，`1.0` 合法，`0.0` 非法）
    pub fn encode_legal_mask(&self, at_kan_select: bool) -> Result<Vec<f32>, String> {
        let guard = self
            .inner
            .lock()
            .map_err(|_| "encoder mutex poisoned".to_string())?;
        let (_obs, mask) = guard.encode_obs(EncoderConfig::OBS_VERSION, at_kan_select);
        let out: Vec<f32> = mask
            .iter()
            .map(|&legal| if legal { 1.0_f32 } else { 0.0_f32 })
            .collect();
        if out.len() != EncoderConfig::ACTION_SPACE {
            return Err(format!("unexpected mask len: {}", out.len()));
        }
        Ok(out)
    }

    /// 模拟立直宣言后的合法切牌掩码（长度 37，`1.0` 合法听牌切牌，`0.0` 非法）
    ///
    /// 在克隆的 `PlayerState` 上喂入 `reach` 事件再取 `encode_obs(4, false)` 前 37 位，
    /// 绝不污染当前会话的真实 `PlayerState`。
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

/// 将原始句柄安全转换为不可变引用
unsafe fn session_from_handle<'a>(handle: jlong) -> Option<&'a EncoderSession> {
    if handle == 0 {
        None
    } else {
        // SAFETY: 句柄由 `nativeCreate` 通过 `Box::into_raw` 创建，直到 `nativeDestroy` 前有效
        Some(unsafe { &*(handle as *const EncoderSession) })
    }
}

/// 工具：将 `Vec<f32>` 拷贝为 JNI `jfloatArray`
fn vec_to_jfloat_array(env: &mut JNIEnv, data: &[f32]) -> jfloatArray {
    let arr = match env.new_float_array(data.len() as i32) {
        Ok(a) => a,
        Err(_) => return std::ptr::null_mut(),
    };
    if env
        .set_float_array_region(&arr, 0, data as &[jfloat])
        .is_err()
    {
        return std::ptr::null_mut();
    }
    arr.into_raw()
}

// ============================================================================
// JNI 导出接口（绑定至 Kotlin 类 `com.mahjongcopilot.mobile.NativeEncoder`）
// ============================================================================

/// 创建编码器实例，返回原生指针句柄（失败返回 0）
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeCreate(
    _env: JNIEnv,
    _class: JClass,
    seat: jint,
) -> jlong {
    if !(0..EncoderConfig::NUM_SEATS as i32).contains(&seat) {
        return 0;
    }
    match EncoderSession::new(seat as u8) {
        Ok(session) => Box::into_raw(Box::new(session)) as jlong,
        Err(_) => 0,
    }
}

/// 喂入一条 MJAI JSON 事件，返回 `UpdateSummary` JSON 字符串
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeUpdate(
    mut env: JNIEnv,
    _class: JClass,
    handle: jlong,
    mjai_json: JString,
) -> jstring {
    let summary = match unsafe { session_from_handle(handle) } {
        None => UpdateSummary::err("null encoder handle"),
        Some(session) => match env.get_string(&mjai_json) {
            Ok(jstr) => session.update_json(jstr.to_str().unwrap_or("")),
            Err(e) => UpdateSummary::err(format!("jni get_string failed: {e}")),
        },
    };
    let json_text = serde_json::to_string(&summary)
        .unwrap_or_else(|_| r#"{"ok":false,"error":"serialize failed"}"#.to_string());
    match env.new_string(json_text) {
        Ok(s) => s.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 编码 v4 观测特征，返回长度 `1012 * 34` 的 `FloatArray`
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeEncodeObs(
    mut env: JNIEnv,
    _class: JClass,
    handle: jlong,
    at_kan_select: jboolean,
) -> jfloatArray {
    let Some(session) = (unsafe { session_from_handle(handle) }) else {
        return std::ptr::null_mut();
    };
    match session.encode_obs_flat(at_kan_select != 0) {
        Ok(vec) => vec_to_jfloat_array(&mut env, &vec),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 获取常规状态下的 46 维合法动作掩码（`1.0` 合法，`0.0` 非法）
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeLegalMask(
    mut env: JNIEnv,
    _class: JClass,
    handle: jlong,
) -> jfloatArray {
    let Some(session) = (unsafe { session_from_handle(handle) }) else {
        return std::ptr::null_mut();
    };
    match session.encode_legal_mask(false) {
        Ok(vec) => vec_to_jfloat_array(&mut env, &vec),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 获取指定 `atKanSelect` 状态的 46 维合法动作掩码（暗杠/加杠二次推理专用）
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeLegalMaskWithKanSelect(
    mut env: JNIEnv,
    _class: JClass,
    handle: jlong,
    at_kan_select: jboolean,
) -> jfloatArray {
    let Some(session) = (unsafe { session_from_handle(handle) }) else {
        return std::ptr::null_mut();
    };
    match session.encode_legal_mask(at_kan_select != 0) {
        Ok(vec) => vec_to_jfloat_array(&mut env, &vec),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 获取立直宣言后的 37 维合法听牌切牌掩码（克隆状态推演，不污染原会话）
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeRiichiDiscardMask(
    mut env: JNIEnv,
    _class: JClass,
    handle: jlong,
) -> jfloatArray {
    let Some(session) = (unsafe { session_from_handle(handle) }) else {
        return std::ptr::null_mut();
    };
    match session.encode_riichi_discard_mask() {
        Ok(vec) => vec_to_jfloat_array(&mut env, &vec),
        Err(_) => std::ptr::null_mut(),
    }
}

/// 销毁原生编码器句柄，释放内存
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_mahjongcopilot_mobile_NativeEncoder_nativeDestroy(
    _env: JNIEnv,
    _class: JClass,
    handle: jlong,
) {
    if handle != 0 {
        // SAFETY: 句柄由 `nativeCreate` 通过 `Box::into_raw` 创建，调用方保证只释放一次
        unsafe {
            drop(Box::from_raw(handle as *mut EncoderSession));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
    fn test_obs_shape_and_legal_mask_on_tsumo() {
        let session = EncoderSession::new(0).expect("create seat 0 session");

        let start = session.update_json(sample_start_kyoku());
        assert!(start.ok, "start_kyoku should succeed: {:?}", start.error);

        // 摸进第四张 1m，同时触发可切牌与可暗杠
        let tsumo = session.update_json(r#"{"type":"tsumo","actor":0,"pai":"1m"}"#);
        assert!(tsumo.ok, "tsumo should succeed: {:?}", tsumo.error);
        assert!(tsumo.can_act);
        assert!(tsumo.can_discard);
        assert!(tsumo.can_ankan, "four 1m in hand should allow ankan");

        let obs = session.encode_obs_flat(false).expect("encode_obs");
        assert_eq!(obs.len(), EncoderConfig::OBS_FLAT_LEN);
        assert!(obs.iter().all(|v| v.is_finite()), "obs must not contain NaN/Inf");
        assert!(obs.iter().any(|&v| v != 0.0), "obs should be non-trivial");

        let mask = session.encode_legal_mask(false).expect("legal_mask");
        assert_eq!(mask.len(), EncoderConfig::ACTION_SPACE);
        assert!(mask.iter().all(|&v| v == 0.0 || v == 1.0));
        // 索引 0 (1m) 可切，索引 42 (kan decide) 可杠
        assert_eq!(mask[0], 1.0, "1m discard should be legal");
        assert_eq!(mask[42], 1.0, "kan decision should be legal");

        // 二次暗杠选牌编码（at_kan_select = true）
        let kan_obs = session.encode_obs_flat(true).expect("encode_obs kan_select");
        assert_eq!(kan_obs.len(), EncoderConfig::OBS_FLAT_LEN);
        let kan_mask = session.encode_legal_mask(true).expect("legal_mask kan_select");
        assert_eq!(kan_mask.len(), EncoderConfig::ACTION_SPACE);
        assert_eq!(kan_mask[0], 1.0, "1m should be legal kan choice");
        assert_eq!(kan_mask[42], 0.0, "kan decide bit should be masked off in kan_select");
    }

    #[test]
    fn test_invalid_inputs_do_not_panic() {
        assert!(EncoderSession::new(4).is_err());
        let session = EncoderSession::new(1).expect("create seat 1 session");
        let bad = session.update_json("{not valid json}");
        assert!(!bad.ok);
        assert!(bad.error.is_some());
    }

    #[test]
    fn test_riichi_discard_mask_filters_non_tenpai_discards() {
        let session = EncoderSession::new(0).expect("create seat 0 session");
        let start = session.update_json(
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
        );
        assert!(start.ok, "start_kyoku should succeed: {:?}", start.error);

        // 摸进 E，形成 123m 456p 789s EEE + S/W，切 S(28) 或 W(29) 听单骑，切 1m(0)/E(27) 不听牌
        let tsumo = session.update_json(r#"{"type":"tsumo","actor":0,"pai":"E"}"#);
        assert!(tsumo.ok, "tsumo should succeed: {:?}", tsumo.error);
        assert!(tsumo.can_riichi, "tenpai hand should allow riichi");

        let riichi_mask = session
            .encode_riichi_discard_mask()
            .expect("riichi discard mask");
        assert_eq!(riichi_mask.len(), EncoderConfig::TILE_ACTION_COUNT);
        assert_eq!(riichi_mask[28], 1.0, "S(28) keeps tenpai and must be legal");
        assert_eq!(riichi_mask[29], 1.0, "W(29) keeps tenpai and must be legal");
        assert_eq!(riichi_mask[0], 0.0, "1m(0) breaks tenpai and must be masked off");
        assert_eq!(riichi_mask[27], 0.0, "E(27) breaks tenpai and must be masked off");

        // 校验原状态未被污染：普通掩码仍允许切 1m(0) 且立直按钮(37)依然合法
        let normal_mask = session.encode_legal_mask(false).expect("normal mask");
        assert_eq!(normal_mask[0], 1.0, "original state must still allow normal 1m discard");
        assert_eq!(normal_mask[37], 1.0, "original state must remain pre-riichi");
    }
}
