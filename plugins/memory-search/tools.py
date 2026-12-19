"""memory-search 插件入口：记忆检索与句柄详情。

实现放在 cortexia_memory_search，CLI 的机器可读接口也共用同一份。
权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations


def _fail(message: str) -> dict:
    return {"ok": False, "error": message, "code": "INVALID_ARG"}


def _open_ref(ref: str, session_id: str, max_chars: int) -> dict:
    from cortexia_memory_search import open_detail

    return open_detail(ref, session_id, max_chars)


def execute(tool_name: str, args: dict, ctx) -> dict:
    if tool_name not in ("memory_search", "memory_open"):
        return _fail(f"未知工具: {tool_name}")
    args = args or {}
    session_id = str(getattr(ctx, "session_id", "") or "")

    if tool_name == "memory_open":
        ref = str(args.get("ref") or "").strip()
        if not ref:
            return _fail("缺少 ref（记忆句柄，如 m3）")
        try:
            max_chars = int(args.get("max_chars") or 6000)
        except (TypeError, ValueError):
            max_chars = 6000
        return _open_ref(ref, session_id, max_chars)

    query = str(args.get("query") or "").strip()
    if not query:
        return _fail("缺少 query（要查的线索）")
    scope = str(args.get("scope") or "all")
    try:
        limit = int(args.get("limit") or 8)
    except (TypeError, ValueError):
        limit = 8
    limit = max(1, min(limit, 30))

    from cortexia_memory_search import search

    return search(query, scope=scope, limit=limit, session_id=session_id)
