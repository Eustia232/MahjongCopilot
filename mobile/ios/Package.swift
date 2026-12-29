// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "LiqiWire",
    targets: [
        .target(name: "LiqiWire", path: "Sources", exclude: [
            "AppDelegate.swift", "MainViewController.swift", "MobileBridge.swift",
            "MobileConfig.swift", "NativeEncoder.swift", "OnnxInferenceBridge.swift"
        ], sources: ["LiqiWireDecoder.swift", "MobileAdviceState.swift"]),
        .testTarget(name: "LiqiWireTests", dependencies: ["LiqiWire"], path: "Tests")
    ]
)
