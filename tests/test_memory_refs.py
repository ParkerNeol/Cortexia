#!/usr/bin/env python3
"""test_memory_refs.py — 会话内记忆句柄测试

覆盖句柄分配、去重、解析、清理，以及 memory_open 的笔记/链尾两条取详情路径。
不读真实链图：临时目录 + 假链图。

运行:
    python tests/test_memory_refs.py
"""

import importlib.util
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_memory_refs as refs
from cortexia_semantic_recall import format_context


class FakeTail:
    def __init__(self, title, summary="", tail_id="t1", content="", source_path="",
                 session_id="s1", created_at="2026-01-01"):
        self.title = title
        self.summary = summary
        self.id = tail_id
        self.content = content
        self.source_path = source_path
        self.session_id = session_id
        self.created_at = created_at
        self.is_note = session_id.startswith("note:")
        self.age_label = ""

    def __str__(self):
        return self.title


def _load_plugin_module():
    path = VAULT_DIR / "plugins" / "memory-search" / "tools.py"
    spec = importlib.util.spec_from_file_location("memory_search_tools", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_register_dedupes_and_resolves():
    sessions = "test_refs_a"
    refs.clear(sessions)
    a = refs.register(sessions, "tail", "tail-1", "标题一")
    b = refs.register(sessions, "tail", "tail-1", "标题一")
    c = refs.register(sessions, "tail", "tail-2", "标题二")
    assert a == "m1"
    assert b == "m1"
    assert c == "m2"
    desc = refs.resolve(sessions, "m1")
    assert desc["target_id"] == "tail-1"
    assert refs.resolve(sessions, "M2")["target_id"] == "tail-2"
    assert refs.resolve(sessions, "2")["target_id"] == "tail-2"
    assert refs.resolve(sessions, "m99") is None
    assert refs.resolve(sessions, "bad") is None
    refs.clear(sessions)
    assert refs.resolve(sessions, "m1") is None
    print("  [OK] 句柄分配、去重、解析、清理\n")


def test_no_session_returns_empty():
    assert refs.register("", "tail", "x", "x") == ""
    assert refs.resolve("", "m1") is None
    print("  [OK] 无会话不分配句柄\n")


def test_format_context_with_refs():
    text = format_context(
        [FakeTail("前女友情感复盘", "以INTJ框架复盘")],
        ref_for=lambda _t: "m7",
    )
    assert "[m7] 前女友情感复盘" in text
    assert "记忆句柄" in text
    plain = format_context([FakeTail("前女友情感复盘", "以INTJ框架复盘")])
    assert "[m" not in plain
    print("  [OK] 召回文本按句柄标注\n")


def test_memory_open_note():
    module = _load_plugin_module()
    tmp = Path(tempfile.mkdtemp())
    note = tmp / "知识" / "测试笔记.md"
    note.parent.mkdir(parents=True)
    note.write_text("正文：双曲几何与元胞自动机", encoding="utf-8")

    import cortexia_workspace

    original = cortexia_workspace.VAULT_DIR
    cortexia_workspace.VAULT_DIR = tmp
    session = "test_refs_note"
    refs.clear(session)
    try:
        ref = refs.register(session, "note", "知识/测试笔记.md", "测试笔记",
                            {"note_type": "知识"})
        out = module._open_ref(ref, session, 1000)
        assert out["ok"] is True
        assert out["kind"] == "note"
        assert "双曲几何" in out["content"]
        assert out["source_path"] == "知识/测试笔记.md"
    finally:
        cortexia_workspace.VAULT_DIR = original
        refs.clear(session)
    print("  [OK] memory_open 读取笔记正文\n")


def test_memory_open_tail_and_unknown():
    module = _load_plugin_module()
    tail = FakeTail("Cortexia 架构", "链图与召回", tail_id="tail-9",
                    content="完整正文内容", session_id="sess-9")
    tail.age_label = "3天前"

    import cortexia_chain

    class FakeGraph:
        def __init__(self):
            self.tails = {"tail-9": tail}
            self.tail_heads = {"tail-9": {"h1", "h2"}}
            self.heads = {
                "h1": type("H", (), {"keyword": "链图", "kind": "keyword",
                                     "dimension": "knowledge"})(),
                "h2": type("H", (), {"keyword": "簇:记忆", "kind": "hub",
                                     "dimension": "memory"})(),
            }

    original = cortexia_chain.ChainGraph
    cortexia_chain.ChainGraph = FakeGraph
    session = "test_refs_tail"
    refs.clear(session)
    try:
        ref = refs.register(session, "tail", "tail-9", "Cortexia 架构",
                            {"summary": "链图与召回"})
        out = module._open_ref(ref, session, 1000)
        assert out["ok"] is True
        assert out["content"] == "完整正文内容"
        assert out["age"] == "3天前"
        assert [h["keyword"] for h in out["heads"]] == ["链图", "簇:记忆"]

        bad = module._open_ref("m404", session, 1000)
        assert bad["ok"] is False
        assert bad["code"] == "UNKNOWN_REF"
        assert "memory_search" in bad.get("hint", "")
    finally:
        cortexia_chain.ChainGraph = original
        refs.clear(session)
    print("  [OK] memory_open 取链尾详情、关联链首、失效句柄报错\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  记忆句柄 — 单元测试")
    print("=" * 50)
    print()
    test_register_dedupes_and_resolves()
    test_no_session_returns_empty()
    test_format_context_with_refs()
    test_memory_open_note()
    test_memory_open_tail_and_unknown()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
