#!/usr/bin/env python3
"""cortexia_proactive — 主动性（M5）

该开口的时候先开口，该闭嘴的时候别打扰。三件事：

  1. 承诺跟进：到期前一天 20:00、到期当天 09:00、逾期后每天 09:00，最多追三天
  2. 频率闸门：每天主动开口上限 3 次（晨报算 1 次），23:00-07:00 不发
  3. 先问还是先做：判定表，命中第一条就停

状态记在 .cortexia/proactive_state.json，用来保证"同一条承诺一天最多提醒一次"。

用法:
    python cortexia_proactive.py              # 算出该提醒的，写 pending
    python cortexia_proactive.py --dry-run    # 只打印
    python cortexia_proactive.py --at 2026-11-29T20:00  # 指定时刻（调试）
"""

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

VAULT_DIR = Path(__import__("os").environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
STATE_FILE = VAULT_DIR / ".cortexia" / "proactive_state.json"

# 每天主动开口上限（晨报算 1 次）
DAILY_CAP = 3
# 静默时段：23:00 到 07:00 不发
QUIET_START = 23
QUIET_END = 7
# 逾期后最多追几天
MAX_CHASE_DAYS = 3


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"date": "", "sent_today": 0, "reminders": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "date": data.get("date", ""),
            "sent_today": int(data.get("sent_today", 0)),
            "reminders": data.get("reminders", {}) or {},
        }
    except Exception:
        return {"date": "", "sent_today": 0, "reminders": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _roll_day(state: dict, today: str) -> dict:
    """跨天重置当日计数。提醒记录保留（要判断追了几天）。"""
    if state.get("date") != today:
        state["date"] = today
        state["sent_today"] = 0
    return state


# ---------------------------------------------------------------------------
# 频率闸门
# ---------------------------------------------------------------------------

def in_quiet_hours(now: datetime) -> bool:
    """23:00 到 07:00 是静默时段。"""
    return now.hour >= QUIET_START or now.hour < QUIET_END


def gate(now: datetime, state: dict) -> tuple[bool, str]:
    """能不能发。返回 (可以, 原因)。"""
    if in_quiet_hours(now):
        return False, f"静默时段（{QUIET_START}:00-{QUIET_END}:00）"
    if state.get("sent_today", 0) >= DAILY_CAP:
        return False, f"今天已发 {state['sent_today']} 条，达到上限 {DAILY_CAP}"
    return True, ""


# ---------------------------------------------------------------------------
# 承诺跟进
# ---------------------------------------------------------------------------

def _load_commitments() -> list[dict]:
    try:
        from cortexia_session_extract import load_commitments
        return load_commitments()
    except Exception:
        return []


def _due_date(c: dict) -> str:
    return (c.get("due") or "")[:10]


def _reminder_slot(now: datetime, due: str) -> str | None:
    """当前时刻是否落在某条承诺的提醒窗口里。返回提醒类型或 None。

    窗口：
      到期前一天 20:00  -> "day_before"
      到期当天   09:00  -> "due_day"
      逾期后每天 09:00  -> "overdue"
    """
    today = now.strftime("%Y-%m-%d")
    if not due:
        return None

    if due > today:
        # 到期前一天，20 点
        tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        if due == tomorrow and now.hour == 20:
            return "day_before"
        return None

    if due == today and now.hour == 9:
        return "due_day"

    if due < today and now.hour == 9:
        # 逾期后最多追 MAX_CHASE_DAYS 天
        try:
            due_dt = datetime.strptime(due, "%Y-%m-%d")
            days_over = (now.replace(hour=0, minute=0, second=0, microsecond=0) - due_dt).days
        except Exception:
            return None
        if 1 <= days_over <= MAX_CHASE_DAYS:
            return "overdue"
    return None


def due_reminders(now: datetime, state: dict) -> list[dict]:
    """算出该提醒哪些承诺。同一条一天最多一次。"""
    today = now.strftime("%Y-%m-%d")
    out = []
    for c in _load_commitments():
        if c.get("status") != "open":
            continue
        cid = c.get("id", "")
        due = _due_date(c)
        slot = _reminder_slot(now, due)
        if not slot:
            continue
        # 同一条一天最多提醒一次
        rec = state.get("reminders", {}).get(cid) or {}
        if (rec.get("last") or "")[:10] == today:
            continue
        out.append({
            "id": cid,
            "text": c.get("text", ""),
            "due": due,
            "slot": slot,
        })
    return out


def mark_sent(state: dict, reminders: list[dict], now: datetime) -> dict:
    """记录已提醒。"""
    stamp = now.isoformat(timespec="seconds")
    for r in reminders:
        cid = r["id"]
        rec = state["reminders"].get(cid) or {"last": "", "count": 0}
        rec["last"] = stamp
        rec["count"] = int(rec.get("count", 0)) + 1
        state["reminders"][cid] = rec
    state["sent_today"] = int(state.get("sent_today", 0)) + len(reminders)
    return state


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

SLOT_TITLES = {
    "day_before": "明天到期",
    "due_day": "今天到期",
    "overdue": "已逾期",
}


def render_reminder(reminders: list[dict]) -> str:
    """渲染成企业微信 markdown。"""
    lines = ["**承诺提醒**", ""]
    for r in reminders:
        title = SLOT_TITLES.get(r["slot"], "提醒")
        lines.append(f"- [{title}] {r['text']}（{r['due']}）")
    return "\n".join(lines).strip()

# ---------------------------------------------------------------------------
# 先问还是先做
# ---------------------------------------------------------------------------

# 判定表，从上到下命中第一条就停
DECISION_TABLE = [
    ("do", "只读、可撤销、只动自己的数据", "直接做，做完报一句结果"),
    ("do_logged", "会改记忆或文件，但能回滚", "直接做，留痕，给撤销路径"),
    ("ask", "对外可见、不可撤销、涉及钱或他人", "先问，一次说清做什么、影响谁"),
    ("ask_min", "判断标准不清、信息不够", "问最小的那个问题，不猜"),
    ("skip", "用户明确拒绝过的同类动作", "不再提，除非条件真的变了"),
]


def decide(action: str, *, readonly: bool = False, reversible: bool = True,
           external: bool = False, involves_money_or_others: bool = False,
           info_sufficient: bool = True, rejected_before: bool = False) -> tuple[str, str]:
    """先问还是先做。返回 (decision, 说明)。

    decision: do / do_logged / ask / ask_min / skip
    """
    if rejected_before:
        return "skip", DECISION_TABLE[4][2]
    if external or involves_money_or_others or not reversible:
        return "ask", DECISION_TABLE[2][2]
    if not info_sufficient:
        return "ask_min", DECISION_TABLE[3][2]
    if readonly:
        return "do", DECISION_TABLE[0][2]
    return "do_logged", DECISION_TABLE[1][2]


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run(now: datetime, dry_run: bool = False) -> str:
    """跑一轮主动性检查。返回推送内容（空表示不发）。"""
    today = now.strftime("%Y-%m-%d")
    state = _roll_day(load_state(), today)

    ok, reason = gate(now, state)
    if not ok:
        print(f"  不发: {reason}")
        return ""

    reminders = due_reminders(now, state)
    if not reminders:
        print("  没有需要提醒的承诺。")
        return ""

    content = render_reminder(reminders)
    print(content)

    if not dry_run:
        mark_sent(state, reminders, now)
        save_state(state)
        import cortexia_outbox as outbox
        for reminder in reminders:
            key = f"commit:{reminder['id']}:{today}:{reminder['slot']}"
            item = outbox.enqueue(
                "reminder", key, "承诺提醒",
                render_reminder([reminder]),
                priority="normal", root=VAULT_DIR, now=now,
            )
            if item:
                print(f"\n  [OK] 已写入待推送: {item['id']}")
    return content


def main() -> None:
    parser = argparse.ArgumentParser(description="主动性提醒")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    parser.add_argument("--at", default=None, help="指定时刻 ISO 格式（调试）")
    args = parser.parse_args()

    now = datetime.now()
    if args.at:
        try:
            now = datetime.fromisoformat(args.at)
        except ValueError:
            print(f"  时刻格式错误: {args.at}")
            return

    run(now, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
