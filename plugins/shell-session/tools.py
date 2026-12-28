"""shell-session 插件：持久交互式 shell 会话。

核心逻辑在 cortexia_shell_session.py。这里只做参数校验、工作区边界检查与分发。
权限由框架层按 manifest 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import cortexia_shell_session as ss
from cortexia_workspace import WorkspaceViolation


class _AbortProxy:
    """把 ctx.check_abort 包成无参可调用，供核心模块在等待循环里轮询。"""

    def __init__(self, ctx):
        self._ctx = ctx

    def __call__(self):
        self._ctx.check_abort()


def _fail(message: str, **payload) -> dict:
    return {"ok": False, "error": message, **payload}


def _resolve_cwd(ctx, cwd):
    # 会话是常驻的，起点必须落在工作区内；后续进程自己 cd 出去不拦（等同 execute_command 的能力边界）
    return str(ctx.workspace.resolve(cwd or ".", must_be_dir=True))


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    abort = _AbortProxy(ctx)
    try:
        if tool_name == "shell_open":
            cwd = _resolve_cwd(ctx, args.get("cwd"))
            env = args.get("env")
            if env is not None and not isinstance(env, dict):
                return _fail("env 必须是对象")
            info = ss.open_session(
                command=str(args.get("command") or ""),
                cwd=cwd,
                shell=args.get("shell") or None,
                env=env,
                yield_ms=args.get("yield_ms", ss.DEFAULT_OPEN_YIELD_MS),
                abort_check=abort,
            )
            return {"ok": True, "summary": _open_summary(info), **info}

        if tool_name == "shell_write":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            info = ss.write_stdin(sid, str(args.get("chars") or ""),
                                  yield_ms=args.get("yield_ms", ss.DEFAULT_WRITE_YIELD_MS),
                                  abort_check=abort)
            return {"ok": True, **info}

        if tool_name == "shell_read":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            info = ss.read_output(sid, yield_ms=args.get("yield_ms", ss.DEFAULT_WRITE_YIELD_MS),
                                  abort_check=abort)
            return {"ok": True, **info}

        if tool_name == "shell_close":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            info = ss.close_session(sid)
            return {"ok": True, **info}

        if tool_name == "shell_list":
            return {"ok": True, **ss.list_sessions()}

        return _fail(f"shell-session 不认识工具: {tool_name}")
    except ss.ShellSessionError as exc:
        return _fail(str(exc))
    except WorkspaceViolation as exc:
        return _fail(str(exc))


def _open_summary(info: dict) -> str:
    return f"会话 {info.get('session_id')} 已打开（{info.get('status')}，cwd={info.get('cwd')}）"
