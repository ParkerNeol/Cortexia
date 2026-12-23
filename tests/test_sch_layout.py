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



def _c_pin(x, y, rot, num, nc=False):
    return {"x": x, "y": y, "number": num, "name": "P" + str(num), "rotation": rot,
            "length": 5, "id": "pin_" + str(num), "noConnected": nc}


def test_resolve_pin_nets():
    c1 = _comp("R1", x=100, y=100, pins=[_c_pin(90, 100, 180, 1), _c_pin(110, 100, 0, 2)])
    c2 = _comp("R2", x=200, y=100, pins=[_c_pin(190, 100, 180, 1), _c_pin(210, 100, 0, 2)])
    def attach(net, comp, idx):
        lab = {"id": f"l_{comp['designator']}_{idx}", "net": net, "x": comp["x"],
               "y": comp["y"], "rotation": 0, "bbox": None, "parentId": None, "pinIndex": idx}
        comp["attached"].append(lab)
        return lab
    labels = [attach("SIG", c1, 1), attach("SIG", c2, 0), attach("VCC3V3", c1, 0)]
    pn, nets, _w = sl.resolve_pin_nets([c1, c2], labels, [], [])
    assert pn[("R1", 1)] == "SIG" and pn[("R2", 0)] == "SIG", pn
    assert {e["designator"] for e in nets["SIG"]} == {"R1", "R2"}
    # 未命名导线连接两个引脚 → 自动生成网络名
    c3 = _comp("R3", x=300, y=100, pins=[_c_pin(290, 100, 180, 1), _c_pin(310, 100, 0, 2)])
    c4 = _comp("R4", x=400, y=100, pins=[_c_pin(390, 100, 180, 1), _c_pin(410, 100, 0, 2)])
    wires = [{"id": "w1", "net": "", "line": [[310, 100], [390, 100]]}]
    pn2, nets2, _w2 = sl.resolve_pin_nets([c3, c4], [], wires, [])
    assert pn2.get(("R3", 1)) and pn2.get(("R3", 1)) == pn2.get(("R4", 0)), pn2
    assert pn2[("R3", 1)].startswith("NET_"), pn2
    # 电源符号直接贴在引脚端点
    c5 = _comp("C1", x=500, y=100, pins=[_c_pin(490, 100, 180, 1), _c_pin(510, 100, 0, 2)])
    flags = [{"id": "f1", "net": "GND", "x": 490, "y": 100, "rotation": 0, "bbox": None}]
    pn3, nets3, _w3 = sl.resolve_pin_nets([c5], [], [], flags)
    assert pn3.get(("C1", 0)) == "GND", pn3


def _conn_fixture():
    c1 = _comp("R1", x=100, y=100, pins=[_c_pin(90, 100, 180, 1), _c_pin(110, 100, 0, 2)])
    c2 = _comp("R2", x=200, y=100, pins=[_c_pin(190, 100, 180, 1), _c_pin(210, 100, 0, 2)])
    c3 = _comp("R3", x=300, y=100, pins=[_c_pin(290, 100, 180, 1), _c_pin(310, 100, 0, 2)])
    def attach(net, comp, idx):
        lab = {"id": f"l_{comp['designator']}_{idx}", "net": net, "x": comp["x"],
               "y": comp["y"], "rotation": 0, "bbox": None, "parentId": None, "pinIndex": idx}
        comp["attached"].append(lab)
        return lab
    labels = [attach("A", c1, 1), attach("A", c2, 0),
              attach("VCC3V3", c1, 0), attach("GND", c2, 1)]
    return [c1, c2, c3], labels


def test_plan_connections_wire_first():
    comps, labels = _conn_fixture()
    pn, nets, _w = sl.resolve_pin_nets(comps, labels, [], [])
    zones = [{"name": "电源", "members": ["R1", "R2", "R3"], "frame": [-20, -40, 340, 160]}]
    conn = sl.plan_connections(comps, [], zones, pn, nets)
    assert conn["labels"] == [], conn["labels"]
    assert conn["stats"]["wire_nets"] == 1, conn["stats"]
    route = [w for w in conn["wires"] if w.get("kind") == "route"]
    assert len(route) == 1 and route[0]["net"] == "A", route
    # 正交线段且端点命中两个引脚
    seg = route[0]["line"]
    assert seg[0][1] == seg[1][1] or seg[0][0] == seg[1][0]
    assert seg[0] == [110.0, 100.0] and seg[1] == [190.0, 100.0], seg
    types = {(f["net"], f["type"], f["rotation"]) for f in conn["flags"]}
    # 符号按引脚朝外方向旋转：左引脚(180)的 Power 转 90 朝左，右引脚(0)的 Ground 转 90 朝右
    assert ("VCC3V3", "Power", 90) in types and ("GND", "Ground", 90) in types, types
    by_net = {f["net"]: f for f in conn["flags"]}
    for net, outward in (("VCC3V3", -1), ("GND", 1)):
        f = by_net[net]
        r = sl._flag_rect(f)
        acx = (r[0] + r[2]) / 2.0 - f["x"]
        assert acx * outward > 0, (net, r, f)
    # 每个电源/地符号都通过短导线接到引脚
    stub_nets = {w["net"] for w in conn["wires"] if w.get("kind") == "flag_stub"}
    assert {"VCC3V3", "GND"} <= stub_nets
    nc = {(n["designator"], n["pin"]) for n in conn["no_connects"] if n["noConnect"]}
    assert ("R3", 1) in nc and ("R3", 2) in nc, nc
    assert not any(d == "R1" or d == "R2" for d, _p in nc), nc


def test_plan_connections_cross_zone_uses_labels():
    comps, labels = _conn_fixture()
    pn, nets, _w = sl.resolve_pin_nets(comps, labels, [], [])
    zones = [{"name": "主控", "members": ["R1"], "frame": [0, 0, 150, 150]},
             {"name": "接口", "members": ["R2", "R3"], "frame": [180, 0, 360, 150]}]
    conn = sl.plan_connections(comps, [], zones, pn, nets)
    # 跨分区网络不拉跨区导线，两端各自贴同名网络标签
    assert conn["stats"]["wire_nets"] == 0, conn["stats"]
    assert conn["stats"]["label_nets"] == 1, conn["stats"]
    route = [w for w in conn["wires"] if w.get("kind") == "route"]
    assert route == [], route
    assert {(l["designator"], l["net"]) for l in conn["labels"]} == {("R1", "A"), ("R2", "A")}
    # 同区网络仍用导线
    zones1 = [{"name": "电源", "members": ["R1", "R2", "R3"], "frame": [-20, -40, 340, 160]}]
    conn2 = sl.plan_connections(comps, [], zones1, pn, nets)
    assert conn2["stats"]["wire_nets"] == 1 and conn2["stats"]["label_nets"] == 0, conn2["stats"]
    # wire_first=False 时同区也退标签
    conn3 = sl.plan_connections(comps, [], zones1, pn, nets, wire_first=False)
    assert conn3["stats"]["wire_nets"] == 0
    assert {l["designator"] for l in conn3["labels"]} == {"R1", "R2"}


def test_layout_frame_detection_and_title_cleanup():
    frame = {"id": "r1", "x": 0, "y": 0, "w": 100, "h": 80, "color": "#1E88E5", "stroke_width": 6}
    user_rect = {"id": "r2", "x": 0, "y": 0, "w": 100, "h": 80, "color": "#000000", "stroke_width": 2}
    assert sl.rectangle_is_layout_frame(frame)
    assert not sl.rectangle_is_layout_frame(user_rect)
    data = {
        "rectangles": [frame, user_rect],
        "texts": [
            {"id": "t1", "text": "电源", "x": 10, "y": 10},
            {"id": "t2", "text": "备注", "x": 10, "y": 10},
            {"id": "t3", "text": "主控", "x": 500, "y": 500},
        ],
    }
    ids = sl._layout_frame_ids(data, {"frames": []})
    assert ids == ["r1"], ids
    tids = sl._layout_title_ids(data, {"titles": []}, ids)
    assert tids == ["t1"], tids


def test_audit_wire_priority_checks():
    comps, labels = _conn_fixture()
    for c in comps:
        c["rect"] = [-8, -4, 8, 4]
        c["body_rect"] = c["rect"]
    # 信号网 A 只有标签（无导线）-> label_only_signal；电源/地只有标签无符号
    out = sl._audit_prepared(comps, labels, {"wires": [], "flags": []})
    assert out["counts"]["label_only_signal"] == 1, out["counts"]
    assert out["counts"]["power_ground_flags_missing"] == 2, out["counts"]
    # 补上真正导线和电源/地符号后两项清零
    data = {
        "wires": [{"id": "w1", "net": "A", "line": [[110, 100], [190, 100]]}],
        "flags": [
            {"id": "f1", "net": "VCC3V3", "x": 80, "y": 100, "rotation": 0,
             "bbox": {"minX": 74, "minY": 104, "maxX": 86, "maxY": 112}},
            {"id": "f2", "net": "GND", "x": 230, "y": 100, "rotation": 0,
             "bbox": {"minX": 224, "minY": 84, "maxX": 236, "maxY": 94}},
        ],
    }
    out2 = sl._audit_prepared(comps, labels, data)
    assert out2["counts"]["label_only_signal"] == 0, out2["counts"]
    assert out2["counts"]["power_ground_flags_missing"] == 0, out2["counts"]


def test_audit_unconnected_wire_and_flag_direction():
    c = _comp("U1", x=100, y=100, pins=[_c_pin(90, 100, 180, 1), _c_pin(110, 100, 0, 2)])
    c["body_rect"] = [-15, -10, 15, 10]
    c["rect"] = c["body_rect"]
    data = {
        "wires": [{"id": "w1", "net": "SIG", "line": [[85, 103], [115, 103]]}],
        "flags": [
            {"id": "f1", "net": "VCC3V3", "x": 50, "y": 200, "rotation": 0,
             "bbox": {"minX": 44, "minY": 204, "maxX": 56, "maxY": 210}},
            {"id": "f2", "net": "GND", "x": 50, "y": 150, "rotation": 0,
             "bbox": {"minX": 38, "minY": 130, "maxX": 62, "maxY": 140}},
            {"id": "f3", "net": "GND", "x": 80, "y": 150, "rotation": 180,
             "bbox": {"minX": 68, "minY": 130, "maxX": 92, "maxY": 140}},
        ],
    }
    out = sl._audit_prepared([c], [], data)
    assert out["counts"]["unconnected_pins"] == 2, out["counts"]
    assert out["counts"]["wire_overlap"] >= 1, out["counts"]
    assert out["counts"]["power_ground_direction"] == 1, out["counts"]
    # 正确的导向不报错；地符号旋转 180 朝上（本体在锚点上方）也合法
    data_ok = {"wires": [], "flags": data["flags"][:2] + [
        {"id": "f4", "net": "GND", "x": 120, "y": 150, "rotation": 180,
         "bbox": {"minX": 108, "minY": 156, "maxX": 132, "maxY": 172}}]}
    out2 = sl._audit_prepared([c], [], data_ok)
    assert out2["counts"]["power_ground_direction"] == 0, out2["counts"]
    assert out2["counts"]["unconnected_pins"] == 2

def test_pack_zones_wraps_within_sheet():
    zones = []
    for i, (w, h) in enumerate([(475, 140), (854, 177), (961, 300), (631, 152), (593, 167)]):
        zones.append({"name": f"Z{i}", "frame_local": [0.0, 0.0, w, h]})
    sl.pack_zones(zones, max_width=1090.0)
    ys = set()
    for z in zones:
        r = z["frame"]
        assert r[0] >= -1e-6 and r[2] <= 1090.0 + 1e-6, r
        ys.add(round(r[1], 3))
    assert len(ys) > 1, "分区应换行，不能全横排一行"
    # 默认不传宽度时也按 A4 可用宽度兜底，不会排成几千单位宽
    zones2 = [{"name": f"Z{i}", "frame_local": [0.0, 0.0, 800.0, 150.0]} for i in range(4)]
    sl.pack_zones(zones2, max_width=0)
    assert max(z["frame"][2] for z in zones2) <= sl.SHEET_SIZES["A4"][0]


def test_line_segments_eda_segment_pairs():
    # EDA 回读格式：[p1,p0, p2,p1, p3,p2] = 三段：p0-p1, p1-p2, p2-p3
    line = [[10, 0], [0, 0], [10, 10], [10, 0], [20, 10], [10, 10]]
    segs = sl._line_segments(line)
    assert len(segs) == 3, segs
    assert segs[0] == ((10.0, 0.0), (0.0, 0.0)), segs
    assert segs[1] == ((10.0, 10.0), (10.0, 0.0)), segs
    assert segs[2] == ((20.0, 10.0), (10.0, 10.0)), segs
    # 普通折线格式仍兼容
    assert len(sl._line_segments([[0, 0], [10, 0], [10, 10]])) == 2


def test_audit_cross_zone_label_only_and_text_on_wire():
    c1 = _comp("R1", x=100, y=100, pins=[_c_pin(90, 100, 180, 1), _c_pin(110, 100, 0, 2)])
    c2 = _comp("R2", x=300, y=100, pins=[_c_pin(290, 100, 180, 1), _c_pin(310, 100, 0, 2)])
    for c in (c1, c2):
        c["body_rect"] = [-8, -4, 8, 4]
        c["rect"] = c["body_rect"]
    labels = [
        {"id": "l1", "net": "SIG", "x": 130, "y": 100, "rotation": 0, "bbox": None, "parentId": None, "pinIndex": 1},
        {"id": "l2", "net": "SIG", "x": 330, "y": 100, "rotation": 0, "bbox": None, "parentId": None, "pinIndex": 1},
    ]
    c1["attached"] = [labels[0]]
    c2["attached"] = [labels[1]]
    frames = {"rectangles": [
        {"id": "r1", "x": 60, "y": 60, "w": 100, "h": 80, "color": "#6B7280", "stroke_width": 6,
         "bbox": {"minX": 60, "minY": 60, "maxX": 160, "maxY": 140}},
        {"id": "r2", "x": 260, "y": 60, "w": 100, "h": 80, "color": "#6B7280", "stroke_width": 6,
         "bbox": {"minX": 260, "minY": 60, "maxX": 360, "maxY": 140}},
    ]}
    out = sl._audit_prepared([c1, c2], labels, {"wires": [], "flags": [], **frames})
    assert out["counts"]["label_only_signal"] == 0, out["counts"]
    # 两个器件在同一分区里只贴标签 -> 报 label_only_signal
    out_same = sl._audit_prepared([c1, c2], labels, {
        "wires": [], "flags": [], "rectangles": [
            {"id": "r1", "x": 60, "y": 60, "w": 340, "h": 200, "color": "#6B7280",
             "stroke_width": 6, "bbox": {"minX": 60, "minY": 60, "maxX": 400, "maxY": 260}}]})
    assert out_same["counts"]["label_only_signal"] == 1, out_same["counts"]
    # 位号文字压导线 -> text_on_wire
    c1["designatorAttr"] = {"id": "a1", "value": "R1", "bbox": {"minX": 104, "minY": 50,
                                                              "maxX": 120, "maxY": 58}}
    out_tw = sl._audit_prepared([c1, c2], labels, {
        "wires": [{"id": "w1", "net": "X", "line": [[100, 54], [200, 54]]}], "flags": []})
    assert out_tw["counts"]["text_on_wire"] == 1, out_tw["counts"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok {fn.__name__}")
    print(f"\n{len(tests)} tests passed")