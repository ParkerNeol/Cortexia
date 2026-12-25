"""watch 插件入口：把 cortexia_watch 的信息源订阅能力暴露成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import hashlib
import re


def _root(ctx):
    return getattr(ctx, "vault_dir", None)


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _default_id(name: str, url: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    digest = hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:6]
    return f"{slug[:24] or 'watch'}-{digest}"


def _source_summary(source: dict, entry: dict) -> dict:
    pending = entry.get("pending") or []
    return {
        "id": source.get("id"),
        "name": source.get("name") or source.get("id"),
        "url": source.get("url"),
        "type": source.get("type") or "html",
        "enabled": source.get("enabled", True) is not False,
        "interval_hours": source.get("interval_hours"),
        "topics": source.get("topics") or [],
        "last_scan": entry.get("last_scan") or "",
        "failures": int(entry.get("failures") or 0),
        "muted_until": entry.get("muted_until") or "",
        "pending": len(pending),
        "pending_titles": [item.get("title", "") for item in pending[-5:]],
    }


def execute(tool_name: str, args: dict, ctx) -> dict:
    try:
        import cortexia_watch as watch
    except Exception as exc:  # noqa: BLE001
        return _fail(f"信息源模块不可用: {exc}")

    args = args or {}
    root = _root(ctx)

    if tool_name == "watch_list":
        try:
            sources = watch.load_sources(root)
            state = watch.load_state(root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取信息源失败: {exc}")
        entries = state.get("sources") or {}
        return _ok(
            count=len(sources),
            sources=[_source_summary(s, entries.get(str(s.get("id")), {}))
                     for s in sources],
        )

    if tool_name == "watch_add":
        name = str(args.get("name") or "").strip()
        url = str(args.get("url") or "").strip()
        if not name:
            return _fail("缺少 name（信息源名称）")
        if not url.startswith(("http://", "https://")):
            return _fail("url 必须是 http/https 的列表页地址")

        source_type = str(args.get("type") or "html").lower()
        if source_type not in ("html", "rss"):
            return _fail("type 只能是 html 或 rss")

        try:
            existing = watch.load_sources(root)
        except Exception:  # noqa: BLE001
            existing = []
        same = next((s for s in existing if s.get("url") == url), None)
        source_id = (str(args.get("id") or "").strip()
                     or (same or {}).get("id")
                     or _default_id(name, url))

        source = {
            "id": source_id,
            "name": name,
            "type": source_type,
            "url": url,
            "enabled": args.get("enabled", True) is not False,
        }
        try:
            source["interval_hours"] = max(1, int(args.get("interval_hours") or 6))
        except (TypeError, ValueError):
            source["interval_hours"] = 6
        topics = args.get("topics")
        if isinstance(topics, list):
            source["topics"] = [str(t).strip() for t in topics if str(t).strip()]
        if not source.get("topics"):
            # 模型偶尔漏填 topics；从名称里拆词兜底，避免退化成全局 AI 兴趣
            parts = [p for p in re.split(r"[·/、,，\s\-—]+", name)
                     if len(p) >= 2]
            if parts:
                source["topics"] = parts
        for key in ("include", "exclude", "url_include"):
            value = str(args.get(key) or "").strip()
            if value:
                source[key] = value
        if args.get("render"):
            source["render"] = True

        try:
            saved, action = watch.upsert_source(source, root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"保存信息源失败: {exc}")
        return _ok(
            action=action,
            source={
                "id": saved.get("id"),
                "name": saved.get("name"),
                "url": saved.get("url"),
                "interval_hours": saved.get("interval_hours"),
                "topics": saved.get("topics") or [],
            },
            summary=(f"已{'更新' if action == 'updated' else '登记'}信息源："
                     f"{saved.get('name')}（每 {saved.get('interval_hours')} 小时扫描，"
                     f"需要时用 watch_scan 手动看新内容）"),
        )

    if tool_name == "watch_scan":
        source_id = str(args.get("id") or "").strip()
        try:
            sources = watch.load_sources(root)
            state = watch.load_state(root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取信息源失败: {exc}")
        if source_id:
            sources = [s for s in sources if s.get("id") == source_id]
            if not sources:
                return _fail(f"没有这个信息源: {source_id}")
        try:
            stats = watch.scan_sources(sources, state, root=root, force=True)
            watch.save_state(state, root)
        except Exception as exc:  # noqa: BLE001
            import traceback
            return _fail(f"扫描失败: {exc} | {traceback.format_exc()[-600:]}")
        selected = [s for s in sources if s.get("id") in (state.get("sources") or {})]
        entries = state.get("sources") or {}
        return _ok(
            stats=stats,
            sources=[_source_summary(s, entries.get(str(s.get("id")), {}))
                     for s in selected],
            summary=(f"扫描 {stats.get('scanned', 0)} 个源，"
                     f"新增 {stats.get('new', 0)} 条，"
                     f"筛出 {stats.get('kept', 0)} 条待推送"),
        )

    if tool_name == "watch_remove":
        query = str(args.get("query") or "").strip()
        if not query:
            return _fail("缺少 query（信息源 id 或名称）")
        try:
            sources = watch.load_sources(root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取信息源失败: {exc}")
        matches = [s for s in sources
                   if s.get("id") == query or str(s.get("name") or "") == query]
        if not matches and len(sources) >= 1:
            lowered = query.lower()
            matches = [s for s in sources
                       if lowered in str(s.get("name") or "").lower()
                       or lowered in str(s.get("id") or "").lower()]
        if not matches:
            return _fail(f"没有找到匹配的信息源: {query}")
        if len(matches) > 1:
            return _fail("匹配到多个信息源，请指定 id: "
                         + "、".join(str(s.get("id")) for s in matches))
        try:
            removed = watch.remove_source(matches[0].get("id"), root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"取消订阅失败: {exc}")
        return _ok(removed={"id": removed.get("id"), "name": removed.get("name")},
                   summary=f"已取消订阅：{removed.get('name')}")

    return _fail(f"未知工具: {tool_name}")
