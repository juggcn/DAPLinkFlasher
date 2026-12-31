use std::fs::File;
use std::io::Write;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, TryRecvError};
use std::thread;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use probe_rs::architecture::arm::FullyQualifiedApAddress;
use probe_rs::architecture::arm::dp::DpAddress;
use probe_rs::architecture::arm::sequences::DefaultArmSequence;
use probe_rs::config::{Registry, TargetSelector};
use probe_rs::flashing::{
    BinLoader, BinOptions, DownloadOptions, ElfLoader, ElfOptions, FlashProgress, HexLoader,
    ProgressEvent, ProgressOperation, Uf2Loader, download_file_with_options, erase_all,
};
use probe_rs::probe::list::Lister;
use probe_rs::rtt::Rtt;
use probe_rs::{MemoryInterface, Permissions, Session};

use crate::models::{
    ConnectMode, ConnectParams, FlashRequest, LogLevel, ProbeItem, ProtocolChoice, ReadbackRequest,
    WorkerCmd, WorkerEvent, format_size,
};
use crate::pack_import;

pub struct WorkerHandle {
    pub tx: Sender<WorkerCmd>,
    pub rx: Receiver<WorkerEvent>,
    pub cancel_flag: Arc<AtomicBool>,
}

pub fn spawn_worker(ctx: egui::Context, initial_registry: Registry) -> WorkerHandle {
    let (cmd_tx, cmd_rx) = std::sync::mpsc::channel::<WorkerCmd>();
    let (evt_tx, evt_rx) = std::sync::mpsc::channel::<WorkerEvent>();
    let cancel_flag = Arc::new(AtomicBool::new(false));
    let cancel_worker = Arc::clone(&cancel_flag);

    thread::Builder::new()
        .name("probe-worker".into())
        .spawn(move || {
            let mut state = WorkerState {
                ctx,
                evt_tx,
                cancel: cancel_worker,
                registry: initial_registry,
            };
            state.run(cmd_rx);
        })
        .expect("failed to spawn probe-worker thread");

    WorkerHandle {
        tx: cmd_tx,
        rx: evt_rx,
        cancel_flag,
    }
}

struct WorkerState {
    ctx: egui::Context,
    evt_tx: Sender<WorkerEvent>,
    cancel: Arc<AtomicBool>,
    registry: Registry,
}

impl WorkerState {
    fn emit(&self, ev: WorkerEvent) {
        let _ = self.evt_tx.send(ev);
        self.ctx.request_repaint();
    }

    fn log(&self, level: LogLevel, msg: impl Into<String>) {
        self.emit(WorkerEvent::Log(level, msg.into()));
    }

    fn run(&mut self, cmd_rx: Receiver<WorkerCmd>) {
        while let Ok(cmd) = cmd_rx.recv() {
            self.cancel.store(false, Ordering::SeqCst);
            match cmd {
                WorkerCmd::RefreshProbes => self.handle_refresh_probes(),
                WorkerCmd::ReloadRegistry => {
                    let (reg, _) = pack_import::build_registry();
                    self.registry = reg;
                    self.log(LogLevel::Info, "后台目标芯片注册表已热重载");
                }
                WorkerCmd::AutoDetect {
                    probe,
                    protocol,
                    speed_khz,
                } => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_auto_detect(&probe, protocol, speed_khz);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::TestConnect(params) => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_test_connect(&params);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::Flash(req) => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_flash(&req);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::EraseChip(params) => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_erase(&params);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::Readback(req) => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_readback(&req);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::ResetRun(params) => {
                    self.emit(WorkerEvent::Busy(true));
                    self.handle_reset_run(&params);
                    self.emit(WorkerEvent::Busy(false));
                }
                WorkerCmd::StartRtt(params) => {
                    self.handle_rtt_loop(&params, &cmd_rx);
                }
                WorkerCmd::StopRtt => {
                    self.emit(WorkerEvent::RttActive(false));
                }
                WorkerCmd::StartBatch(req) => {
                    self.handle_batch_loop(&req, &cmd_rx);
                }
                WorkerCmd::StopBatch => {
                    self.emit(WorkerEvent::BatchActive(false));
                }
            }
        }
    }

    fn handle_refresh_probes(&self) {
        let lister = Lister::new();
        let probes: Vec<ProbeItem> = lister
            .list_all()
            .iter()
            .map(ProbeItem::from_info)
            .collect();
        if probes.is_empty() {
            self.log(
                LogLevel::Warn,
                "未检测到调试探针（支持 DAPLink / ST-Link / J-Link / WCH-Link）",
            );
        } else {
            self.log(LogLevel::Info, format!("检测到 {} 个可用探针", probes.len()));
        }
        self.emit(WorkerEvent::Probes(probes));
    }

    fn open_and_attach(&self, params: &ConnectParams) -> Result<(Session, u32, &'static str)> {
        let lister = Lister::new();
        let selector = TargetSelector::Unspecified(params.chip_name.clone());
        let perms = Permissions::new().allow_erase_all();

        let attempts: Vec<(bool, u32)> = match params.connect_mode {
            ConnectMode::Auto => {
                let mut v = vec![(false, params.speed_khz)];
                let mid = params.speed_khz.min(500);
                v.push((true, mid));
                if mid > 100 {
                    v.push((true, 100));
                }
                v
            }
            ConnectMode::Normal => {
                let mut v = vec![(false, params.speed_khz)];
                let low = params.speed_khz.min(200);
                if low < params.speed_khz {
                    v.push((false, low));
                }
                v
            }
            ConnectMode::UnderReset => {
                let mut v = vec![(true, params.speed_khz)];
                let low = params.speed_khz.min(200);
                if low < params.speed_khz {
                    v.push((true, low));
                }
                v
            }
        };

        let mut last_err = None;
        for (idx, (under_reset, speed)) in attempts.into_iter().enumerate() {
            if self.cancel.load(Ordering::SeqCst) {
                bail!("用户中止");
            }
            let mode_name = if under_reset { "under-reset" } else { "normal" };
            if idx > 0 {
                self.log(
                    LogLevel::Warn,
                    format!("常规连接失败，自动切换为 {} / {} kHz 重试…", mode_name, speed),
                );
            }
            let mut probe = lister
                .open(params.probe.clone())
                .context("无法打开调试探针（请检查连接或是否被其他软件占用）")?;
            let _ = probe.select_protocol(params.protocol.to_wire());
            let actual_speed = probe.set_speed(speed).unwrap_or(speed);

            let res = if under_reset {
                probe.attach_under_reset_with_registry(selector.clone(), perms.clone(), &self.registry)
            } else {
                probe.attach_with_registry(selector.clone(), perms.clone(), &self.registry)
            };

            match res {
                Ok(session) => return Ok((session, actual_speed, mode_name)),
                Err(e) => {
                    self.log(
                        LogLevel::Warn,
                        format!("  尝试 {} ({} kHz) 失败：{}", mode_name, actual_speed, e),
                    );
                    last_err = Some(e);
                }
            }
        }

        Err(anyhow::anyhow!(
            "{}",
            last_err
                .map(|e| e.to_string())
                .unwrap_or_else(|| "连接失败".into())
        ))
    }

    fn handle_auto_detect(
        &self,
        probe_sel: &probe_rs::probe::DebugProbeSelector,
        protocol: ProtocolChoice,
        speed_khz: u32,
    ) {
        self.log(LogLevel::Info, "正在通过探针自动探测目标芯片…");
        let lister = Lister::new();
        let perms = Permissions::default();

        // 1. 先尝试 probe-rs 原生自动识别（Nordic / NXP / RP2040 / Holtek / WCH 等）
        let mut last_auto_err = String::new();
        for (under_reset, speed) in [(false, speed_khz.min(1000)), (true, 200)] {
            let Ok(mut probe) = lister.open(probe_sel.clone()) else {
                self.log(LogLevel::Error, "打开探针失败，请先刷新探针列表");
                return;
            };
            let _ = probe.select_protocol(protocol.to_wire());
            let _ = probe.set_speed(speed);
            let res = if under_reset {
                probe.attach_under_reset_with_registry(TargetSelector::Auto, perms.clone(), &self.registry)
            } else {
                probe.attach_with_registry(TargetSelector::Auto, perms.clone(), &self.registry)
            };
            match res {
                Ok(session) => {
                    let name = session.target().name.clone();
                    self.log(LogLevel::Ok, format!("自动识别到目标芯片：{}", name));
                    self.emit(WorkerEvent::DetectedChip(name));
                    return;
                }
                Err(e) => {
                    last_auto_err = e.to_string();
                }
            }
        }

        // 2. 回退：直读 ARM Cortex-M CPUID + STM32 DBGMCU_IDCODE + Flash 容量寄存器
        //    （probe-rs 上游默认未实现 STM32 自动探测，这里补齐主流 STM32 全系列识别）
        match self.detect_stm32_via_arm_mem(probe_sel, protocol, speed_khz.min(1000)) {
            Ok(Some((chip_name, detail))) => {
                self.log(LogLevel::Ok, format!("自动识别到目标芯片：{}（{}）", chip_name, detail));
                self.emit(WorkerEvent::DetectedChip(chip_name));
                return;
            }
            Ok(None) => {}
            Err(e) => {
                self.log(LogLevel::Warn, format!("  ARM 寄存器探测未成功：{}", e));
            }
        }

        self.log(
            LogLevel::Warn,
            format!(
                "未能自动识别具体型号（{}），请在下方手动选择芯片或导入对应 .pack",
                last_auto_err
            ),
        );
    }

    fn detect_stm32_via_arm_mem(
        &self,
        probe_sel: &probe_rs::probe::DebugProbeSelector,
        protocol: ProtocolChoice,
        speed_khz: u32,
    ) -> Result<Option<(String, String)>> {
        let lister = Lister::new();
        let mut probe = lister
            .open(probe_sel.clone())
            .context("无法打开调试探针")?;
        let _ = probe.select_protocol(protocol.to_wire());
        let _ = probe.set_speed(speed_khz);
        probe
            .attach_to_unspecified()
            .context("SWD/JTAG 未能附着到目标芯片（请检查接线、供电或改用复位下连接）")?;

        let mut iface = probe
            .try_into_arm_debug_interface(DefaultArmSequence::create())
            .map_err(|(_, e)| anyhow::anyhow!("{}", e))?;
        iface.select_debug_port(DpAddress::Default)?;
        let ap = FullyQualifiedApAddress::v1_with_default_dp(0);
        let mut mem = iface.memory_interface(&ap)?;

        let cpuid = mem.read_word_32(0xE000_ED00).unwrap_or(0);
        let partno = (cpuid >> 4) & 0xFFF;
        let core_name = match partno {
            0xC20 => "Cortex-M0",
            0xC60 => "Cortex-M0+",
            0xC23 => "Cortex-M3",
            0xC24 => "Cortex-M4",
            0xC27 => "Cortex-M7",
            0xD20 => "Cortex-M23",
            0xD21 => "Cortex-M33",
            _ => "ARM Core",
        };
        if cpuid != 0 {
            self.log(
                LogLevel::Info,
                format!("  探测到内核 {}（CPUID 0x{:08X}）", core_name, cpuid),
            );
        }

        // 按内核类型读取 STM32 DBGMCU_IDCODE（DEV_ID 在低 12 位）
        let idcode_addrs: &[u64] = match partno {
            0xC20 | 0xC60 => &[0x4001_5800],
            0xC27 => &[0x5C00_1000, 0xE004_2000],
            _ => &[0xE004_2000, 0x4001_5800],
        };

        for &id_addr in idcode_addrs {
            let Ok(raw_id) = mem.read_word_32(id_addr) else {
                continue;
            };
            let dev_id = raw_id & 0x0FFF;
            if dev_id == 0 || dev_id == 0x0FFF {
                continue;
            }
            if let Some((prefix, flash_size_addr)) = stm32_dev_id_info(dev_id) {
                let flash_kb = mem
                    .read_word_32(flash_size_addr)
                    .map(|v| (v & 0xFFFF) as u32)
                    .unwrap_or(0);
                if let Some(matched) = pick_stm32_target(&self.registry, dev_id, prefix, flash_kb) {
                    let detail = format!(
                        "{}, DEV_ID 0x{:03X}, Flash {} KB",
                        core_name, dev_id, flash_kb
                    );
                    return Ok(Some((matched, detail)));
                }
            }
        }
        Ok(None)
    }

    fn handle_test_connect(&self, params: &ConnectParams) {
        self.log(
            LogLevel::Info,
            format!(
                "正在连接 {}（{}，{} kHz）…",
                params.chip_name,
                params.protocol.label(),
                params.speed_khz
            ),
        );
        match self.open_and_attach(params) {
            Ok((mut session, actual_speed, mode)) => {
                let target_name = session.target().name.clone();
                let mut core_msg = String::new();
                if let Ok(mut core) = session.core(0) {
                    if let Ok(cpuid) = core.read_word_32(0xE000_ED00) {
                        core_msg = format!("，CPUID 0x{:08X}", cpuid);
                    }
                }
                self.log(
                    LogLevel::Ok,
                    format!(
                        "连接成功：{}（模式 {}，{} kHz{}）",
                        target_name, mode, actual_speed, core_msg
                    ),
                );
                self.emit(WorkerEvent::ConnectedState(true, target_name));
            }
            Err(e) => {
                self.log(LogLevel::Error, format!("连接失败：{}", e));
                self.emit(WorkerEvent::ConnectedState(false, String::new()));
            }
        }
    }

    fn execute_flash_once(
        &self,
        req: &FlashRequest,
        speed_khz: u32,
        single_buffer: bool,
    ) -> Result<(f64, u64)> {
        let t0 = Instant::now();
        self.emit(WorkerEvent::Progress {
            pct: 0.05,
            stage_idx: 0,
            stage_text: "连接并停机".into(),
            speed_kbs: None,
        });

        let conn = ConnectParams {
            probe: req.probe.clone(),
            chip_name: req.chip_name.clone(),
            protocol: req.protocol,
            speed_khz,
            connect_mode: req.connect_mode,
        };
        let (mut session, actual_speed, mode) = self.open_and_attach(&conn)?;
        self.log(
            LogLevel::Info,
            format!(
                "已连接 {}（{}，{} kHz{}）",
                session.target().name,
                mode,
                actual_speed,
                if single_buffer { "，单缓冲兼容" } else { "" }
            ),
        );

        // 擦写前先复位停机，避免旧固件看门狗/PLL/Cache 干扰 Flash 算法
        if let Ok(mut core) = session.core(0) {
            let _ = core.reset_and_halt(Duration::from_millis(500));
        }

        let tx_prog = self.evt_tx.clone();
        let ctx_prog = self.ctx.clone();
        let cancel_prog = Arc::clone(&self.cancel);
        let prog_total = std::cell::Cell::new(0u64);
        let prog_done = std::cell::Cell::new(0u64);
        let erase_total = std::cell::Cell::new(0u64);
        let erase_done = std::cell::Cell::new(0u64);
        let prog_start = std::cell::Cell::new(None::<Instant>);
        let total_programmed_bytes = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
        let total_bytes_cb = Arc::clone(&total_programmed_bytes);

        let progress = FlashProgress::new(move |ev: ProgressEvent| {
            if cancel_prog.load(Ordering::SeqCst) {
                return;
            }
            match ev {
                ProgressEvent::AddProgressBar { operation, total } => match operation {
                    ProgressOperation::Erase => erase_total.set(total.unwrap_or(0)),
                    ProgressOperation::Program => prog_total.set(total.unwrap_or(0)),
                    _ => {}
                },
                ProgressEvent::Started(op) => {
                    let (idx, text, pct) = match op {
                        ProgressOperation::Fill => (1, "读取保留区", 0.12),
                        ProgressOperation::Erase => (1, "擦除 Flash", 0.15),
                        ProgressOperation::Program => {
                            prog_start.set(Some(Instant::now()));
                            (2, "编程写入中", 0.35)
                        }
                        ProgressOperation::Verify => (3, "回读校验中", 0.85),
                    };
                    let _ = tx_prog.send(WorkerEvent::Progress {
                        pct,
                        stage_idx: idx,
                        stage_text: text.into(),
                        speed_kbs: None,
                    });
                    ctx_prog.request_repaint();
                }
                ProgressEvent::Progress {
                    operation, size, ..
                } => match operation {
                    ProgressOperation::Erase => {
                        let done = erase_done.get().saturating_add(size);
                        erase_done.set(done);
                        let tot = erase_total.get().max(1);
                        let pct = 0.15 + 0.20 * (done as f32 / tot as f32).min(1.0);
                        let _ = tx_prog.send(WorkerEvent::Progress {
                            pct,
                            stage_idx: 1,
                            stage_text: "擦除 Flash".into(),
                            speed_kbs: None,
                        });
                        ctx_prog.request_repaint();
                    }
                    ProgressOperation::Program => {
                        let done = prog_done.get().saturating_add(size);
                        prog_done.set(done);
                        total_bytes_cb.store(done, Ordering::Relaxed);
                        let tot = prog_total.get().max(1);
                        let pct = 0.35 + 0.50 * (done as f32 / tot as f32).min(1.0);
                        let speed = prog_start.get().and_then(|st| {
                            let secs = st.elapsed().as_secs_f64();
                            if secs > 0.05 {
                                Some((done as f64 / 1024.0) / secs)
                            } else {
                                None
                            }
                        });
                        let _ = tx_prog.send(WorkerEvent::Progress {
                            pct,
                            stage_idx: 2,
                            stage_text: "编程写入中".into(),
                            speed_kbs: speed,
                        });
                        ctx_prog.request_repaint();
                    }
                    ProgressOperation::Verify => {
                        let _ = tx_prog.send(WorkerEvent::Progress {
                            pct: 0.92,
                            stage_idx: 3,
                            stage_text: "回读校验中".into(),
                            speed_kbs: None,
                        });
                        ctx_prog.request_repaint();
                    }
                    _ => {}
                },
                ProgressEvent::Finished(ProgressOperation::Verify) => {
                    let _ = tx_prog.send(WorkerEvent::Progress {
                        pct: 0.96,
                        stage_idx: 4,
                        stage_text: "校验通过".into(),
                        speed_kbs: None,
                    });
                    ctx_prog.request_repaint();
                }
                _ => {}
            }
        });

        let mut opts = DownloadOptions::default();
        opts.progress = progress;
        opts.do_chip_erase = req.chip_erase;
        opts.preverify = req.preverify && !req.chip_erase;
        opts.verify = req.verify;
        opts.disable_double_buffering = single_buffer;

        download_by_ext(&mut session, &req.firmware_path, req.bin_base_addr, opts)?;

        if req.reset_after {
            self.emit(WorkerEvent::Progress {
                pct: 0.98,
                stage_idx: 4,
                stage_text: "复位运行".into(),
                speed_kbs: None,
            });
            if let Ok(mut core) = session.core(0) {
                core.reset().context("烧录已完成，但复位目标芯片失败")?;
            }
        }

        let elapsed = t0.elapsed().as_secs_f64();
        let bytes = total_programmed_bytes.load(Ordering::Relaxed);
        Ok((elapsed, bytes))
    }

    fn handle_flash(&self, req: &FlashRequest) {
        self.log(
            LogLevel::Info,
            format!(
                "—— 开始下载 {} → {} ——",
                req.firmware_path
                    .file_name()
                    .and_then(|s| s.to_str())
                    .unwrap_or("firmware"),
                req.chip_name
            ),
        );

        let ladder = build_retry_ladder(req.speed_khz, req.safe_single_buffer);
        let mut last_err = None;
        for (idx, (speed, single_buf)) in ladder.into_iter().enumerate() {
            if self.cancel.load(Ordering::SeqCst) {
                self.log(LogLevel::Warn, "用户中止下载");
                self.emit(WorkerEvent::OperationDone {
                    ok: false,
                    summary: "用户中止".into(),
                });
                return;
            }
            if idx > 0 {
                self.log(
                    LogLevel::Warn,
                    format!(
                        "第 {} 次自动重试：降速至 {} kHz + 单缓冲兼容模式…",
                        idx, speed
                    ),
                );
            }
            match self.execute_flash_once(req, speed, single_buf) {
                Ok((elapsed, bytes)) => {
                    let rate = if elapsed > 0.05 && bytes > 0 {
                        Some((bytes as f64 / 1024.0) / elapsed)
                    } else {
                        None
                    };
                    self.emit(WorkerEvent::Progress {
                        pct: 1.0,
                        stage_idx: 5,
                        stage_text: "下载完成".into(),
                        speed_kbs: rate,
                    });
                    let summary = format!("下载成功，用时 {:.2} s", elapsed);
                    self.log(LogLevel::Ok, summary.clone());
                    self.emit(WorkerEvent::ConnectedState(true, req.chip_name.clone()));
                    self.emit(WorkerEvent::OperationDone { ok: true, summary });
                    return;
                }
                Err(e) => {
                    self.log(LogLevel::Error, format!("写入出错：{}", e));
                    last_err = Some(e);
                }
            }
        }

        let msg = last_err
            .map(|e| e.to_string())
            .unwrap_or_else(|| "下载失败".into());
        self.emit(WorkerEvent::Progress {
            pct: 0.0,
            stage_idx: 0,
            stage_text: "失败".into(),
            speed_kbs: None,
        });
        self.emit(WorkerEvent::OperationDone {
            ok: false,
            summary: msg,
        });
    }

    fn handle_erase(&self, params: &ConnectParams) {
        self.log(LogLevel::Info, format!("开始全片擦除 {} …", params.chip_name));
        let t0 = Instant::now();
        match self.open_and_attach(params) {
            Ok((mut session, _, _)) => {
                if let Ok(mut core) = session.core(0) {
                    let _ = core.reset_and_halt(Duration::from_millis(500));
                }
                let mut progress = FlashProgress::empty();
                match erase_all(&mut session, &mut progress, false) {
                    Ok(()) => {
                        let msg = format!("全片擦除完成，用时 {:.2} s", t0.elapsed().as_secs_f64());
                        self.log(LogLevel::Ok, msg.clone());
                        self.emit(WorkerEvent::OperationDone { ok: true, summary: msg });
                    }
                    Err(e) => {
                        let msg = format!("擦除失败：{}", e);
                        self.log(LogLevel::Error, msg.clone());
                        self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                    }
                }
            }
            Err(e) => {
                let msg = format!("连接失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
            }
        }
    }

    fn handle_readback(&self, req: &ReadbackRequest) {
        self.log(
            LogLevel::Info,
            format!(
                "开始回读 0x{:08X}（{}）→ {} …",
                req.address,
                format_size(req.size),
                req.output_path.display()
            ),
        );
        let t0 = Instant::now();
        let (mut session, _, _) = match self.open_and_attach(&req.conn) {
            Ok(v) => v,
            Err(e) => {
                let msg = format!("连接失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                return;
            }
        };

        let mut core = match session.core(0) {
            Ok(c) => c,
            Err(e) => {
                let msg = format!("获取内核失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                return;
            }
        };
        let _ = core.halt(Duration::from_millis(500));

        let mut file = match File::create(&req.output_path) {
            Ok(f) => f,
            Err(e) => {
                let msg = format!("创建备份文件失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                return;
            }
        };

        let chunk = 4096usize;
        let mut buf = vec![0u8; chunk];
        let mut offset = 0u64;
        while offset < req.size {
            if self.cancel.load(Ordering::SeqCst) {
                self.log(LogLevel::Warn, "回读已中止");
                self.emit(WorkerEvent::OperationDone {
                    ok: false,
                    summary: "用户中止".into(),
                });
                return;
            }
            let n = (req.size - offset).min(chunk as u64) as usize;
            if let Err(e) = core.read_8(req.address + offset, &mut buf[..n]) {
                let msg = format!("回读 0x{:08X} 失败：{}", req.address + offset, e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                return;
            }
            if let Err(e) = file.write_all(&buf[..n]) {
                let msg = format!("写入备份文件失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                return;
            }
            offset += n as u64;
            let secs = t0.elapsed().as_secs_f64();
            let rate = if secs > 0.05 {
                Some((offset as f64 / 1024.0) / secs)
            } else {
                None
            };
            self.emit(WorkerEvent::Progress {
                pct: offset as f32 / req.size.max(1) as f32,
                stage_idx: 3,
                stage_text: "回读备份中".into(),
                speed_kbs: rate,
            });
        }

        let summary = format!(
            "回读备份完成（{}，用时 {:.2} s）",
            format_size(req.size),
            t0.elapsed().as_secs_f64()
        );
        self.log(LogLevel::Ok, summary.clone());
        self.emit(WorkerEvent::OperationDone { ok: true, summary });
    }

    fn handle_reset_run(&self, params: &ConnectParams) {
        match self.open_and_attach(params) {
            Ok((mut session, _, _)) => match session.core(0).and_then(|mut c| c.reset()) {
                Ok(()) => {
                    self.log(LogLevel::Ok, "已复位并运行目标芯片");
                    self.emit(WorkerEvent::OperationDone {
                        ok: true,
                        summary: "已复位运行".into(),
                    });
                }
                Err(e) => {
                    let msg = format!("复位失败：{}", e);
                    self.log(LogLevel::Error, msg.clone());
                    self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
                }
            },
            Err(e) => {
                let msg = format!("连接失败：{}", e);
                self.log(LogLevel::Error, msg.clone());
                self.emit(WorkerEvent::OperationDone { ok: false, summary: msg });
            }
        }
    }

    fn handle_rtt_loop(&self, params: &ConnectParams, cmd_rx: &Receiver<WorkerCmd>) {
        self.emit(WorkerEvent::RttActive(true));
        self.log(LogLevel::Info, format!("正在连接 {} 的 SWD RTT 通道…", params.chip_name));

        let (mut session, _, _) = match self.open_and_attach(params) {
            Ok(v) => v,
            Err(e) => {
                self.log(LogLevel::Error, format!("RTT 连接目标失败：{}", e));
                self.emit(WorkerEvent::RttActive(false));
                return;
            }
        };

        let Ok(mut core) = session.core(0) else {
            self.log(LogLevel::Error, "RTT 获取目标内核失败");
            self.emit(WorkerEvent::RttActive(false));
            return;
        };
        let _ = core.run();

        let mut rtt = None;
        for _ in 0..10 {
            if self.cancel.load(Ordering::SeqCst) {
                self.emit(WorkerEvent::RttActive(false));
                return;
            }
            if let Ok(attached) = Rtt::attach(&mut core) {
                rtt = Some(attached);
                break;
            }
            thread::sleep(Duration::from_millis(150));
        }

        let Some(mut rtt) = rtt else {
            self.log(
                LogLevel::Warn,
                "未在目标 RAM 中发现 SEGGER RTT 控制块（确认固件已集成 RTT 并正在运行）",
            );
            self.emit(WorkerEvent::RttActive(false));
            return;
        };

        self.emit(WorkerEvent::RttLine(
            "[RTT] 已连接 SWD RTT Channel 0，开始实时接收日志…".into(),
        ));
        let mut buf = [0u8; 2048];
        let mut pending = String::new();

        loop {
            if self.cancel.load(Ordering::SeqCst) {
                break;
            }
            match cmd_rx.try_recv() {
                Ok(WorkerCmd::StopRtt) => break,
                Err(TryRecvError::Disconnected) => break,
                _ => {}
            }

            if let Some(ch) = rtt.up_channel(0) {
                match ch.read(&mut core, &mut buf) {
                    Ok(n) if n > 0 => {
                        let chunk = String::from_utf8_lossy(&buf[..n]);
                        pending.push_str(&chunk);
                        while let Some(pos) = pending.find('\n') {
                            let line = pending[..pos].trim_end_matches('\r').to_string();
                            self.emit(WorkerEvent::RttLine(line));
                            pending.drain(..=pos);
                        }
                        if pending.len() > 512 {
                            self.emit(WorkerEvent::RttLine(std::mem::take(&mut pending)));
                        }
                    }
                    Ok(_) => thread::sleep(Duration::from_millis(25)),
                    Err(e) => {
                        self.log(LogLevel::Warn, format!("RTT 读取中断：{}", e));
                        break;
                    }
                }
            } else {
                self.log(LogLevel::Warn, "目标未提供 RTT 上行通道 0");
                break;
            }
        }

        if !pending.is_empty() {
            self.emit(WorkerEvent::RttLine(pending));
        }
        self.emit(WorkerEvent::RttLine("[RTT] 已停止监听".into()));
        self.emit(WorkerEvent::RttActive(false));
    }

    fn handle_batch_loop(&self, req: &FlashRequest, cmd_rx: &Receiver<WorkerCmd>) {
        self.emit(WorkerEvent::BatchActive(true));
        let mut pass = 0u32;
        let mut fail = 0u32;
        let mut total_secs = 0.0f32;
        let mut waiting_detach = false;

        let fw_name = req
            .firmware_path
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("firmware");
        self.log(
            LogLevel::Info,
            format!(
                "[产线] 启动连续烧录：芯片 {}，固件 {}（{} kHz），等待目标板接入…",
                req.chip_name, fw_name, req.speed_khz
            ),
        );
        self.emit(WorkerEvent::Progress {
            pct: 0.0,
            stage_idx: 0,
            stage_text: "等待目标板接入".into(),
            speed_kbs: None,
        });
        self.emit(WorkerEvent::BatchStatus {
            banner: "等待目标板接入（压下烧录针自动开始）…".into(),
            level: LogLevel::Info,
            pass,
            fail,
            avg_secs: 0.0,
        });

        let conn = ConnectParams {
            probe: req.probe.clone(),
            chip_name: req.chip_name.clone(),
            protocol: req.protocol,
            speed_khz: req.speed_khz,
            connect_mode: req.connect_mode,
        };

        loop {
            if self.cancel.load(Ordering::SeqCst) {
                break;
            }
            match cmd_rx.try_recv() {
                Ok(WorkerCmd::StopBatch) => break,
                Err(TryRecvError::Disconnected) => break,
                _ => {}
            }

            let target_present = self.probe_target_present(&conn);
            if waiting_detach {
                if !target_present {
                    waiting_detach = false;
                    self.log(LogLevel::Info, "[产线] 目标板已移开，等待下一块目标板接入…");
                    self.emit(WorkerEvent::Progress {
                        pct: 0.0,
                        stage_idx: 0,
                        stage_text: "等待下一块板".into(),
                        speed_kbs: None,
                    });
                    self.emit(WorkerEvent::BatchStatus {
                        banner: "已检测到板卡移开 · 等待下一块目标板接入…".into(),
                        level: LogLevel::Info,
                        pass,
                        fail,
                        avg_secs: if pass > 0 { total_secs / pass as f32 } else { 0.0 },
                    });
                }
                thread::sleep(Duration::from_millis(300));
                continue;
            }

            if !target_present {
                thread::sleep(Duration::from_millis(300));
                continue;
            }

            let seq = pass + fail + 1;
            self.log(
                LogLevel::Info,
                format!("[产线] 检测到第 #{} 块目标板接入，开始自动擦写与校验…", seq),
            );
            self.emit(WorkerEvent::Progress {
                pct: 0.02,
                stage_idx: 0,
                stage_text: format!("第 #{} 块：连接中", seq),
                speed_kbs: None,
            });
            self.emit(WorkerEvent::BatchStatus {
                banner: format!("检测到第 #{} 块目标板 · 正在自动擦写与校验…", seq),
                level: LogLevel::Warn,
                pass,
                fail,
                avg_secs: if pass > 0 { total_secs / pass as f32 } else { 0.0 },
            });

            match self.execute_flash_once(req, req.speed_khz, req.safe_single_buffer) {
                Ok((elapsed, bytes)) => {
                    pass += 1;
                    total_secs += elapsed as f32;
                    let avg = total_secs / pass as f32;
                    let rate = if elapsed > 0.05 && bytes > 0 {
                        Some((bytes as f64 / 1024.0) / elapsed)
                    } else {
                        None
                    };
                    let banner = format!("PASS #{} — 烧录校验通过（{:.2} s），请换下一块板", pass, elapsed);
                    self.log(LogLevel::Ok, format!("[产线] {}", banner));
                    self.emit(WorkerEvent::Progress {
                        pct: 1.0,
                        stage_idx: 5,
                        stage_text: format!("PASS #{} · 待换板", pass),
                        speed_kbs: rate,
                    });
                    self.emit(WorkerEvent::BatchStatus {
                        banner,
                        level: LogLevel::Ok,
                        pass,
                        fail,
                        avg_secs: avg,
                    });
                }
                Err(e) => {
                    fail += 1;
                    let banner = format!("FAIL #{} — {}（请检查接触后重新压下）", fail, e);
                    self.log(LogLevel::Error, format!("[产线] {}", banner));
                    self.emit(WorkerEvent::Progress {
                        pct: 0.0,
                        stage_idx: 0,
                        stage_text: format!("FAIL #{} · 烧录失败", fail),
                        speed_kbs: None,
                    });
                    self.emit(WorkerEvent::BatchStatus {
                        banner,
                        level: LogLevel::Error,
                        pass,
                        fail,
                        avg_secs: if pass > 0 { total_secs / pass as f32 } else { 0.0 },
                    });
                }
            }
            waiting_detach = true;
            thread::sleep(Duration::from_millis(400));
        }

        let avg = if pass > 0 { total_secs / pass as f32 } else { 0.0 };
        self.log(
            LogLevel::Warn,
            format!("[产线] 已停止连续烧录（本次 PASS {} / FAIL {}）", pass, fail),
        );
        self.emit(WorkerEvent::Progress {
            pct: 0.0,
            stage_idx: 0,
            stage_text: "已停止".into(),
            speed_kbs: None,
        });
        self.emit(WorkerEvent::BatchStatus {
            banner: format!("已停止连续烧录（PASS {} / FAIL {}）", pass, fail),
            level: LogLevel::Info,
            pass,
            fail,
            avg_secs: avg,
        });
        self.emit(WorkerEvent::BatchActive(false));
    }

    fn probe_target_present(&self, conn: &ConnectParams) -> bool {
        let lister = Lister::new();
        let Ok(mut probe) = lister.open(conn.probe.clone()) else {
            return false;
        };
        let _ = probe.select_protocol(conn.protocol.to_wire());
        let _ = probe.set_speed(conn.speed_khz.min(1000));
        let selector = TargetSelector::Unspecified(conn.chip_name.clone());
        match conn.connect_mode {
            ConnectMode::UnderReset => probe
                .attach_under_reset_with_registry(selector, Permissions::default(), &self.registry)
                .is_ok(),
            _ => probe
                .attach_with_registry(selector, Permissions::default(), &self.registry)
                .is_ok(),
        }
    }
}

fn download_by_ext(
    session: &mut Session,
    path: &Path,
    bin_base_addr: Option<u64>,
    opts: DownloadOptions<'_>,
) -> Result<()> {
    let ext = path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();

    match ext.as_str() {
        "hex" | "ihex" => {
            download_file_with_options(session, path, HexLoader, opts)?;
        }
        "bin" => {
            let bin_opts = BinOptions {
                base_address: bin_base_addr,
                skip: 0,
            };
            download_file_with_options(session, path, BinLoader(bin_opts), opts)?;
        }
        "elf" | "axf" => {
            download_file_with_options(session, path, ElfLoader(ElfOptions::default()), opts)?;
        }
        "uf2" => {
            download_file_with_options(session, path, Uf2Loader, opts)?;
        }
        _ => bail!("不支持的固件格式 .{}（支持 .hex / .bin / .elf / .axf / .uf2）", ext),
    }
    Ok(())
}

fn stm32_dev_id_info(dev_id: u32) -> Option<(&'static str, u64)> {
    match dev_id {
        // STM32L4
        0x435 => Some(("STM32L431", 0x1FFF_75E0)),
        0x415 => Some(("STM32L476", 0x1FFF_75E0)),
        0x461 => Some(("STM32L496", 0x1FFF_75E0)),
        0x462 => Some(("STM32L451", 0x1FFF_75E0)),
        0x464 => Some(("STM32L412", 0x1FFF_75E0)),
        0x470 => Some(("STM32L4R5", 0x1FFF_75E0)),
        // STM32F1
        0x410 | 0x412 | 0x414 | 0x430 => Some(("STM32F103", 0x1FFF_F7E0)),
        0x418 => Some(("STM32F107", 0x1FFF_F7E0)),
        0x420 | 0x428 => Some(("STM32F100", 0x1FFF_F7E0)),
        // STM32F4
        0x413 => Some(("STM32F407", 0x1FFF_7A22)),
        0x419 => Some(("STM32F429", 0x1FFF_7A22)),
        0x423 | 0x433 => Some(("STM32F401", 0x1FFF_7A22)),
        0x431 => Some(("STM32F411", 0x1FFF_7A22)),
        0x421 => Some(("STM32F446", 0x1FFF_7A22)),
        0x434 => Some(("STM32F469", 0x1FFF_7A22)),
        // STM32G4
        0x468 => Some(("STM32G431", 0x1FFF_75E0)),
        0x469 => Some(("STM32G474", 0x1FFF_75E0)),
        // STM32F0 / G0 / L0
        0x440 | 0x444 | 0x445 | 0x448 | 0x442 => Some(("STM32F030", 0x1FFF_F7CC)),
        0x460 => Some(("STM32G070", 0x1FFF_75E0)),
        0x466 => Some(("STM32G030", 0x1FFF_75E0)),
        0x467 => Some(("STM32G0B1", 0x1FFF_75E0)),
        0x417 | 0x425 | 0x447 => Some(("STM32L051", 0x1FF8_007C)),
        // STM32F7 / H7
        0x449 => Some(("STM32F746", 0x1FF0_F442)),
        0x451 => Some(("STM32F767", 0x1FF0_F442)),
        0x450 => Some(("STM32H743", 0x1FF1_E880)),
        _ => None,
    }
}

fn stm32_flash_size_letter(flash_kb: u32) -> Option<char> {
    match flash_kb {
        16 => Some('4'),
        32 => Some('6'),
        64 => Some('8'),
        128 => Some('B'),
        192 => Some('Z'),
        256 => Some('C'),
        384 => Some('D'),
        512 => Some('E'),
        768 => Some('F'),
        1024 => Some('G'),
        1536 => Some('H'),
        2048 => Some('I'),
        _ => None,
    }
}

fn pick_stm32_target(registry: &Registry, _dev_id: u32, prefix: &str, flash_kb: u32) -> Option<String> {
    let size_ch = stm32_flash_size_letter(flash_kb);
    // 优先匹配精确前缀 + 常见封装字母 + 容量字母（如 STM32L431CC / STM32F407VG / STM32F103C8）
    if let Some(ch) = size_ch {
        for pkg in ['C', 'R', 'V', 'Z', 'K', 'T', 'I'] {
            let cand = format!("{}{}{}", prefix, pkg, ch);
            if let Ok(target) = registry.get_target_by_name(&cand) {
                return Some(target.name);
            }
        }
    }
    // 兜底：在注册表搜索该前缀的第一个匹配目标
    let matches = registry.search_chips(prefix);
    matches.into_iter().next()
}

pub fn build_retry_ladder(start_khz: u32, start_single_buf: bool) -> Vec<(u32, bool)> {
    let mut steps = vec![(start_khz, start_single_buf)];
    for &s in &[1000u32, 500, 200, 100] {
        if s < start_khz {
            steps.push((s, true));
        }
    }
    if steps.len() == 1 && !start_single_buf {
        steps.push((start_khz, true));
    }
    steps.truncate(4);
    steps
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pack_import;

    #[test]
    fn test_retry_ladder() {
        assert_eq!(
            build_retry_ladder(4000, false),
            vec![(4000, false), (1000, true), (500, true), (200, true)]
        );
        assert_eq!(
            build_retry_ladder(1000, false),
            vec![(1000, false), (500, true), (200, true), (100, true)]
        );
        assert_eq!(
            build_retry_ladder(100, false),
            vec![(100, false), (100, true)]
        );
    }

    #[test]
    fn test_stm32_idcode_matching() {
        let (reg, _) = pack_import::build_registry();
        let (p1, _) = stm32_dev_id_info(0x435).unwrap();
        assert_eq!(pick_stm32_target(&reg, 0x435, p1, 256).as_deref(), Some("STM32L431CC"));
        assert_eq!(pick_stm32_target(&reg, 0x435, p1, 128).as_deref(), Some("STM32L431CB"));

        let (p2, _) = stm32_dev_id_info(0x413).unwrap();
        assert_eq!(pick_stm32_target(&reg, 0x413, p2, 1024).as_deref(), Some("STM32F407VG"));

        // 也验证内嵌的 HC32F460 / HC32F4A0 / CH32F2 均已内置
        assert!(reg.get_target_by_name("HC32F460JEUA").is_ok());
        assert!(reg.get_target_by_name("HC32F4A0SGTB").is_ok());
        assert!(reg.get_target_by_name("CH32F203C8").is_ok());
    }
}
