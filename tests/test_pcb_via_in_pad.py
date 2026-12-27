#!/usr/bin/env python3
"""test_pcb_via_in_pad.py — 密脚扇出 pcb_via_in_pad 几何落孔测试（离线，不连 EDA）

覆盖：
1) 相邻异网（GND/3V3）焊盘：落孔会沿长边错开，两孔间距满足异网铜间距（不短路）；
2) 焊盘上已有同网过孔（含偏移的 via-in-pad）→ 跳过，原因「已有同网过孔」；
3) 网络名宽松匹配：nets=["3.3V"] 命中焊盘 net="3V3"；
4) 已是通孔焊盘（hole>0）→ 跳过；
5) 焊盘太小 / 相邻异网铜过近 → 缩到最小直径仍无位则跳过，不硬落。
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "pcb_vip_router_test", str(VAULT_DIR / "cortexia_pcb_router.py"))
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


def pad(net, x, y, number, w=10.63, h=59.05, hole=0):
    return {"number": number, "net": net, "x": x, "y": y, "hole": hole,
            "bb": {"minX": x - w / 2, "minY": y - h / 2, "maxX": x + w / 2, "maxY": y + h / 2}}


def data(pads, lines=None, vias=None):
    return {"components": [{"designator": "U1", "pads": pads}],
            "lines": lines or [], "vias": vias or []}


def main():
    # 1) 相邻异网 GND/3V3
    d = data([pad("GND", 0, 0, "8"), pad("3V3", 19.7, 0, "9")])
    res = router.via_in_pad("x", designators=["U1"], nets=["GND", "3V3"], dry_run=True, data=d)
    placed = {p["number"]: p for p in res["placed"]}
    check("相邻两脚都落孔", len(res["placed"]) == 2, str(res["skipped"]))
    if len(res["placed"]) == 2:
        a, b = placed["8"], placed["9"]
        dist = ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5
        need = a["dia"] / 2 + b["dia"] / 2 + 4  # 异网铜间距
        check("两孔间距满足异网铜间距(不短路)", dist >= need - 1e-6,
              f"dist={dist:.2f} need={need:.2f}")
        check("直径缩到 20（24 挤不进 19.7 pitch）", a["dia"] == 20 and b["dia"] == 20,
              f"{a['dia']},{b['dia']}")
        check("至少一孔沿长边错位", abs(a["offset"]) > 1 or abs(b["offset"]) > 1,
              f"{a['offset']},{b['offset']}")

    # 2) 焊盘上已有偏移的同网过孔 -> 跳过
    d = data([pad("GND", 0, 0, "8")], vias=[{"net": "GND", "x": 0, "y": -9, "dia": 20, "hole": 12}])
    res = router.via_in_pad("x", designators=["U1"], nets=["GND"], dry_run=True, data=d)
    check("已有同网过孔(偏移)被识别并跳过", not res["placed"] and
          any("已有同网过孔" in s["reason"] for s in res["skipped"]), str(res["skipped"]))

    # 3) 网络名宽松匹配 3.3V <-> 3V3
    d = data([pad("3V3", 0, 0, "1")])
    res = router.via_in_pad("x", designators=["U1"], nets=["3.3V"], dry_run=True, data=d)
    check("nets=['3.3V'] 命中 net='3V3'", len(res["placed"]) == 1, str(res["skipped"]))

    # 4) 通孔焊盘跳过
    d = data([pad("GND", 0, 0, "1", hole=20)])
    res = router.via_in_pad("x", designators=["U1"], nets=["GND"], dry_run=True, data=d)
    check("通孔焊盘跳过", not res["placed"] and
          any("通孔" in s["reason"] for s in res["skipped"]), str(res["skipped"]))

    # 5) 焊盘太小 / 邻铜过近 -> 跳过不硬落
    d = data([pad("GND", 0, 0, "1", w=8, h=12),
              pad("3V3", 12, 0, "2", w=8, h=12)])
    res = router.via_in_pad("x", designators=["U1"], nets=["GND", "3V3"],
                            min_diameter=16, dry_run=True, data=d)
    check("太挤时跳过而非硬落", len(res["placed"]) < 2,
          f"placed={res['placed']}")

    print(f"\n{PASS}/{PASS + FAIL} passed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
