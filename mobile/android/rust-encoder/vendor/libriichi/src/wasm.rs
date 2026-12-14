//! WASM bindings for libriichi
//!
//! This module provides wasm-bindgen bindings for processing mahjong logs in the browser.

use crate::dataset::{Gameplay, GameplayLoader};
use wasm_bindgen::prelude::*;

/// Processed game data structure for WASM
#[wasm_bindgen]
pub struct ProcessedGame {
    // Flattened obs data (N * 1012 * 34)
    obs: Vec<u8>,          // uint8 quantized f32 data
    
    // Flattened mask data (N * 46)
    masks: Vec<u8>,        // bool stored as u8
    
    // Action sequence
    actions: Vec<i64>,     // action per step
    
    // Steps to done
    steps_to_done: Vec<i64>,
    
    // MHJR v2 GRP 数据（服务器侧推理用，worker 不做 torch 推理）
    // grp_feature: N_kyoku × 7 f64（grand_kyoku, honba, kyotaku, score×4/10000）
    grp_feature: Vec<f64>,
    // rank_by_player: [u8; 4]（终局名次）
    rank_by_player: Vec<u8>,
    // final_scores: [i32; 4]（终局分数）
    final_scores: Vec<i32>,
    // at_kyoku: 每个 move 所属局索引（长度=N，值域 [0, n_kyoku)）
    at_kyoku: Vec<u8>,
    // n_kyoku: 局数
    n_kyoku: u32,
    
    // Obs shape [N, 1012, 34]
    shape: Vec<usize>,
    
    // Player ID
    player_id: u8,
    
    // Player name
    player_name: String,
}

#[wasm_bindgen]
impl ProcessedGame {
    /// Get obs data as Uint8Array
    #[wasm_bindgen(getter)]
    pub fn obs(&self) -> Vec<u8> {
        self.obs.clone()
    }
    
    /// Get masks data as Uint8Array
    #[wasm_bindgen(getter)]
    pub fn masks(&self) -> Vec<u8> {
        self.masks.clone()
    }
    
    /// Get actions as Vec<i64>
    #[wasm_bindgen(getter)]
    pub fn actions(&self) -> Vec<i64> {
        self.actions.clone()
    }
    
    /// Get steps_to_done as Vec<i64>
    #[wasm_bindgen(getter)]
    pub fn steps_to_done(&self) -> Vec<i64> {
        self.steps_to_done.clone()
    }
    
    /// Get GRP feature data as Vec<f64> (N_kyoku × 7, row-major)
    #[wasm_bindgen(getter)]
    pub fn grp_feature(&self) -> Vec<f64> {
        self.grp_feature.clone()
    }

    /// Get rank_by_player as Vec<u8> (4 bytes: rank per player)
    #[wasm_bindgen(getter)]
    pub fn rank_by_player(&self) -> Vec<u8> {
        self.rank_by_player.clone()
    }

    /// Get final_scores as Vec<i32> (4 ints)
    #[wasm_bindgen(getter)]
    pub fn final_scores(&self) -> Vec<i32> {
        self.final_scores.clone()
    }

    /// Get at_kyoku as Vec<u8> (per-move kyoku index, length=N)
    #[wasm_bindgen(getter)]
    pub fn at_kyoku(&self) -> Vec<u8> {
        self.at_kyoku.clone()
    }

    /// Get n_kyoku (number of kyoku)
    #[wasm_bindgen(getter)]
    pub fn n_kyoku(&self) -> u32 {
        self.n_kyoku
    }
    
    /// Get shape as Vec<usize>
    #[wasm_bindgen(getter)]
    pub fn shape(&self) -> Vec<usize> {
        self.shape.clone()
    }
    
    /// Get player ID
    #[wasm_bindgen(getter)]
    pub fn player_id(&self) -> u8 {
        self.player_id
    }
    
    /// Get player name
    #[wasm_bindgen(getter)]
    pub fn player_name(&self) -> String {
        self.player_name.clone()
    }
}

/// Process a .mjson.gz file and return processed game data
///
/// # Arguments
/// * `input` - .mjson.gz file bytes
/// * `version` - obs encoding version (recommended: 4, obs_shape=(1012,34))
/// * `oracle` - whether to include oracle obs (recommended: false)
/// * `augmented` - whether to enable data augmentation (recommended: false)
///
/// # Returns
/// ProcessedGame struct containing all processed data
#[wasm_bindgen]
pub fn process_mjson_gz(
    input: &[u8],
    version: u32,
    oracle: bool,
    augmented: bool,
) -> Result<ProcessedGame, JsError> {
    // Decompress gzip
    let gz = flate2::read::GzDecoder::new(input);
    let raw_log = std::io::read_to_string(gz)
        .map_err(|e| JsError::new(&format!("Failed to decompress gzip: {}", e)))?;
    
    // Parse JSON Lines log (one JSON object per line)
    let events: Vec<crate::mjai::Event> = raw_log
        .lines()
        .map(serde_json::from_str)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| JsError::new(&format!("Failed to parse JSON log: {}", e)))?;
    
    // Create GameplayLoader using the WASM constructor
    let loader = GameplayLoader::new_for_wasm(
        version,
        oracle,
        None, // player_names
        None, // excludes
        false, // trust_seed
        true,  // always_include_kan_select
        augmented,
    );
    
    // Process events using single-threaded version for WASM
    let gameplays = loader.load_events_single_threaded(&events)
        .map_err(|e| JsError::new(&format!("Failed to process events: {}", e)))?;
    
    // Take the first gameplay (single player processing)
    let gameplay = gameplays.into_iter().next()
        .ok_or_else(|| JsError::new("No gameplay data found"))?;
    
    // Extract data directly from fields
    let obs = gameplay.obs;
    let actions = gameplay.actions;
    let masks = gameplay.masks;
    let at_kyoku = gameplay.at_kyoku;
    let dones = gameplay.dones;
    let player_id = gameplay.player_id;
    let player_name = gameplay.player_name.clone();

    // v2: 提取 GRP 数据（服务器侧推理用，worker 不做 torch 推理）
    let grp = gameplay.grp;
    let grp_feature_arr = grp.feature; // Array2<f64>, shape (N_kyoku, 7)
    let n_kyoku = grp_feature_arr.dim().0 as u32;
    let mut grp_feature_flat = Vec::with_capacity(grp_feature_arr.len());
    for &v in grp_feature_arr.iter() {
        grp_feature_flat.push(v);
    }
    let rank_by_player: Vec<u8> = grp.rank_by_player.to_vec();
    let final_scores: Vec<i32> = grp.final_scores.to_vec();
    
    // Compute steps_to_done
    let game_size = obs.len();
    let mut steps_to_done = vec![0i64; game_size];
    for i in (0..game_size).rev() {
        if !dones[i] && i + 1 < game_size {
            steps_to_done[i] = steps_to_done[i + 1] + 1;
        }
    }
    
    // Flatten obs data (quantize f32 to uint8)
    let obs_shape = obs.first().map(|a| a.shape()).unwrap_or(&[0, 0]);
    let n_steps = obs.len();
    let rows = obs_shape[0];
    let cols = obs_shape[1];
    let mut obs_flat = Vec::with_capacity(n_steps * rows * cols);
    for obs_matrix in &obs {
        for &val in obs_matrix.iter() {
            // Quantize f32 [0,1] to uint8 [0,255]
            let quantized = (val * 255.0).clamp(0.0, 255.0) as u8;
            obs_flat.push(quantized);
        }
    }
    
    // Flatten masks data (convert bool to u8)
    let mask_len = masks.first().map(|a| a.len()).unwrap_or(0);
    let mut masks_flat = Vec::with_capacity(n_steps * mask_len);
    for mask_array in &masks {
        for &val in mask_array.iter() {
            masks_flat.push(val as u8);
        }
    }
    
    // Convert actions to i64
    let actions_i64: Vec<i64> = actions.into_iter().collect();
    
    // Create ProcessedGame（v2：GRP 原始数据由服务器侧推理）
    Ok(ProcessedGame {
        obs: obs_flat,
        masks: masks_flat,
        actions: actions_i64,
        steps_to_done,
        grp_feature: grp_feature_flat,
        rank_by_player,
        final_scores,
        at_kyoku,
        n_kyoku,
        shape: vec![n_steps, rows, cols],
        player_id,
        player_name,
    })
}

/// Initialize the WASM module
#[wasm_bindgen(start)]
pub fn init() {
    // Initialize logging for WASM
    #[cfg(feature = "console_error_panic_hook")]
    console_error_panic_hook::set_once();
}