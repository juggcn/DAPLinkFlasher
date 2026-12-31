#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod chips;
mod models;
mod pack_import;
mod paths;
mod ui;
mod worker;

use eframe::egui;

fn load_app_icon() -> egui::IconData {
    egui::IconData {
        rgba: include_bytes!("../assets/icon_64.rgba").to_vec(),
        width: 64,
        height: 64,
    }
}

fn main() -> eframe::Result<()> {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("ProbeFlasher — Rust + probe-rs 通用下载器")
            .with_icon(load_app_icon())
            .with_inner_size([1020.0, 760.0])
            .with_min_inner_size([880.0, 640.0])
            .with_drag_and_drop(true),
        ..Default::default()
    };

    eframe::run_native(
        "ProbeFlasher",
        options,
        Box::new(|cc| Ok(Box::new(ui::ProbeFlasherApp::new(cc)))),
    )
}
