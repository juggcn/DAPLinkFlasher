# -*- coding: utf-8 -*-
"""CMSIS-Pack（.pack / .zip / 解压目录）运行时导入与管理。

核心思路：
  各芯片厂商发布的 Keil .pack 文件本质是 ZIP 包，内含 .pdsc 器件描述和 .FLM 烧录算法。
  导入时只提取 .pdsc 和实际用到的 .FLM 到 user_packs/packs/<pack_key>/（体积从几十 MB 缩到几十 KB），
  自动修补常见的 PDSC 坑（算法 RAM 限制、雅特力前导减号），验证算法可解析后再写入 user_packs/chips.json。
"""
import json
import os
import posixpath
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from . import paths


class PackImportError(Exception):
    """芯片包格式不支持或导入失败时抛出。"""


@dataclass(frozen=True)
class ImportedPack:
    pack_key: str
    vendor: str
    name: str
    version: str
    chip_count: int
    algo_count: int
    source_file: str
    imported_at: str
    replaced: bool = False


# 常见 MCU 厂商标识 -> 界面友好中文名（匹配前会去掉 Dvendor 尾部的 ":编号"）
_VENDOR_ALIASES = {
    "stmicroelectronics": "ST 意法半导体",
    "st": "ST 意法半导体",
    "hdsc": "HDSC 小华半导体",
    "xhsc": "HDSC 小华半导体",
    "arterytek": "AT 雅特力",
    "artery": "AT 雅特力",
    "wch": "WCH 沁恒",
    "gigadevice": "GD 兆易创新",
    "mindmotion": "MM32 灵动微",
    "geehy": "APM32 极海",
    "nations": "N32 国民技术",
    "whxy": "CW32 武汉芯源",
    "cw32": "CW32 武汉芯源",
    "puya": "PY32 普冉",
    "nxp": "NXP 恩智浦",
    "nordicsemiconductor": "Nordic",
    "texas instruments": "TI 德州仪器",
    "texasinstruments": "TI 德州仪器",
    "infineon": "Infineon 英飞凌",
    "renesas": "Renesas 瑞萨",
    "microchip": "Microchip",
    "atmel": "Microchip",
    "nuvoton": "Nuvoton 新唐",
    "holtek": "Holtek 合泰",
    "essemi": "ES32 东软载波",
    "hk32": "HK32 航顺",
    "hangshun": "HK32 航顺",
    "chipsea": "Chipsea 芯海",
    "sinowealth": "SinoWealth 中颖",
    "cmsemicon": "CMS 中微半导",
    "fms": "FM33 复旦微",
    "fmsh": "FM33 复旦微",
}


def _strip_ns(root: ET.Element) -> None:
    """原地去掉 XML 元素名里的 {namespace} 前缀，兼容 CMSIS-Pack 1.2 ~ 1.7+。"""
    for elem in root.iter():
        if isinstance(elem.tag, str) and "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]


def _normalize_vendor(raw_dvendor: str, pkg_vendor: str, pkg_name: str) -> str:
    """把 PDSC 里的 Dvendor / vendor / pack名 映射成统一的界面显示厂商名。"""
    for cand in (raw_dvendor, pkg_vendor):
        cleaned = (cand or "").split(":", 1)[0].strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in _VENDOR_ALIASES:
            return _VENDOR_ALIASES[low]
        # 兼容带空格或 Inc./Ltd. 后缀的写法
        compact = re.sub(r"[^a-z0-9]", "", low)
        if compact in _VENDOR_ALIASES:
            return _VENDOR_ALIASES[compact]

    # Keil 打包的 DFP（vendor="Keil" 但 Dvendor 未命中时，按包名前缀识别）
    pname = (pkg_name or "").upper()
    if pname.startswith("STM32"):
        return "ST 意法半导体"
    if pname.startswith("WCH32") or pname.startswith("CH32"):
        return "WCH 沁恒"
    if pname.startswith("GD32"):
        return "GD 兆易创新"
    if pname.startswith("AT32"):
        return "AT 雅特力"
    if pname.startswith("HC32"):
        return "HDSC 小华半导体"
    if pname.startswith("MM32"):
        return "MM32 灵动微"
    if pname.startswith("APM32"):
        return "APM32 极海"
    if pname.startswith("N32"):
        return "N32 国民技术"
    if pname.startswith("PY32"):
        return "PY32 普冉"
    if pname.startswith("CW32"):
        return "CW32 武汉芯源"

    fallback = (raw_dvendor or pkg_vendor or "自定义厂商").split(":", 1)[0].strip()
    return fallback or "自定义厂商"


def _safe_pack_key(vendor: str, name: str) -> str:
    raw = "%s.%s" % (vendor.strip(), name.strip()) if vendor.strip() else name.strip()
    key = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")
    return key or "custom_pack"


def _parse_int(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    try:
        return int(s, 0)
    except ValueError:
        return None


def _mem_list(node: ET.Element) -> List[Dict]:
    out = []
    for m in node.findall("memory"):
        start = _parse_int(m.get("start"))
        size = _parse_int(m.get("size"))
        if start is None or size is None or size <= 0:
            continue
        out.append({
            "id": (m.get("id") or "").strip(),
            "name": (m.get("name") or "").strip(),
            "start": start,
            "size": size,
            "access": (m.get("access") or "").lower(),
            "default": (m.get("default") or "").strip() == "1",
            "startup": (m.get("startup") or "").strip() == "1",
        })
    return out


def _is_flash_mem(m: Dict) -> bool:
    tag = (m["id"] or m["name"]).upper()
    if tag.startswith("IROM") or "FLASH" in tag or tag.startswith("ROM"):
        return True
    acc = m["access"]
    if acc and "r" in acc and "x" in acc and "w" not in acc:
        return True
    return False


def _is_ram_mem(m: Dict) -> bool:
    tag = (m["id"] or m["name"]).upper()
    if tag.startswith("IRAM") or "RAM" in tag or "SRAM" in tag:
        return True
    acc = m["access"]
    if acc and "r" in acc and "w" in acc:
        return True
    return False


def _pick_flash(mems: List[Dict], algos: List[Dict]) -> Optional[Dict]:
    """选主 Flash 区：优先 startup=1 / default=1 且能匹配到 FLM 算法起始地址的区域。"""
    cands = [m for m in mems if _is_flash_mem(m)]
    if not cands:
        return None
    algo_starts = {a["start"] for a in algos}

    def _rank(m: Dict):
        has_algo = 0 if m["start"] in algo_starts else 1
        startup = 0 if m["startup"] else 1
        default = 0 if m["default"] else 1
        return (has_algo, startup, default, m["start"])

    cands.sort(key=_rank)
    return cands[0]


def _pick_ram(mems: List[Dict]) -> Optional[Dict]:
    """选主 RAM 区：优先 default=1 且非 CCM/DTCM/备份 RAM，其次按容量/起始地址选择。"""
    cands = [m for m in mems if _is_ram_mem(m)]
    if not cands:
        return None

    def _rank(m: Dict):
        tag = (m["id"] or m["name"]).upper()
        is_special = 1 if any(k in tag for k in ("CCM", "DTCM", "ITCM", "BKP", "RET")) else 0
        default = 0 if m["default"] else 1
        return (default, is_special, m["start"])

    cands.sort(key=_rank)
    return cands[0]


def _pick_algo(algos: List[Dict], flash_start: int, flash_size: int) -> Optional[Dict]:
    """选择覆盖主 Flash 起始地址的最佳 FLM 算法（优先 default=1 且地址精确匹配）。"""
    exact = [a for a in algos if a["start"] == flash_start]
    if exact:
        exact.sort(key=lambda a: (0 if a["default"] else 1, abs(a["size"] - flash_size)))
        return exact[0]
    covering = [a for a in algos if a["start"] <= flash_start < a["start"] + a["size"]]
    if covering:
        covering.sort(key=lambda a: (0 if a["default"] else 1, a["start"]))
        return covering[0]
    return None


def _patch_pdsc_text(text: str) -> str:
    """统一修补第三方 PDSC 中已知会导致 pyOCD 失败的声明。"""
    # 1. 去掉默认命名空间 xmlns="..."（保留 xmlns:xs=...）：pyOCD 的 CmsisPack 解析器不带命名空间查询，
    #    新版 CMSIS-Pack 若声明了默认 xmlns 会导致 pyOCD 识别出 0 个器件
    text = re.sub(r'\s+xmlns="[^"]*"', "", text)
    # 2. 去掉 <algorithm> 上的 RAMstart/RAMsize，让 pyOCD 用整块默认 RAM 避免栈溢出
    def _strip_algo_ram(m):
        return re.sub(r'\s+(?:RAMstart|RAMsize)="[^"]*"', "", m.group(0))

    text = re.sub(r"<algorithm\b[^>]*>", _strip_algo_ram, text)
    # 3. 去掉雅特力等型号名前的前导减号（如 Dname="-AT32F425C8T7"）
    text = re.sub(r'Dname="-\s*', 'Dname="', text)
    return text


def _safe_rel_path(name: str) -> Optional[str]:
    """把 ZIP/PDSC 路径规整为安全相对 POSIX 路径，防止 Zip Slip 路径穿越。"""
    norm = posixpath.normpath((name or "").replace("\\", "/").lstrip("/"))
    if not norm or norm in (".", "..") or norm.startswith("../") or "/../" in norm:
        return None
    if re.match(r"^[A-Za-z]:", norm):
        return None
    return norm


class _PackSource:
    """统一封装 .pack/.zip 压缩包 与 已解压目录 两种来源。"""

    def __init__(self, source_path: str):
        self.source_path = source_path
        self._zf: Optional[zipfile.ZipFile] = None
        self._root_prefix = ""
        # lower_rel_path -> (actual_rel_path, raw_member_or_abspath)
        self._index: Dict[str, Tuple[str, str]] = {}

    def __enter__(self) -> "_PackSource":
        if os.path.isdir(self.source_path):
            self._scan_dir()
        elif os.path.isfile(self.source_path):
            try:
                self._zf = zipfile.ZipFile(self.source_path, "r")
            except zipfile.BadZipFile:
                raise PackImportError("不是有效的 .pack / .zip 文件：%s" % os.path.basename(self.source_path))
            self._scan_zip()
        else:
            raise PackImportError("文件或目录不存在：%s" % self.source_path)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._zf is not None:
            self._zf.close()
            self._zf = None

    def _scan_zip(self) -> None:
        assert self._zf is not None
        entries = []
        for info in self._zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_rel_path(info.filename)
            if rel is None:
                continue
            entries.append((rel, info.filename))
        # 找到最浅层的 .pdsc 作为包根
        pdscs = [e for e in entries if e[0].lower().endswith(".pdsc")]
        if not pdscs:
            raise PackImportError("压缩包中未找到 .pdsc 器件描述文件，确认是否为有效的 CMSIS-Pack")
        pdscs.sort(key=lambda e: (e[0].count("/"), len(e[0])))
        pdsc_rel = pdscs[0][0]
        self._root_prefix = posixpath.dirname(pdsc_rel)
        prefix = (self._root_prefix + "/") if self._root_prefix else ""

        for rel, raw_name in entries:
            if prefix:
                if not rel.startswith(prefix):
                    continue
                sub = rel[len(prefix):]
            else:
                sub = rel
            self._index[sub.lower()] = (sub, raw_name)

    def _scan_dir(self) -> None:
        pdsc_files = []
        for root, _, files in os.walk(self.source_path):
            for fn in files:
                if fn.lower().endswith(".pdsc"):
                    rel = os.path.relpath(os.path.join(root, fn), self.source_path).replace(os.sep, "/")
                    pdsc_files.append(rel)
        if not pdsc_files:
            raise PackImportError("目录中未找到 .pdsc 器件描述文件")
        pdsc_files.sort(key=lambda s: (s.count("/"), len(s)))
        base_rel = posixpath.dirname(pdsc_files[0])
        base_dir = os.path.join(self.source_path, base_rel.replace("/", os.sep)) if base_rel else self.source_path
        for root, _, files in os.walk(base_dir):
            for fn in files:
                abs_p = os.path.join(root, fn)
                rel = os.path.relpath(abs_p, base_dir).replace(os.sep, "/")
                self._index[rel.lower()] = (rel, abs_p)

    def find_pdsc(self) -> str:
        cands = [rel for rel, _ in self._index.values()
                 if rel.lower().endswith(".pdsc") and "/" not in rel]
        if not cands:
            cands = [rel for rel, _ in self._index.values() if rel.lower().endswith(".pdsc")]
        if not cands:
            raise PackImportError("未找到 .pdsc 文件")
        cands.sort()
        return cands[0]

    def resolve_algo(self, raw_algo_name: str) -> Optional[str]:
        """将 PDSC 中的算法路径匹配到包内真实相对路径（忽略大小写并兼容常见子目录）。"""
        rel = _safe_rel_path(raw_algo_name)
        if not rel or not rel.lower().endswith(".flm"):
            return None
        hit = self._index.get(rel.lower())
        if hit is not None:
            return hit[0]
        base = posixpath.basename(rel)
        for sub in ("Flash", "FlashARM", "CMSIS/Flash", "flash"):
            hit = self._index.get(("%s/%s" % (sub, base)).lower())
            if hit is not None:
                return hit[0]
        # 兜底：按文件名唯一匹配
        base_low = base.lower()
        for k, (actual, _) in self._index.items():
            if posixpath.basename(k) == base_low:
                return actual
        return None

    def read_bytes(self, rel_path: str) -> bytes:
        hit = self._index.get(rel_path.lower())
        if hit is None:
            raise PackImportError("包内缺少文件：%s" % rel_path)
        _, raw = hit
        if self._zf is not None:
            return self._zf.read(raw)
        with open(raw, "rb") as f:
            return f.read()


def _algo_list(src: _PackSource, node: ET.Element, copy_set: Set[str],
               rewrites: Dict[str, str]) -> List[Dict]:
    out = []
    for a in node.findall("algorithm"):
        raw_name = a.get("name") or ""
        rel = src.resolve_algo(raw_name)
        if rel is None:
            continue
        if raw_name and raw_name != rel:
            rewrites[raw_name] = rel
        start = _parse_int(a.get("start"))
        size = _parse_int(a.get("size"))
        if start is None or size is None or size <= 0:
            continue
        copy_set.add(rel)
        out.append({
            "file": rel,
            "start": start,
            "size": size,
            "default": (a.get("default") or "1").strip() != "0",
        })
    return out


def _latest_release_version(root: ET.Element) -> str:
    rels = root.find("releases")
    if rels is not None:
        first = rels.find("release")
        if first is not None and first.get("version"):
            return first.get("version").strip()
    return ""


def _parse_pack(src: _PackSource) -> Tuple[str, str, str, str, str, List[Dict], Set[str], Set[str], Dict[str, str]]:
    """解析 .pdsc 并返回 (pack_key, pkg_vendor, pkg_name, version, pdsc_rel, chips, main_flms, all_flms, rewrites)。"""
    pdsc_rel = src.find_pdsc()
    raw_bytes = src.read_bytes(pdsc_rel)
    try:
        pdsc_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        pdsc_text = raw_bytes.decode("latin1")

    try:
        root = ET.fromstring(pdsc_text)
    except ET.ParseError as e:
        raise PackImportError("PDSC XML 解析失败：%s" % e)
    _strip_ns(root)

    pkg_vendor = (root.findtext("vendor") or "").strip()
    pkg_name = (root.findtext("name") or os.path.splitext(posixpath.basename(pdsc_rel))[0]).strip()
    version = _latest_release_version(root)
    pack_key = _safe_pack_key(pkg_vendor, pkg_name)

    copy_set: Set[str] = set()
    rewrites: Dict[str, str] = {}
    entries = []
    devices_node = root.find("devices")
    family_list = devices_node.findall("family") if devices_node is not None else root.findall("family")

    for family in family_list:
        fam_vendor = family.get("Dvendor") or ""
        fam_name = (family.get("Dfamily") or pkg_name).strip()
        fam_mems = _mem_list(family)
        fam_algos = _algo_list(src, family, copy_set, rewrites)

        for sub in family.findall("subFamily"):
            sub_name = (sub.get("DsubFamily") or fam_name).strip()
            sub_mems = fam_mems + _mem_list(sub)
            sub_algos = fam_algos + _algo_list(src, sub, copy_set, rewrites)
            for dev in sub.findall("device"):
                entries.append((fam_vendor, sub_name, dev, sub_mems, sub_algos))
            for var in sub.findall("variant"):
                for dev in var.findall("device"):
                    entries.append((fam_vendor, sub_name, dev, sub_mems, sub_algos))

        for dev in family.findall("device"):
            entries.append((fam_vendor, fam_name, dev, fam_mems, fam_algos))

    chips: List[Dict] = []
    for fam_vendor, series, dev, inherited_mems, inherited_algos in entries:
        part = (dev.get("Dname") or "").lstrip("-").strip()
        if not part or "[" in part:
            continue
        dev_mems = inherited_mems + _mem_list(dev)
        dev_algos = inherited_algos + _algo_list(src, dev, copy_set, rewrites)
        flash = _pick_flash(dev_mems, dev_algos)
        ram = _pick_ram(dev_mems)
        if not flash or not ram:
            continue
        algo = _pick_algo(dev_algos, flash["start"], flash["size"])
        if not algo:
            continue
        vendor_cn = _normalize_vendor(dev.get("Dvendor") or fam_vendor, pkg_vendor, pkg_name)
        chips.append({
            "vendor": vendor_cn,
            "series": series or pkg_name,
            "part": part,
            "pack": pack_key,
            "flash_base": flash["start"],
            "flash_size": flash["size"],
            "ram_base": ram["start"],
            "ram_size": ram["size"],
            "algo": algo["file"],
            "source": "user",
        })

    # 去重
    uniq = {}
    for c in chips:
        uniq[(c["pack"], c["part"])] = c
    chips = sorted(uniq.values(), key=lambda c: (c["vendor"], c["series"], c["part"]))

    if not chips:
        raise PackImportError(
            "未在 %s 中解析到带 Cortex-M Flash 算法（.FLM）的芯片型号；"
            "请确认选择的是 MCU 器件支持包（DFP），而非软件中间件包或 RISC-V 包"
            % posixpath.basename(pdsc_rel)
        )

    main_flms = {c["algo"] for c in chips}
    all_flms = set(copy_set) | main_flms
    return pack_key, pkg_vendor, pkg_name, version, pdsc_rel, chips, main_flms, all_flms, rewrites


def _validate_extracted_flms(stage_dir: str, needed_flms: Set[str]) -> None:
    """用 pyOCD 预先校验提取出的 .FLM 算法和 .pdsc 器件表完整性，避免坏包污染本地芯片库。"""
    from pyocd.target.pack import cmsis_pack
    from pyocd.target.pack.flash_algo import PackFlashAlgo

    for rel in sorted(needed_flms):
        abs_p = os.path.join(stage_dir, rel.replace("/", os.sep))
        try:
            algo = PackFlashAlgo(abs_p)
            if algo.page_size <= 0 or algo.flash_size <= 0:
                raise PackImportError("算法文件 %s 页大小或容量异常" % rel)
        except PackImportError:
            raise
        except Exception as e:
            raise PackImportError("算法文件 %s 解析失败：%s" % (rel, e))

    try:
        pk = cmsis_pack.CmsisPack(stage_dir)
        if not pk.devices:
            raise PackImportError("pyOCD 未能从该 .pdsc 中解析出任何可用芯片目标")
    except PackImportError:
        raise
    except Exception as e:
        raise PackImportError("pyOCD 校验器件包失败：%s" % e)


def _load_json_list(path: str) -> List[Dict]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _atomic_write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def list_user_packs() -> List[Dict]:
    """列出所有已导入的用户扩展芯片包。"""
    items = _load_json_list(paths.user_manifest_json())
    # 只返回目录真实存在的包，防止手动删文件夹后残留死记录
    pdir = paths.user_packs_dir()
    return [it for it in items if os.path.isdir(os.path.join(pdir, it.get("pack_key", "")))]


def import_pack(source_path: str) -> ImportedPack:
    """导入 .pack / .zip 文件或已解压的 CMSIS-Pack 目录，返回导入结果。"""
    with _PackSource(source_path) as src:
        (pack_key, pkg_vendor, pkg_name, version, pdsc_rel,
         chips, main_flms, all_flms, rewrites) = _parse_pack(src)

        stage_root = tempfile.mkdtemp(prefix="daplink_pack_")
        try:
            # 写入修补后的 .pdsc（含算法路径规整）
            pdsc_bytes = src.read_bytes(pdsc_rel)
            try:
                pdsc_text = pdsc_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                pdsc_text = pdsc_bytes.decode("latin1")
            patched_pdsc = _patch_pdsc_text(pdsc_text)
            for raw_name, rel in rewrites.items():
                patched_pdsc = patched_pdsc.replace('name="%s"' % raw_name, 'name="%s"' % rel)

            pdsc_dst = os.path.join(stage_root, posixpath.basename(pdsc_rel))
            with open(pdsc_dst, "w", encoding="utf-8") as f:
                f.write(patched_pdsc)

            # 提取 PDSC 引用的全部 .FLM（避免 pyOCD 读取辅助 FLM 时缺文件）
            for rel in sorted(all_flms):
                dst_file = os.path.join(stage_root, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(dst_file), exist_ok=True)
                with open(dst_file, "wb") as f:
                    f.write(src.read_bytes(rel))

            # 导入前验证主 Flash 算法完整性
            _validate_extracted_flms(stage_root, main_flms)

            # 提交到 user_packs/packs/<pack_key>
            final_dir = os.path.join(paths.user_packs_dir(), pack_key)
            replaced = os.path.isdir(final_dir)
            if replaced:
                shutil.rmtree(final_dir)
            shutil.move(stage_root, final_dir)
        except Exception:
            if os.path.isdir(stage_root):
                shutil.rmtree(stage_root, ignore_errors=True)
            raise

    # 更新 user_packs/chips.json
    existing_chips = [c for c in _load_json_list(paths.user_chips_json())
                      if c.get("pack") != pack_key]
    merged_chips = existing_chips + chips
    merged_chips.sort(key=lambda c: (c.get("vendor", ""), c.get("series", ""), c.get("part", "")))
    _atomic_write_json(paths.user_chips_json(), merged_chips)

    # 更新 user_packs/manifest.json
    display_vendor = chips[0]["vendor"] if chips else (pkg_vendor or "自定义厂商")
    manifest = [m for m in list_user_packs() if m.get("pack_key") != pack_key]
    record = {
        "pack_key": pack_key,
        "vendor": display_vendor,
        "name": pkg_name,
        "version": version or "未知",
        "chip_count": len(chips),
        "algo_count": len(main_flms),
        "source_file": os.path.basename(source_path),
        "imported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    manifest.append(record)
    manifest.sort(key=lambda m: (m.get("vendor", ""), m.get("name", "")))
    _atomic_write_json(paths.user_manifest_json(), manifest)

    return ImportedPack(
        pack_key=pack_key,
        vendor=display_vendor,
        name=pkg_name,
        version=record["version"],
        chip_count=len(chips),
        algo_count=len(main_flms),
        source_file=record["source_file"],
        imported_at=record["imported_at"],
        replaced=replaced,
    )


def remove_user_pack(pack_key: str) -> int:
    """删除一个已导入的用户扩展包，返回被移除的芯片数量。"""
    pack_dir = os.path.join(paths.user_packs_dir(), pack_key)
    if os.path.isdir(pack_dir):
        shutil.rmtree(pack_dir, ignore_errors=True)

    existing_chips = _load_json_list(paths.user_chips_json())
    kept = [c for c in existing_chips if c.get("pack") != pack_key]
    removed_count = len(existing_chips) - len(kept)
    _atomic_write_json(paths.user_chips_json(), kept)

    manifest = [m for m in _load_json_list(paths.user_manifest_json())
                if m.get("pack_key") != pack_key]
    _atomic_write_json(paths.user_manifest_json(), manifest)
    return removed_count
