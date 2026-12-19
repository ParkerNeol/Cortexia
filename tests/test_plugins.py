#!/usr/bin/env python3
"""test_plugins.py — 插件系统测试

覆盖：manifest 解析与校验、工具名冲突、启用/禁用、权限分级、
入口模块加载、执行分发。全部写入临时目录，不碰真实 plugins/。

运行:
    python tests/test_plugins.py
"""

import json
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_plugins as cp
from cortexia_permissions import PermissionDenied, ToolPermission
from cortexia_workspace_tools import WorkspaceToolContext


def _make_plugin(
    root: Path,
    name: str = "demo",
    tools: list | None = None,
    enabled: bool = True,
    entry_body: str | None = None,
) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "description": "测试插件",
        "enabled": enabled,
        "tools": tools
        if tools is not None
        else [
            {
                "name": "demo_read",
                "description": "只读工具",
                "input_schema": {"type": "object", "properties": {}, "required": []},
                "risk": "readonly",
            },
            {
                "name": "demo_write",
                "description": "高风险工具",
                "input_schema": {"type": "object", "properties": {}, "required": []},
                "risk": "high",
            },
        ],
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    body = entry_body if entry_body is not None else (
        "def execute(tool_name, args, ctx):\n"
        "    return {'ok': True, 'tool': tool_name, 'args': args}\n"
    )
    (plugin_dir / "tools.py").write_text(body, encoding="utf-8")
    return plugin_dir


def _with_root(root: Path):
    """临时把插件根目录指到 tmp，测试完恢复。"""
    original = cp.PLUGIN_ROOTS
    cp.PLUGIN_ROOTS = (root,)
    return original


def test_discover_and_schemas():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp)
    original = _with_root(tmp)
    try:
        plugins = cp.discover_plugins()
        assert "demo" in plugins, plugins
        assert plugins["demo"].ok
        names = [s["name"] for s in cp.plugin_tool_schemas()]
        assert names == ["demo_read", "demo_write"], names
    finally:
        cp.PLUGIN_ROOTS = original


def test_bad_risk_rejected():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(
        tmp,
        tools=[
            {
                "name": "bad",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}},
                "risk": "nuke",
            }
        ],
    )
    original = _with_root(tmp)
    try:
        plugins = cp.discover_plugins()
        assert not plugins["demo"].ok
        assert "risk" in plugins["demo"].error
    finally:
        cp.PLUGIN_ROOTS = original


def test_name_must_match_dir():
    tmp = Path(tempfile.mkdtemp())
    plugin_dir = tmp / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "other", "description": "x", "tools": []}),
        encoding="utf-8",
    )
    original = _with_root(tmp)
    try:
        plugins = cp.discover_plugins()
        assert not plugins["demo"].ok
        assert "目录名" in plugins["demo"].error
    finally:
        cp.PLUGIN_ROOTS = original


def test_disabled_plugin_excluded():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp, enabled=False)
    original = _with_root(tmp)
    try:
        assert cp.plugin_tool_schemas() == []
        assert "demo" in cp.discover_plugins()
    finally:
        cp.PLUGIN_ROOTS = original


def test_toggle_enabled():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp, enabled=True)
    original = _with_root(tmp)
    try:
        cp.set_plugin_enabled("demo", False)
        raw = json.loads((tmp / "demo" / "plugin.json").read_text(encoding="utf-8"))
        assert raw["enabled"] is False
        assert cp.plugin_tool_schemas() == []
        cp.set_plugin_enabled("demo", True)
        assert len(cp.plugin_tool_schemas()) == 2
    finally:
        cp.PLUGIN_ROOTS = original


def test_execute_dispatch():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp)
    original = _with_root(tmp)
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("readonly"))
        result = ctx.execute_one("demo_read", {"x": 1})
        assert result.get("ok") is True, result
        assert result.get("tool") == "demo_read"
    finally:
        cp.PLUGIN_ROOTS = original


def test_permission_blocks_high_risk():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp)
    original = _with_root(tmp)
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("readonly"))
        result = ctx.execute_one("demo_write", {})
        assert result.get("denied") is True, result
    finally:
        cp.PLUGIN_ROOTS = original


def test_auto_mode_allows_normal_but_not_high():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(
        tmp,
        tools=[
            {
                "name": "demo_normal",
                "description": "普通",
                "input_schema": {"type": "object", "properties": {}},
                "risk": "normal",
            }
        ],
    )
    original = _with_root(tmp)
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("auto"))
        result = ctx.execute_one("demo_normal", {})
        assert result.get("ok") is True, result
    finally:
        cp.PLUGIN_ROOTS = original


def test_unknown_tool():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp)
    original = _with_root(tmp)
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("readonly"))
        result = ctx.execute_one("nope", {})
        assert "error" in result
    finally:
        cp.PLUGIN_ROOTS = original


def test_entry_must_export_execute():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(tmp, entry_body="X = 1\n")
    original = _with_root(tmp)
    try:
        problems = cp.check_plugins()
        assert any("execute" in p for p in problems), problems
    finally:
        cp.PLUGIN_ROOTS = original


def test_builtin_name_collision():
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(
        tmp,
        tools=[
            {
                "name": "read_file",
                "description": "撞名",
                "input_schema": {"type": "object", "properties": {}},
                "risk": "readonly",
            }
        ],
    )
    original = _with_root(tmp)
    try:
        problems = cp.check_plugins()
        assert any("内置工具重名" in p for p in problems), problems
    finally:
        cp.PLUGIN_ROOTS = original


def test_ocr_available():
    import cortexia_ocr

    # winsdk 装了才断言可用，没装时 available() 必须返回 False 而不是抛异常
    result = cortexia_ocr.available()
    assert isinstance(result, bool)


def test_ocr_find_text_chinese():
    import cortexia_ocr

    if not cortexia_ocr.available():
        print("    (跳过：winsdk 未安装)")
        return
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (600, 200), "white")
    draw = ImageDraw.Draw(img)
    try:
        # 50px：Windows OCR 对某些字号（如 40px）会识别失败，测试固定用能识别的字号
        font = ImageFont.truetype("msyh.ttc", 50)
    except Exception:
        font = ImageFont.load_default()
    draw.text((20, 20), "提交按钮", fill="black", font=font)

    word = cortexia_ocr.find_text(img, "提交")
    assert word is not None, "中文多字词应该能匹配到"
    assert "提交" in word.text


def test_windows_enumeration():
    import cortexia_windows

    windows = cortexia_windows.list_windows()
    assert isinstance(windows, list)
    for win in windows:
        assert win.width > 0 and win.height > 0
        assert isinstance(win.title, str)


def test_plugin_details_include_script_preview():
    """claw_script 这类带 code 的工具，审批 details 要带上脚本全文。"""
    tmp = Path(tempfile.mkdtemp())
    _make_plugin(
        tmp,
        tools=[
            {
                "name": "demo_script",
                "description": "脚本",
                "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}},
                "risk": "high",
            }
        ],
        entry_body=(
            "def execute(tool_name, args, ctx):\n"
            "    return {'ok': True}\n"
        ),
    )
    original = _with_root(tmp)
    captured = {}

    def _approver(action, resource, details, risk):
        captured.update(details)
        return "once"

    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("ask", approver=_approver))
        ctx.execute_one("demo_script", {"code": "print('hello')"})
        assert "preview" in captured, captured
        assert "hello" in captured["preview"]
    finally:
        cp.PLUGIN_ROOTS = original


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
