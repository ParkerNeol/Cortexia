#!/usr/bin/env python3
"""test_desktop_control.py — 桌面控制感知/动作/任务测试

覆盖：剪贴板往返、OCR 降级感知、验证判据、UIA 枚举、mission 状态机、
插件工具注册。UIA 和真实鼠标键盘不在这里发动作，避免干扰当前桌面。

运行:
    python tests/test_desktop_control.py
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from PIL import Image

import cortexia_desktop_mission as mission
import cortexia_perception as perception
import cortexia_plugins as cp
import cortexia_uia
import cortexia_vision
from cortexia_localclaw import core


def test_clipboard_roundtrip():
    if sys.platform != "win32":
        return
    old = core.clipboard_get()
    assert core.clipboard_set("cortexia-test-123")
    assert core.clipboard_get() == "cortexia-test-123"
    core.clipboard_set(old)


def _fake_window():
    return SimpleNamespace(
        x=100, y=50, width=400, height=300, title="Fake",
        process="fake.exe", handle=1,
        to_dict=lambda: {"title": "Fake", "process": "fake.exe",
                         "x": 100, "y": 50, "width": 400, "height": 300},
    )


def test_observe_ocr_fallback():
    orig_capture = perception._capture
    orig_uia_ok = cortexia_uia.available
    orig_analyze = cortexia_vision.analyze
    try:
        perception._capture = lambda window=None: (
            Image.new("RGB", (400, 300)), _fake_window(), None
        )
        cortexia_uia.available = lambda: False
        cortexia_vision.analyze = lambda img, language="": [
            cortexia_vision.Element("button", "保存", 10, 20, 60, 24, 0.6)
        ]
        result = perception.observe(window="Fake", mode="auto")
        assert result["source"] == "ocr", result
        el = result["elements"][0]
        # 窗口内坐标 + 窗口原点
        assert el["x"] == 110 and el["y"] == 70, el
        assert el["center_x"] == 140 and el["center_y"] == 82, el
    finally:
        perception._capture = orig_capture
        cortexia_uia.available = orig_uia_ok
        cortexia_vision.analyze = orig_analyze


def test_verify_ocr_hit():
    orig = perception._screen_text
    orig_uia = perception.cortexia_uia.available
    try:
        perception._screen_text = lambda window=None, language="": "文件已经保存成功"
        perception.cortexia_uia.available = lambda: False
        result = perception.verify("保存", timeout=0.5, use_vlm=False)
        assert result["achieved"] is True, result
        assert result["method"] == "ocr_text"
    finally:
        perception._screen_text = orig
        perception.cortexia_uia.available = orig_uia


def test_verify_no_expect():
    result = perception.verify("", timeout=0.2, use_vlm=False)
    assert result["achieved"] is None
    assert result["method"] == "none"


def test_uia_enumeration():
    if not cortexia_uia.available():
        return
    import cortexia_windows

    windows = cortexia_windows.list_windows()
    if not windows:
        return
    tree = cortexia_uia.refresh(windows[0].title, max_nodes=20)
    assert tree.get("available") is True
    if tree.get("error"):
        return
    assert isinstance(tree.get("nodes"), list)
    for node in tree["nodes"]:
        assert node["node_id"].startswith("uia:")
        assert "kind" in node and "actions" in node


def _cleanup_mission(result: dict) -> None:
    mission_id = result.get("mission_id")
    if not mission_id:
        return
    try:
        mission._path(mission_id).unlink(missing_ok=True)
    except Exception:
        pass


def test_mission_done_after_verify():
    calls = {"macro": 0}

    def fake_macro(state, observation):
        calls["macro"] += 1
        if calls["macro"] >= 2:
            return {
                "assessment": "done", "goal_now": "完成", "strategy": "done",
                "target": {}, "value": None, "keys": [], "expect": "",
                "risk": "normal", "reason": "看起来完成了",
                "steps": [{"assessment": "done", "strategy": "done",
                           "target": {}, "value": None, "keys": [], "expect": "",
                           "risk": "normal", "reason": ""}],
            }
        return {
            "assessment": "on_track", "goal_now": "输入", "strategy": "type",
            "target": {}, "value": "hello", "keys": [], "expect": "hello",
            "risk": "normal", "reason": "先输入",
            "steps": [{"assessment": "on_track", "strategy": "type",
                       "target": {}, "value": "hello", "keys": [], "expect": "hello",
                       "risk": "normal", "reason": ""}],
        }

    orig = (
        mission.perception.vision_available, mission.perception.observe,
        mission.perception.verify, mission._macro, mission._execute,
    )
    try:
        mission.perception.vision_available = lambda: True
        mission.perception.observe = lambda **kw: {
            "summary": "界面", "screenshot": "", "source": "uia", "elements": [],
        }
        mission.perception.verify = lambda *a, **kw: {
            "achieved": True, "method": "ocr_text", "evidence": "已达到",
        }
        mission._macro = fake_macro
        mission._execute = lambda state, instr: {
            "ok": True, "detail": "ok", "expect": "hello",
            "strategy": instr.get("strategy"), "window": "",
        }
        result = mission.run("测试任务", success_criteria="hello", max_steps=4)
        try:
            assert result["status"] == "done", result
            assert result["steps"] == 1, result
            assert result["final"]
        finally:
            _cleanup_mission(result)
    finally:
        (mission.perception.vision_available, mission.perception.observe,
         mission.perception.verify, mission._macro, mission._execute) = orig


def test_mission_false_done_not_accepted():
    def fake_macro(state, observation):
        return {
            "assessment": "done", "goal_now": "完成", "strategy": "done",
            "target": {}, "value": None, "keys": [], "expect": "",
            "risk": "normal", "reason": "自认为完成",
            "steps": [{"assessment": "done", "strategy": "done",
                       "target": {}, "value": None, "keys": [], "expect": "",
                       "risk": "normal", "reason": ""}],
        }

    orig = (
        mission.perception.vision_available, mission.perception.observe,
        mission.perception.verify, mission._macro, mission._execute,
    )
    try:
        mission.perception.vision_available = lambda: True
        mission.perception.observe = lambda **kw: {
            "summary": "", "screenshot": "", "source": "none", "elements": [],
        }
        mission.perception.verify = lambda *a, **kw: {
            "achieved": False, "method": "ocr_text", "evidence": "没看到",
        }
        mission._macro = fake_macro
        mission._execute = lambda state, instr: {
            "ok": True, "detail": "ok", "strategy": "done", "window": "",
        }
        result = mission.run("假完成", success_criteria="不存在的文字", max_steps=2)
        try:
            assert result["status"] != "done", result
            assert result["false_done"] >= 1, result
        finally:
            _cleanup_mission(result)
    finally:
        (mission.perception.vision_available, mission.perception.observe,
         mission.perception.verify, mission._macro, mission._execute) = orig


def test_plugin_registers_new_tools():
    manifests = json.loads(
        (VAULT_DIR / "plugins" / "localclaw" / "plugin.json").read_text(encoding="utf-8")
    )
    names = {tool["name"] for tool in manifests["tools"]}
    expected = {
        "claw_observe", "claw_uia_tree", "claw_uia_find", "claw_uia_action",
        "claw_ground", "claw_verify", "claw_look", "claw_hotkey", "claw_drag",
        "claw_clipboard_get", "claw_clipboard_set", "claw_paste",
        "claw_mission", "claw_mission_resume", "claw_mission_list",
    }
    missing = expected - names
    assert not missing, f"缺少工具: {missing}"


def test_plugin_info_and_clipboard_tool():
    plugin = cp.discover_plugins()["localclaw"]
    module = cp.load_plugin_module(plugin)
    ctx = SimpleNamespace(vault_dir=VAULT_DIR, session_id="test")
    info = module.execute("claw_info", {}, ctx)
    assert info.get("ok") is True, info
    assert "uia" in info and "ocr" in info

    if sys.platform != "win32":
        return
    old = core.clipboard_get()
    try:
        set_result = module.execute("claw_clipboard_set", {"text": "插件剪贴板测试"}, ctx)
        assert set_result.get("ok") is True, set_result
        get_result = module.execute("claw_clipboard_get", {}, ctx)
        assert get_result.get("text") == "插件剪贴板测试", get_result
    finally:
        core.clipboard_set(old)


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
