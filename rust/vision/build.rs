fn main() {
    if std::env::var_os("CARGO_FEATURE_OCR").is_none() {
        return;
    }
    let build = std::path::PathBuf::from(
        std::env::var_os("OPENCV_BUILD")
            .expect("OPENCV_BUILD must point to the OpenCV 4.13 Windows SDK build directory"),
    );
    println!("cargo:rerun-if-env-changed=OPENCV_BUILD");
    println!("cargo:rerun-if-changed=native/ops.cpp");
    println!("cargo:rerun-if-changed=native/chat_ops.cpp");
    cc::Build::new()
        .cpp(true)
        .flag_if_supported("/EHsc")
        .include(build.join("include"))
        .file("native/ops.cpp")
        .file("native/chat_ops.cpp")
        .compile("vision_image_ops");
    let sort = std::env::var_os("XSS_INCLUDE")
        .expect("XSS_INCLUDE must point to x86-simd-sort 5adb334 src/");
    println!("cargo:rerun-if-env-changed=XSS_INCLUDE");
    println!("cargo:rerun-if-changed=native/order.cpp");
    cc::Build::new()
        .cpp(true)
        .std("c++17")
        .flag_if_supported("/EHsc")
        .flag("/arch:AVX2")
        .include(sort)
        .file("native/order.cpp")
        .compile("vision_batch_order");
    println!(
        "cargo:rustc-link-search=native={}",
        build.join("x64/vc16/lib").display()
    );
    println!("cargo:rustc-link-lib=opencv_world4130");
}
