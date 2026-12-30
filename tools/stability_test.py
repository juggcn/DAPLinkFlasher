# -*- coding: utf-8 -*-
"""稳定性与兼容性离线回归测试。

覆盖本次重构的全部关键点（无需真实硬件）：
1. STM32F4 非均匀大扇区（16KB / 64KB / 128KB）跨 32KB 写入：
   - 每个物理扇区只擦除一次，绝不互擦已写数据；
   - 每 32KB 正常重初始化算法（init/cleanup），最终整片回读逐字节一致；
2. 非对齐分段 / 同页多段 HEX：合并为单页写，不重复编程同一页；
3. 全片擦除隔离：存在 OTP（HC32）与外置 QSPI（STM32F469）时，绝不触碰非主 Flash；
4. 写入中途报错：自动按阶梯降速 + 开启单包兼容模式，对失败扇区重新擦除并从该扇区首页重写，最终校验通过；
5. 全空页（0xFF）自动跳过编程以提速，同时保持 Flash 内容与回读校验一致；
6. 连接模式自动回退（halt → pre-reset → under-reset）与失败后坏会话清理；
7. 严格 BIN 起始地址校验与带 UTF-8 BOM 的 HEX 解析。
"""
import os
import sys
import tempfile
from dataclasses import dataclass

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QCoreApplication  # noqa: E402

from app.core import firmware as fwmod  # noqa: E402
from app.core.chips import ChipLibrary  # noqa: E402
from app.core.worker import (  # noqa: E402
    Programmer,
    _expected_core,
    _next_fallback,
    build_write_plan,
)


@dataclass
class _Info:
    base_addr: int
    size: int


class MockFlashOp:
    ERASE = 1
    PROGRAM = 2


class MockFlash:
    """模拟真实 NOR Flash 行为：
    - 只能把 1 写成 0（未擦除重复写会模拟真实位与损坏！）
    - erase_sector 把整个物理扇区刷成 0xFF
    - 记录所有擦除、编程、init/cleanup 次数与地址
    """
    Operation = MockFlashOp

    def __init__(self, base: int, size: int, sector_layout, page_size: int = 1024,
                 fail_program_once_at=None, is_erase_all_supported: bool = True):
        self.base = base
        self.size = size
        self.sector_layout = sector_layout  # [(start_offset, sector_size), ...]
        self.page_size = page_size
        self.mem = bytearray([0xAA] * size)  # 初始为旧固件非空数据
        self.erased_sectors = []
        self.programmed_pages = []
        self.init_calls = []
        self.cleanup_calls = 0
        self.erase_all_calls = 0
        self.is_erase_all_supported = is_erase_all_supported
        self._active = None
        self._fail_once_at = fail_program_once_at
        self._failed_once = False

    def get_sector_info(self, addr: int):
        if not (self.base <= addr < self.base + self.size):
            return None
        off = addr - self.base
        sec_size = self.sector_layout[0][1]
        for start_off, sz in self.sector_layout:
            if off >= start_off:
                sec_size = sz
        sbase = self.base + (off // sec_size) * sec_size
        return _Info(base_addr=sbase, size=sec_size)

    def get_page_info(self, addr: int):
        if not (self.base <= addr < self.base + self.size):
            return None
        off = addr - self.base
        pbase = self.base + (off // self.page_size) * self.page_size
        return _Info(base_addr=pbase, size=self.page_size)

    def init(self, op):
        self._active = op
        self.init_calls.append(op)

    def cleanup(self):
        self._active = None
        self.cleanup_calls += 1

    def erase_all(self):
        assert self._active == self.Operation.ERASE
        self.erase_all_calls += 1
        self.mem[:] = b"\xFF" * self.size

    def erase_sector(self, addr: int):
        assert self._active == self.Operation.ERASE
        sinfo = self.get_sector_info(addr)
        assert sinfo is not None and sinfo.base_addr == addr
        self.erased_sectors.append(addr)
        off = addr - self.base
        self.mem[off:off + sinfo.size] = b"\xFF" * sinfo.size

    def program_page(self, addr: int, data: bytes):
        assert self._active == self.Operation.PROGRAM
        assert len(data) == self.page_size
        off = addr - self.base
        if self._fail_once_at is not None and addr == self._fail_once_at and not self._failed_once:
            self._failed_once = True
            # 模拟写到一半崩溃：前半页变成坏数据（部分位已从 1 变 0）
            for i in range(self.page_size // 2):
                self.mem[off + i] &= 0x00
            raise RuntimeError("flash program page timed out")
        # 真实 NOR Flash 特性：未擦除的 0 位不能变回 1
        for i, b in enumerate(data):
            self.mem[off + i] &= b
        self.programmed_pages.append(addr)


class MockRegion:
    def __init__(self, name: str, start: int, length: int, flash: MockFlash, is_flash: bool = True):
        self.name = name
        self.start = start
        self.length = length
        self.end = start + length - 1
        self.flash = flash
        self.is_flash = is_flash
        self.is_ram = not is_flash
        self.is_default = True
        self.erased_byte_value = 0xFF


class MockMemoryMap:
    def __init__(self, regions):
        self._regions = list(regions)

    def __iter__(self):
        return iter(self._regions)

    def get_region_for_address(self, addr: int):
        for r in self._regions:
            if r.start <= addr <= r.end:
                return r
        return None


class MockTarget:
    def __init__(self, part_number: str, regions):
        self.part_number = part_number
        self.memory_map = MockMemoryMap(regions)
        self.reset_and_halt_calls = 0
        self.reset_calls = 0
        self.resume_calls = 0
        self._halted = True

    def reset_and_halt(self, reset_type=None):
        self.reset_and_halt_calls += 1
        self._halted = True

    def halt(self):
        self._halted = True

    def reset(self, reset_type=None):
        self.reset_calls += 1
        self._halted = False

    def is_halted(self):
        return self._halted

    def resume(self):
        self.resume_calls += 1
        self._halted = False

    def read_memory_block8(self, addr: int, n: int):
        r = self.memory_map.get_region_for_address(addr)
        assert r is not None
        off = addr - r.start
        return bytes(r.flash.mem[off:off + n])


class MockProbe:
    def __init__(self, uid="MOCK-001"):
        self.unique_id = uid
        self.product_name = "Mock DAPLink"
        self.clock = 1_000_000

    def set_clock(self, hz: int):
        self.clock = hz


class MockSession:
    def __init__(self, target: MockTarget, probe=None):
        self.target = target
        self.probe = probe or MockProbe()
        self.closed = False

    def close(self):
        self.closed = True


def test_stm32f4_large_sectors_no_reerase(lib: ChipLibrary):
    """STM32F4 256KB 镜像跨 16K/64K/128K 扇区，每个扇区必须只擦 1 次且整片校验通过。"""
    chip = lib.by_name("STM32F407ZG")
    assert chip is not None
    layout = [(0x0, 16 * 1024), (0x10000, 64 * 1024), (0x20000, 128 * 1024)]
    main_flash = MockFlash(0x08000000, 1024 * 1024, layout, page_size=1024)
    qspi_flash = MockFlash(0x90000000, 1024 * 1024, [(0x0, 64 * 1024)], page_size=1024)
    target = MockTarget("STM32F407ZG", [
        MockRegion("IROM1", 0x08000000, 1024 * 1024, main_flash),
        MockRegion("QSPI", 0x90000000, 1024 * 1024, qspi_flash),
    ])

    # 256 KB 固件：覆盖 4 个 16K 扇区 + 1 个 64K 扇区 + 1 个 128K 扇区
    # 中间夹带 4 KB 全 0xFF 空白页检验跳过逻辑
    data = bytearray((i * 37 + 11) & 0xFF for i in range(256 * 1024))
    data[0x12000:0x13000] = b"\xFF" * 4096
    tmp = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
    tmp.write(data)
    tmp.close()

    try:
        prog = Programmer(lib)
        prog._session = MockSession(target)
        prog._chip = chip
        prog._probe_uid = "MOCK-001"
        prog._frequency = 1_000_000
        prog._connect_mode = "auto"
        prog._safe_mode = False
        results = []
        prog.finished.connect(lambda ok, msg: results.append((ok, msg)))

        prog.flash({
            "path": tmp.name,
            "chip": chip,
            "base": chip.flash_base,
            "verify": True,
            "chip_erase": False,
            "reset": True,
            "frequency": 1_000_000,
            "probe_uid": "MOCK-001",
            "connect_mode": "auto",
            "safe_mode": False,
        })
        assert results and results[0][0], "STM32F4 烧录失败: %s" % (results,)
        # 6 个扇区（4x16K + 1x64K + 1x128K），绝不允许重复擦除！
        expected_sectors = [0x08000000, 0x08004000, 0x08008000, 0x0800C000, 0x08010000, 0x08020000]
        assert main_flash.erased_sectors == expected_sectors, (
            "扇区擦除列表异常: %s" % ([hex(x) for x in main_flash.erased_sectors],)
        )
        # 256 页中跳过了 4 个全 0xFF 页，应实际编程 252 页
        assert len(main_flash.programmed_pages) == 252, len(main_flash.programmed_pages)
        # 每 32KB 重初始化一次算法，应出现多次 PROGRAM init（大于 1）
        prog_inits = [op for op in main_flash.init_calls if op == MockFlashOp.PROGRAM]
        assert len(prog_inits) >= 7, "未按 32KB 周期重初始化算法: %d" % len(prog_inits)
        # 回读内容完全一致
        assert bytes(main_flash.mem[:len(data)]) == bytes(data)
        # 擦写前已复位停机，完成后已复位
        assert target.reset_and_halt_calls >= 1
        assert target.reset_calls == 1
        # 外置 QSPI 绝不能被碰
        assert qspi_flash.erase_all_calls == 0 and not qspi_flash.erased_sectors
        print("  [PASS] STM32F4 大扇区分块写入无互擦 + 跳过空页 + 周期重初始化")
    finally:
        os.unlink(tmp.name)


def test_chip_erase_never_touches_otp_or_qspi(lib: ChipLibrary):
    """全片擦除只擦主 Flash，绝不触碰 HC32 OTP 或 STM32F469 QSPI。"""
    chip = lib.by_name("HC32F460JEUA")
    assert chip is not None
    main_flash = MockFlash(0x00000000, 512 * 1024, [(0x0, 8192)], page_size=512)
    otp_flash = MockFlash(0x03000C00, 1020, [(0x0, 1020)], page_size=1020)
    target = MockTarget("HC32F460JEUA", [
        MockRegion("IROM1", 0x00000000, 512 * 1024, main_flash),
        MockRegion("IROM2", 0x03000C00, 1020, otp_flash),
    ])
    data = bytes((i * 13 + 5) & 0xFF for i in range(16 * 1024))
    tmp = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
    tmp.write(data)
    tmp.close()

    try:
        prog = Programmer(lib)
        prog._session = MockSession(target)
        prog._chip = chip
        prog._probe_uid = "MOCK-001"
        prog._frequency = 1_000_000
        prog._connect_mode = "auto"
        prog._safe_mode = False
        results = []
        prog.finished.connect(lambda ok, msg: results.append((ok, msg)))

        prog.flash({
            "path": tmp.name,
            "chip": chip,
            "base": chip.flash_base,
            "verify": True,
            "chip_erase": True,
            "reset": False,
            "frequency": 1_000_000,
            "probe_uid": "MOCK-001",
            "connect_mode": "auto",
            "safe_mode": False,
        })
        assert results and results[0][0], "HC32 全片擦除烧录失败: %s" % (results,)
        assert main_flash.erase_all_calls == 1
        assert main_flash.erased_sectors == [], "全片擦除后不应再重复按扇区擦除"
        assert otp_flash.erase_all_calls == 0 and not otp_flash.erased_sectors, "误触 OTP 区！"
        assert bytes(main_flash.mem[:len(data)]) == data
        print("  [PASS] 全片擦除严格限定主 Flash，未触碰 OTP，且无二次扇区擦除")
    finally:
        os.unlink(tmp.name)


def test_mid_sector_failure_reerases_and_recovers(lib: ChipLibrary):
    """扇区写到一半超时（留下半写坏位），自动降速 + 单包模式 + 重擦该扇区并重写成功。"""
    chip = lib.by_name("STM32F407ZG")
    layout = [(0x0, 16 * 1024), (0x10000, 64 * 1024), (0x20000, 128 * 1024)]
    # 在 64KB 扇区的第 10 页（0x08012800）模拟写到一半超时并破坏数据
    main_flash = MockFlash(0x08000000, 1024 * 1024, layout, page_size=1024,
                           fail_program_once_at=0x08012800)
    target = MockTarget("STM32F407ZG", [
        MockRegion("IROM1", 0x08000000, 1024 * 1024, main_flash),
    ])
    data = bytes(((i * 19 + 3) & 0xFE) | 0x01 for i in range(96 * 1024))
    tmp = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
    tmp.write(data)
    tmp.close()

    try:
        prog = Programmer(lib)
        prog._session = MockSession(target)
        prog._chip = chip
        prog._probe_uid = "MOCK-001"
        prog._frequency = 4_000_000
        prog._connect_mode = "auto"
        prog._safe_mode = False
        reopen_calls = []

        def fake_reopen(freq, safe=None):
            reopen_calls.append((freq, safe))
            prog._session = MockSession(target)
            prog._frequency = freq
            prog._safe_mode = bool(safe)
            prog.speed_changed.emit(freq)

        prog._reopen = fake_reopen
        speeds = []
        results = []
        prog.speed_changed.connect(lambda hz: speeds.append(hz))
        prog.finished.connect(lambda ok, msg: results.append((ok, msg)))

        prog.flash({
            "path": tmp.name,
            "chip": chip,
            "base": chip.flash_base,
            "verify": True,
            "chip_erase": False,
            "reset": False,
            "frequency": 4_000_000,
            "probe_uid": "MOCK-001",
            "connect_mode": "auto",
            "safe_mode": False,
        })
        assert results and results[0][0], "中途故障恢复失败: %s" % (results,)
        assert reopen_calls == [(1_000_000, True)], "降速/单包回退参数不对: %s" % (reopen_calls,)
        assert speeds == [1_000_000]
        # 0x08010000 扇区应被擦除 2 次（初次 + 失败回滚），其余扇区只擦 1 次
        assert main_flash.erased_sectors.count(0x08010000) == 2
        assert main_flash.erased_sectors.count(0x08000000) == 1
        assert bytes(main_flash.mem[:len(data)]) == data
        print("  [PASS] 扇区写半途故障自动降速+单包模式+重擦重写恢复，整片校验 0 差异")
    finally:
        os.unlink(tmp.name)


def test_unaligned_multisegment_and_bom_hex(lib: ChipLibrary):
    """未对齐多段数据落在同一页内自动合并；带 UTF-8 BOM 的 HEX 正常解析；非法 BIN 地址被拦截。"""
    flash = MockFlash(0x08000000, 64 * 1024, [(0x0, 4096)], page_size=4096)
    fw = fwmod.Firmware(
        path="mem",
        file_type="HEX",
        segments=[
            fwmod.Segment(0x08000100, b"\x11\x22\x33\x44"),
            fwmod.Segment(0x08000200, b"\x55\x66\x77\x88"),
        ],
    )
    plans = build_write_plan(fw, flash, erased_byte=0xFF)
    assert len(plans) == 1 and len(plans[0].pages) == 1
    paddr, pdata = plans[0].pages[0]
    assert paddr == 0x08000000 and len(pdata) == 4096
    assert pdata[0x100:0x104] == b"\x11\x22\x33\x44"
    assert pdata[0x200:0x204] == b"\x55\x66\x77\x88"
    assert pdata[0x104:0x200] == b"\xFF" * (0x200 - 0x104)

    # 带 BOM 的 Intel HEX
    tmp = tempfile.NamedTemporaryFile("wb", suffix=".hex", delete=False)
    tmp.write(b"\xef\xbb\xbf:020000040800F2\r\n:0400000001020304F2\r\n:00000001FF\r\n")
    tmp.close()
    try:
        fw_hex = fwmod.load(tmp.name, 0x08000000)
        assert fw_hex.start == 0x08000000 and fw_hex.segments[0].data == b"\x01\x02\x03\x04"
    finally:
        os.unlink(tmp.name)

    # 非法 BIN 地址必须报错而非静默回退
    assert fwmod.parse_address("0x08004000") == 0x08004000
    for bad in ("", "0xGGGG", "-1", "0x100000000"):
        try:
            fwmod.parse_address(bad)
            raise AssertionError("非法地址未拦截: %r" % bad)
        except fwmod.FirmwareError:
            pass
    print("  [PASS] 同页多段合并 + BOM HEX 容错 + 严格 BIN 地址校验")


def test_fallback_ladder_core_map_and_bad_session_cleanup(lib: ChipLibrary):
    """验证多级降速阶梯、内核映射修正、异常后自动清理坏会话。"""
    # 降速阶梯
    assert _next_fallback(4_000_000, False, 0) == (1_000_000, True)
    assert _next_fallback(1_000_000, True, 1) == (500_000, True)
    assert _next_fallback(500_000, True, 2) == (200_000, True)
    assert _next_fallback(200_000, True, 3) == (100_000, True)
    assert _next_fallback(100_000, True, 4) is None
    assert _next_fallback(100_000, False, 0) == (100_000, True)

    # 内核识别修正
    from app.core.chips import Chip
    c_f0 = Chip("ST", "STM32F030", "STM32F030C8", "STM32F0", 0x08000000, 65536, 0x20000000, 8192, "")
    c_h7 = Chip("ST", "STM32H743", "STM32H743VI", "STM32H7", 0x08000000, 2097152, 0x20000000, 131072, "")
    assert _expected_core(c_f0) == "Cortex-M0"
    assert _expected_core(c_h7) == "Cortex-M7"

    # 异常后坏会话必须关闭并广播断开
    chip = lib.by_name("STM32F103C8")
    bad_flash = MockFlash(0x08000000, 65536, [(0x0, 1024)], page_size=1024)
    def always_fail(addr, data):
        raise RuntimeError("USB transfer error")
    bad_flash.program_page = always_fail
    target = MockTarget("STM32F103C8", [MockRegion("IROM1", 0x08000000, 65536, bad_flash)])
    sess = MockSession(target)

    tmp = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
    tmp.write(b"\x12" * 1024)
    tmp.close()
    try:
        prog = Programmer(lib)
        prog._session = sess
        prog._chip = chip
        prog._probe_uid = "MOCK-001"
        prog._frequency = 100_000
        prog._safe_mode = True
        prog._MAX_RETRIES = 0
        disconnected = []
        prog.connected.connect(lambda ok, name: disconnected.append((ok, name)))

        prog.flash({
            "path": tmp.name,
            "chip": chip,
            "base": chip.flash_base,
            "verify": False,
            "chip_erase": False,
            "reset": False,
            "frequency": 100_000,
            "probe_uid": "MOCK-001",
            "connect_mode": "auto",
            "safe_mode": True,
        })
        assert not prog.is_connected, "失败后未关闭坏会话"
        assert sess.closed, "底层 session 未调用 close()"
        assert (False, "") in disconnected, "失败后未通知界面断开"
        print("  [PASS] 多级降速阶梯 + 内核表修正 + 异常后坏会话自动清理")
    finally:
        os.unlink(tmp.name)


def test_connect_auto_fallback_and_verify_retry(lib: ChipLibrary):
    """验证连接模式 auto 自动回退（halt -> pre-reset -> under-reset）及回读偶发传输错误重试。"""
    chip = lib.by_name("HC32F460JEUA")
    prog = Programmer(lib)
    tried = []

    main_flash = MockFlash(0x00000000, 512 * 1024, [(0x0, 8192)], page_size=512)
    target = MockTarget("HC32F460JEUA", [MockRegion("IROM1", 0x00000000, 512 * 1024, main_flash)])

    def fake_open(uid, c, freq, mode, safe):
        tried.append((mode, freq, safe))
        if mode != "under-reset":
            raise RuntimeError("SWD transfer fault (No ACK)")
        return MockSession(target)

    prog._create_and_open_session = fake_open
    speeds = []
    prog.speed_changed.connect(lambda hz: speeds.append(hz))
    sess, used_mode, used_freq, used_safe = prog._open_with_fallback(
        "MOCK-001", chip, 1_000_000, "auto", False
    )
    assert sess is not None
    assert tried == [
        ("halt", 1_000_000, False),
        ("pre-reset", 500_000, True),
        ("under-reset", 200_000, True),
    ], "自动连接回退顺序异常: %s" % (tried,)
    assert used_mode == "under-reset" and used_freq == 200_000 and used_safe is True

    # 回读偶发一次 USB 错误，自动原地重试成功
    main_flash.mem[:4096] = bytes(range(256)) * 16
    read_calls = {"n": 0}
    orig_read = target.read_memory_block8

    def flaky_read(addr, n):
        read_calls["n"] += 1
        if read_calls["n"] == 1:
            raise RuntimeError("Transient USB timeout")
        return orig_read(addr, n)

    target.read_memory_block8 = flaky_read
    prog._session = sess
    got = prog._read_block_with_retry(0x00000000, 4096)
    assert read_calls["n"] == 2 and got == bytes(range(256)) * 16
    print("  [PASS] 连接模式 auto 自动回退（halt → pre-reset → under-reset）+ 回读偶发错误重试")


def main() -> int:
    app = QCoreApplication([])  # noqa: F841
    lib = ChipLibrary()
    print("运行稳定性与兼容性离线回归测试：")
    test_stm32f4_large_sectors_no_reerase(lib)
    test_chip_erase_never_touches_otp_or_qspi(lib)
    test_mid_sector_failure_reerases_and_recovers(lib)
    test_unaligned_multisegment_and_bom_hex(lib)
    test_fallback_ladder_core_map_and_bad_session_cleanup(lib)
    test_connect_auto_fallback_and_verify_retry(lib)
    print("全部通过！")
    return 0


if __name__ == "__main__":
    sys.exit(main())
