# MahjongCopilot Next · 跨端 API、ONNX 与工程契约（冻结版 v1）

本文档为 `/swarm` 多智能体并行施工的**唯一事实来源（Single Source of Truth）**。所有后端、前端、移动端与审计测试必须严格遵循本契约，**禁止擅自改动字段名、张量名或越界编辑其他成员负责的文件**。

---

## 1. 文件所有权互斥表（严格零碰撞）

| 成员 | 独占写入路径 | 禁止触碰 |
| :--- | :--- | :--- |
| **`belief-eng`** | `common/utils.py`, `common/settings.py`, `bot/local/belief_engine.py`, `bot/local/engine.py`, `bot/local/bot_local.py`, `game/game_state.py`, `bot_manager.py`, `tools/export_mobile_onnx.py`, `requirements-ci.txt`, `tests/test_belief_radar.py` | `gui/*`, `game/browser.py`, `mobile/*`, `.github/*` |
| **`pro-ui`** | `gui/web_ui.py`, `gui/web/index.html`, `gui/web/bridge.js`, `gui/web/manifest.json`, `gui/web/tiles/*`, `game/browser.py`, `tests/test_modern_ui_and_enhancements.py` | `bot/*`, `game/game_state.py`, `bot_manager.py`, `common/*`, `mobile/*`, `.github/*` |
| **`mobile-eng`** | `mobile/android/**`, `.github/workflows/build-mobile.yml` | `bot/*`, `gui/*`, `game/*`, `common/*`, `tests/*` |
| **`auditor`** | 只读审计 + 运行 `pytest` / `cargo test`（不改业务代码，发现问题发帖打回对应成员修复） | 禁止修改 `C:\deepseek\tianshan\MahjongCopilot` 或执行 `git push` |

---

## 2. Settings 新增配置项（`common/settings.py`）

| 键名 | 类型 | 默认值 | 白名单 / 校验 | 说明 |
| :--- | :---: | :---: | :--- | :--- |
| `enable_belief_radar` | `bool` | `True` | `valid_bool` | 是否开启 4P 旁路 BeliefNet 读牌雷达 |
| `enable_belief_overlay` | `bool` | `True` | `valid_bool` | 是否在雀魂局内悬浮层同步显示高危牌警示 |
| `overlay_follow_theme` | `bool` | `False` | `valid_bool` | `False`=半透明暗黑毛玻璃+皮肤强调色；`True`=跟随主控台深浅色 |
| `ui_theme` | `str` | `"linear"` | `{"linear", "wa", "native"}` | 三套专业视觉皮肤 |
| `ui_color_mode` | `str` | `"dark"` | `{"dark", "light", "auto"}` | 深色 / 浅色 / 跟随系统 |
| `ui_show_tooltips` | `bool` | `False` | `valid_bool` | 可关闭的说明提示开关（默认关闭，极简无废话） |
| `enable_lan_companion` | `bool` | `False` | `valid_bool` | 默认 `False` 仅绑 `127.0.0.1`；`True` 绑定 `0.0.0.0` 并启用 6 位 PIN/Token 鉴权 |

---

## 3. `/api/state` 扩展 JSON Schema（`gui/web_ui.py` & `gui/web/index.html` & `bridge.js`）

### 3.1 `belief` 字段（未开局 / 3P / 关闭 / 缺失权重时为 `null`）
```json
{
  "enabled": true,
  "mode": "4P",
  "infer_ms": 0.72,
  "opponents": [
    {
      "rel_seat": 1,
      "label": "下家",
      "riichi": true,
      "tenpai_prob": 0.994,
      "expected_shanten": 0.02,
      "furiten_prob": 0.03,
      "top_waits": [
        {"tile": "4s", "prob": 0.198},
        {"tile": "1s", "prob": 0.142}
      ]
    }
  ],
  "joint_risk_34": [0.001, "... 共34个float，按 MJAI_TILES_34 顺序"],
  "hand_risks": {
    "4s": 0.198,
    "5sr": 0.142
  },
  "danger_tiles": [
    {"tile": "4s", "prob": 0.198},
    {"tile": "1s", "prob": 0.142}
  ]
}
```
- **数学定义**：
  - `tenpai_prob = shanten_prob[..., 0]`（严格对齐 `belief_codec.py`）；
  - `expected_shanten = sum(k * shanten_prob[..., k] for k in range(7))`（范围 `0.0 ~ 6.0`）；
  - 单家有效放铳概率：`eff_wait[o, t] = waits_prob[o, t] * (1.0 if riichi[o] else tenpai_prob[o])`（避免早巡未听牌低概率叠加噪音）；
  - 三家联合放铳风险：`joint_risk_34[t] = 1.0 - prod_{o=0..2}(1.0 - eff_wait[o, t])`；
  - `danger_tiles`：当前手牌（或全场）中 `joint_risk >= 0.08` 的前 3 张牌（按降序）；赤宝 `5mr/5pr/5sr` 归一化映射到 `5m/5p/5s`；
  - `opponents` 固定长度 3，顺序为 `rel_seat = 1`（下家）、`2`（对家）、`3`（上家）。

### 3.2 `meta.platform` 字段
```json
{
  "os": "win32",
  "device": "cuda",
  "lan_enabled": false,
  "lan_pin": null,
  "capabilities": {
    "browser_control": true,
    "overlay": true,
    "proxinject": true,
    "belief_radar": true
  }
}
```
- 当 `enable_lan_companion = True` 时：
  - 服务器启动时生成 6 位数字 PIN（`lan_pin` 仅向本机 `127.0.0.1` 请求返回以便主人查看，非本机请求隐藏为 `null`）；
  - 远端设备访问 `/api/auth` (`POST {"pin": "123456"}`) 换取随机 `token`，后续所有 `/api/state` 与 `/api/action` 通过请求头 `X-MJC-Token: <token>` 鉴权，严禁无 Token 跨域操作。

### 3.3 `/api/action` 新增白名单动作
- `set_theme`: `{"value": "linear" | "wa" | "native"}`
- `set_color_mode`: `{"value": "dark" | "light" | "auto"}`
- `toggle_tooltips`: `{"value": true | false}`
- `toggle_belief_radar`: `{"value": true | false}`
- `toggle_belief_overlay`: `{"value": true | false}`
- `toggle_overlay_follow_theme`: `{"value": true | false}`
- `toggle_lan_companion`: `{"value": true | false}`

---

## 4. ONNX 导出与端侧推理契约（`tools/export_mobile_onnx.py` & `mobile/android/`）

**通用铁律**：保留 **FP32 输入输出**（全平台 CPU/XNNPACK 100% 零算子缺失），内部权重采用 Weight-only FP16（Initializer 存 `float16` + `Cast -> float32` 计算）压缩体积至一半；DQN 非法掩码用 `-1e4` 替代 `-inf` 防溢出。

### 4.1 `akasha_v3_belief_net_fp16.onnx`（~6.8 MB）
- **Input**：
  - `obs`: `float32`, shape `[batch, 1012, 34]`
- **Outputs**：
  - `shanten_prob`: `float32`, shape `[batch, 3, 7]`（Softmax 概率，第 0 类为听牌概率）
  - `waits_prob`: `float32`, shape `[batch, 3, 34]`（Sigmoid 概率）
  - `furiten_prob`: `float32`, shape `[batch, 3]`（Sigmoid 概率）

### 4.2 `zc211_bplus1_S3_fp16.onnx`（~62 MB）
- **Inputs**：
  - `obs`: `float32`, shape `[batch, 1012, 34]`
  - `mask`: `float32`, shape `[batch, 46]`（`1.0` 合法，`0.0` 非法）
- **Outputs**：
  - `q_values`: `float32`, shape `[batch, 46]`（非法动作已掩码为 `-1e4`）

---

## 5. Android `window.AndroidBridge` 与 `gui/web/bridge.js` 契约

- `bridge.js` 探测顺序：
  1. 若存在 `window.AndroidBridge`：走原生桥接 `AndroidBridge.getStateJson()` / `AndroidBridge.postAction(action, payloadJson)`；
  2. 否则走 HTTP `fetch(API_BASE + '/api/...')`，自动附带 `localStorage` 中保存的 `X-MJC-Token`（若启用了局域网副屏 PIN 鉴权）。
- 长期演进要求：所有新增/修改文件必须**拒绝魔数硬编码（集中配置/注册表/CSS Tokens）**并附带**清晰简体中文模块与扩展点注释**。
