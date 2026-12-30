# -*- coding: utf-8 -*-
"""烧录核心：跑在独立线程里，UI 只通过信号交互。

为什么要单独线程：pyOCD 的 connect / erase / program 都是阻塞调用，
全片擦除在大芯片上要几秒到十几秒，放主线程会假死。
"""
import logging
import os
import time
import traceback
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, Signal, Slot

from .chips import Chip, ChipLibrary
from . import firmware as fwmod


# 中止时的汇总文案；界面靠它跟真正的失败区分
CANCEL_TEXT = "用户中止"

# 支持的连接模式：auto 为智能回退（halt → pre-reset → under-reset）
CONNECT_MODES = ("auto", "halt", "pre-reset", "under-reset")


class _Cancelled(Exception):
    """用户点中止时抛这个，跟真正的烧录失败区分开。"""


class _ProbeMissing(RuntimeError):
    """探针未找到或已拔出：无需走降速/复位回退重试。"""


@dataclass
class _SectorPlan:
    """单个物理扇区的烧录计划：保证同一扇区只擦一次、同一页只写一次。"""
    base_addr: int
    size: int
    pages: List[Tuple[int, bytes]]   # (page_addr, page_bytes)，长度严格等于 page_size
    erased_byte: int = 0xFF


class _LogBridge(logging.Handler):
    """把 pyOCD 自己的日志转到界面上，现场排查不用再开控制台。"""

    # 精简包不带 SVD，pyOCD 会报缺文件；对烧录没有影响，不用打扰用户。
    # "Board ID xxx is not recognized" 是 mbed 板卡识别失败，跟烧录无关，纯噪音。
    _IGNORE = ("SVD file error", "pack' does not contain",
               "Board ID", "is not recognized")

    def __init__(self, emit):
        super().__init__(logging.WARNING)
        self._emit = emit
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record):
        try:
            msg = record.getMessage()
            if any(k in msg for k in self._IGNORE):
                return
            self._emit("warn" if record.levelno < logging.ERROR else "error", msg)
        except Exception:
            pass


# ARM CPUID 的 PARTNO -> 内核名
_CORE_PARTS = {
    0xC20: "Cortex-M0", 0xC60: "Cortex-M0+", 0xC21: "Cortex-M1",
    0xC23: "Cortex-M3", 0xC24: "Cortex-M4", 0xC27: "Cortex-M7",
    0xD20: "Cortex-M23", 0xD21: "Cortex-M33",
}


def _expected_core(chip: Chip) -> str:
    """按系列推期望内核，用来兜住"选错型号"这类误操作。"""
    s = chip.series.upper()
    if s.startswith("STM32F0"):
        return "Cortex-M0"
    if s.startswith("HC32F005") or s.startswith("HC32L") or s.startswith("STM32G0") \
            or s.startswith("STM32L0"):
        return "Cortex-M0+"
    if s.startswith("STM32F1") or s.startswith("STM32F2") or s.startswith("STM32L1") \
            or s.startswith("CH32F"):
        return "Cortex-M3"
    if s.startswith("STM32F4") or s.startswith("STM32F3") or s.startswith("STM32G4") \
            or s.startswith("STM32L4") or s.startswith("HC32F46") \
            or s.startswith("HC32F4A") or s.startswith("AT32"):
        return "Cortex-M4"
    if s.startswith("STM32H7") or s.startswith("STM32F7"):
        return "Cortex-M7"
    return ""


def _next_fallback(frequency: int, safe_mode: bool, retries_used: int,
                   max_retries: int = 4) -> Optional[Tuple[int, bool]]:
    """多级降速与单包安全模式阶梯。

    首次出错立即打开 safe_mode（单包无流水线，解决廉价 CMSIS-DAP 探针丢包），
    并按 1M -> 500k -> 200k -> 100k 逐级降速；已在最低速时仍允许重连重试一次。
    """
    if retries_used >= max_retries:
        return None
    ladder = (1_000_000, 500_000, 200_000, 100_000)
    for step in ladder:
        if frequency > step:
            return (step, True)
    if not safe_mode:
        return (frequency, True)
    if retries_used == 0:
        return (frequency, True)
    return None


def build_write_plan(fw: "fwmod.Firmware", flash, erased_byte: int = 0xFF) -> List[_SectorPlan]:
    """把固件分段按目标 Flash 的物理扇区和页边界重新组织。

    作用：
    1. 同一物理扇区只出现一次，彻底杜绝 STM32F4 64KB/128KB 大扇区或非对齐分段跨块互擦；
    2. 落在同一页内的多段数据合并为一个完整页缓冲，尾隙用 erased_byte 补齐，绝不重复编程同一页；
    3. 扇区和页按地址有序排列，便于按扇区做失败回滚重擦重写。
    """
    pages_map: Dict[int, bytearray] = {}
    page_sizes: Dict[int, int] = {}

    for seg in fw.segments:
        pos = 0
        seg_len = len(seg.data)
        while pos < seg_len:
            addr = seg.addr + pos
            pinfo = flash.get_page_info(addr)
            if pinfo is None or pinfo.size <= 0:
                raise RuntimeError("地址 0x%08X 无法映射到有效的 Flash 页" % addr)
            pbase = pinfo.base_addr
            psize = pinfo.size
            in_page_off = addr - pbase
            take = min(psize - in_page_off, seg_len - pos)
            buf = pages_map.get(pbase)
            if buf is None:
                buf = bytearray([erased_byte] * psize)
                pages_map[pbase] = buf
                page_sizes[pbase] = psize
            buf[in_page_off:in_page_off + take] = seg.data[pos:pos + take]
            pos += take

    sectors_map: Dict[int, _SectorPlan] = {}
    for pbase in sorted(pages_map):
        sinfo = flash.get_sector_info(pbase)
        if sinfo is None or sinfo.size <= 0:
            raise RuntimeError("地址 0x%08X 无法映射到有效的 Flash 扇区" % pbase)
        sbase = sinfo.base_addr
        plan = sectors_map.get(sbase)
        if plan is None:
            plan = _SectorPlan(base_addr=sbase, size=sinfo.size, pages=[],
                               erased_byte=erased_byte)
            sectors_map[sbase] = plan
        plan.pages.append((pbase, bytes(pages_map[pbase])))

    return [sectors_map[k] for k in sorted(sectors_map)]


def _probe_key(probe, index: int) -> str:
    """生成稳定的探针标识：兼容某些廉价探针 unique_id 为空的情况。"""
    uid = (getattr(probe, "unique_id", None) or "").strip()
    return uid if uid else "#%d" % index


def _find_probe(probe_uid: str):
    """按标识查找已连接探针；兼容空 ID（#N）与单探针重新枚举兜底。"""
    from pyocd.probe.aggregator import DebugProbeAggregator

    probes = DebugProbeAggregator.get_all_connected_probes()
    if not probes:
        raise _ProbeMissing("未检测到 CMSIS-DAP 探针，请确认已插好且未被 Keil/其他软件占用")

    if probe_uid:
        for i, p in enumerate(probes):
            if _probe_key(p, i) == probe_uid or (getattr(p, "unique_id", "") == probe_uid):
                return p
        if probe_uid.startswith("#"):
            try:
                idx = int(probe_uid[1:])
                if 0 <= idx < len(probes):
                    return probes[idx]
            except ValueError:
                pass
        if len(probes) == 1:
            return probes[0]
        raise _ProbeMissing("指定探针已断开，请重新插拔后点刷新")
    return probes[0]


class Programmer(QObject):
    # 每写入一定字节数重新初始化一次 Flash 算法（HC32 等单次连续写大镜像会超时）
    _REINIT_BYTES = 32 * 1024
    # 兼容旧测试脚本（cancel_test / cancel_thread_test）的分块常量名
    _CHUNK = 32 * 1024
    _MAX_RETRIES = 4

    log = Signal(str, str)          # level, text
    progress = Signal(int)          # 0-100
    state = Signal(str)             # 状态文案
    connected = Signal(bool, str)   # 是否已连接, 描述
    finished = Signal(bool, str)    # 烧录是否成功, 汇总
    speed_changed = Signal(int)     # 自动降速后的实际时钟（Hz），界面同步
    probes_found = Signal(list)     # [(display_text, probe_key), ...]

    def __init__(self, lib: ChipLibrary):
        super().__init__()
        self._lib = lib
        self._session = None
        self._chip: Optional[Chip] = None
        self._probe_uid: Optional[str] = None
        self._cancel = False
        self._frequency = 1_000_000
        self._connect_mode = "auto"
        self._active_connect_mode = "halt"
        self._safe_mode = False
        self._retries_used = 0
        self._bridge = _LogBridge(lambda lv, msg: self.log.emit(lv, msg))
        pyocd_log = logging.getLogger("pyocd")
        pyocd_log.addHandler(self._bridge)
        pyocd_log.setLevel(logging.WARNING)

    # ------------------------------------------------------------------ 探针枚举
    @Slot()
    def refresh_probes(self) -> None:
        """在后台线程枚举探针，避免主线程被 Windows USB/HID 查询卡死。"""
        items: List[Tuple[str, str]] = []
        try:
            from pyocd.probe.aggregator import DebugProbeAggregator

            probes = DebugProbeAggregator.get_all_connected_probes()
            seen_keys: Dict[str, int] = {}
            for i, p in enumerate(probes):
                name = getattr(p, "product_name", None) or "CMSIS-DAP"
                raw_uid = (getattr(p, "unique_id", None) or "").strip()
                key = _probe_key(p, i)
                # 极少数山寨探针多个同时接入但序列号相同，按序号区分展示
                count = seen_keys.get(key, 0)
                seen_keys[key] = count + 1
                if count > 0:
                    key = "#%d" % i
                label = "%s  (%s)" % (name, raw_uid if raw_uid else ("无序列号 #%d" % (i + 1)))
                items.append((label, key))
        except Exception as e:
            self.log.emit("error", "枚举探针失败：%s" % _brief(e))
        self.probes_found.emit(items)

    # ------------------------------------------------------------------ 连接
    @Slot(str, object, int)
    @Slot(str, object, int, str, bool)
    def connect_probe(self, probe_uid: str, chip: Chip, frequency: int,
                      connect_mode: str = "auto", safe_mode: bool = False) -> None:
        self._cancel = False
        self._close_session()
        if connect_mode not in CONNECT_MODES:
            connect_mode = "auto"

        try:
            self.state.emit("正在连接 %s ..." % chip.part)
            self.log.emit("info", "查找探针 %s" % (probe_uid or "(默认)"))
            self.log.emit("info", "SWD 时钟 %d kHz，连接模式 %s%s"
                          % (frequency // 1000, connect_mode,
                             "，单包兼容模式" if safe_mode else ""))

            self._lib.ensure_target(chip)
            self.log.emit("info", "加载器件包 %s / 目标 %s" % (chip.pack, chip.target_name))

            session, used_mode, used_freq, used_safe = self._open_with_fallback(
                probe_uid, chip, frequency, connect_mode, safe_mode
            )
            self._session = session
            self._chip = chip
            self._probe_uid = probe_uid or _probe_key(session.probe, 0)
            self._frequency = used_freq
            self._connect_mode = connect_mode
            self._active_connect_mode = used_mode
            self._safe_mode = used_safe
            if used_freq != frequency:
                self.speed_changed.emit(used_freq)

            target = session.target
            try:
                idcode = "0x%08X" % target.dp.read_reg(0x00)
            except Exception:
                idcode = "未知"
            self.log.emit("ok", "已连接：%s（IDCODE %s，模式 %s，%d kHz%s）"
                          % (target.part_number.upper(), idcode, used_mode,
                             used_freq // 1000, "，单包" if used_safe else ""))
            self._check_core(target, chip)
            for r in target.memory_map:
                if r.is_flash:
                    self.log.emit("info", "  Flash: 0x%08X  %s  %s"
                                  % (r.start, _size_text(r.length), r.name))
            for r in target.memory_map:
                if r.is_ram and r.is_default:
                    self.log.emit("info", "  RAM:   0x%08X  %s  %s"
                                  % (r.start, _size_text(r.length), r.name))
            self.connected.emit(True, target.part_number.upper())
            self.state.emit("已连接")
        except _Cancelled:
            self._close_session()
            self.log.emit("warn", "连接已中止")
            self.connected.emit(False, "")
            self.state.emit("未连接")
        except Exception as e:
            self._close_session()
            self.log.emit("error", "连接失败：%s" % _brief(e))
            hint = _diagnose_hint(e)
            if hint:
                self.log.emit("warn", "  排查建议：%s" % hint)
            self.connected.emit(False, "")
            self.state.emit("未连接")

    def _open_with_fallback(self, probe_uid: str, chip: Chip, frequency: int,
                            connect_mode: str, safe_mode: bool):
        """按连接模式依次尝试建立会话，兼容看门狗/低功耗/长杜邦线/廉价探针。"""
        if connect_mode == "auto":
            attempts = [
                ("halt", frequency, safe_mode),
                ("pre-reset", min(frequency, 500_000), True),
                ("under-reset", min(frequency, 200_000), True),
            ]
        else:
            attempts = [(connect_mode, frequency, safe_mode)]
            low = min(frequency, 200_000)
            if low < frequency or not safe_mode:
                attempts.append((connect_mode, low, True))

        last_err: Optional[Exception] = None
        for idx, (mode, freq, safe) in enumerate(attempts):
            if self._cancel:
                raise _Cancelled()
            if idx > 0:
                self.log.emit("warn", "常规连接未成功，自动切换为 %s / %d kHz%s 重试…"
                              % (mode, freq // 1000, " / 单包模式" if safe else ""))
            try:
                session = self._create_and_open_session(probe_uid, chip, freq, mode, safe)
                return session, mode, freq, safe
            except _ProbeMissing:
                raise
            except _Cancelled:
                raise
            except Exception as e:
                last_err = e
                self.log.emit("warn", "  尝试 %s (%d kHz) 失败：%s" % (mode, freq // 1000, _brief(e)))
        assert last_err is not None
        raise last_err

    def _session_options(self, frequency: int, connect_mode: str, safe_mode: bool) -> Dict:
        opts = {
            "frequency": frequency,
            "connect_mode": connect_mode,
            "flash.timeout.init": 15.0,
            "flash.timeout.program": 15.0,
            "flash.timeout.erase_sector": 15.0,
            "flash.timeout.erase_all": 300.0,
            "hide_programming_progress": True,
            "resume_on_disconnect": False,
        }
        if safe_mode:
            opts["cmsis_dap.limit_packets"] = True
            opts["cmsis_dap.deferred_transfers"] = False
        return opts

    def _create_and_open_session(self, probe_uid: str, chip: Chip, frequency: int,
                                 connect_mode: str, safe_mode: bool):
        from pyocd.core.session import Session

        probe = _find_probe(probe_uid)
        session = Session(probe,
                          target_override=chip.target_name,
                          options=self._session_options(frequency, connect_mode, safe_mode))
        try:
            session.open()
            return session
        except Exception:
            try:
                session.close()
            except Exception:
                pass
            raise

    @Slot()
    def disconnect_probe(self) -> None:
        self._close_session()
        self.connected.emit(False, "")
        self.state.emit("未连接")
        self.log.emit("info", "已断开")

    # ------------------------------------------------------------------ 烧录
    @Slot(dict)
    def flash(self, params: Dict) -> None:
        t_start = time.time()
        self._cancel = False          # 上一次中止的标志必须清掉，否则一进来就退出
        self._retries_used = 0
        path = params["path"]
        chip: Chip = params["chip"]
        do_verify = params.get("verify", True)
        chip_erase = params.get("chip_erase", False)
        reset_after = params.get("reset", True)
        req_freq = int(params.get("frequency", self._frequency or 1_000_000))
        req_uid = params.get("probe_uid", self._probe_uid or "")
        req_mode = params.get("connect_mode", self._connect_mode or "auto")
        req_safe = bool(params.get("safe_mode", self._safe_mode))

        try:
            self.progress.emit(0)
            self.state.emit("解析固件")
            fw = fwmod.load(path, params.get("base", chip.flash_base))
            ok, msg = fwmod.check_range(fw, chip.flash_base, chip.flash_size)
            if not ok:
                raise fwmod.FirmwareError(msg)
            self.log.emit("info", "固件 %s，%d 段，共 %d 字节，地址 %s"
                          % (os.path.basename(path), len(fw.segments),
                             fw.total_size, fw.span_text))

            self._ensure_session_for_flash(chip, req_uid, req_freq, req_mode, req_safe)

            self._erase_and_program(fw, chip, chip_erase)
            if self._cancel:
                raise _Cancelled()
            if do_verify:
                self._verify(fw)
            if reset_after:
                self.state.emit("复位运行")
                self._reset_and_run()
                self.log.emit("ok", "已复位并运行")

            self.progress.emit(100)
            cost = time.time() - t_start
            summary = "烧录完成，用时 %.1f s" % cost
            self.log.emit("ok", summary)
            self.state.emit("完成")
            self.finished.emit(True, summary)
        except _Cancelled:
            self.log.emit("warn", "已中止：目标机可能停在半写状态，请重新下载")
            self._close_session()      # 中途打断后算法状态不可信，断开重连更稳
            self.connected.emit(False, "")   # 会话已关，界面上不能还显示"已连接"
            self.state.emit("已中止")
            self.progress.emit(0)
            self.finished.emit(False, CANCEL_TEXT)
        except fwmod.FirmwareError as e:
            # 固件文件本身有问题，还没碰硬件会话，无需断开
            self.log.emit("error", "烧录失败：%s" % _brief(e))
            self.state.emit("失败")
            self.progress.emit(0)
            self.finished.emit(False, _brief(e))
        except Exception as e:
            self.log.emit("error", "烧录失败：%s" % _brief(e))
            hint = _diagnose_hint(e)
            if hint:
                self.log.emit("warn", "  排查建议：%s" % hint)
            if not isinstance(e, (RuntimeError, OSError)):
                for line in traceback.format_exc().splitlines()[-4:]:
                    self.log.emit("error", "  " + line)
            # 异常发生后底层会话/算法状态不可信，主动关闭，避免下次下载继续复用到坏会话
            if self._session is not None:
                self._close_session()
                self.connected.emit(False, "")
            self.state.emit("失败")
            self.progress.emit(0)
            self.finished.emit(False, _brief(e))

    def _ensure_session_for_flash(self, chip: Chip, req_uid: str, req_freq: int,
                                  req_mode: str, req_safe: bool) -> None:
        """确保当前会话与界面所选芯片、探针、速度、模式完全一致。"""
        need_reconnect = (
            self._session is None
            or self._chip is None
            or self._chip.part != chip.part
            or (req_uid and self._probe_uid is not None and self._probe_uid != req_uid)
            or self._connect_mode != req_mode
            or self._safe_mode != req_safe
        )
        if not need_reconnect and self._frequency != req_freq:
            # 仅调整时钟：优先直接调探针时钟，不支持时再重连
            probe = getattr(self._session, "probe", None)
            if probe is not None and hasattr(probe, "set_clock"):
                try:
                    probe.set_clock(req_freq)
                    self._frequency = req_freq
                    self.log.emit("info", "SWD 时钟已调整为 %d kHz" % (req_freq // 1000))
                except Exception:
                    need_reconnect = True
            else:
                # 假会话（离线单测）无 probe，保持现有会话
                self._frequency = req_freq

        if need_reconnect:
            self.log.emit("info", "建立目标连接…")
            self.connect_probe(req_uid, chip, req_freq, req_mode, req_safe)
            if self._session is None:
                raise RuntimeError("连接未建立，无法烧录")

    # ------------------------------------------------------------------ 擦除与写入
    def _erase_and_program(self, fw: "fwmod.Firmware", chip: Chip, chip_erase: bool) -> None:
        target = self._session.target
        # 兼容离线单测里传入的极简假目标（没有 memory_map，直接走 _program_block）
        if not hasattr(target, "memory_map"):
            self._erase_and_program_legacy(fw, chip_erase)
            return

        self._prepare_target_for_flash()
        region = self._get_main_flash_region(chip)
        flash = region.flash
        erased_byte = getattr(region, "erased_byte_value", 0xFF)
        plans = build_write_plan(fw, flash, erased_byte=erased_byte)
        if not plans:
            raise RuntimeError("固件未映射到任何可写扇区")

        self.log.emit("info", "擦除方式：%s（涉及 %d 个扇区，共 %d 页）"
                      % ("全片擦除（仅主 Flash）" if chip_erase else "按扇区擦除",
                         len(plans), sum(len(p.pages) for p in plans)))

        # 1. 擦除阶段（与写入彻底分离，绝不在写入子块时重复擦扇区）
        if chip_erase:
            self._erase_main_chip(chip, plans)
        else:
            self._erase_sectors(chip, plans)

        if self._cancel:
            raise _Cancelled()

        # 2. 写入阶段（按扇区顺序逐页编程，跳过全空页，每 32 KB 重初始化算法，失败按扇区回滚重写）
        self._program_plans(chip, plans)
        self.progress.emit(80)

    def _erase_and_program_legacy(self, fw: "fwmod.Firmware", chip_erase: bool) -> None:
        """供离线假会话测试使用的兼容路径。"""
        self.state.emit("擦除并写入")
        self.log.emit("info", "擦除方式：%s" % ("全片擦除" if chip_erase else "按扇区擦除"))
        total = fw.total_size or 1
        done = 0
        for seg in fw.segments:
            offset = 0
            while offset < len(seg.data):
                if self._cancel:
                    raise _Cancelled()
                n = min(self._CHUNK, len(seg.data) - offset)
                addr = seg.addr + offset
                block = seg.data[offset:offset + n]
                self._program_block(addr, block)
                offset += n
                done += n
                self.progress.emit(1 + int(done * 78 / total))
        self.progress.emit(80)

    def _program_block(self, addr: int, block: bytes) -> None:
        """保留单块写入入口，兼容既有测试与诊断脚本。"""
        from pyocd.flash.loader import FlashLoader

        loader = FlashLoader(self._session, progress=self._page_progress,
                             chip_erase="sector", smart_flash=False)
        loader.add_data(addr, block)
        loader.commit()

    def _get_main_flash_region(self, chip: Chip):
        target = self._session.target
        region = target.memory_map.get_region_for_address(chip.flash_base)
        if region is None or not region.is_flash or getattr(region, "flash", None) is None:
            raise RuntimeError("未找到主 Flash 区域（0x%08X）或缺少烧录算法" % chip.flash_base)
        return region

    def _prepare_target_for_flash(self) -> None:
        """擦写前将目标机复位停机，避免旧固件的看门狗/PLL/Cache/DMA/中断干扰算法。"""
        target = self._session.target
        if not hasattr(target, "reset_and_halt"):
            return
        try:
            from pyocd.core.target import Target

            target.reset_and_halt(reset_type=Target.ResetType.SYSRESETREQ)
            return
        except Exception:
            pass
        try:
            target.reset_and_halt()
            return
        except Exception:
            pass
        try:
            target.halt()
        except Exception as e:
            self.log.emit("warn", "  擦写前复位停机失败，继续尝试：%s" % _brief(e))

    def _erase_main_chip(self, chip: Chip, plans: List[_SectorPlan]) -> None:
        """全片擦除：严格限定在主 Flash 区域，绝不碰 OTP 或外置 QSPI。"""
        self.state.emit("全片擦除")
        self.progress.emit(2)
        while True:
            if self._cancel:
                raise _Cancelled()
            region = self._get_main_flash_region(chip)
            flash = region.flash
            if not getattr(flash, "is_erase_all_supported", True):
                self.log.emit("warn", "当前算法不支持整片擦除，自动改为主 Flash 逐扇区擦除")
                self._erase_all_main_sectors(chip)
                return
            try:
                flash.init(flash.Operation.ERASE)
                try:
                    flash.erase_all()
                finally:
                    self._safe_cleanup(flash)
                self.progress.emit(25)
                return
            except _Cancelled:
                raise
            except Exception as e:
                if self._cancel:
                    raise _Cancelled()
                if self._try_fallback("全片擦除失败（%s）" % _brief(e)):
                    self._prepare_target_for_flash()
                    continue
                self.log.emit("warn", "全片擦除未通过（%s），回退为主 Flash 逐扇区擦除" % _brief(e))
                self._prepare_target_for_flash()
                self._erase_all_main_sectors(chip)
                return

    def _erase_all_main_sectors(self, chip: Chip) -> None:
        """枚举主 Flash 区间内的所有物理扇区逐一擦除（仍不碰 OTP/QSPI）。"""
        region = self._get_main_flash_region(chip)
        flash = region.flash
        sectors: List[_SectorPlan] = []
        addr = chip.flash_base
        end = chip.flash_base + chip.flash_size
        while addr < end:
            sinfo = flash.get_sector_info(addr)
            if sinfo is None or sinfo.size <= 0:
                break
            sectors.append(_SectorPlan(base_addr=sinfo.base_addr, size=sinfo.size, pages=[]))
            addr = sinfo.base_addr + sinfo.size
        self._erase_sectors(chip, sectors)

    def _erase_sectors(self, chip: Chip, plans: List[_SectorPlan]) -> None:
        """逐个擦除去重后的物理扇区，每扇区前检查中止，失败可自动降速重试。"""
        self.state.emit("擦除扇区")
        total = len(plans) or 1
        idx = 0
        while idx < len(plans):
            if self._cancel:
                raise _Cancelled()
            region = self._get_main_flash_region(chip)
            flash = region.flash
            try:
                flash.init(flash.Operation.ERASE)
                try:
                    while idx < len(plans):
                        if self._cancel:
                            raise _Cancelled()
                        sec = plans[idx]
                        flash.erase_sector(sec.base_addr)
                        idx += 1
                        self.progress.emit(2 + int(idx * 23 / total))
                finally:
                    self._safe_cleanup(flash)
            except _Cancelled:
                raise
            except Exception as e:
                if self._cancel:
                    raise _Cancelled()
                sec_addr = plans[idx].base_addr if idx < len(plans) else chip.flash_base
                if not self._try_fallback("擦除扇区 0x%08X 失败（%s）" % (sec_addr, _brief(e))):
                    raise
                self._prepare_target_for_flash()
        self.progress.emit(25)

    def _program_plans(self, chip: Chip, plans: List[_SectorPlan]) -> None:
        """按扇区顺序逐页编程：跳过全空页，每 32 KB 刷新算法，单扇区失败回滚重擦重写。"""
        self.state.emit("写入固件")
        total_pages = sum(len(s.pages) for s in plans) or 1
        done_pages = 0
        skipped_blank = 0
        s_idx = 0
        reerase_current = False

        while s_idx < len(plans):
            if self._cancel:
                raise _Cancelled()
            region = self._get_main_flash_region(chip)
            flash = region.flash
            bytes_since_init = 0
            inited = False
            sec_done_before = done_pages
            sec_attempted_write = False
            try:
                if reerase_current:
                    sec = plans[s_idx]
                    self.log.emit("info", "  重新擦除并重写扇区 0x%08X…" % sec.base_addr)
                    flash.init(flash.Operation.ERASE)
                    try:
                        flash.erase_sector(sec.base_addr)
                    finally:
                        self._safe_cleanup(flash)
                    reerase_current = False

                while s_idx < len(plans):
                    if self._cancel:
                        raise _Cancelled()
                    sec = plans[s_idx]
                    sec_done_before = done_pages
                    sec_attempted_write = False
                    for paddr, pdata in sec.pages:
                        if self._cancel:
                            raise _Cancelled()
                        # 扇区已擦成 erased_byte，全空页直接跳过以提速
                        if _is_all_byte(pdata, sec.erased_byte):
                            done_pages += 1
                            skipped_blank += 1
                            self.progress.emit(25 + int(done_pages * 55 / total_pages))
                            continue

                        if not inited or bytes_since_init >= self._REINIT_BYTES:
                            if inited:
                                self._safe_cleanup(flash)
                                inited = False
                            flash.init(flash.Operation.PROGRAM)
                            inited = True
                            bytes_since_init = 0

                        sec_attempted_write = True
                        flash.program_page(paddr, pdata)
                        bytes_since_init += len(pdata)
                        done_pages += 1
                        self.progress.emit(25 + int(done_pages * 55 / total_pages))
                    s_idx += 1
            except _Cancelled:
                if inited:
                    self._safe_cleanup(flash)
                raise
            except Exception as e:
                if inited:
                    self._safe_cleanup(flash)
                if self._cancel:
                    raise _Cancelled()
                sec = plans[s_idx]
                if not self._try_fallback("写入扇区 0x%08X 失败（%s）" % (sec.base_addr, _brief(e))):
                    raise
                # 若本扇区已有页开始写入，下次重进循环先擦除该扇区再从首页重写，杜绝半写残页
                self._prepare_target_for_flash()
                if sec_attempted_write:
                    reerase_current = True
                done_pages = sec_done_before
            else:
                if inited:
                    self._safe_cleanup(flash)

        if skipped_blank:
            self.log.emit("info", "已跳过 %d 个全空页（0xFF）" % skipped_blank)

    def _safe_cleanup(self, flash) -> None:
        try:
            if hasattr(flash, "cleanup"):
                flash.cleanup()
            elif hasattr(flash, "uninit"):
                flash.uninit()
        except Exception:
            pass

    def _page_progress(self, fraction: float) -> None:
        if self._cancel:
            raise _Cancelled()

    def _try_fallback(self, reason: str) -> bool:
        """尝试按阶梯降速并启用单包安全模式重连；阶梯耗尽返回 False。"""
        nxt = _next_fallback(self._frequency, self._safe_mode, self._retries_used, self._MAX_RETRIES)
        if nxt is None:
            return False
        next_freq, next_safe = nxt
        self._retries_used += 1
        self.log.emit("warn", "%s，第 %d 次重试：降速至 %d kHz%s并重连"
                      % (reason, self._retries_used, next_freq // 1000,
                         "（单包兼容）" if next_safe else ""))
        self._reopen(next_freq, next_safe)
        return True

    def _reopen(self, frequency: int, safe_mode: Optional[bool] = None) -> None:
        """降速/安全模式重连：探针与芯片不变，只重建会话。"""
        if safe_mode is None:
            safe_mode = self._safe_mode
        self._close_session()
        session, used_mode, used_freq, used_safe = self._open_with_fallback(
            self._probe_uid or "", self._chip, frequency,
            self._connect_mode or "auto", safe_mode
        )
        self._session = session
        self._active_connect_mode = used_mode
        old_freq = self._frequency
        self._frequency = used_freq
        self._safe_mode = used_safe
        if used_freq != old_freq:
            self.speed_changed.emit(used_freq)

    # ------------------------------------------------------------------ 校验与复位
    def _verify(self, fw: "fwmod.Firmware") -> None:
        self.state.emit("回读校验")
        self.log.emit("info", "开始回读校验 %d 字节" % fw.total_size)
        total = fw.total_size or 1
        done = 0
        chunk = 4096
        for seg in fw.segments:
            offset = 0
            while offset < len(seg.data):
                if self._cancel:
                    raise _Cancelled()
                n = min(chunk, len(seg.data) - offset)
                addr = seg.addr + offset
                expect = seg.data[offset:offset + n]
                got = self._read_block_with_retry(addr, n)
                if got != expect:
                    for i in range(n):
                        if got[i] != expect[i]:
                            raise RuntimeError("校验失败：地址 0x%08X 期望 0x%02X 实际 0x%02X"
                                               % (addr + i, expect[i], got[i]))
                    raise RuntimeError("校验失败：地址 0x%08X 数据不一致" % addr)
                offset += n
                done += n
                self.progress.emit(80 + int(done * 18 / total))
        self.log.emit("ok", "回读校验通过")

    def _read_block_with_retry(self, addr: int, n: int) -> bytes:
        """回读单块内存：遇到偶发 USB/SWD 传输异常自动重试并降速恢复。"""
        in_place_retried = False
        while True:
            if self._cancel:
                raise _Cancelled()
            try:
                return bytes(self._session.target.read_memory_block8(addr, n))
            except _Cancelled:
                raise
            except Exception as e:
                if self._cancel:
                    raise _Cancelled()
                if not in_place_retried:
                    in_place_retried = True
                    continue
                if not self._try_fallback("回读 0x%08X 传输失败（%s）" % (addr, _brief(e))):
                    raise

    def _reset_and_run(self) -> None:
        """烧录后复位运行：优先默认复位，失败回退软件复位，并确保内核解除停机。"""
        target = self._session.target
        reset_ok = False
        try:
            target.reset()
            reset_ok = True
        except Exception:
            pass
        if not reset_ok:
            try:
                from pyocd.core.target import Target

                target.reset(reset_type=Target.ResetType.SYSRESETREQ)
                reset_ok = True
            except Exception as e:
                self.log.emit("warn", "复位失败（若未接 NRST 引脚请手动断电重启）：%s" % _brief(e))
        try:
            if not hasattr(target, "is_halted") or target.is_halted():
                target.resume()
        except Exception:
            pass

    @Slot()
    def request_cancel(self) -> None:
        # 这个槽由界面线程直连调用：本线程此时正卡在 flash() 里出不来，
        # 走队列的话信号要等 flash() 返回才处理，中止就会失效。
        # 所以这里只允许写标志位 / 发信号，绝不能碰 session。
        if self._cancel:
            return
        self._cancel = True
        self.state.emit("正在中止…")
        self.log.emit("warn", "已请求中止，等当前页/扇区操作结束…")

    # ------------------------------------------------------------------ 内部
    def _check_core(self, target, chip: Chip) -> None:
        """读 CPUID 核对内核，型号选错时给出明确警告，避免往错误的芯片里写。"""
        try:
            cpuid = target.read32(0xE000ED00)
        except Exception:
            return
        name = _CORE_PARTS.get((cpuid >> 4) & 0xFFF, "")
        if not name:
            return
        self.log.emit("info", "  内核 %s（CPUID 0x%08X）" % (name, cpuid))
        expect = _expected_core(chip)
        if expect and expect != name:
            self.log.emit("warn", "  内核为 %s，与所选 %s（应为 %s）不符，请核对型号后再下载"
                          % (name, chip.part, expect))

    def _close_session(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
        self._session = None

    @property
    def is_connected(self) -> bool:
        return self._session is not None


def _is_all_byte(data: bytes, value: int) -> bool:
    if not data:
        return True
    b = value & 0xFF
    return data == bytes([b]) * len(data)


def _diagnose_hint(e: Exception) -> str:
    """把常见底层异常翻译成现场可操作的排查建议。"""
    low = str(e).lower()
    if "no ack" in low or "swd" in low or "dpidr" in low or "transfer fault" in low:
        return "请检查 SWDIO/SWCLK/GND 接线与目标板供电；若旧程序关了调试口或进了低功耗，请接上 NRST 线并改用「复位下连接(under-reset)」"
    if "init timed out" in low or "flash init" in low:
        return "Flash 算法初始化超时：请尝试勾选「兼容模式」、降低速度到 100~500 kHz，或确认芯片型号/读保护（RDP）状态"
    if "overflowed stack" in low:
        return "Flash 算法栈溢出：请核对所选芯片型号是否与实物 RAM 大小一致"
    if "timed out" in low or "timeout" in low:
        return "操作超时：请降低 SWD 时钟（100~500 kHz）、缩短杜邦线，或勾选「兼容模式（单包传输）」"
    if "access denied" in low or "in use" in low or "busy" in low or "open failed" in low:
        return "USB 探针可能被 Keil / IAR / 其他下载软件占用，请先关闭后重试"
    if "locked" in low or "readout" in low or "protect" in low or "write protect" in low:
        return "目标芯片可能开启了读/写保护，请先解除保护或勾选「全片擦除」重试"
    return ""


def _brief(e: Exception) -> str:
    text = str(e).strip()
    if not text:
        text = e.__class__.__name__
    return text.splitlines()[0]


def _size_text(n: int) -> str:
    """容量显示：小于 1 KB 的按字节，避免 OTP 区显示成 0 KB。"""
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return "%d MB" % (n // (1024 * 1024))
    if n >= 1024:
        return "%d KB" % (n // 1024) if n % 1024 == 0 else "%.1f KB" % (n / 1024.0)
    return "%d B" % n
