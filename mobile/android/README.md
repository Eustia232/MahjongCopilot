# MahjongCopilot Android 端侧离线大包工程

本目录提供真正可**端侧离线闭环运行**的 Android APK 工程：单机内置 Rust JNI 观测编码器（`libmjc_encoder.so`）、雀魂 Liqi Protobuf 解码器、ONNX Runtime Mobile 双模型（BeliefNet 读牌雷达 + ZC211 策略网络）、16:9 Letterbox 拟人自动触控与共享 Web 控制台抽屉。

---

## 目录结构

```text
mobile/android/
├── rust-encoder/                 # 自包含 Rust JNI 编码库（edition 2024, Rust >= 1.85）
│   ├── Cargo.toml                # 产出 libmjc_encoder.so (cdylib) + 单元测试 (rlib)
│   ├── src/lib.rs                # 封装 PlayerState，暴露 JNI 接口与 cargo test
│   └── vendor/libriichi/         # 精简自包含 libriichi（已剥离 pymod/mimalloc，含 AGPL-3.0 LICENSE）
├── app/
│   ├── build.gradle.kts          # protobuf-javalite + ORT Mobile + WebKit + 自动同步 gui/web
│   └── src/main/
│       ├── proto/liqi.proto      # 雀魂协议定义（Gradle 构建期自动生成 javalite 类）
│       ├── assets/
│       │   ├── rpc_map.json      # 从 liqi.json 提取的 323 条 RPC 请求/响应类型映射
│       │   ├── liqi_ws_hook.js   # 首包前注入 WebSocket Hook（单调序号 FIFO 保序队列）
│       │   ├── web/              # 构建时自动同步自仓库根 gui/web/
│       │   └── models/           # 离线 FP16 ONNX 模型目录（缺失时优雅降级不崩）
│       └── java/com/mahjongcopilot/mobile/
│           ├── MobileConfig.kt       # 集中配置表（模型张量名、ACTION_PRIORITY、16:9 坐标表）
│           ├── NativeEncoder.kt      # Rust JNI 桥接
│           ├── LiqiDecoder.kt        # 包头分发 + 9 字节 XOR + gameRestore 恢复 + MJAI 转换
│           ├── BeliefOnnxRunner.kt   # akasha_v3_belief_net_fp16.onnx 端侧读牌雷达
│           ├── PolicyOnnxRunner.kt   # zc211_bplus1_S3_fp16.onnx（含立直跟切 & 暗杠二次推理）
│           ├── WebViewAutoTouch.kt   # 居中最大 16:9 Letterbox 换算 + 拟人触控 + 协议自动续局
│           └── MainActivity.kt       # 全屏雀魂 WebView + 可拖动悬浮药丸 + 右侧抽屉 AndroidBridge
├── build.gradle.kts
├── settings.gradle.kts
└── gradle.properties
```

---

## 本机验证与构建

### 1. 运行 Rust 编码器单元测试（验证 `1012×34` 观测与 `46` 维合法掩码）

```bash
cd mobile/android/rust-encoder
cargo test -- --nocapture
```

### 2. 交叉编译 `arm64-v8a` JNI 动态库

```bash
rustup target add aarch64-linux-android
cargo install cargo-ndk
cd mobile/android/rust-encoder
cargo ndk -t arm64-v8a -o ../app/src/main/jniLibs build --release
```

### 3. 打包 Android APK

若需离线大包（85~100 MB），先将导出好的两个 FP16 ONNX 放入 `app/src/main/assets/models/`：
- `akasha_v3_belief_net_fp16.onnx`
- `zc211_bplus1_S3_fp16.onnx`

然后执行：

```bash
cd mobile/android
gradle :app:assembleDebug
```

---

## 防死锁两阶段 GitHub Actions CI（`.github/workflows/build-mobile.yml`）

1. **Job 1 (`python-verify`)**：在 Ubuntu 上隔离仓库内 Windows 预编译的 `libriichi/` 避免遮蔽，运行纯 CPU 契约单测。
2. **Job 2 (`android-apk`)**：
   - **Push / PR 阶段**：不强制下载尚未发布的 Release 模型资产，优雅降级编出**基础校验 APK** 保证 CI 绿灯，彻底避免 404 死锁；
   - **`workflow_dispatch(model_release_tag)` 或 `release: published` 阶段**：自动从对应 GitHub Release 拉取两个 FP16 `.onnx` 模型，产出 **85~100 MB 离线全模型大包 APK** 并上传 Artifact。

---

## 开源许可证说明

- `rust-encoder/vendor/libriichi/` 源自 Mortal `libriichi`，遵循 **AGPL-3.0-or-later**（完整许可证见 `vendor/libriichi/LICENSE`）。
- 其余移动端代码遵循本仓库 **GPL-3.0** 协议。
