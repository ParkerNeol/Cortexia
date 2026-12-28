#!/usr/bin/env python3
"""test_session_closeout.py — 会话自动结束与提取单元测试

运行:
    python tests/test_session_closeout.py
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_session_closeout as closeout
import cortexia_session_extract as se
import cortexia_wecom as wecom

CST = timezone(timedelta(hours=8))


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write_log(path: Path, turns: int, mtime: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"# 会话 {path.stem}", "# 开始时间: 2026-12-08 10:00:00", ""]
    for i in range(turns):
        role = "user" if i % 2 == 0 else "assistant"
        lines.append(f"### {role} [10:0{i}:00]")
        lines.append(f"第 {i + 1} 轮内容")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    ts = mtime.timestamp()
    os.utime(path, (ts, ts))


def test_safe_session_id():
    assert se.safe_session_id("wecom:alice") == "wecom_alice"
    assert se.safe_session_id("a/b\\c") == "a_b_c"
    assert se.safe_session_id("") == "session"
    print("  [OK] 会话 ID 文件名安全化\n")


def test_wecom_turn_lands_in_safe_file():
    root = _tmp()
    sid = se.append_session_turn(root, "user", "明天见", "wecom:alice")
    assert sid == "wecom:alice"
    log = root / "project" / "_sessions" / "wecom_alice.log"
    assert log.exists()
    assert "### user" in log.read_text(encoding="utf-8")

    pending = se.finalize_session(root, "wecom:alice")
    assert pending is not None
    assert pending.name == "wecom_alice.log"
    assert pending.exists()
    print("  [OK] 企业微信会话写入安全文件名\n")


def test_plan_selects_old_logs_only():
    root = _tmp()
    now = datetime(2026, 12, 9, 7, 30, tzinfo=CST)
    sessions = root / "project" / "_sessions"
    _write_log(sessions / "old.log", 2, datetime(2026, 12, 8, 23, 0, tzinfo=CST))
    _write_log(sessions / "recent.log", 2, datetime(2026, 12, 9, 8, 0, tzinfo=CST))
    _write_log(sessions / "ancient.log", 2, datetime(2026, 12, 1, 10, 0, tzinfo=CST))
    (sessions / "empty.log").write_text("", encoding="utf-8")
    (sessions / "header.log").write_text("# 会话 header\n", encoding="utf-8")

    names = [p.name for p in closeout.plan(now=now, root=root)]
    assert names == ["old.log"]

    before = datetime(2026, 12, 9, 7, 0, tzinfo=CST)
    assert closeout.plan(now=before, root=root) == []

    cfg = ob.load_config(root)
    cfg["session_closeout"]["enabled"] = False
    assert closeout.plan(now=now, root=root, cfg=cfg) == []
    print("  [OK] 只选前一天且有时效的会话\n")


def test_run_finalizes_and_is_idempotent():
    root = _tmp()
    now = datetime(2026, 12, 9, 7, 30, tzinfo=CST)
    sessions = root / "project" / "_sessions"
    _write_log(sessions / "old.log", 2, datetime(2026, 12, 8, 23, 0, tzinfo=CST))

    stats = closeout.run(now=now, root=root, spawn=False)
    assert stats["candidates"] == 1
    assert len(stats["finalized"]) == 1
    pending = Path(stats["finalized"][0])
    assert pending.name == "old_20261209.log"
    content = pending.read_text(encoding="utf-8")
    assert "# 名称: 2026-12-08" in content
    assert "# 结束时间" in content
    assert (sessions / "old.log").read_text(encoding="utf-8") == ""

    again = closeout.run(now=now, root=root, spawn=False)
    assert again["candidates"] == 0
    assert again["finalized"] == []
    print("  [OK] 完结、清空与幂等\n")


def test_dry_run_does_not_touch_files():
    root = _tmp()
    now = datetime(2026, 12, 9, 7, 30, tzinfo=CST)
    log = root / "project" / "_sessions" / "old.log"
    _write_log(log, 2, datetime(2026, 12, 8, 23, 0, tzinfo=CST))
    before = log.read_text(encoding="utf-8")

    stats = closeout.run(now=now, root=root, dry_run=True, spawn=False)
    assert stats["candidates"] == 1
    assert stats["paths"]
    assert log.read_text(encoding="utf-8") == before
    assert not closeout.pending_dir(root).exists() or \
        not list(closeout.pending_dir(root).glob("*.log"))
    print("  [OK] 演练模式不落盘\n")


def test_wecom_session_closeout():
    root = _tmp()
    now = datetime(2026, 12, 9, 7, 30, tzinfo=CST)
    se.append_session_turn(root, "user", "明天见", "wecom:alice")
    path = root / "project" / "_sessions" / "wecom_alice.log"
    old = datetime(2026, 12, 8, 23, 0, tzinfo=CST).timestamp()
    os.utime(path, (old, old))

    stats = closeout.run(now=now, root=root, spawn=False)
    assert stats["candidates"] == 1
    pending = Path(stats["finalized"][0])
    assert pending.name == "wecom_alice_20261209.log"
    assert path.read_text(encoding="utf-8") == ""
    print("  [OK] 企业微信会话自动完结\n")


def test_pending_sessions_update_memory_layer():
    root = _tmp()
    pending = root / "project" / "_pending"
    pending.mkdir(parents=True)
    log = pending / "s.log"
    log.write_text(
        "### user\n我们在做一个天气工具，准备用 Python 实现，每天推送摘要。\n",
        encoding="utf-8")

    calls = []
    saved = (se.extract_facts, se.write_facts, se.extract_commitments,
             se.add_commitments, se.run_session_extraction,
             se.reconcile_commitments)
    try:
        se.extract_facts = lambda text, tier: [
            {"text": "用户在做天气工具", "topic": "项目", "lifecycle": "long"}
        ]
        se.write_facts = lambda facts, source_ref="", fact_date="": (
            calls.append("facts"),
            {"written": 1, "merged": 0, "superseded": 0,
             "dropped_turn": 0, "failed": 0})[1]
        se.extract_commitments = lambda text, tier: [
            {"text": "写周报", "due": "2026-12-10T23:59:00+08:00"}
        ]
        se.add_commitments = lambda cands, source_ref="chat": (
            calls.append("commitments"),
            {"added": 1, "merged": 0, "failed": 0})[1]
        se.reconcile_commitments = lambda text, tier="fast", max_chars=8000: (
            {"done": 0, "dropped": 0})
        se.run_session_extraction = lambda **kwargs: [{"project": "x"}]

        results = se.process_pending_sessions(root, tier="fast",
                                              delete_after=True)
        assert results
        assert "facts" in calls and "commitments" in calls
        assert not log.exists()
    finally:
        (se.extract_facts, se.write_facts, se.extract_commitments,
         se.add_commitments, se.run_session_extraction,
         se.reconcile_commitments) = saved
    print("  [OK] 提取同时更新事实层与承诺\n")


def test_existing_title_preserved():
    root = _tmp()
    now = datetime(2026, 12, 9, 7, 30, tzinfo=CST)
    path = root / "project" / "_sessions" / "named.log"
    path.parent.mkdir(parents=True)
    path.write_text(
        "# 会话 named\n# 开始时间: 2026-12-08 10:00:00\n"
        "# 名称: 和导师聊 PPT\n\n### user [10:00:00]\n聊了 PPT 的修改。\n",
        encoding="utf-8")
    old = datetime(2026, 12, 8, 23, 0, tzinfo=CST).timestamp()
    os.utime(path, (old, old))

    stats = closeout.run(now=now, root=root, spawn=False)
    content = Path(stats["finalized"][0]).read_text(encoding="utf-8")
    assert "# 名称: 和导师聊 PPT" in content
    assert "# 名称: 2026-12-08" not in content
    print("  [OK] 已有名称不被覆盖\n")


def test_session_title_from_extracted_text():
    assert se._session_title_from_text(
        "# 会话 x\n# 名称: 2026-12-08\n\n### user\n你好\n") == "2026-12-08"
    assert se._session_title_from_text("# 会话 x\n\n### user\n你好\n") == ""
    print("  [OK] 提取时保留会话名称\n")


def test_wecom_session_day_rollover():
    assert wecom._session_day(datetime(2026, 12, 9, 3, 0, tzinfo=CST)) == "20261208"
    assert wecom._session_day(datetime(2026, 12, 9, 7, 29, tzinfo=CST)) == "20261208"
    assert wecom._session_day(datetime(2026, 12, 9, 7, 30, tzinfo=CST)) == "20261209"
    assert wecom._session_day(datetime(2026, 12, 9, 8, 0, tzinfo=CST)) == "20261209"
    print("  [OK] 企业微信 07:30 换会话\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  会话自动结束 — 单元测试")
    print("=" * 50)
    print()

    test_safe_session_id()
    test_wecom_turn_lands_in_safe_file()
    test_plan_selects_old_logs_only()
    test_run_finalizes_and_is_idempotent()
    test_dry_run_does_not_touch_files()
    test_wecom_session_closeout()
    test_pending_sessions_update_memory_layer()
    test_existing_title_preserved()
    test_session_title_from_extracted_text()
    test_wecom_session_day_rollover()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
