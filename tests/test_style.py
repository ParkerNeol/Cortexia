#!/usr/bin/env python3
"""test_style.py — 沟通层（M3）单元测试

覆盖：档位判定、各禁止项检查、style.md 覆盖、重写流程、违规日志。
不调真实 LLM。

运行:
    python tests/test_style.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_style as st


def test_resolve_level():
    """档位判定：产出物→L3，问题→L2，闲聊→L1。"""
    assert st.resolve_level("帮我写一个函数") == "l3"
    assert st.resolve_level("帮我生成一份文档") == "l3"
    assert st.resolve_level("为什么 Python 比 C 慢") == "l2"
    assert st.resolve_level("这两个哪个好") == "l2"
    assert st.resolve_level("好的") == "l1"
    assert st.resolve_level("嗯") == "l1"
    print("  [OK] 档位判定\n")


def test_check_length():
    """长度超限。"""
    long_l1 = "这是一句很长的话" * 10
    assert any(p.startswith("length") for p in st.check_answer(long_l1, "好的", "l1"))
    assert not any(p.startswith("length") for p in st.check_answer("短", "好的", "l1"))
    # L3 不设上限
    assert not any(p.startswith("length") for p in st.check_answer(long_l1, "帮我写", "l3"))
    print("  [OK] 长度检查\n")


def test_check_filler_and_closing():
    """垫场开头、结尾总结。"""
    assert "filler_opening" in st.check_answer("这是个好问题，答案是 42。", "问题", "l2")
    assert "closing_summary" in st.check_answer("答案是 42。总之就是这样。", "问题", "l2")
    assert not st.check_answer("答案是 42。", "问题", "l2")
    print("  [OK] 垫场与结尾\n")


def test_check_emoji_and_restate():
    """emoji、复述用户。"""
    assert "emoji_by_default" in st.check_answer("好的 😀", "好的", "l1")
    # 复述：回答开头和提问高度重合
    msg = "我想知道怎么提高睡眠质量"
    ans = "我想知道怎么提高睡眠质量。答案是..."
    assert "restate_user_message" in st.check_answer(ans, msg, "l2")
    print("  [OK] emoji 与复述\n")


def test_unsolicited_only_low_level():
    """未问的建议只在 L1/L2 检查，L3 不查。"""
    ans = "答案是 42。你还可以试试别的方法。"
    assert "unsolicited_next_step" in st.check_answer(ans, "问题", "l2")
    assert "unsolicited_next_step" not in st.check_answer(ans, "帮我写", "l3")
    print("  [OK] 未问建议分档\n")


def test_strict_false_skips_length():
    """strict=False 跳过长度和未问建议（工具路径）。"""
    long = "代码" * 200 + "。你还可以改进。"
    probs = st.check_answer(long, "问题", "l1", strict=False)
    assert not any(p.startswith("length") for p in probs)
    assert "unsolicited_next_step" not in probs
    print("  [OK] strict=False\n")


def test_style_md_override():
    """style.md 能覆盖长度上限和禁止项开关。"""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "memory").mkdir()
    (tmp / "memory" / "style.md").write_text(
        "response_levels:\n  l1: 5\n  l2: 300\n  l3: null\n"
        "banned:\n  emoji_by_default: false\n",
        encoding="utf-8",
    )
    st._STYLE_CACHE.clear()
    # l1 上限改成 5
    assert any(p.startswith("length") for p in
               st.check_answer("一二三四五六", "好的", "l1", vault_dir=tmp))
    # emoji 检查关掉
    assert "emoji_by_default" not in st.check_answer("好 😀", "好的", "l1", vault_dir=tmp)
    st._STYLE_CACHE.clear()
    print("  [OK] style.md 覆盖\n")


def test_post_check_rewrite():
    """命中就重写一次，重写结果替换原文。"""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "memory").mkdir()

    def fake_rewrite(answer, problems, level):
        return "改写后的回答。"

    out = st.post_check(tmp, "这是个好问题，答案是 42。", "问题", "l2", fake_rewrite)
    assert out == "改写后的回答。"
    # 日志记了一条
    log = (tmp / "memory" / "style-violations.log").read_text(encoding="utf-8")
    assert "filler_opening" in log
    print("  [OK] 重写流程\n")


def test_post_check_rewrite_fails():
    """重写失败时保留原回答，仍记日志。"""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "memory").mkdir()

    def bad_rewrite(answer, problems, level):
        raise RuntimeError("LLM 挂了")

    original = "这是个好问题，答案是 42。"
    out = st.post_check(tmp, original, "问题", "l2", bad_rewrite)
    assert out == original
    log = (tmp / "memory" / "style-violations.log").read_text(encoding="utf-8")
    assert '"rewritten": false' in log
    print("  [OK] 重写失败保留原文\n")


def test_compliant_passes_through():
    """合规回答原样返回，不触发重写。"""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "memory").mkdir()
    called = {"n": 0}

    def rewrite(answer, problems, level):
        called["n"] += 1
        return "不该被调用"

    out = st.post_check(tmp, "答案是 42。", "问题", "l2", rewrite)
    assert out == "答案是 42。"
    assert called["n"] == 0
    print("  [OK] 合规放行\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  沟通层 — 单元测试")
    print("=" * 50)
    print()

    test_resolve_level()
    test_check_length()
    test_check_filler_and_closing()
    test_check_emoji_and_restate()
    test_unsolicited_only_low_level()
    test_strict_false_skips_length()
    test_style_md_override()
    test_post_check_rewrite()
    test_post_check_rewrite_fails()
    test_compliant_passes_through()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
