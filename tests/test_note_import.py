#!/usr/bin/env python3
"""test_note_import.py — 知识笔记导入链图测试（Phase 3）

不读写真实 vault 和真实链图：在临时目录里造一个小笔记库和链图。

运行:
    python tests/test_note_import.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_note_import as ni  # noqa: E402
from cortexia_chain import (  # noqa: E402
    ChainGraph,
    NOTE_SESSION_PREFIX,
    CACHE_MIN_WEIGHT,
)


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write_note(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _note(rel: str, tags: list[str], domains: list[str],
          title: str = "", summary: str = "") -> dict:
    return {
        "rel": rel, "title": title or Path(rel).stem, "summary": summary,
        "created_at": "2026-06-20T00:00:00", "tags": tags, "domains": domains,
        "mtime": 1000.0,
    }


def test_title_and_summary():
    """标题取正文首行标题，摘要取第一段非标题文字。"""
    root = _tmp()
    path = _write_note(root, "知识/A/2026-06-20-x.md",
                       "---\ntags: [Git]\n---\n\n# 知识: Git rebase 用法\n\n"
                       "rebase 会把提交重新应用到目标分支上。\n")
    note = ni.load_note(path, root)
    assert note["title"] == "Git rebase 用法", note["title"]
    assert note["summary"].startswith("rebase 会把提交"), note["summary"]
    print("  [OK] 标题与摘要提取\n")


def test_filename_title_fallback():
    """没有 frontmatter.title 和正文标题时，用文件名去掉日期前缀。"""
    root = _tmp()
    path = _write_note(root, "知识/A/2026-06-20-注意力机制.md",
                       "---\ntags: [Transformer]\n---\n\n正文内容。\n")
    note = ni.load_note(path, root)
    assert note["title"] == "注意力机制", note["title"]
    print("  [OK] 文件名标题回退\n")


def test_head_frequency_filter():
    """低频 tag 不成为链首，高频 tag/domain 成为链首。"""
    notes = [
        _note("n1", ["Git", "一次性"], ["版本控制"]),
        _note("n2", ["Git", "一次性"], ["版本控制"]),
        _note("n3", ["Git"], ["版本控制"]),
    ]
    tag_freq, dom_freq = ni.build_head_frequency(notes)
    assert tag_freq["git"] == 3
    assert tag_freq["一次性"] == 2
    heads = ni.heads_for_note(notes[0], tag_freq, dom_freq, min_freq=3)
    assert "Git" in heads
    assert "一次性" not in heads, "低频 tag 不应成为链首"
    assert "版本控制" in heads
    print("  [OK] 链首频率过滤\n")


def test_import_creates_note_tails():
    """导入后笔记成为链尾，session_id 带 note: 前缀，正文不落盘。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    notes = [
        _note("知识/A/1.md", ["Git", "版本控制"], ["版本控制"], title="Git 基础"),
        _note("知识/A/2.md", ["Git", "分支"], ["版本控制"], title="Git 分支"),
    ]
    plan = ni.plan_import(notes, {}, min_freq=2)
    result = ni.apply_import(cg, plan, {}, progress=False)
    cg.rebuild_cache()

    assert result["added"] == 2, result
    assert len(cg.note_tails()) == 2
    tail = next(t for t in cg.tails.values() if t.title == "Git 基础")
    assert tail.session_id == NOTE_SESSION_PREFIX + "知识/A/1.md"
    assert tail.source_path == "知识/A/1.md"
    assert tail.content == "", "笔记链尾不应把正文写进 tails.json"
    assert tail.is_note
    print("  [OK] 笔记链尾创建\n")


def test_incremental_skip():
    """mtime 未变的笔记在第二次导入时被跳过。"""
    cg = ChainGraph(_tmp())
    notes = [_note("知识/A/1.md", ["Git"], ["版本控制"])]
    plan1 = ni.plan_import(notes, {}, min_freq=1)
    state: dict = {}
    ni.apply_import(cg, plan1, state, progress=False)

    plan2 = ni.plan_import(notes, state, min_freq=1)
    assert len(plan2["to_add"]) == 0
    assert len(plan2["to_update"]) == 0
    assert plan2["skipped"] == 1

    # 改了 mtime → 进入更新
    notes[0]["mtime"] = 2000.0
    plan3 = ni.plan_import(notes, state, min_freq=1)
    assert len(plan3["to_update"]) == 1
    print("  [OK] 增量跳过与更新\n")


def test_update_replaces_edges():
    """更新笔记时旧链首边被替换，不残留。"""
    cg = ChainGraph(_tmp())
    notes = [_note("知识/A/1.md", ["Git", "旧标签"], ["版本控制"])]
    state: dict = {}
    ni.apply_import(cg, ni.plan_import(notes, state, min_freq=1), state, progress=False)

    tid = cg.get_note_tail("知识/A/1.md")
    old_heads = {h.keyword for h in cg.get_heads_for_tail(tid)}
    assert "旧标签" in old_heads

    notes[0]["tags"] = ["Git", "新标签"]
    notes[0]["mtime"] = 2000.0
    ni.apply_import(cg, ni.plan_import(notes, state, min_freq=1), state, progress=False)

    tid2 = cg.get_note_tail("知识/A/1.md")
    new_heads = {h.keyword for h in cg.get_heads_for_tail(tid2)}
    assert "新标签" in new_heads
    assert "旧标签" not in new_heads, "旧链首边应被清除"
    print("  [OK] 更新替换旧边\n")


def test_removed_note_cleans_tail():
    """源笔记消失后，对应链尾被删除。"""
    cg = ChainGraph(_tmp())
    notes = [_note("知识/A/1.md", ["Git"], ["版本控制"]),
             _note("知识/A/2.md", ["Git"], ["版本控制"])]
    state: dict = {}
    ni.apply_import(cg, ni.plan_import(notes, state, min_freq=1), state, progress=False)
    assert len(cg.note_tails()) == 2

    plan = ni.plan_import(notes[:1], state, min_freq=1)
    assert plan["to_remove"] == ["知识/A/2.md"]
    result = ni.apply_import(cg, plan, state, progress=False)
    assert result["removed"] == 1
    assert cg.get_note_tail("知识/A/2.md") is None
    assert len(cg.note_tails()) == 1
    print("  [OK] 删除消失笔记的链尾\n")


def test_recall_hits_note():
    """关键词召回能命中笔记链尾。"""
    cg = ChainGraph(_tmp())
    notes = [
        _note("知识/A/1.md", ["Git", "rebase"], ["版本控制"], title="Git rebase"),
        _note("知识/A/2.md", ["Python", "numpy"], ["编程"], title="NumPy 入门"),
    ]
    ni.apply_import(cg, ni.plan_import(notes, {}, min_freq=1), {}, progress=False)
    results = cg.recall(["git", "rebase"], top_k=3, min_confidence=0.3)
    assert results, "应召回 Git rebase 笔记"
    assert results[0]["tail"].title == "Git rebase"
    print("  [OK] 笔记链尾召回\n")


def test_cache_threshold():
    """引力/相关度缓存只保留权重 >= CACHE_MIN_WEIGHT 的边。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["A", "B"], "s1", "t1", "x")
    cg.add_project(["A", "C"], "s2", "t2", "x")
    cg.add_project(["A", "B"], "s3", "t3", "x")
    cg.rebuild_cache()
    # t1 与 t3 共享 A、B → 引力 2，保留；t1 与 t2 只共享 A → 引力 1，丢弃
    assert all(v >= CACHE_MIN_WEIGHT for v in cg.gravity.values())
    assert all(v >= CACHE_MIN_WEIGHT for v in cg.relevance.values())
    print("  [OK] 缓存权重阈值\n")


def test_dirty_save_only_writes_changed():
    """add_project 只改 tails/edges/cache，不重写 heads.json。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    cg.add_project(["Git"], "s1", "t1", "x")
    heads_file = data_dir / "heads.json"
    mtime1 = heads_file.stat().st_mtime_ns
    import time
    time.sleep(0.01)
    cg.add_project(["Git"], "s2", "t2", "x")
    mtime2 = heads_file.stat().st_mtime_ns
    assert mtime1 == mtime2, "未新增链首时 heads.json 不应被重写"
    print("  [OK] 脏文件增量写盘\n")


def test_reload_if_changed():
    """外部进程改写数据文件后，reload_if_changed 能感知并重载。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    cg.add_project(["Git"], "s1", "t1", "x")

    other = ChainGraph(data_dir)
    other.add_project(["Python"], "s2", "t2", "x")

    assert cg.reload_if_changed() is True
    assert any(h.keyword == "Python" for h in cg.heads.values())
    assert cg.reload_if_changed() is False
    print("  [OK] 外部修改检测\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  知识笔记导入链图 — 单元测试")
    print("=" * 50)
    print()

    test_title_and_summary()
    test_filename_title_fallback()
    test_head_frequency_filter()
    test_import_creates_note_tails()
    test_incremental_skip()
    test_update_replaces_edges()
    test_removed_note_cleans_tail()
    test_recall_hits_note()
    test_cache_threshold()
    test_dirty_save_only_writes_changed()
    test_reload_if_changed()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
