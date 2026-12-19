#!/usr/bin/env python3
"""test_desktop_apps.py — 浏览器 / Office 应用适配测试

覆盖：应用识别、地址栏导航、Word / Excel / 浏览器读取、
浏览器页面 OCR 补充、TextPattern 取值。全部用假窗口和假控件，不碰真实桌面。

运行:
    python tests/test_desktop_apps.py
"""

import sys
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from PIL import Image

import cortexia_desktop_apps as apps
import cortexia_perception as perception
import cortexia_uia
from cortexia_localclaw import core


def _win(process, title="Title", handle=1):
    return SimpleNamespace(
        process=process, title=title, handle=handle, pid=100,
        x=0, y=0, width=800, height=600,
    )


def _patch_resolve(win):
    original = apps._resolve
    apps._resolve = lambda window=None: win
    return original


def test_profile_kinds():
    cases = {
        "msedge.exe": "browser",
        "WINWORD.EXE": "word",
        "EXCEL.EXE": "excel",
        "notepad.exe": "notepad",
        "explorer.exe": "explorer",
        "unknown.exe": "unknown",
    }
    original = apps._resolve
    try:
        for process, expected in cases.items():
            apps._resolve = lambda window=None, p=process: _win(p)
            info = apps.profile(1)
            assert info["kind"] == expected, (process, info)
    finally:
        apps._resolve = original


def test_browser_navigate():
    win = _win("msedge.exe", "Edge")
    original = (
        apps._resolve, apps.address_bar, apps.cortexia_uia.act,
        apps.cortexia_windows.activate_window, core.LocalClawCore,
    )

    class FakeCore:
        def __init__(self, *a, **kw):
            pass

        def press(self, key):
            return key == "enter"

    try:
        apps._resolve = lambda window=None: win
        apps.address_bar = lambda window=None: {"node_id": "uia:1:0"}
        apps.cortexia_uia.act = lambda node_id, action, value=None: {"ok": True}
        apps.cortexia_windows.activate_window = lambda handle: win
        core.LocalClawCore = FakeCore
        result = apps.navigate(1, "https://example.com")
        assert result.get("ok") is True, result
        assert result.get("target") == "https://example.com"
    finally:
        (apps._resolve, apps.address_bar, apps.cortexia_uia.act,
         apps.cortexia_windows.activate_window, core.LocalClawCore) = original


def test_read_word_and_excel():
    original = (apps.profile, apps.document, apps.grid)
    try:
        apps.profile = lambda window=None: {"kind": "word", "handle": 1, "name": "Word"}
        apps.document = lambda window=None: {"document_app": "word", "text": "hello"}
        result = apps.read(1)
        assert result["app"]["kind"] == "word"
        assert result["text"] == "hello"

        apps.profile = lambda window=None: {"kind": "excel", "handle": 1, "name": "Excel"}
        apps.grid = lambda window=None, max_cells=80: {
            "grid_app": "excel",
            "cells": [{"cell": "A1", "value": "姓名"}],
            "count": 1,
        }
        result = apps.read(1)
        assert result["app"]["kind"] == "excel"
        assert result["cells"][0]["cell"] == "A1"
    finally:
        apps.profile, apps.document, apps.grid = original


def test_browser_read_uses_ocr():
    original = (apps.profile, perception.observe)
    try:
        apps.profile = lambda window=None: {"kind": "browser", "handle": 1, "name": "Edge"}
        perception.observe = lambda **kw: {
            "elements": [{"text": "提交"}, {"text": "搜索框"}],
        }
        result = apps.read(1)
        assert result["app"]["kind"] == "browser"
        assert "提交" in result["text"]
    finally:
        apps.profile, perception.observe = original


def test_browser_ocr_supplement():
    original = (apps.profile, apps.render_widget, perception._ocr_elements)
    try:
        apps.profile = lambda window=None: {"kind": "browser"}
        apps.render_widget = lambda window=None: SimpleNamespace(y=100)
        perception._ocr_elements = lambda img, language="": [{
            "node_id": None, "kind": "button", "text": "提交",
            "x": 10, "y": 120, "width": 40, "height": 20,
            "center_x": 30, "center_y": 130,
            "state": {}, "actions": ["click"], "source": "ocr", "confidence": 0.6,
        }]
        win = SimpleNamespace(x=5, y=5, handle=1)
        img = Image.new("RGB", (800, 600))
        elements = [{"text": "地址和搜索栏"}]
        out = perception._supplement_browser_ocr(elements, img, win)
        added = [el for el in out if el.get("source") == "ocr"]
        assert added and added[0]["x"] == 15 and added[0]["y"] == 125, out
    finally:
        apps.profile, apps.render_widget, perception._ocr_elements = original


def test_text_pattern_value():
    class Range:
        def GetText(self, limit):
            return "Word 正文"

    class Pattern:
        DocumentRange = Range()

    class Control:
        def GetPattern(self, pattern_id):
            if pattern_id == cortexia_uia._uia().PatternId.TextPattern:
                return Pattern()
            return None

    assert cortexia_uia._value(Control()) == "Word 正文"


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
