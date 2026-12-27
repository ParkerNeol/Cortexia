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
        ("pcb_set_copper_layers", {"count": 4, "confirm": True}, "pcbSetCopperLayers"),
        ("pcb_sync_schematic", {}, "pcbSyncSchematic"),
    ]
    for tool, args, api in cases:
        r, calls = _run(tool, args)
        assert r["ok"] and calls, (tool, r)
        sid, code, payload, timeout = calls[0]
        assert f"external.cortexia.{api}" in code, (tool, code)
        for k, v in args.items():
            if k == "confirm":  # confirm 只是守卫开关，不转发给扩展
                continue
            assert payload[k] == v, (tool, k, payload)
        assert "session_id" not in payload and "timeout_ms" not in payload, (tool, payload)
    # pcb_check_drc 不走扩展，走 router._drc_summary
    seen = {}
    orig_router = ed._pcb_router
    ed._pcb_router = lambda root: SimpleNamespace(
        _drc_summary=lambda sid, limit=30: seen.setdefault(
            "limit", limit) and {"passed": True, "count": 0, "items": []})
    try:
        r, calls = _run("pcb_check_drc", {"limit": 5})
        assert r["ok"] and r["passed"] is True, r
        assert seen.get("limit") == 5, seen
    finally:
        ed._pcb_router = orig_router
    print("  [OK] PCB 工具透传")


def test_pcb_tools_required_args():
    for tool, args in (
        ("pcb_add_components", {"components": []}),
        ("pcb_add_tracks", {}),
        ("pcb_add_vias", {"vias": []}),
        ("pcb_set_outline", {}),
        ("pcb_export", {}),
    ):
        r, calls = _run(tool, args)
        assert not r["ok"] and "缺少" in r["error"], (tool, r)
        assert not calls, (tool, calls)
    # 改铜层数需要显式 confirm=true（会触发盲埋孔规则检查）
    r, calls = _run("pcb_set_copper_layers", {})
    assert not r["ok"] and "confirm" in r["error"] and not calls, r
    print("  [OK] PCB 必填参数校验")


def test_new_pcb_text_and_mech_tools_wiring():
    cases = [
        ("pcb_add_texts", {"texts": [{"text": "3V3", "x": 10, "y": 20}]}, "add_texts",
         "pcb_add_texts"),
        ("pcb_label_pins", {"apply": False}, "label_connector_pins", "pcb_label_pins"),
        ("pcb_place_designators", {"apply": True}, "place_designators", "pcb_place_designators"),
        ("pcb_add_cutout", {"rect": {"x": 0, "y": 0, "w": 50, "h": 20}}, "add_cutout",
         "pcb_add_cutout"),
        ("pcb_add_holes", {"holes": [{"x": 30, "y": 30, "hole_diameter": 126}]}, "add_holes",
         "pcb_add_holes"),
    ]
    calls = []
    orig_router, orig_act = ed._pcb_router, ed._ensure_pcb_active
    seen = {}

    def fake_router(root):
        def mk(name):
            def fn(sid, *a, **k):
                calls.append((name, sid, a, k))
                return {"ok": True}
            return fn
        return SimpleNamespace(**{name: mk(name) for name in
                                  ("add_texts", "label_connector_pins",
                                   "place_designators", "add_cutout", "add_holes")})

    ed._pcb_router = fake_router
    ed._ensure_pcb_active = lambda root, sid: {"ok": True}
    try:
        for tool, args, fn_name, _ in cases:
            args = dict(args, session_id="SID")
            r = ed.execute(tool, args, CTX)
            assert r["ok"], (tool, r)
            assert calls[-1][0] == fn_name and calls[-1][1] == "SID", (tool, calls[-1])
        # 空列表/缺参数的校验
        for tool, args in (("pcb_add_texts", {"session_id": "SID", "texts": []}),
                           ("pcb_add_holes", {"session_id": "SID", "holes": []}),
                           ("pcb_add_cutout", {"session_id": "SID"}),
                           ("pcb_add_texts", {"texts": [{"text": "x"}]})):
            r = ed.execute(tool, args, CTX)
            assert not r["ok"] and "缺少" in r["error"], (tool, r)
    finally:
        ed._pcb_router = orig_router
        ed._ensure_pcb_active = orig_act
    print("  [OK] 新增 PCB 文字/脚位/位号/挖槽/安装孔工具接线")


def test_pcb_clear_routing_wiring():
    import cortexia_pcb_router as pcb
    seen = []
    orig_active = ed._ensure_pcb_active
    orig_clear = pcb.clear_routing
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": True}
    pcb.clear_routing = lambda sid: seen.append(sid) or {
        "cleared": True, "lines_removed": 3, "vias_removed": 1}
    try:
        r = ed.execute("pcb_clear_routing", {"session_id": "S1"}, CTX)
    finally:
        ed._ensure_pcb_active = orig_active
        pcb.clear_routing = orig_clear
    assert r["ok"] and r.get("cleared") is True and r.get("lines_removed") == 3, r
    assert seen == ["S1"], seen
    r2 = ed.execute("pcb_clear_routing", {}, CTX)
    assert not r2["ok"] and "缺少" in r2["error"], r2
    print("  [OK] pcb_clear_routing 分发与必填参数")


def test_pcb_check_drc_uses_filled_summary():
    import cortexia_pcb_router as pcb
    seen = []
    orig_active = ed._ensure_pcb_active
    orig_prefer = ed._prefer_visible
    orig_drc = pcb._drc_summary
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": True}
    ed._prefer_visible = lambda root, a: ("S1", None) if a.get("session_id") else ("", "缺少 session_id")
    pcb._drc_summary = lambda sid, limit=30: seen.append((sid, limit)) or {
        "passed": False, "count": 1,
        "items": [{"message": "SMD Pad (GND): C2_2 is disconnected from other objects of the same network",
                   "pos_mil": {"x": 700, "y": 759}}]}
    try:
        r = ed.execute("pcb_check_drc", {"session_id": "S1", "limit": 50}, CTX)
        bad = ed.execute("pcb_check_drc", {}, CTX)
    finally:
        ed._ensure_pcb_active = orig_active
        ed._prefer_visible = orig_prefer
        pcb._drc_summary = orig_drc
    assert r["ok"] and r["passed"] is False and r["count"] == 1, r
    assert "C2_2" in r["items"][0]["message"] and r["items"][0]["pos_mil"] == {"x": 700, "y": 759}, r
    assert seen == [("S1", 50)], seen
    assert not bad["ok"] and "缺少" in bad["error"], bad
    print("  [OK] pcb_check_drc 走 router 的已填模板 DRC 摘要")


def test_pcb_move_text_and_visualize_wiring():
    import cortexia_pcb_router as pcb
    seen = []
    orig_active = ed._ensure_pcb_active
    orig_move = pcb.move_text
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": True}
    pcb.move_text = lambda sid, items: seen.append((sid, items)) or {
        "moved": [{"target": "C1", "ok": True, "id": "a1"}], "failed": [], "count": 1}
    try:
        r = ed.execute("pcb_move_text", {"session_id": "S1", "items": [{"designator": "C1", "cx": 400, "cy": 600}]}, CTX)
        empty = ed.execute("pcb_move_text", {"session_id": "S1", "items": []}, CTX)
        nosid = ed.execute("pcb_move_text", {"items": [{"designator": "C1"}]}, CTX)
    finally:
        ed._ensure_pcb_active = orig_active
        pcb.move_text = orig_move
    assert r["ok"] and r["count"] == 1 and r["moved"][0]["id"] == "a1", r
    assert seen == [("S1", [{"designator": "C1", "cx": 400, "cy": 600}])], seen
    assert not empty["ok"] and "缺少" in empty["error"], empty
    assert not nosid["ok"] and "缺少" in nosid["error"], nosid

    import cortexia_pcb_render as pcb_render
    orig_render = pcb_render.render_board
    orig_active = ed._ensure_pcb_active
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": True}
    pcb_render.render_board = lambda sid, out_path=None, scale=None: {
        "image": "C:/tmp/board_check.png", "image_paths": ["C:/tmp/board_check.png"],
        "problems": [], "audit_passed": 8, "audit_total": 8, "drc_count": 0}
    try:
        v = ed.execute("pcb_visualize", {"session_id": "S1"}, CTX)
        v_no = ed.execute("pcb_visualize", {}, CTX)
    finally:
        pcb_render.render_board = orig_render
        ed._ensure_pcb_active = orig_active
    assert v["ok"] and v["image_paths"] == ["C:/tmp/board_check.png"], v
    assert not v_no["ok"] and "缺少" in v_no["error"], v_no
    print("  [OK] pcb_move_text / pcb_visualize 分发与必填参数")


def test_pcb_recreate_wiring():
    seen = {}

    def fake_invoke(root, sid, code, invoke_args=None, timeout_ms=60000):
        seen["code"] = code
        seen["args"] = invoke_args
        seen["timeout"] = timeout_ms
        return {"ok": True, "value": {
            "board": "Board2",
            "pcb": {"uuid": "p1", "name": "PCB1", "parentBoardName": "Board2"},
            "deleted_pcb": {"uuid": "old", "name": "PCB1"},
            "renamed": True,
        }}

    orig_p = ed._prefer_visible
    orig_i = ed._invoke_code
    ed._prefer_visible = lambda root, a: ("SID", None)
    ed._invoke_code = fake_invoke
    try:
        r = ed.execute("pcb_recreate", {"board": "Board2", "delete_existing": False}, CTX)
    finally:
        ed._prefer_visible = orig_p
        ed._invoke_code = orig_i
    assert r["ok"] and r["session"] == "SID" and r["board"] == "Board2", r
    assert r["pcb"]["parentBoardName"] == "Board2", r
    assert seen["args"] == {"board": "Board2", "delete_existing": False}, seen["args"]
    assert seen["timeout"] == 120000, seen["timeout"]
    assert "createPcb()" in seen["code"] and "createBoard(schUuid, pcbUuid)" in seen["code"]
    assert "waitForReady" in seen["code"] and "modifyBoardName" in seen["code"]
    print("  [OK] pcb_recreate 封装调用与参数透传")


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


def test_eda_run_abort_and_code_file():
    import threading
    import time
    import cortexia_abort as ab
    orig_exe = ed._exe
    ab.reset()
    ab.clear_task("q-run")
    ed._exe = lambda root: sys.executable
    try:
        # --code-file - 改为临时文件，内容原样送达
        code = ('import sys, json; '
                'print(json.dumps({"ok": True, "value": len(open(sys.argv[2], encoding="utf-8").read())}))')
        res = ed._run(VAULT_DIR, ["-c", code, "--code-file", "-"], timeout_ms=10000,
                      stdin_text="// hello\n")
        assert res.get("ok") and res.get("value") == len("// hello\n"), res

        # 等待子进程期间按 task_id 中止：抛 Aborted
        def _later():
            time.sleep(0.15)
            ab.abort_task("q-run", source="任务取消")
        th = threading.Thread(target=_later, daemon=True)
        th.start()
        raised = None
        try:
            with ed._task_scope("q-run"):
                ed._run(VAULT_DIR, ["-c", "import time; time.sleep(10)"], timeout_ms=20000)
        except ab.Aborted as exc:
            raised = exc
        th.join(timeout=2)
        assert raised is not None and "任务取消" in str(raised), raised
    finally:
        ed._exe = orig_exe
        ab.clear_task("q-run")
        ab.reset()
    print("  [OK] eda CLI 调用支持 task 级中止，--code-file - 走临时文件")


def test_new_rect_and_pcb_edit_tools_wiring():
    r, calls = _run_with_sch("sch_rect_list", {"layout_frames_only": True}, "list_rectangles")
    assert r["ok"] and calls, r
    assert calls[0][2].get("layout_frames_only") is True, calls
    r, calls = _run_with_sch("sch_rect_remove",
                             {"ids": ["r1"], "remove_titles": False}, "remove_rectangles")
    assert r["ok"] and calls, r
    assert calls[0][2].get("ids") == ["r1"] and calls[0][2].get("remove_titles") is False, calls
    r, calls = _run_with_sch("sch_rect_remove", {"layout_frames_only": True}, "remove_rectangles")
    assert r["ok"] and calls, r
    r, calls = _run("sch_rect_remove", {})
    assert not r["ok"] and "缺少" in r["error"] and not calls, (r, calls)
    r, calls = _run("sch_rect_remove", {"ids": []})
    assert not r["ok"] and not calls, (r, calls)

    calls = []
    names = ("resize_pads", "remove_texts", "remove_vias")

    def fake_router(root):
        def mk(name):
            def fn(sid, *a, **k):
                calls.append((name, sid, a, k))
                return {"ok": True}
            return fn
        return SimpleNamespace(**{name: mk(name) for name in names})

    orig_router, orig_act = ed._pcb_router, ed._ensure_pcb_active
    ed._pcb_router = fake_router
    ed._ensure_pcb_active = lambda root, sid: {"ok": True}
    try:
        cases = [
            ("pcb_resize_pads", {"items": [{"designator": "J1", "width": 30}], "apply": False},
             "resize_pads", {"apply": False}),
            ("pcb_resize_pads", {"designator": "J1", "numbers": ["1"], "scale": 0.8},
             "resize_pads", {"designator": "J1", "numbers": ["1"], "scale": 0.8}),
            ("pcb_remove_texts", {"connector_power_labels": True, "apply": False},
             "remove_texts", {"connector_power_labels": True, "apply": False}),
            ("pcb_remove_texts", {"ids": ["t1"]}, "remove_texts", {"ids": ["t1"]}),
            ("pcb_remove_vias", {"on_pad": True}, "remove_vias", {"on_pad": True}),
            ("pcb_remove_vias", {"ids": ["v1"], "apply": False}, "remove_vias",
             {"ids": ["v1"], "apply": False}),
        ]
        for tool, args, fn_name, expect in cases:
            a = dict(args, session_id="SID")
            r = ed.execute(tool, a, CTX)
            assert r["ok"], (tool, r)
            assert calls[-1][0] == fn_name and calls[-1][1] == "SID", (tool, calls[-1])
            for k, v in expect.items():
                assert calls[-1][3].get(k) == v, (tool, k, calls[-1])
        for tool, args in (
            ("pcb_resize_pads", {"session_id": "SID"}),
            ("pcb_resize_pads", {"session_id": "SID", "items": []}),
            ("pcb_remove_texts", {"session_id": "SID"}),
            ("pcb_remove_vias", {"session_id": "SID"}),
            ("pcb_remove_vias", {"session_id": "SID", "ids": []}),
        ):
            r = ed.execute(tool, args, CTX)
            assert not r["ok"] and "缺少" in r["error"], (tool, r)
    finally:
        ed._pcb_router = orig_router
        ed._ensure_pcb_active = orig_act
    print("  [OK] 原理图矩形 / PCB 焊盘改尺寸 / 删文字 / 删过孔工具接线")


def _run_extra(tool, args):
    calls = []
    orig = {k: getattr(ed, k) for k in (
        "_prefer_visible", "_any_session", "_invoke_code",
        "_ensure_pcb_active", "_ensure_sch_active")}
    ed._prefer_visible = lambda root, a: ("SID", None)
    ed._any_session = lambda root, a: ("SID", None)
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": {"pcb": "PCB1"}}
    ed._ensure_sch_active = lambda root, sid: {"ok": True, "value": {"page": "P1"}}
    ed._invoke_code = lambda root, sid, code, invoke_args=None, timeout_ms=60000: (
        calls.append((sid, code, invoke_args, timeout_ms)) or {"ok": True, "value": {"ok": True}})
    try:
        return ed.execute(tool, args, CTX), calls
    finally:
        for k, v in orig.items():
            setattr(ed, k, v)


def test_pcb_export_direct_and_extended_formats():
    r, calls = _run_extra("pcb_export", {
        "dir": "D:/out/board", "formats": ["dxf", "ipc_d356a", "odbpp", "ibom"],
        "overwrite": True, "bom_type": "xlsx"})
    assert r["ok"] and calls, r
    sid, code, payload, timeout = calls[0]
    assert "external.cortexia.pcbExport" not in code
    for api in ("getDxfFile", "getIpcD356AFile", "getOpenDatabaseDoublePlusFile",
                "getInteractiveBomFile", "writeFile"):
        assert api in code, api
    assert payload["dir"] == "D:/out/board" and payload["overwrite"] is True
    assert payload["formats"] == ["dxf", "ipc_d356a", "odbpp", "ibom"]
    assert timeout >= 1000
    print("  [OK] pcb_export 直连多格式导出与覆盖写")


def test_extra_eda_tools_dispatch_all():
    samples = {
        "pcb_export": ({"dir": "D:/out", "formats": ["dxf"]}, "getDxfFile"),
        "sch_drc": ({"strict": True}, "sch_Drc.check"),
        "sch_verify_netlist": ({"netlist_type": "JLCEDA"}, "sch_Netlist.getNetlist"),
        "sch_export": ({"dir": "D:/out", "formats": ["bom", "svg"], "overwrite": True}, "sch_ManufactureData.getSvgFile"),
        "sch_update_texts": ({"items": [{"primitiveId": "t1", "content": "X"}]}, "sch_PrimitiveText.modify"),
        "sch_update_wires": ({"items": [{"id": "w1", "net": "N"}]}, "sch_PrimitiveWire.modify"),
        "sch_add_buses": ({"items": [{"busName": "D", "line": [[0, 0], [10, 0]]}]}, "sch_PrimitiveBus.create"),
        "sch_add_graphics": ({"items": [{"type": "arc", "startX": 0, "startY": 0, "referenceX": 1,
                                         "referenceY": 1, "endX": 2, "endY": 0}]}, "sch_PrimitiveArc.create"),
        "sch_add_ports": ({"items": [{"direction": "OUT", "net": "SIG", "x": 1, "y": 2}]}, "createNetPort"),
        "sch_insert_cbb": ({"mode": "symbol", "source": "a.esch", "x": 1, "y": 2}, "addCbbSymbolFromFile"),
        "sch_function_groups": ({"action": "list"}, "getFunctionGroups"),
        "sch_rect_edit": ({"action": "add", "items": [{"x": 1, "y": 2, "width": 30, "height": 20}]}, "SourcePrimitiveRectangle.add"),
        "pcb_modify_tracks": ({"items": [{"id": "tr1", "type": "line", "lineWidth": 12}]}, "pcb_PrimitiveLine"),
        "pcb_remove_components": ({"designators": ["R9"]}, "pcb_PrimitiveComponent.delete"),
        "pcb_add_keepout": ({"action": "create", "items": [{"rect": {"x": 0, "y": 0, "w": 10, "h": 10}, "ruleType": [5]}]}, "pcb_PrimitiveRegion.create"),
        "pcb_pour": ({"action": "create", "items": [{"net": "GND", "layer": "top", "rect": {"x": 0, "y": 0, "w": 100, "h": 100}}]}, "pcb_PrimitivePour.create"),
        "pcb_modify_vias": ({"items": [{"id": "v1", "diameter": 30}]}, "pcb_PrimitiveVia.modify"),
        "pcb_update_pads": ({"items": [{"primitiveId": "p1", "rotation": 90}]}, "pcb_PrimitivePad.modify"),
        "pcb_update_components": ({"items": [{"designator": "R1", "rotation": 90}]}, "pcb_PrimitiveComponent.modify"),
        "pcb_query": ({"net": "GND"}, "pcb_Net.getAllPrimitivesByNet"),
        "pcb_drc_config": ({"action": "get"}, "getCurrentRuleConfiguration"),
        "pcb_netclass": ({"action": "create", "name": "PWR", "nets": ["VCC"]}, "createNetClass"),
        "pcb_diff_pair": ({"action": "create", "name": "USB", "positive_net": "D+", "negative_net": "D-"}, "createDifferentialPair"),
        "pcb_fanout": ({"designators": ["U1"], "options": {"fanoutType": 0}}, "pcb_Document.fanout"),
        "pcb_add_shapes": ({"items": [{"type": "arc", "layer": "top", "startX": 0, "startY": 0,
                                       "endX": 10, "endY": 10, "arcAngle": 90}]}, "pcb_PrimitiveArc.create"),
        "pcb_add_fill": ({"items": [{"layer": "top", "net": "GND", "rect": {"x": 0, "y": 0, "w": 50, "h": 50}}]}, "pcb_PrimitiveFill.create"),
        "pcb_add_image": ({"items": [{"type": "object", "binaryData": "AA==", "x": 0, "y": 0, "width": 10, "height": 10}]}, "pcb_PrimitiveObject.create"),
        "pcb_add_dimensions": ({"items": [{"dimensionType": "LENGTH", "coordinateSet": {"x1": 0, "y1": 0, "x2": 100, "y2": 0}}]}, "pcb_PrimitiveDimension.create"),
        "pcb_equal_length": ({"action": "create", "name": "BUS", "nets": ["D0", "D1"]}, "createEqualLengthNetGroup"),
        "pcb_pad_pair_group": ({"action": "list"}, "getAllPadPairGroups"),
        "pcb_layers": ({"action": "stackup"}, "pcb_Layer.getStackup"),
        "pcb_render_3d": ({"action": "image", "path": "D:/out/3d.png"}, "pcb_RayTracerEngine.exportImage"),
        "pcb_dfm": ({"action": "availability"}, "getDfmAvailability"),
        "pcb_net_info": ({"action": "length", "net": "GND"}, "getNetLength"),
        "eda_lib_search": ({"kind": "device", "key": "AMS1117"}, "lib_Device.search"),
        "eda_lib_get": ({"kind": "footprint", "uuid": "fp1", "library_uuid": "lib1"}, "lib_Footprint.get"),
        "eda_schematic_pages": ({"action": "list"}, "dmt_Schematic.getAllSchematicPagesInfo"),
        "eda_document_control": ({"action": "save", "doc_type": "pcb"}, "pcb_Document.save"),
        "eda_project_manage": ({"action": "list"}, "getAllProjectsUuid"),
        "eda_boards": ({"action": "list"}, "dmt_Board.getAllBoardsInfo"),
        "eda_lib_manage": ({"kind": "device", "action": "create", "library_uuid": "lib1", "name": "X"},
                           "lib_Device.create"),
        "eda_lib_wizard": ({"kind": "footprint", "params": {"type": "SOP8"}}, "generateFootprintByWizard"),
        "eda_lib_import": ({"format": "altium", "path": "D:/a.SchLib", "dir": "D:/out"}, "convertAltiumDesignerLibraries"),
        "eda_panel": ({"action": "list"}, "getAllPanelsInfo"),
        "eda_design_compare": ({"action": "schematic", "schematic_uuid1": "s1", "schematic_uuid2": "s2"}, "schematicComparison"),
        "eda_render_view": ({"path": "D:/out/view.png"}, "getCurrentRenderedAreaImage"),
        "eda_markers": ({"markers": [{"type": "point", "x": 1, "y": 2}]}, "generateIndicatorMarkers"),
        "eda_select": ({"action": "select", "ids": ["c1"]}, "doSelectPrimitives"),
        "eda_zoom": ({"action": "region", "rect": {"x": 0, "y": 0, "w": 100, "h": 100}}, "zoomToRegion"),
        "eda_dialog": ({"action": "list"}, "lc_modal_dialog_"),
    }
    # 所有扩展 spec 都必须在样本里
    import importlib.util
    spec = importlib.util.spec_from_file_location("eda_extra_test", str(VAULT_DIR / "cortexia_eda_extra.py"))
    extra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extra)
    # pcb_connectivity 是 Python 侧算的工具（无 JS），分发由 tests/test_pcb_connect.py 覆盖
    specs_js = set(extra.SPECS) - {"pcb_connectivity"}
    assert set(samples) == specs_js, sorted(specs_js - set(samples))
    assert "pcb_connectivity" in extra.SPECS
    for tool, (args, api) in samples.items():
        r, calls = _run_extra(tool, args)
        assert r["ok"] and calls, (tool, r)
        sid, code, payload, timeout = calls[-1]
        assert api in code, (tool, api)
        assert payload.get("session_id") is None, (tool, payload)
        assert timeout >= 1000, (tool, timeout)
    print(f"  [OK] {len(samples)} 个新增 EDA 工具分发与 API 调用")


def test_eda_dialog_tool_wiring():
    r, calls = _run_extra("eda_dialog", {
        "action": "confirm", "title": "确认导入信息", "button": "应用修改"})
    assert r["ok"] and calls, r
    sid, code, payload, timeout = calls[-1]
    assert "globalThis.document" in code
    assert "lc_modal_dialog_" in code and "lc-tips-modal_" in code
    assert "应用修改" in code and "取消" in code and "elementFromPoint" in code
    assert "dlgBtn.el.click()" in code
    assert payload["action"] == "confirm" and payload["title"] == "确认导入信息"
    assert payload["button"] == "应用修改" and timeout >= 1000
    r2, calls2 = _run_extra("eda_dialog", {"action": "list"})
    assert r2["ok"] and calls2 and "dlgAction" in calls2[-1][1]
    print("  [OK] eda_dialog 弹窗枚举/确认/取消/点击接线")


def test_extra_eda_tools_validation_and_confirm():
    import importlib.util
    spec = importlib.util.spec_from_file_location("eda_extra_json", str(VAULT_DIR / "cortexia_eda_extra.py"))
    extra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extra)
    manifest = __import__("json").loads((VAULT_DIR / "plugins" / "eda" / "plugin.json").read_text(encoding="utf-8"))
    names = {t["name"] for t in manifest["tools"]}
    assert set(extra.SPECS) <= names, sorted(set(extra.SPECS) - names)
    for tool, args in (
        ("sch_add_ports", {"items": []}),
        ("pcb_modify_tracks", {"items": []}),
        ("pcb_remove_components", {"designators": []}),
        ("pcb_update_pads", {"items": []}),
        ("pcb_export", {}),
    ):
        r, calls = _run_extra(tool, args)
        assert not r["ok"] and "缺少" in r["error"] and not calls, (tool, r)
    for tool, args in (
        ("eda_project_manage", {"action": "delete", "project_uuid": "p1"}),
        ("eda_boards", {"action": "delete", "pcb_uuid": "p1"}),
        ("eda_panel", {"action": "delete", "panel_uuid": "p1"}),
        ("eda_lib_manage", {"kind": "device", "action": "delete", "library_uuid": "l1", "uuid": "d1"}),
    ):
        r, calls = _run_extra(tool, args)
        assert not r["ok"] and "confirm" in r["error"] and not calls, (tool, r)
    print("  [OK] 新增工具参数校验、删除确认和清单一致性")


def test_prefer_visible_skips_blank_shell():
    import tempfile
    fd, proj = tempfile.mkstemp(suffix=".eprj3")
    import os
    os.close(fd)
    orig_sessions, orig_run = ed._sessions, ed._run
    sessions = [
        {"sessionId": "user-shell", "status": "alive", "headless": False, "path": None, "origin": "user"},
        {"sessionId": "vis-proj", "status": "alive", "headless": False, "path": proj, "origin": "user"},
        {"sessionId": "head-less", "status": "alive", "headless": True, "path": proj, "origin": "cli"},
    ]
    ed._sessions = lambda root: list(sessions)

    def run(*a, **k):
        raise AssertionError("有可用可见会话时不该再开新窗口")

    ed._run = run
    try:
        sid, err = ed._prefer_visible(Path("."), {})
        assert err is None and sid == "vis-proj", (sid, err)
    finally:
        ed._sessions, ed._run = orig_sessions, orig_run
        os.unlink(proj)
    print("  [OK] _prefer_visible 跳过空壳、选带工程的可见会话")


def test_prefer_visible_auto_opens_when_only_shell():
    import tempfile
    import os
    fd, proj = tempfile.mkstemp(suffix=".eprj3")
    os.close(fd)
    orig_sessions, orig_run = ed._sessions, ed._run
    state = {"opened": False}
    base = [
        {"sessionId": "user-shell", "status": "alive", "headless": False, "path": None, "origin": "user"},
        {"sessionId": "head-less", "status": "alive", "headless": True, "path": proj, "origin": "cli"},
    ]

    def sessions(root):
        out = list(base)
        if state["opened"]:
            out.append({"sessionId": "NEWVIS", "status": "alive",
                        "headless": False, "path": proj, "origin": "cli"})
        return out

    def run(root, args, **k):
        assert args[:1] == ["open"] and "--headless" in args and "false" in args, args
        state["opened"] = True
        return {"ok": True, "value": {"sessionId": "NEWVIS"}}

    ed._sessions = sessions
    ed._run = run
    try:
        sid, err = ed._prefer_visible(Path("."), {"session_id": "head-less"})
        assert err is None and sid == "NEWVIS", (sid, err)
        assert state["opened"], "应自动 headless=false 开可见会话"
    finally:
        ed._sessions, ed._run = orig_sessions, orig_run
        os.unlink(proj)
    print("  [OK] _prefer_visible 无可见工程会话时按工程路径自动 headless=false 开")


def test_prefer_visible_no_project_gives_actionable_hint():
    orig_sessions = ed._sessions
    ed._sessions = lambda root: [
        {"sessionId": "user-shell", "status": "alive", "headless": False, "path": None, "origin": "user"},
    ]
    try:
        sid, err = ed._prefer_visible(Path("."), {})
        assert sid == "" and err and "eda_open" in err and "手动" in err, (sid, err)
    finally:
        ed._sessions = orig_sessions
    print("  [OK] _prefer_visible 无工程路径时提示 eda_open 而非让用户手动开")


def test_pcb_drc_config_set_pour_connect_wiring():
    """set_pour_connect 走 PCB_DRC_CONFIG，透传 mode/线宽/间隙，不用用户去界面手点。"""
    calls = []
    orig_p, orig_a, orig_i = ed._prefer_visible, ed._ensure_pcb_active, ed._invoke_code
    ed._prefer_visible = lambda root, a: ("SID", None)
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": True}
    ed._invoke_code = lambda root, sid, code, invoke_args=None, timeout_ms=60000: (
        calls.append((sid, code, invoke_args))
        or {"ok": True, "value": {"overwritten": True, "mode": "direct"}})
    try:
        r = ed.execute("pcb_drc_config",
                       {"action": "set_pour_connect", "mode": "direct",
                        "line_width": 0.3, "line_clearance": 0.25}, CTX)
    finally:
        ed._prefer_visible, ed._ensure_pcb_active, ed._invoke_code = orig_p, orig_a, orig_i
    assert r.get("ok"), r
    assert calls, "set_pour_connect 应调用 invoke"
    _sid, code, payload = calls[-1]
    assert "set_pour_connect" in code, code[:300]
    assert "overwriteCurrentRuleConfiguration" in code, code[:300]
    assert payload.get("mode") == "direct", payload
    assert abs(payload.get("line_width") - 0.3) < 1e-9, payload
    assert abs(payload.get("line_clearance") - 0.25) < 1e-9, payload
    print("  [OK] pcb_drc_config set_pour_connect 接线")


def test_pcb_pour_diagnostics_and_fill_guard():
    """铺铜实铜诊断 / 断连闭环 / 连接方式写回校验都要在代码里。"""
    import importlib.util as _il
    spec = _il.spec_from_file_location("eda_extra_pour", str(VAULT_DIR / "cortexia_eda_extra.py"))
    extra = _il.module_from_spec(spec)
    spec.loader.exec_module(extra)
    pour = extra.PCB_POUR
    for api in ("getState_PourFills", "rebuildCopperRegionsByLayer",
                "pcb_PrimitivePolyline", "getPrimitivesBBox",
                "connect_check", "drcDisconnects", "pours_without_fill", "fit"):
        assert api in pour, api
    # status 只读、connect_check 是写，两条都要能分发到 invoke
    for args in ({"action": "status"}, {"action": "connect_check"}):
        r, calls = _run_extra("pcb_pour", args)
        assert r.get("ok") and calls, (args, r)
    # create 必须校验实铜（含删除坏铺铜的路径）
    r, calls = _run_extra("pcb_pour", {"action": "create",
                                       "items": [{"net": "GND", "layer": "top", "fit": "board"}]})
    assert r.get("ok") and calls, r
    code = calls[-1][1]
    assert "getState_PourFills" in code and "boardBoxJS" in code, code[:200]
    drc = extra.PCB_DRC_CONFIG
    for api in ("pour_connect_get", "persisted", "connect_mode", "overwriteCurrentRuleConfiguration"):
        assert api in drc, api
    print("  [OK] 铺铜实铜诊断 / 断连闭环 / 连接方式写回校验")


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