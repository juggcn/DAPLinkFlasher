use std::path::PathBuf;

use probe_rs::probe::{DebugProbeInfo, DebugProbeSelector, WireProtocol};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AppTab {
    Flash,
    Packs,
    Rtt,
    Batch,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConnectMode {
    Auto,
    Normal,
    UnderReset,
}

impl ConnectMode {
    pub fn label(self) -> &'static str {
        match self {
            ConnectMode::Auto => "自动回退（推荐）",
            ConnectMode::Normal => "常规连接 (Attach)",
            ConnectMode::UnderReset => "复位下连接 (Under-Reset)",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProtocolChoice {
    Swd,
    Jtag,
}

impl ProtocolChoice {
    pub fn to_wire(self) -> WireProtocol {
        match self {
            ProtocolChoice::Swd => WireProtocol::Swd,
            ProtocolChoice::Jtag => WireProtocol::Jtag,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            ProtocolChoice::Swd => "SWD（推荐）",
            ProtocolChoice::Jtag => "JTAG",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogLevel {
    Info,
    Ok,
    Warn,
    Error,
}

#[derive(Debug, Clone)]
pub struct LogEntry {
    pub time: String,
    pub level: LogLevel,
    pub text: String,
}

#[derive(Debug, Clone)]
pub struct ProbeItem {
    pub display: String,
    pub selector: DebugProbeSelector,
}

impl ProbeItem {
    pub fn from_info(info: &DebugProbeInfo) -> Self {
        let sn_label = info
            .serial_number
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("无序列号");
        let display = format!(
            "{}  ({:04X}:{:04X} · {})",
            info.identifier, info.vendor_id, info.product_id, sn_label
        );
        Self {
            display,
            selector: info.into(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct ChipEntry {
    pub vendor: String,
    pub series: String,
    pub name: String,
    pub core: String,
    pub flash_base: u64,
    pub flash_size: u64,
    pub ram_base: u64,
    pub ram_size: u64,
    pub sector_summary: String,
    pub source: String,
}

impl ChipEntry {
    pub fn flash_text(&self) -> String {
        if self.flash_size == 0 {
            return "未知".into();
        }
        format!("0x{:08X} · {}", self.flash_base, format_size(self.flash_size))
    }

    pub fn ram_text(&self) -> String {
        if self.ram_size == 0 {
            return "未知".into();
        }
        format!("0x{:08X} · {}", self.ram_base, format_size(self.ram_size))
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UserPackRecord {
    pub key: String,
    pub vendor: String,
    pub family_names: Vec<String>,
    pub yaml_files: Vec<String>,
    pub chip_count: usize,
    pub source_file: String,
    pub imported_at: String,
}

#[derive(Debug, Clone)]
pub struct FlashRequest {
    pub probe: DebugProbeSelector,
    pub chip_name: String,
    pub protocol: ProtocolChoice,
    pub speed_khz: u32,
    pub connect_mode: ConnectMode,
    pub firmware_path: PathBuf,
    pub bin_base_addr: Option<u64>,
    pub preverify: bool,
    pub chip_erase: bool,
    pub verify: bool,
    pub reset_after: bool,
    pub safe_single_buffer: bool,
}

#[derive(Debug, Clone)]
pub struct ConnectParams {
    pub probe: DebugProbeSelector,
    pub chip_name: String,
    pub protocol: ProtocolChoice,
    pub speed_khz: u32,
    pub connect_mode: ConnectMode,
}

#[derive(Debug, Clone)]
pub struct ReadbackRequest {
    pub conn: ConnectParams,
    pub address: u64,
    pub size: u64,
    pub output_path: PathBuf,
}

#[derive(Debug, Clone)]
pub enum WorkerCmd {
    RefreshProbes,
    AutoDetect {
        probe: DebugProbeSelector,
        protocol: ProtocolChoice,
        speed_khz: u32,
    },
    TestConnect(ConnectParams),
    Flash(FlashRequest),
    EraseChip(ConnectParams),
    Readback(ReadbackRequest),
    ResetRun(ConnectParams),
    StartRtt(ConnectParams),
    StopRtt,
    StartBatch(FlashRequest),
    StopBatch,
    ReloadRegistry,
}

#[derive(Debug, Clone)]
pub enum WorkerEvent {
    Probes(Vec<ProbeItem>),
    Log(LogLevel, String),
    Progress {
        pct: f32,
        stage_idx: usize,
        stage_text: String,
        speed_kbs: Option<f64>,
    },
    DetectedChip(String),
    ConnectedState(bool, String),
    Busy(bool),
    OperationDone {
        ok: bool,
        summary: String,
    },
    RttActive(bool),
    RttLine(String),
    BatchActive(bool),
    BatchStatus {
        banner: String,
        level: LogLevel,
        pass: u32,
        fail: u32,
        avg_secs: f32,
    },
}

pub fn format_size(bytes: u64) -> String {
    if bytes >= 1024 * 1024 && bytes % (1024 * 1024) == 0 {
        format!("{} MB", bytes / (1024 * 1024))
    } else if bytes >= 1024 {
        if bytes % 1024 == 0 {
            format!("{} KB", bytes / 1024)
        } else {
            format!("{:.1} KB", bytes as f64 / 1024.0)
        }
    } else {
        format!("{} B", bytes)
    }
}

pub fn parse_hex_or_dec_u64(input: &str) -> anyhow::Result<u64> {
    let raw = input.trim().replace('_', "");
    if raw.is_empty() {
        anyhow::bail!("BIN 起始地址不能为空");
    }
    let val = if let Some(hex) = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")) {
        u64::from_str_radix(hex, 16)
    } else {
        raw.parse::<u64>()
    }
    .map_err(|_| anyhow::anyhow!("BIN 起始地址格式无效：{}（示例：0x08000000）", input))?;
    if val > u32::MAX as u64 {
        anyhow::bail!("BIN 起始地址超出 32 位地址空间：{}", input);
    }
    Ok(val)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_address() {
        assert_eq!(parse_hex_or_dec_u64("0x08000000").unwrap(), 0x0800_0000);
        assert_eq!(parse_hex_or_dec_u64("0X0800_4000").unwrap(), 0x0800_4000);
        assert_eq!(parse_hex_or_dec_u64("0").unwrap(), 0);
        assert!(parse_hex_or_dec_u64("").is_err());
        assert!(parse_hex_or_dec_u64("0xGGGG").is_err());
        assert!(parse_hex_or_dec_u64("0x100000000").is_err());
    }

    #[test]
    fn test_format_size() {
        assert_eq!(format_size(512), "512 B");
        assert_eq!(format_size(64 * 1024), "64 KB");
        assert_eq!(format_size(2 * 1024 * 1024), "2 MB");
    }
}
