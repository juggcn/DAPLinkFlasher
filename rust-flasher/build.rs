fn main() {
    println!("cargo:rerun-if-changed=assets/app.ico");
    println!("cargo:rerun-if-changed=assets/icon_64.rgba");

    #[cfg(windows)]
    {
        let mut res = winresource::WindowsResource::new();
        res.set_icon("assets/app.ico");
        res.set("ProductName", "ProbeFlasher");
        res.set("FileDescription", "ProbeFlasher - Rust + probe-rs MCU Flasher");
        if let Err(e) = res.compile() {
            panic!("failed to compile Windows icon resource: {}", e);
        }
    }
}
