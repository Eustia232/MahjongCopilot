# Changelog · MahjongCopilot Next

本文档记录 `tianshan233/MahjongCopilot`（MahjongCopilot Next）基于上游 `latorc/MahjongCopilot` 的全部核心功能演进、模型升级、多端适配与红队审计修复。

---

## v0.7.0-zc211-m00（2026-12-14 · 全平台专业重塑 & AKASHA v3 雷达 & 离线移动端）

### ✨ 核心新特性
- **AKASHA v3 · BeliefNet 51×34 全事件实时读牌雷达（纯旁路零干扰）**
  - 新增轻量 `13.5 MB` 读牌旁路网络 `akasha_v3_belief_net.pth`（5 头物理结构化解码：暗手牌温度计 / 赤宝 / 向听 0..6 / 34 维听牌概率 / 振听），通过独立 `libriichi.state.PlayerState` 在 4P 全事件（含对手立直、摸切、副露等非自身操作回合）毫秒级刷新，3P 模式自动禁用，对主决策引擎 **0-bit 零干扰**。
  - 实时计算三家（下家/对家/上家）听牌概率（含默听预警）、期望向听、Top-5 高危待牌，以及当前手牌联合放铳危险度（支持赤 5m/5p/5s 归一化映射）。
- **专业桌面软件级 UI 重塑（Zero-Clutter 去文案化）**
  - 内置 **3 套专业视觉皮肤**（`linear` 极简量化终端 / `wa` 和风职业解说台 / `native` 原生桌面工作站）× **深色 / 浅色 / 跟随系统** 三态模式实时切换。
  - 离线内置开源 **FluffyStuff `riichi-mahjong-tiles`** 正宗日麻矢量 SVG 牌集（40+ 张牌含赤宝与牌背），统一包裹象牙白立体牌身容器，杜绝深色模式线条隐形；前端状态指纹局部更新 + 静态强缓存，彻底消除 250ms 闪屏。
  - 砍掉冗余说明文本，新增可关闭的 **`?` 说明提示开关**（默认关闭）。
  - 完整保留 4-Tab 全部 25+ 设置项，并新增 **局域网响应式手机副屏**（默认仅绑 `127.0.0.1`，手动开启后绑 `0.0.0.0` 并强制 **6 位一次性 PIN 码 + `X-MJC-Token` 鉴权**）。
- **雀魂局内悬浮层（Overlay）双模升级**
  - 局内自愈式圆角悬浮卡新增精简高危放铳警示行（如 `⚠ 4s 20% · 1s 14%`），并同步动态扩展画布高度与 `clearRect` 清除区域杜绝残影。
  - 支持 `overlay_follow_theme` 双模切换（默认高对比半透明暗黑毛玻璃 + 随皮肤换强调色 / 可切换跟随主控台深浅色）。
- **ZC211 `M00` 3-Seed 旗舰底模与反检测加固**
  - 内置 `EnsembleMortalEngine` 支持加载 `zc211_M00_3seed_king.pth`（3 颗独立种子等权 Q 值集成，KEY4 40k 终极盲测均顺 `2.48735, p=0.0063`）与轻量单模 `zc211_bplus1_S3_single.pth`。
  - Playwright 浏览器支持 `ignore_https_errors=True`（免系统根证书报错）、反自动化特征参数与 MITM 阿里云 SLS 遥测静默拦截落盘，自动归档 MAKA 分析报告与牌谱。

### 📱 跨平台桌面 & 移动端独立端基建
- **Windows / macOS (Apple Silicon MPS) / Linux 三端兼容**
  - 修复 `common/utils.py` 中 `sub_run_args()` 与 `is_certificate_installed()` 在 macOS / Linux 下启动即崩的 `AttributeError` / `TypeError`。
  - 统一推理设备路由 `select_inference_device()`（`MJC_DEVICE -> cuda -> mps -> cpu`），并为 `torch.autocast` 补齐 `enable_amp` 守卫。
  - 三端桌面无地址栏 App 窗口浏览器探测与日志目录打开全适配。
- **移动端 Weight-only FP16 ONNX 导出与 CPU ORT 校验**
  - 新增 `tools/export_mobile_onnx.py`，严格保留 FP32 输入输出 + 内部 Weight-only FP16 压缩 + DQN 非法掩码 `-1e4` 防溢出：
    - `akasha_v3_belief_net_fp16.onnx`：**6.43 MB**（CPU ORT `max_abs_diff = 2.313e-3`）
    - `zc211_bplus1_S3_fp16.onnx`：**21.02 MB**（CPU ORT `max_abs_diff = 3.023e-3, argmax_match = True`）
- **Android 离线大包独立运行 APK（`arm64-v8a`，52.3 MB 开箱即用）**
  - 自包含纯 Rust JNI 编码库 `libmjc_encoder.so`（基于 `libriichi::state::PlayerState`，含 `nativeRiichiDiscardMask` 真实立直听牌掩码推演）+ `protobuf-javalite` 编译 5,955 行 `liqi.proto` + `WebViewCompat.addDocumentStartJavaScript` 首包保序抓包。
  - 端侧离线运行双 FP16 ONNX（`PolicyOnnxRunner` + `BeliefOnnxRunner`，后台线程异步流式解压至 `cacheDir` 防 ANR/OOM），内置贴边可拖动悬浮小药丸、同源共享专业抽屉 UI 与基于居中 16:9 Letterbox 的原生 `MotionEvent` 全自动出牌/续局（零 Root、零无障碍权限）。
- **iOS 无签名可自签 `.ipa` 工程与云端编译流（`mobile/ios/` + `.github/workflows/build-ios.yml`）**
  - 复用同源 Rust `aarch64-apple-ios` C-ABI 静态库 + Swift `WKWebView` + `XcodeGen` + 官方 `onnxruntime-swift-package-manager`，支持云端无签名编译打包 `MahjongCopilot-Next-ios-arm64-unsigned.ipa`（适配 AltStore / SideStore / Sideloadly / TrollStore 自签安装）。

### 🛡️ 独立红队审计修复（全部清零）
- **Android 真机闭环修复（6 P0 + 5 P1）**：
  - 修复立直切牌同帧发 `reach_accepted` 吞掉自家荣和/鸣牌（改为延迟至下一非和牌动作前补发）；
  - 修复开杠翻宝牌未去重导致 `libriichi` 重复见证报错（维护 `seenDoraCount` 全动作增量去重）；
  - 修复非庄家开局漏发庄家首巡 `tsumo` 导致余牌数恒多 1 张；
  - 修复 `currentHand` 未按日麻规则理牌排序导致的托管错切，及立直跟切使用真实 `nativeRiichiDiscardMask`；
  - 补齐吃/暗杠/加杠多候选精准槽位点击、根治高 DPI 屏悬浮小药丸点击被拖动吞掉导致抽屉打不开、并实现 `SwipeCloseDrawerLayout` 右滑收起与 `syncGame/enterGame` 断线重连恢复。
- **iOS 协议与链接修复（4 P0 + 4 P1）**：
  - 按 `liqi.proto` 逐一修正 `ActionNewRound` 等全部 Action 的真实字段号并兼容 packed/unpacked；
  - 补齐 `REQ/RES` `authGame` 座次锁定 + 开局 `start_kyoku` 重放机制与全套吃/碰/杠/和/流局状态机；
  - 移除静态库 `strip = "symbols"` 防 `xcodebuild` 链接丢符号，并补齐全事件 BeliefNet 刷新与 `UserDefaults` 持久化。
- **自动化验证**：本机联合单测 `27 passed`、Ubuntu CI 契约单测全绿、Android & iOS Rust 编码库 `cargo test` 均 `3 passed`。
