# MahjongCopilot Next · 麻将 AI 实战终端（ZC211 + AKASHA v3）

基于上游 [latorc/MahjongCopilot](https://github.com/latorc/MahjongCopilot) 深度重构与演进的全平台日麻 AI 辅助终端：集成 **ZC211 `M00` 3-Seed 旗舰底模**、**AKASHA v3 BeliefNet 51×34 实时读牌雷达**、**3 皮肤×深浅色极简专业桌面 UI**、**FluffyStuff 矢量日麻牌集**，以及 **Android 离线大包 APK / iOS 无签名自签 IPA** 移动端独立运行工程。

> 现支持雀魂四人麻将（完整读牌雷达 + 3-Seed 集成）与三人麻将（标准 Mortal 3P 模型）。更新明细请见 [CHANGELOG.md](CHANGELOG.md)。

---

## 核心特性

- **ZC211 `M00` 3-Seed 旗舰集成**：支持多模型等权 Q 值集成（`EnsembleMortalEngine`），在 40,000 局独立盲测卷（`KEY4_HOLDOUT_B`）上达到均顺 `2.48735`（`p = 0.0063`），雀魂实战与官方 MAKA Top-1 一致率 `86.6%` / 全场 `S` 级。
- **AKASHA v3 · BeliefNet 51×34 全事件实时读牌雷达**：
  - 纯旁路只读推理（`13.5 MB` 轻量模型，GPU `<1ms`），**0-bit 不干扰主出牌决策**；
  - 基于独立 `libriichi.state.PlayerState` 在 4P 全事件（含对手立直、摸切、副露回合）实时刷新三家听牌概率（含默听预警）、期望向听、Top-5 高危待牌与手牌联合放铳危险度。
- **专业极简桌面端 UI（Zero-Clutter）**：
  - **3 套皮肤**（`linear` 极简量化终端 / `wa` 和风职业解说台 / `native` 原生桌面工作站）× **深色 / 浅色 / 跟随系统**；
  - 离线内置开源 **FluffyStuff 矢量 SVG 日麻牌集**（含赤 5m/5p/5s 与象牙白立体牌身）；
  - 可关闭 **`?` 说明提示**（默认关闭）、状态指纹防闪屏、完整 4-Tab 25+ 设置项与 **PIN 码鉴权局域网手机副屏**。
- **雀魂局内悬浮层（Overlay）双模升级**：支持精简高危放铳牌警示（`⚠ 4s 20% · 1s 14%`）与「暗黑毛玻璃 / 跟随主控台深浅色」一键切换。
- **全平台覆盖**：
  - **桌面端**：Windows（CUDA/CPU）、macOS（Apple Silicon MPS/CPU）、Linux（CUDA/CPU）三端统一设备路由与原生桌面 App 窗口；
  - **Android 独立离线大包 APK（`arm64-v8a`, ~52 MB）**：内置雀魂 WebView + Rust `libmjc_encoder.so` + 双 FP16 ONNX 离线推理 + 悬浮小药丸与抽屉 + 原生 `MotionEvent` 全自动托管（零 Root、零无障碍权限）；
  - **iOS 无签名可自签 `.ipa` 工程**：支持 GitHub Actions `macos-latest` / `macos-15-intel` 自动编译无签名 `arm64` `.ipa`，适配 AltStore / SideStore / Sideloadly / TrollStore 自签安装。

---

## 快速开始（桌面端）

### 1. 环境准备（推荐 Python 3.11）
```bash
git clone https://github.com/tianshan233/MahjongCopilot.git
cd MahjongCopilot
python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
# source venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

### 2. 下载模型权重
前往 [Releases · v0.7.0-zc211-m00](https://github.com/tianshan233/MahjongCopilot/releases/tag/v0.7.0-zc211-m00) 下载并放入 `models/` 目录：

| 资产文件名 | 体积 | 用途 |
| :--- | :---: | :--- |
| `zc211_M00_3seed_king.pth` | ~125 MB | **桌面端推荐**：ZC211 3-Seed 旗舰集成底模（4P） |
| `zc211_bplus1_S3_single.pth` | ~125 MB | 桌面端单模备选（4P） |
| `akasha_v3_belief_net.pth` | ~13.5 MB | **桌面端读牌雷达**：AKASHA v3 51×34 旁路猜牌网（4P） |
| `MahjongCopilot-Next-android-arm64-offline.apk` | ~52.3 MB | **Android 真机安装包**：内置双 FP16 ONNX 离线大包，装完即用 |
| `akasha_v3_belief_net_fp16.onnx` & `zc211_bplus1_S3_fp16.onnx` | 6.4 + 21.0 MB | 移动端 Weight-only FP16（FP32 I/O）ONNX 推理模型 |

### 桌面模型与三麻安装

将权重放到 `models/`。四麻策略按 M00（`zc211_M00_3seed_king.pth`）、S3（`zc211_bplus1_S3_single.pth`）、`mortal.pth` 的顺序推荐，其后按文件名选择。已有可用的四麻配置优先。`akasha_v3_belief_net.pth` 用于旁路读牌雷达。三麻策略文件名应包含 `3p` 或 `sanma`，例如 `mortal_3p.pth`。

三麻还需要与操作系统、CPU 架构及 Python 小版本（3.10–3.12）匹配的原生扩展，放入 `libriichi3p/`。例如 Windows x64、Python 3.11 对应 `libriichi3p-3.11-x86_64-pc-windows-msvc.pyd`。ARM64 的架构段为 `aarch64`，macOS 和 Linux 的平台段分别为 `apple-darwin.so` 和 `unknown-linux-gnu.so`。请根据启动诊断中的文件名安装对应构建。

### 3. 启动软件
```bash
python main.py
# 若需回退经典 Tkinter 界面：
# python main.py --legacy-tk
```
- **局域网手机副屏**：在「设置 → 界面/网络」中开启「允许局域网手机副屏」并重启后，用手机浏览器访问 `http://<本机局域网IP>:18820`，输入桌面界面显示的 6 位一次性 PIN 码（有效期 5 分钟）即可安全连接。

---

## 移动端使用说明

- **Android（直接安装）**：从 [Releases](https://github.com/tianshan233/MahjongCopilot/releases/tag/v0.7.0-zc211-m00) 下载 `MahjongCopilot-Next-android-arm64-offline.apk` 直接安装。进入雀魂后，点击屏幕侧边半透明悬浮小药丸即可展开完整战情与读牌雷达抽屉（详细说明见 [mobile/android/README.md](mobile/android/README.md)）。
- **iOS（自签安装）**：通过仓库 Actions 的 `Build iOS Unsigned IPA (arm64)` 产物下载 `MahjongCopilot-Next-ios-arm64-unsigned.ipa`，使用 AltStore / SideStore / Sideloadly / TrollStore 自签安装（详细步骤见 [mobile/ios/README.md](mobile/ios/README.md)）。

---

## 项目目录结构

```text
MahjongCopilot/
├── bot/                  # AI 引擎（MortalEngine / EnsembleMortalEngine / BeliefNetSidecar）
├── common/               # 跨平台配置、工具与多语言（Win/macOS/Linux 启动兼容）
├── docs/                 # 跨端唯一事实契约（API_AND_ONNX_CONTRACT.md）
├── game/                 # 雀魂协议状态机（PlayerState 旁路读牌）、Playwright 浏览器与双模悬浮层
├── gui/                  # 现代 Web 桌面 UI（3皮肤×深浅色 + FluffyStuff SVG 牌集 + bridge.js + PIN 副屏）
├── mobile/
│   ├── android/          # Android 离线大包工程（Rust JNI libmjc_encoder.so + protobuf-javalite + ORT Mobile）
│   └── ios/              # iOS 无签名自签工程（Rust C-ABI 静态库 + Swift WKWebView + XcodeGen）
├── tools/                # 移动端 Weight-only FP16 ONNX 导出与 CPU ORT 对拍脚本
├── tests/                # 自动化回归套件（Python 契约与安全回归测试 + 跨平台 Linux CI conftest）
└── .github/workflows/    # Ubuntu CI 校验、Android APK 与 iOS 无签名 IPA 自动构建流
```

---

## 鸣谢 / Credits

- 上游项目：[latorc/MahjongCopilot](https://github.com/latorc/MahjongCopilot)
- 模型与协议：[Equim-chan/Mortal](https://github.com/Equim-chan/Mortal) · [shinkuan/Akagi](https://github.com/shinkuan/Akagi) · [MahjongRepository/mahjong_soul_api](https://github.com/MahjongRepository/mahjong_soul_api) · [MJAI](https://mjai.app)
- 矢量日麻牌面：[FluffyStuff/riichi-mahjong-tiles](https://github.com/FluffyStuff/riichi-mahjong-tiles)（见 `gui/web/tiles/LICENSE`）

## 许可 / License

本项目沿用 **GNU GPL v3** 许可协议（详见 [LICENSE](LICENSE)）；内置裁剪版 `libriichi` 遵循原仓库 `AGPL-3.0-or-later` 协议（详见 `mobile/android/rust-encoder/vendor/libriichi/LICENSE`）。
