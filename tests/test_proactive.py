#!/usr/bin/env python3
"""test_proactive.py — 主动性（M5）单元测试

覆盖：提醒窗口、同条一天一次、频率闸门、静默时段、逾期追三天上限、判定表。
不依赖真实数据。

运行:
    python tests/test_proactive.py
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_proactive as cp


def _stub_commitments(items: list[dict]) -> None:
    cp._load_commitments = lambda: list(items)


def _state(sent: int = 0, reminders: dict | None = None, date: str = "2026-11-29") -> dict:
    return {"date": date, "sent_today": sent, "reminders": reminders or {}}


def test_day_before_window():
    """到期前一天 20:00 触发。"""
    _stub_commitments([{"id": "c1", "text": "测腰围", "due": "2026-11-30", "status": "open"}])
    rs = cp.due_reminders(datetime(2026, 11, 29, 20, 0), _state())
    assert len(rs) == 1 and rs[0]["slot"] == "day_before"
    # 19:00 不触发
    assert not cp.due_reminders(datetime(2026, 11, 29, 19, 0), _state())
    print("  [OK] 到期前一天窗口\n")


def test_due_day_window():
    """到期当天 09:00 触发。"""
    _stub_commitments([{"id": "c1", "text": "测腰围", "due": "2026-11-30", "status": "open"}])
    rs = cp.due_reminders(datetime(2026, 11, 30, 9, 0), _state(date="2026-11-30"))
    assert len(rs) == 1 and rs[0]["slot"] == "due_day"
    print("  [OK] 到期当天窗口\n")


def test_overdue_window_and_cap():
    """逾期后每天 09:00，最多追三天。"""
    _stub_commitments([{"id": "c1", "text": "测腰围", "due": "2026-11-16", "status": "open"}])
    # 逾期第 1/2/3 天触发
    for d in (17, 18, 19):
        rs = cp.due_reminders(datetime(2026, 11, d, 9, 0), _state(date=f"2026-11-{d}"))
        assert len(rs) == 1 and rs[0]["slot"] == "overdue", f"第 {d} 天应触发"
    # 第 4 天不追
    assert not cp.due_reminders(datetime(2026, 11, 20, 9, 0), _state(date="2026-11-20"))
    print("  [OK] 逾期窗口与三天上限\n")


def test_same_commitment_once_per_day():
    """同一条承诺一天最多提醒一次。"""
    _stub_commitments([{"id": "c1", "text": "测腰围", "due": "2026-11-30", "status": "open"}])
    state = _state(reminders={"c1": {"last": "2026-11-29T20:00:00", "count": 1}})
    rs = cp.due_reminders(datetime(2026, 11, 29, 20, 30), state)
    assert not rs
    print("  [OK] 同条一天一次\n")


def test_gate_daily_cap():
    """每天上限 3 条。"""
    now = datetime(2026, 11, 29, 20, 0)
    ok, _ = cp.gate(now, _state(sent=2))
    assert ok
    ok2, reason = cp.gate(now, _state(sent=3))
    assert not ok2 and "上限" in reason
    print("  [OK] 每日上限\n")


def test_gate_quiet_hours():
    """23:00-07:00 静默。"""
    assert cp.in_quiet_hours(datetime(2026, 11, 29, 23, 0))
    assert cp.in_quiet_hours(datetime(2026, 11, 29, 2, 0))
    assert cp.in_quiet_hours(datetime(2026, 11, 29, 6, 59))
    assert not cp.in_quiet_hours(datetime(2026, 11, 29, 7, 0))
    assert not cp.in_quiet_hours(datetime(2026, 11, 29, 22, 59))
    print("  [OK] 静默时段\n")


def test_mark_sent():
    """记录已发，计数递增。"""
    state = _state()
    cp.mark_sent(state, [{"id": "c1"}, {"id": "c2"}], datetime(2026, 11, 29, 20, 0))
    assert state["sent_today"] == 2
    assert state["reminders"]["c1"]["count"] == 1
    # 再发一次同一条，count 累加
    cp.mark_sent(state, [{"id": "c1"}], datetime(2026, 11, 30, 9, 0))
    assert state["reminders"]["c1"]["count"] == 2
    print("  [OK] 记录已发\n")


def test_roll_day():
    """跨天重置当日计数，提醒记录保留。"""
    state = {"date": "2026-11-28", "sent_today": 3,
             "reminders": {"c1": {"last": "2026-11-28T20:00:00", "count": 1}}}
    out = cp._roll_day(state, "2026-11-29")
    assert out["sent_today"] == 0
    assert out["date"] == "2026-11-29"
    assert "c1" in out["reminders"]
    print("  [OK] 跨天重置\n")


def test_decision_table():
    """先问还是先做。"""
    assert cp.decide("x", readonly=True)[0] == "do"
    assert cp.decide("x", reversible=True)[0] == "do_logged"
    assert cp.decide("x", external=True)[0] == "ask"
    assert cp.decide("x", involves_money_or_others=True)[0] == "ask"
    assert cp.decide("x", info_sufficient=False)[0] == "ask_min"
    assert cp.decide("x", rejected_before=True)[0] == "skip"
    print("  [OK] 判定表\n")


def test_render():
    """渲染格式。"""
    md = cp.render_reminder([
        {"id": "c1", "text": "测腰围", "due": "2026-11-30", "slot": "day_before"},
    ])
    assert "承诺提醒" in md
    assert "明天到期" in md
    assert "测腰围（2026-11-30）" in md
    print("  [OK] 渲染\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  主动性 — 单元测试")
    print("=" * 50)
    print()

    test_day_before_window()
    test_due_day_window()
    test_overdue_window_and_cap()
    test_same_commitment_once_per_day()
    test_gate_daily_cap()
    test_gate_quiet_hours()
    test_mark_sent()
    test_roll_day()
    test_decision_table()
    test_render()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
