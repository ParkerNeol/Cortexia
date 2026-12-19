#!/usr/bin/env python3
"""test_sch_layout.py — 原理图功能分区布局测试

覆盖：文字宽度估算、标签几何、区内排版、分区框排布、自动分区、
显式分区合并、图幅适配和重叠审计。全部是纯函数，不碰 EDA。

运行:
    python tests/test_sch_layout.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_sch_layout as sl


def _comp(des, x=0.0, y=0.0, pins=None, name="", bbox=None, attached=None):
    return {
        "id": "id_" + des,
        "designator": des,
        "name": name,
        "x": x,
        "y": y,
        "pins": pins or [],
        "bbox": bbox or {"minX": x - 8, "minY": y - 4, "maxX": x + 8, "maxY": y + 4},
        "attached": attached or [],
        "designatorAttr": None,
        "valueAttr": None,
    }


def _label(net, x, y, rot=0, bb=None, pid=None):
    return {"id": pid or ("l_" + net), "net": net, "x": x, "y": y,
            "rotation": rot, "bbox": bb, "parentId": None}


def _overlap(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def test_text_width():
    assert sl.text_width("VCC3V3") > sl.text_width("GND")
    assert sl.text_width("电源") == 16.0  # 两个 CJK，8 号字
    assert sl.text_width("M", 16) > 8.0


def test_label_rect():
    net = "VCC3V3"
    tw = sl.text_width(net)
    stub = 40.0
    right = sl.label_local_rect(net, 0, stub)
    assert right == [0.0, 0.0, stub + tw, 8.0], right
    left = sl.label_local_rect(net, 180, stub)
    assert left == [-stub - tw, 0.0, -stub, 8.0], left
    top = sl.label_local_rect(net, 90, stub)
    assert top == [0.0, 0.0, tw, stub + 8.0], top
    bottom = sl.label_local_rect(net, 270, stub)
    assert bottom == [0.0, -stub, tw, 0.0], bottom


def test_layout_items_no_overlap():
    comps = []
    for i, (w, h) in enumerate([(40, 20), (80, 60), (30, 30), (50, 90), (70, 40)]):
        c = _comp(f"R{i}", x=0, y=0)
        c["rect"] = [-w / 2, -h / 2, w / 2, h / 2]
        c["body_rect"] = c["rect"]
        comps.append(c)
    content, placements = sl.layout_items(comps, max_width=200, gap=20)
    rects = []
    for p in placements:
        c = next(x for x in comps if x["designator"] == p["designator"])
        rects.append([p["x"] + c["rect"][0], p["y"] + c["rect"][1],
                      p["x"] + c["rect"][2], p["y"] + c["rect"][3]])
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            assert not _overlap(rects[i], rects[j]), (rects[i], rects[j])
    assert content["maxX"] >= content["minX"]
    assert content["maxY"] >= content["minY"]


def test_pack_zones_no_overlap():
    zones = []
    for i, (w, h) in enumerate([(300, 200), (400, 150), (250, 300), (500, 200), (200, 200)]):
        zones.append({"name": f"Z{i}", "frame_local": [0.0, 0.0, w, h]})
    sl.pack_zones(zones, max_width=900)
    for i in range(len(zones)):
        for j in range(i + 1, len(zones)):
            assert not _overlap(zones[i]["frame"], zones[j]["frame"])


def test_auto_group():
    mcu = _comp("U1", name="STM32F103C8T6", pins=[{}] * 48)
    mcu["attached"] = [{"net": "PA0"}, {"net": "PD1"}]
    x1 = _comp("X1", name="8MHz", pins=[{}, {}])
    x1["attached"] = [{"net": "OSC_IN"}, {"net": "OSC_OUT"}]
    c9 = _comp("C9", pins=[{}, {}])
    c9["attached"] = [{"net": "OSC_IN"}, {"net": "GND"}]
    r1 = _comp("R1", pins=[{}, {}])
    r1["attached"] = [{"net": "NRST"}, {"net": "VCC3V3"}]
    sw1 = _comp("SW1", name="KEY", pins=[{}, {}, {}, {}])
    sw1["attached"] = [{"net": "NRST"}, {"net": "GND"}]
    r4 = _comp("R4", pins=[{}, {}])
    r4["attached"] = [{"net": "CC1"}, {"net": "GND"}]
    j3 = _comp("J3", pins=[{}] * 20)
    j3["attached"] = [{"net": "PA0"}, {"net": "VCC3V3"}]
    d1 = _comp("D1", name="LED", pins=[{}, {}])
    d1["attached"] = [{"net": "LED1"}, {"net": "GND"}]
    u2 = _comp("U2", name="AMS1117", pins=[{}, {}, {}, {}])
    u2["attached"] = [{"net": "VBUS5V"}, {"net": "VCC3V3"}, {"net": "GND"}]
    c5 = _comp("C5", pins=[{}, {}])
    c5["attached"] = [{"net": "VBUS5V"}, {"net": "GND"}]

    groups = {g["name"]: set(g["members"]) for g in
              sl.auto_group([mcu, x1, c9, r1, sw1, r4, j3, d1, u2, c5])}
    assert groups["主控"] == {"U1"}, groups
    assert groups["时钟"] == {"X1", "C9"}, groups
    assert {"R1", "SW1"} <= groups["复位"], groups
    assert groups["USB接口"] == {"R4"}, groups
    assert j3["designator"] in groups["接口"], groups
    assert groups["LED指示"] == {"D1"}, groups
    assert {"U2", "C5"} <= groups["电源"], groups


def test_merge_groups():
    comps = [_comp("U1", name="STM32F103"), _comp("R1"), _comp("C1")]
    comps[1]["attached"] = [{"net": "NRST"}]
    groups, warnings = sl.merge_groups(comps, [
        {"name": "主控", "members": ["U1", "X9"]},
    ])
    names = {g["name"]: g["members"] for g in groups}
    assert names["主控"] == ["U1"]
    assert any("X9" in w for w in warnings)
    assert "R1" in names.get("复位", [])
    assert "C1" in names.get("其他", [])


def test_audit_geometry():
    a = _comp("U1", x=100, y=100)
    a["body_rect"] = [-10, -10, 10, 10]
    a["rect"] = a["body_rect"]
    b = _comp("C1", x=105, y=105)
    b["body_rect"] = [-10, -10, 10, 10]
    b["rect"] = b["body_rect"]
    comps = [a, b]
    labels = [
        _label("GND", 0, 0, bb={"minX": 0, "minY": 0, "maxX": 10, "maxY": 8}),
        _label("VCC", 2, 2, bb={"minX": 2, "minY": 2, "maxX": 12, "maxY": 10}),
    ]
    out = sl._audit_prepared(comps, labels, {})
    assert out["counts"]["component_overlap"] >= 1
    assert out["counts"]["label_overlap"] >= 1


def test_prepare_dedupes_pin_labels():
    comp = _comp("U1", x=10, y=10, pins=[{"x": 10, "y": 10, "number": "1", "rotation": 0}])
    data = {"components": [comp], "labels": [
        _label("A", 10, 10, pid="l1"), _label("A", 10, 10, pid="l2"),
    ], "wires": []}
    comps, labels = sl.prepare_components(data)
    assert len(comps[0]["attached"]) == 1, comps[0]["attached"]
    assert len(labels) == 2


def test_plan_positions_inside_frames():
    comps = []
    for i in range(6):
        c = _comp(f"R{i}", x=0, y=0, pins=[{"x": 20, "y": 0, "number": "1", "rotation": 0}])
        c["rect"] = [-20.0, -10.0, 20.0, 10.0]
        c["base_rect"] = c["rect"]
        c["text_side"] = "top"
        if i == 0:
            c["attached"] = [{"id": "l1", "net": "GND", "pinIndex": 0, "leaderId": None}]
        comps.append(c)
    groups = [{"name": "电源", "members": ["R0", "R1", "R2"]},
              {"name": "主控", "members": ["R3", "R4", "R5"]}]
    plan = sl.plan_layout(comps, groups, {}, sheet_width=800, origin=(40, 800))
    moves = {m["designator"]: m for m in plan["moves"]}
    for zone in plan["zones"]:
        f = zone["frame"]
        for des in zone["members"]:
            m = moves[des]
            assert f[0] <= m["x"] <= f[2], (zone["name"], des, m, f)
            assert f[1] <= m["y"] <= f[3], (zone["name"], des, m, f)


def test_sheet_fits():
    plan = {"zones": [{"frame": [50, 160, 1000, 700]}]}
    assert sl._fits_sheet(plan, "A4")
    big = {"zones": [{"frame": [50, 160, 2200, 1600]}]}
    assert not sl._fits_sheet(big, "A4")
    assert sl._fits_sheet(big, "A2")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok {fn.__name__}")
    print(f"\n{len(tests)} tests passed")