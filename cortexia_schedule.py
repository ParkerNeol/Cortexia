#!/usr/bin/env python3
"""cortexia_schedule — 日程存储与自然语言抽取。

聊天里出现的“我周五要去找一下导师”这类话，由本模块在后台交给 LLM 解析，
校验后静默写入 memory/schedule/events.json，再由守护进程算提醒。

设计：
- 只存明确了时间的事件；模糊表达宁可不记
- 低置信度进 tentative，只展示不提醒
- 同标题 ±3 天内的重复事件走合并，不制造重复提醒
- 日期归一化、取消/改期、稍后/静音都在这里处理
"""

from __future__ import annotations

import difflib
import json
import re
import uuid
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

VAULT_DIR = outbox.VAULT_DIR
CST = outbox.CST
WEEKDAYS = "一二三四五六日"

# 合并阈值：标题够像 + 日期够近，算同一条
MERGE_SIMILARITY = 0.55
MERGE_DAYS = 3
# 取消时允许在标题命中的基础上放宽日期范围
CANCEL_DAYS = 7

_TIME_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})")
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_number(text: str) -> int | None:
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 0) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(text)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

def schedule_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / "memory" / "schedule"


def events_path(root: str | Path | None = None) -> Path:
    return schedule_dir(root) / "events.json"


def load_events(root: str | Path | None = None) -> list[dict]:
    path = events_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("events") or []
    return [e for e in data if isinstance(e, dict)]


def save_events(events: list[dict], root: str | Path | None = None) -> None:
    path = events_path(root)
    lock = schedule_dir(root) / ".events.lock"
    with outbox.file_lock(lock):
        outbox.atomic_write_json(path, events)


def _with_lock(mutator, root: str | Path | None = None):
    lock = schedule_dir(root) / ".events.lock"
    with outbox.file_lock(lock):
        events = load_events(root)
        result = mutator(events)
        outbox.atomic_write_json(events_path(root), events)
        return result


# ---------------------------------------------------------------------------
# 基础解析
# ---------------------------------------------------------------------------

def parse_date(value, now: datetime | None = None) -> date | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    match = _ISO_DATE_RE.match(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    for fmt in ("%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_time(value) -> str | None:
    """归一化成 HH:MM。接受 15:00 / 15:00:00 / 15点 / 3pm。"""
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    match = _TIME_RE.search(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
        return None
    match = re.search(
        r"(凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*"
        r"([零〇一二两三四五六七八九十\d]{1,3})\s*[点时]\s*(半)?", text)
    if match:
        hour = _cn_number(match.group(2))
        if hour is not None:
            period = match.group(1) or ""
            if period in ("下午", "傍晚", "晚上") and hour < 12:
                hour += 12
            elif period == "中午" and hour < 11:
                hour += 12
            elif period == "凌晨" and hour == 12:
                hour = 0
            minute = 30 if match.group(3) else 0
            if 0 <= hour <= 23:
                return f"{hour:02d}:{minute:02d}"
    match = re.search(r"(\d{1,2})\s*(am|pm)", text)
    if match:
        hour = int(match.group(1)) % 12
        if match.group(2) == "pm":
            hour += 12
        return f"{hour:02d}:00"
    return None


def start_datetime(event: dict) -> datetime | None:
    return outbox.parse_iso(event.get("start", ""))


def event_date(event: dict) -> date | None:
    dt = start_datetime(event)
    if dt:
        return dt.date()
    return parse_date(event.get("date"))


def _norm(text: str) -> str:
    text = re.sub(r"[\s，。！？、,.!?~～：:；;\"'“”‘’（）()]", "", text or "")
    text = re.sub(r"(要去|去|要|一下|记得|帮我|安排|提醒我|我得|我需要)", "", text)
    return text.strip()


def similarity(a: str, b: str) -> float:
    try:
        from cortexia_session_extract import _fact_similarity
        return float(_fact_similarity(_norm(a), _norm(b)))
    except Exception:
        return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _new_id(now: datetime, events: list[dict]) -> str:
    base = f"evt_{now.strftime('%Y%m%d_%H%M%S')}"
    existing = {e.get("id") for e in events}
    for _ in range(100):
        candidate = f"{base}_{uuid.uuid4().hex[:4]}"
        if candidate not in existing:
            return candidate
    return f"{base}_{uuid.uuid4().hex[:8]}"


def _iso_at(day: date, hhmm: str | None = None) -> str:
    if hhmm:
        hour, minute = (int(x) for x in hhmm.split(":")[:2])
        dt = datetime(day.year, day.month, day.day, hour, minute, tzinfo=CST)
    else:
        dt = datetime(day.year, day.month, day.day, tzinfo=CST)
    return outbox.to_iso(dt)


def _iso(day: date, at: dtime) -> str:
    return outbox.to_iso(datetime(day.year, day.month, day.day,
                                 at.hour, at.minute, tzinfo=CST))


def _clean_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    out = []
    for item in value if isinstance(value, (list, tuple)) else []:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------

def add_event(candidate: dict, source: dict | None = None,
              root: str | Path | None = None, now: datetime | None = None,
              cfg: dict | None = None) -> tuple[dict | None, str]:
    """写入或合并一条日程。返回 (event, action)，action=added/merged/rejected。"""
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    extraction_cfg = cfg.get("extraction") or {}
    min_conf = float(extraction_cfg.get("min_confidence", 0.55))
    tentative_below = float(extraction_cfg.get("tentative_below", 0.75))

    title = str(candidate.get("title") or "").strip()
    day = parse_date(candidate.get("date"), now)
    if not title or not day:
        return None, "rejected"
    if day < (now.date() - timedelta(days=1)):
        return None, "rejected"

    start_text = parse_time(candidate.get("start"))
    if start_text is None and isinstance(candidate.get("date"), str):
        # LLM 偶尔把完整 ISO 塞进 date
        match = _TIME_RE.search(candidate["date"])
        if match:
            start_text = parse_time(match.group(0))
    all_day = start_text is None
    confidence = float(candidate.get("confidence", 0.7) or 0)
    if confidence < min_conf:
        return None, "rejected"
    status = "tentative" if confidence < tentative_below else "active"

    remind = []
    for value in (candidate.get("remind_minutes") or []):
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            continue
        if minutes > 0 and minutes not in remind:
            remind.append(minutes)
    remind.sort(reverse=True)

    # 条件提醒：不是固定钟点的日程，而是「满足某个条件才提醒」，例如
    # 「明天下雨就提醒带伞」。condition 由调用方给出，weather 巡检查天气命中。
    condition = candidate.get("condition")
    if isinstance(condition, dict) and str(condition.get("trigger") or "").strip():
        condition = {
            "type": str(condition.get("type") or "weather").strip().lower(),
            "trigger": str(condition.get("trigger") or "").strip().lower(),
            "message": str(condition.get("message") or "").strip(),
        }
    else:
        condition = None

    now_iso = outbox.to_iso(now)
    incoming = {
        "title": title,
        "start": _iso_at(day, start_text),
        "all_day": all_day,
        "precision": "day" if all_day else "hour",
        "place": str(candidate.get("place") or "").strip(),
        "city": str(candidate.get("city") or "").strip(),
        "people": _clean_list(candidate.get("people")),
        "remind_minutes": remind,
        "condition": condition,
        "status": status,
        "confidence": confidence,
        "source": source or {},
        "created_at": now_iso,
        "updated_at": now_iso,
    }

    def mutate(events: list[dict]):
        for event in events:
            if event.get("status") not in ("active", "tentative"):
                continue
            other_day = event_date(event)
            if not other_day or abs((other_day - day).days) > MERGE_DAYS:
                continue
            if similarity(event.get("title", ""), title) < MERGE_SIMILARITY:
                continue
            # 合并：新信息覆盖旧信息，置信度和状态取高
            event["title"] = title or event.get("title", "")
            if start_text:
                event["start"] = incoming["start"]
                event["all_day"] = False
                event["precision"] = "hour"
            elif event.get("all_day", True):
                event["start"] = incoming["start"]
            for field in ("place", "city"):
                if incoming[field]:
                    event[field] = incoming[field]
            if incoming["people"]:
                merged = list(event.get("people") or [])
                for person in incoming["people"]:
                    if person not in merged:
                        merged.append(person)
                event["people"] = merged
            if incoming["remind_minutes"]:
                event["remind_minutes"] = incoming["remind_minutes"]
            if incoming.get("condition") is not None:
                event["condition"] = incoming["condition"]
            event["confidence"] = max(float(event.get("confidence", 0)), confidence)
            if status == "active" or event.get("status") == "active":
                event["status"] = "active"
            event["updated_at"] = now_iso
            event["last_source"] = incoming["source"]
            return event, "merged"

        event = dict(incoming)
        event["id"] = _new_id(now, events)
        events.append(event)
        return event, "added"

    return _with_lock(mutate, root)


def update_event(event_id: str, fields: dict,
                 root: str | Path | None = None) -> dict | None:
    now_iso = outbox.to_iso(outbox.now_cst())

    def mutate(events: list[dict]):
        for event in events:
            if event.get("id") == event_id:
                for key in ("title", "place", "city", "adcode", "people",
                            "remind_minutes", "confidence"):
                    if key in fields:
                        event[key] = fields[key]
                if fields.get("date"):
                    day = parse_date(fields["date"])
                    if day:
                        event["start"] = _iso_at(day, parse_time(fields.get("start")))
                        event["all_day"] = parse_time(fields.get("start")) is None
                if "status" in fields:
                    event["status"] = fields["status"]
                event["updated_at"] = now_iso
                return dict(event)
        return None

    return _with_lock(mutate, root)


def set_status(event_id: str, status: str,
               root: str | Path | None = None) -> dict | None:
    if status not in ("active", "tentative", "done", "cancelled"):
        return None
    return update_event(event_id, {"status": status}, root=root)


def cancel_event(match_text: str, root: str | Path | None = None,
                 now: datetime | None = None,
                 date_hint: date | None = None) -> dict | None:
    now = now or outbox.now_cst()

    def mutate(events: list[dict]):
        best = None
        best_score = 0.0
        for event in events:
            if event.get("status") not in ("active", "tentative"):
                continue
            score = similarity(event.get("title", ""), match_text)
            other_day = event_date(event)
            if date_hint and other_day and abs((other_day - date_hint).days) > CANCEL_DAYS:
                continue
            if score > best_score:
                best, best_score = event, score
        if best is None or best_score < 0.5:
            return None
        best["status"] = "cancelled"
        best["updated_at"] = outbox.to_iso(now)
        return dict(best)

    return _with_lock(mutate, root)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def upcoming(days: int = 14, include_tentative: bool = True,
             root: str | Path | None = None,
             now: datetime | None = None) -> list[dict]:
    now = now or outbox.now_cst()
    today = now.date()
    end = today + timedelta(days=max(days, 1))
    allowed = {"active", "tentative"} if include_tentative else {"active"}
    out = []
    for event in load_events(root):
        if event.get("status") not in allowed:
            continue
        day = event_date(event)
        if not day or day < today - timedelta(days=1) or day > end:
            continue
        out.append(event)
    out.sort(key=lambda e: (e.get("start") or "", e.get("title", "")))
    return out


def events_on(day: date, root: str | Path | None = None) -> list[dict]:
    out = []
    for event in load_events(root):
        if event.get("status") != "active":
            continue
        if event_date(event) == day:
            out.append(event)
    out.sort(key=lambda e: (e.get("start") or "", e.get("title", "")))
    return out


# ---------------------------------------------------------------------------
# 提醒 slot
# ---------------------------------------------------------------------------

DEFAULT_OFFSETS = [1440, 120, 30]


def _slot_label(offset: int) -> str:
    if offset >= 1440:
        return "明天"
    if offset >= 60:
        hours = offset // 60
        return f"{hours} 小时后"
    return f"{offset} 分钟后"


def reminder_slots(event: dict, cfg: dict | None = None) -> list[dict]:
    """算出一条日程的提醒时刻。返回 [{key, due, label}]。"""
    if event.get("status") != "active":
        return []
    start = start_datetime(event)
    day = event_date(event)
    if not start or not day:
        return []

    slots = []
    seen = set()
    if event.get("all_day"):
        due = _iso(day - timedelta(days=1), dtime(20, 0))
        return [{"key": f"evt:{event.get('id')}:day_before",
                 "due": due, "label": "明天"}]

    offsets = [int(x) for x in (event.get("remind_minutes") or []) if str(x).isdigit()]
    if not offsets:
        offsets = list(DEFAULT_OFFSETS)
    for offset in offsets:
        if offset <= 0 or offset in seen:
            continue
        seen.add(offset)
        if offset == 1440:
            due_dt = datetime(day.year, day.month, day.day,
                              tzinfo=CST) - timedelta(hours=4)  # 前一天 20:00
            key = f"evt:{event.get('id')}:day_before"
        else:
            due_dt = start - timedelta(minutes=offset)
            key = f"evt:{event.get('id')}:t{offset}"
        slots.append({
            "key": key,
            "due": outbox.to_iso(due_dt),
            "label": _slot_label(offset),
        })
    return slots


def due_reminders(now: datetime | None = None,
                  root: str | Path | None = None,
                  cfg: dict | None = None,
                  events: list[dict] | None = None) -> list[dict]:
    """当前时刻应该发的提醒。已发过的由 outbox 去重，这里只算时间窗口。"""
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    events = events if events is not None else load_events(root)
    out = []
    for event in events:
        if event.get("status") != "active":
            continue
        start = start_datetime(event)
        day = event_date(event)
        if not start or not day:
            continue
        day_start = datetime(day.year, day.month, day.day, tzinfo=CST)
        for slot in reminder_slots(event, cfg):
            due = outbox.parse_iso(slot["due"])
            if not due:
                continue
            valid_until = day_start if slot["key"].endswith(":day_before") else start
            if due <= now < valid_until:
                out.append({**slot, "event": event})
    out.sort(key=lambda x: x["due"])
    return out


def render_reminder(event: dict, label: str) -> str:
    day = event_date(event)
    start = start_datetime(event)
    when = day.strftime("%m-%d") if day else ""
    if start and not event.get("all_day"):
        when += f" {start.strftime('%H:%M')}"
    elif day:
        when += " 全天"
    lines = ["**日程提醒**", f"- {when} {event.get('title', '')}"]
    if event.get("place"):
        lines.append(f"- 地点：{event['place']}")
    if event.get("people"):
        lines.append(f"- 相关：{'、'.join(event['people'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# LLM 抽取
# ---------------------------------------------------------------------------

_SYSTEM = (
    "你是日程抽取器。从用户的话里抽出可以落库的日程操作，只输出 JSON。"
    "不要把讨论、假设、问句当成日程；不要编造用户没说的时间或地点。"
    "用户要求持续关注某类消息或网站更新（有新消息就告诉他）属于信息订阅，不是日程。"
)

_EXAMPLE = """{
  "operations": [
    {"op": "add", "title": "找导师", "date": "2026-12-11", "start": "15:00",
     "place": "", "city": "", "people": ["导师"], "remind_minutes": [],
     "confidence": 0.9}
  ]
}"""


def _date_table(now: datetime, days: int = 14) -> str:
    lines = []
    for i in range(days):
        day = (now + timedelta(days=i)).date()
        tag = {0: "今天", 1: "明天", 2: "后天"}.get(i, "")
        suffix = f" {tag}" if tag else ""
        lines.append(f"{day.isoformat()} 周{WEEKDAYS[day.weekday()]}{suffix}")
    return "\n".join(lines)


def _history_text(history: list[dict] | None, limit: int = 6) -> str:
    if not history:
        return "（无）"
    lines = []
    for item in history[-limit:]:
        role = "用户" if item.get("role") == "user" else "助手"
        text = str(item.get("content") or "").strip().replace("\n", " ")
        if text:
            lines.append(f"{role}：{text[:300]}")
    return "\n".join(lines) or "（无）"


def should_extract(message: str) -> bool:
    """轻量守门：只挡明显不是日程的消息，其余都交给 LLM 判断。"""
    text = (message or "").strip()
    if len(text) < 4:
        return False
    if text.startswith("/"):
        return False
    if "```" in text or re.search(r"^\s*(def|class|import|from)\s", text):
        return False
    if text in ("你好", "在吗", "谢谢", "好的", "嗯", "哈哈", "晚安", "早"):
        return False
    return True


def extract_operations(message: str, history: list[dict] | None = None,
                       call_llm=None, now: datetime | None = None,
                       cfg: dict | None = None,
                       root: str | Path | None = None) -> list[dict]:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    call_llm = call_llm or _default_call_llm
    max_ops = int((cfg.get("extraction") or {}).get("max_per_message", 3))

    user = (
        f"当前时间：{now.strftime('%Y-%m-%d %H:%M')} 周{WEEKDAYS[now.weekday()]}（+08:00）\n"
        f"未来日期对照：\n{_date_table(now)}\n\n"
        "最近对话：\n"
        f"{_history_text(history)}\n\n"
        f"用户这句话：{message}\n\n"
        "输出格式（只输出 JSON）：\n"
        f"{_EXAMPLE}\n\n"
        "规则：\n"
        "- date 必须是上面日期对照里的 YYYY-MM-DD；确定不了就不输出这条。\n"
        "- start 用 HH:MM；只说日期没钟点就写 null。\n"
        "- place/city/people/remind_minutes 只在用户明确提到时填写。\n"
        "- 取消写 op=cancel，title 填被取消的事件；改期写 op=update，并给新日期。\n"
        "- 用户说“稍后提醒”写 op=snooze，“别提醒了”写 op=mute，hours 可选。\n"
        "- 持续关注/订阅类需求（盯着某个网站或话题、有新消息就推送）不写日程，输出空操作。\n"
        "- confidence 0~1，表示你有多确定这是一件用户真的要去做的事。\n"
        "- 没有可抽取的操作就输出 {\"operations\": []}。\n"
        "- 不要输出 JSON 以外的任何文字。"
    )
    raw = call_llm(_SYSTEM, user, "fast")
    ops = _parse_operations(raw)
    return ops[:max_ops]


def _parse_operations(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        match = re.search(r"\[.*\]", text, re.S)
        if not match:
            return []
        try:
            data = {"operations": json.loads(match.group(0))}
        except (ValueError, TypeError):
            return []
    if isinstance(data, list):
        ops = data
    elif isinstance(data, dict):
        ops = data.get("operations") or data.get("events") or []
    else:
        return []
    return [op for op in ops if isinstance(op, dict)]


def _default_call_llm(system: str, user: str, tier: str = "") -> str:
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("schedule.extract", system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user, tier=tier)
    except Exception:
        return ""


def _log_extract(record: dict, root: str | Path | None = None) -> None:
    path = outbox.proactive_dir(root) / "extract_log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".jsonl.1"))
    except OSError:
        pass
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def apply_operations(operations: list[dict], source: dict | None = None,
                     root: str | Path | None = None,
                     now: datetime | None = None,
                     cfg: dict | None = None) -> dict:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    stats = {"added": 0, "merged": 0, "cancelled": 0, "snoozed": 0,
             "muted": 0, "rejected": 0}
    for op in operations:
        kind = str(op.get("op") or "add").lower()
        title = str(op.get("title") or "").strip()
        day = parse_date(op.get("date"), now)
        try:
            if kind in ("add", "update"):
                event, action = add_event(op, source=source, root=root,
                                          now=now, cfg=cfg)
                if action == "added":
                    stats["added"] += 1
                elif action == "merged":
                    stats["merged"] += 1
                else:
                    stats["rejected"] += 1
            elif kind == "cancel":
                event = cancel_event(title, root=root, now=now, date_hint=day)
                stats["cancelled" if event else "rejected"] += 1
            elif kind in ("snooze", "mute"):
                key = _matching_key(title, day, root, now)
                hours = float(op.get("hours") or (1 if kind == "snooze" else 168))
                if key:
                    if kind == "snooze":
                        outbox.snooze(key, hours=hours, root=root, now=now)
                        stats["snoozed"] += 1
                    else:
                        outbox.mute(key, hours=hours, root=root, now=now)
                        stats["muted"] += 1
                else:
                    stats["rejected"] += 1
            else:
                stats["rejected"] += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
            stats["rejected"] += 1
            _log_extract({"at": outbox.to_iso(now), "op": op,
                          "error": f"{type(exc).__name__}: {exc}"}, root)
    return stats


def _matching_key(title: str, day: date | None,
                  root: str | Path | None, now: datetime) -> str | None:
    best = None
    best_score = 0.0
    for event in load_events(root):
        if event.get("status") not in ("active", "tentative"):
            continue
        other_day = event_date(event)
        if day and other_day and abs((other_day - day).days) > CANCEL_DAYS:
            continue
        score = similarity(event.get("title", ""), title)
        if score > best_score:
            best, best_score = event, score
    if best is None or best_score < 0.5:
        return None
    return f"evt:{best.get('id')}:"


def capture_message(message: str, history: list[dict] | None = None,
                    session_id: str = "", root: str | Path | None = None,
                    now: datetime | None = None, cfg: dict | None = None,
                    call_llm=None) -> dict:
    """聊天后置钩子：抽取并落库。失败只记日志，不影响对话。"""
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    if not should_extract(message):
        return {"skipped": True}

    ops = extract_operations(message, history=history, call_llm=call_llm,
                             now=now, cfg=cfg, root=root)
    source = {"session_id": session_id, "message": message[:500],
              "at": outbox.to_iso(now)}
    stats = apply_operations(ops, source=source, root=root, now=now, cfg=cfg)
    _log_extract({"at": outbox.to_iso(now), "message": message[:500],
                  "operations": ops, "stats": stats}, root)
    return stats
