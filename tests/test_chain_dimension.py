#!/usr/bin/env python3
"""test_chain_dimension.py — 链首维度与召回策略测试

不依赖真实 LLM、不读写真实链图，全部写入临时目录。

运行:
    python tests/test_chain_dimension.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_chain import (
    ChainGraph,
    ChainHead,
    DIMENSIONS,
    DEFAULT_DIMENSION,
    normalize_dimension,
    normalize_recall_policy,
    default_recall_policy,
)
from cortexia_chain_migrate import infer_dimension, plan_migration, apply_migration


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def test_head_defaults():
    """新链首默认 knowledge / auto。"""
    head = ChainHead("h_1", "MQTT")
    assert head.dimension == "knowledge"
    assert head.recall_policy == "auto"
    print("  [OK] 链首默认维度与召回策略\n")


def test_old_data_backward_compat():
    """旧 heads.json 没有 dimension / recall_policy 字段，加载时补默认值。"""
    head = ChainHead.from_dict({
        "id": "h_old",
        "keyword": "Transformer",
        "aliases": [],
        "created_at": "2026-06-01T00:00:00",
        "updated_at": "2026-06-01T00:00:00",
    })
    assert head.dimension == DEFAULT_DIMENSION
    assert head.recall_policy == "auto"
    # 往返序列化后字段仍在
    again = ChainHead.from_dict(head.to_dict())
    assert again.dimension == head.dimension
    assert again.recall_policy == head.recall_policy
    print("  [OK] 旧数据向后兼容\n")


def test_normalize_invalid():
    """非法维度回退到默认值；emotion 默认 explicit_only。"""
    assert normalize_dimension("nonsense") == DEFAULT_DIMENSION
    assert normalize_dimension(None) == DEFAULT_DIMENSION
    assert normalize_dimension("emotion") == "emotion"
    assert default_recall_policy("emotion") == "explicit_only"
    assert default_recall_policy("knowledge") == "auto"
    assert normalize_recall_policy("bogus", "emotion") == "explicit_only"
    assert normalize_recall_policy("explicit_only", "knowledge") == "explicit_only"
    print("  [OK] 维度与策略规整\n")


def test_add_project_dimension():
    """add_project 把维度传给新建链首；已存在的链首保持原维度。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["焦虑"], "s1", "情绪记录", "摘要", dimension="emotion")
    head = next(h for h in cg.heads.values() if h.keyword == "焦虑")
    assert head.dimension == "emotion"
    assert head.recall_policy == "explicit_only"

    # 同一关键词再以别的维度添加 → 不改已有链首的维度
    cg.add_project(["焦虑", "Git"], "s2", "另一个", "摘要", dimension="knowledge")
    head = next(h for h in cg.heads.values() if h.keyword == "焦虑")
    assert head.dimension == "emotion", "已存在的链首不应被改维度"
    git_head = next(h for h in cg.heads.values() if h.keyword == "Git")
    assert git_head.dimension == "knowledge"
    print("  [OK] add_project 维度传递与稳定性\n")


def test_explicit_only_not_recalled():
    """explicit_only 链首默认不参与召回，显式放行后才召回。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["焦虑", "Git"], "s1", "混合", "摘要", dimension="knowledge")
    # 手动把焦虑挪到 emotion
    hid = next(h.id for h in cg.heads.values() if h.keyword == "焦虑")
    cg.set_head_dimension(hid, "emotion")
    cg.save()

    default_results = cg.recall(["焦虑"], min_confidence=0.1)
    assert default_results == [], f"explicit_only 不应被自动召回: {default_results}"

    explicit = cg.recall(["焦虑"], min_confidence=0.1, include_explicit_only=True)
    assert len(explicit) == 1
    assert explicit[0]["matched_dimensions"] == ["emotion"]
    print("  [OK] explicit_only 召回门控\n")


def test_dimension_filter():
    """dimensions 参数限定召回范围。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["Git", "版本控制"], "s1", "Git 笔记", "摘要", dimension="knowledge")
    cg.add_project(["人际沟通"], "s2", "社交", "摘要", dimension="social")

    assert cg.recall(["Git"], min_confidence=0.1, dimensions=["knowledge"])
    assert cg.recall(["Git"], min_confidence=0.1, dimensions=["social"]) == []
    print("  [OK] 维度过滤召回\n")


def test_dimension_stats():
    """dimension_stats 统计各维度链首/链尾/边。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["Git", "Python"], "s1", "知识", "摘要", dimension="knowledge")
    cg.add_project(["人际沟通"], "s2", "社交", "摘要", dimension="social")
    stats = cg.dimension_stats()
    assert stats["knowledge"]["heads"] == 2
    assert stats["knowledge"]["tails"] == 1
    assert stats["social"]["heads"] == 1
    assert stats["emotion"]["heads"] == 0
    assert set(stats.keys()) == set(DIMENSIONS.keys())
    print("  [OK] 维度统计\n")


def test_migrate_rules():
    """迁移规则：明显属于其他维度的关键词被正确归类。"""
    cases = {
        "焦虑": "emotion",
        "人际关系": "social",
        "项目复盘": "decision",
        "睡眠质量": "body",
        "Cortexia项目": "project",
        "价值观": "values",
        "Git": "knowledge",
        "Transformer": "knowledge",
    }
    for kw, expected in cases.items():
        got = infer_dimension(kw)
        assert got == expected, f"{kw}: 期望 {expected}，实际 {got}"
    print("  [OK] 迁移规则\n")


def test_migrate_apply():
    """迁移脚本：预览不改数据，apply 后写入且 emotion 自动转 explicit_only。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    cg.add_project(["焦虑", "Git", "人际关系"], "s1", "测试", "摘要")

    plan = plan_migration(cg)
    assert len(plan) == 2, f"应迁移 2 个（焦虑、人际关系），实际 {len(plan)}"
    # 预览不改数据
    assert all(h.dimension == "knowledge" for h in cg.heads.values())

    changed = apply_migration(cg, plan)
    assert changed == 2

    reloaded = ChainGraph(data_dir)
    dims = {h.keyword: h.dimension for h in reloaded.heads.values()}
    assert dims["焦虑"] == "emotion"
    assert dims["人际关系"] == "social"
    assert dims["Git"] == "knowledge"
    anxiety = next(h for h in reloaded.heads.values() if h.keyword == "焦虑")
    assert anxiety.recall_policy == "explicit_only"
    print("  [OK] 迁移执行与持久化\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  链首维度 — 单元测试")
    print("=" * 50)
    print()

    test_head_defaults()
    test_old_data_backward_compat()
    test_normalize_invalid()
    test_add_project_dimension()
    test_explicit_only_not_recalled()
    test_dimension_filter()
    test_dimension_stats()
    test_migrate_rules()
    test_migrate_apply()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
