#!/usr/bin/env python3
"""test_tool_search_select.py — tool_search select: 不按 max_results 截断

回归点：模型一次 select 点 8-9 个 pcb_* 工具，之前被默认 max_results=5 截断，
导致它反复 tool_search 同一批工具。

运行:
    python tests/test_tool_search_select.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_api as api


def _registry():
    names = ["pcb_audit", "pcb_route", "pcb_move", "pcb_ca_place", "pcb_review",
             "pcb_state", "pcb_layout", "pcb_place", "pcb_clear_routing", "sch_read"]
    return {n: {"name": n, "description": f"工具 {n}"} for n in names}


def test_select_returns_all_named_tools():
    reg = _registry()
    query = "select:" + ",".join(reg)
    hits = api._search_deferred_tools(query, reg, max_results=5)
    assert [h["name"] for h in hits] == list(reg), [h["name"] for h in hits]
    print("  [OK] select: 不受 max_results 截断")


def test_select_dedupes_and_ignores_unknown():
    reg = _registry()
    hits = api._search_deferred_tools(
        "select: pcb_audit, pcb_route, no_such_tool, pcb_audit ", reg, max_results=1)
    assert [h["name"] for h in hits] == ["pcb_audit", "pcb_route"], hits
    print("  [OK] select: 去重并忽略未知名字")


def test_keyword_search_still_limited():
    reg = _registry()
    hits = api._search_deferred_tools("pcb", reg, max_results=5)
    assert len(hits) == 5, len(hits)
    print("  [OK] 关键词搜索仍按 max_results 限制")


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
