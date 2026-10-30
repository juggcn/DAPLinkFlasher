# -*- coding: utf-8 -*-
"""对比不同型号的 Flash 算法初始化，定位 overflowed stack。"""
import sys

sys.path.insert(0, r"D:/soft/DAP")

from app.core.chips import ChipLibrary

lib = ChipLibrary()
lib.register_packs()

from pyocd.core.session import Session
from pyocd.probe.aggregator import DebugProbeAggregator

probe = DebugProbeAggregator.get_all_connected_probes()[0]

for part in ("hc32f4a0sgtb", "hc32f4a0sitb"):
    s = Session(probe, target_override=part,
                options={"frequency": 1000000, "connect_mode": "halt",
                         "hide_programming_progress": True})
    s.open()
    t = s.target
    r = t.memory_map.get_region_for_address(0)
    algo = r.algo
    print("=== %s  region=%s page=%d" % (part, r.name, r.page_size))
    print("    begin_stack=%#010x  end_stack=%#010x  栈=%d"
          % (algo["begin_stack"], algo["end_stack"],
             algo["begin_stack"] - algo["end_stack"]))
    print("    page_buffers=%s" % ([hex(b) for b in algo["page_buffers"]],))
    print("    load=%#010x code=%d" % (algo["load_address"], len(algo["instructions"]) * 4))
    try:
        r.flash.init(r.flash.Operation.ERASE)
        print("    Init 成功")
    except Exception as e:
        print("    Init 失败: %s: %s" % (type(e).__name__, str(e).splitlines()[0]))
    s.close()
