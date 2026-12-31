pub mod fonts;

use std::path::PathBuf;
use std::sync::atomic::Ordering;

use chrono::Local;
use egui::{Color32, CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke, Ui};

use crate::chips::ChipCatalog;
use crate::models::{
    AppTab, ChipEntry, ConnectMode, ConnectParams, FlashRequest, LogEntry, LogLevel, ProbeItem,
    ProtocolChoice, ReadbackRequest, WorkerCmd, WorkerEvent, parse_hex_or_dec_u64,
};
use crate::pack_import;
use crate::paths;
use crate::worker::{WorkerHandle, spawn_worker};

const PRIMARY: Color32 = Color32::from_rgb(37, 99, 235);
const OK_COLOR: Color32 = Color32::from_rgb(21, 128, 61);
const WARN_COLOR: Color32 = Color32::from_rgb(180, 83, 9);
const ERR_COLOR: Color32 = Color32::from_rgb(185, 28, 28);
const MUTED: Color32 = Color32::from_rgb(100, 116, 139);
const BORDER: Color32 = Color32::from_rgb(226, 232, 240);

pub struct ProbeFlasherApp {
    tab: AppTab,
    catalog: ChipCatalog,
    worker: WorkerHandle,

    // 探针状态
    probes: Vec<ProbeItem>,
    selected_probe: usize,
    protocol: ProtocolChoice,
    speed_khz: u32,
    connect_mode: ConnectMode,
    connected_label: Option<String>,

    // 芯片选择
    chip_search: String,
    selected_vendor: String,
    selected_series: String,
    selected_part: String,

    // 固件与选项
    firmware_path: String,
    bin_base_addr: String,
    opt_preverify: bool,
    opt_chip_erase: bool,
    opt_verify: bool,
    opt_reset: bool,
    opt_safe_single_buf: bool,

    // 进度与日志
    busy: bool,
    progress_pct: f32,
    stage_idx: usize,
    stage_text: String,
    speed_kbs: Option<f64>,
    status_banner: String,
    logs: Vec<LogEntry>,

    // RTT
    rtt_active: bool,
    rtt_lines: Vec<String>,
    rtt_auto_scroll: bool,

    // 产线连续烧录
    batch_active: bool,
    batch_banner: String,
    batch_level: LogLevel,
    batch_pass: u32,
    batch_fail: u32,
    batch_avg_secs: f32,
}

impl ProbeFlasherApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        fonts::configure_fonts_and_style(&cc.egui_ctx);
        let (catalog, registry) = ChipCatalog::load();
        let worker = spawn_worker(cc.egui_ctx.clone(), registry);
        let _ = worker.tx.send(WorkerCmd::RefreshProbes);

        let mut app = Self {
            tab: AppTab::Flash,
            catalog,
            worker,
            probes: Vec::new(),
            selected_probe: 0,
            protocol: ProtocolChoice::Swd,
            speed_khz: 4000,
            connect_mode: ConnectMode::Auto,
            connected_label: None,
            chip_search: String::new(),
            selected_vendor: String::new(),
            selected_series: String::new(),
            selected_part: String::new(),
            firmware_path: String::new(),
            bin_base_addr: "0x08000000".into(),
            opt_preverify: true,
            opt_chip_erase: false,
            opt_verify: true,
            opt_reset: true,
            opt_safe_single_buf: false,
            busy: false,
            progress_pct: 0.0,
            stage_idx: 0,
            stage_text: "就绪".into(),
            speed_kbs: None,
            status_banner: "就绪".into(),
            logs: Vec::new(),
            rtt_active: false,
            rtt_lines: Vec::new(),
            rtt_auto_scroll: true,
            batch_active: false,
            batch_banner: "未启动 · 点击「启动产线连续烧录」后压下烧录针即可自动刷写".into(),
            batch_level: LogLevel::Info,
            batch_pass: 0,
            batch_fail: 0,
            batch_avg_secs: 0.0,
        };

        app.select_default_chip();
        let chip_total = app.catalog.entries.len();
        let pack_total = app.catalog.user_packs.len();
        app.push_log(
            LogLevel::Ok,
            format!(
                "ProbeFlasher 启动完成：已加载 {} 个芯片型号（含 {} 个用户扩展 .pack）",
                chip_total, pack_total
            ),
        );
        app
    }

    fn select_default_chip(&mut self) {
        for preferred in ["STM32F407ZGTx", "STM32F103C8Tx", "HC32F4A0SGTB", "AT32F425C8T7"] {
            if let Some(c) = self.catalog.find_by_name(preferred).cloned() {
                self.apply_chip_selection(&c);
                return;
            }
        }
        if let Some(first) = self.catalog.entries.first().cloned() {
            self.apply_chip_selection(&first);
        }
    }

    fn apply_chip_selection(&mut self, chip: &ChipEntry) {
        self.selected_vendor = chip.vendor.clone();
        self.selected_series = chip.series.clone();
        self.selected_part = chip.name.clone();
        self.bin_base_addr = format!("0x{:08X}", chip.flash_base);
    }

    fn current_chip(&self) -> Option<&ChipEntry> {
        self.catalog.find_by_name(&self.selected_part)
    }

    fn current_probe(&self) -> Option<&ProbeItem> {
        self.probes.get(self.selected_probe)
    }

    fn push_log(&mut self, level: LogLevel, text: impl Into<String>) {
        self.logs.push(LogEntry {
            time: Local::now().format("%H:%M:%S").to_string(),
            level,
            text: text.into(),
        });
        if self.logs.len() > 2000 {
            self.logs.drain(0..500);
        }
    }

    fn drain_worker_events(&mut self) {
        while let Ok(ev) = self.worker.rx.try_recv() {
            match ev {
                WorkerEvent::Probes(list) => {
                    self.probes = list;
                    if self.selected_probe >= self.probes.len() {
                        self.selected_probe = 0;
                    }
                }
                WorkerEvent::Log(lv, msg) => self.push_log(lv, msg),
                WorkerEvent::Progress {
                    pct,
                    stage_idx,
                    stage_text,
                    speed_kbs,
                } => {
                    self.progress_pct = pct.clamp(0.0, 1.0);
                    self.stage_idx = stage_idx;
                    self.stage_text = stage_text;
                    if speed_kbs.is_some() {
                        self.speed_kbs = speed_kbs;
                    }
                }
                WorkerEvent::DetectedChip(name) => {
                    if let Some(c) = self.catalog.find_by_name(&name).cloned() {
                        self.apply_chip_selection(&c);
                    }
                    self.connected_label = Some(name);
                }
                WorkerEvent::ConnectedState(ok, name) => {
                    self.connected_label = if ok { Some(name) } else { None };
                }
                WorkerEvent::Busy(b) => self.busy = b,
                WorkerEvent::OperationDone { ok, summary } => {
                    self.status_banner = if ok {
                        format!("✓ {}", summary)
                    } else {
                        format!("✗ {}", summary)
                    };
                }
                WorkerEvent::RttActive(active) => self.rtt_active = active,
                WorkerEvent::RttLine(line) => {
                    self.rtt_lines.push(line);
                    if self.rtt_lines.len() > 4000 {
                        self.rtt_lines.drain(0..1000);
                    }
                }
                WorkerEvent::BatchActive(active) => self.batch_active = active,
                WorkerEvent::BatchStatus {
                    banner,
                    level,
                    pass,
                    fail,
                    avg_secs,
                } => {
                    self.batch_banner = banner;
                    self.batch_level = level;
                    self.batch_pass = pass;
                    self.batch_fail = fail;
                    self.batch_avg_secs = avg_secs;
                }
            }
        }
    }

    fn handle_dropped_files(&mut self, ctx: &egui::Context) {
        let dropped = ctx.input(|i| i.raw.dropped_files.clone());
        for f in dropped {
            let path = f.path().to_path_buf();
            let ext = path
                .extension()
                .and_then(|s| s.to_str())
                .map(|s| s.to_ascii_lowercase())
                .unwrap_or_default();
            if matches!(ext.as_str(), "pack" | "zip") || path.is_dir() {
                self.import_pack_path(path);
            } else if matches!(ext.as_str(), "hex" | "ihex" | "bin" | "elf" | "axf" | "uf2") {
                self.firmware_path = path.display().to_string();
                self.push_log(LogLevel::Info, format!("已拖入固件：{}", self.firmware_path));
            }
        }
    }

    fn reload_catalog_and_worker(&mut self, select_vendor: Option<&str>) {
        let (catalog, _) = ChipCatalog::load();
        self.catalog = catalog;
        let _ = self.worker.tx.send(WorkerCmd::ReloadRegistry);
        if let Some(v) = select_vendor {
            if let Some(c) = self.catalog.entries.iter().find(|e| e.vendor == v).cloned() {
                self.apply_chip_selection(&c);
            }
        } else if self.current_chip().is_none() {
            self.select_default_chip();
        }
    }

    fn import_pack_path(&mut self, path: PathBuf) {
        match pack_import::import_cmsis_pack(&path) {
            Ok(rec) => {
                self.push_log(
                    LogLevel::Ok,
                    format!(
                        "已导入扩展包 {}（{}）：{} 个型号，已热加载生效",
                        rec.source_file, rec.vendor, rec.chip_count
                    ),
                );
                let v = rec.vendor.clone();
                self.reload_catalog_and_worker(Some(&v));
            }
            Err(e) => {
                self.push_log(LogLevel::Error, format!("导入 .pack 失败：{:#}", e));
            }
        }
    }

    fn build_connect_params(&self) -> Option<ConnectParams> {
        let probe = self.current_probe()?.selector.clone();
        if self.selected_part.is_empty() {
            return None;
        }
        Some(ConnectParams {
            probe,
            chip_name: self.selected_part.clone(),
            protocol: self.protocol,
            speed_khz: self.speed_khz,
            connect_mode: self.connect_mode,
        })
    }

    fn build_flash_request(&mut self) -> Option<FlashRequest> {
        let Some(probe) = self.current_probe().map(|p| p.selector.clone()) else {
            self.push_log(LogLevel::Warn, "请先插入并刷新调试探针");
            return None;
        };
        if self.selected_part.is_empty() {
            self.push_log(LogLevel::Warn, "请先选择目标芯片型号");
            return None;
        }
        let path = PathBuf::from(self.firmware_path.trim());
        if !path.is_file() {
            self.push_log(LogLevel::Warn, "请先选择有效的固件文件（.hex / .bin / .elf / .axf）");
            return None;
        }
        let is_bin = path
            .extension()
            .and_then(|s| s.to_str())
            .map(|s| s.eq_ignore_ascii_case("bin"))
            .unwrap_or(false);
        let bin_base_addr = if is_bin {
            match parse_hex_or_dec_u64(&self.bin_base_addr) {
                Ok(addr) => Some(addr),
                Err(e) => {
                    self.push_log(LogLevel::Error, e.to_string());
                    return None;
                }
            }
        } else {
            None
        };

        Some(FlashRequest {
            probe,
            chip_name: self.selected_part.clone(),
            protocol: self.protocol,
            speed_khz: self.speed_khz,
            connect_mode: self.connect_mode,
            firmware_path: path,
            bin_base_addr,
            preverify: self.opt_preverify,
            chip_erase: self.opt_chip_erase,
            verify: self.opt_verify,
            reset_after: self.opt_reset,
            safe_single_buffer: self.opt_safe_single_buf,
        })
    }

    fn card_frame() -> Frame {
        Frame::new()
            .fill(Color32::WHITE)
            .stroke(Stroke::new(1.0, BORDER))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::symmetric(12, 8))
    }

    fn draw_header(&mut self, ui: &mut Ui) {
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new("ProbeFlasher").size(16.0).strong());
                ui.label(
                    RichText::new("Rust + probe-rs · DAPLink / ST-Link / J-Link")
                        .size(12.0)
                        .color(MUTED),
                );

                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    for (tab, label) in [
                        (AppTab::Batch, "产线连续烧录"),
                        (AppTab::Rtt, "RTT 日志"),
                        (AppTab::Packs, "芯片库 / .pack"),
                        (AppTab::Flash, "烧录下载"),
                    ] {
                        let active = self.tab == tab;
                        let btn = egui::Button::new(
                            RichText::new(label)
                                .size(12.5)
                                .color(if active { Color32::WHITE } else { Color32::from_rgb(30, 41, 59) }),
                        )
                        .fill(if active { PRIMARY } else { Color32::from_rgb(241, 245, 249) })
                        .corner_radius(CornerRadius::same(6));
                        if ui.add(btn).clicked() {
                            self.tab = tab;
                        }
                    }
                });
            });
        });
    }

    fn draw_flash_tab(&mut self, ui: &mut Ui) {
        let locked = self.busy || self.rtt_active || self.batch_active;

        // 1. 探针卡片
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new("1. 调试探针").size(14.0).strong());
                if let Some(name) = &self.connected_label {
                    ui.label(RichText::new(format!("● 已连接 {}", name)).size(12.0).color(OK_COLOR));
                } else if !self.probes.is_empty() {
                    ui.label(
                        RichText::new(format!("● 检测到 {} 个探针", self.probes.len()))
                            .size(12.0)
                            .color(OK_COLOR),
                    );
                } else {
                    ui.label(RichText::new("● 未检测到探针").size(12.0).color(WARN_COLOR));
                }

                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    ui.add_enabled_ui(!locked && !self.probes.is_empty(), |ui| {
                        if ui.button("测试连接").clicked() {
                            if let Some(params) = self.build_connect_params() {
                                let _ = self.worker.tx.send(WorkerCmd::TestConnect(params));
                            }
                        }
                        if ui.button("自动识别芯片").clicked() {
                            if let Some(p) = self.current_probe() {
                                let _ = self.worker.tx.send(WorkerCmd::AutoDetect {
                                    probe: p.selector.clone(),
                                    protocol: self.protocol,
                                    speed_khz: self.speed_khz,
                                });
                            }
                        }
                    });
                    if ui.add_enabled(!locked, egui::Button::new("刷新")).clicked() {
                        let _ = self.worker.tx.send(WorkerCmd::RefreshProbes);
                    }
                });
            });

            ui.add_space(4.0);
            ui.add_enabled_ui(!locked, |ui| {
                ui.horizontal_wrapped(|ui| {
                    let cur_probe_text = self
                        .current_probe()
                        .map(|p| p.display.as_str())
                        .unwrap_or("（未找到探针，请插好后点刷新）");
                    egui::ComboBox::from_id_salt("probe_combo")
                        .width(340.0)
                        .selected_text(cur_probe_text)
                        .show_ui(ui, |ui| {
                            for (i, p) in self.probes.iter().enumerate() {
                                ui.selectable_value(&mut self.selected_probe, i, &p.display);
                            }
                        });

                    egui::ComboBox::from_id_salt("proto_combo")
                        .width(105.0)
                        .selected_text(self.protocol.label())
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut self.protocol, ProtocolChoice::Swd, ProtocolChoice::Swd.label());
                            ui.selectable_value(&mut self.protocol, ProtocolChoice::Jtag, ProtocolChoice::Jtag.label());
                        });

                    egui::ComboBox::from_id_salt("speed_combo")
                        .width(105.0)
                        .selected_text(format!("{} kHz", self.speed_khz))
                        .show_ui(ui, |ui| {
                            for khz in [100, 200, 500, 1000, 2000, 4000, 8000, 12000] {
                                ui.selectable_value(&mut self.speed_khz, khz, format!("{} kHz", khz));
                            }
                        });

                    egui::ComboBox::from_id_salt("mode_combo")
                        .width(175.0)
                        .selected_text(self.connect_mode.label())
                        .show_ui(ui, |ui| {
                            for m in [ConnectMode::Auto, ConnectMode::Normal, ConnectMode::UnderReset] {
                                ui.selectable_value(&mut self.connect_mode, m, m.label());
                            }
                        });
                });
            });
        });

        // 2. 芯片卡片
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new("2. 目标芯片").size(14.0).strong());
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui.add_enabled(!locked, egui::Button::new("+ 导入 .pack")).clicked() {
                        if let Some(path) = rfd::FileDialog::new()
                            .add_filter("Keil CMSIS-Pack", &["pack", "zip"])
                            .pick_file()
                        {
                            self.import_pack_path(path);
                        }
                    }
                    ui.add_enabled_ui(!locked, |ui| {
                        let resp = ui.add(
                            egui::TextEdit::singleline(&mut self.chip_search)
                                .desired_width(220.0)
                                .hint_text("搜索型号（如 F407 / HC32 / GD32）"),
                        );
                        if resp.changed() && !self.chip_search.trim().is_empty() {
                            if let Some(hit) = self.catalog.search(&self.chip_search, 1).first().cloned() {
                                let cloned = (*hit).clone();
                                self.apply_chip_selection(&cloned);
                            }
                        }
                    });
                });
            });

            ui.add_space(4.0);
            ui.add_enabled_ui(!locked, |ui| {
                ui.horizontal_wrapped(|ui| {
                    ui.label("厂商");
                    let mut vendor_changed = false;
                    let vendors = self.catalog.vendors().to_vec();
                    egui::ComboBox::from_id_salt("vendor_combo")
                        .width(175.0)
                        .selected_text(&self.selected_vendor)
                        .show_ui(ui, |ui| {
                            for v in &vendors {
                                if ui.selectable_value(&mut self.selected_vendor, v.clone(), v).changed() {
                                    vendor_changed = true;
                                }
                            }
                        });

                    if vendor_changed {
                        let series = self.catalog.series_for_vendor(&self.selected_vendor);
                        if let Some(s) = series.first() {
                            self.selected_series = s.clone();
                            let parts = self.catalog.parts_for(&self.selected_vendor, &self.selected_series);
                            if let Some(p) = parts.first().cloned() {
                                let cloned = (*p).clone();
                                self.apply_chip_selection(&cloned);
                            }
                        }
                    }

                    ui.label("系列");
                    let mut series_changed = false;
                    let series_list = self.catalog.series_for_vendor(&self.selected_vendor);
                    egui::ComboBox::from_id_salt("series_combo")
                        .width(185.0)
                        .selected_text(&self.selected_series)
                        .show_ui(ui, |ui| {
                            for s in &series_list {
                                if ui.selectable_value(&mut self.selected_series, s.clone(), s).changed() {
                                    series_changed = true;
                                }
                            }
                        });

                    if series_changed {
                        let parts = self.catalog.parts_for(&self.selected_vendor, &self.selected_series);
                        if let Some(p) = parts.first().cloned() {
                            let cloned = (*p).clone();
                            self.apply_chip_selection(&cloned);
                        }
                    }

                    ui.label("型号");
                    let parts_owned: Vec<ChipEntry> = self
                        .catalog
                        .parts_for(&self.selected_vendor, &self.selected_series)
                        .into_iter()
                        .cloned()
                        .collect();
                    let mut picked: Option<ChipEntry> = None;
                    egui::ComboBox::from_id_salt("part_combo")
                        .width(210.0)
                        .selected_text(&self.selected_part)
                        .show_ui(ui, |ui| {
                            for p in &parts_owned {
                                if ui
                                    .selectable_label(self.selected_part == p.name, &p.name)
                                    .clicked()
                                {
                                    picked = Some(p.clone());
                                }
                            }
                        });
                    if let Some(p) = picked {
                        self.apply_chip_selection(&p);
                    }
                });
            });

            if let Some(c) = self.current_chip().cloned() {
                ui.add_space(4.0);
                Frame::new()
                    .fill(Color32::from_rgb(248, 250, 252))
                    .stroke(Stroke::new(1.0, BORDER))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::symmetric(10, 6))
                    .show(ui, |ui| {
                        ui.horizontal_wrapped(|ui| {
                            ui.label(RichText::new(format!("内核: {}", c.core)).size(12.0).monospace());
                            ui.separator();
                            ui.label(RichText::new(format!("Flash: {}", c.flash_text())).size(12.0).monospace());
                            ui.separator();
                            ui.label(RichText::new(format!("RAM: {}", c.ram_text())).size(12.0).monospace());
                            ui.separator();
                            ui.label(RichText::new(format!("扇区: {}", c.sector_summary)).size(12.0).monospace());
                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                ui.label(RichText::new(&c.source).size(12.0).color(PRIMARY));
                            });
                        });
                    });
            }
        });

        // 3. 固件与烧录选项
        Self::card_frame().show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new("3. 固件文件与选项").size(14.0).strong());
                ui.label(
                    RichText::new("（支持拖入 .hex / .bin / .elf / .axf / .uf2）")
                        .size(12.0)
                        .color(MUTED),
                );
            });
            ui.add_space(4.0);
            ui.add_enabled_ui(!locked, |ui| {
                ui.horizontal(|ui| {
                    ui.add(
                        egui::TextEdit::singleline(&mut self.firmware_path)
                            .desired_width(ui.available_width() - 88.0)
                            .hint_text("选择或拖拽固件文件（.hex / .bin / .elf / .axf / .uf2）"),
                    );
                    if ui.button("浏览文件").clicked() {
                        if let Some(p) = rfd::FileDialog::new()
                            .add_filter("固件文件", &["hex", "bin", "elf", "axf", "uf2"])
                            .pick_file()
                        {
                            self.firmware_path = p.display().to_string();
                            self.push_log(LogLevel::Info, format!("已选择固件：{}", self.firmware_path));
                        }
                    }
                });

                ui.add_space(4.0);
                ui.horizontal_wrapped(|ui| {
                    let is_bin = self.firmware_path.to_ascii_lowercase().ends_with(".bin");
                    ui.label(RichText::new("BIN 起始地址").size(12.0).color(MUTED));
                    ui.add_enabled(
                        is_bin,
                        egui::TextEdit::singleline(&mut self.bin_base_addr)
                            .desired_width(105.0)
                            .font(egui::TextStyle::Monospace),
                    );
                    ui.separator();
                    ui.checkbox(&mut self.opt_preverify, "智能跳过未变扇区");
                    ui.checkbox(&mut self.opt_chip_erase, "全片擦除");
                    ui.checkbox(&mut self.opt_verify, "写入校验");
                    ui.checkbox(&mut self.opt_reset, "完成后复位运行");
                    ui.checkbox(&mut self.opt_safe_single_buf, "单缓冲兼容模式");
                });
            });
        });

        // 4. 紧凑操作栏与进度条
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                let start_btn = egui::Button::new(
                    RichText::new("▶ 开始下载").size(13.0).strong().color(Color32::WHITE),
                )
                .fill(PRIMARY)
                .min_size(egui::vec2(106.0, 26.0))
                .corner_radius(CornerRadius::same(6));

                if ui.add_enabled(!locked, start_btn).clicked() {
                    if let Some(req) = self.build_flash_request() {
                        self.progress_pct = 0.0;
                        self.stage_idx = 0;
                        self.speed_kbs = None;
                        let _ = self.worker.tx.send(WorkerCmd::Flash(req));
                    }
                }

                if ui.add_enabled(self.busy, egui::Button::new("中止")).clicked() {
                    self.worker.cancel_flag.store(true, Ordering::SeqCst);
                    self.push_log(LogLevel::Warn, "已发送中止请求…");
                }

                ui.separator();

                ui.add_enabled_ui(!locked && !self.probes.is_empty(), |ui| {
                    if ui.button("擦除").clicked() {
                        if let Some(params) = self.build_connect_params() {
                            let _ = self.worker.tx.send(WorkerCmd::EraseChip(params));
                        }
                    }
                    if ui.button("回读").clicked() {
                        if let (Some(params), Some(chip)) = (self.build_connect_params(), self.current_chip().cloned()) {
                            let default_name = format!(
                                "backup_{}_{}.bin",
                                chip.name,
                                Local::now().format("%Y%m%d_%H%M%S")
                            );
                            if let Some(out) = rfd::FileDialog::new()
                                .set_file_name(&default_name)
                                .add_filter("BIN 文件", &["bin"])
                                .save_file()
                            {
                                let size = if chip.flash_size > 0 { chip.flash_size } else { 64 * 1024 };
                                let _ = self.worker.tx.send(WorkerCmd::Readback(ReadbackRequest {
                                    conn: params,
                                    address: chip.flash_base,
                                    size,
                                    output_path: out,
                                }));
                            }
                        }
                    }
                    if ui.button("复位").clicked() {
                        if let Some(params) = self.build_connect_params() {
                            let _ = self.worker.tx.send(WorkerCmd::ResetRun(params));
                        }
                    }
                });

                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    ui.label(
                        RichText::new(format!("{}%", (self.progress_pct * 100.0).round() as u32))
                            .strong()
                            .color(PRIMARY)
                            .monospace(),
                    );
                    let stage_label = if self.stage_idx >= 5 {
                        format!("✓ {}", self.stage_text)
                    } else {
                        self.stage_text.clone()
                    };
                    ui.label(RichText::new(stage_label).size(12.0));
                    if let Some(rate) = self.speed_kbs {
                        ui.label(
                            RichText::new(format!("{:.1} KB/s", rate))
                                .size(12.0)
                                .color(MUTED)
                                .monospace(),
                        );
                    }
                });
            });

            ui.add_space(4.0);
            ui.add(
                egui::ProgressBar::new(self.progress_pct)
                    .desired_height(6.0)
                    .corner_radius(CornerRadius::same(3)),
            );
        });

        // 5. 执行日志（自适应占满窗口剩余全部高度，支持选中复制，滚动条贴齐右边缘）
        self.draw_log_card(ui, "执行日志", "main_log_scroll");
    }

    fn draw_log_card(&mut self, ui: &mut Ui, title: &str, scroll_id: &str) {
        Self::card_frame().show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            ui.horizontal(|ui| {
                ui.label(RichText::new(title).size(13.5).strong());
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui.button("保存日志").clicked() {
                        let name = format!("probeflasher_{}.log", Local::now().format("%Y%m%d_%H%M%S"));
                        if let Some(p) = rfd::FileDialog::new().set_file_name(&name).save_file() {
                            let content: String = self
                                .logs
                                .iter()
                                .map(|l| format!("{}  {}\n", l.time, l.text))
                                .collect();
                            match std::fs::write(&p, content) {
                                Ok(()) => self.push_log(LogLevel::Ok, format!("日志已保存至 {}", p.display())),
                                Err(e) => self.push_log(LogLevel::Error, format!("保存日志失败：{}", e)),
                            }
                        }
                    }
                    if ui.button("清空").clicked() {
                        self.logs.clear();
                    }
                });
            });

            ui.add_space(4.0);
            // 扣除内外边框与内边距，避免底部边框被状态栏裁切
            let log_h = (ui.available_height() - 16.0).max(120.0);
            Frame::new()
                .fill(Color32::from_rgb(248, 250, 252))
                .stroke(Stroke::new(1.0, BORDER))
                .corner_radius(CornerRadius::same(6))
                .inner_margin(Margin::symmetric(8, 6))
                .show(ui, |ui| {
                    ui.set_min_width(ui.available_width());
                    ui.set_min_height(log_h);
                    ScrollArea::vertical()
                        .id_salt(scroll_id)
                        .auto_shrink([false, false])
                        .min_scrolled_height(log_h)
                        .max_height(log_h)
                        .stick_to_bottom(true)
                        .show(ui, |ui| {
                            ui.set_width(ui.available_width());
                            ui.spacing_mut().item_spacing.y = 3.0;
                            for entry in &self.logs {
                                let col = match entry.level {
                                    LogLevel::Info => Color32::from_rgb(30, 41, 59),
                                    LogLevel::Ok => OK_COLOR,
                                    LogLevel::Warn => WARN_COLOR,
                                    LogLevel::Error => ERR_COLOR,
                                };
                                let mut job = egui::text::LayoutJob::default();
                                job.append(
                                    &format!("{}  ", entry.time),
                                    0.0,
                                    egui::TextFormat {
                                        font_id: egui::FontId::monospace(12.0),
                                        color: MUTED,
                                        ..Default::default()
                                    },
                                );
                                job.append(
                                    &entry.text,
                                    0.0,
                                    egui::TextFormat {
                                        font_id: egui::FontId::monospace(12.0),
                                        color: col,
                                        ..Default::default()
                                    },
                                );
                                ui.add(egui::Label::new(job).wrap().selectable(true));
                            }
                        });
                });
        });
    }

    fn draw_packs_tab(&mut self, ui: &mut Ui) {
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.vertical(|ui| {
                    ui.label(RichText::new("芯片库与 Keil .pack 扩展管理").size(15.0).strong());
                    ui.label(
                        RichText::new(format!(
                            "当前共 {} 个型号（probe-rs 内置 + 用户扩展）· 存储目录：{}",
                            self.catalog.entries.len(),
                            paths::user_packs_root().display()
                        ))
                        .size(12.0)
                        .color(MUTED),
                    );
                });
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    let add_btn = egui::Button::new(
                        RichText::new("+ 导入 .pack 文件").color(Color32::WHITE).strong(),
                    )
                    .fill(PRIMARY);
                    if ui.add_enabled(!self.busy, add_btn).clicked() {
                        if let Some(p) = rfd::FileDialog::new()
                            .add_filter("Keil CMSIS-Pack", &["pack", "zip"])
                            .pick_file()
                        {
                            self.import_pack_path(p);
                        }
                    }
                    if ui.add_enabled(!self.busy, egui::Button::new("导入已解压目录")).clicked() {
                        if let Some(dir) = rfd::FileDialog::new().pick_folder() {
                            self.import_pack_path(dir);
                        }
                    }
                });
            });

            ui.add_space(10.0);
            Frame::new()
                .fill(Color32::from_rgb(248, 250, 252))
                .stroke(Stroke::new(1.0, BORDER))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(12))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new("可直接将 Keil 官网下载的 .pack / .zip 拖拽到窗口中，系统会自动调用 target-gen 解析 .pdsc 与 .FLM 并校验后持久化。")
                            .size(12.0)
                            .color(MUTED),
                    );
                });

            ui.add_space(10.0);
            let packs = self.catalog.user_packs.clone();
            if packs.is_empty() {
                ui.label(RichText::new("尚未导入外部扩展包（已内置 3,000+ 主流芯片，可直接切回「烧录下载」使用）。").color(MUTED));
            } else {
                let mut to_remove: Option<String> = None;
                egui::Grid::new("user_packs_grid")
                    .striped(true)
                    .min_col_width(90.0)
                    .spacing([12.0, 8.0])
                    .show(ui, |ui| {
                        for h in ["厂商", "来源文件", "芯片族", "型号数", "导入时间", "操作"] {
                            ui.label(RichText::new(h).strong().size(12.0));
                        }
                        ui.end_row();
                        for p in &packs {
                            ui.label(&p.vendor);
                            ui.label(RichText::new(&p.source_file).monospace());
                            ui.label(p.family_names.join(", "));
                            ui.label(format!("{}", p.chip_count));
                            ui.label(RichText::new(&p.imported_at).color(MUTED));
                            if ui
                                .add_enabled(
                                    !self.busy,
                                    egui::Button::new(RichText::new("删除").color(ERR_COLOR)),
                                )
                                .clicked()
                            {
                                to_remove = Some(p.key.clone());
                            }
                            ui.end_row();
                        }
                    });
                if let Some(key) = to_remove {
                    match pack_import::remove_user_pack(&key) {
                        Ok(n) => {
                            self.push_log(LogLevel::Info, format!("已删除扩展包 {}（移除 {} 个型号）", key, n));
                            self.reload_catalog_and_worker(None);
                        }
                        Err(e) => self.push_log(LogLevel::Error, format!("删除扩展包失败：{}", e)),
                    }
                }
            }
        });
    }

    fn draw_rtt_tab(&mut self, ui: &mut Ui) {
        Self::card_frame().show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.vertical(|ui| {
                    ui.label(RichText::new("SWD RTT 实时调试日志").size(15.0).strong());
                    ui.label(
                        RichText::new("免接串口线，直接通过 DAPLink / ST-Link / J-Link 的 SWD 口实时查看目标芯片 SEGGER RTT 输出。")
                            .size(12.0)
                            .color(MUTED),
                    );
                });
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if self.rtt_active {
                        if ui
                            .button(RichText::new("停止监听").color(ERR_COLOR).strong())
                            .clicked()
                        {
                            self.worker.cancel_flag.store(true, Ordering::SeqCst);
                            let _ = self.worker.tx.send(WorkerCmd::StopRtt);
                        }
                    } else {
                        let start_btn = egui::Button::new(
                            RichText::new("开始监听 RTT").color(Color32::WHITE).strong(),
                        )
                        .fill(PRIMARY);
                        if ui
                            .add_enabled(!self.busy && !self.batch_active && !self.probes.is_empty(), start_btn)
                            .clicked()
                        {
                            if let Some(params) = self.build_connect_params() {
                                let _ = self.worker.tx.send(WorkerCmd::StartRtt(params));
                            }
                        }
                    }
                    if ui.button("清空").clicked() {
                        self.rtt_lines.clear();
                    }
                    ui.checkbox(&mut self.rtt_auto_scroll, "自动滚动");
                });
            });

            ui.add_space(8.0);
            Frame::new()
                .fill(Color32::from_rgb(15, 23, 42))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.set_min_width(ui.available_width());
                    ScrollArea::vertical()
                        .id_salt("rtt_scroll")
                        .auto_shrink([false, false])
                        .min_scrolled_height(380.0)
                        .max_height(460.0)
                        .stick_to_bottom(self.rtt_auto_scroll)
                        .show(ui, |ui| {
                            ui.set_width(ui.available_width());
                            if self.rtt_lines.is_empty() {
                                ui.label(
                                    RichText::new("[等待启动] 请在「烧录下载」页选好探针和芯片，再点右上角「开始监听 RTT」。")
                                        .color(Color32::from_rgb(148, 163, 184))
                                        .monospace(),
                                );
                            } else {
                                for line in &self.rtt_lines {
                                    ui.label(
                                        RichText::new(line)
                                            .size(12.5)
                                            .color(Color32::from_rgb(226, 232, 240))
                                            .monospace(),
                                    );
                                }
                            }
                        });
                });
        });
    }

    fn draw_batch_tab(&mut self, ui: &mut Ui) {
        // 1. 顶部控制、统计与实时进度卡片
        Self::card_frame().show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new("产线连续自动烧录").size(14.5).strong());
                let (state_dot, state_col) = if self.batch_active {
                    (format!("● 运行中 · {}", self.stage_text), OK_COLOR)
                } else {
                    ("● 未启动".into(), MUTED)
                };
                ui.label(RichText::new(state_dot).size(12.0).color(state_col).strong());

                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if self.batch_active {
                        if ui
                            .button(RichText::new("■ 停止连续烧录").color(ERR_COLOR).strong())
                            .clicked()
                        {
                            self.worker.cancel_flag.store(true, Ordering::SeqCst);
                            let _ = self.worker.tx.send(WorkerCmd::StopBatch);
                        }
                    } else {
                        let btn = egui::Button::new(
                            RichText::new("▶ 启动连续烧录").color(Color32::WHITE).strong(),
                        )
                        .fill(PRIMARY);
                        if ui.add_enabled(!self.busy && !self.rtt_active, btn).clicked() {
                            if let Some(req) = self.build_flash_request() {
                                self.progress_pct = 0.0;
                                self.stage_idx = 0;
                                self.speed_kbs = None;
                                let _ = self.worker.tx.send(WorkerCmd::StartBatch(req));
                            }
                        }
                    }
                    if ui.button("计数清零").clicked() {
                        self.batch_pass = 0;
                        self.batch_fail = 0;
                        self.batch_avg_secs = 0.0;
                    }
                });
            });

            ui.add_space(6.0);
            ui.columns(3, |cols| {
                for (i, (title, val, color)) in [
                    ("成功计数 (PASS)", format!("{}", self.batch_pass), OK_COLOR),
                    ("失败计数 (FAIL)", format!("{}", self.batch_fail), ERR_COLOR),
                    (
                        "单板平均耗时",
                        if self.batch_pass > 0 {
                            format!("{:.2} s", self.batch_avg_secs)
                        } else {
                            "--".into()
                        },
                        PRIMARY,
                    ),
                ]
                .into_iter()
                .enumerate()
                {
                    Frame::new()
                        .fill(Color32::from_rgb(248, 250, 252))
                        .stroke(Stroke::new(1.0, BORDER))
                        .corner_radius(CornerRadius::same(8))
                        .inner_margin(Margin::symmetric(10, 8))
                        .show(&mut cols[i], |ui| {
                            ui.vertical_centered(|ui| {
                                ui.label(RichText::new(title).size(12.0).color(MUTED));
                                ui.label(RichText::new(val).size(22.0).strong().color(color).monospace());
                            });
                        });
                }
            });

            ui.add_space(8.0);
            let banner_color = match self.batch_level {
                LogLevel::Ok => OK_COLOR,
                LogLevel::Warn => WARN_COLOR,
                LogLevel::Error => ERR_COLOR,
                LogLevel::Info => Color32::from_rgb(51, 65, 85),
            };
            Frame::new()
                .fill(Color32::from_rgb(248, 250, 252))
                .stroke(Stroke::new(1.5, banner_color))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::symmetric(14, 10))
                .show(ui, |ui| {
                    ui.set_min_width(ui.available_width());
                    ui.horizontal_wrapped(|ui| {
                        ui.label(RichText::new(&self.batch_banner).size(15.0).strong().color(banner_color));
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            ui.label(
                                RichText::new(format!("{}%", (self.progress_pct * 100.0).round() as u32))
                                    .strong()
                                    .color(PRIMARY)
                                    .monospace(),
                            );
                            ui.label(RichText::new(&self.stage_text).size(12.0));
                            if let Some(rate) = self.speed_kbs {
                                ui.label(
                                    RichText::new(format!("{:.1} KB/s", rate))
                                        .size(12.0)
                                        .color(MUTED)
                                        .monospace(),
                                );
                            }
                        });
                    });
                    ui.add_space(5.0);
                    ui.add(
                        egui::ProgressBar::new(self.progress_pct)
                            .desired_height(7.0)
                            .corner_radius(CornerRadius::same(4)),
                    );
                    ui.add_space(4.0);
                    ui.label(
                        RichText::new(format!(
                            "目标芯片：{}  ·  探针：{}  ·  固件：{}",
                            self.selected_part,
                            self.current_probe()
                                .map(|p| p.display.as_str())
                                .unwrap_or("（未连接）"),
                            if self.firmware_path.is_empty() {
                                "（未选择）"
                            } else {
                                self.firmware_path.as_str()
                            }
                        ))
                        .size(12.0)
                        .color(MUTED),
                    );
                });
        });

        ui.add_space(6.0);
        // 2. 连续烧录实时日志（自适应占满剩余全部高度）
        self.draw_log_card(ui, "连续烧录日志", "batch_log_scroll");
    }
}

impl eframe::App for ProbeFlasherApp {
    fn ui(&mut self, ui: &mut Ui, _frame: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        self.drain_worker_events();
        self.handle_dropped_files(&ctx);

        egui::Panel::bottom("status_bar")
            .frame(
                Frame::new()
                    .fill(Color32::WHITE)
                    .stroke(Stroke::new(1.0, BORDER))
                    .inner_margin(Margin::symmetric(14, 6)),
            )
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new(format!(
                            "型号库 {} 个（扩展包 {} 个）· probe-rs 0.32 · {}",
                            self.catalog.entries.len(),
                            self.catalog.user_packs.len(),
                            self.status_banner
                        ))
                        .size(12.0)
                        .color(MUTED),
                    );
                });
            });

        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(Color32::from_rgb(244, 246, 250))
                    .inner_margin(Margin::same(10)),
            )
            .show(ui, |ui| {
                self.draw_header(ui);
                ui.add_space(6.0);
                match self.tab {
                    AppTab::Flash => self.draw_flash_tab(ui),
                    AppTab::Packs => {
                        ScrollArea::vertical().show(ui, |ui| self.draw_packs_tab(ui));
                    }
                    AppTab::Rtt => {
                        ScrollArea::vertical().show(ui, |ui| self.draw_rtt_tab(ui));
                    }
                    AppTab::Batch => self.draw_batch_tab(ui),
                }
            });
    }
}
