#!/usr/bin/env python3
"""test_chain.py — 链图去重与幂等添加测试

不依赖真实 LLM，全部写入临时目录。

运行:
    python tests/test_chain.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_chain import ChainGraph
from cortexia_chain_repair import (
    find_duplicate_groups,
    choose_keeper,
    merge_group,
    clean_orphans,
    apply_repairs,
)


def _name() -> Path:
    return Path(__import__("uuid").uuid4().hex[:8])


def test_add_project_idempotent(tmp_path: Path):
    """同一会话重复添加相同标题+摘要 → 复用链尾并合并链首。"""
    cg = ChainGraph(tmp_path / _name())
    a = cg.add_project(["MQTT", "ESP32"], "s1", "智能家居", "摘要")
    b = cg.add_project(["MQTT", "传感器"], "s1", "智能家居", "摘要")

    assert a == b, f"应复用同一链尾，得到 {a} 和 {b}"
    assert len(cg.tails) == 1
    assert len(cg.get_heads_for_tail(a)) == 3
    print("  [OK] add_project 幂等\n")


def test_same_title_merges_despite_summary(tmp_path: Path):
    """同一会话标题相同、摘要不同 → 仍是同一条链尾（重新提取会换措辞）。"""
    cg = ChainGraph(tmp_path / _name())
    a = cg.add_project(["MQTT"], "s1", "项目", "摘要A")
    b = cg.add_project(["ESP32"], "s1", "项目", "摘要B")
    assert a == b, f"同会话同标题应复用，得到 {a} 和 {b}"
    assert len(cg.tails) == 1
    assert len(cg.get_heads_for_tail(a)) == 2
    # 同会话但标题不同 → 不同链尾
    c = cg.add_project(["传感器"], "s1", "另一个项目", "摘要C")
    assert c != a
    assert len(cg.tails) == 2
    print("  [OK] 同会话按标题判重\n")


def test_data_dir_isolation(tmp_path: Path):
    """ChainGraph(data_dir) 的读写必须限制在该目录内。"""
    data_dir = tmp_path / _name()
    cg = ChainGraph(data_dir)
    cg.add_project(["Git"], "s1", "版本控制", "学习 Git")

    for name in ("heads.json", "tails.json", "head_to_tail.json", "cache.json"):
        assert (data_dir / name).exists(), f"缺少 {name}"

    reloaded = ChainGraph(data_dir)
    assert len(reloaded.tails) == 1
    print("  [OK] 数据目录隔离\n")


def test_repair_merges_duplicates(tmp_path: Path):
    """不同会话产生同标题同摘要 → 修复工具合并为一条，并真正落盘。"""
    data_dir = tmp_path / _name()
    cg = ChainGraph(data_dir)
    cg.add_project(["MQTT", "ESP32"], "s1", "智能家居", "摘要")
    cg.add_project(["MQTT", "传感器"], "s2", "智能家居", "摘要")

    groups = find_duplicate_groups(cg)
    assert len(groups) == 1, f"应识别出 1 组重复，实际 {len(groups)}"

    tids = next(iter(groups.values()))
    keeper = choose_keeper(cg, tids)
    apply_repairs(cg, groups)

    # save(force=True) 必须把链尾/边写进磁盘，而不只是缓存
    reloaded = ChainGraph(data_dir)
    assert len(reloaded.tails) == 1, "合并结果应已落盘"
    assert len(reloaded.get_heads_for_tail(keeper)) == 3
    assert all(keeper in tids for tids in reloaded.head_to_tail.values() if tids)
    print("  [OK] 重复链尾合并并落盘\n")


def test_cluster_hint_and_hygiene(tmp_path: Path):
    """hub 只做同簇提示，不参与引力/相关度/精确打分。"""
    import cortexia_hubs as hubs

    orig_items = hubs.classify_items
    orig_query = hubs.classify_query
    # 测试环境默认关 LLM，这里模拟分类器
    hubs.classify_items = lambda items, store=None, persist=True: {
        str(i["id"]): ["身体"] for i in items}
    hubs.classify_query = lambda text, store=None: (
        ["身体"] if ("鸡胸" in text or "蔬菜" in text) else [])

    try:
        cg = ChainGraph(tmp_path / _name())
        a = cg.add_project(["减脂", "鸡胸肉"], "s1", "减脂饮食与健康管理", "摘要")
        b = cg.add_project(["鱼油", "补剂"], "s2", "学生党补剂选购", "摘要")

        hubs_set = cg.hub_head_ids()
        assert hubs_set, "会话链尾应自动归到某个簇"

        # 两条链尾词面零重叠，但同簇提示应能互相看到
        titles = cg.cluster_titles("我今天吃了鸡胸肉和蔬菜")
        assert "学生党补剂选购" in titles, titles
        assert "学生党补剂选购" in cg.cluster_context("鸡胸肉 蔬菜")

        # hub 不能污染引力/相关度缓存
        assert cg.get_gravity_between(a, b) == 0, "hub 边不应算进引力"
        for key in cg.relevance:
            for hid in hubs_set:
                assert hid not in key, "hub 不应出现在相关度缓存里"

        # 精确召回不能靠 hub 虚增
        direct = cg.recall(["鸡胸肉"], top_k=5, min_confidence=0.2)
        assert direct, "词面命中应正常召回"
        for r in direct:
            assert all(not cg.is_hub(h) for h in r["matched_head_ids"]), \
                "hub 不应出现在精确召回结果里"
        # 只命中簇名的泛词不能铺满精确结果
        assert cg.recall(["身体"], top_k=5, min_confidence=0.2) == []
        # 精确命中与簇名混合时，簇成员不能挤进来
        mixed = cg.recall(["鸡胸肉", "身体"], top_k=5, min_confidence=0.2)
        mixed_titles = [r["tail"].title for r in mixed]
        assert "减脂饮食与健康管理" in mixed_titles, mixed_titles
        assert "学生党补剂选购" not in mixed_titles, \
            "只靠簇名命中的成员不应进入精确召回"

        # 可逆回滚
        assert cg.clear_hubs() == len(hubs_set)
        assert cg.cluster_titles("鸡胸肉 蔬菜") == []
    finally:
        hubs.classify_items = orig_items
        hubs.classify_query = orig_query
    print("  [OK] 簇提示与缓存隔离\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  链图 — 去重与幂等测试")
    print("=" * 50)
    print()

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str)
        test_add_project_idempotent(tmp_path)
        test_same_title_merges_despite_summary(tmp_path)
        test_data_dir_isolation(tmp_path)
        test_repair_merges_duplicates(tmp_path)
        test_cluster_hint_and_hygiene(tmp_path)

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
