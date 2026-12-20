#!/usr/bin/env python3
"""test_privacy.py — 隐私遮罩层单元测试

覆盖内置规则、稳定占位符、还原、三档动作、自定义规则、永不遮罩白名单、
content parts、流式还原，以及 cortexia-ai.py 的 _apply_privacy 接线。

运行:
    python tests/test_privacy.py
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_privacy as priv

_MAIN = None


def _main():
    global _MAIN
    if _MAIN is None:
        spec = importlib.util.spec_from_file_location(
            "_cx_main_privacy", VAULT_DIR / "cortexia-ai.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MAIN = module
    return _MAIN


def _engine(enabled=True, actions=None, never=None, custom=None):
    cfg = {"privacy": {"enabled": enabled}}
    if actions:
        cfg["privacy"]["actions"] = actions
    if never:
        cfg["privacy"]["never_mask"] = never
    if custom:
        cfg["privacy"]["custom"] = custom
    return priv.PrivacyEngine(cfg)


def test_basic_rules():
    eng = _engine()
    for text, kind in [
        ("sk-ant-api03-abcdefghijklmnopqrstuvwx", "api_key"),
        ("AKIAIOSFODNN7EXAMPLE", "api_key"),
        ("user@example.com", "email"),
        ("13812345678", "phone"),
        ("+86 13912345678", "phone"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1g", "jwt"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "private_key"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345", "bearer"),
    ]:
        masked, stats = eng.mask_text(text)
        hit = stats["hits"][0]["kind"] if stats["hits"] else "-"
        assert hit == kind, f"{text[:30]} 应命中 {kind}，实际 {hit}"
        assert stats["masked"] == 1
        assert "{{MASK_" in masked
    print("  [OK] 内置规则命中\n")


def test_id_card_checksum():
    eng = _engine()
    # 校验位正确 → 命中
    masked, stats = eng.mask_text("11010519491231002X")
    assert stats["masked"] == 1 and "{{MASK_id_card_" in masked
    # 校验位错误 → 不命中（避免误伤普通数字串）
    masked2, stats2 = eng.mask_text("110105194912310021")
    assert stats2["masked"] == 0
    print("  [OK] 身份证校验位验证\n")


def test_stable_placeholder():
    eng = _engine()
    m1, _ = eng.mask_text("密钥 sk-ant-api03-abcdefghijklmnopqrstuvwx 结束")
    m2, _ = eng.mask_text("再次出现 sk-ant-api03-abcdefghijklmnopqrstuvwx")
    ph1 = m1[m1.find("{{MASK_"):m1.find("}}") + 2]
    ph2 = m2[m2.find("{{MASK_"):m2.find("}}") + 2]
    assert ph1 == ph2, "同一敏感值应映射到同一占位符（保缓存/签名）"
    # 还原
    restored = eng.unmask_text(m1)
    assert "sk-ant-api03-abcdefghijklmnopqrstuvwx" in restored
    print("  [OK] 稳定占位符与还原\n")


def test_unmask_unknown_kept():
    eng = _engine()
    text = "未知占位符 {{MASK_nope_deadbeef}} 原样保留"
    assert eng.unmask_text(text) == text
    print("  [OK] 未知占位符原样保留\n")


def test_warn_action():
    eng = _engine(actions={"email": "warn"})
    masked, stats = eng.mask_text("联系 a@b.com")
    assert masked == "联系 a@b.com", "warn 不替换值"
    assert stats["warned"] == 1 and stats["masked"] == 0
    print("  [OK] warn 动作\n")


def test_block_action():
    eng = _engine(actions={"api_key": "block"})
    masked, stats = eng.mask_text("key sk-ant-api03-abcdefghijklmnopqrstuvwx")
    assert masked.startswith("ERROR:")
    assert stats["blocked"] == 1
    print("  [OK] block 动作扣留请求\n")


def test_custom_rule():
    eng = _engine(custom=[{"name": "订单号", "pattern": r"ORD\d{8}", "action": "mask"}])
    masked, stats = eng.mask_text("订单 ORD20261221 已发")
    assert "ORD20261221" not in masked
    assert stats["masked"] == 1 and stats["hits"][0]["kind"] == "订单号"
    print("  [OK] 自定义规则\n")


def test_never_mask():
    eng = _engine(never=["内部账号@example.com", r"^sk-keep-"])
    masked, stats = eng.mask_text("内部账号@example.com 与 sk-keep-abc123 放行")
    assert "内部账号@example.com" in masked
    assert "sk-keep-abc123" in masked
    assert stats["masked"] == 0
    print("  [OK] 永不遮罩白名单\n")


def test_disabled_zero_overhead():
    eng = _engine(enabled=False)
    text = "sk-ant-api03-abcdefghijklmnopqrstuvwx 和 a@b.com"
    masked, stats = eng.mask_text(text)
    assert masked == text and stats["masked"] == 0
    # 关闭时还原也直通
    assert eng.unmask_text("{{MASK_x}}") == "{{MASK_x}}"
    print("  [OK] 关闭时零开销直通\n")


def test_content_parts():
    eng = _engine()
    content = [
        {"type": "text", "text": "key 是 sk-ant-api03-abcdefghijklmnopqrstuvwx"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]
    masked = eng.mask_content(content)
    assert "sk-ant" not in masked[0]["text"]
    assert masked[1] == content[1], "图片 part 不应被改动"
    print("  [OK] content parts 遮罩\n")


def test_stream_unmasker():
    eng = _engine()
    full = "密钥 sk-ant-api03-abcdefghijklmnopqrstuvwx 完"
    su = priv.StreamUnmasker(eng)
    # 把占位符拆碎喂进去
    masked, _ = eng.mask_text(full)
    chunks = [masked[i:i + 3] for i in range(0, len(masked), 3)]
    out = "".join(su.feed(c) for c in chunks) + su.finish()
    assert "sk-ant-api03-abcdefghijklmnopqrstuvwx" in out, "流式应能还原被拆碎的占位符"
    print("  [OK] 流式还原拆碎占位符\n")


def test_apply_privacy_wiring():
    """cortexia-ai.py 的 _apply_privacy 在开关开启时遮罩、关闭时直通。"""
    cx = _main()

    eng = _engine()
    cx_privacy = sys.modules["cortexia_privacy"]
    orig_get_engine = cx_privacy.get_engine
    cx_privacy.get_engine = lambda *a, **k: eng
    try:
        sp, up, on_tok, unmask = cx._apply_privacy(
            "系统提示 a@b.com", "用户消息 sk-ant-api03-abcdefghijklmnopqrstuvwx",
        )
        assert "a@b.com" not in sp and "{{MASK_" in sp
        assert "sk-ant" not in up
        # 流式回调还原
        chunks = []
        def sink(t):
            chunks.append(t)
        sp2, up2, on_tok2, unmask2 = cx._apply_privacy(
            "系统 a@b.com", "用户 sk-ant-api03-abcdefghijklmnopqrstuvwx", on_token=sink,
        )
        # 模拟模型流式回显占位符
        masked_echo = eng.mask_text("密钥是 sk-ant-api03-abcdefghijklmnopqrstuvwx")[0]
        for i in range(0, len(masked_echo), 2):
            on_tok2(masked_echo[i:i + 2])
        tail = unmask2(masked_echo)
        assert any("sk-ant" in c for c in chunks), "流式回调应还原出真实值"
        assert "sk-ant" in tail
    finally:
        cx_privacy.get_engine = orig_get_engine

    # 关闭时直通
    eng_off = _engine(enabled=False)
    cx_privacy.get_engine = lambda *a, **k: eng_off
    try:
        sp, up, on_tok, unmask = cx._apply_privacy(
            "系统提示 a@b.com", "用户消息 sk-ant-api03-abcdefghijklmnopqrstuvwx",
        )
        assert sp == "系统提示 a@b.com" and up == "用户消息 sk-ant-api03-abcdefghijklmnopqrstuvwx"
    finally:
        cx_privacy.get_engine = orig_get_engine
    print("  [OK] _apply_privacy 接线（开启遮罩/关闭直通）\n")


def test_call_llm_with_tools_wiring():
    """call_llm_with_tools 出网前遮罩工具消息、返回前还原文本与工具参数。"""
    cx = _main()

    eng = _engine()
    cx_privacy = sys.modules["cortexia_privacy"]
    orig_get_engine = cx_privacy.get_engine
    cx_privacy.get_engine = lambda *a, **k: eng

    # 先遮罩一次，把 a@b.com 的占位符注册进引擎记忆，供假响应回显
    masked_email = eng.mask_text("联系 a@b.com")[0]
    start = masked_email.find("{{MASK_")
    email_ph = masked_email[start:masked_email.find("}}", start) + 2]

    # 假后端，拦截底层请求，验证发给模型的是遮罩后的文本
    captured = {}

    def fake_openai_tools(backend, system_prompt, tool_messages, tools):
        captured["system"] = system_prompt
        captured["messages"] = tool_messages
        # 模型回显占位符 + 一个带占位符的工具参数
        text = f"看到了 {email_ph}"
        calls = [{"id": "c1", "name": "echo", "input": {"to": email_ph}}]
        return text, calls, ""

    orig = cx._call_openai_tools
    cx._call_openai_tools = fake_openai_tools
    try:
        cfg = {"llm_backends": [{"name": "t", "type": "openai_compat",
                                 "endpoint": "http://x", "model": "m", "api_key": "k"}]}
        tool_messages = [
            {"role": "user", "content": "联系 a@b.com"},
            {"role": "tool", "tool_call_id": "c1", "content": "回执 sk-ant-api03-abcdefghijklmnopqrstuvwx"},
        ]
        text, calls, error = cx.call_llm_with_tools(cfg, "系统 a@b.com", tool_messages, [])
        assert error == ""
        assert "a@b.com" not in captured["system"], "出网 system 应被遮罩"
        assert "a@b.com" not in captured["messages"][0]["content"]
        assert "sk-ant" not in captured["messages"][1]["content"]
        # 返回前还原
        assert "a@b.com" in text, "返回文本应还原"
        assert calls[0]["input"]["to"] == "a@b.com", "工具参数应还原"
    finally:
        cx._call_openai_tools = orig
        cx_privacy.get_engine = orig_get_engine
    print("  [OK] call_llm_with_tools 遮罩/还原接线\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  隐私遮罩层 — 单元测试")
    print("=" * 50)
    print()
    test_basic_rules()
    test_id_card_checksum()
    test_stable_placeholder()
    test_unmask_unknown_kept()
    test_warn_action()
    test_block_action()
    test_custom_rule()
    test_never_mask()
    test_disabled_zero_overhead()
    test_content_parts()
    test_stream_unmasker()
    test_apply_privacy_wiring()
    test_call_llm_with_tools_wiring()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
