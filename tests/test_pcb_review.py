#!/usr/bin/env python3
"""test_pcb_review.py — 布局度量与三阶段检查测试

用合成数据，不连 EDA：验证 layout_metrics / _empty_space / review_board。
"""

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
    return [{"number": n, "net": net, "x": x, "y": y} for n, net, x, y in items]


DATA = {
    "components": [
        _comp("U1", 500, 250, 200, 200, _comp_pads([
            ("1", "VCC", 500, 150), ("2", "GND", 500, 350), ("3", "TXD", 400, 250)])),
        _comp("C1", 500, 100, 60, 60, _comp_pads([
            ("1", "VCC", 500, 130), ("2", "GND", 500, 70)])),
        _comp("J1", 100, 120, 200, 100, _comp_pads([("1", "TXD", 100, 100)])),
        _comp("J2", 900, 120, 200, 100, _comp_pads([("1", "GND", 900, 100)])),
    ],
    "lines": [], "vias": [], "pours": [], "layers": [],
}


def _with_stubs(fn):
    orig_snap, orig_box, orig_invoke, orig_recall = (
        pcb.snapshot, pcb.board_box, pcb._invoke, pcb.recall_expert_notes)
    pcb.snapshot = lambda sid: DATA
    pcb.board_box = lambda sid: BOX
    pcb._invoke = lambda sid, code, timeout=None: {"passed": True, "count": 0, "items": []}
    pcb.recall_expert_notes = lambda q="", top_k=6: [{"title": "T", "summary": "S", "source_path": "p.md"}]
    try:
        return fn()
    finally:
        pcb.snapshot, pcb.board_box, pcb._invoke, pcb.recall_expert_notes = (
            orig_snap, orig_box, orig_invoke, orig_recall)


def test_metrics_board_envelope_connectors():
    def run():
        return pcb.layout_metrics("sid")
    m = _with_stubs(run)
    assert m["board"]["size_mil"] == [1000.0, 500.0], m["board"]
    env = m["envelope"]
    # 器件包络：J1 左 0、J2 右 1000、C1 下 70（C1 bbox 70..130）、U1 上 350
    assert env["margins_to_board_mil"]["left"] == 0.0, env
    assert env["margins_to_board_mil"]["right"] == 0.0, env
    assert env["margins_to_board_mil"]["top"] == 150.0, env
    assert env["margins_to_board_mil"]["bottom"] == 70.0, env
    conns = {c["designator"]: c for c in m["connectors"]}
    assert set(conns) == {"J1", "J2"}, conns
    assert conns["J1"]["gap_to_next_mil"] == 600.0, conns
    assert conns["J1"]["edge_distance"] == 0.0, conns
    d = {x["cap"]: x for x in m["decoupling"]}
    assert d["C1"]["core"] == "U1" and d["C1"]["distance_mil"] == 20.0, d
    print("  [OK] 板框/包络/连接器间距/去耦距离度量")


def test_empty_rect_finds_blank_area():
    def run():
        return pcb._empty_space(BOX, DATA["components"], cell=50.0)
    e = _with_stubs(run)
    rect = e["largest_rect"]
    assert rect is not None, e
    assert rect["size_mil"][0] * rect["size_mil"][1] >= 300 * 250, rect
    assert e["empty_ratio"] > 0.6, e
    print("  [OK] 最大空矩形")


def test_review_stages():
    def run(stage):
        return pcb.review_board("sid", stage=stage, query="排针")
    before = _with_stubs(lambda: run("before"))
    assert before["stage"] == "before" and "drc" not in before, before.keys()
    assert "metrics" in before and "audit" in before and "knowledge" in before
    after = _with_stubs(lambda: run("after"))
    assert "drc" in after and after["drc"]["passed"] is True, after
    print("  [OK] 三阶段检查材料")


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
