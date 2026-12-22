#!/usr/bin/env python3
"""test_pcb_incremental.py — PCB 增量编辑测试

覆盖：
1) 布线器增量：只布指定网络子集、已有异网走线/过孔障碍避让、同网既有铜皮复用不重铺；
2) route_board 增量参数（nets/ripup_nets/keep_existing/finish，不自动升层、不整板收尾）；
3) cortexia_pcb_incremental：规范化快照、差异审计、自动留底、回滚（器件/走线/文字）；
4) eda 插件工具接线：pcb_baseline / pcb_diff / pcb_rollback、pcb_route 新参数、自动留底。
"""

import copy
import importlib.util
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "pcb_inc_router_test", str(VAULT_DIR / "cortexia_pcb_router.py"))
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

spec_inc = importlib.util.spec_from_file_location(
    "pcb_inc_mod_test", str(VAULT_DIR / "cortexia_pcb_incremental.py"))
inc = importlib.util.module_from_spec(spec_inc)
spec_inc.loader.exec_module(inc)

spec_ed = importlib.util.spec_from_file_location(
    "eda_tools_inc_test", str(VAULT_DIR / "plugins" / "eda" / "tools.py"))
ed = importlib.util.module_from_spec(spec_ed)
spec_ed.loader.exec_module(ed)

BOX = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}


def _pad(number, net, x, y, layer=1):
    return {"number": number, "net": net, "x": x, "y": y, "layer": layer, "pad": ["RECT", 20, 20]}


def _comp(designator, x, y, pads, cid=None, w=80, h=80):
    return {
        "id": cid or ("cid-" + designator), "designator": designator,
        "x": x, "y": y, "rotation": 0, "layer": 1,
        "bbox": {"minX": x - w / 2, "minY": y - h / 2, "maxX": x + w / 2, "maxY": y + h / 2},
        "pads": pads,
    }


def _line(net, a, b, layer=1, w=8.0, lid=None):
    return {"id": lid or f"l-{net}-{a[0]}-{a[1]}-{b[0]}-{b[1]}", "net": net,
            "layer": layer, "a": list(a), "b": list(b), "w": w}


def _state_data():
    return {
        "components": [
            _comp("U1", 500, 250, [_pad("1", "VCC", 500, 150), _pad("2", "GND", 500, 350),
                                    _pad("3", "TXD", 400, 250)], cid="c-u1", w=200, h=200),
            _comp("C1", 500, 100, [_pad("1", "VCC", 500, 130), _pad("2", "GND", 500, 70)],
                  cid="c-c1", w=60, h=60),
            _comp("J1", 100, 120, [_pad("1", "TXD", 100, 100)], cid="c-j1", w=80, h=60),
        ],
        "lines": [
            _line("VCC", (500, 150), (500, 130)),
            _line("TXD", (400, 250), (100, 100), w=8.0),
        ],
        "vias": [{"id": "v1", "net": "GND", "x": 650, "y": 300, "dia": 24, "hole": 12}],
        "pours": [{"id": "p1", "net": "GND", "layer": 1,
                   "bbox": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}}],
        "regions": [{"id": "r1", "layer": 12, "rule_type": [5, 6, 7], "name": "KEEPOUT_L1",
                     "bbox": {"minX": 280, "minY": 285, "maxX": 320, "maxY": 315}}],
        "silk": [
            {"id": "s1", "kind": "text", "layer": 3, "text": "VIN", "x": 420, "y": 360,
             "rotation": 0, "bbox": {"minX": 420, "minY": 360, "maxX": 460, "maxY": 375}},
            {"id": "a1", "kind": "attr", "layer": 3, "text": "U1", "key": "Designator",
             "parent": "c-u1", "x": 520, "y": 180, "rotation": 0,
             "bbox": {"minX": 520, "minY": 180, "maxX": 540, "maxY": 195}},
            {"id": "s2", "kind": "line", "layer": 3, "text": "",
             "bbox": {"minX": 600, "minY": 150, "maxX": 640, "maxY": 160}},
        ],
        "cutouts": [{"id": "cu1", "bbox": {"minX": 800, "minY": 100, "maxX": 850, "maxY": 150}}],
        "holes": [{"id": "h1", "x": 900, "y": 400, "hole": 126,
                   "bbox": {"minX": 890, "minY": 390, "maxX": 910, "maxY": 410}}],
        "layers": [{"id": 1, "name": "TopLayer", "status": 1},
                   {"id": 2, "name": "BottomLayer", "status": 1}],
    }


class FakePcb:
    """内存版 router，模拟回滚用到的 snapshot / board_box / move_components / _invoke / _emit / _rebuild。"""

    _CLEAR = router._CLEAR
    _REBUILD = router._REBUILD

    def __init__(self, data=None, box=None):
        self.data = copy.deepcopy(data or _state_data())
        self.box = copy.deepcopy(box or BOX)
        self.calls = []

    def snapshot(self, sid):
        return copy.deepcopy(self.data)

    def board_box(self, sid):
        return copy.deepcopy(self.box)

    def move_components(self, sid, moves, post_text=True):
        self.calls.append(("move", moves, post_text))
        comps = {c["designator"]: c for c in self.data["components"]}
        moved, failed = [], []
        for m in moves:
            c = comps.get(m.get("designator"))
            if not c:
                failed.append({"designator": m.get("designator"), "ok": False})
                continue
            oldx, oldy = c["x"], c["y"]
            if m.get("x") is not None:
                c["x"] = m["x"]
            if m.get("y") is not None:
                c["y"] = m["y"]
            if m.get("rotation") is not None:
                c["rotation"] = m["rotation"]
            dx, dy = c["x"] - oldx, c["y"] - oldy
            for s in self.data["silk"]:
                if s.get("kind") == "attr" and s.get("key") == "Designator" and s.get("parent") == c.get("id"):
                    s["x"] += dx
                    s["y"] += dy
                    if s.get("bbox"):
                        s["bbox"] = {k: v + (dx if "X" in k else dy) for k, v in s["bbox"].items()}
            moved.append({"designator": c["designator"], "ok": True,
                          "x": c["x"], "y": c["y"], "rotation": c["rotation"]})
        return {"moved": moved, "failed": failed, "count": len(moved)}

    def _invoke(self, sid, code, timeout=None):
        self.calls.append(("invoke", code[:40], timeout))
        if code == router._CLEAR:
            n = (len(self.data["lines"]), len(self.data["vias"]))
            self.data["lines"] = []
            self.data["vias"] = []
            return {"lines": n[0], "vias": n[1]}
        if code == router._REBUILD:
            return True
        m = re.search(r"const items = (\[.*?\]);\n", code, re.S)
        if m and "pcb_PrimitiveAttribute" in code:
            items = json.loads(m.group(1))
            by_id = {s.get("id"): s for s in self.data["silk"]}
            out = []
            for it in items:
                s = by_id.get(it.get("id"))
                if not s:
                    out.append({"id": it.get("id"), "ok": False})
                    continue
                s["x"] = it.get("x", s.get("x"))
                s["y"] = it.get("y", s.get("y"))
                s["rotation"] = it.get("rotation", s.get("rotation"))
                # bbox 跟着近似平移即可（diff 只比锚点/旋转）
                if s.get("bbox"):
                    s["bbox"] = {k: v + (it.get("x", 0) - 0 if False else 0) for k, v in s["bbox"].items()}
                out.append({"id": it.get("id"), "ok": True})
            return out
        return {}

    def _emit(self, sid, segs, vias, chunk=1200):
        self.calls.append(("emit", len(segs), len(vias)))
        for s in segs:
            self.data["lines"].append({"id": f"nl{len(self.data['lines'])}", "net": s["net"],
                                       "layer": s["layer"], "a": list(s["a"]),
                                       "b": list(s["b"]), "w": s["w"]})
        for v in vias:
            self.data["vias"].append({"id": f"nv{len(self.data['vias'])}", "net": v["net"],
                                      "x": v["x"], "y": v["y"],
                                      "dia": v.get("dia", 24), "hole": v.get("hole", 12)})
        return {"created": len(segs) + len(vias), "failed": 0, "errors": []}

    def _rebuild(self, sid):
        self.calls.append(("rebuild",))
        return True


# ---------------------------------------------------------------- 布线器增量

def _route_data():
    return {
        "components": [
            _comp("A1", 100, 100, [_pad("1", "NET_A", 100, 100)]),
            _comp("A2", 400, 100, [_pad("1", "NET_A", 400, 100)]),
            _comp("B1", 100, 300, [_pad("1", "NET_B", 100, 300)]),
            _comp("B2", 400, 300, [_pad("1", "NET_B", 400, 300)]),
        ],
        # B 网现有竖线挡住 A 网直线路径（顶层+底层都挡，只能绕板边走）
        "lines": [_line("NET_B", (250, 40), (250, 360), layer=1),
                  _line("NET_B", (250, 40), (250, 360), layer=2)],
        "vias": [], "pours": [], "regions": [], "silk": [], "cutouts": [], "holes": [], "layers": [],
    }


ROUTE_BOX = {"minX": 0, "minY": 0, "maxX": 500, "maxY": 420}


def test_build_router_nets_subset_and_obstacle():
    data = _route_data()
    opts = {"box": ROUTE_BOX, "grid": 5, "clearance": 4, "track": 8,
            "skip_nets": (), "keep_existing": True, "nets": ["NET_A"],
            "keepouts": [], "silk_boxes": []}
    segs, vias, stats, pads, box = router._build_router(data, opts)
    assert set(stats) == {"NET_A"}, stats
    assert stats["NET_A"]["ok"] is True and stats["NET_A"]["edges"] >= 1, stats
    assert segs and all(s["net"] == "NET_A" for s in segs), segs[:3]
    barrier = ((250.0, 40.0), (250.0, 360.0))
    min_d = min(router._seg_seg_dist(s["a"], s["b"], *barrier) for s in segs)
    assert min_d >= 4.0, ("新增走线离已有异网走线太近", min_d)
    total_len = sum(router._dist(s["a"], s["b"]) for s in segs)
    assert total_len > 400, ("没有绕开障碍", total_len)
    for v in vias:
        d = router._seg_dist(v["x"], v["y"], *barrier)
        assert d >= 4.0 + 4.0 + 12.0, ("换层过孔离已有异网走线太近", v, d)
    print("  [OK] _build_router 只布指定网络，并避让已有异网走线")


def test_build_router_reuses_existing_same_net_copper():
    # 三焊盘：A1-A2 已有同网走线，A3 未连 → 只补 A2→A3 一段
    data = {
        "components": [
            _comp("A1", 100, 100, [_pad("1", "NET_C", 100, 100)]),
            _comp("A2", 300, 100, [_pad("1", "NET_C", 300, 100)]),
            _comp("A3", 600, 100, [_pad("1", "NET_C", 600, 100)]),
        ],
        "lines": [_line("NET_C", (100, 100), (300, 100))],
        "vias": [], "pours": [], "regions": [], "silk": [], "cutouts": [], "holes": [], "layers": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 800, "maxY": 300}
    opts = {"box": box, "grid": 5, "clearance": 4, "track": 8,
            "skip_nets": (), "keep_existing": True, "nets": ["NET_C"],
            "keepouts": [], "silk_boxes": []}
    segs, vias, stats, pads, _ = router._build_router(data, opts)
    assert stats["NET_C"]["ok"] is True, stats
    assert stats["NET_C"]["edges"] == 1, stats
    assert segs, "应补 A2→A3 的连接"
    assert min(s["a"][0] for s in segs) >= 300 - 5, segs[:3]

    # 两焊盘已被既有同网走线完全连通 → 不重铺
    data2 = copy.deepcopy(data)
    data2["components"] = data2["components"][:2]
    opts2 = dict(opts)
    segs2, vias2, stats2, _, _ = router._build_router(data2, opts2)
    assert stats2["NET_C"]["ok"] is True and stats2["NET_C"]["edges"] == 0, stats2
    assert segs2 == [] and vias2 == [], (segs2, vias2)
    print("  [OK] _build_router 复用既有同网铜皮，只补未连焊盘")


def test_route_board_incremental_options():
    data = _route_data()
    calls = []

    def fake_invoke(sid, code, timeout=None):
        calls.append(code)
        if code.startswith("\nconst nets = new Set("):
            return {"lines": 1, "vias": 0}
        if code == router._REBUILD:
            return True
        if "created" in code and "pcb_PrimitiveLine.create" in code:
            return {"created": 2, "failed": 0, "errors": []}
        return {}

    orig = (router.snapshot, router.board_box, router._invoke)
    router.snapshot = lambda sid: copy.deepcopy(data)
    router.board_box = lambda sid: ROUTE_BOX
    router._invoke = fake_invoke
    try:
        res = router.route_board("sid", nets=["NET_A"], ripup_nets=["NET_A"],
                                 keep_existing=True)
    finally:
        router.snapshot, router.board_box, router._invoke = orig
    assert res["incremental"] is True and res["finished"] is False, res
    assert res["nets_requested"] == ["NET_A"] and res["routed_nets"] == ["NET_A"], res
    assert res["ripped"] == {"lines": 1, "vias": 0} and res["cleared"] is None, res
    assert res["surface_pours"] == {"skipped": True} and res["stitching_vias"] == 0, res
    assert res["normalized_texts"] == 0 and res["placed_designators"]["count"] == 0, res
    assert res["failed_nets"] == [] and res["segments"] >= 1, res
    assert any(c.startswith("\nconst nets = new Set(") and "NET_A" in c for c in calls), calls
    assert not any("pcb_PrimitiveString" in c or "modifyBoardName" in c for c in calls), calls
    # 增量不改 DRC 规则
    assert not any("Safe Spacing" in c for c in calls), calls
    print("  [OK] route_board 增量：只拆/只布指定网络，跳过整板收尾与自动升层")


def test_route_board_incremental_protects_inner_plane_nets():
    # 板上已有内层 VCC3V3 平面：增量不应拆它的旧铜皮，也不该拉表层走线；
    # 未连着同网铜皮的 SMD 电源焊盘自动补短线+过孔接回平面
    data = {
        "components": [_comp("C9", 500, 250, [_pad("1", "VCC3V3", 500, 250)])],
        "lines": [], "vias": [],
        "pours": [{"id": "p16", "net": "VCC3V3", "layer": 16,
                   "bbox": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 600}}],
        "regions": [], "silk": [], "cutouts": [], "holes": [], "layers": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 600}
    calls = []

    def fake_invoke(sid, code, timeout=None):
        calls.append(code)
        if code == router._CLEAR or code.startswith("\nconst nets = new Set("):
            raise AssertionError("增量不应拆内层平面网络的旧铜皮")
        if code == router._REBUILD:
            return True
        if "pcb_PrimitiveLine.create" in code:
            return {"created": 2, "failed": 0, "errors": []}
        return {}

    orig = (router.snapshot, router.board_box, router._invoke)
    router.snapshot = lambda sid: copy.deepcopy(data)
    router.board_box = lambda sid: box
    router._invoke = fake_invoke
    try:
        res = router.route_board("sid", nets=["VCC3V3"], ripup_nets=["VCC3V3"])
    finally:
        router.snapshot, router.board_box, router._invoke = orig
    assert res["incremental"] is True and res["ripped"] is None, res
    assert res["routed_nets"] == [], res
    assert "VCC3V3" in res["plane_nets"] and res["power_plane"] == "VCC3V3", res
    assert res["power_stubs"] == 1 and res["segments"] == 1 and res["vias"] == 1, res
    print("  [OK] route_board 增量保护已有内层平面网，只给未连焊盘补 stub")


# ---------------------------------------------------------------- 增量模块

def test_canonical_and_diff():
    data = _state_data()
    before = inc.canonical_state(data, BOX)
    changed = copy.deepcopy(data)
    for c in changed["components"]:
        if c["designator"] == "C1":
            c["x"] += 50
            c["y"] += 20
    changed["lines"] = [l for l in changed["lines"] if l["net"] != "TXD"]
    changed["lines"].append(_line("SW", (300, 300), (350, 300)))
    changed["silk"][0]["x"] += 10
    changed["vias"].append({"id": "v2", "net": "VCC", "x": 520, "y": 130, "dia": 24, "hole": 12})
    after = inc.canonical_state(changed, BOX)

    d = inc.diff_states(before, after)
    assert d["changed"] is True
    comp = d["changes"]["components"]
    assert comp["moved"] and comp["moved"][0]["designator"] == "C1", comp["moved"]
    assert comp["moved"][0]["dx"] == 50 and comp["moved"][0]["dy"] == 20, comp["moved"]
    rt = d["changes"]["routing"]
    assert rt["lines"]["removed"] == 1 and rt["lines"]["added"] == 1, rt
    assert rt["lines"]["removed_by_net"] == {"TXD": 1}, rt
    assert rt["lines"]["added_by_net"] == {"SW": 1}, rt
    assert rt["vias"]["added_by_net"] == {"VCC": 1}, rt
    # C1 焊盘网络 VCC/GND + TXD/SW 走线 + VCC 过孔 → 都进 affected_nets
    assert {"VCC", "GND", "TXD", "SW"} <= set(d["affected_nets"]), d["affected_nets"]
    assert "TXD" in d["affected_by"]["routing"] and "SW" in d["affected_by"]["routing"], d["affected_by"]
    assert d["summary"]["components_moved"] == 1, d["summary"]
    assert d["changes"]["texts"]["moved"][0]["id"] == "s1", d["changes"]["texts"]
    # 未改动时无差异
    d0 = inc.diff_states(before, inc.canonical_state(_state_data(), BOX))
    assert d0["changed"] is False and d0["affected_nets"] == [], d0["summary"]
    print("  [OK] canonical_state / diff_states 差异与受影响网络")


def test_snapshot_autobackup_and_rollback():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        key = "pcb:test-uuid"
        fake = FakePcb()
        base = inc.save_snapshot(root, key, fake, "sid", kind="baseline", label="接手基线")
        assert base["id"] == "s0001" and base["role"] == "baseline", base
        assert inc.state_file(root, key).exists()

        # 第一次改动：挪 C1、改走线、挪文字
        fake.move_components("sid", [{"designator": "C1", "x": 550, "y": 120}], post_text=False)
        fake.data["lines"] = [l for l in fake.data["lines"] if l["net"] != "TXD"]
        fake.data["lines"].append(_line("SW", (300, 300), (350, 300)))
        fake.data["silk"][0]["x"] += 15
        snap1 = inc.auto_snapshot(root, key, fake, "sid", reason="before op2")
        assert snap1["id"] == "s0002" and snap1["role"] == "history" and not snap1["skipped"], snap1
        # 没变化时不重复留底
        again = inc.auto_snapshot(root, key, fake, "sid", reason="noop")
        assert again["skipped"] is True and again["id"] == "s0002", again

        diff = inc.diff_against(root, key, fake, "sid")
        assert diff["changed"] is True and diff["unchanged"] is False, diff["summary"]
        assert diff["summary"]["components_moved"] == 1, diff["summary"]
        assert "TXD" in diff["affected_nets"] and "SW" in diff["affected_nets"], diff["affected_nets"]

        # 第二次改动：再挪 C1
        fake.move_components("sid", [{"designator": "C1", "x": 600, "y": 120}], post_text=False)
        dry = inc.revert(root, key, fake, "sid", to="last", dry_run=True)
        assert dry["dry_run"] is True and dry["reverted"] is False and dry["plan"]["components_moved"] == 1, dry
        assert any(c["designator"] == "C1" and c["x"] == 600 for c in fake.data["components"])

        res = inc.revert(root, key, fake, "sid", to="last")
        assert res["reverted"] is True and res["fully_restored"] is True, res
        c1 = next(c for c in fake.data["components"] if c["designator"] == "C1")
        assert (c1["x"], c1["y"]) == (550, 120), c1
        assert {l["net"] for l in fake.data["lines"]} == {"VCC", "SW"}, fake.data["lines"]
        assert fake.data["silk"][0]["x"] == 435, fake.data["silk"][0]
        state = inc.list_snapshots(root, key)
        assert state["baseline"]["id"] == "s0001" and state["history"] == [], state

        # 再改一次后回基线，历史清空
        fake.move_components("sid", [{"designator": "U1", "x": 520, "y": 260}], post_text=False)
        inc.auto_snapshot(root, key, fake, "sid", reason="before op3")
        fake.data["vias"].append({"id": "vx", "net": "GND", "x": 700, "y": 350, "dia": 24, "hole": 12})
        res2 = inc.revert(root, key, fake, "sid", to="baseline")
        assert res2["reverted"] is True and res2["fully_restored"] is True, res2
        u1 = next(c for c in fake.data["components"] if c["designator"] == "U1")
        assert (u1["x"], u1["y"]) == (500, 250), u1
        assert len(fake.data["vias"]) == 1 and len(fake.data["lines"]) == 2, fake.data
        assert fake.data["silk"][0]["x"] == 420, fake.data["silk"][0]
        assert inc.list_snapshots(root, key)["history"] == []
        print("  [OK] 快照/自动留底/差异/逐步与基线回滚")


def test_rollback_reports_unrestorable():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        key = "pcb:test-uuid"
        fake = FakePcb()
        inc.save_snapshot(root, key, fake, "sid", kind="baseline")
        # 模拟用户删掉 J1（回滚时无法重建）并改了铺铜
        fake.data["components"] = [c for c in fake.data["components"] if c["designator"] != "J1"]
        fake.data["pours"] = []
        res = inc.revert(root, key, fake, "sid", to="baseline")
        assert res["reverted"] is True and res["fully_restored"] is False, res
        rem = res["remaining_changes"]
        assert rem["components_removed"] == 1 and rem["pours_removed"] == 1, rem
        assert any("J1" in w for w in res["warnings"]), res["warnings"]
        assert any("pours_removed" in w for w in res["warnings"]), res["warnings"]
        print("  [OK] 回滚报告无法自动还原项（增删器件/铺铜）")


# ---------------------------------------------------------------- eda 工具接线

def _fake_act():
    return {"ok": True, "value": {"pcb": "PCB1", "uuid": "u-test"}}


def test_tools_incremental_wiring():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = SimpleNamespace(vault_dir=str(root))
        fake = FakePcb()
        orig = (ed._ensure_pcb_active, ed._pcb_router)
        ed._ensure_pcb_active = lambda r, sid: _fake_act()
        ed._pcb_router = lambda r: fake
        try:
            r = ed.execute("pcb_baseline", {"session_id": "S1", "action": "save", "label": "接手"},
                           ctx)
            assert r["ok"] and r["id"] == "s0001" and r["role"] == "baseline", r
            r = ed.execute("pcb_diff", {"session_id": "S1"}, ctx)
            assert r["ok"] and r["unchanged"] is True, r
            # 改板后 diff
            fake.move_components("S1", [{"designator": "C1", "x": 560, "y": 100}], post_text=False)
            fake.data["lines"].append(_line("SW", (300, 300), (350, 300)))
            r = ed.execute("pcb_diff", {"session_id": "S1"}, ctx)
            assert r["ok"] and r["changed"] is True, r
            assert r["summary"]["components_moved"] == 1, r["summary"]
            assert "SW" in r["affected_nets"] and "VCC" in r["affected_nets"], r["affected_nets"]
            # dry run 不改板
            r = ed.execute("pcb_rollback", {"session_id": "S1", "to": "baseline",
                                            "dry_run": True}, ctx)
            assert r["ok"] and r["dry_run"] is True and r["reverted"] is False, r
            assert any(c["designator"] == "C1" and c["x"] == 560 for c in fake.data["components"])
            # 真正回滚
            r = ed.execute("pcb_rollback", {"session_id": "S1", "to": "baseline"}, ctx)
            assert r["ok"] and r["reverted"] is True and r["fully_restored"] is True, r
            c1 = next(c for c in fake.data["components"] if c["designator"] == "C1")
            assert (c1["x"], c1["y"]) == (500, 100), c1
            assert all(l["net"] != "SW" for l in fake.data["lines"]), fake.data["lines"]
            # list
            r = ed.execute("pcb_baseline", {"session_id": "S1", "action": "list"}, ctx)
            assert r["ok"] and r["baseline"]["id"] == "s0001" and r["history"] == [], r
            # 缺少 session_id
            r = ed.execute("pcb_diff", {}, ctx)
            assert not r["ok"] and "缺少" in r["error"], r
        finally:
            ed._ensure_pcb_active, ed._pcb_router = orig
    print("  [OK] pcb_baseline / pcb_diff / pcb_rollback 工具接线")


def test_tools_autobackup_on_pcb_move():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = SimpleNamespace(vault_dir=str(root))
        fake = FakePcb()
        orig = (ed._ensure_pcb_active, ed._pcb_router)
        ed._ensure_pcb_active = lambda r, sid: _fake_act()
        ed._pcb_router = lambda r: fake
        try:
            r1 = ed.execute("pcb_move", {"session_id": "S1",
                                         "moves": [{"designator": "C1", "x": 550}]}, ctx)
            assert r1["ok"], r1
            assert r1["backup"]["role"] == "baseline" and r1["backup"]["id"] == "s0001", r1
            r2 = ed.execute("pcb_move", {"session_id": "S1",
                                         "moves": [{"designator": "C1", "x": 570}]}, ctx)
            assert r2["ok"], r2
            assert r2["backup"]["role"] == "history" and r2["backup"]["id"] == "s0002", r2
            d = ed.execute("pcb_diff", {"session_id": "S1", "against": "last"}, ctx)
            assert d["ok"] and d["summary"]["components_moved"] == 1, d
            assert d["changes"]["components"]["moved"][0]["dx"] == 20, d["changes"]
            rb = ed.execute("pcb_rollback", {"session_id": "S1", "to": "last"}, ctx)
            assert rb["ok"] and rb["reverted"] is True and rb["fully_restored"] is True, rb
            c1 = next(c for c in fake.data["components"] if c["designator"] == "C1")
            assert c1["x"] == 550, c1
        finally:
            ed._ensure_pcb_active, ed._pcb_router = orig
    print("  [OK] 写操作前自动留底（首次基线 / 之后历史），可逐步回滚")


def test_pcb_route_and_clear_tool_passthrough():
    seen = {}

    class FakeRouter:
        def route_board(self, sid, **opts):
            seen["route"] = (sid, opts)
            return {"nets": 1, "segments": 1}

        def clear_routing(self, sid, **opts):
            seen["clear"] = (sid, opts)
            return {"cleared": True, "lines_removed": 1, "vias_removed": 0}

    orig = (ed._ensure_pcb_active, ed._pcb_router, ed._pcb_autobackup)
    ed._ensure_pcb_active = lambda r, sid: _fake_act()
    ed._pcb_router = lambda r: FakeRouter()
    ed._pcb_autobackup = lambda root, pcb, act, sid, reason: seen.setdefault("backup", reason) and {
        "id": "s0001", "role": "baseline"}
    try:
        r = ed.execute("pcb_route", {"session_id": "S1", "nets": ["NET_A"],
                                     "ripup_nets": ["NET_A"], "keep_existing": True,
                                     "finish": False}, SimpleNamespace(vault_dir="."))
        assert r["ok"] and r["backup"]["id"] == "s0001", r
        assert seen["backup"] == "pcb_route", seen
        assert seen["route"] == ("S1", {"nets": ["NET_A"], "ripup_nets": ["NET_A"],
                                        "keep_existing": True, "finish": False}), seen["route"]
        r = ed.execute("pcb_clear_routing", {"session_id": "S1", "nets": ["NET_A"]},
                       SimpleNamespace(vault_dir="."))
        assert r["ok"], r
        assert seen["clear"] == ("S1", {"nets": ["NET_A"]}), seen["clear"]
    finally:
        ed._ensure_pcb_active, ed._pcb_router, ed._pcb_autobackup = orig
    print("  [OK] pcb_route / pcb_clear_routing 增量参数透传与自动留底")


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
