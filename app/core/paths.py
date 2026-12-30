# -*- coding: utf-8 -*-
"""路径解析：兼容源码运行与 PyInstaller 打包后的单文件运行。"""
import os
import sys


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def app_dir() -> str:
    """app 包所在目录（打包后指向解包出来的临时目录）。"""
    if is_frozen():
        return os.path.join(getattr(sys, "_MEIPASS"), "app")
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def runtime_root() -> str:
    """程序运行根目录（打包后为 exe 同目录，源码运行为仓库根目录）。"""
    if is_frozen():
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def targets_dir() -> str:
    return os.path.join(app_dir(), "targets")


def packs_dir() -> str:
    return os.path.join(targets_dir(), "packs")


def chips_json() -> str:
    return os.path.join(targets_dir(), "chips.json")


def _fallback_data_root() -> str:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "DAPLinkFlasher")
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "DAPLinkFlasher")


def _ensure_writable_dir(primary: str, fallback: str) -> str:
    for cand in (primary, fallback):
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("")
            os.remove(probe)
            return cand
        except OSError:
            continue
    os.makedirs(fallback, exist_ok=True)
    return fallback


def user_data_dir() -> str:
    """用户导入的芯片包存储根目录：优先放程序同级 user_packs（便携），不可写时回退到用户数据目录。"""
    override = os.environ.get("DAPLINK_USER_PACKS_DIR", "").strip()
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    primary = os.path.join(runtime_root(), "user_packs")
    fallback = os.path.join(_fallback_data_root(), "user_packs")
    return _ensure_writable_dir(primary, fallback)


def user_packs_dir() -> str:
    d = os.path.join(user_data_dir(), "packs")
    os.makedirs(d, exist_ok=True)
    return d


def user_chips_json() -> str:
    return os.path.join(user_data_dir(), "chips.json")


def user_manifest_json() -> str:
    return os.path.join(user_data_dir(), "manifest.json")


def log_dir() -> str:
    """日志放在 exe 同目录，便于现场排查。"""
    primary = os.path.join(runtime_root(), "logs")
    fallback = os.path.join(_fallback_data_root(), "logs")
    return _ensure_writable_dir(primary, fallback)
