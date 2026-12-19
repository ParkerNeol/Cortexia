#!/usr/bin/env python3
"""test_graph_partition.py — Phase 5 链图分区数据测试

覆盖：笔记学科领域归类、链尾 domain 字段、链首领域别名、领域迁移计划、
维度迁移规则收紧。

不读写真实 vault 和真实链图：在临时目录里造小笔记库和链图。

运行:
    python tests/test_graph_partition.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_note_import as ni  # noqa: E402
from cortexia_chain import ChainGraph, NOTE_SESSION_PREFIX  # noqa: E402
from cortexia_chain_migrate import (  # noqa: E402
    DOMAIN_ALIAS_PREFIX,
    infer_dimension,
    infer_head_domain,
    plan_domains,
    apply_domains,
)


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write_note(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 学科领域归类
# ---------------------------------------------------------------------------

def test_note_domain_by_folder():
    """笔记按所在目录归到学科领域，未知目录归到"其他"。"""
    cases = {
        "知识/物理光学/2026-06-19-a.md": "光学",
        "知识/物理学/2026-06-19-b.md": "物理",
        "知识/Python/2026-06-19-c.md": "计算机",
        "知识/概率论/2026-06-19-d.md": "数学",
        "知识/模拟电路/2026-06-19-e.md": "电子",
        "知识/某个没人听过的目录/x.md": ni.DOMAIN_OTHER,
    }
    for rel, expected in cases.items():
        got = ni.note_domain(rel)
        assert got == expected, f"{rel}: 期望 {expected}，实际 {got}"
    print("  [OK] 笔记按目录归领域\n")


def test_load_note_carries_domain():
    """load_note 返回 domain 字段。"""
    root = _tmp()
    path = _write_note(root, "知识/物理学/2026-06-20-x.md",
                       "---\ntags: [热学]\n---\n\n热力学第二定律。\n")
    note = ni.load_note(path, root)
    assert note["domain"] == "物理", note["domain"]
    print("  [OK] load_note 带领域\n")


def test_body_date_fallback():
    """文件名没有日期时，从正文"创建时间:"行取日期，而不是 mtime。"""
    root = _tmp()
    path = _write_note(root, "知识/数学/无日期笔记.md",
                       "---\ntags: [数学]\n---\n\n创建时间: 2025-03-14\n\n内容。\n")
    note = ni.load_note(path, root)
    assert note["created_at"].startswith("2025-03-14"), note["created_at"]
    print("  [OK] 正文日期兜底\n")


# ---------------------------------------------------------------------------
# 链图数据：链尾 domain
# ---------------------------------------------------------------------------

def test_tail_domain_persists():
    """add_project(domain=...) 写入并在重新加载后保留。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    tid = cg.add_project(["光学"], NOTE_SESSION_PREFIX + "知识/光学/a.md",
                         "a", "x", source_path="知识/光学/a.md", domain="光学")
    assert cg.tails[tid].domain == "光学"

    reloaded = ChainGraph(data_dir)
    assert reloaded.tails[tid].domain == "光学", reloaded.tails[tid].domain
    print("  [OK] 链尾领域持久化\n")


def test_tail_domain_omitted_when_empty():
    """会话链尾没有领域时不写 domain 字段，保持旧格式。"""
    cg = ChainGraph(_tmp())
    tid = cg.add_project(["Git"], "s1", "git", "x")
    assert "domain" not in cg.tails[tid].to_dict()
    print("  [OK] 空领域不落盘\n")


# ---------------------------------------------------------------------------
# 链首领域别名 + 迁移
# ---------------------------------------------------------------------------

def test_head_domain_inference():
    """链首领域 = 它连接的笔记链尾里占多数的领域。"""
    cg = ChainGraph(_tmp())
    for i in range(3):
        cg.add_project(["傅里叶变换"], NOTE_SESSION_PREFIX + f"知识/数学/{i}.md",
                       f"m{i}", "x", source_path=f"知识/数学/{i}.md",
                       domain="数学", autosave=False)
    cg.add_project(["傅里叶变换"], NOTE_SESSION_PREFIX + "知识/物理学/p.md",
                   "p", "x", source_path="知识/物理学/p.md", domain="物理",
                   autosave=False)
    hid = next(h.id for h in cg.heads.values() if h.keyword == "傅里叶变换")
    assert infer_head_domain(cg, hid) == "数学"
    print("  [OK] 链首领域推断\n")


def test_head_domain_min_coverage():
    """主导领域占比不足时不认领，避免跨领域通用标签被硬塞进一个分区。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["通用标签"], NOTE_SESSION_PREFIX + "知识/数学/1.md", "a", "x",
                   source_path="知识/数学/1.md", domain="数学", autosave=False)
    cg.add_project(["通用标签"], NOTE_SESSION_PREFIX + "知识/物理学/2.md", "b", "x",
                   source_path="知识/物理学/2.md", domain="物理", autosave=False)
    cg.add_project(["通用标签"], NOTE_SESSION_PREFIX + "知识/某目录/3.md", "c", "x",
                   source_path="知识/某目录/3.md", domain=ni.DOMAIN_OTHER,
                   autosave=False)
    hid = next(h.id for h in cg.heads.values() if h.keyword == "通用标签")
    assert infer_head_domain(cg, hid) == ""
    print("  [OK] 领域最小占比\n")


def test_plan_and_apply_domains():
    """领域迁移计划只动 knowledge 链首，apply 后写进 "领域:xx" 别名。"""
    cg = ChainGraph(_tmp())
    for i in range(3):
        cg.add_project(["Python"], NOTE_SESSION_PREFIX + f"知识/Python/{i}.md",
                       f"p{i}", "x", source_path=f"知识/Python/{i}.md",
                       domain="计算机", autosave=False)
    cg.add_project(["焦虑"], "s1", "emotion", "x", dimension="emotion",
                   autosave=False)
    cg.save()

    plan = plan_domains(cg)
    assert len(plan) == 1, f"只有 knowledge 链首该被标注，实际 {len(plan)}"
    assert plan[0]["domain"] == "计算机"

    changed = apply_domains(cg, plan)
    assert changed == 1
    python_head = next(h for h in cg.heads.values() if h.keyword == "Python")
    assert DOMAIN_ALIAS_PREFIX + "计算机" in python_head.aliases, python_head.aliases

    # 再跑一遍不应产生新计划
    assert plan_domains(cg) == []
    print("  [OK] 领域迁移计划与执行\n")


def test_domain_alias_does_not_break_recall():
    """领域别名不会让召回把 "计算机" 之类的词误命中到所有该领域链首。"""
    cg = ChainGraph(_tmp())
    tid = cg.add_project(["Python"], NOTE_SESSION_PREFIX + "知识/Python/a.md",
                         "a", "x", source_path="知识/Python/a.md",
                         domain="计算机", autosave=False)
    hid = next(h.id for h in cg.heads.values() if h.keyword == "Python")
    cg.set_head_aliases(hid, [DOMAIN_ALIAS_PREFIX + "计算机"])
    cg.save()

    assert cg.recall(["Python"], min_confidence=0.1, diffuse=False)
    assert cg.recall(["计算机"], min_confidence=0.1, diffuse=False) == []
    assert cg.recall(["领域"], min_confidence=0.1, diffuse=False) == []
    assert tid in cg.tails
    print("  [OK] 领域别名不污染召回\n")


# ---------------------------------------------------------------------------
# 维度迁移规则收紧（回归）
# ---------------------------------------------------------------------------

def test_migrate_rules_not_too_greedy():
    """弱特征词只在关键词以它结尾时生效，避免 "目标检测"→values 这类误判。"""
    cases = {
        "目标检测": "knowledge",
        "认知地形": "knowledge",
        "矩阵选择": "knowledge",
        "历史记录": "knowledge",
        "关系数据库": "knowledge",
        "运动控制": "knowledge",
        "学习目标": "values",
        "项目复盘": "decision",
        "睡眠质量": "body",
        "人际关系": "social",
    }
    for kw, expected in cases.items():
        got = infer_dimension(kw)
        assert got == expected, f"{kw}: 期望 {expected}，实际 {got}"
    print("  [OK] 迁移规则不误判\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  Phase 5 链图分区数据 — 单元测试")
    print("=" * 50)
    print()

    test_note_domain_by_folder()
    test_load_note_carries_domain()
    test_body_date_fallback()
    test_tail_domain_persists()
    test_tail_domain_omitted_when_empty()
    test_head_domain_inference()
    test_head_domain_min_coverage()
    test_plan_and_apply_domains()
    test_domain_alias_does_not_break_recall()
    test_migrate_rules_not_too_greedy()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
