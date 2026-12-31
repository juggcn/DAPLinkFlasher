use std::fs;
use std::path::Path;

use anyhow::{Context, Result, bail};
use chrono::Local;
use probe_rs::config::Registry;
use probe_rs_target::ChipFamily;

use crate::models::UserPackRecord;
use crate::paths;

fn sanitize_key(raw: &str) -> String {
    let s: String = raw
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = s.trim_matches(|c| matches!(c, '.' | '_' | '-'));
    if trimmed.is_empty() {
        "custom_pack".to_string()
    } else {
        trimmed.to_string()
    }
}

pub fn infer_vendor_name(family_name: &str) -> String {
    let up = family_name.to_uppercase();
    if up.starts_with("STM32") || up.contains("STMICRO") {
        "ST 意法半导体".into()
    } else if up.starts_with("HC32") || up.contains("HDSC") {
        "HDSC 小华半导体".into()
    } else if up.starts_with("AT32") || up.contains("ARTERY") {
        "AT 雅特力".into()
    } else if up.starts_with("GD32") || up.contains("GIGADEVICE") {
        "GD 兆易创新".into()
    } else if up.starts_with("CH32") || up.starts_with("WCH") {
        "WCH 沁恒".into()
    } else if up.starts_with("APM32") || up.contains("GEEHY") {
        "APM32 极海".into()
    } else if up.starts_with("MM32") || up.contains("MINDMOTION") {
        "MM32 灵动微".into()
    } else if up.starts_with("N32") || up.contains("NATIONS") {
        "N32 国民技术".into()
    } else if up.starts_with("CW32") {
        "CW32 武汉芯源".into()
    } else if up.starts_with("PY32") || up.contains("PUYA") {
        "PY32 普冉".into()
    } else if up.starts_with("NRF") || up.contains("NORDIC") {
        "Nordic".into()
    } else if up.starts_with("LPC") || up.starts_with("MIMX") || up.starts_with("MCX") || up.contains("NXP") {
        "NXP 恩智浦".into()
    } else if up.starts_with("RP20") || up.starts_with("RP23") {
        "Raspberry Pi".into()
    } else if up.starts_with("ESP32") {
        "Espressif 乐鑫".into()
    } else if up.starts_with("RA") && up.len() >= 3 && up.as_bytes()[2].is_ascii_digit() {
        "Renesas 瑞萨".into()
    } else if up.starts_with("SAM") || up.starts_with("ATSAM") || up.starts_with("PIC32") {
        "Microchip".into()
    } else if up.starts_with("MSP") || up.starts_with("TM4C") || up.starts_with("CC26") || up.starts_with("CC13") {
        "TI 德州仪器".into()
    } else if up.starts_with("XMC") || up.starts_with("CY8C") || up.starts_with("PSOC") {
        "Infineon 英飞凌".into()
    } else {
        "其他厂商".into()
    }
}

pub fn load_manifest() -> Vec<UserPackRecord> {
    let path = paths::user_manifest_path();
    let Ok(text) = fs::read_to_string(&path) else {
        return Vec::new();
    };
    let records: Vec<UserPackRecord> = serde_json::from_str(&text).unwrap_or_default();
    let yaml_dir = paths::user_yaml_dir();
    records
        .into_iter()
        .filter(|r| {
            r.yaml_files
                .iter()
                .any(|f| yaml_dir.join(f).is_file())
        })
        .collect()
}

fn save_manifest(records: &[UserPackRecord]) -> Result<()> {
    let path = paths::user_manifest_path();
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("json.tmp");
    let json = serde_json::to_string_pretty(records)?;
    fs::write(&tmp, json)?;
    fs::rename(&tmp, &path)?;
    Ok(())
}

/// 导入 Keil CMSIS-Pack（.pack / .zip 文件或已解压目录），使用官方 target-gen 转为 probe-rs YAML 并校验后持久保存。
pub fn import_cmsis_pack(source: &Path) -> Result<UserPackRecord> {
    if !source.exists() {
        bail!("文件或目录不存在：{}", source.display());
    }

    let mut families: Vec<ChipFamily> = Vec::new();
    if source.is_dir() {
        target_gen::generate::visit_dirs(source, &mut families)
            .with_context(|| format!("解析器件包目录失败：{}", source.display()))?;
    } else {
        target_gen::generate::visit_file(source, &mut families)
            .with_context(|| format!("解析 .pack 压缩包失败：{}", source.display()))?;
    }

    // 清理雅特力等厂商带前导 '-' 的型号名，并过滤空族
    for fam in &mut families {
        for variant in &mut fam.variants {
            if variant.name.starts_with('-') {
                variant.name = variant.name.trim_start_matches('-').trim().to_string();
            }
        }
    }
    families.retain(|f| !f.variants.is_empty());

    if families.is_empty() {
        bail!("未在包内找到可用的芯片目标与 Flash 算法（.FLM），请确认选择的是 MCU 器件支持包（DFP）");
    }

    let source_name = source
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("custom.pack")
        .to_string();
    let stem = source
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("custom_pack");
    let pack_key = sanitize_key(stem);

    // 预先序列化并校验每一个 YAML 都能被 probe-rs Registry 正确加载
    let mut test_reg = Registry::new();
    let mut serialized: Vec<(String, String)> = Vec::new();
    let mut family_names = Vec::new();
    let mut chip_count = 0usize;

    for (idx, fam) in families.iter().enumerate() {
        let yaml = target_gen::commands::elf::serialize_to_yaml_string(fam)
            .with_context(|| format!("序列化芯片族 {} 失败", fam.name))?;
        test_reg
            .add_target_family_from_yaml(&yaml)
            .with_context(|| format!("probe-rs 校验目标族 {} 失败", fam.name))?;
        let fname = format!("{}_{}_{}.yaml", pack_key, idx, sanitize_key(&fam.name));
        family_names.push(fam.name.clone());
        chip_count += fam.variants.len();
        serialized.push((fname, yaml));
    }

    // 先删掉同 key 的旧 YAML 文件再落盘
    let mut manifest = load_manifest();
    let yaml_dir = paths::user_yaml_dir();
    if let Some(old) = manifest.iter().find(|r| r.key == pack_key) {
        for f in &old.yaml_files {
            let _ = fs::remove_file(yaml_dir.join(f));
        }
    }
    manifest.retain(|r| r.key != pack_key);

    let mut yaml_files = Vec::new();
    for (fname, content) in serialized {
        fs::write(yaml_dir.join(&fname), content)?;
        yaml_files.push(fname);
    }

    let vendor = family_names
        .first()
        .map(|f| infer_vendor_name(f))
        .unwrap_or_else(|| "自定义厂商".into());

    let record = UserPackRecord {
        key: pack_key,
        vendor,
        family_names,
        yaml_files,
        chip_count,
        source_file: source_name,
        imported_at: Local::now().format("%Y-%m-%d %H:%M:%S").to_string(),
    };
    manifest.push(record.clone());
    manifest.sort_by(|a, b| a.vendor.cmp(&b.vendor).then(a.key.cmp(&b.key)));
    save_manifest(&manifest)?;
    Ok(record)
}

pub fn remove_user_pack(key: &str) -> Result<usize> {
    let mut manifest = load_manifest();
    let yaml_dir = paths::user_yaml_dir();
    let mut removed_chips = 0usize;
    manifest.retain(|r| {
        if r.key == key {
            removed_chips += r.chip_count;
            for f in &r.yaml_files {
                let _ = fs::remove_file(yaml_dir.join(f));
            }
            false
        } else {
            true
        }
    });
    save_manifest(&manifest)?;
    Ok(removed_chips)
}

const EXTRA_BUILTIN_YAMLS: &[&str] = &[
    include_str!("../builtin_targets/HC32F460.yaml"),
    include_str!("../builtin_targets/HC32F4A0.yaml"),
    include_str!("../builtin_targets/CH32F2.yaml"),
];

/// 构建完整 probe-rs Registry：内置 3,000+ 目标 + 内嵌国产包（HC32/CH32F2）+ 用户导入的扩展 YAML 目标。
pub fn build_registry() -> (Registry, Vec<UserPackRecord>) {
    let mut reg = Registry::from_builtin_families();
    for yaml in EXTRA_BUILTIN_YAMLS {
        let _ = reg.add_target_family_from_yaml(yaml);
    }
    let manifest = load_manifest();
    let yaml_dir = paths::user_yaml_dir();
    for rec in &manifest {
        for f in &rec.yaml_files {
            if let Ok(yaml) = fs::read_to_string(yaml_dir.join(f)) {
                let _ = reg.add_target_family_from_yaml(&yaml);
            }
        }
    }
    (reg, manifest)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::chips::ChipCatalog;
    use std::path::PathBuf;

    #[test]
    fn test_builtin_catalog_and_real_pack_import_roundtrip() {
        let tmp = std::env::temp_dir().join(format!("probe_flasher_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        // SAFETY: single-threaded test env var override scoped to this test
        unsafe {
            std::env::set_var("PROBE_FLASHER_PACKS_DIR", &tmp);
        }

        // 1. 验证 probe-rs 内置库至少有上千款型号，且可搜索 STM32F407
        let (base_cat, _) = ChipCatalog::load();
        assert!(
            base_cat.entries.len() > 1000,
            "builtin catalog too small: {}",
            base_cat.entries.len()
        );
        assert!(
            !base_cat.search("STM32F407", 5).is_empty(),
            "STM32F407 not found in builtin catalog"
        );

        // 2. 用仓库里真实的 AT32F425 器件包测试运行时导入 -> 校验 -> 热重载 -> 删除
        let sample_pack = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("app")
            .join("targets")
            .join("packs")
            .join("AT32F425");
        if sample_pack.is_dir() {
            let rec = import_cmsis_pack(&sample_pack).expect("AT32F425 pack import failed");
            assert!(rec.chip_count >= 10, "expected >=10 AT32F425 chips, got {}", rec.chip_count);
            assert_eq!(rec.vendor, "AT 雅特力");

            let (cat2, reg2) = ChipCatalog::load();
            assert!(cat2.find_by_name("AT32F425C8T7").is_some());
            assert!(reg2.get_target_by_name("AT32F425C8T7").is_ok());

            let removed = remove_user_pack(&rec.key).expect("remove_user_pack failed");
            assert_eq!(removed, rec.chip_count);
            assert!(load_manifest().is_empty());
        }

        let _ = fs::remove_dir_all(&tmp);
    }
}
