# MahjongCopilot iOS（无签名自签离线大包版）

本目录为 **MahjongCopilot · Next** 的原生 iOS 工程，采用 **Swift (UIKit + WKWebView) + Rust C-ABI (`libriichi`) + ONNX Runtime Mobile (SwiftPM)** 架构，可通过 GitHub Actions `macos-latest` 自动编译为无签名 `.ipa`（`MahjongCopilot-Next-ios-arm64-unsigned.ipa`），供玩家自由使用 **AltStore / SideStore / Sideloadly / 巨魔 TrollStore** 自签安装。

---

## 目录结构

```text
mobile/ios/
├── project.yml                  # XcodeGen 工程定义（自动生成 .xcodeproj）
├── rust-ios/                    # Rust C-ABI 静态库（直接复用 ../../android/rust-encoder/vendor/libriichi）
│   ├── Cargo.toml
│   ├── include/
│   │   ├── mjc_ios_encoder.h
│   │   └── module.modulemap
│   └── src/lib.rs
├── Sources/
│   ├── AppDelegate.swift        # 入口（全局防息屏 isIdleTimerDisabled = true）
│   ├── MainViewController.swift # 全屏雀魂 WKWebView + 可上下拖动小药丸 + 右侧战情抽屉
│   ├── MobileConfig.swift       # 集中式配置常量（反硬编码）
│   ├── MobileBridge.swift       # 同构 JSON 状态快照与 WKWebView 双向桥接
│   ├── NativeEncoder.swift      # Rust C-ABI Swift 线程安全封装
│   ├── LiqiWireDecoder.swift    # 零外部依赖轻量 Protobuf 帧解码器
│   └── OnnxInferenceBridge.swift# 异步后台加载 FP16 双模型（BeliefNet + ZC211 Policy）
└── Resources/
    ├── Info.plist               # 横竖屏、全屏安全区、ATS 兼容配置
    ├── liqi_ws_hook.js          # 首包前注入 WebSocket 保序抓包脚本
    ├── web/                     # CI 自动同步仓库根目录 gui/web/（含 41 张 SVG 牌面）
    └── models/                  # CI 自动拉取 FP16 ONNX 双模型（缺失时优雅降级）
```

---

## 云端自动打包（推荐，无需本地 Mac）

1. 在 GitHub 仓库页面进入 **Actions -> Build iOS Unsigned IPA (arm64)**；
2. 点击 **Run workflow**，按需填写 `model_release_tag`（默认 `v0.7.0-zc211-m00`；若 Release 暂未上传模型会自动降级为基础校验包不报错）；
3. 构建完成后在底部 **Artifacts** 下载 `MahjongCopilot-Next-ios-arm64-unsigned`，解压即可获得 `MahjongCopilot-Next-ios-arm64-unsigned.ipa`。

---

## 真机自签安装步骤

### 方式一：巨魔 TrollStore（永久免签，强烈推荐）

> 适用系统：支持 TrollStore 2 的 iOS 15.0 ~ 16.6.1 / 17.0 设备。

1. 在 iPhone / iPad 上下载 `MahjongCopilot-Next-ios-arm64-unsigned.ipa`；
2. 在「文件」App 中点按该 `.ipa`，点击左下角「分享」图标，选择 **TrollStore**；
3. 弹窗点击 **Install**，数秒后即可在桌面看到 **MahjongCopilot**，永久有效无需续签。

### 方式二：Sideloadly（Windows / macOS 电脑一键自签）

> 适用系统：所有未越狱 iOS 15.0+ 设备（免费 Apple ID 每 7 天续签一次，开发者账号 1 年有效）。

1. 电脑安装并打开 [Sideloadly](https://sideloadly.io/)，数据线连接 iPhone / iPad 并点击「信任此电脑」；
2. 将 `MahjongCopilot-Next-ios-arm64-unsigned.ipa` 拖入 Sideloadly 的 IPA 图标框；
3. 输入你的 Apple ID，点击 **Start** 等待签名与安装完成；
4. 首次打开前，前往 iPhone **设置 -> 通用 -> VPN 与设备管理**，信任你的 Apple ID 证书即可运行（iOS 16+ 需同时在 **设置 -> 隐私与安全性 -> 开发者模式** 中开启开发者模式）。

### 方式三：AltStore / SideStore（无线自动续签）

1. 在电脑配置好 **AltServer**（或纯手机端免电脑的 **SideStore**）并在手机上安装 AltStore / SideStore；
2. 将 `MahjongCopilot-Next-ios-arm64-unsigned.ipa` 传输到 iPhone「文件」App；
3. 打开 **AltStore / SideStore -> My Apps -> 左上角 `+`**，选中 `.ipa` 开始自动签名安装；
4. 同方式二，在系统设置中信任开发者证书（及开启开发者模式）即可使用。

---

## 本地 macOS 编译命令（可选）

```bash
# 1. 编译 Rust C-ABI 静态库
cd mobile/ios/rust-ios
rustup target add aarch64-apple-ios
cargo test
cargo build --release --target aarch64-apple-ios

# 2. 同步共享前端资源
cd ../..
cp -R gui/web/. mobile/ios/Resources/web/

# 3. 生成 Xcode 工程并构建无签名 IPA
cd mobile/ios
brew install xcodegen
xcodegen generate
xcodebuild -project MahjongCopilot.xcodeproj \
  -scheme MahjongCopilot \
  -configuration Release \
  -sdk iphoneos \
  -arch arm64 \
  CODE_SIGNING_ALLOWED=NO \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGN_IDENTITY="" \
  CONFIGURATION_BUILD_DIR="$(pwd)/build_out" \
  build

mkdir -p Payload && cp -R build_out/MahjongCopilot.app Payload/
zip -r -y MahjongCopilot-Next-ios-arm64-unsigned.ipa Payload
```
