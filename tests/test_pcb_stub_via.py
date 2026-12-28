#!/usr/bin/env python3
"""test_pcb_stub_via.py — 电源/地 stub 与过孔避让、同网过孔去重（离线，不连 EDA）

覆盖本轮修复的 via-in-pad 与布线交互问题：
1) _power_stubs 生成的 stub 线段不能从既有过孔（如 via-in-pad 落下的孔）身上穿过；
2) stub 过孔落点避开既有异网过孔；
3) _dedupe_vias 合并同网、孔心过近的重复过孔（避免 Hole to Hole 0mil）。
"""

import importlib.util
import math
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "pcb_stub_router_test", str(VAULT_DIR / "cortexia_pcb_router.py"))
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def pseg(px, py, a, b):
    ax, ay = a; bx, by = b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def main():
    box = {"minX": 0, "minY": 0, "maxX": 2000, "maxY": 2000}
    base_opts = {"plane_nets": ("GND",), "box": box, "silk_boxes": [], "keepouts": [],
                 "stub_distance": 60}

    # 目标 GND SMD 焊盘
    pad = {"net": "GND", "x": 500.0, "y": 500.0, "w": 20.0, "h": 20.0, "th": False, "layer": 1}

    # 1) 既有过孔正好落在默认 stub 方向（+y 方向 dist=60 -> (500,560)）附近的线段上
    block_via = {"net": "3V3", "x": 500.0, "y": 560.0, "dia": 20.0, "hole": 12.0}
    stubs, vias = router._power_stubs([pad], dict(base_opts), avoid_vias=[block_via],
                                      all_pads=[pad])
    ok = True
    for s in stubs:
        if pseg(block_via["x"], block_via["y"], tuple(s["a"]), tuple(s["b"])) < 12.0 + 10.0 + router.CLEAR - 1e-6:
            ok = False
    check("stub 线段避开既有异网过孔（不穿过）", ok,
          f"stubs={stubs}")

    # 2) 若默认 8 方向全被一个同心挡块占据，stub 落点仍不得压在该异网过孔上
    #    这里放一个就在焊盘旁边（几乎重合）的异网过孔，stub 应改去别处或不生成
    near_via = {"net": "3V3", "x": 500.0, "y": 505.0, "dia": 20.0, "hole": 12.0}
    stubs2, vias2 = router._power_stubs([pad], dict(base_opts), avoid_vias=[near_via],
                                        all_pads=[pad])
    ok2 = True
    for v in vias2:
        if math.hypot(v["x"] - near_via["x"], v["y"] - near_via["y"]) < 12.0 + 10.0 + router.CLEAR - 1e-6:
            ok2 = False
    check("stub 过孔落点避开既有异网过孔铜盘", ok2, f"vias={vias2}")

    # 3) 同网近邻过孔去重
    vins = [
        {"net": "GND", "x": 100.0, "y": 100.0, "hole": 12.0, "dia": 24.0},
        {"net": "GND", "x": 100.0, "y": 103.0, "hole": 12.0, "dia": 24.0},  # 孔壁重叠，应合并
        {"net": "GND", "x": 200.0, "y": 200.0, "hole": 12.0, "dia": 24.0},  # 远离，保留
        {"net": "3V3", "x": 100.0, "y": 100.0, "hole": 12.0, "dia": 24.0},  # 异网同点，保留
    ]
    out = router._dedupe_vias(vins)
    gnd = [v for v in out if v["net"] == "GND"]
    check("同网过近过孔合并为一个", len(gnd) == 2, f"gnd={gnd}")
    check("异网同点过孔不被误删", len([v for v in out if v["net"] == "3V3"]) == 1, f"out={out}")

    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
