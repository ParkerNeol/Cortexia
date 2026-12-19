"""devtools 插件：工程探针与构建/测试执行。

检测逻辑全在 cortexia_project_probe.py。这里只做路径解析和分发。
权限由框架层按 manifest 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import cortexia_project_probe as probe
from cortexia_workspace import WorkspaceViolation

_VALID_ACTIONS = ("auto", "install", "build", "test", "run", "lint")


def _fail(message: str, **payload) -> dict:
    return {"ok": False, "error": message, **payload}


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _resolve_dir(ctx, path):
    return ctx.workspace.resolve(path or ".", must_be_dir=True)


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}

    try:
        if tool_name == "project_probe":
            root = _resolve_dir(ctx, args.get("path"))
            depth = max(0, min(_as_int(args.get("depth"), 1), 3))
            result = probe.probe_path(root, depth=depth, base=ctx.workspace.root)
            if result.get("ok"):
                result["workspace_root"] = str(ctx.workspace.root)
            return result

        if tool_name == "project_check":
            root = _resolve_dir(ctx, args.get("path"))
            action = str(args.get("action") or "auto").strip().lower()
            if action not in _VALID_ACTIONS:
                return _fail(f"不支持的 action: {action}")
            ecosystem = str(args.get("ecosystem") or "").strip() or None
            timeout = _as_int(args.get("timeout_seconds"), 300)

            planned = probe.plan(
                root,
                action=action,
                ecosystem=ecosystem,
                depth=1,
                base=ctx.workspace.root,
            )
            if not planned.get("ok"):
                return planned

            project_rel = planned.get("project") or "."
            project_root = root if project_rel == "." else ctx.workspace.resolve(
                project_rel, must_be_dir=True
            )

            from cortexia_abort import check as abort_check

            result = probe.run_steps(
                planned["steps"],
                project_root,
                timeout_seconds=timeout,
                abort_check=abort_check,
            )
            result.update({
                "project": project_rel,
                "ecosystem": planned.get("ecosystem"),
                "action": planned.get("action"),
            })
            return result

        return _fail(f"devtools 不认识工具: {tool_name}")
    except WorkspaceViolation as exc:
        return _fail(str(exc))
    except FileNotFoundError as exc:
        return _fail(str(exc))
