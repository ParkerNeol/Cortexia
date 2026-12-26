#!/usr/bin/env python3
"""内驱力（drive）与节拍（beat）离线测试。"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_drive as drive
import cortexia_drive_beat as beat
import cortexia_outbox as outbox

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=outbox.CST)


def _seed(root: Path):
    (root / ".cortexia").mkdir(parents=True, exist_ok=True)
    (root / "memory" / "schedule").mkdir(parents=True, exist_ok=True)
    (root / ".cortexia" / "proactive").mkdir(parents=True, exist_ok=True)

    start = (NOW + timedelta(days=2)).replace(hour=14, minute=0, second=0, microsecond=0)
    (root / "memory" / "schedule" / "events.json").write_text(json.dumps([
        {"id": "e1", "title": "组会", "start": start.isoformat(),
         "status": "active", "all_day": False},
    ], ensure_ascii=False), encoding="utf-8")

    (root / ".cortexia" / "push_profile.json").write_text(json.dumps({
        "topics": ["光学设计", "嵌入式"], "avoid": ["股评"],
        "updated_at": outbox.to_iso(NOW), "summary": "关注光学与嵌入式",
    }, ensure_ascii=False), encoding="utf-8")

    (root / ".cortexia" / "proactive" / "triggers.json").write_text(json.dumps({
        "version": 1, "triggers": [
            {"id": "trg_1", "name": "盯链尾到 500", "status": "active",
             "code": "def check(ctx):\n    return {'fire': False}\n"},
        ],
    }, ensure_ascii=False), encoding="utf-8")


def test_projection_and_tiers():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        snap = drive.build_snapshot(root, now=NOW)
        objs = {i["object"]: i for i in snap["items"]}
        # 日程 -> deadline，档位 remind
        deadline = next(i for i in snap["items"] if i["kind"] == "deadline")
        assert deadline["current_tier"] in ("remind", "advance"), deadline
        assert deadline["cap"] == "remind"
        # 兴趣 -> remind；回避 -> suppress
        interest = next(i for i in snap["items"] if i["object"] == "光学设计")
        assert interest["cap"] == "remind"
        avoid = next(i for i in snap["items"] if i["object"] == "股评")
        assert avoid["direction"] == "avoid" and avoid["current_tier"] == "suppress"
        # 委托 -> advance（档位封顶 advance，但强=0.85 够 advance 阈值? 0.85*1.0=0.85>=0.75）
        commit = objs["盯链尾到 500"]
        assert commit["cap"] == "advance"
        assert commit["current_tier"] == "advance", commit
        assert snap["summary"]
    print("ok test_projection_and_tiers")


def test_freshness_decay():
    old = outbox.to_iso(NOW - timedelta(days=14))
    fresh = drive._freshness(old, 7, NOW)
    assert 0 < fresh < 0.5, fresh
    assert drive._freshness(old, 0, NOW) == 1.0
    print("ok test_freshness_decay")


def test_overrides():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        base = drive.build_snapshot(root, now=NOW)
        before = next(i for i in base["items"] if i["object"] == "光学设计")["strength"]

        drive.set_override("光学设计", "boost", value=0.3, root=root, now=NOW)
        boosted = next(i for i in drive.build_snapshot(root, now=NOW)["items"]
                       if i["object"] == "光学设计")
        assert boosted["strength"] > before, (before, boosted["strength"])
        assert boosted["override"]["action"] == "boost"

        drive.set_override("光学设计", "mute", root=root, now=NOW)
        muted = next(i for i in drive.build_snapshot(root, now=NOW)["items"]
                     if i["object"] == "光学设计")
        assert muted["current_tier"] == "suppress"
        assert drive.clear_override("光学设计", root=root) is True
    print("ok test_overrides")


def test_red_line_guard_and_execute():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        cfg = drive.load_config(root)

        # 未开启推进 -> disabled
        cfg["advance_enabled"] = False
        res = drive.execute_intent({"tool": "write_file", "args": {"path": "out.txt", "content": "hi"}},
                                   root=root, now=NOW, cfg=cfg)
        assert res["status"] == "disabled", res

        cfg["advance_enabled"] = True
        # shell 不在白名单 -> blocked
        res = drive.execute_intent({"tool": "execute_command", "args": {"command": "dir"}},
                                   root=root, now=NOW, cfg=cfg)
        assert res["status"] == "blocked", res
        # 受保护路径 -> blocked
        res = drive.execute_intent(
            {"tool": "write_file", "args": {"path": ".cortexia/config.json", "content": "x"}},
            root=root, now=NOW, cfg=cfg)
        assert res["status"] == "blocked", res
        # 合法写入 -> ok 且落盘
        res = drive.execute_intent(
            {"tool": "write_file", "args": {"path": "out.txt", "content": "hello drive"}},
            root=root, now=NOW, cfg=cfg)
        assert res["status"] == "ok", res
        assert (root / "out.txt").read_text(encoding="utf-8") == "hello drive"
    print("ok test_red_line_guard_and_execute")


def test_beat_observe_then_live():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        cfg = drive.load_config(root)

        log = beat.run_once(now=NOW, root=root, cfg=cfg, mode="observe", reason="test")
        assert log["mode"] == "observe"
        assert log["proposals"] >= 1, log
        assert log["actions"] == [], log
        assert (drive.drive_dir(root) / "beats.jsonl").exists()
        assert outbox.list_items(root, include_shadow=True) == []

        live = beat.run_once(now=NOW, root=root, cfg=cfg, mode="live", reason="test")
        assert live["mode"] == "live"
        items = outbox.list_items(root, include_shadow=True)
        assert items, "live 模式应至少入队一条提醒"
        assert all((i.get("data") or {}).get("drive_id") for i in items)
    print("ok test_beat_observe_then_live")


def test_should_run_event_and_silence():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        cfg = drive.load_config(root)
        run, reason = beat.should_run(NOW, root=root, cfg=cfg)
        assert run and reason == "first", (run, reason)
        beat.run_once(now=NOW, root=root, cfg=cfg, mode="observe")
        # 同一时刻、无变化 -> 不该跑
        run, reason = beat.should_run(NOW + timedelta(seconds=10), root=root, cfg=cfg)
        assert not run, (run, reason)
        # 越过沉寂上限 -> 必跑
        run, reason = beat.should_run(NOW + timedelta(hours=7), root=root, cfg=cfg)
        assert run and reason == "silence_cap", (run, reason)
    print("ok test_should_run_event_and_silence")


def test_capture_and_dispatch():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        sink = []
        with outbox.capture(sink):
            got = outbox.enqueue("remind", "k1", "标题", "正文", root=root, now=NOW)
            assert got
        assert len(sink) == 1
        # capture 期间不落 outbox
        assert outbox.list_items(root, include_shadow=True) == []
        dispatched = drive.dispatch_signals(sink, root=root, now=NOW)
        assert len(dispatched) == 1
        stored = outbox.list_items(root, include_shadow=True)
        assert len(stored) == 1
        assert stored[0]["data"].get("via") == "drive"
    print("ok test_capture_and_dispatch")


def test_daemon_integrated_branch():
    import cortexia_proactive_daemon as d
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed(root)
        cfg = drive.load_config(root)
        cfg["integrate_sources"] = True
        drive.save_config(cfg, root)
        called = {}

        def stub(now, root_, cfg_, dry_run, fetch, call_llm, drive_cfg):
            called["hit"] = True
            return {"captured": 0, "dispatched": 0}

        orig = d._integrated_sources
        d._integrated_sources = stub
        try:
            stats = d.run_once(now=NOW, root=root, dry_run=True)
        finally:
            d._integrated_sources = orig
        assert called.get("hit") is True, stats
        assert "sources" in stats and "reminders" not in stats, stats
    print("ok test_daemon_integrated_branch")


if __name__ == "__main__":
    test_projection_and_tiers()
    test_freshness_decay()
    test_overrides()
    test_red_line_guard_and_execute()
    test_beat_observe_then_live()
    test_should_run_event_and_silence()
    test_capture_and_dispatch()
    test_daemon_integrated_branch()
    print("ALL DRIVE TESTS PASSED")
