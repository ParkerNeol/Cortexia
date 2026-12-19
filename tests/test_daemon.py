#!/usr/bin/env python3
"""test_daemon.py — 主动守护进程单元测试

运行:
    python tests/test_daemon.py
"""

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_proactive_daemon as daemon
import cortexia_schedule as sc

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>AI 芯片新进展</title><link>https://example.com/a</link>
        <description>摘要 A</description></item>
</channel></rss>"""


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def test_reminder_enqueue_and_dedupe():
    root = _tmp()
    cfg = ob.load_config(root)
    now = datetime(2026, 12, 11, 14, 35, tzinfo=ob.CST)
    sc.add_event({"title": "找导师", "date": "2026-12-11", "start": "15:00",
                  "confidence": 0.9, "remind_minutes": [30]},
                 root=root, now=now, cfg=cfg)

    first = daemon._reminder_items(now, root, cfg)
    assert first["due"] == 1 and first["enqueued"] == 1
    second = daemon._reminder_items(now, root, cfg)
    assert second["due"] == 1 and second["enqueued"] == 0

    pending = ob.pending_for("wecom", now=now, root=root, cfg=cfg)
    assert len(pending) == 1
    assert "找导师" in pending[0]["body"]
    assert pending[0]["kind"] == "reminder"
    print("  [OK] 提醒入队与去重\n")


def test_daemon_tick_runs_all_steps_offline():
    root = _tmp()
    cfg = ob.load_config(root)
    now = datetime(2026, 12, 8, 20, 0, tzinfo=ob.CST)

    def fetch(url):
        return RSS

    def llm(system, user, tier="fast"):
        return json.dumps([{"id": 0, "summary": "一句话"}])

    stats = daemon.run_once(now, root=root, cfg=cfg, fetch=fetch,
                            call_llm=llm)
    for key in ("reminders", "brief", "weather", "watch", "cleanup"):
        assert key in stats
    assert "error" not in stats["weather"]
    assert "error" not in stats["watch"]
    print("  [OK] 一轮完整 tick\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  主动守护进程 — 单元测试")
    print("=" * 50)
    print()

    test_reminder_enqueue_and_dedupe()
    test_daemon_tick_runs_all_steps_offline()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
