"""schedule 插件入口：把 cortexia_schedule 的日程能力暴露成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations


def _root(ctx):
    root = getattr(ctx, "vault_dir", None)
    return root


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _brief(event: dict) -> dict:
    return {
        "id": event.get("id"),
        "title": event.get("title"),
        "start": event.get("start"),
        "all_day": event.get("all_day"),
        "status": event.get("status"),
        "place": event.get("place") or "",
        "remind_minutes": event.get("remind_minutes") or [],
    }


def execute(tool_name: str, args: dict, ctx) -> dict:
    try:
        import cortexia_schedule as sched
    except Exception as exc:  # noqa: BLE001
        return _fail(f"日程模块不可用: {exc}")

    args = args or {}
    root = _root(ctx)

    if tool_name == "schedule_list":
        try:
            days = int(args.get("days", 14) or 14)
        except (TypeError, ValueError):
            days = 14
        days = max(1, min(days, 90))
        try:
            events = sched.upcoming(days=days, include_tentative=True, root=root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取日程失败: {exc}")
        return _ok(days=days, events=[_brief(e) for e in events])

    if tool_name == "schedule_add":
        title = str(args.get("title") or "").strip()
        date = str(args.get("date") or "").strip()
        if not title:
            return _fail("缺少 title（要做的事）")
        if not date:
            return _fail("缺少 date（YYYY-MM-DD）")
        remind = args.get("remind_minutes") or []
        if not isinstance(remind, list):
            remind = []
        condition = args.get("condition")
        if not isinstance(condition, dict):
            condition = None
        candidate = {
            "title": title,
            "date": date,
            "start": args.get("time") or None,
            "place": str(args.get("place") or "").strip(),
            "city": str(args.get("city") or "").strip(),
            "remind_minutes": remind,
            "condition": condition,
            # 用户在对话里明确要求，按高置信度直接建成 active
            "confidence": 0.95,
        }
        try:
            event, action = sched.add_event(
                candidate, source={"channel": "chat", "tool": "schedule_add"}, root=root
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(f"写入日程失败: {exc}")
        if event is None:
            return _fail("日程未成立：日期/标题不合法，或与已有日程重复被拒绝")
        return _ok(action=action, event=_brief(event))

    if tool_name == "schedule_cancel":
        query = str(args.get("query") or "").strip()
        if not query:
            return _fail("缺少 query（要取消的事）")
        try:
            event = sched.cancel_event(query, root=root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"取消日程失败: {exc}")
        if event is None:
            return _fail("没有找到足够相似的日程，可能已经取消或标题对不上")
        return _ok(event=_brief(event))

    if tool_name in ("course_import", "course_list", "course_clear"):
        try:
            import cortexia_courses as courses
        except Exception as exc:  # noqa: BLE001
            return _fail(f"课程表模块不可用: {exc}")

        if tool_name == "course_import":
            raw_courses = args.get("courses")
            if not isinstance(raw_courses, list) or not raw_courses:
                return _fail("缺少 courses（结构化课程列表）")
            semester_start = str(args.get("semester_start") or "").strip() or None
            try:
                result = courses.save_courses(raw_courses, semester_start, root=root)
            except Exception as exc:  # noqa: BLE001
                return _fail(f"保存课程表失败: {exc}")
            note = f"（{result['dropped']} 项字段不完整被丢弃）" if result["dropped"] else ""
            return _ok(
                saved=result["saved"],
                semester_start=result["semester_start"] or "",
                summary=f"已导入 {result['saved']} 门课 {note}",
            )

        if tool_name == "course_list":
            try:
                stored = courses.load_courses(root)
            except Exception as exc:  # noqa: BLE001
                return _fail(f"读取课程表失败: {exc}")
            return _ok(count=len(stored), courses=stored)

        try:
            courses.clear_courses(root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"清空课程表失败: {exc}")
        return _ok(summary="课程表已清空")

    return _fail(f"未知工具: {tool_name}")
