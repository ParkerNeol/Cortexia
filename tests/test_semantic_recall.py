#!/usr/bin/env python3
"""test_semantic_recall.py — 语义召回测试

不调真实 LLM：用假的 call_llm 返回固定编号，验证目录构造、编号解析、
新话题判定、上下文格式化。

运行:
    python tests/test_semantic_recall.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_semantic_recall import (
    is_new_topic,
    select_tails,
    format_context,
    _parse_ids,
    _build_catalog,
)


class FakeTail:
    def __init__(self, title, summary=""):
        self.title = title
        self.summary = summary


def test_parse_ids_variants():
    assert _parse_ids("[44,60]", 100) == [44, 60]
    assert _parse_ids("```json\n[3, 17]\n```", 100) == [3, 17]
    assert _parse_ids("[5,999]", 10) == [5]          # 越界丢弃
    assert _parse_ids("[]", 10) == []
    assert _parse_ids("没有相关", 10) == []
    assert _parse_ids("[3,3,3]", 10) == [3]          # 去重
    print("  [OK] 编号解析\n")


def test_catalog_sorted_and_indexed():
    tails = [FakeTail("B", "第二"), FakeTail("A", "第一")]
    catalog, ordered = _build_catalog(tails)
    assert ordered[0].title == "A"                   # 按标题排序
    assert "0. A" in catalog
    assert "1. B" in catalog
    print("  [OK] 目录按标题排序并编号\n")


def test_select_tails_uses_llm_choice():
    tails = [FakeTail("前女友情感复盘"), FakeTail("减脂饮食"), FakeTail("Cortexia 架构")]

    def fake_llm(system, user):
        # 目录按标题排序：Cortexia 架构(0) / 减脂饮食(1) / 前女友情感复盘(2)
        return "[2]"

    picked = select_tails("想前女友啊", tails, fake_llm)
    assert len(picked) == 1
    assert picked[0].title == "前女友情感复盘"
    print("  [OK] 按 LLM 选择返回链尾\n")


def test_select_tails_handles_llm_error():
    tails = [FakeTail("任意")]

    def bad_llm(system, user):
        return "ERROR: backend down"

    assert select_tails("问题", tails, bad_llm) == []
    print("  [OK] LLM 失败返回空\n")


def test_select_tails_empty_input():
    assert select_tails("", [FakeTail("x")], lambda s, u: "[0]") == []
    assert select_tails("问题", [], lambda s, u: "[0]") == []
    print("  [OK] 空输入返回空\n")


def test_is_new_topic():
    assert is_new_topic("想前女友啊", "", 0) is True            # 首轮
    assert is_new_topic("想前女友啊", "减脂怎么吃", 0, now=1000) is True   # 隔很久
    assert is_new_topic("减脂怎么安排饮食", "减脂怎么吃", 0, now=10) is False  # 同话题
    assert is_new_topic("帮我看看Cortexia的召回机制", "减脂怎么安排饮食", 0, now=10) is True  # 切换
    # 短追问不单独触发
    assert is_new_topic("想她这个人", "想前女友啊", 0, now=10) is False
    print("  [OK] 新话题判定\n")


def test_format_context():
    text = format_context([FakeTail("前女友情感复盘", "以INTJ框架复盘情感经历")])
    assert "前女友情感复盘" in text
    assert "以INTJ框架复盘情感经历" in text
    assert format_context([]) == ""
    print("  [OK] 上下文格式化\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  语义召回 — 单元测试")
    print("=" * 50)
    print()
    test_parse_ids_variants()
    test_catalog_sorted_and_indexed()
    test_select_tails_uses_llm_choice()
    test_select_tails_handles_llm_error()
    test_select_tails_empty_input()
    test_is_new_topic()
    test_format_context()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
