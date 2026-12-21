#!/usr/bin/env python3
"""test_session_discovery.py — 本机 agent 会话自动发现单元测试

运行:
    python tests/test_session_discovery.py
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_llm_meter as meter
import cortexia_outbox as outbox
import cortexia_session_discover as disc
import cortexia_session_extract as se

CST = timezone(timedelta(hours=8))


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def _set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _claude_records() -> list[dict]:
    ts1 = "2026-12-21T02:30:00Z"  # CST 10:30:00
    ts2 = "2026-12-21T02:31:00Z"
    ts3 = "2026-12-21T02:32:00Z"
    return [
        {"type": "ai-title", "aiTitle": "修登录超时", "sessionId": "sess-aaa"},
        {"type": "user", "sessionId": "sess-aaa", "cwd": "D:\\Desktop\\Demo",
         "timestamp": ts1, "message": {"role": "user", "content": "帮我修一下登录超时的 bug"}},
        {"type": "user", "sessionId": "sess-aaa", "timestamp": "2026-12-21T02:30:05Z",
         "message": {"role": "user", "content": "<local-command-caveat>忽略我</local-command-caveat>"}},
        {"type": "assistant", "sessionId": "sess-aaa", "timestamp": ts2,
         "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "text", "text": "好的，先看日志。"}],
                     "usage": {"input_tokens": 100, "output_tokens": 20,
                               "cache_read_input_tokens": 1000,
                               "cache_creation_input_tokens": 50}}},
        # 同一条消息重复落盘（分块）：文本和用量都不该重复
        {"type": "assistant", "sessionId": "sess-aaa", "timestamp": ts2,
         "message": {"id": "m1", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "thinking", "thinking": "内部思考"},
                                 {"type": "text", "text": "好的，先看日志。"}],
                     "usage": {"input_tokens": 100, "output_tokens": 20,
                               "cache_read_input_tokens": 1000,
                               "cache_creation_input_tokens": 50}}},
        {"type": "user", "sessionId": "sess-aaa", "timestamp": ts2,
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t1", "content": "日志输出"}]}},
        {"type": "assistant", "sessionId": "sess-aaa", "timestamp": ts3,
         "message": {"id": "m2", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "text", "text": "已经修好了，原因是 token 过期后没刷新，我在 auth/refresh.py 里补了自动刷新和重试。"}],
                     "usage": {"input_tokens": 200, "output_tokens": 30,
                               "cache_read_input_tokens": 0,
                               "cache_creation_input_tokens": 0}}},
        # 子代理旁支与元数据消息都跳过
        {"type": "user", "isSidechain": True, "sessionId": "sess-aaa", "timestamp": ts3,
         "message": {"role": "user", "content": "旁支里的用户消息"}},
        {"type": "assistant", "isSidechain": True, "sessionId": "sess-aaa", "timestamp": ts3,
         "message": {"id": "m-side", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "text", "text": "旁支里的助手消息"}],
                     "usage": {"input_tokens": 999, "output_tokens": 9}}},
        {"type": "user", "isMeta": True, "sessionId": "sess-aaa", "timestamp": ts3,
         "message": {"role": "user", "content": "元数据注入"}},
    ]


def test_parse_claude_jsonl():
    tmp = _tmp()
    path = _write_jsonl(tmp / "sess-aaa.jsonl", _claude_records())
    parsed = disc.parse_claude_jsonl(path)
    assert parsed["agent"] == "claude-code"
    assert parsed["session_id"] == "sess-aaa"
    assert parsed["title"] == "修登录超时"
    assert parsed["cwd"] == "D:\\Desktop\\Demo"
    turns = parsed["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant"], turns
    assert turns[0]["time"] == "10:30:00"
    assert "帮我修一下登录超时" in turns[0]["content"]
    assert "local-command-caveat" not in turns[0]["content"]
    assert "旁支" not in turns[1]["content"] and "元数据" not in turns[1]["content"]
    assert turns[1]["content"].count("好的，先看日志。") == 1
    assert "内部思考" not in turns[1]["content"]
    assert "已经修好了" in turns[1]["content"]

    usage = parsed["usage"]
    assert len(usage) == 2, usage
    first = usage[0]
    assert first["message_id"] == "m1"
    assert first["model"] == "claude-opus-5"
    assert first["prompt_tokens"] == 1150  # 100 input + 1000 cache read + 50 creation
    assert first["cache_read_tokens"] == 1000
    assert first["cache_creation_tokens"] == 50
    assert first["completion_tokens"] == 20
    assert first["total_tokens"] == 1170
    assert first["ts"].startswith("2026-12-21T10:31:00")
    assert usage[1]["message_id"] == "m2"
    assert usage[1]["prompt_tokens"] == 200
    print("  [OK] Claude Code JSONL 解析（过滤旁支/工具/系统消息 + 用量去重）\n")


def test_parse_codebuddy_jsonl():
    tmp = _tmp()
    records = [
        {"id": "u1", "timestamp": 1797700145270, "type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "读取 hello.txt 并回答"}],
         "sessionId": "cb-1", "cwd": "D:\\Demo"},
        {"type": "reasoning", "id": "r1", "content": [],
         "rawContent": [{"type": "reasoning_text", "text": "内部推理"}],
         "providerData": {"messageId": "step1", "model": "hy4-flash-free"}},
        {"id": "f1", "timestamp": 1797700156073, "type": "function_call",
         "providerData": {"messageId": "step1", "model": "hy4-flash-free",
                          "rawUsage": {"prompt_tokens": 500, "completion_tokens": 50,
                                       "prompt_tokens_details": {"cached_tokens": 400}}}},
        {"id": "f2", "timestamp": 1797700156179, "type": "function_call_result",
         "output": {"type": "text", "text": "hello world 42"}},
        {"id": "a1", "timestamp": 1797700158000, "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "hello world 42"}],
         "message": {"usage": {"input_tokens": 600, "output_tokens": 6,
                               "total_tokens": 606,
                               "cache_read_input_tokens": 550}},
         "providerData": {"messageId": "step2", "model": "hy4-flash-free"},
         "sessionId": "cb-1"},
        # 同一 providerData.messageId 不重复计量
        {"id": "a1-dup", "timestamp": 1797700158001, "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "hello world 42"}],
         "message": {"usage": {"input_tokens": 600, "output_tokens": 6}},
         "providerData": {"messageId": "step2", "model": "hy4-flash-free"}},
    ]
    path = _write_jsonl(tmp / "cb-1.jsonl", records)
    parsed = disc.parse_codebuddy_jsonl(path, agent="codebuddy")
    assert parsed["session_id"] == "cb-1"
    assert parsed["cwd"] == "D:\\Demo"
    assert [t["role"] for t in parsed["turns"]] == ["user", "assistant"]
    assert parsed["turns"][1]["content"] == "hello world 42"
    assert "内部推理" not in parsed["turns"][1]["content"]
    usage = parsed["usage"]
    assert len(usage) == 2, usage
    assert usage[0]["message_id"] == "step1"
    assert usage[0]["model"] == "hy4-flash-free"
    assert usage[0]["prompt_tokens"] == 500
    assert usage[0]["completion_tokens"] == 50
    assert usage[0]["cache_read_tokens"] == 400
    assert usage[1]["message_id"] == "step2"
    assert usage[1]["prompt_tokens"] == 600
    assert usage[1]["cache_read_tokens"] == 550
    assert usage[1]["completion_tokens"] == 6
    print("  [OK] CodeBuddy/WorkBuddy JSONL 解析（含 function_call 用量）\n")


def test_parse_codex_jsonl():
    tmp = _tmp()
    records = [
        {"timestamp": "2026-12-21T02:00:00Z", "type": "session_meta",
         "payload": {"id": "cx-1", "cwd": "D:\\Demo", "timestamp": "2026-12-21T02:00:00Z"}},
        {"timestamp": "2026-12-21T02:00:01Z", "type": "turn_context",
         "payload": {"model": "gpt-5-codex", "cwd": "D:\\Demo"}},
        {"timestamp": "2026-12-21T02:00:02Z", "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "总结这个仓库"}]}},
        {"timestamp": "2026-12-21T02:00:05Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": "这是一个演示仓库。"}]}},
        {"timestamp": "2026-12-21T02:00:06Z", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"last_token_usage": {
             "input_tokens": 800, "cached_input_tokens": 600, "output_tokens": 50,
             "total_tokens": 850}}}},
        {"timestamp": "2026-12-21T02:00:06Z", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"last_token_usage": {
             "input_tokens": 800, "cached_input_tokens": 600, "output_tokens": 50,
             "total_tokens": 850}}}},
    ]
    path = _write_jsonl(tmp / "rollout-1.jsonl", records)
    parsed = disc.parse_codex_jsonl(path, agent="codex")
    assert parsed["session_id"] == "cx-1"
    assert parsed["cwd"] == "D:\\Demo"
    assert [t["role"] for t in parsed["turns"]] == ["user", "assistant"]
    assert parsed["turns"][0]["time"] == "10:00:02"
    assert parsed["turns"][1]["content"] == "这是一个演示仓库。"
    assert len(parsed["usage"]) == 1, parsed["usage"]
    item = parsed["usage"][0]
    assert item["model"] == "gpt-5-codex"
    assert item["prompt_tokens"] == 800
    assert item["cache_read_tokens"] == 600
    assert item["completion_tokens"] == 50
    print("  [OK] Codex rollout JSONL 解析（token_count 去重）\n")


def _build_home(now: datetime) -> Path:
    home = _tmp()
    claude = _write_jsonl(
        home / ".claude" / "projects" / "D--Desktop-Demo" / "sess-aaa.jsonl",
        _claude_records(),
    )
    _set_mtime(claude, now - timedelta(minutes=30))

    cb = _write_jsonl(home / ".codebuddy" / "projects" / "c-Users-demo" / "cb-1.jsonl", [
        {"id": "u1", "timestamp": 1797700145270, "type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "读取 hello.txt 并只回答文件里的内容，不要改动任何文件"}],
         "sessionId": "cb-1", "cwd": "D:\\Demo"},
        {"id": "a1", "timestamp": 1797700158000, "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "hello world 42，文件里只有这一行，如果需要其他信息请告诉我。"}],
         "message": {"usage": {"input_tokens": 600, "output_tokens": 6,
                               "cache_read_input_tokens": 550}},
         "providerData": {"messageId": "step2", "model": "hy4-flash-free"},
         "sessionId": "cb-1"},
    ])
    _set_mtime(cb, now - timedelta(minutes=20))

    cx = _write_jsonl(
        home / ".codex" / "sessions" / "2026" / "12" / "21" / "rollout-1.jsonl", [
            {"timestamp": "2026-12-21T02:00:00Z", "type": "session_meta",
             "payload": {"id": "cx-1", "cwd": "D:\\Demo"}},
            {"timestamp": "2026-12-21T02:00:01Z", "type": "turn_context",
             "payload": {"model": "gpt-5-codex"}},
            {"timestamp": "2026-12-21T02:00:02Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "总结这个仓库的结构和主要模块"}]}},
            {"timestamp": "2026-12-21T02:00:05Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "这是一个演示仓库，主要模块包括输入解析、核心调度、权限校验和结果渲染，测试覆盖了基本流程和常见异常路径。"}]}},
            {"timestamp": "2026-12-21T02:00:06Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {"last_token_usage": {
                 "input_tokens": 800, "cached_input_tokens": 600,
                 "output_tokens": 50, "total_tokens": 850}}}},
        ])
    _set_mtime(cx, now - timedelta(minutes=15))

    # 仍在写入的会话
    active = _write_jsonl(
        home / ".claude" / "projects" / "D--Desktop-Demo" / "active-1.jsonl",
        _claude_records(),
    )
    _set_mtime(active, now - timedelta(minutes=1))

    # 超出回看窗口的旧会话
    old = _write_jsonl(
        home / ".claude" / "projects" / "D--Desktop-Demo" / "old-1.jsonl",
        _claude_records(),
    )
    _set_mtime(old, now - timedelta(days=10))

    # 太短、没有完整对话的会话
    short = _write_jsonl(
        home / ".claude" / "projects" / "D--Desktop-Demo" / "short-1.jsonl", [
            {"type": "user", "timestamp": "2026-12-21T02:30:00Z",
             "message": {"role": "user", "content": "在吗"}},
        ])
    _set_mtime(short, now - timedelta(minutes=30))
    return home


def test_discover_end_to_end_and_idempotent():
    root = _tmp()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=CST)
    home = _build_home(now)
    cfg = outbox.load_config(root)

    stats = disc.run(now=now, root=root, cfg=cfg, spawn=False, home=home)
    assert stats["files"] == 6, stats
    assert len(stats["imported"]) == 3, stats
    assert stats["updated"] == []
    assert stats["active"] == 1
    assert stats["old"] == 1
    assert stats["short"] == 1
    assert stats["usage_written"] == 4, stats
    assert not stats["spawned"]

    pdir = root / "project" / "_pending"
    names = sorted(p.name for p in pdir.glob("*.log"))
    assert names == [
        "discovered_claude-code_sess-aaa.log",
        "discovered_codebuddy_cb-1.log",
        "discovered_codex_cx-1.log",
    ], names

    claude_log = pdir / "discovered_claude-code_sess-aaa.log"
    text = claude_log.read_text(encoding="utf-8")
    assert "# 会话 claude-code:sess-aaa" in text
    assert "# 名称: 修登录超时" in text
    assert "### user [10:30:00]" in text
    assert "### assistant [10:31:00]" in text
    assert "local-command-caveat" not in text
    assert "旁支" not in text and "内部思考" not in text
    parsed = se.parse_session_log(claude_log)
    assert [t["role"] for t in parsed["turns"]] == ["user", "assistant"]

    usage_path = root / ".cortexia" / "llm_usage.jsonl"
    entries = [json.loads(line) for line in usage_path.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 4
    claude_entries = [e for e in entries if e["agent"] == "claude-code"]
    assert len(claude_entries) == 2
    first = claude_entries[0]
    assert first["backend"] == "agent:claude-code"
    assert first["model"] == "claude-opus-5"
    assert first["prompt_tokens"] == 1150
    assert first["completion_tokens"] == 20
    assert first["total_tokens"] == 1170
    assert first["cache_read_tokens"] == 1000
    assert first["cache_creation_tokens"] == 50
    assert first["source"] == "session_discovery"
    assert first["session_id"] == "sess-aaa"
    assert first["ts"].startswith("2026-12-21T10:31:00")
    assert all(e["estimated"] is False for e in entries)

    summary = meter.usage_summary(days=30, root=root, now=now)
    assert summary["totals"]["calls"] == 4
    assert summary["totals"]["cache_read_tokens"] == 2150
    assert summary["totals"]["cache_creation_tokens"] == 50
    backends = {row["backend"] for row in summary["rows"]}
    assert {"agent:claude-code", "agent:codebuddy", "agent:codex"} <= backends

    # 状态文件记录了已处理指纹与用量 ID
    state = json.loads(disc.state_path(root).read_text(encoding="utf-8"))
    assert state["last_scan_at"].startswith("2026-12-21T12:00:00")
    assert len(state["files"]) == 4  # 3 个有效 + 1 个过短
    rec = state["files"][str(
        (home / ".claude" / "projects" / "D--Desktop-Demo" / "sess-aaa.jsonl").resolve())]
    assert rec["imported"] is True
    assert rec["pending"] == "discovered_claude-code_sess-aaa.log"
    assert sorted(rec["usage_ids"]) == ["m1", "m2"]

    # 第二次运行：全部跳过，不重复导入/不重复记录用量
    stats2 = disc.run(now=now + timedelta(minutes=1), root=root, cfg=cfg,
                      spawn=False, home=home, force=True)
    assert stats2["imported"] == []
    assert stats2["updated"] == []
    assert stats2["usage_written"] == 0
    assert stats2["active"] == 1 and stats2["old"] == 1 and stats2["short"] == 0
    assert stats2["unchanged"] == 4
    assert len(list(pdir.glob("*.log"))) == 3
    lines = usage_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    print("  [OK] 端到端扫描、过滤、幂等与用量落盘\n")


def test_changed_session_overwrites_then_revisions():
    root = _tmp()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=CST)
    home = _build_home(now)
    cfg = outbox.load_config(root)
    src = home / ".claude" / "projects" / "D--Desktop-Demo" / "sess-aaa.jsonl"

    stats = disc.run(now=now, root=root, cfg=cfg, spawn=False, home=home)
    assert len(stats["imported"]) == 3
    assert stats["usage_written"] == 4
    pdir = root / "project" / "_pending"
    usage_path = root / ".cortexia" / "llm_usage.jsonl"

    # 追加一条新的 assistant 回复：旧 pending 还在 → 原地覆盖
    records = _claude_records() + [
        {"type": "assistant", "sessionId": "sess-aaa",
         "timestamp": "2026-12-21T02:40:00Z",
         "message": {"id": "m3", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "text", "text": "补充：刷新逻辑已经加上重试。"}],
                     "usage": {"input_tokens": 150, "output_tokens": 25,
                               "cache_read_input_tokens": 1200,
                               "cache_creation_input_tokens": 0}}},
    ]
    _write_jsonl(src, records)
    _set_mtime(src, now + timedelta(minutes=30))
    now2 = now + timedelta(hours=2)
    active = home / ".claude" / "projects" / "D--Desktop-Demo" / "active-1.jsonl"
    _set_mtime(active, now2 - timedelta(minutes=1))
    stats2 = disc.run(now=now2, root=root, cfg=cfg, spawn=False, home=home)
    assert stats2["imported"] == []
    assert len(stats2["updated"]) == 1, stats2
    assert stats2["usage_written"] == 1
    text = (pdir / "discovered_claude-code_sess-aaa.log").read_text(encoding="utf-8")
    assert "补充：刷新逻辑已经加上重试" in text
    assert len(usage_path.read_text(encoding="utf-8").splitlines()) == 5
    assert len(list(pdir.glob("*.log"))) == 3

    # 模拟提取完成（pending 被删），再次追加 → 生成修订版 _r2
    (pdir / "discovered_claude-code_sess-aaa.log").unlink()
    records.append(
        {"type": "assistant", "sessionId": "sess-aaa",
         "timestamp": "2026-12-21T02:50:00Z",
         "message": {"id": "m4", "role": "assistant", "model": "claude-opus-5",
                     "content": [{"type": "text", "text": "最后又补了一个回归测试。"}],
                     "usage": {"input_tokens": 160, "output_tokens": 18}}},
    )
    _write_jsonl(src, records)
    _set_mtime(src, now + timedelta(hours=4))
    now3 = now + timedelta(hours=5)
    _set_mtime(active, now3 - timedelta(minutes=1))
    stats3 = disc.run(now=now3, root=root, cfg=cfg, spawn=False, home=home)
    assert len(stats3["imported"]) == 1, stats3
    assert Path(stats3["imported"][0]).name == "discovered_claude-code_sess-aaa_r2.log"
    assert stats3["usage_written"] == 1
    assert len(usage_path.read_text(encoding="utf-8").splitlines()) == 6
    state = json.loads(disc.state_path(root).read_text(encoding="utf-8"))
    rec = state["files"][str(src.resolve())]
    assert rec["rev"] == 2
    print("  [OK] 会话追加：未提取覆盖、已提取升修订版、用量只记新增\n")


def test_dry_run_and_interval_and_disabled():
    root = _tmp()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=CST)
    home = _build_home(now)
    cfg = outbox.load_config(root)

    stats = disc.run(now=now, root=root, cfg=cfg, dry_run=True, home=home)
    assert stats["dry_run"] is True
    assert len(stats.get("candidates") or []) == 3
    assert stats["usage_candidates"] == 4
    assert stats["usage_written"] == 0
    assert not (root / "project" / "_pending").exists()
    assert not disc.state_path(root).exists()
    assert not (root / ".cortexia" / "llm_usage.jsonl").exists()

    real = disc.run(now=now, root=root, cfg=cfg, spawn=False, home=home)
    assert len(real["imported"]) == 3
    # 30 分钟间隔内不重复扫描
    within = disc.run(now=now + timedelta(minutes=5), root=root, cfg=cfg,
                      spawn=False, home=home)
    assert within.get("skipped") == "interval"
    # force 可绕过间隔
    forced = disc.run(now=now + timedelta(minutes=5), root=root, cfg=cfg,
                      spawn=False, home=home, force=True)
    assert "skipped" not in forced

    off_cfg = outbox.load_config(root)
    off_cfg["session_discovery"]["enabled"] = False
    off = disc.run(now=now + timedelta(hours=2), root=root, cfg=off_cfg,
                   spawn=False, home=home)
    assert off.get("skipped") == "disabled"
    print("  [OK] dry-run 不落盘、扫描间隔与开关\n")


def test_daemon_step_skips_custom_root():
    import cortexia_proactive_daemon as daemon
    root = _tmp()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=CST)
    res = daemon._agent_sessions_step(now, root, outbox.load_config(root))
    assert res == {"skipped": "custom_root"}
    print("  [OK] 守护进程对临时数据根跳过自动发现\n")


if __name__ == "__main__":
    test_parse_claude_jsonl()
    test_parse_codebuddy_jsonl()
    test_parse_codex_jsonl()
    test_discover_end_to_end_and_idempotent()
    test_changed_session_overwrites_then_revisions()
    test_dry_run_and_interval_and_disabled()
    test_daemon_step_skips_custom_root()
    print("全部通过")
