"""session-export 插件入口：把会话日志导出成 Markdown。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

from pathlib import Path

_fresh_module = None


def _session_module(ctx):
    """取 cortexia_session_extract；宿主进程里是旧模块时从文件重新加载。

    API 后端长期驻留，sys.modules 里的模块是启动时那份。改过源码没重启时
    `import` 会命中旧对象，缺新函数。这里按文件重新加载一次并缓存。
    """
    global _fresh_module
    try:
        import cortexia_session_extract as se
        if hasattr(se, "export_session"):
            return se
    except Exception:  # noqa: BLE001
        pass

    if _fresh_module is not None and hasattr(_fresh_module, "export_session"):
        return _fresh_module

    root = Path(getattr(ctx, "vault_dir", "."))
    source = root / "cortexia_session_extract.py"
    if not source.is_file():
        raise RuntimeError(f"找不到 cortexia_session_extract.py: {source}")

    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cortexia_session_extract_fresh", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _fresh_module = module
    return module


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    root = getattr(ctx, "vault_dir", None)
    if root is None:
        return _fail("缺少项目根目录")

    try:
        se = _session_module(ctx)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"会话模块不可用: {exc}")

    if tool_name == "session_list":
        try:
            limit = int(args.get("limit", 10) or 10)
        except (TypeError, ValueError):
            limit = 10
        rows = se.list_session_logs(root, limit=max(1, min(limit, 50)))
        return _ok(sessions=rows)

    if tool_name == "session_export":
        session_id = str(args.get("session_id") or "").strip()
        if not session_id:
            session_id = str(getattr(ctx, "session_id", "") or "").strip()
        try:
            result = se.export_session(
                root,
                session_id=session_id,
                output=str(args.get("output") or ""),
                from_time=str(args.get("from") or ""),
                to_time=str(args.get("to") or ""),
                keyword=str(args.get("keyword") or ""),
                title=str(args.get("title") or ""),
            )
        except (FileNotFoundError, ValueError) as exc:
            return _fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            return _fail(f"导出失败: {type(exc).__name__}: {exc}")
        return _ok(**result)

    return _fail(f"未知工具: {tool_name}")
