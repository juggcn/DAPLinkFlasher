# -*- coding: utf-8 -*-
"""芯片库：合并加载内置 targets/chips.json 与用户导入的 user_packs/chips.json，
并负责把对应器件包注册给 pyOCD。"""
import json
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Set

from . import pack_importer
from .paths import chips_json, packs_dir, user_chips_json, user_packs_dir


@dataclass(frozen=True)
class Chip:
    vendor: str
    series: str
    part: str
    pack: str
    flash_base: int
    flash_size: int
    ram_base: int
    ram_size: int
    algo: str
    source: str = "builtin"   # "builtin" | "user"

    @property
    def target_name(self) -> str:
        """pyOCD 的 target 名：型号小写，非字母数字（如 AT32 的 '-'）换成下划线。"""
        from pyocd.target import normalise_target_type_name

        return normalise_target_type_name(self.part)

    @property
    def flash_end(self) -> int:
        return self.flash_base + self.flash_size

    @property
    def capacity_text(self) -> str:
        return "Flash %s / RAM %s" % (kb(self.flash_size), kb(self.ram_size))

    @property
    def base_text(self) -> str:
        return "0x%08X" % self.flash_base


def kb(n: int) -> str:
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return "%d MB" % (n // (1024 * 1024))
    if n % 1024 == 0:
        return "%d KB" % (n // 1024)
    return "%d B" % n


def _chip_from_dict(item: Dict, default_source: str) -> Chip:
    return Chip(
        vendor=item["vendor"],
        series=item["series"],
        part=item["part"],
        pack=item["pack"],
        flash_base=int(item["flash_base"]),
        flash_size=int(item["flash_size"]),
        ram_base=int(item["ram_base"]),
        ram_size=int(item["ram_size"]),
        algo=item["algo"],
        source=item.get("source") or default_source,
    )


class ChipLibrary:
    def __init__(self) -> None:
        self.chips: List[Chip] = []
        self._builtin_registered = False
        self._registered_user_packs: Dict[str, Set[str]] = {}
        self.reload(register=False)

    # ---- 加载 / 重载 ----
    def reload(self, register: bool = True) -> None:
        """重新加载内置芯片表与用户导入芯片表；用户包中同型号优先覆盖内置项。"""
        with open(chips_json(), "r", encoding="utf-8") as f:
            builtin_raw = json.load(f)

        merged: Dict[str, Chip] = {}
        for item in builtin_raw:
            c = _chip_from_dict(item, "builtin")
            merged[c.part.lower()] = c

        uc_path = user_chips_json()
        if os.path.isfile(uc_path):
            try:
                with open(uc_path, "r", encoding="utf-8") as f:
                    user_raw = json.load(f)
                if isinstance(user_raw, list):
                    updir = user_packs_dir()
                    for item in user_raw:
                        pack_key = item.get("pack", "")
                        if not os.path.isdir(os.path.join(updir, pack_key)):
                            continue
                        c = _chip_from_dict(item, "user")
                        merged[c.part.lower()] = c
            except Exception:
                pass

        self.chips = sorted(merged.values(), key=lambda c: (c.vendor, c.series, c.part))
        if register:
            self.register_packs()

    # ---- 用户扩展包导入与管理 ----
    def import_pack(self, source_path: str) -> pack_importer.ImportedPack:
        """导入外部 .pack / .zip / 目录，刷新型号表并即时注册到 pyOCD。"""
        result = pack_importer.import_pack(source_path)
        # 若覆盖已有用户包，先清掉旧包注册过的 target，确保新版本能写入 pyOCD TARGET 表
        self._unregister_user_pack_targets(result.pack_key)
        self.reload(register=True)
        return result

    def remove_user_pack(self, pack_key: str) -> int:
        """删除一个用户扩展包，刷新型号表并清理其 target 注册。"""
        removed = pack_importer.remove_user_pack(pack_key)
        self._unregister_user_pack_targets(pack_key)
        self.reload(register=True)
        return removed

    def user_packs(self) -> List[Dict]:
        return pack_importer.list_user_packs()

    # ---- 查询 ----
    def vendors(self) -> List[str]:
        """固定展示顺序：ST → 小华 → 雅特力 → 沁恒 → 其余扩展厂商按名称排序。"""
        order = [
            "ST 意法半导体", "HDSC 小华半导体", "AT 雅特力", "WCH 沁恒",
            "GD 兆易创新", "APM32 极海", "MM32 灵动微", "N32 国民技术",
            "CW32 武汉芯源", "PY32 普冉",
        ]
        present = _ordered_unique([c.vendor for c in self.chips])
        head = [v for v in order if v in present]
        tail = sorted(v for v in present if v not in head)
        return head + tail

    def series(self, vendor: str) -> List[str]:
        return _ordered_unique([c.series for c in self.chips if c.vendor == vendor])

    def parts(self, vendor: str, series: str) -> List[Chip]:
        return [c for c in self.chips if c.vendor == vendor and c.series == series]

    def find(self, vendor: str, series: str, part: str) -> Optional[Chip]:
        for c in self.chips:
            if c.vendor == vendor and c.series == series and c.part == part:
                return c
        return None

    def by_name(self, part: str) -> Optional[Chip]:
        low = part.lower()
        for c in self.chips:
            if c.part.lower() == low:
                return c
        return None

    # ---- pyOCD 注册 ----
    def register_packs(self) -> int:
        """把所有内置包与用户扩展包注册进 pyOCD 的 TARGET 表，返回本次新注册的包数量。"""
        from pyocd.target import TARGET
        from pyocd.target.pack import pack_target

        count = 0
        if not self._builtin_registered:
            builtin_keys = _ordered_unique([c.pack for c in self.chips if c.source == "builtin"])
            bpaths = [os.path.join(packs_dir(), p) for p in builtin_keys]
            bpaths = [p for p in bpaths if os.path.isdir(p)]
            if bpaths:
                pack_target.PackTargets.populate_targets_from_pack(bpaths)
                count += len(bpaths)
            self._builtin_registered = True

        user_keys = _ordered_unique([c.pack for c in self.chips if c.source == "user"])
        updir = user_packs_dir()
        for key in user_keys:
            if key in self._registered_user_packs:
                continue
            p = os.path.join(updir, key)
            if not os.path.isdir(p):
                continue
            before = set(TARGET.keys())
            pack_target.PackTargets.populate_targets_from_pack([p])
            added = set(TARGET.keys()) - before
            self._registered_user_packs[key] = added
            count += 1
        return count

    def _unregister_user_pack_targets(self, pack_key: str) -> None:
        added = self._registered_user_packs.pop(pack_key, None)
        if not added:
            return
        try:
            from pyocd.target import TARGET

            for tname in added:
                TARGET.pop(tname, None)
        except Exception:
            pass

    def ensure_target(self, chip: Chip) -> None:
        from pyocd.target import TARGET

        self.register_packs()
        if chip.target_name not in TARGET:
            raise RuntimeError("型号 %s 未在器件包中注册（缺少 %s）" % (chip.part, chip.pack))


def _ordered_unique(items: List[str]) -> List[str]:
    seen: Dict[str, bool] = {}
    out = []
    for i in items:
        if i not in seen:
            seen[i] = True
            out.append(i)
    return out
