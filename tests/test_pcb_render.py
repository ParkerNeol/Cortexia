#!/usr/bin/env python3
"""test_pcb_render.py — PCB 板图渲染测试

用合成数据，不连 EDA：验证 render_board 能产出 PNG、失败项带编号和类别、
丝印压焊盘 / 丝印出板 / DRC 条目都被标出来，干净板子显示"没有失败项"。
"""

import copy
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_pcb_router as pcb  # noqa: E402
import cortexia_pcb_render as pcb_render  # noqa: E402

BOX = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}


def _comp(d, x, y, w, h, pads):
    return {
        "designator": d, "x": x, "y": y, "rotation": 0, "layer": 1,
        "bbox": {"minX": x - w / 2, "minY": y - h / 2, "maxX": x + w / 2, "maxY": y + h / 2},
        "pads": pads,
    }


def _pad(n, net, x, y, layer=1, w=20, h=20):
    return {"number": n, "net": net, "x": x, "y": y, "layer": layer,
            "bb": {"minX": x - w / 2, "minY": y - h / 2, "maxX": x + w / 2, "maxY": y + h / 2}}


def _base_data():
    return {
        "components": [
            _comp("U1", 500, 250, 120, 120, [_pad("1", "VCC", 500, 200), _pad("2", "GND", 500, 300)]),
            _comp("C1", 200, 200, 60, 60, [_pad("1", "VCC", 200, 200)]),
        ],
        "lines": [{"id": "l1", "net": "VCC", "layer": 1, "a": [200, 200], "b": [500, 200], "w": 8}],
        "vias": [{"id": "v1", "net": "GND", "x": 700, "y": 300}],
        "pours": [{"id": "p1", "net": "GND", "layer": 1, "bbox": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500},
                   "outline": {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}}],
        "regions": [],
        "silk": [
            {"id": "s1", "kind": "text", "layer": 3, "text": "U1",
             "bbox": {"minX": 420, "minY": 360, "maxX": 460, "maxY": 375}},
        ],
        "layers": [],
    }


def _with_stubs(fn, data=None, box=BOX, drc=None):
    orig = (pcb.snapshot, pcb.board_box, pcb._drc_summary)
    pcb.snapshot = lambda sid: copy.deepcopy(data if data is not None else _base_data())
    pcb.board_box = lambda sid: box
    pcb._drc_summary = lambda sid, limit=30: drc or {"passed": True, "count": 0, "items": []}
    try:
        return fn()
    finally:
        pcb.snapshot, pcb.board_box, pcb._drc_summary = orig


def _tmp_png():
    return str(Path(tempfile.mkdtemp(prefix="pcb_render_")) / "board.png")


def test_clean_board_renders_png_without_problems():
    out = _tmp_png()
    res = _with_stubs(lambda: pcb_render.render_board("sid", out))
    assert res["image"] == str(Path(out).resolve()), res["image"]
    assert res["image_paths"] == [res["image"]]
    assert Path(out).is_file() and Path(out).stat().st_size > 1000
    assert res["problems"] == [], res["problems"]
    assert res["size"][0] <= pcb_render.MAX_TOTAL_W, res["size"]
    print("  [OK] 干净板子渲染出 PNG 且没有失败项")


def test_render_marks_silk_on_pad_and_drc():
    data = _base_data()
    # 丝印框压住 C1 的焊盘（200,200 ±10）
    data["silk"].append({"id": "a1", "kind": "attr", "layer": 3, "text": "C1", "key": "Designator",
                         "bbox": {"minX": 180, "minY": 180, "maxX": 220, "maxY": 220}})
    drc = {"passed": False, "count": 2, "items": [
        {"message": "Via (GND): e9 is disconnected", "pos_mil": {"x": 700, "y": 300}},
        {"message": "no position item", "pos_mil": None},
    ]}
    out = _tmp_png()
    res = _with_stubs(lambda: pcb_render.render_board("sid", out), data=data, drc=drc)
    kinds = [p["kind"] for p in res["problems"]]
    assert "silk_on_pad" in kinds, kinds
    assert kinds.count("drc") == 1, kinds  # 无 pos_mil 的条目画不出来，不进编号列表
    silk = next(p for p in res["problems"] if p["kind"] == "silk_on_pad")
    assert "C1" in silk["text"] and "C1.1" in silk["text"], silk["text"]
    assert res["drc_count"] == 2
    assert res["audit_passed"] < res["audit_total"]
    nums = [p["n"] for p in res["problems"]]
    assert nums == list(range(1, len(nums) + 1)), nums
    print("  [OK] 丝印压焊盘与 DRC 条目带编号标出")


def test_render_marks_silk_outside_board():
    data = _base_data()
    data["silk"].append({"id": "t1", "kind": "text", "layer": 3, "text": "OUT",
                         "bbox": {"minX": 990, "minY": 480, "maxX": 1040, "maxY": 500}})
    out = _tmp_png()
    res = _with_stubs(lambda: pcb_render.render_board("sid", out), data=data)
    assert any(p["kind"] == "silk_outside_board" for p in res["problems"]), res["problems"]
    print("  [OK] 丝印超出板框被标出")


def test_explicit_scale_and_default_path():
    out = _tmp_png()
    res = _with_stubs(lambda: pcb_render.render_board("sid", out, scale=0.5))
    assert res["scale"] == 0.5
    # 默认路径落在 workspace/.spill/<session>/board_check.png
    default = pcb_render._default_out_path("web_test_123")
    assert default.name == "board_check.png" and "web_test_123" in str(default)
    print("  [OK] 显式缩放与默认输出路径")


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
