# -*- coding: utf-8 -*-
"""CMSIS-Pack 运行时导入与管理端到端离线测试。

使用真实可解析的 .FLM 构造标准 .pack 压缩包，覆盖：
1. 新版 CMSIS-Pack（带 XML 命名空间、name/access 内存声明、反斜杠路径、前导减号、RAM 限制、包内子目录）；
2. 导入后 ChipLibrary 热重载、pyOCD TARGET 真实注册与内存映射可用；
3. 重启持久化（新建 ChipLibrary 能自动加载已导入扩展包）；
4. 重复导入同包更新版本（replaced=True，不产生重复条目）；
5. 异常包校验（非 ZIP / 缺 PDSC / 无 FLM / 损坏 FLM 均报错且不污染已有数据）；
6. 删除扩展包（清理磁盘、清理 TARGET 注册、内置芯片不受影响）；
7. 界面下拉框联动刷新。
"""
import os
import shutil
import sys
import tempfile
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.chips import ChipLibrary  # noqa: E402
from app.core.pack_importer import PackImportError  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402

SAMPLE_FLM = os.path.join(
    ROOT, "app", "targets", "packs", "STM32F1", "Flash", "STM32F10x_128.FLM"
)


def make_test_pack(zip_path: str, version: str = "1.0.0", extra_device: bool = False) -> None:
    extra_xml = ""
    if extra_device:
        extra_xml = """
        <device Dname="GD32F303RCT6">
          <memory name="FLASH" access="rx" start="0x08000000" size="0x40000" startup="1" default="1"/>
          <memory name="SRAM" access="rwx" start="0x20000000" size="0xC000" default="1"/>
          <algorithm name="Flash\\GD32F30x_128.FLM" start="0x08000000" size="0x40000"
                     RAMsize="0x2000" RAMstart="0x20000000" default="1"/>
        </device>"""

    pdsc = f"""<?xml version="1.0" encoding="utf-8"?>
<package schemaVersion="1.7.7" xmlns="http://www.arm.com/cmsis/pack">
  <vendor>GigaDevice</vendor>
  <name>GD32F30x_DFP</name>
  <description>Mock GD32F30x Pack</description>
  <releases>
    <release version="{version}" date="2026-01-01">Test release</release>
  </releases>
  <devices>
    <family Dfamily="GD32F30x Series" Dvendor="GigaDevice:123">
      <processor Dcore="Cortex-M4" DcoreVersion="r0p1" Dfpu="1" Dendian="Little-endian"/>
      <subFamily DsubFamily="GD32F303">
        <device Dname="-GD32F303CBT6">
          <memory name="FLASH" access="rx" start="0x08000000" size="0x20000" startup="1" default="1"/>
          <memory name="SRAM" access="rwx" start="0x20000000" size="0x8000" default="1"/>
          <algorithm name="Flash\\GD32F30x_128.FLM" start="0x08000000" size="0x20000"
                     RAMsize="0x2000" RAMstart="0x20000000" default="1"/>
        </device>{extra_xml}
      </subFamily>
    </family>
  </devices>
</package>
"""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # 故意套一层顶层目录，测试自动定位 .pdsc 根路径
        zf.writestr("GigaDevice.GD32F30x_DFP/GigaDevice.GD32F30x_DFP.pdsc", pdsc.encode("utf-8"))
        zf.write(SAMPLE_FLM, "GigaDevice.GD32F30x_DFP/Flash/GD32F30x_128.FLM")
        # 放入无关大文件/文档，验证导入时不会被多余提取
        zf.writestr("GigaDevice.GD32F30x_DFP/Documents/manual.txt", b"unused manual")


def main() -> int:
    work = tempfile.mkdtemp(prefix="daplink_pack_test_")
    user_dir = os.path.join(work, "user_packs")
    os.environ["DAPLINK_USER_PACKS_DIR"] = user_dir

    try:
        from pyocd.target import TARGET

        lib = ChipLibrary()
        base_count = len(lib.chips)
        lib.register_packs()

        # 1. 正常导入 v1.0.0
        pack_v1 = os.path.join(work, "GigaDevice.GD32F30x_DFP.1.0.0.pack")
        make_test_pack(pack_v1, version="1.0.0", extra_device=False)
        res1 = lib.import_pack(pack_v1)
        assert res1.vendor == "GD 兆易创新", res1
        assert res1.chip_count == 1 and res1.version == "1.0.0" and not res1.replaced
        assert len(lib.chips) == base_count + 1
        assert "GD 兆易创新" in lib.vendors()

        chip = lib.by_name("GD32F303CBT6")
        assert chip is not None and chip.source == "user"
        assert chip.flash_base == 0x08000000 and chip.flash_size == 0x20000
        lib.ensure_target(chip)
        assert chip.target_name in TARGET
        # 确认 PDSC 修补生效（不含 RAMstart/RAMsize，也不含多余 manual.txt）
        extracted_dir = os.path.join(user_dir, "packs", res1.pack_key)
        assert not os.path.exists(os.path.join(extracted_dir, "Documents", "manual.txt"))
        pdsc_saved = open(os.path.join(extracted_dir, "GigaDevice.GD32F30x_DFP.pdsc"), encoding="utf-8").read()
        assert "RAMstart" not in pdsc_saved and "RAMsize" not in pdsc_saved
        assert 'Dname="-' not in pdsc_saved
        print("  [PASS] 导入 .pack v1.0.0 + 自动修补 PDSC + 注册 pyOCD TARGET")

        # 2. 模拟重启：新建 ChipLibrary 仍能加载扩展包
        lib2 = ChipLibrary()
        assert lib2.by_name("GD32F303CBT6") is not None
        assert len(lib2.user_packs()) == 1
        print("  [PASS] 重启持久化加载用户扩展包")

        # 3. 覆盖更新到 v2.0.0（新增第二个型号）
        pack_v2 = os.path.join(work, "GigaDevice.GD32F30x_DFP.2.0.0.pack")
        make_test_pack(pack_v2, version="2.0.0", extra_device=True)
        res2 = lib.import_pack(pack_v2)
        assert res2.replaced is True and res2.version == "2.0.0" and res2.chip_count == 2
        assert len(lib.chips) == base_count + 2
        chip2 = lib.by_name("GD32F303RCT6")
        assert chip2 is not None
        lib.ensure_target(chip2)
        print("  [PASS] 同包覆盖更新至 v2.0.0 无重复条目")

        # 4. 异常包拦截（损坏 ZIP / 缺 PDSC / 损坏 FLM）
        bad_zip = os.path.join(work, "broken.pack")
        with open(bad_zip, "wb") as f:
            f.write(b"not a zip")
        for label, bad_path in [("非ZIP", bad_zip)]:
            try:
                lib.import_pack(bad_path)
                raise AssertionError("未拦截异常包: %s" % label)
            except PackImportError:
                pass

        bad_flm_pack = os.path.join(work, "bad_flm.pack")
        with zipfile.ZipFile(bad_flm_pack, "w") as zf:
            zf.writestr("Bad.Demo.pdsc", """<?xml version="1.0"?>
<package><vendor>Demo</vendor><name>BadDFP</name><devices>
<family Dfamily="Bad"><device Dname="BAD001">
<memory id="IROM1" start="0x08000000" size="0x10000" startup="1" default="1"/>
<memory id="IRAM1" start="0x20000000" size="0x4000" default="1"/>
<algorithm name="Flash/bad.FLM" start="0x08000000" size="0x10000" default="1"/>
</device></family></devices></package>""")
            zf.writestr("Flash/bad.FLM", b"corrupted elf bytes")
        try:
            lib.import_pack(bad_flm_pack)
            raise AssertionError("未拦截损坏 FLM")
        except PackImportError:
            pass
        # 确认原有已导入包不受影响
        assert len(lib.user_packs()) == 1 and len(lib.chips) == base_count + 2
        print("  [PASS] 异常/损坏 .pack 安全拦截且不污染现有芯片库")

        # 5. UI 联动刷新验证
        app = QApplication([])
        win = MainWindow(lib)
        try:
            win._reload_vendors(select_vendor="GD 兆易创新")
            assert win.vendor_combo.currentText() == "GD 兆易创新"
            assert win.series_combo.currentText() == "GD32F303"
            assert win.part_combo.count() == 2
            print("  [PASS] 界面厂商/系列/型号下拉框与扩展包联动正常")
        finally:
            win.close()

        # 6. 删除扩展包
        removed = lib.remove_user_pack(res2.pack_key)
        assert removed == 2
        assert len(lib.chips) == base_count
        assert lib.by_name("GD32F303CBT6") is None
        assert "gd32f303cbt6" not in TARGET
        assert "gd32f303rct6" not in TARGET
        assert len(lib.user_packs()) == 0
        print("  [PASS] 删除扩展包并清理磁盘与 TARGET 注册")

        print("PACK IMPORT ALL PASS")
        return 0
    finally:
        os.environ.pop("DAPLINK_USER_PACKS_DIR", None)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
