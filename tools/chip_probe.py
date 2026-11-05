# -*- coding: utf-8 -*-
"""芯片体检：连接目标后逐项验证，用来定位 "flash init timed out" 这类问题。

做四件事，任何一步失败就停，便于判断问题出在哪一层：
  1. 打印内存映射与算法在 RAM 里的落点
  2. 往算法要用的 RAM 区域写数据再读回，确认这块 RAM 真实可用
  3. 只调算法 Init（不擦不写）
  4. Init 通过后再试擦一个扇区（会破坏该扇区内容）

运行：.venv\\Scripts\\python.exe tools\\chip_probe.py HC32F460JEUA
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.core.chips import ChipLibrary  # noqa: E402


def size_text(n: int) -> str:
    if n >= 1024 * 1024:
        return "%d MB" % (n // (1024 * 1024))
    if n >= 1024:
        return "%d KB" % (n // 1024)
    return "%d B" % n


def main() -> int:
    part = sys.argv[1] if len(sys.argv) > 1 else "HC32F460JEUA"
    lib = ChipLibrary()
    lib.register_packs()
    chip = lib.by_name(part)
    if chip is None:
        print("型号不存在:", part)
        return 1

    from pyocd.core.session import Session
    from pyocd.probe.aggregator import DebugProbeAggregator

    probes = DebugProbeAggregator.get_all_connected_probes()
    if not probes:
        print("没有探针（检查是否被其它软件占用）")
        return 1
    probe = probes[0]
    print("探针:", probe.product_name, probe.unique_id)
    print("目标型号:", part, "target =", chip.target_name)

    session = Session(probe, target_override=chip.target_name,
                      options={"frequency": 1000000, "connect_mode": "halt",
                               "hide_programming_progress": True})
    session.open()
    t = session.target
    print("已连接:", t.part_number.upper())

    print("\n== 1. 内存映射 ==")
    for r in t.memory_map:
        print("  %-8s %#010x-%#010x %8s %s%s"
              % (r.name, r.start, r.end, size_text(r.length), r.type.name,
                 "  default" if r.is_default else ""))

    print("\n== 2. Flash 算法 ==")
    region = t.memory_map.get_region_for_address(chip.flash_base)
    algo = getattr(region, "algo", None)
    if not algo:
        print("  没拿到算法，region 无法烧录")
        session.close()
        return 2
    load, code = algo["load_address"], len(algo["instructions"]) * 4
    begin, end = algo["begin_stack"], algo["end_stack"]
    print("  page_size=%d sector_size=%d" % (region.page_size, region.sector_size))
    print("  代码   %#010x - %#010x  (%d B)" % (load, load + code - 1, code))
    print("  缓冲   %s" % [hex(b) for b in algo["page_buffers"]])
    print("  栈     %#010x 向下 %d B 到 %#010x" % (begin, begin - end, end))

    print("\n== 3. RAM 可写性 ==")
    bad = 0
    for addr in (load, begin, end, end + 0x100):
        try:
            t.write32(addr, 0xA5A5A5A5)
            v = t.read32(addr)
            ok = v == 0xA5A5A5A5
            print("  %#010x  %s" % (addr, "可读写" if ok else "读回 %#010x 不一致" % v))
            bad += 0 if ok else 1
        except Exception as e:
            print("  %#010x  访问失败: %s" % (addr, str(e).splitlines()[0]))
            bad += 1
    if bad:
        print("  !! 算法要用的 RAM 有 %d 处不可用，Init 一定失败" % bad)

    print("\n== 4. 算法 Init ==")
    t0 = time.time()
    try:
        region.flash.init(region.flash.Operation.ERASE)
        print("  成功，用时 %.2f s" % (time.time() - t0))
    except Exception as e:
        print("  失败，用时 %.2f s：%s" % (time.time() - t0, str(e).splitlines()[0]))
        # 看 CPU 停在哪：PC 落在算法区说明卡在算法里，落在别处说明跑飞了
        try:
            t.halt()
            regs = {}
            for name in ("pc", "sp", "lr", "ipsr", "xpsr"):
                try:
                    regs[name] = t.read_core_register(name)
                except Exception:
                    regs[name] = None
            print("  PC=%s SP=%s LR=%s IPSR=%s xPSR=%s"
                  % tuple(("%#010x" % regs[k]) if regs[k] is not None else "?"
                          for k in ("pc", "sp", "lr", "ipsr", "xpsr")))
            if regs["pc"] is not None:
                if load <= regs["pc"] < load + code:
                    print("  -> PC 在算法代码区内，算法在跑但没退出（多半在等某个硬件标志）")
                else:
                    print("  -> PC 不在算法区，算法没跑起来或已跑飞")
            first = t.read32(load)
            print("  算法首字: %#010x（内存里真是算法代码吗）" % first)
        except Exception as e2:
            print("  读诊断信息失败: %s" % str(e2).splitlines()[0])
        session.close()
        return 3

    print("\n== 5. 擦除第一个扇区 ==")
    if "--erase" not in sys.argv:
        print("  跳过（加 --erase 参数才会真擦，会清掉 0x%08X 起 %d 字节）"
              % (chip.flash_base, region.sector_size))
        session.close()
        return 0
    t0 = time.time()
    try:
        region.flash.erase_sector(chip.flash_base)
        print("  成功，用时 %.2f s" % (time.time() - t0))
    except Exception as e:
        print("  失败，用时 %.2f s：%s" % (time.time() - t0, str(e).splitlines()[0]))
        session.close()
        return 4

    session.close()
    print("\n全部通过：连接、RAM、Init、擦除都正常。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
