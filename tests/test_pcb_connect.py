#!/usr/bin/env python3
"""test_pcb_connect.py — PCB 几何连通预检（cortexia_pcb_connect）离线单测

不依赖 EDA：用合成几何验证并查集连通判定、层/通孔规则、分量间间距；
再验证 pcb_connectivity 工具在 eda_extra.execute 里的分发（monkeypatch snapshot）。

运行:
    python tests/test_pcb_connect.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cortexia_pcb_connect as m  # noqa: E402

_fail = 0


def check(cond, msg):
    global _fail
    if cond:
        print(f"  [OK] {msg}")
    else:
        _fail += 1
        print(f"  [FAIL] {msg}")


def pad(x, y, layer=1, net="A", des="U1", num="1", size=10, hole=0):
    return {
        "id": f"{des}-{num}", "net": net, "x": x, "y": y, "layer": layer,
        "number": num, "pad": ["RECT", size, size], "hole": hole, "rot": 0,
        "bb": {"minX": x - size / 2, "minY": y - size / 2,
               "maxX": x + size / 2, "maxY": y + size / 2},
    }


def comp(des, *pads):
    return {"id": des, "designator": des, "pads": list(pads)}


def line(ax, ay, bx, by, layer=1, net="A", w=6):
    return {"id": "L", "net": net, "layer": layer, "a": [ax, ay], "b": [bx, by], "w": w}


def via(x, y, net="A", dia=24):
    return {"id": "V", "net": net, "x": x, "y": y, "dia": dia, "hole": 12}


def test_two_isolated_pads():
    data = {"components": [comp("U1", pad(0, 0), pad(100, 0))], "lines": [], "vias": [], "pours": []}
    r = m.analyze(data)
    check(r["disconnected_nets"] == 1, "两颗分开的焊盘 -> 未连通 1 个网")
    net = r["nets"][0]
    check(net["components"] == 2, "分成 2 个连通块")
    gap = net["islands"][0]["gap_mil"]
    check(gap is not None and abs(gap - 90.0) < 1.0, f"块间最小间距约 90 mil（实际 {gap}）")


def test_track_connects():
    data = {"components": [comp("U1", pad(0, 0), pad(100, 0))],
            "lines": [line(5, 0, 95, 0)], "vias": [], "pours": []}
    r = m.analyze(data)
    check(r["disconnected_nets"] == 0, "有一条走线把两焊盘连起来 -> 全连通")


def test_layer_separation_and_via_bridge():
    # 同网两颗焊盘叠在 (0,0) 但一个在 1 层一个在 2 层：没有过孔则不通
    data = {"components": [comp("U1", pad(0, 0, layer=1), pad(0, 0, layer=2))],
            "lines": [], "vias": [], "pours": []}
    r = m.analyze(data)
    check(r["disconnected_nets"] == 1, "跨层叠放的两焊盘（无过孔）-> 不通")
    # 加一个通孔过孔 -> 贯通两层 -> 通
    data["vias"] = [via(0, 0)]
    r = m.analyze(data)
    check(r["disconnected_nets"] == 0, "加通孔过孔后 -> 跨层连通")


def test_th_pad_bridges_layer():
    # 通孔焊盘（hole>0）贯通所有层：2 层的走线贴到 1 层通孔焊盘也能连
    data = {"components": [comp("U1", pad(0, 0, layer=1, hole=12), pad(100, 0, layer=2))],
            "lines": [line(0, 0, 95, 0, layer=2)], "vias": [], "pours": []}
    r = m.analyze(data)
    check(r["disconnected_nets"] == 0, "通孔焊盘跨层桥接 -> 连通")


def test_net_with_single_pad_ignored():
    data = {"components": [comp("U1", pad(0, 0, net="X"))], "lines": [], "vias": [], "pours": []}
    r = m.analyze(data)
    check(r["nets_with_pads"] == 0 and r["disconnected_nets"] == 0, "单焊盘网络不计")


def test_dispatch_via_eda_extra():
    """pcb_connectivity 经 eda_extra.execute 分发：monkeypatch snapshot 返回合成几何。"""
    try:
        import cortexia_eda_extra as extra
    except Exception as exc:  # noqa: BLE001
        check(False, f"导入 cortexia_eda_extra 失败: {exc}")
        return
    synth = {"components": [comp("U1", pad(0, 0), pad(100, 0))], "lines": [], "vias": [], "pours": []}
    orig = m.snapshot
    m.snapshot = lambda sid: synth
    try:
        class Bridge:
            @staticmethod
            def ok(**kw):
                return {"ok": True, **kw}

            @staticmethod
            def fail(msg, **kw):
                return {"ok": False, "error": msg, **kw}

            @staticmethod
            def prefer_visible(a):
                return "sess", None

            @staticmethod
            def ensure_pcb_active(sid):
                return {"ok": True}

            @staticmethod
            def any_session(a):
                return "sess", None

            @staticmethod
            def ensure_sch_active(sid):
                return {"ok": True}

            @staticmethod
            def invoke(*a, **k):
                return {"ok": False, "error": "should not call"}

        res = extra.execute("pcb_connectivity", {"session_id": "sess"}, ROOT, Bridge)
        ok = isinstance(res, dict) and res.get("ok") is True and isinstance(res.get("value"), dict)
        check(ok and res["value"]["disconnected_nets"] == 1, "eda_extra.execute 分发 pcb_connectivity 返回报告")
    finally:
        m.snapshot = orig


def main():
    for fn in (test_two_isolated_pads, test_track_connects,
               test_layer_separation_and_via_bridge, test_th_pad_bridges_layer,
               test_net_with_single_pad_ignored, test_dispatch_via_eda_extra):
        print(f"--- {fn.__name__} ---")
        fn()
    print("=" * 48)
    if _fail:
        print(f"  失败 {_fail} 项 [FAIL]")
        sys.exit(1)
    print("  全部测试通过 [OK]")


if __name__ == "__main__":
    main()
