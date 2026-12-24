#!/usr/bin/env python3
"""test_pcb_review.py — 基本规则审计、布局度量与三阶段检查测试

用合成数据，不连 EDA：验证 audit_board / layout_metrics / _empty_space / review_board。
"""

import copy
import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "pcb_review_test", str(VAULT_DIR / "cortexia_pcb_router.py"))
pcb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pcb)

BOX = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}


def _comp(d, x, y, w, h, pads):
    return {
        "designator": d, "x": x, "y": y, "rotation": 0, "layer": 1,
        "bbox": {"minX": x - w / 2, "minY": y - h / 2, "maxX": x + w / 2, "maxY": y + h / 2},
        "pads": pads,
    }


def _comp_pads(items):
    return [{"number": n, "net": net, "x": x, "y": y, "layer": 1} for n, net, x, y in items]


def _line(net, a, b, layer=1, w=8.0):
    return {"id": f"l-{net}-{a[0]}-{a[1]}", "net": net, "layer": layer, "a": list(a), "b": list(b), "w": w}


def _silk(sid, kind, layer, bbox, text=""):
    return {"id": sid, "kind": kind, "layer": layer, "text": text, "bbox": dict(bbox)}


def _base_data():
    return {
        "components": [
            _comp("U1", 500, 250, 200, 200, _comp_pads([
                ("1", "VCC", 500, 150), ("2", "GND", 500, 350), ("3", "TXD", 400, 250)])),
            _comp("C1", 500, 100, 60, 60, _comp_pads([
                ("1", "VCC", 500, 130), ("2", "GND", 500, 70)])),
            _comp("J1", 100, 120, 200, 100, _comp_pads([("1", "TXD", 100, 100)])),
            _comp("J2", 900, 120, 200, 100, _comp_pads([("1", "GND", 900, 100)])),
            # L1 两焊盘之间是本体：x 280..320，y 285..315
            _comp("L1", 300, 300, 80, 30, _comp_pads([
                ("1", "SW", 270, 300), ("2", "VOUT", 330, 300)])),
        ],
        "lines": [
            _line("VCC", (500, 150), (500, 130)),
            _line("TXD", (400, 250), (100, 100)),
        ],
        "vias": [{"id": "v1", "net": "GND", "x": 650, "y": 300}],
        "pours": [{"id": "p1", "net": "GND", "layer": 1,
                   "bbox": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500},
                   "outline": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}}],
        "regions": [{"id": "r1", "layer": 12, "rule_type": [5, 6, 7], "name": "KEEPOUT_L1",
                     "bbox": {"minX": 280, "minY": 285, "maxX": 320, "maxY": 315}}],
        "silk": [
            _silk("s1", "text", 3, {"minX": 420, "minY": 360, "maxX": 460, "maxY": 375}, "U1"),
            _silk("s2", "line", 3, {"minX": 600, "minY": 150, "maxX": 640, "maxY": 160}),
            # 连接器焊盘网络名丝印（J1.1=TXD / J2.1=GND）
            _silk("lb1", "text", 3, {"minX": 55, "minY": 95, "maxX": 85, "maxY": 105}, "TXD"),
            _silk("lb2", "text", 3, {"minX": 915, "minY": 95, "maxX": 960, "maxY": 105}, "GND"),
        ],
        "layers": [],
    }


DATA = _base_data()


def _with_stubs(fn, data=None, box=BOX):
    orig_snap, orig_box, orig_invoke = pcb.snapshot, pcb.board_box, pcb._invoke
    pcb.snapshot = lambda sid: copy.deepcopy(data if data is not None else DATA)
    pcb.board_box = lambda sid: box
    pcb._invoke = lambda sid, code, timeout=None: {"passed": True, "count": 0, "items": []}
    try:
        return fn()
    finally:
        pcb.snapshot, pcb.board_box, pcb._invoke = orig_snap, orig_box, orig_invoke


def _rules(result):
    return {r["rule"]: r for r in result["rules"]}


def test_audit_clean_passes():
    def run():
        return pcb.audit_board("sid")
    res = _with_stubs(run)
    bad = [r for r in res["rules"] if not r["ok"]]
    assert res["passed"] == res["total"] == 14, (res["passed"], res["total"], bad)
    rules = _rules(res)
    assert set(rules) == {
        "silkscreen_outside_board", "silkscreen_on_pad", "silkscreen_overlap",
        "designator_near_component", "connector_pin_labels",
        "text_orientation_uniform", "via_on_pad", "via_on_silkscreen",
        "inductor_keepout", "pour_board_outline", "via_in_pour",
        "routing_complete", "pad_short", "component_overlap"}, set(rules)
    print("  [OK] 干净板 14 条基本规则全过")


def test_audit_silkscreen_rules():
    d = _base_data()
    d["silk"].append(_silk("s3", "text", 3, {"minX": -5, "minY": 200, "maxX": 20, "maxY": 215}, "X1"))
    d["silk"].append(_silk("s4", "text", 3, {"minX": 495, "minY": 145, "maxX": 505, "maxY": 155}, "C1"))
    d["silk"].append(_silk("s5", "text", 3, {"minX": 700, "minY": 300, "maxX": 740, "maxY": 315}, "A"))
    d["silk"].append(_silk("s6", "text", 3, {"minX": 720, "minY": 305, "maxX": 760, "maxY": 320}, "B"))
    res = _with_stubs(lambda: pcb.audit_board("sid"), d)
    rules = _rules(res)
    assert not rules["silkscreen_outside_board"]["ok"], rules["silkscreen_outside_board"]
    assert not rules["silkscreen_on_pad"]["ok"], rules["silkscreen_on_pad"]
    assert not rules["silkscreen_overlap"]["ok"], rules["silkscreen_overlap"]
    assert "C1" in rules["silkscreen_on_pad"]["detail"]
    # 失败项要带图元 id、锚点和 bbox，模型才知道挪哪个字、往哪挪
    items = rules["silkscreen_on_pad"]["items"]
    assert items and items[0]["silk"]["id"] == "s4" and items[0]["silk"]["text"] == "C1", items
    assert items[0]["silk"]["bbox"] == {"minX": 495, "minY": 145, "maxX": 505, "maxY": 155}, items
    # s4 是 C1 位号字，同时压到 U1.1（y 150）和 C1.1（y 130），按焊盘顺序第一个命中是 U1.1
    pad = items[0]["pad"]
    assert pad["designator"] == "U1" and pad["number"] == "1" and pad["net"] == "VCC", pad
    assert pad["bbox"] == {"minX": 490.0, "minY": 140.0, "maxX": 510.0, "maxY": 160.0}, pad
    assert rules["silkscreen_overlap"]["items"][0]["a"]["id"] in ("s5", "s6"), rules["silkscreen_overlap"]
    assert rules["silkscreen_outside_board"]["items"][0]["id"] == "s3"
    print("  [OK] 丝印出框 / 压焊盘 / 相互重叠（失败项带 id/锚点/bbox）")


def test_audit_via_and_inductor():
    d = _base_data()
    d["vias"].append({"id": "v2", "net": "GND", "x": 500, "y": 150})
    d["lines"].append(_line("SW", (250, 300), (350, 300)))
    res = _with_stubs(lambda: pcb.audit_board("sid"), d)
    rules = _rules(res)
    assert not rules["via_on_pad"]["ok"], rules["via_on_pad"]
    assert not rules["inductor_keepout"]["ok"], rules["inductor_keepout"]
    assert "L1" in rules["inductor_keepout"]["detail"]
    # 禁布区缺失且有铺铜 -> 报错
    d2 = _base_data()
    d2["regions"] = []
    res2 = _with_stubs(lambda: pcb.audit_board("sid"), d2)
    k2 = _rules(res2)["inductor_keepout"]
    assert not k2["ok"] and "禁布区" in k2["detail"], k2
    # 禁布区存在且无走线/过孔 -> 通过
    body = _with_stubs(lambda: pcb._inductor_body_rect(DATA["components"][4]))
    assert body == {"minX": 280.0, "minY": 285.0, "maxX": 320.0, "maxY": 315.0}, body
    print("  [OK] 过孔压焊盘 / 电感禁布区")


def test_audit_geometry_and_routing():
    d = _base_data()
    d["lines"] = []
    res = _with_stubs(lambda: pcb.audit_board("sid"), d)
    assert not _rules(res)["routing_complete"]["ok"], _rules(res)["routing_complete"]

    d2 = _base_data()
    d2["components"][1]["pads"][0]["net"] = "OTHER"
    d2["components"][1]["pads"][0]["y"] = 145
    res2 = _with_stubs(lambda: pcb.audit_board("sid"), d2)
    assert not _rules(res2)["pad_short"]["ok"], _rules(res2)["pad_short"]

    d3 = _base_data()
    d3["components"][1]["bbox"] = {"minX": 450, "minY": 200, "maxX": 550, "maxY": 300}
    res3 = _with_stubs(lambda: pcb.audit_board("sid"), d3)
    assert not _rules(res3)["component_overlap"]["ok"], _rules(res3)["component_overlap"]
    print("  [OK] 连通性 / 焊盘短路 / 器件重叠")


def test_metrics_board_envelope_connectors():
    def run():
        return pcb.layout_metrics("sid")
    m = _with_stubs(run)
    assert m["board"]["size_mil"] == [1000.0, 500.0], m["board"]
    conns = {c["designator"]: c for c in m["connectors"]}
    assert set(conns) == {"J1", "J2"}, conns
    print("  [OK] 板框/包络/连接器间距/去耦距离度量")


def test_empty_rect_finds_blank_area():
    def run():
        return pcb._empty_space(BOX, DATA["components"], cell=50.0)
    e = _with_stubs(run)
    assert e["largest_rect"] is not None, e
    assert e["empty_ratio"] > 0.5, e
    print("  [OK] 最大空矩形")


def test_review_stages():
    def run(stage):
        return pcb.review_board("sid", stage=stage)
    before = _with_stubs(lambda: run("before"))
    assert before["stage"] == "before" and "drc" not in before, before.keys()
    assert "metrics" in before and "audit" in before and "knowledge" not in before
    assert before["audit"]["total"] == 8, before["audit"]
    after = _with_stubs(lambda: run("after"))
    assert "drc" in after and after["drc"]["passed"] is True, after
    assert after["audit"]["total"] == 14, after["audit"]
    print("  [OK] 三阶段检查材料")


def test_ca_geometry_checks():
    states = {c["designator"]: dict(c, x=c["x"], y=c["y"],
                                    pads=[dict(p, w=20.0, h=20.0, hole=False) for p in c["pads"]])
              for c in DATA["components"]}
    res = _with_stubs(lambda: pcb._ca_geometry_checks(states))
    assert res["passed"] == res["total"] == 2, res
    print("  [OK] CA 几何对比只含重叠/短路")


def test_ca_group_preferences_are_soft_and_scored():
    states = {
        "A": {"designator": "A", "x": 100.0, "y": 100.0, "bbox": {"minX": 90, "minY": 90, "maxX": 110, "maxY": 110}, "pads": []},
        "B": {"designator": "B", "x": 400.0, "y": 100.0, "bbox": {"minX": 390, "minY": 90, "maxX": 410, "maxY": 110}, "pads": []},
        "C": {"designator": "C", "x": 600.0, "y": 100.0, "bbox": {"minX": 590, "minY": 90, "maxX": 610, "maxY": 110}, "pads": []},
    }
    group_map = {"A": "power", "B": "power", "C": "controller"}
    compact, relation = pcb._ca_group_cost([], states, set(), group_map, [
        {"a": "power", "b": "controller", "relation": "left_of"}])
    assert compact == 300.0 and relation == 0.0, (compact, relation)
    closer = dict(states)
    closer["B"] = dict(states["B"], x=200.0,
                       bbox={"minX": 190, "minY": 90, "maxX": 210, "maxY": 110})
    compact2, relation2 = pcb._ca_group_cost([], closer, set(), group_map, [
        {"a": "power", "b": "controller", "relation": "left_of"}])
    assert compact2 < compact and relation2 == 0.0, (compact2, relation2)
    wrong_side = dict(states)
    wrong_side["A"] = dict(states["A"], x=900.0,
                           bbox={"minX": 890, "minY": 90, "maxX": 910, "maxY": 110})
    _, wrong_relation = pcb._ca_group_cost([], wrong_side, set(), group_map, [
        {"a": "power", "b": "controller", "relation": "left_of"}])
    assert wrong_relation > 0, wrong_relation
    print("  [OK] 分区聚合与相对方向只作为软评分")


def test_ca_place_respects_explicit_fixed_and_defaults_to_preview():
    d = _base_data()
    d["components"] = d["components"][:3]
    moves = []
    original_move = pcb.move_components
    pcb.move_components = lambda sid, planned: moves.append(planned) or {"ok": True}
    try:
        res = _with_stubs(lambda: pcb.ca_place(
            "sid", grid_step=100, stride=200, iterations=0,
            groups=[{"name": "io", "members": ["J1", "J2"]}],
            relations=[{"a": "io", "b": "main", "relation": "near"}],
            fixed=["U1"]))
    finally:
        pcb.move_components = original_move
    assert res["fixed"] == ["U1"], res["fixed"]
    assert res["groups"] == [{"name": "io", "members": ["J1", "J2"]}], res["groups"]
    assert res["relations"] == [], res["relations"]
    assert not moves, "apply defaults to false"
    assert "baseline" in res["score"] and "planned" in res["score"], res["score"]
    assert "U1" not in {m["designator"] for m in res["planned"]}, res["planned"]
    print("  [OK] PCB 布局默认只预览，fixed 仅显式生效")


def test_ca_place_blocks_infeasible_candidate_and_reports_preview_conflicts():
    # Candidate A moves onto fixed B. Force the optimizer helper to expose a bad
    # candidate so the final write gate is tested independently of search pruning.
    data = {"components": [
        _comp("A", 200, 100, 40, 40, []),
        _comp("B", 800, 100, 40, 40, []),
    ]}
    saved = (pcb._ca_translations, pcb._ca_feasible, pcb._ca_energy, pcb.move_components)
    moves = []
    pcb._ca_translations = lambda unit, comps, box, step: [(600, 0)] if unit["members"] == ["A"] else []
    pcb._ca_feasible = lambda members, states, exclude, box: True
    pcb._ca_energy = lambda members, other, states, exclude, groups, relations: (
        0.0 if members and members[0]["x"] > 500 else 1.0, {})
    pcb.move_components = lambda sid, planned: moves.append(planned) or {"ok": True}
    try:
        preview = _with_stubs(lambda: pcb.ca_place(
            "sid", stride=100, iterations=0, fixed=["B"]), data)
        applied = _with_stubs(lambda: pcb.ca_place(
            "sid", stride=100, iterations=0, fixed=["B"], apply=True), data)
    finally:
        (pcb._ca_translations, pcb._ca_feasible,
         pcb._ca_energy, pcb.move_components) = saved

    assert preview["planned"] == [{"designator": "A", "x": 800.0, "y": 100.0}], preview["planned"]
    assert preview["candidate_feasible"] is False, preview
    assert preview["remaining_overlaps"] == 1, preview
    assert preview["conflicts_before"]["overlaps"] == 0, preview["conflicts_before"]
    assert applied["apply_blocked"], applied
    assert "applied" not in applied, applied
    assert not moves, "infeasible candidates must never be sent to the PCB writer"
    # 拦截原因要带位号和冲突对象，不能只有一句笼统说明
    blocked = applied["apply_blocked"]
    assert isinstance(blocked, dict) and blocked.get("violations"), applied
    hit = blocked["violations"][0]
    assert {hit["designator"], hit.get("other")} == {"A", "B"} and hit["reason"] == "overlap", hit
    print("  [OK] 不可行候选拦截写板，预览冲突按候选位置统计")


def test_ca_place_fixed_out_of_board_does_not_block_apply():
    # 实测根因：fixed 的 J1 本来就越出板框，_ca_states_feasible 把 fixed 也算进去，
    # 导致 apply=true 永远被拦截。fixed 器件不参与可行判定，只报告 fixed_violations。
    data = {"components": [
        _comp("A", 200, 100, 40, 40, []),
        _comp("B", 800, 100, 40, 40, []),
        _comp("J1", -50, 100, 60, 40, []),   # 出板框（minX=-80 < 0+CA_EDGE）
    ]}
    saved = (pcb._ca_translations, pcb._ca_feasible, pcb._ca_energy, pcb.move_components)
    moves = []
    pcb._ca_translations = lambda unit, comps, box, step: [(500, 0)] if unit["members"] == ["A"] else []
    pcb._ca_feasible = lambda members, states, exclude, box: True
    pcb._ca_energy = lambda members, other, states, exclude, groups, relations: (
        0.0 if members and members[0]["x"] > 500 else 1.0, {})
    pcb.move_components = lambda sid, planned: moves.append(planned) or {"ok": True}
    try:
        applied = _with_stubs(lambda: pcb.ca_place(
            "sid", stride=100, iterations=0, fixed=["J1"], apply=True), data)
    finally:
        (pcb._ca_translations, pcb._ca_feasible,
         pcb._ca_energy, pcb.move_components) = saved

    assert applied["candidate_feasible"] is True, applied
    assert applied["violations"] == [], applied
    assert applied["fixed_violations"] and applied["fixed_violations"][0]["designator"] == "J1", applied
    assert "apply_blocked" not in applied, applied
    assert moves and moves[0] == [{"designator": "A", "x": 700.0, "y": 100.0}], moves
    print("  [OK] fixed 越界不再拦截 apply，单独报告 fixed_violations")


def test_ca_place_movable_overlap_with_fixed_still_blocked():
    # 可动件压到 fixed 件上仍必须拦截，只是原因归到可动件
    data = {"components": [
        _comp("A", 200, 100, 40, 40, []),
        _comp("B", 800, 100, 40, 40, []),
        _comp("J1", -50, 100, 60, 40, []),
    ]}
    saved = (pcb._ca_translations, pcb._ca_feasible, pcb._ca_energy, pcb.move_components)
    pcb._ca_translations = lambda unit, comps, box, step: [(600, 0)] if unit["members"] == ["A"] else []
    pcb._ca_feasible = lambda members, states, exclude, box: True
    pcb._ca_energy = lambda members, other, states, exclude, groups, relations: (
        0.0 if members and members[0]["x"] > 500 else 1.0, {})
    pcb.move_components = lambda sid, planned: (_ for _ in ()).throw(AssertionError("不应写板"))
    try:
        applied = _with_stubs(lambda: pcb.ca_place(
            "sid", stride=100, iterations=0, fixed=["B", "J1"], apply=True), data)
    finally:
        (pcb._ca_translations, pcb._ca_feasible,
         pcb._ca_energy, pcb.move_components) = saved
    assert applied["candidate_feasible"] is False, applied
    reasons = {(v["designator"], v["reason"]) for v in applied["violations"]}
    assert ("A", "overlap") in reasons, applied["violations"]
    assert all(v["designator"] != "J1" for v in applied["violations"]), applied["violations"]
    assert applied["apply_blocked"]["violations"] == applied["violations"], applied
    print("  [OK] 可动件压 fixed 件仍拦截，原因归到可动件")


def test_audit_new_rules():
    # 1) 不同器件丝印轮廓重叠（J2/C2 类）要报；归属用 parent 显式指定
    d = _base_data()
    d["components"][2]["id"] = "comp-j1"
    d["components"][3]["id"] = "comp-j2"
    d["silk"].append({"id": "o1", "kind": "line", "layer": 3, "parent": "comp-j1",
                      "bbox": {"minX": 100, "minY": 100, "maxX": 140, "maxY": 104}})
    d["silk"].append({"id": "o2", "kind": "line", "layer": 3, "parent": "comp-j2",
                      "bbox": {"minX": 130, "minY": 98, "maxX": 170, "maxY": 102}})
    res = _with_stubs(lambda: pcb.audit_board("sid"), d)
    rules = _rules(res)
    assert not rules["silkscreen_overlap"]["ok"], rules["silkscreen_overlap"]
    assert any(it.get("owner_a") and it.get("owner_b") and it["owner_a"] != it["owner_b"]
               for it in rules["silkscreen_overlap"]["items"]), rules["silkscreen_overlap"]

    # 2) 过孔打在丝印上
    d2 = _base_data()
    d2["vias"].append({"id": "v3", "net": "GND", "x": 440, "y": 367, "dia": 24})
    rules2 = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d2))
    assert not rules2["via_on_silkscreen"]["ok"], rules2["via_on_silkscreen"]

    # 3) 文字方向不统一（180°）
    d3 = _base_data()
    d3["silk"].append({"id": "t1", "kind": "attr", "layer": 3, "text": "C1", "key": "Designator",
                       "parent": "comp-c1", "x": 500, "y": 400, "rotation": 180.0,
                       "bbox": {"minX": 500, "minY": 400, "maxX": 540, "maxY": 430}})
    rules3 = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d3))
    assert not rules3["text_orientation_uniform"]["ok"], rules3["text_orientation_uniform"]

    # 4) 铺铜内缩没贴板框
    d4 = _base_data()
    d4["pours"][0]["outline"] = {"minX": 80, "minY": 80, "maxX": 920, "maxY": 420}
    rules4 = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d4))
    assert not rules4["pour_board_outline"]["ok"], rules4["pour_board_outline"]

    # 5) 过孔落在同网铺铜外
    d5 = _base_data()
    d5["vias"].append({"id": "v4", "net": "GND", "x": 950, "y": 50, "dia": 24})
    d5["pours"][0]["outline"] = {"minX": 80, "minY": 80, "maxX": 920, "maxY": 420}
    d5["pours"][0]["bbox"] = dict(d5["pours"][0]["outline"])
    rules5 = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d5))
    assert not rules5["via_in_pour"]["ok"], rules5["via_in_pour"]
    print("  [OK] 新规则：丝印轮廓重叠 / 过孔压丝印 / 文字方向 / 铺铜贴板框 / 过孔在铺铜内")


def test_audit_designator_far_and_pin_labels():
    # 位号字离所属器件太远 -> designator_near_component 失败
    d = _base_data()
    d["components"][0]["id"] = "comp-u1"
    d["silk"].append({"id": "a9", "kind": "attr", "layer": 3, "text": "U1", "key": "Designator",
                      "parent": "comp-u1", "x": 900, "y": 420, "rotation": 0,
                      "bbox": {"minX": 900, "minY": 420, "maxX": 940, "maxY": 440}})
    rules = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d))
    assert not rules["designator_near_component"]["ok"], rules["designator_near_component"]
    assert rules["designator_near_component"]["items"][0]["designator"] == "U1"
    # 位号压在自身外框线（J2 位号压 J2 边框）也要报 silkscreen_overlap
    d = _base_data()
    d["components"][3]["id"] = "comp-j2"
    d["silk"].append({"id": "a10", "kind": "attr", "layer": 3, "text": "J2", "key": "Designator",
                      "parent": "comp-j2", "x": 880, "y": 80, "rotation": 0,
                      "bbox": {"minX": 880, "minY": 80, "maxX": 920, "maxY": 100}})
    d["silk"].append({"id": "o3", "kind": "line", "layer": 3, "parent": "comp-j2",
                      "bbox": {"minX": 800, "minY": 70, "maxX": 1000, "maxY": 74}})
    rules = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d))
    assert not rules["silkscreen_overlap"]["ok"], rules["silkscreen_overlap"]
    # 连接器焊盘缺网络名丝印 -> connector_pin_labels 失败
    d = _base_data()
    d["silk"] = [s for s in d["silk"] if s["id"] != "lb1"]
    rules = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d))
    assert not rules["connector_pin_labels"]["ok"], rules["connector_pin_labels"]
    miss = rules["connector_pin_labels"]["items"]
    assert miss and miss[0]["designator"] == "J1" and miss[0]["net"] == "TXD", miss
    print("  [OK] 位号离器件过远 / 位号压自身边框 / 连接器缺网络名丝印")


def test_net_islands_cover_power_and_bottom_layers():
    # 3V3 两个焊盘只在底层各打一个过孔、无连线 -> 必须报 2 个岛（不能整网跳过）
    d = {
        "components": [
            _comp("U1", 200, 200, 100, 100, _comp_pads([("1", "VCC3V3", 180, 200)])),
            _comp("C1", 600, 200, 100, 100, _comp_pads([("1", "VCC3V3", 620, 200)])),
        ],
        "lines": [], "vias": [], "pours": [], "silk": [], "regions": [],
        "vias": [{"id": "v1", "net": "VCC3V3", "x": 180, "y": 220, "dia": 24},
                 {"id": "v2", "net": "VCC3V3", "x": 620, "y": 220, "dia": 24}],
    }
    islands = _with_stubs(lambda: pcb._net_islands(d), d)
    assert islands.get("VCC3V3") == 2, islands
    # 顶层直连一条线即可连通
    d["lines"] = [_line("VCC3V3", (180, 200), (620, 200), w=40.0)]
    islands2 = _with_stubs(lambda: pcb._net_islands(d), d)
    assert "VCC3V3" not in islands2, islands2
    # 过孔+底层走线也能连通
    d["lines"] = [_line("VCC3V3", (180, 220), (620, 220), layer=2, w=40.0)]
    islands3 = _with_stubs(lambda: pcb._net_islands(d), d)
    assert "VCC3V3" not in islands3, islands3
    print("  [OK] 连通性统计覆盖电源网与底层，过孔悬空会报岛")


def test_normalize_text_wiring():
    calls = []
    orig = pcb._invoke
    pcb._invoke = lambda sid, code, timeout=None: (
        calls.append((sid, code, timeout)) or [
            {"id": "a1", "kind": "attr", "text": "J1", "from": 180.0, "to": 0.0,
             "x": 10.0, "y": 20.0, "bbox": {"minX": 10, "minY": 20, "maxX": 50, "maxY": 60}},
        ])
    try:
        res = pcb.normalize_text("sid")
    finally:
        pcb._invoke = orig
    assert res["count"] == 1 and res["changed"][0]["to"] == 0.0, res
    assert calls and "pcb_PrimitiveAttribute.modify" in calls[0][1] and "pcb_Document.save" in calls[0][1]
    print("  [OK] pcb_normalize_text 统一方向并回读")


def test_clear_routing_returns_counts():
    calls = []
    orig = pcb._invoke
    pcb._invoke = lambda sid, code, timeout=None: (
        calls.append((sid, code, timeout)) or {"lines": 94, "vias": 33})
    try:
        res = pcb.clear_routing("sid")
    finally:
        pcb._invoke = orig
    assert res == {"cleared": True, "lines_removed": 94, "vias_removed": 33}, res
    assert calls and "pcb_PrimitiveLine.delete" in calls[0][1] and "pcb_PrimitiveVia.delete" in calls[0][1]
    print("  [OK] pcb_clear_routing 只清走线过孔并返回计数")


def test_layout_map_includes_texts_and_pads():
    d = _base_data()
    d["silk"].append({"id": "a1", "kind": "attr", "layer": 3, "text": "U1", "key": "Designator",
                      "parent": "comp-u1", "x": 420.0, "y": 360.0, "rotation": 0.0,
                      "bbox": {"minX": 420.0, "minY": 360.0, "maxX": 465.0, "maxY": 405.0}})
    m = _with_stubs(lambda: pcb.layout_map("sid"), d)
    comps = {c["designator"]: c for c in m["components"]}
    assert "U1" in comps and comps["U1"]["pads"], comps.get("U1")
    p1 = next(p for p in comps["U1"]["pads"] if p["number"] == "1")
    assert p1["net"] == "VCC" and p1["x"] == 500 and p1["bbox"]["minX"] < 500 < p1["bbox"]["maxX"], p1
    texts = {t["id"]: t for t in m["texts"]}
    assert "a1" in texts and texts["a1"]["kind"] == "attr" and texts["a1"]["key"] == "Designator", texts
    assert texts["a1"]["x"] == 420 and texts["a1"]["y"] == 360 and texts["a1"]["rotation"] == 0.0, texts["a1"]
    assert texts["a1"]["parent"] == "comp-u1", texts["a1"]
    assert texts["s1"]["kind"] == "text" and texts["s1"]["text"] == "U1", texts.get("s1")
    assert "s2" not in texts, "轮廓线不算文字"
    print("  [OK] pcb_layout 带焊盘 bbox 和位号/文字锚点")


def test_move_text_wiring():
    calls = []
    orig = pcb._invoke
    pcb._invoke = lambda sid, code, timeout=None: (
        calls.append((sid, code, timeout)) or [
            {"target": "C1", "ok": True, "id": "a1", "x": 400.0, "y": 500.0, "rotation": 90.0,
             "bbox": {"minX": 355.0, "minY": 500.0, "maxX": 400.0, "maxY": 545.0}},
            {"target": "nope", "ok": False, "error": "找不到对应的文字/位号"},
        ])
    try:
        res = pcb.move_text("sid", [
            {"designator": "C1", "x": "400", "y": 500.0},
            {"id": "t9", "cx": 300, "cy": 310, "rotation": 0},
            {"designator": "nope"},
            {"x": 1, "y": 2},          # 没给 designator/id/text，丢弃
            "bad-item",
        ])
    finally:
        pcb._invoke = orig
    assert res["count"] == 1 and len(res["moved"]) == 1 and len(res["failed"]) == 1, res
    sid, code, timeout = calls[0]
    assert sid == "sid" and timeout == 240000, (sid, timeout)
    for needle in ("pcb_PrimitiveAttribute.getAll", "pcb_PrimitiveString.getAll",
                   "eda.pcb_PrimitiveAttribute.modify(cur.id, prop)",
                   "eda.pcb_PrimitiveString.modify(cur.id, prop)",
                   "eda.pcb_PrimitiveAttribute.get(cur.id)", "getPrimitivesBBox",
                   "pcb_Document.save", "c.key === 'Designator'"):
        assert needle in code, needle
    # 只把合法项塞进脚本，数值已转 float
    import json as _json
    payload = _json.loads(code.split("const items = ", 1)[1].split(";\nconst catalog", 1)[0])
    assert payload == [
        {"designator": "C1", "x": 400.0, "y": 500.0},
        {"id": "t9", "cx": 300.0, "cy": 310.0, "rotation": 0.0},
        {"designator": "nope"},
    ], payload
    raised = False
    try:
        pcb.move_text("sid", [])
    except RuntimeError:
        raised = True
    assert raised, "空 items 应报错"
    print("  [OK] pcb_move_text 只挪指定文字并回读，空列表报错")


def test_route_board_adjusts_layout_on_failed_net():
    data = {
        "components": [
            _comp("U1", 150, 150, 40, 40, _comp_pads([("1", "SIG", 150, 150)])),
            _comp("U2", 750, 150, 40, 40, _comp_pads([("1", "SIG", 750, 150)])),
        ],
        "silk": [], "cutouts": [], "holes": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}
    names = ("board_box", "snapshot", "set_drc_clearance", "ensure_keepout_regions",
             "ensure_copper_layers", "_build_router", "_power_stubs", "_emit",
             "ensure_surface_pours", "_stitch_vias", "_rebuild", "normalize_text",
             "label_connector_pins", "place_designators", "move_components")
    saved = {n: getattr(pcb, n) for n in names}
    build_calls = []
    moved_seen = []

    def fake_build(cur_data, opts):
        failed = len(build_calls) == 0
        build_calls.append(failed)
        stats = {"SIG": {"pads": 2, "edges": 0 if failed else 1, "ok": not failed}}
        return [], [], stats, [], box

    try:
        pcb.board_box = lambda sid: box
        pcb.snapshot = lambda sid: copy.deepcopy(data)
        pcb.set_drc_clearance = lambda *a, **k: None
        pcb.ensure_keepout_regions = lambda *a, **k: None
        pcb.ensure_copper_layers = lambda *a, **k: False
        pcb._build_router = fake_build
        pcb._power_stubs = lambda pads, opts, avoid_segs=(), avoid_vias=(): ([], [])
        pcb._emit = lambda *a, **k: {"created": 0, "failed": 0, "errors": []}
        pcb.ensure_surface_pours = lambda *a, **k: {}
        pcb._stitch_vias = lambda *a, **k: []
        pcb._rebuild = lambda sid: True
        pcb.normalize_text = lambda *a, **k: {"count": 0}
        pcb.label_connector_pins = lambda *a, **k: {"created": 0, "existing": 0, "planned": []}
        pcb.place_designators = lambda *a, **k: {"count": 0, "skipped": 0, "unresolved": []}
        pcb.move_components = lambda sid, moves, post_text=True: (
            moved_seen.extend(moves) or {"moved": [dict(m, ok=True) for m in moves], "failed": []})
        res = pcb.route_board("sid", layers=2, auto_adjust_layout=True, layout_rounds=1)
    finally:
        for n, v in saved.items():
            setattr(pcb, n, v)
    assert len(build_calls) == 2, build_calls
    assert moved_seen, "应该尝试移动失败网络的器件"
    adj = res["layout_adjustment"]
    assert adj["enabled"] and adj["rounds"] and adj["rounds"][0]["kept"], adj
    assert res["failed_nets"] == [], res
    print("  [OK] 布线失败自动调整器件位置并重试")


def test_router_aborts_by_task_id():
    import cortexia_abort as ab
    ab.reset()
    ab.clear_task("rt-task")
    ab.abort_task("rt-task", source="任务取消")
    try:
        with pcb._task_scope("rt-task"):
            try:
                pcb._build_router(DATA, {"box": BOX})
                assert False, "已取消的任务应该中止布线"
            except ab.Aborted as exc:
                assert "任务取消" in str(exc)
    finally:
        ab.clear_task("rt-task")
    print("  [OK] 布线器按 task_id 响应中止")


def test_router_avoids_netless_pad():
    nc_pad = {"number": "1", "net": "", "x": 200, "y": 100, "layer": 1,
              "bb": {"minX": 180, "minY": 80, "maxX": 220, "maxY": 120}}
    data = {
        "components": [
            _comp("U1", 100, 100, 20, 20, _comp_pads([("1", "SIG", 100, 100)])),
            _comp("NC1", 200, 100, 40, 40, [nc_pad]),
            _comp("U2", 300, 100, 20, 20, _comp_pads([("1", "SIG", 300, 100)])),
        ],
        "lines": [], "vias": [], "silk": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 400, "maxY": 200}
    segs, vias, stats, pads, _ = pcb._build_router(
        data, {"box": box, "clearance": 4.0, "skip_nets": []})
    assert stats["SIG"]["ok"], stats
    assert any(p.get("_obstacle_only") for p in pads), pads
    pad_rect = {"minX": 180, "minY": 80, "maxX": 220, "maxY": 120}
    tol = 8.0 / 2 + 4.0
    bad = [s for s in segs if pcb._seg_hits_rect(s["a"], s["b"], pad_rect, tol=tol)]
    assert not bad, bad
    print("  [OK] 无网络焊盘作为障碍参与避让")


def test_designator_font_shrinks_to_fit():
    d = {
        "components": [_comp("U1", 100, 100, 100, 100, [])],
        "silk": [{
            "id": "a1", "kind": "attr", "layer": 3, "text": "U1", "key": "Designator",
            "parent": "u1", "x": 200, "y": 20, "rotation": 0, "font_size": 45.0, "line_width": 6.3,
            "bbox": {"minX": 200, "minY": 20, "maxX": 245, "maxY": 65},
        }],
        "lines": [], "vias": [],
    }
    d["components"][0]["id"] = "u1"
    box = {"minX": 0, "minY": 0, "maxX": 200, "maxY": 200}
    res = _with_stubs(lambda: pcb.place_designators("sid", apply=False), d, box=box)
    assert res["planned"], res
    item = res["planned"][0]
    assert item["font_size"] < 45.0 and item["font_size"] >= pcb.DESIGNATOR_MIN_FONT, item
    assert item["line_width"] < 6.3, item
    js = pcb._PLACE_TEXT_JS % '[]'
    assert "fontSize" in js and "cur % 360" in js and "%%" not in js, js[:200]
    print("  [OK] 位号空间不足时自动缩小字号")


def test_ca_connector_snaps_to_edge_and_faces_out():
    d = {
        "components": [
            _comp("U1", 200, 250, 100, 100, _comp_pads([("1", "SIG", 200, 250)])),
            _comp("J1", 700, 250, 100, 60, _comp_pads([("1", "SIG", 680, 250)])),
        ],
        "lines": [], "vias": [], "silk": [],
    }
    res = _with_stubs(lambda: pcb.ca_place(
        "sid", grid_step=50, stride=100, iterations=0), d)
    planned = {m["designator"]: m for m in res["planned"]}
    assert "J1" in planned, res["planned"]
    moved = pcb._ca_shift_comp(d["components"][1], planned["J1"]["x"] - 700, planned["J1"]["y"] - 250)
    assert pcb._ca_connector_edge_ok(moved, BOX), moved
    assert abs(moved["bbox"]["maxX"] - BOX["maxX"]) <= 1.0, moved
    interior = pcb._ca_shift_comp(d["components"][1], 0.0, 0.0)
    violations = pcb._ca_layout_violations({"J1": interior}, BOX)
    assert violations and violations[0]["reason"] == "connector_not_at_edge", violations
    print("  [OK] 连接器自动贴板边且插口朝外")


def test_nudge_layout_for_failed_net_moves_closer():
    d = {
        "components": [
            _comp("U1", 150, 150, 40, 40, _comp_pads([("1", "SIG", 150, 150)])),
            _comp("U2", 750, 150, 40, 40, _comp_pads([("1", "SIG", 750, 150)])),
        ],
        "lines": [], "vias": [], "silk": [],
    }
    moves_seen = []
    orig_move, orig_snap = pcb.move_components, pcb.snapshot
    pcb.move_components = lambda sid, moves, post_text=True: (
        moves_seen.extend(moves) or {"moved": [dict(m, ok=True) for m in moves], "failed": []})
    pcb.snapshot = lambda sid: d
    try:
        moves, new_data = pcb._nudge_layout_for_routing("sid", d, BOX, ["SIG"], grid_step=25.0)
    finally:
        pcb.move_components, pcb.snapshot = orig_move, orig_snap
    assert moves and moves_seen == moves, moves
    by_des = {m["designator"]: m for m in moves}
    assert "U1" in by_des and by_des["U1"]["x"] > 150, moves
    assert "U2" in by_des and by_des["U2"]["x"] < 750, moves
    print("  [OK] 布线失败时自动小幅调整相关器件位置")


def test_audit_via_copper_radius_overlap():
    d = _base_data()
    # 焊盘 U1.1 在 (500,150)，默认 20x20；过孔圆心在焊盘外 8mil，但铜皮半径 12 已压进焊盘
    d["vias"].append({"id": "v2", "net": "GND", "x": 518, "y": 150, "dia": 24})
    rules = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d))
    assert not rules["via_on_pad"]["ok"], rules["via_on_pad"]
    hit = rules["via_on_pad"]["items"][0]
    assert hit["via"]["id"] == "v2" and hit["via"]["dia"] == 24.0, hit
    assert hit["pad"]["designator"] == "U1", hit
    # 圆心离焊盘 20mil > 过孔半径，才算不压
    d2 = _base_data()
    d2["vias"].append({"id": "v3", "net": "GND", "x": 530, "y": 150, "dia": 24})
    rules2 = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d2))
    assert rules2["via_on_pad"]["ok"], rules2["via_on_pad"]
    print("  [OK] 过孔压焊盘按铜皮圆半径判定")


def test_connector_labels_include_power_and_ground():
    d = {
        "components": [
            _comp("J1", 500, 250, 160, 120, _comp_pads([
                ("1", "TXD", 470, 230), ("2", "GND", 500, 230),
                ("3", "VCC3V3", 530, 230), ("4", "VBAT", 530, 270)])),
        ],
        "lines": [], "vias": [], "pours": [], "regions": [], "silk": [], "layers": [],
    }
    res = _with_stubs(lambda: pcb.label_connector_pins("sid", data=d, apply=False), d)
    # 排针 GND / 电源脚也要标网络名丝印
    assert {p["net"] for p in res["planned"]} == {"TXD", "GND", "VCC3V3", "VBAT"}, res["planned"]
    # audit 同样要求 GND/VCC 焊盘有丝印：删 J2 的 GND 标必须报缺
    d_audit = _base_data()
    d_audit["silk"] = [s for s in d_audit["silk"] if s["id"] != "lb2"]
    rules = _rules(_with_stubs(lambda: pcb.audit_board("sid"), d_audit))
    assert not rules["connector_pin_labels"]["ok"], rules["connector_pin_labels"]
    assert any(it["net"] == "GND" for it in rules["connector_pin_labels"]["items"])
    print("  [OK] 连接器 GND/电源焊盘也生成并要求网络名丝印")


def test_ca_board_balance_prefers_centered_envelope():
    box = BOX
    skew = {"designator": "U1", "x": 100, "y": 100,
            "bbox": {"minX": 80, "minY": 80, "maxX": 120, "maxY": 120}, "pads": []}
    center = {"designator": "U1", "x": 500, "y": 250,
              "bbox": {"minX": 480, "minY": 230, "maxX": 520, "maxY": 270}, "pads": []}
    cost_skew = pcb._ca_board_cost([skew], {}, set(), box)
    cost_center = pcb._ca_board_cost([center], {}, set(), box)
    assert cost_skew > 100 and cost_center < 1e-6, (cost_skew, cost_center)
    # ca_place 真实势能会把偏在左下角的单器件往板中心拉
    d = {"components": [_comp("R1", 100, 100, 40, 40, [])],
         "lines": [], "vias": [], "pours": [], "regions": [], "silk": [], "layers": []}
    res = _with_stubs(lambda: pcb.ca_place("sid", grid_step=200, stride=200, iterations=0), d)
    assert "board_balance" in res["score"]["baseline"], res["score"]
    assert res["score"]["planned"]["board_balance"] < res["score"]["baseline"]["board_balance"], res["score"]
    assert res["planned"], res
    print("  [OK] CA 布局含整板填充/居中势能")


def test_pcb_resize_pads_planning_and_apply():
    d = {
        "components": [_comp("J1", 300, 200, 100, 60, [
            {"number": "1", "net": "TXD", "x": 260, "y": 200, "layer": 1,
             "pad": ["RECT", 40, 20, 4], "hole": 0, "id": "p1"},
            {"number": "2", "net": "GND", "x": 260, "y": 230, "layer": 1,
             "pad": ["ELLIPSE", 40, 40], "hole": ["ROUND", 20], "id": "p2"},
        ])],
        "lines": [], "vias": [], "pours": [], "regions": [], "silk": [], "layers": [],
    }
    res = _with_stubs(lambda: pcb.resize_pads(
        "sid", items=[{"designator": "J1", "numbers": ["1"], "width": 30}], apply=False), d)
    assert len(res["planned"]) == 1 and res["changed"] == 1, res
    assert (res["planned"][0]["width"], res["planned"][0]["height"]) == (30.0, 20.0), res
    # 通孔 20mil，目标 20x20 不满足 20+2*6 环宽 -> 跳过不改
    bad = _with_stubs(lambda: pcb.resize_pads(
        "sid", designator="J1", numbers=["2"], width=20, apply=False), d)
    assert not bad["planned"] and bad["skipped"], bad
    assert "环宽" in bad["skipped"][0]["error"] or "通孔" in bad["skipped"][0]["error"], bad
    # ELLIPSE 只给 width 按直径同时改高
    good = _with_stubs(lambda: pcb.resize_pads(
        "sid", designator="J1", numbers=["2"], width=36, apply=False), d)
    assert (good["planned"][0]["width"], good["planned"][0]["height"]) == (36.0, 36.0), good
    # apply=true 才调用 EDA 修改并回读
    calls = []
    orig_inv, orig_snap = pcb._invoke, pcb.snapshot
    def fake(sid, code, timeout=None):
        calls.append((sid, code, timeout))
        return [{"ok": True, "id": "p1", "pad": ["RECT", 30, 20, 4]}]
    pcb._invoke = fake
    pcb.snapshot = lambda sid: copy.deepcopy(d)
    try:
        applied = pcb.resize_pads("sid", designator="J1", numbers=["1"], width=30, apply=True)
    finally:
        pcb._invoke = orig_inv
        pcb.snapshot = orig_snap
    assert applied["applied"] and calls, applied
    assert "pcb_PrimitivePad.modify" in calls[0][1] and "pcb_Document.save" in calls[0][1], calls[0]
    print("  [OK] pcb_resize_pads 计算/环宽保护/回读调用")


def test_pcb_remove_texts_and_vias():
    d = _base_data()
    d["components"][2]["pads"][0]["x"] = 100
    # J1 是连接器，焊盘 net=TXD（信号）不删；J2 是连接器 GND，旁边 GND 标要删
    res = _with_stubs(lambda: pcb.remove_texts("sid", connector_power_labels=True, apply=False), d)
    assert [m["id"] for m in res["matched"]] == ["lb2"], res["matched"]
    assert res["matched"][0]["reason"] == "connector_power_label", res
    # 按文本删除只匹配 kind=text，不动位号属性
    res2 = _with_stubs(lambda: pcb.remove_texts("sid", texts=["U1"], apply=False), d)
    assert [m["id"] for m in res2["matched"]] == ["s1"], res2["matched"]
    # 过孔删除：按铜皮半径命中焊盘
    d2 = _base_data()
    d2["vias"].append({"id": "v2", "net": "GND", "x": 518, "y": 150, "dia": 24})
    d2["vias"].append({"id": "v3", "net": "GND", "x": 530, "y": 150, "dia": 24})
    rv = _with_stubs(lambda: pcb.remove_vias("sid", on_pad=True, apply=False), d2)
    assert {m["id"] for m in rv["matched"]} == {"v2"}, rv["matched"]
    # apply=True 走 delete 并保存
    calls = []
    orig_inv, orig_snap = pcb._invoke, pcb.snapshot
    def fake(sid, code, timeout=None):
        calls.append(code)
        return {"removed": ["lb2"], "failed": []}
    pcb._invoke = fake
    pcb.snapshot = lambda sid: copy.deepcopy(d)
    try:
        out = pcb.remove_texts("sid", ids=["lb2"])
    finally:
        pcb._invoke = orig_inv
        pcb.snapshot = orig_snap
    assert out["removed"] == ["lb2"] and calls, out
    assert "pcb_PrimitiveString.delete" in calls[0] and "pcb_Document.save" in calls[0], calls[0]
    print("  [OK] pcb_remove_texts / pcb_remove_vias 筛选与删除调用")


def test_power_stubs_avoid_same_net_neighbor_pads():
    pads = [
        {"net": "GND", "th": False, "w": 20, "h": 20, "x": 100, "y": 100, "layer": 1},
        {"net": "GND", "th": False, "w": 20, "h": 20, "x": 100, "y": 134, "layer": 1},
    ]
    stubs, vias = pcb._power_stubs(pads, {
        "plane_nets": ["GND"], "box": {"minX": 0, "minY": 0, "maxX": 500, "maxY": 500}})
    assert stubs and vias, (stubs, vias)
    x, y = vias[0]["x"], vias[0]["y"]
    assert abs(x - 100) > 20 or abs(y - 134) > 20, (x, y)
    assert all(not (abs(v["x"] - o["x"]) < 10 + 12 + 4 and abs(v["y"] - o["y"]) < 10 + 12 + 4)
               for v in vias for o in pads), vias
    print("  [OK] 电源短线过孔避开同网络相邻焊盘")


def test_net_widths_override_builtin_fallbacks():
    # AI 下发的 net_widths 优先于内置电源/信号线宽兜底
    assert pcb._net_width("VCC3V3", {"net_widths": {"VCC3V3": 30.0}}) == 30.0
    assert pcb._net_width("VBUS5V", {"net_widths": {"VBUS5V": 30.0}}) == 30.0
    # 未指定时仍走内置兜底（电源宽、信号 track），不报错
    assert pcb._net_width("SIG", {}) == 8.0
    print("  [OK] net_widths 覆盖内置线宽兜底")


def test_router_honors_net_order():
    data = {
        "components": [
            _comp("U1", 100, 60, 20, 20, _comp_pads([("1", "SIGA", 100, 60)])),
            _comp("U2", 300, 60, 20, 20, _comp_pads([("1", "SIGA", 300, 60)])),
            _comp("U3", 100, 140, 20, 20, _comp_pads([("1", "SIGB", 100, 140)])),
            _comp("U4", 300, 140, 20, 20, _comp_pads([("1", "SIGB", 300, 140)])),
        ],
        "lines": [], "vias": [], "silk": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 400, "maxY": 200}
    segs, vias, stats, pads, _ = pcb._build_router(
        data, {"box": box, "skip_nets": [], "net_order": ["SIGB", "SIGA"]})
    assert list(stats.keys())[:2] == ["SIGB", "SIGA"], list(stats.keys())
    print("  [OK] net_order 决定布线顺序")


def test_auto_adjust_layout_default_off():
    # 布局是 AI 的职责：默认不自动挪器件，失败也不重试挪位
    data = {
        "components": [
            _comp("U1", 150, 150, 40, 40, _comp_pads([("1", "SIG", 150, 150)])),
            _comp("U2", 750, 150, 40, 40, _comp_pads([("1", "SIG", 750, 150)])),
        ],
        "silk": [], "cutouts": [], "holes": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}
    names = ("board_box", "snapshot", "set_drc_clearance", "ensure_keepout_regions",
             "ensure_copper_layers", "_build_router", "_power_stubs", "_emit",
             "ensure_surface_pours", "_stitch_vias", "_rebuild", "normalize_text",
             "label_connector_pins", "place_designators", "move_components")
    saved = {n: getattr(pcb, n) for n in names}
    build_calls = []
    moved_seen = []

    def fake_build(cur_data, opts):
        build_calls.append(True)
        stats = {"SIG": {"pads": 2, "edges": 0, "ok": False}}
        return [], [], stats, [], box

    try:
        pcb.board_box = lambda sid: box
        pcb.snapshot = lambda sid: copy.deepcopy(data)
        pcb.set_drc_clearance = lambda *a, **k: None
        pcb.ensure_keepout_regions = lambda *a, **k: None
        pcb.ensure_copper_layers = lambda *a, **k: False
        pcb._build_router = fake_build
        pcb._power_stubs = lambda pads, opts, avoid_segs=(), avoid_vias=(): ([], [])
        pcb._emit = lambda *a, **k: {"created": 0, "failed": 0, "errors": []}
        pcb.ensure_surface_pours = lambda *a, **k: {}
        pcb._stitch_vias = lambda *a, **k: []
        pcb._rebuild = lambda sid: True
        pcb.normalize_text = lambda *a, **k: {"count": 0}
        pcb.label_connector_pins = lambda *a, **k: {"created": 0, "existing": 0, "planned": []}
        pcb.place_designators = lambda *a, **k: {"count": 0, "skipped": 0, "unresolved": []}
        pcb.move_components = lambda sid, moves, post_text=True: (
            moved_seen.extend(moves) or {"moved": [], "failed": []})
        res = pcb.route_board("sid", layers=2)
    finally:
        for n, v in saved.items():
            setattr(pcb, n, v)
    assert len(build_calls) == 1, build_calls
    assert not moved_seen, "默认不应自动挪器件"
    assert res["layout_adjustment"]["enabled"] is False, res["layout_adjustment"]
    print("  [OK] auto_adjust_layout 默认关闭，不自动挪器件")


def test_resolve_overlaps_fixed_locks_parts():
    data = {
        "components": [
            _comp("C1", 100, 100, 40, 40, []),
            _comp("C2", 110, 110, 40, 40, []),
        ],
        "silk": [], "cutouts": [], "holes": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}
    orig_snap, orig_box = pcb.snapshot, pcb.board_box
    try:
        pcb.snapshot = lambda sid: copy.deepcopy(data)
        pcb.board_box = lambda sid: box
        # 全部锁定 -> 不挪
        res_fixed = pcb.resolve_overlaps("sid", apply=False, fixed=["C1", "C2"])
        assert res_fixed["planned"] == [] and res_fixed["unresolved"] == [], res_fixed
        # 不锁 -> 有重叠就会挪开一颗
        res_free = pcb.resolve_overlaps("sid", apply=False)
        assert res_free["planned"], res_free
    finally:
        pcb.snapshot, pcb.board_box = orig_snap, orig_box
    print("  [OK] resolve_overlaps 用 fixed 决定锁定器件，不再是内置位号")


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
