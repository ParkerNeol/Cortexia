#!/usr/bin/env python3
"""test_task_intent.py — 硬件流程意图判定（LLM 主路径 + 确定性兜底）

覆盖：
- LLM 可用时按 LLM 的布尔结果判定，包括关键词表漏掉的「锂电池555呼吸灯板」
- LLM 关闭/失败时退回确定性兜底，原有行为不变
- “继续 + 上下文中出现硬件设计”被 LLM 判为硬件流程
- 纯知识问答不被误判
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_llm_ops as llm_ops
import cortexia_task_intent as intent


def _patch_llm(result):
    orig_enabled = llm_ops.enabled
    orig_call = llm_ops.call_operation_json
    llm_ops.enabled = lambda: True
    llm_ops.call_operation_json = lambda key, system, user, **kw: result
    return orig_enabled, orig_call


def _restore(orig):
    llm_ops.enabled, llm_ops.call_operation_json = orig


def test_llm_true_overrides_missing_keyword():
    intent.reset_cache()
    orig = _patch_llm({"hardware_design": True})
    try:
        assert intent.is_hardware_design_task("做一块锂电池供电的555呼吸灯板，要type-c供电")
    finally:
        _restore(orig)
    print("  [OK] LLM 判 true（关键词表漏掉的灯板/锂电/供电）")


def test_llm_false_for_knowledge_question():
    intent.reset_cache()
    orig = _patch_llm({"hardware_design": False})
    try:
        assert not intent.is_hardware_design_task("DCDC 的纹波怎么算？")
        assert not intent.is_hardware_design_task("设计一个PCB时候要注意什么？")
    finally:
        _restore(orig)
    print("  [OK] LLM 判 false 不被硬编码词表误判")


def test_llm_true_for_continuation():
    intent.reset_cache()
    orig = _patch_llm({"hardware_design": True})
    try:
        prompt = "用户消息：继续往下做\n\n对话历史：助手：已建 DCDC 模块工程。"
        assert intent.is_hardware_design_task(prompt)
    finally:
        _restore(orig)
    print("  [OK] LLM 识别硬件语境里的「继续」")


def test_llm_failure_falls_back_to_deterministic():
    intent.reset_cache()
    orig_enabled, orig_call = llm_ops.enabled, llm_ops.call_operation_json
    llm_ops.enabled = lambda: True
    llm_ops.call_operation_json = lambda *a, **k: None
    try:
        # 兜底保留原有行为：有硬件名词 + 动作 → true
        assert intent.is_hardware_design_task("用户消息：帮我设计一个24V转5V的DCDC模块")
        assert not intent.is_hardware_design_task("用户消息：DCDC 的纹波怎么算？")
    finally:
        llm_ops.enabled, llm_ops.call_operation_json = orig_enabled, orig_call
    print("  [OK] LLM 失败退回确定性兜底")


def test_prompt_text_handles_content_parts():
    parts = [{"type": "text", "text": "用户消息：做一块555呼吸灯板"}]
    assert "555呼吸灯板" in intent._prompt_text(parts)
    assert intent._prompt_text("普通字符串") == "普通字符串"
    print("  [OK] content parts 提取文本")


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
