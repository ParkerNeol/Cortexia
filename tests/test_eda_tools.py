#!/usr/bin/env python3
"""test_eda_tools.py — eda 插件高层工具（Cortexia EDA Bridge 封装）接线测试

只验证参数透传、API 名与 external 调用串，不连接真实 EDA。
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "eda_tools_test", str(VAULT_DIR / "plugins" / "eda" / "tools.py"))
ed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ed)

CTX = SimpleNamespace(vault_dir=str(VAULT_DIR))


def _run(tool, args, fake_result=None):
    calls = []
    orig_p = ed._prefer_visible
    orig_i = ed._invoke_code
    ed._prefer_visible = lambda root, a: ("SID", None)
    ed._invoke_code = lambda root, sid, code, invoke_args=None, timeout_ms=60000: (
        calls.append((sid, code, invoke_args, timeout_ms))
        or (fake_result or {"ok": True, "value": {}})
    )
    try:
        result = ed.execute(tool, args, CTX)
    finally:
        ed._prefer_visible = orig_p
        ed._invoke_code = orig_i
    return result, calls


def test_place_components_wiring():
    r, calls = _run("sch_place_components", {"parts": [{"designator": "U1", "x": 1, "y": 2}]})
    assert r["ok"] and calls, r
    sid, code, payload, timeout = calls[0]
    assert "external.cortexia.placeComponents" in code, code
    assert payload["parts"][0]["designator"] == "U1", payload
    print("  [OK] sch_place_components 透传")


def test_net_labels_and_wires_wiring():
    r, calls = _run("sch_add_net_labels", {"labels": [{"net": "VIN", "x": 1, "y": 2}]})
    assert "external.cortexia.addNetLabels" in calls[0][1]
    assert calls[0][2]["labels"][0]["net"] == "VIN"
    r, calls = _run("sch_add_wires", {"wires": [{"line": [[1, 2], [1, 5]], "net": "VIN"}]})
    assert "external.cortexia.addWires" in calls[0][1]
    assert calls[0][2]["wires"][0]["net"] == "VIN"
    r, calls = _run("sch_connect_pins", {"connections": [
        {"from": {"designator": "U1", "pin": "2"}, "to": {"designator": "R1", "pin": "1"}, "net": "VIN"}]})
    assert "external.cortexia.connectPins" in calls[0][1]
    assert calls[0][2]["connections"][0]["net"] == "VIN"
    print("  [OK] 标签/导线/连线透传")


def test_edit_tools_wiring():
    cases = [
        ("sch_update_components", "updates", "updateComponents",
         [{"designator": "R1", "properties": {"Value": "10k"}}]),
        ("sch_replace_components", "replacements", "replaceComponents",
         [{"designator": "R1", "lcsc": "C25804"}]),
        ("sch_remove_primitives", "items", "removePrimitives",
         [{"kind": "netLabel", "primitiveId": "abc"}]),
        ("sch_add_texts", "texts", "addTexts",
         [{"text": "电源区", "x": 100, "y": 200}]),
        ("sch_remove_pin_wires", "items", "removePinWires",
         [{"designator": "U1", "pin": "3"}]),
    ]
    for tool, key, api, items in cases:
        r, calls = _run(tool, {key: items})
        assert r["ok"] and calls, (tool, r)
        sid, code, payload, timeout = calls[0]
        assert f"external.cortexia.{api}" in code, (tool, code)
        assert payload[key] == items, (tool, payload)
        assert timeout >= 60000, (tool, timeout)
    print("  [OK] 修改/替换/删除/文本/拆线透传")


def test_empty_list_rejected():
    for tool, key in (("sch_place_components", "parts"),
                      ("sch_add_net_labels", "labels"),
                      ("sch_add_wires", "wires"),
                      ("sch_connect_pins", "connections"),
                      ("sch_update_components", "updates"),
                      ("sch_replace_components", "replacements"),
                      ("sch_remove_primitives", "items"),
                      ("sch_add_texts", "texts"),
                      ("sch_remove_pin_wires", "items")):
        r, calls = _run(tool, {key: []})
        assert not r["ok"] and "缺少" in r["error"], (tool, r)
    print("  [OK] 空列表被拒绝")


def test_unregistered_extension_hint():
    r, _ = _run("sch_place_components", {"parts": [{"x": 1, "y": 2}]},
                fake_result={"ok": False, "error": "[external] 接口 cortexia.placeComponents 未注册"})
    assert r["ok"] is False and "hint" in r and "扩展管理器" in r["hint"], r
    print("  [OK] 扩展未加载时给导入提示")


def test_ext_call_wiring():
    r, calls = _run("eda_ext_call", {"namespace": "cortexia", "api": "ping", "args": {"a": 1}})
    sid, code, payload, _ = calls[0]
    assert "external[a.namespace][a.api]" in code, code
    assert payload == {"namespace": "cortexia", "api": "ping", "args": {"a": 1}}, payload
    r, calls = _run("eda_ext_call", {"namespace": "cortexia"})
    assert not r["ok"] and "缺少" in r["error"], r
    print("  [OK] eda_ext_call 透传")


def test_pcb_tools_wiring():
    cases = [
        ("pcb_state", {}, "pcbState"),
        ("pcb_add_components", {"components": [{"lcsc": "C25804", "x": 100, "y": 100}]}, "pcbAddComponents"),
        ("pcb_add_tracks", {"tracks": [{"points": [[0, 0], [100, 0]], "layer": "top"}]}, "pcbAddTracks"),
        ("pcb_add_vias", {"vias": [{"x": 50, "y": 50}]}, "pcbAddVias"),
        ("pcb_set_outline", {"rect": {"x": 0, "y": 0, "w": 1000, "h": 700}}, "pcbSetBoardOutline"),
        ("pcb_set_copper_layers", {"count": 4}, "pcbSetCopperLayers"),
        ("pcb_export", {"dir": "D:/out/board"}, "pcbExport"),
        ("pcb_sync_schematic", {}, "pcbSyncSchematic"),
    ]
    for tool, args, api in cases:
        r, calls = _run(tool, args)
        assert r["ok"] and calls, (tool, r)
        sid, code, payload, timeout = calls[0]
        assert f"external.cortexia.{api}" in code, (tool, code)
        for k, v in args.items():
            assert payload[k] == v, (tool, k, payload)
        assert "session_id" not in payload and "timeout_ms" not in payload, (tool, payload)
    print("  [OK] PCB 工具透传")


def test_pcb_tools_required_args():
    for tool, args in (
        ("pcb_add_components", {"components": []}),
        ("pcb_add_tracks", {}),
        ("pcb_add_vias", {"vias": []}),
        ("pcb_set_outline", {}),
        ("pcb_set_copper_layers", {}),
        ("pcb_export", {}),
    ):
        r, calls = _run(tool, args)
        assert not r["ok"] and "缺少" in r["error"], (tool, r)
        assert not calls, (tool, calls)
    print("  [OK] PCB 必填参数校验")


def test_pcb_check_drc_wiring():
    import types
    orig_p = ed._prefer_visible
    orig_act = ed._ensure_pcb_active
    orig_router = ed._pcb_router
    calls = []
    ed._prefer_visible = lambda root, a: ("SID", None)
    ed._ensure_pcb_active = lambda root, sid: {"ok": True}
    ed._pcb_router = lambda root: types.SimpleNamespace(
        _drc_summary=lambda sid, limit=30: (calls.append((sid, limit))
                                           or {"ok": True, "passed": True, "limit": limit}))
    try:
        r = ed.execute("pcb_check_drc", {"limit": 12}, CTX)
    finally:
        ed._prefer_visible = orig_p
        ed._ensure_pcb_active = orig_act
        ed._pcb_router = orig_router
    assert r["ok"] and calls == [("SID", 12)], (r, calls)
    print("  [OK] pcb_check_drc 走 router DRC 摘要")


def _run_with_sch(tool, args, fn_name):
    import cortexia_sch_layout as sch_layout
    orig_p = ed._prefer_visible
    orig_fn = getattr(sch_layout, fn_name)
    calls = []
    def fake(sid, *a, **kw):
        calls.append((sid, a, kw))
        return {"ok": True, "echo": tool}
    ed._prefer_visible = lambda root, a: ("SID", None)
    setattr(sch_layout, fn_name, fake)
    try:
        r = ed.execute(tool, args, CTX)
    finally:
        ed._prefer_visible = orig_p
        setattr(sch_layout, fn_name, orig_fn)
    return r, calls


def test_sch_new_tools_wiring():
    r, calls = _run_with_sch("sch_layout", {"wire_first": False, "auto_nc": False}, "layout_schematic")
    assert r["ok"] and calls, r
    _sid, _a, kw = calls[0]
    assert kw.get("wire_first") is False and kw.get("auto_nc") is False, kw
    r, calls = _run_with_sch("sch_route_nets", {"apply": False, "verify": False}, "route_nets")
    assert r["ok"] and calls, r
    _sid, _a, kw = calls[0]
    assert kw.get("apply") is False and kw.get("verify") is False, kw
    r, calls = _run_with_sch("sch_no_connect",
                             {"items": [{"designator": "U1", "pin": "3"}]}, "set_no_connect")
    assert r["ok"] and calls, r
    assert calls[0][1][0][0]["pin"] == "3", calls
    r, calls = _run_with_sch("sch_add_net_flags",
                             {"flags": [{"net": "GND", "x": 1, "y": 2}]}, "add_net_flags")
    assert r["ok"] and calls, r
    assert calls[0][1][0][0]["net"] == "GND", calls
    for tool in ("sch_no_connect", "sch_add_net_flags"):
        r, calls = _run(tool, {"items": []} if tool == "sch_no_connect" else {"flags": []})
        assert not r["ok"] and "缺少" in r["error"] and not calls, (tool, r)
    print("  [OK] 布局/重布线/非连接/网络符号工具接线")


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