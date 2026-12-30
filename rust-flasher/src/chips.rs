use std::collections::{BTreeMap, HashSet};

use probe_rs::config::Registry;
use probe_rs_target::{MemoryRegion, RawFlashAlgorithm};

use crate::models::{ChipEntry, UserPackRecord, format_size};
use crate::pack_import::{self, infer_vendor_name};

pub struct ChipCatalog {
    pub entries: Vec<ChipEntry>,
    pub user_packs: Vec<UserPackRecord>,
    vendors_cache: Vec<String>,
}

impl ChipCatalog {
    pub fn load() -> (Self, Registry) {
        let (registry, user_packs) = pack_import::build_registry();
        let catalog = Self::from_registry(&registry, user_packs);
        (catalog, registry)
    }

    pub fn from_registry(registry: &Registry, user_packs: Vec<UserPackRecord>) -> Self {
        let user_families: HashSet<String> = user_packs
            .iter()
            .flat_map(|p| p.family_names.iter().cloned())
            .collect();

        let mut dedup: BTreeMap<String, ChipEntry> = BTreeMap::new();

        for fam in registry.families() {
            let is_user = user_families.contains(&fam.name);
            let vendor = infer_vendor_name(&fam.name);
            let series = fam.name.clone();
            let algos = &fam.flash_algorithms;

            for variant in &fam.variants {
                let core = variant
                    .cores
                    .first()
                    .map(|c| format!("{:?}", c.core_type))
                    .unwrap_or_else(|| "Unknown".into());

                let (flash_base, flash_size) = pick_main_nvm(&variant.memory_map);
                let (ram_base, ram_size) = pick_main_ram(&variant.memory_map);
                let sector_summary = summarize_sectors(algos, flash_base);

                let entry = ChipEntry {
                    vendor: vendor.clone(),
                    series: series.clone(),
                    name: variant.name.clone(),
                    core,
                    flash_base,
                    flash_size,
                    ram_base,
                    ram_size,
                    sector_summary,
                    source: if is_user {
                        "用户扩展 .pack".into()
                    } else {
                        "probe-rs 内置".into()
                    },
                };
                // 同名型号用户扩展优先覆盖内置
                let key = variant.name.to_ascii_lowercase();
                if is_user || !dedup.contains_key(&key) {
                    dedup.insert(key, entry);
                }
            }
        }

        let mut entries: Vec<ChipEntry> = dedup.into_values().collect();
        entries.sort_by(|a, b| {
            a.vendor
                .cmp(&b.vendor)
                .then(a.series.cmp(&b.series))
                .then(a.name.cmp(&b.name))
        });

        let vendors_cache = build_ordered_vendors(&entries);
        Self {
            entries,
            user_packs,
            vendors_cache,
        }
    }

    pub fn vendors(&self) -> &[String] {
        &self.vendors_cache
    }

    pub fn series_for_vendor(&self, vendor: &str) -> Vec<String> {
        let mut seen = HashSet::new();
        let mut out = Vec::new();
        for e in &self.entries {
            if e.vendor == vendor && seen.insert(e.series.as_str()) {
                out.push(e.series.clone());
            }
        }
        out
    }

    pub fn parts_for(&self, vendor: &str, series: &str) -> Vec<&ChipEntry> {
        self.entries
            .iter()
            .filter(|e| e.vendor == vendor && e.series == series)
            .collect()
    }

    pub fn find_by_name(&self, name: &str) -> Option<&ChipEntry> {
        let low = name.to_ascii_lowercase();
        self.entries
            .iter()
            .find(|e| e.name.to_ascii_lowercase() == low)
    }

    pub fn search(&self, query: &str, limit: usize) -> Vec<&ChipEntry> {
        let q = query.trim().to_ascii_lowercase();
        if q.is_empty() {
            return Vec::new();
        }
        let mut exact_prefix = Vec::new();
        let mut contains = Vec::new();
        for e in &self.entries {
            let name_low = e.name.to_ascii_lowercase();
            if name_low.starts_with(&q) {
                exact_prefix.push(e);
            } else if name_low.contains(&q)
                || e.series.to_ascii_lowercase().contains(&q)
                || e.vendor.to_ascii_lowercase().contains(&q)
            {
                contains.push(e);
            }
        }
        exact_prefix.into_iter().chain(contains).take(limit).collect()
    }
}

fn build_ordered_vendors(entries: &[ChipEntry]) -> Vec<String> {
    let priority = [
        "ST 意法半导体",
        "HDSC 小华半导体",
        "AT 雅特力",
        "GD 兆易创新",
        "WCH 沁恒",
        "APM32 极海",
        "MM32 灵动微",
        "N32 国民技术",
        "CW32 武汉芯源",
        "PY32 普冉",
        "Nordic",
        "NXP 恩智浦",
        "Raspberry Pi",
        "Espressif 乐鑫",
        "Renesas 瑞萨",
        "TI 德州仪器",
        "Microchip",
        "Infineon 英飞凌",
    ];
    let present: HashSet<&str> = entries.iter().map(|e| e.vendor.as_str()).collect();
    let mut out: Vec<String> = priority
        .iter()
        .filter(|v| present.contains(**v))
        .map(|v| (*v).to_string())
        .collect();
    let mut rest: Vec<String> = present
        .into_iter()
        .filter(|v| !priority.contains(v))
        .map(|v| v.to_string())
        .collect();
    rest.sort();
    out.extend(rest);
    out
}

fn pick_main_nvm(map: &[MemoryRegion]) -> (u64, u64) {
    let mut cands: Vec<(bool, u64, u64)> = Vec::new();
    for r in map {
        if let MemoryRegion::Nvm(nvm) = r {
            let len = nvm.range.end.saturating_sub(nvm.range.start);
            if len == 0 {
                continue;
            }
            let is_boot = nvm.is_boot_memory();
            cands.push((is_boot, nvm.range.start, len));
        }
    }
    cands.sort_by(|a, b| b.0.cmp(&a.0).then(a.1.cmp(&b.1)));
    cands
        .first()
        .map(|(_, start, len)| (*start, *len))
        .unwrap_or((0, 0))
}

fn pick_main_ram(map: &[MemoryRegion]) -> (u64, u64) {
    let mut cands: Vec<(bool, u64, u64)> = Vec::new();
    for r in map {
        if let MemoryRegion::Ram(ram) = r {
            let len = ram.range.end.saturating_sub(ram.range.start);
            if len == 0 {
                continue;
            }
            cands.push((ram.is_boot_memory(), ram.range.start, len));
        }
    }
    cands.sort_by(|a, b| b.0.cmp(&a.0).then(b.2.cmp(&a.2)));
    cands
        .first()
        .map(|(_, start, len)| (*start, *len))
        .unwrap_or((0, 0))
}

fn summarize_sectors(algos: &[RawFlashAlgorithm], flash_base: u64) -> String {
    let algo = algos
        .iter()
        .find(|a| a.default && a.flash_properties.address_range.start == flash_base)
        .or_else(|| algos.iter().find(|a| a.default))
        .or_else(|| algos.first());
    let Some(algo) = algo else {
        return "未知".into();
    };
    let mut sizes: Vec<u64> = Vec::new();
    for s in &algo.flash_properties.sectors {
        if !sizes.contains(&s.size) {
            sizes.push(s.size);
        }
    }
    if sizes.is_empty() {
        format!("页 {}", format_size(algo.flash_properties.page_size as u64))
    } else {
        sizes
            .into_iter()
            .map(format_size)
            .collect::<Vec<_>>()
            .join(" / ")
    }
}
