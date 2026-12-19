#!/usr/bin/env python3
"""cortexia_courses — 课程表存储与当周展开。

用户发来课程表文件（Excel/Word 等），模型读出结构化课程列表后调用
course_import 写入 memory/courses.json。之后任何规划（聊天排日程、
主动提醒规划）按当周日期展开成占用时段，注入上下文。

课程字段：
  name        课程名
  weekday     1-7，周一=1
  start/end   HH:MM
  weeks       周次列表；为 null 表示整学期
  pattern     "all" / "odd"（单周）/ "even"（双周），weeks 为 null 时生效
  place       地点，可空
  teacher     教师，可空
学期起点 semester_start 由导入时提供，用于把日历日期换算成第几教学周。
缺省时退回 ISO 周数（会有漂移，但总比没有强）。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

VAULT_DIR = outbox.VAULT_DIR


def courses_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / "memory" / "courses.json"


def load_courses(root: str | Path | None = None) -> list[dict]:
    path = courses_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    courses = data.get("courses") if isinstance(data, dict) else data
    return [c for c in courses if isinstance(c, dict)] if isinstance(courses, list) else []


def _validate(course: dict) -> dict | None:
    name = str(course.get("name") or "").strip()
    try:
        weekday = int(course.get("weekday") or 0)
    except (TypeError, ValueError):
        weekday = 0
    start = _hhmm(course.get("start"))
    end = _hhmm(course.get("end"))
    if not name or not (1 <= weekday <= 7) or not start or not end:
        return None
    weeks = course.get("weeks")
    if isinstance(weeks, list):
        weeks = sorted({int(w) for w in weeks if str(w).strip().isdigit()})
        weeks = weeks or None
    pattern = str(course.get("pattern") or "all").strip().lower()
    if pattern not in ("all", "odd", "even"):
        pattern = "all"
    return {
        "name": name,
        "weekday": weekday,
        "start": start,
        "end": end,
        "weeks": weeks,
        "pattern": pattern,
        "place": str(course.get("place") or "").strip(),
        "teacher": str(course.get("teacher") or "").strip(),
    }


def _hhmm(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%H:%M", "%H:%M:%S", "%H:%M.%S"):
        try:
            return datetime.strptime(text[:8] if fmt == "%H:%M" else text[:8], fmt).strftime("%H:%M")
        except ValueError:
            continue
    parts = text.split(":")
    if len(parts) >= 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return None


def save_courses(courses: list[dict], semester_start: str | None = None,
                 root: str | Path | None = None) -> dict:
    """校验并覆盖写入课程表。返回 {ok, saved, dropped, semester_start}。"""
    root = Path(root or VAULT_DIR)
    valid, dropped = [], 0
    for raw in courses or []:
        item = _validate(raw)
        if item:
            valid.append(item)
        else:
            dropped += 1
    data = {
        "semester_start": (semester_start or "").strip() or None,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "courses": valid,
    }
    path = courses_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "saved": len(valid), "dropped": dropped,
            "semester_start": data["semester_start"]}


def clear_courses(root: str | Path | None = None) -> dict:
    path = courses_path(root)
    if path.exists():
        path.unlink()
    return {"ok": True}


def _teaching_week(reference: date, semester_start: str | None) -> int | None:
    if semester_start:
        try:
            start = datetime.strptime(semester_start, "%Y-%m-%d").date()
        except ValueError:
            start = None
        if start and reference >= start:
            return (reference - start).days // 7 + 1
    return reference.isocalendar()[1]


def _week_matches(teaching_week: int, course: dict) -> bool:
    weeks = course.get("weeks")
    if weeks is not None and teaching_week not in weeks:
        return False
    pattern = course.get("pattern") or "all"
    if pattern == "odd" and teaching_week % 2 == 0:
        return False
    if pattern == "even" and teaching_week % 2 == 1:
        return False
    return True


def week_slot(course: dict, reference: date) -> dict | None:
    """课程落在 reference 当天的占用时段；不落空返回 None。"""
    weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    try:
        course_weekday = int(course.get("weekday") or 0)
    except (TypeError, ValueError):
        return None
    if course_weekday != reference.isoweekday():
        return None
    return {
        "course": course.get("name", ""),
        "start": course.get("start", ""),
        "end": course.get("end", ""),
        "place": course.get("place", ""),
        "day": weekday_names[reference.isoweekday() - 1],
        "date": reference.strftime("%Y-%m-%d"),
    }


def week_text(reference: date | None = None, days: int = 7,
              root: str | Path | None = None) -> str:
    """把 reference 起 days 天的课程占用拼成注入文本。无课程返回空串。"""
    root = Path(root or VAULT_DIR)
    courses = load_courses(root)
    if not courses:
        return ""
    semester_start = None
    try:
        data = json.loads(courses_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            semester_start = data.get("semester_start") or None
    except (OSError, json.JSONDecodeError):
        pass
    today = reference or date.today()
    lines = []
    for offset in range(days):
        day = today + timedelta(days=offset)
        teaching_week = _teaching_week(day, semester_start)
        slots = []
        for course in courses:
            if teaching_week is None or not _week_matches(teaching_week, course):
                continue
            slot = week_slot(course, day)
            if slot:
                slots.append(slot)
        if not slots:
            continue
        day_label = "今天" if offset == 0 else ("明天" if offset == 1 else day.strftime("%m-%d"))
        for slot in sorted(slots, key=lambda s: s["start"]):
            place = f" @{slot['place']}" if slot["place"] else ""
            lines.append(f"{day_label} {slot['start']}-{slot['end']} {slot['course']}{place}")
    if not lines:
        return ""
    header = "课程表（按导入的学期周次展开，规划日程时避开这些时段）"
    return header + "\n" + "\n".join(lines)


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "week"
    if cmd == "week":
        print(week_text(days=int(sys.argv[2]) if len(sys.argv) > 2 else 7))
    else:
        print(json.dumps(load_courses(), ensure_ascii=False))
