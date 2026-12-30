use std::fs;
use std::path::{Path, PathBuf};

fn is_writable_dir(dir: &Path) -> bool {
    if fs::create_dir_all(dir).is_err() {
        return false;
    }
    let probe = dir.join(".write_probe");
    match fs::write(&probe, b"") {
        Ok(()) => {
            let _ = fs::remove_file(&probe);
            true
        }
        Err(_) => false,
    }
}

fn fallback_data_root() -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        if let Ok(base) = std::env::var("LOCALAPPDATA") {
            return PathBuf::from(base).join("ProbeFlasher");
        }
    }
    if let Ok(xdg) = std::env::var("XDG_DATA_HOME") {
        if !xdg.trim().is_empty() {
            return PathBuf::from(xdg).join("ProbeFlasher");
        }
    }
    if let Ok(home) = std::env::var("HOME").or_else(|_| std::env::var("USERPROFILE")) {
        return PathBuf::from(home).join(".local").join("share").join("ProbeFlasher");
    }
    std::env::temp_dir().join("ProbeFlasher")
}

/// 扩展包目录：优先放在可执行文件同级的 `user_packs/`（便携绿色版），若不可写则自动回退到用户数据目录。
pub fn user_packs_root() -> PathBuf {
    if let Ok(custom) = std::env::var("PROBE_FLASHER_PACKS_DIR") {
        if !custom.trim().is_empty() {
            let p = PathBuf::from(custom);
            let _ = fs::create_dir_all(&p);
            return p;
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            let primary = parent.join("user_packs");
            if is_writable_dir(&primary) {
                return primary;
            }
        }
    }
    let fb = fallback_data_root().join("user_packs");
    let _ = fs::create_dir_all(&fb);
    fb
}

pub fn user_yaml_dir() -> PathBuf {
    let dir = user_packs_root().join("targets");
    let _ = fs::create_dir_all(&dir);
    dir
}

pub fn user_manifest_path() -> PathBuf {
    user_packs_root().join("manifest.json")
}
