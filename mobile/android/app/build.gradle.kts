plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.google.protobuf")
}

// 集中版本号与常量配置（拒绝分散魔数）
val appMinSdk = 26
val appTargetSdk = 35
val appCompileSdk = 35
val ortVersion = "1.20.0"
val protobufVersion = "4.29.2"

android {
    namespace = "com.mahjongcopilot.mobile"
    compileSdk = appCompileSdk

    defaultConfig {
        applicationId = "com.mahjongcopilot.mobile"
        minSdk = appMinSdk
        targetSdk = appTargetSdk
        versionCode = 1
        versionName = "1.0.0-offline"

        ndk {
            // 仅打包 arm64-v8a，严格控制离线大包体积（85~100 MB）
            abiFilters += listOf("arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
        debug {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    androidResources {
        // ONNX 模型保持不压缩，支持 ORT Mobile 直接 mmap / 流式高速读取
        noCompress += listOf("onnx", "ort")
    }

    packaging {
        jniLibs {
            useLegacyPackaging = false
        }
        resources {
            excludes += setOf(
                "META-INF/LICENSE*",
                "META-INF/NOTICE*",
                "META-INF/*.kotlin_module"
            )
        }
    }
}

protobuf {
    protoc {
        artifact = "com.google.protobuf:protoc:$protobufVersion"
    }
    generateProtoTasks {
        all().forEach { task ->
            task.builtins {
                create("java") {
                    option("lite")
                }
            }
        }
    }
}

// 自动将仓库共享前端 `gui/web/` 同步至 `app/src/main/assets/web/`，实现 PC / Android 单一前端源码复用
val syncSharedWebAssets by tasks.registering(Copy::class) {
    description = "同步仓库根目录 gui/web/ 至 Android assets/web/"
    val repoWebDir = rootProject.projectDir.resolve("../../gui/web")
    from(repoWebDir)
    into(layout.projectDirectory.dir("src/main/assets/web"))
    onlyIf { repoWebDir.exists() }
}

tasks.named("preBuild") {
    dependsOn(syncSharedWebAssets)
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("com.google.protobuf:protobuf-javalite:$protobufVersion")
    implementation("com.microsoft.onnxruntime:onnxruntime-android:$ortVersion")
}
