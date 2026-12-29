//! Android/Native 精简版 build.rs
//!
//! 三审防坑守卫：仅当显式开启 `pymod` feature（即存在 `CARGO_FEATURE_PYMOD`）时才需要 Python 链接参数；
//! 在 Android `aarch64-linux-android` 交叉编译与本机纯 Rust 单测中直接空返回，彻底避免探测目标 Python 解释器。

fn main() {
    println!("cargo:rerun-if-env-changed=CARGO_FEATURE_PYMOD");
    if std::env::var("CARGO_FEATURE_PYMOD").is_ok() {
        println!(
            "cargo:warning=vendor/libriichi is trimmed for native/Android builds; pymod link args are skipped."
        );
    }
}
