#!/usr/bin/env python3
"""test_schedule.py — 日程存储与抽取单元测试

运行:
    python tests/test_schedule.py
"""

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_schedule as sc


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _now() -> datetime:
    return datetime(2026, 12, 8, 10, 0, tzinfo=ob.CST)


def test_parse_date_and_time():
    assert sc.parse_date("2026-12-11") == datetime(2026, 12, 11).date()
    assert sc.parse_date("2026/12/11") == datetime(2026, 12, 11).date()
    assert sc.parse_date("2026-12-11T15:00:00+08:00") == datetime(2026, 12, 11).date()
    assert sc.parse_date("周五") is None
    assert sc.parse_time("15:00") == "15:00"
    assert sc.parse_time("15:00:00") == "15:00"
    assert sc.parse_time("3pm") == "15:00"
    assert sc.parse_time("下午三点") == "15:00"
    assert sc.parse_time("晚上八点半") == "20:30"
    assert sc.parse_time("十二点") == "12:00"
    print("  [OK] 日期与时间解析\n")


def test_add_event_confidence_levels():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)

    active, action = sc.add_event(
        {"title": "找导师", "date": "2026-12-11", "start": "15:00",
         "people": ["导师"], "confidence": 0.9},
        root=root, now=now, cfg=cfg)
    assert action == "added" and active["status"] == "active"
    assert active["all_day"] is False
    assert active["start"].endswith("+08:00")

    tentative, action = sc.add_event(
        {"title": "可能去听讲座", "date": "2026-12-12", "confidence": 0.6},
        root=root, now=now, cfg=cfg)
    assert action == "added" and tentative["status"] == "tentative"

    rejected, action = sc.add_event(
        {"title": "随便", "date": "2026-12-12", "confidence": 0.2},
        root=root, now=now, cfg=cfg)
    assert action == "rejected" and rejected is None
    assert len(sc.load_events(root)) == 2
    print("  [OK] 置信度分级\n")


def test_merge_similar_event_within_three_days():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    sc.add_event({"title": "找导师", "date": "2026-12-11",
                  "confidence": 0.9}, root=root, now=now, cfg=cfg)
    event, action = sc.add_event(
        {"title": "找一下导师", "date": "2026-12-12", "start": "10:00",
         "place": "学院楼", "confidence": 0.9},
        root=root, now=now, cfg=cfg)
    assert action == "merged"
    assert event["start"].endswith("10:00:00+08:00")
    assert event["place"] == "学院楼"
    assert len(sc.load_events(root)) == 1
    print("  [OK] 相似事件合并\n")


def test_cancel_by_similar_title():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    event, _ = sc.add_event(
        {"title": "找导师", "date": "2026-12-11", "confidence": 0.9},
        root=root, now=now, cfg=cfg)
    cancelled = sc.cancel_event("不去找导师了", root=root, now=now)
    assert cancelled and cancelled["id"] == event["id"]
    assert sc.load_events(root)[0]["status"] == "cancelled"
    print("  [OK] 取消日程\n")


def test_reminder_slots_timed_and_all_day():
    timed = {"id": "evt:1", "status": "active", "all_day": False,
             "start": "2026-12-11T15:00:00+08:00", "remind_minutes": []}
    slots = sc.reminder_slots(timed)
    keys = {s["key"] for s in slots}
    assert "evt:evt:1:day_before" in keys
    assert "evt:evt:1:t120" in keys
    assert "evt:evt:1:t30" in keys
    day_before = next(s for s in slots if s["key"].endswith("day_before"))
    assert day_before["due"].startswith("2026-12-10T20:00")

    all_day = {"id": "evt:2", "status": "active", "all_day": True,
               "start": "2026-12-11T00:00:00+08:00", "remind_minutes": []}
    slots = sc.reminder_slots(all_day)
    assert len(slots) == 1
    assert slots[0]["due"].startswith("2026-12-10T20:00")

    tentative = dict(timed, status="tentative")
    assert sc.reminder_slots(tentative) == []
    print("  [OK] 提醒 slot\n")


def test_due_reminders_window():
    root = _tmp()
    event = {"id": "e1", "status": "active", "all_day": False,
             "title": "开会", "start": "2026-12-08T12:00:00+08:00",
             "remind_minutes": [60]}
    now = datetime(2026, 12, 8, 11, 5, tzinfo=ob.CST)
    due = sc.due_reminders(now=now, root=root, cfg=ob.load_config(root),
                           events=[event])
    assert len(due) == 1 and due[0]["key"] == "evt:e1:t60"

    after = datetime(2026, 12, 8, 12, 30, tzinfo=ob.CST)
    assert sc.due_reminders(now=after, root=root,
                            cfg=ob.load_config(root), events=[event]) == []
    print("  [OK] 提醒时间窗\n")


def test_all_day_reminder_window_ends_at_midnight():
    root = _tmp()
    cfg = ob.load_config(root)
    event = {"id": "e2", "status": "active", "all_day": True,
             "title": "交材料", "start": "2026-12-11T00:00:00+08:00"}
    prev_night = datetime(2026, 12, 10, 20, 5, tzinfo=ob.CST)
    assert len(sc.due_reminders(now=prev_night, root=root, cfg=cfg,
                                events=[event])) == 1
    event_morning = datetime(2026, 12, 11, 8, 0, tzinfo=ob.CST)
    assert sc.due_reminders(now=event_morning, root=root, cfg=cfg,
                            events=[event]) == []
    print("  [OK] 全天提醒跨天失效\n")


def test_capture_message_with_stub_llm():
    root = _tmp()
    now = _now()
    broken = json.dumps({"operations": [
        {"op": "add", "title": "找导师", "date": "2026-12-11",
         "start": "15:00", "people": ["导师"], "confidence": 0.92},
    ]})

    def stub(system, user, tier="fast"):
        assert "2026-12-11" in user or "未来日期对照" in user
        return broken

    stats = sc.capture_message("我周五要去找一下导师", session_id="s1",
                               root=root, now=now, call_llm=stub)
    assert stats["added"] == 1
    events = sc.load_events(root)
    assert events[0]["title"] == "找导师"
    assert events[0]["source"]["session_id"] == "s1"
    print("  [OK] 聊天抽取落库\n")


def test_capture_ignores_code_and_short_messages():
    assert not sc.should_extract("```python\nprint(1)\n```")
    assert not sc.should_extract("嗯")
    assert sc.should_extract("我周五要去找一下导师")
    print("  [OK] 预筛守门\n")


def test_events_on_and_upcoming():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    sc.add_event({"title": "今天的会", "date": "2026-12-08",
                  "start": "14:00", "confidence": 0.9},
                 root=root, now=now, cfg=cfg)
    sc.add_event({"title": "下周的事", "date": "2027-01-10",
                  "confidence": 0.9}, root=root, now=now, cfg=cfg)
    assert [e["title"] for e in sc.events_on(datetime(2026, 12, 8).date(), root)] \
        == ["今天的会"]
    up = sc.upcoming(days=14, root=root, now=now)
    assert [e["title"] for e in up] == ["今天的会"]
    print("  [OK] 查询与今日日程\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  日程 — 单元测试")
    print("=" * 50)
    print()

    test_parse_date_and_time()
    test_add_event_confidence_levels()
    test_merge_similar_event_within_three_days()
    test_cancel_by_similar_title()
    test_reminder_slots_timed_and_all_day()
    test_due_reminders_window()
    test_all_day_reminder_window_ends_at_midnight()
    test_capture_message_with_stub_llm()
    test_capture_ignores_code_and_short_messages()
    test_events_on_and_upcoming()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
