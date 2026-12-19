#!/usr/bin/env python3
"""test_recall.py — Phase 4 召回算法测试

覆盖：分词、别名扩展、覆盖率+精确度打分、引力扩散、脉线自动产生。
不依赖真实 LLM 和真实链图，全部写入临时目录。

运行:
    python tests/test_recall.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_chain import (
    ChainGraph,
    RECALL_COVERAGE_WEIGHT,
    RECALL_PRECISION_WEIGHT,
    GRAVITY_DIFFUSION_MIN_SHARED,
)
from cortexia_note_search import query_tokens, content_tokens


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


# ---------------------------------------------------------------------------
# 分词
# ---------------------------------------------------------------------------

def test_query_tokens_strips_stopwords():
    """查询分词切掉虚词，长实词段保留整段。"""
    toks = query_tokens("transformer 注意力机制怎么实现")
    assert "transformer" in toks
    assert "注意力机制" in toks
    # 虚词不该作为独立 token
    assert "怎么" not in toks
    # 跨词边界的碎片不该出现
    assert "么实" not in toks
    assert "制怎" not in toks
    print("  [OK] 查询分词去虚词\n")


def test_query_tokens_mixed_term():
    """中英混排复合词整体保留（PN结）。"""
    toks = query_tokens("PN结 正向偏置")
    assert "pn结" in toks
    assert "偏置" in toks
    print("  [OK] 中英混排复合词\n")


def test_content_tokens_no_fragments():
    """content_tokens 不返回长词切出来的二元组碎片。"""
    ck = content_tokens("傅里叶变换")
    assert "傅里叶变换" in ck
    # 碎片不该计入分母
    assert "傅里" not in ck
    assert "里叶" not in ck
    print("  [OK] content_tokens 不含碎片\n")


# ---------------------------------------------------------------------------
# 打分
# ---------------------------------------------------------------------------

def test_recall_scoring_formula():
    """打分 = 0.7*覆盖率 + 0.3*精确度^2（加少量微调）。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["Git", "Rebase"], "s1", "git rebase", "x")
    cg.add_project(["Git", "分支"], "s2", "git 分支", "x")
    results = cg.recall(["git", "rebase"], top_k=5, min_confidence=0.1,
                        content_keywords=["git", "rebase"], diffuse=False)
    assert results, "应召回结果"
    top = results[0]
    assert top["tail"].title == "git rebase", f"应排第一，实际 {top['tail'].title}"
    assert top["shared_heads"] == 2
    print("  [OK] 打分公式与排序\n")


def test_precision_favors_focused_tail():
    """同样命中 2 个链首，链首更少的链尾更聚焦。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["光学", "像差"], "s1", "像差", "x")            # own=2
    cg.add_project(["光学", "像差", "zernike", "波前", "干涉"],
                   "s2", "zernike 综合", "x")                       # own=5
    results = cg.recall(["光学", "像差"], top_k=5, min_confidence=0.1,
                        content_keywords=["光学", "像差"], diffuse=False)
    assert results[0]["tail"].title == "像差", f"应排第一，实际 {results[0]['tail'].title}"
    print("  [OK] 精确度偏向聚焦链尾\n")


def test_partial_match_penalized():
    """多词查询里只命中一个词的链尾被降权。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["光学", "像差"], "s1", "同时命中", "x")
    cg.add_project(["光学"], "s2", "只命中光学", "x")
    results = cg.recall(["光学", "像差"], top_k=5, min_confidence=0.1,
                        content_keywords=["光学", "像差"], diffuse=False)
    titles = [r["tail"].title for r in results]
    assert titles[0] == "同时命中"
    full = next(r for r in results if r["tail"].title == "同时命中")
    partial = next(r for r in results if r["tail"].title == "只命中光学")
    assert full["score"] > partial["score"]
    print("  [OK] 部分命中降权\n")


def test_long_term_split_into_bigrams():
    """长词在链图里不存在时，拆二元组计入分母。"""
    cg = ChainGraph(_tmp())
    # 链图里只有"光学"和"像差"，没有"光学像差"
    cg.add_project(["光学", "像差"], "s1", "像差笔记", "x")
    cg.add_project(["光学"], "s2", "纯光学", "x")
    # 查询"光学像差"：长词不存在，拆成 光学+像差，分母应为 2
    results = cg.recall(
        query_tokens("光学像差"), top_k=5, min_confidence=0.1,
        content_keywords=content_tokens("光学像差"), diffuse=False,
    )
    assert results, "应召回结果"
    assert results[0]["tail"].title == "像差笔记", \
        f"同时命中两个词的应排第一，实际 {results[0]['tail'].title}"
    print("  [OK] 长词拆二元组\n")


def test_two_char_cjk_head_substring():
    """2 字中文实词能子串命中更长的链首（减脂 -> 减脂餐）。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["减脂餐"], "s1", "减脂餐笔记", "x")
    results = cg.recall(["减脂"], top_k=5, min_confidence=0.1,
                        content_keywords=["减脂"], diffuse=False)
    assert results, "2 字中文链首应能子串命中"
    assert results[0]["tail"].title == "减脂餐笔记"
    print("  [OK] 2 字中文子串命中\n")


def test_short_ascii_head_not_substring():
    """2 字 ASCII 链首不做子串匹配，避免 mqtt 命中 Qt。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["Qt"], "s1", "Qt 笔记", "x")
    results = cg.recall(["mqtt"], top_k=5, min_confidence=0.1,
                        content_keywords=["mqtt"], diffuse=False)
    assert not results, f"mqtt 不应命中 Qt，实际 {[r['tail'].title for r in results]}"
    print("  [OK] 短 ASCII 不误伤\n")


def test_score_never_exceeds_one():
    """分数封顶为 1.0。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["A", "B"], "s1", "ab", "x")
    results = cg.recall(["A", "B"], top_k=5, min_confidence=0.0,
                        content_keywords=["A", "B"], diffuse=False)
    for r in results:
        assert r["score"] <= 1.0, f"分数超过 1.0: {r['score']}"
    print("  [OK] 分数封顶\n")


# ---------------------------------------------------------------------------
# 别名
# ---------------------------------------------------------------------------

def test_alias_expansion():
    """查询 token 命中链首别名时，能召回该链首的链尾。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["机器学习"], "s1", "ml", "x")
    hid = next(h.id for h in cg.heads.values() if h.keyword == "机器学习")
    cg.heads[hid].aliases = ["ML", "machine learning"]
    cg.save()

    results = cg.recall(["ml"], top_k=5, min_confidence=0.1, diffuse=False)
    assert results, "别名应能召回"
    assert results[0]["tail"].title == "ml"

    # 关闭别名扩展后召回不到
    results2 = cg.recall(["ml"], top_k=5, min_confidence=0.1,
                         expand_aliases=False, diffuse=False)
    assert not results2, "关闭别名扩展后不应召回"
    print("  [OK] 别名扩展\n")


# ---------------------------------------------------------------------------
# 引力扩散
# ---------------------------------------------------------------------------

def test_gravity_diffusion():
    """直接命中链尾的强引力邻居被扩散召回。"""
    cg = ChainGraph(_tmp())
    # 种子链尾：A B C；查询只给 C，种子直接命中
    cg.add_project(["A", "B", "C"], "s1", "种子", "x")
    # 邻居链尾：与种子共享 A B（引力 2），但自身不含 C，
    # 查询里也没有 A/B，所以只能靠扩散进来
    cg.add_project(["A", "B", "D", "E"], "s2", "邻居", "x")
    # 无关链尾
    cg.add_project(["X", "Y"], "s3", "无关", "x")
    cg.rebuild_cache()

    results = cg.recall(["C"], top_k=10, min_confidence=0.0,
                        content_keywords=["C"], diffuse=True)
    titles = {r["tail"].title: r for r in results}
    assert "种子" in titles, f"种子应直接命中，实际 {list(titles)}"
    assert "邻居" in titles, f"引力邻居应被扩散召回，实际 {list(titles)}"
    assert titles["邻居"]["via_gravity"] is True
    assert "无关" not in titles, "无关链尾不该被召回"
    print("  [OK] 引力扩散\n")


def test_gravity_diffusion_requires_min_shared():
    """共享链首数不足的邻居不被扩散。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["A", "B", "C"], "s1", "种子", "x")
    # 只共享 A（引力 1），低于阈值。查询只给 C，弱邻居不会被直接命中
    cg.add_project(["A", "Z"], "s2", "弱邻居", "x")
    cg.rebuild_cache()

    results = cg.recall(["C"], top_k=10, min_confidence=0.0,
                        content_keywords=["C"], diffuse=True)
    titles = {r["tail"].title for r in results}
    if GRAVITY_DIFFUSION_MIN_SHARED > 1:
        assert "弱邻居" not in titles, "弱邻居不该被扩散"
    print("  [OK] 扩散最小共享阈值\n")


def test_diffusion_disabled():
    """diffuse=False 时不扩散。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["A", "B", "C"], "s1", "种子", "x")
    cg.add_project(["A", "B", "D"], "s2", "邻居", "x")
    cg.rebuild_cache()

    results = cg.recall(["C"], top_k=10, min_confidence=0.0,
                        content_keywords=["C"], diffuse=False)
    titles = {r["tail"].title for r in results}
    assert "邻居" not in titles
    print("  [OK] 关闭扩散\n")


# ---------------------------------------------------------------------------
# 脉线
# ---------------------------------------------------------------------------

def test_pulse_increases_gravity():
    """加脉线后两链尾引力增加。"""
    cg = ChainGraph(_tmp())
    a = cg.add_project(["A"], "s1", "a", "x")
    b = cg.add_project(["B"], "s2", "b", "x")
    before = cg.get_gravity_between(a, b)
    cg.add_pulse(a, b)
    after = cg.get_gravity_between(a, b)
    assert after > before, f"脉线后引力应增加: {before} → {after}"
    print("  [OK] 脉线增加引力\n")


def test_pulse_persists():
    """脉线持久化到磁盘。"""
    data_dir = _tmp()
    cg = ChainGraph(data_dir)
    a = cg.add_project(["A"], "s1", "a", "x")
    b = cg.add_project(["B"], "s2", "b", "x")
    cg.add_pulse(a, b)
    cg.add_pulse(a, b)

    reloaded = ChainGraph(data_dir)
    key = (a, b) if a <= b else (b, a)
    assert reloaded.pulse_lines.get(key) == 2, reloaded.pulse_lines
    print("  [OK] 脉线持久化\n")


# ---------------------------------------------------------------------------
# 维度与 explicit_only 门控（回归）
# ---------------------------------------------------------------------------

def test_explicit_only_still_gated():
    """explicit_only 链首默认不召回，放行后才召回。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["焦虑", "Git"], "s1", "混合", "x")
    hid = next(h.id for h in cg.heads.values() if h.keyword == "焦虑")
    cg.set_head_dimension(hid, "emotion")
    cg.save()

    assert cg.recall(["焦虑"], min_confidence=0.1) == []
    explicit = cg.recall(["焦虑"], min_confidence=0.1, include_explicit_only=True)
    assert len(explicit) == 1
    print("  [OK] explicit_only 门控回归\n")


def test_dimension_filter_still_works():
    """dimensions 过滤仍然生效。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["Git"], "s1", "git", "x", dimension="knowledge")
    cg.add_project(["人际沟通"], "s2", "social", "x", dimension="social")
    assert cg.recall(["Git"], min_confidence=0.1, dimensions=["knowledge"])
    assert cg.recall(["Git"], min_confidence=0.1, dimensions=["social"]) == []
    print("  [OK] 维度过滤回归\n")


def test_idf_rare_head_outranks_common_head():
    """稀有链首比常见链首更有信息量：命中"装饰器"应压过只命中"Python"。"""
    cg = ChainGraph(_tmp())
    # 常见链首 Python 挂 8 篇，稀有链首 装饰器 只挂 1 篇
    for i in range(8):
        cg.add_project(["Python"], f"py{i}", f"python 笔记 {i}", "x")
    cg.add_project(["Python", "装饰器"], "dec", "装饰器详解", "x")
    results = cg.recall(["Python", "装饰器"], top_k=10, min_confidence=0.1,
                        content_keywords=["Python", "装饰器"], diffuse=False)
    assert results[0]["tail"].title == "装饰器详解", (
        f"稀有链首应排第一，实际 {results[0]['tail'].title}")
    print("  [OK] IDF：稀有链首优先\n")


def test_idf_disabled_matches_flat_coverage():
    """关掉 IDF 后覆盖率回到平权口径，分数与旧公式一致。"""
    import cortexia_chain as cc
    cg = ChainGraph(_tmp())
    cg.add_project(["Git", "Rebase"], "s1", "git rebase", "x")
    cg.add_project(["Git", "分支"], "s2", "git 分支", "x")
    saved = cc.RECALL_IDF_ENABLED
    try:
        cc.RECALL_IDF_ENABLED = False
        results = cg.recall(["git", "rebase"], top_k=5, min_confidence=0.1,
                            content_keywords=["git", "rebase"], diffuse=False)
    finally:
        cc.RECALL_IDF_ENABLED = saved
    top = results[0]
    assert top["tail"].title == "git rebase"
    assert abs(top["coverage"] - 1.0) < 1e-6, f"平权覆盖率应为 1，实际 {top['coverage']}"
    print("  [OK] IDF 开关：关闭后回到平权口径\n")


def test_idf_coverage_stays_in_range():
    """IDF 加权后 coverage 仍在 [0, 1]，score 不超过 1。"""
    cg = ChainGraph(_tmp())
    cg.add_project(["光学", "像差"], "s1", "像差", "x")
    cg.add_project(["光学"], "s2", "光学", "x")
    results = cg.recall(["光学", "像差"], top_k=5, min_confidence=0.0,
                        content_keywords=["光学", "像差"], diffuse=False)
    for r in results:
        assert 0.0 <= r["coverage"] <= 1.0, f"coverage 越界 {r['coverage']}"
        assert r["score"] <= 1.0, f"score 越界 {r['score']}"
    print("  [OK] IDF：coverage / score 不越界\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  Phase 4 召回算法 — 单元测试")
    print("=" * 50)
    print()

    test_query_tokens_strips_stopwords()
    test_query_tokens_mixed_term()
    test_content_tokens_no_fragments()
    test_recall_scoring_formula()
    test_precision_favors_focused_tail()
    test_partial_match_penalized()
    test_long_term_split_into_bigrams()
    test_two_char_cjk_head_substring()
    test_short_ascii_head_not_substring()
    test_score_never_exceeds_one()
    test_alias_expansion()
    test_gravity_diffusion()
    test_gravity_diffusion_requires_min_shared()
    test_diffusion_disabled()
    test_pulse_increases_gravity()
    test_pulse_persists()
    test_explicit_only_still_gated()
    test_dimension_filter_still_works()
    test_idf_rare_head_outranks_common_head()
    test_idf_disabled_matches_flat_coverage()
    test_idf_coverage_stays_in_range()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
