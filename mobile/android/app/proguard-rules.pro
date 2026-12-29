# 保留 JNI 桥接与 WebView JavascriptInterface 签名
-keep class com.mahjongcopilot.mobile.NativeEncoder {
    native <methods>;
}
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}
# 保留 Protobuf 生成类供 LiqiDecoder 按类名反射解析
-keep class com.mahjongcopilot.mobile.proto.** { *; }
-keep class ai.onnxruntime.** { *; }
