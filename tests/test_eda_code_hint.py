#!/usr/bin/env python3
"""test_eda_code_hint.py — eda_invoke 失败提示（把固定报错变成一次修正）

覆盖常见 JS 报错类别是否附上「下一步怎么改」的提示，且成功结果不被动。

运行:
    python tests/test_eda_code_hint.py
"""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "eda_tools", ROOT / "plugins" / "eda" / "tools.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hint_mapping():
    m = _load()
    cases = {
        "Cannot read properties of null (reading 'map')": "openDocument",
        "pours is not iterable": "Array.isArray",
        "eda.pcb_PrimitivePad.getAll is not a function": "eda_doc_api",
        "当前没有打开的工程": "eda_open",
        "log is not defined": "log",
    }
    for msg, expect in cases.items():
        r = {"ok": False, "error": msg}
        m._add_code_hint(r, "")
        assert "提示" in r["error"], (msg, r["error"])
        assert expect in r["error"], (msg, expect, r["error"])
    # 成功结果不附提示
    ok = {"ok": True, "value": 1}
    m._add_code_hint(ok, "")
    assert "提示" not in str(ok)
    # 已带提示的不重复追加
    dup = {"ok": False, "error": "is not iterable\n（提示：已存在）"}
    m._add_code_hint(dup, "")
    assert dup["error"].count("（提示：") == 1
    print("  [OK] eda_invoke 代码失败提示映射")


if __name__ == "__main__":
    print("=" * 50)
    print()
    test_hint_mapping()
    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
