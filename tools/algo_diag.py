# -*- coding: utf-8 -*-
"""诊断 Flash 算法的 RAM 分配：打印内存映射、页大小、栈范围。

用来定位 `flash algorithm overflowed stack` 这类问题。
运行：.venv\\Scripts\\python.exe tools/algo_diag.py [型号]
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.core.chips import ChipLibrary  # noqa: E402


def main() -> int:
    part = sys.argv[1] if len(sys.argv) > 1 else "HC32F4A0SGTB"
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
        print("没有探针")
        return 1
    probe = probes[0]
    print("探针:", probe.product_name, probe.unique_id)

    session = Session(probe, target_override=chip.target_name,
                      options={"frequency": 1000000, "connect_mode": "halt",
                               "hide_programming_progress": True})
    session.open()
    target = session.target
    print("目标:", target.part_number.upper())

    print("\n== 内存映射 ==")
    for r in target.memory_map:
        flag = " default" if getattr(r, "is_default", False) else ""
        print("  %-24s %#010x-%#010x %8d B  %s%s"
              % (r.name, r.start, r.end, r.length, r.type, flag))

    print("\n== Flash 区域与算法 ==")
    for r in target.memory_map:
        if not r.is_flash:
            continue
        sub = list(getattr(r, "submap", []) or [])
        regions = sub if sub else [r]
        for fr in regions:
            algo = getattr(fr, "algo", None)
            print("  %s  %#010x-%#010x  page=%d sector=%d"
                  % (fr.name, fr.start, fr.end, fr.page_size, fr.sector_size))
            if not algo:
                print("      无算法")
                continue
            bs = algo.get("begin_stack", 0)
            es = algo.get("end_stack", 0)
            la = algo.get("load_address", 0)
            ins = len(algo.get("instructions", [])) * 4
            buf = algo.get("page_buffers", [])
            print("      load=%#010x code=%d B  begin_stack=%#010x end_stack=%#010x 栈=%d B"
                  % (la, ins, bs, es, bs - es))
            print("      page_buffers=%s" % ([hex(b) for b in buf],))
            if es:
                ram_start = es
                for m in target.memory_map:
                    if m.type == "ram" and m.start <= es <= m.end:
                        ram_start = m.start
                        break
                print("      栈底距 RAM 起点: %d B" % (es - ram_start))
    session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
