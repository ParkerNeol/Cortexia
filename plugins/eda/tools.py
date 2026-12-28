"""eda 插件入口：把嘉立创EDA专业版（lceda-pro）的命令行封装成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
可执行文件路径读 `.cortexia/eda.json` 的 `exe`，默认 `D:/software/嘉立创EDA/lceda-pro/lceda-pro.exe`。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

DEFAULT_EXE = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"
DEFAULT_TIMEOUT_MS = 120000
MAX_TIMEOUT_MS = 600000
CLI_GRACE_S = 15.0  # 外层比 CLI 自带 timeout 多等的余量（让 CLI 自己先返回超时封套）

# 当前工具调用所属任务（question_id）：EDA CLI 子进程等待期间靠它轮询中止
_TASK_ID: contextvars.ContextVar[str] = contextvars.ContextVar("eda_tools_task_id", default="")


@contextlib.contextmanager
def _task_scope(task_id: str):
    token = _TASK_ID.set(str(task_id or ""))
    try:
        yield
    finally:
        _TASK_ID.reset(token)


# 当前工具调用上下文 / 工具名 / 包装层持有的锁（v2 统一出口用）
_CTX: contextvars.ContextVar = contextvars.ContextVar("eda_tools_ctx", default=None)
_TOOL: contextvars.ContextVar[str] = contextvars.ContextVar("eda_tools_tool", default="")
_HELD_LOCKS: contextvars.ContextVar = contextvars.ContextVar("eda_tools_held_locks", default=None)
_PLUGIN_TOOLS: dict[str, dict] | None = None


def _plugin_tool_meta(tool_name: str) -> dict:
    """读同目录 plugin.json 里的工具声明（含 v2 元数据），按名字缓存。"""
    global _PLUGIN_TOOLS
    if _PLUGIN_TOOLS is None:
        table: dict[str, dict] = {}
        try:
            path = Path(__file__).resolve().parent / "plugin.json"
            raw = json.loads(path.read_text(encoding="utf-8"))
            for item in raw.get("tools") or []:
                if isinstance(item, dict) and item.get("name"):
                    table[str(item["name"])] = item
        except Exception:  # noqa: BLE001
            table = {}
        _PLUGIN_TOOLS = table
    return dict(_PLUGIN_TOOLS.get(tool_name) or {})


def _abort_check() -> None:
    """当前任务被取消 / run 超时 / 预算耗尽时抛对应控制异常。"""
    ctx = _CTX.get()
    check = getattr(ctx, "check_abort", None) if ctx is not None else None
    if callable(check):
        try:
            check()
            return
        except Exception as exc:  # noqa: BLE001
            import cortexia_abort
            import cortexia_tool_runtime as _tr
            if isinstance(exc, (cortexia_abort.Aborted, _tr.ToolAborted, _tr.ToolTimeout,
                                _tr.ToolBudgetExceeded, _tr.ResourceBusy)):
                raise
    import cortexia_abort
    cortexia_abort.check(_TASK_ID.get() or None)


def _progress_waiting(ctx, elapsed_s: float) -> None:
    """EDA CLI 等待期间每 2 秒发一条 waiting 进度；无 ctx.progress 时 no-op。"""
    fn = getattr(ctx, "progress", None) if ctx is not None else None
    if not callable(fn):
        return
    try:
        fn("waiting", f"等待 lceda-pro 响应（已等 {elapsed_s:.0f}s）",
           elapsed_s=round(elapsed_s, 1), tool=_TOOL.get())
    except Exception:  # noqa: BLE001 - 进度失败不影响工具
        pass


def _remaining_deadline(ctx) -> float | None:
    if ctx is None:
        return None
    deadline = getattr(ctx, "deadline_at", None)
    try:
        return float(deadline) if deadline is not None else None
    except (TypeError, ValueError):
        return None


def _remember_resource_lock(family: str, act, sid: str) -> None:
    """激活文档后拿到 uuid，把实际资源锁补上（写类工具在包装层里才生效）。"""
    ctx = _CTX.get()
    held = _HELD_LOCKS.get()
    if ctx is None or held is None:
        return
    meta = _plugin_tool_meta(_TOOL.get())
    if str(meta.get("effect") or "") not in ("write", "external"):
        return
    lock_fn = getattr(ctx, "lock", None)
    if not callable(lock_fn):
        return
    val = act.get("value") if isinstance(act, dict) else None
    uuid = ""
    if isinstance(val, dict):
        uuid = str(val.get("uuid") or val.get("pcb") or "").strip()
    key = f"{family}:{uuid}" if uuid else f"eda:session:{sid or 'default'}"
    if any(getattr(getattr(cm, "token", None), "resource", None) == key for cm in held):
        return
    try:
        cm = lock_fn(key, "exclusive", 5.0)
        cm.__enter__()
        held.append(cm)
    except Exception as exc:  # noqa: BLE001
        import cortexia_tool_runtime as _tr
        if isinstance(exc, (_tr.ResourceBusy, _tr.ToolAborted, _tr.ToolTimeout,
                            _tr.ToolBudgetExceeded)):
            raise
        # 锁实现异常不让工具直接崩，留给外层统一错误处理


def _acquire_pre_lock(ctx, tool_name: str, args: dict, meta: dict, held: list) -> None:
    """包装层预锁：eda/sch 走 session 粒度，pcb 由 _ensure_pcb_active 拿 uuid 锁。"""
    if not isinstance(meta, dict) or str(meta.get("effect") or "") not in ("write", "external"):
        return
    if tool_name == "pcb_route":
        return
    lock_fn = getattr(ctx, "lock", None)
    if not callable(lock_fn):
        return
    sid = str((args or {}).get("session_id") or "").strip()
    family = ""
    if tool_name.startswith("sch_"):
        family = "sch"
    elif tool_name.startswith("pcb_"):
        family = "pcb"
    elif str(meta.get("resource") or "") == "eda":
        family = "eda"
    if not family:
        return
    if family == "eda":
        key = f"eda:session:{sid or _TOOL.get() or 'default'}"
    elif family == "sch":
        key = f"sch:session:{sid or 'default'}"
    else:
        key = f"pcb:session:{sid or 'default'}"
    try:
        cm = lock_fn(key, "exclusive", 5.0)
        cm.__enter__()
        held.append(cm)
    except Exception as exc:  # noqa: BLE001
        import cortexia_tool_runtime as _tr
        if isinstance(exc, (_tr.ResourceBusy, _tr.ToolAborted, _tr.ToolTimeout,
                            _tr.ToolBudgetExceeded)):
            raise


def _root(ctx) -> Path:
    return Path(getattr(ctx, "vault_dir", None) or ".")


def _exe(root: Path) -> str:
    path = root / ".cortexia" / "eda.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            exe = str(data.get("exe") or "").strip()
            if exe and Path(exe).is_file():
                return exe
    except (OSError, ValueError):
        pass
    return DEFAULT_EXE


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str, **extra) -> dict:
    return {"ok": False, "error": message, **extra}


_NOT_READY_HINTS = ("未就绪", "not ready", "not_ready", "notready", "waitForDocumentReady",
                    "文档未就绪", "openDocument", "not ready yet")
_UNAVAILABLE_HINTS = ("无法连接", "连接失败", "未连接", "connection refused", "econnrefused",
                      "cannot connect", "failed to connect", "connect error",
                      "connect etimedout", "connect timeout", "not running", "未运行",
                      "没有找到 lceda", "找不到 lceda", "无法启动 lceda",
                      "bridge", "桥接", "socket", "连接超时")


def _map_cli_error(message: str, raw: str = "") -> str:
    text = f"{message} {raw}".lower()
    if any(h.lower() in text for h in _NOT_READY_HINTS):
        return "NOT_READY"
    if any(h.lower() in text for h in _UNAVAILABLE_HINTS):
        return "EXTERNAL_UNAVAILABLE"
    if "timed out" in text or "timeout" in text or "超时" in text:
        return "TIMEOUT"
    return "EXTERNAL_ERROR"


# eda_invoke 让模型自己写 JS，常见几类固定报错反复出现。光靠文本提示拦不住，
# 就把「下一步该怎么改」直接附在报错后面，让它当场修正而不是原样重试。
_JS_CODE_HINTS = (
    (("reading 'map'", "reading 'length'", "reading 'slice'", "reading 'filter'",
      "reading 'forEach'", "reading 'find'", "is not iterable"),
     "返回值是 null 或非数组：先用 eda_documents 取图页 uuid，"
     "在 eda_invoke 里 openDocument + waitForDocumentReady 激活目标文档后再取数据；"
     "对 getAll 之类的返回值先判空（if (!r || !Array.isArray(r)) {…}）再遍历，"
     "不要直接 .map / for...of"),
    (("is not a function",),
     "调用的 eda 方法在当前命名空间不存在：用 eda_doc_api 查实际方法名和所在类"
     "（大小写要对，如 DMT_Project 不是 dmt_Project），不要对原名字反复重试"),
    (("当前没有打开的工程", "没有打开的编辑器会话"),
     "先 eda_open 打开工程拿到有效 session_id，再用新 id 调 eda_invoke"),
    (("log is not defined",),
     "代码里用了未定义的 log：删掉，或用 const log = console.log 定义后再跑"),
    (("缺少必传参数",),
     "报错指出缺参数：把 missing 的参数补全；确实不支持该操作就换其他工具"),
)


def _add_code_hint(result: dict, code: str = "") -> None:
    """给 eda_invoke 失败结果补一条「下一步怎么改」的提示。"""
    if not isinstance(result, dict) or result.get("ok") is not False:
        return
    err = str(result.get("error") or "")
    text = f"{err} {result.get('cause') or ''}"
    if not text.strip() or "（提示：" in err:
        return
    for needles, hint in _JS_CODE_HINTS:
        if any(n in text for n in needles):
            result["error"] = f"{err}\n（提示：{hint}）"
            return


def _eda_cfg(root: Path) -> dict:
    try:
        p = Path(root) / ".cortexia" / "eda.json"
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _mcp_url(root: Path):
    """常驻 MCP HTTP 服务地址；每次 spawn CLI 要 40-90s，走常驻连接 ~0.5s。
    在 .cortexia/eda.json 配 {"mcp_url": "..."} 覆盖，或设 false 关闭。"""
    cfg = _eda_cfg(root)
    if "mcp_url" in cfg:
        v = cfg.get("mcp_url")
        if v is False or v == "":
            return None
        return str(v)
    return "http://127.0.0.1:3030"


def _mcp_rpc(url: str, payload: dict, timeout_s: float):
    import urllib.request
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url.rstrip("/") + "/", data=body,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=timeout_s) as r:
        data = r.read().decode("utf-8", "replace")
    obj = None
    for line in reversed(data.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                break
            except ValueError:
                continue
    return obj


def _mcp_tool(url: str, tool: str, arguments: dict, timeout_s: float):
    obj = _mcp_rpc(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": tool, "arguments": arguments}}, timeout_s)
    if not obj or "result" not in obj:
        return None
    res = obj["result"] or {}
    if res.get("isError"):
        return None
    content = res.get("content") or []
    if not content or content[0].get("type") != "text":
        return None
    try:
        return json.loads(content[0]["text"])
    except ValueError:
        return None


def _mcp_envelope(inner: dict) -> dict:
    if not inner.get("ok"):
        error = inner.get("error") or {}
        message = str(error.get("message") or "lceda-pro 返回失败")
        raw_code = f"{error.get('code') or ''} {error.get('cause') or ''} {message}"
        return _fail(message, code=error.get("code"), cause=error.get("cause"),
                     error_code=_map_cli_error(raw_code))
    result = _ok(value=inner.get("data"))
    if inner.get("logs"):
        result["logs"] = inner["logs"]
    if inner.get("durationMs") is not None:
        result["duration_ms"] = inner["durationMs"]
    return result


def _mcp_try(root: Path, args: list[str], stdin_text: str | None, timeout_ms: int):
    """把可映射的 CLI argv 走常驻 MCP；不认识或 MCP 不可达返回 None 回退 spawn。"""
    url = _mcp_url(root)
    if not url:
        return None
    try:
        if args[:2] == ["session", "list"]:
            inner = _mcp_tool(url, "lceda-pro.call", {"path": "session.list", "input": {}}, 30)
            return _mcp_envelope(inner) if inner is not None else None
        if args and args[0] == "invoke":
            sid = fn = ext_uuid = None
            timeout_arg = None
            call_args = None
            code = stdin_text
            i = 1
            while i < len(args):
                a = args[i]
                if a == "--session" and i + 1 < len(args):
                    sid = args[i + 1]; i += 2
                elif a == "--timeout" and i + 1 < len(args):
                    timeout_arg = args[i + 1]; i += 2
                elif a == "--fn" and i + 1 < len(args):
                    fn = args[i + 1]; i += 2
                elif a == "--ext-uuid" and i + 1 < len(args):
                    ext_uuid = args[i + 1]; i += 2
                elif a == "--args" and i + 1 < len(args):
                    try:
                        call_args = json.loads(args[i + 1])
                    except ValueError:
                        call_args = args[i + 1]
                    i += 2
                elif a == "--code-file" and i + 1 < len(args):
                    fp = args[i + 1]
                    if code is None and fp not in ("-", "-"):
                        try:
                            code = Path(fp).read_text(encoding="utf-8")
                        except OSError:
                            pass
                    i += 2
                else:
                    i += 1
            inp = {"session": sid}
            if timeout_arg:
                try:
                    inp["timeout"] = int(timeout_arg)
                except ValueError:
                    pass
            if code is not None:
                inp["code"] = code
            if fn:
                inp["fn"] = fn
            if ext_uuid:
                inp["extUuid"] = ext_uuid
            if call_args is not None:
                inp["args"] = call_args
            http_to = max(30.0, timeout_ms / 1000.0 + 15)
            inner = _mcp_tool(url, "lceda-pro.call", {"path": "invoke", "input": inp}, http_to)
            return _mcp_envelope(inner) if inner is not None else None
        if args and args[0] == "open":
            path = None
            headless = False
            i = 1
            while i < len(args):
                if args[i] == "--path" and i + 1 < len(args):
                    path = args[i + 1]; i += 2
                elif args[i] == "--headless" and i + 1 < len(args):
                    headless = str(args[i + 1]).lower() not in ("false", "0")
                    i += 2
                elif args[i] == "--headless":
                    headless = True; i += 1
                else:
                    i += 1
            inner = _mcp_tool(url, "lceda-pro.call",
                              {"path": "open", "input": {"path": path, "headless": headless}}, 240)
            return _mcp_envelope(inner) if inner is not None else None
        if args[:2] in (["session", "abort"], ["session", "close"]):
            cmd = args[1]
            sid = None
            destroy = False
            i = 2
            while i < len(args):
                if args[i] == "--session" and i + 1 < len(args):
                    sid = args[i + 1]; i += 2
                elif args[i] == "--destroy":
                    destroy = True; i += 1
                else:
                    i += 1
            inp = {"session": sid}
            if destroy:
                inp["destroy"] = True
            inner = _mcp_tool(url, "lceda-pro.call", {"path": f"session.{cmd}", "input": inp}, 90)
            return _mcp_envelope(inner) if inner is not None else None
    except Exception:  # noqa: BLE001 — MCP 不可达/格式异常一律回退 spawn
        return None
    return None


def _run(root: Path, args: list[str], timeout_ms: int = DEFAULT_TIMEOUT_MS,
         stdin_text: str | None = None) -> dict:
    _mcp_result = _mcp_try(root, args, stdin_text, timeout_ms)
    if _mcp_result is not None:
        return _mcp_result
    exe = _exe(root)
    if not Path(exe).is_file():
        return _fail(f"找不到 lceda-pro: {exe}。请在 .cortexia/eda.json 里配置 exe 路径",
                     error_code="EXTERNAL_UNAVAILABLE")
    _abort_check()
    timeout_s = max(1.0, min(timeout_ms / 1000.0, MAX_TIMEOUT_MS / 1000.0) + CLI_GRACE_S)
    run_args = [exe, *args]
    tmp_path = None
    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    # --code-file - 走临时文件：既避开 Windows 32KB 命令行限制，也方便轮询超时/中止时杀进程
    if stdin_text is not None and "--code-file" in run_args:
        idx = run_args.index("--code-file")
        if idx + 1 < len(run_args) and run_args[idx + 1] == "-":
            fd, tmp_path = tempfile.mkstemp(suffix=".js", prefix="cortexia_eda_tool_")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(stdin_text)
            run_args[idx + 1] = tmp_path
            stdin_bytes = None
    try:
        try:
            proc = subprocess.Popen(
                run_args,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return _fail(f"无法启动 lceda-pro: {exc}",
                         error_code="EXTERNAL_UNAVAILABLE")
        deadline = time.time() + timeout_s
        ctx = _CTX.get()
        run_deadline = _remaining_deadline(ctx)
        if run_deadline is not None:
            deadline = min(deadline, run_deadline)
        first = True
        started = time.time()
        last_progress = 0.0
        try:
            while True:
                try:
                    if first and stdin_bytes is not None:
                        out, err = proc.communicate(input=stdin_bytes, timeout=0.2)
                    else:
                        first = False
                        out, err = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    _abort_check()
                    now = time.time()
                    if now - last_progress >= 2.0:
                        last_progress = now
                        _progress_waiting(ctx, now - started)
                    if now > deadline:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        try:
                            proc.communicate(timeout=5)
                        except Exception:
                            pass
                        return _fail(f"lceda-pro 命令超时（{timeout_ms} ms）",
                                     error_code="TIMEOUT")
        except BaseException:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            raise
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    raw = out.decode("utf-8", "replace").strip()
    envelope = None
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                envelope = json.loads(line)
                break
            except ValueError:
                continue
    if envelope is None:
        err = err.decode("utf-8", "replace").strip()
        tail = (raw or err)[:500]
        return _fail(f"lceda-pro 返回非 JSON（exit {proc.returncode}）: {tail}",
                     error_code=_map_cli_error("", tail))

    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        message = str(error.get("message") or "lceda-pro 返回失败")
        code = error.get("code")
        raw_code = f"{code or ''} {error.get('cause') or ''} {message}"
        return _fail(
            message,
            code=code,
            cause=error.get("cause"),
            error_code=_map_cli_error(raw_code),
        )
    result = _ok(value=envelope.get("value"))
    if envelope.get("logs"):
        result["logs"] = envelope["logs"]
    if envelope.get("durationMs") is not None:
        result["duration_ms"] = envelope["durationMs"]
    return result


def _sessions(root: Path) -> list[dict]:
    res = _run(root, ["session", "list"])
    if not res.get("ok"):
        return []
    value = res.get("value")
    return value if isinstance(value, list) else []


def _proj_path(s: dict) -> str:
    return str(s.get("path") or "").strip()


def _open_visible_for(root: Path, proj: str) -> tuple[str, str | None]:
    """按已加载工程的路径开一个可见会话，返回其 sessionId。
    工程已经被人手动开着就别重复开，直接复用它。"""
    p = Path(proj)
    if not p.is_file():
        return "", f"工程文件不存在: {proj}"
    before = {str(s.get("sessionId")) for s in _sessions(root)}
    res = _run(root, ["open", "--path", str(p), "--headless", "false"], timeout_ms=120000)
    if not res.get("ok"):
        return "", str(res.get("error") or "打开可见会话失败")
    val = res.get("value")
    sid = ""
    if isinstance(val, dict):
        for k in ("sessionId", "session_id", "id"):
            if val.get(k):
                sid = str(val[k]).strip()
                break
        if not sid:
            inner = val.get("session")
            if isinstance(inner, dict) and inner.get("sessionId"):
                sid = str(inner["sessionId"]).strip()
    elif isinstance(val, str):
        sid = val.strip()
    # 回读会话表：优先新出现的、同工程的可见会话（不依赖 open 的返回结构）
    after = [s for s in _sessions(root)
             if s.get("status") == "alive" and not s.get("headless") and _proj_path(s) == str(p)]
    if after:
        fresh = [s for s in after if str(s.get("sessionId")) not in before]
        pick = (fresh or after)[0]
        return str(pick.get("sessionId")), None
    if sid:
        return sid, None
    return "", "打开可见会话后没拿到 session_id"


def _prefer_visible(root: Path, args: dict) -> tuple[str, str | None]:
    """文档层（画布读/排版/DRC/布线）和扩展接口只有在可见会话里可用：headless 会话
    openDocument 后 ready 恒为 false、扩展也不注册。选会话时只认“可见且已加载工程”
    的会话，跳过 path 为空的空壳窗；一个可用的都没有时，按已知工程路径自动开一个
    可见窗口（不叫用户手动打开）。"""
    sid = str(args.get("session_id") or "").strip()
    alive = [s for s in _sessions(root) if s.get("status") == "alive"]
    usable = [s for s in alive if not s.get("headless") and _proj_path(s)]
    info = next((s for s in alive if s.get("sessionId") == sid), None) if sid else None
    # 显式给的就是可用的可见工程会话，直接用
    if info is not None and not info.get("headless") and _proj_path(info):
        return sid, None
    # 显式给的是 headless 或空壳：找同工程的可见会话
    if info is not None:
        p = _proj_path(info)
        same = [s for s in usable if _proj_path(s) == p] if p else []
        if len(same) == 1:
            return str(same[0].get("sessionId")), None
    if len(usable) == 1:
        return str(usable[0].get("sessionId")), None
    if len(usable) > 1:
        names = ", ".join(f"{s.get('sessionId')}({Path(_proj_path(s)).name})" for s in usable)
        return "", f"有多个可见工程会话，请显式传 session_id：{names}"
    # 没有可用的可见工程会话：用已知工程路径自动开一个可见窗口
    proj = _proj_path(info) if info is not None else ""
    if not proj:
        proj = next((_proj_path(s) for s in alive if _proj_path(s)), "")
    if proj:
        opened, err = _open_visible_for(root, proj)
        if not err:
            return opened, None
        return "", f"自动开可见会话失败（{err}）。请 eda_open(headless=false, path={proj}) 后重试。"
    return "", ("没有加载了工程的可见会话，也没有已知工程路径。文档/画布类操作需要可见会话："
                "先 eda_open(headless=false, path=<工程.eprj3>)，不要叫用户手动打开。")


def _any_session(root: Path, args: dict) -> tuple[str, str | None]:
    """库检索/路径这类不依赖工程的操作用：优先有工程路径的活着会话。"""
    sid = str(args.get("session_id") or "").strip()
    if sid:
        return sid, None
    alive = [s for s in _sessions(root) if s.get("status") == "alive"]
    if not alive:
        return "", "没有打开的编辑器会话，先调 eda_open 打开一个（headless 即可）"
    with_path = [s for s in alive if s.get("path")]
    return str((with_path or alive)[0].get("sessionId")), None


def _invoke_code(root: Path, sid: str, code: str, invoke_args: dict | None = None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    """在会话里跑一段异步函数体源码（走 stdin，绕开 Windows 32KB 命令行限制）。"""
    timeout_ms = max(1000, min(int(timeout_ms), MAX_TIMEOUT_MS))
    cmd = ["invoke", "--session", sid, "--timeout", str(timeout_ms), "--code-file", "-"]
    if invoke_args is not None:
        cmd += ["--args", json.dumps(invoke_args, ensure_ascii=False)]
    return _run(root, cmd, timeout_ms=timeout_ms, stdin_text=code)


_PCB_ACTIVATE_JS = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const b = (info.data || []).find(x => x.pcb);
if (!b || !b.pcb) throw new Error('工程里没有 PCB');
const tab = await eda.dmt_EditorControl.openDocument(b.pcb.uuid);
await eda.dmt_EditorControl.waitForDocumentReady(tab, 90000);
try { await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
return { pcb: b.pcb.name, uuid: b.pcb.uuid };
"""


def _ensure_pcb_active(root: Path, sid: str) -> dict:
    """PCB 画布类接口只作用在激活文档上；不先激活会返回内部 null 错误。"""
    res = _invoke_code(root, sid, _PCB_ACTIVATE_JS, {}, 150000)
    if isinstance(res, dict) and res.get("ok") is not False:
        _remember_resource_lock("pcb", res, sid)
    return res


_SCH_ACTIVATE_JS = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const board = (info.data || []).find(x => x.schematic && x.schematic.page && x.schematic.page.length);
if (!board) throw new Error('工程里没有原理图');
const page = board.schematic.page[0];
const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000);
try { await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
return { schematic: board.schematic.name, page: page.name, uuid: page.uuid, tabId: tab };
"""


def _ensure_sch_active(root: Path, sid: str) -> dict:
    """扩展原理图工具需要激活画布；可见会话里先把首张图页打开。"""
    res = _invoke_code(root, sid, _SCH_ACTIVATE_JS, {}, 60000)
    if isinstance(res, dict) and res.get("ok") is not False:
        _remember_resource_lock("sch", res, sid)
    return res


# 在已有 Board 下重建/新建 PCB（v4.1.128 实测）：
# EDA 公开 API 没有「给已有 Board 直接挂新 PCB」的路径——createPcb({boardName}) 无效，
# 而 createBoard(原理图实体 UUID, PCB UUID) 会新建一块板并吃掉原原理图。所以固定流程是：
# 删旧 PCB → createPcb() 建游离 PCB → createBoard(schUuid, pcbUuid) → modifyBoardName 改回原板名，
# 每步后 waitForReady() 并回读 parentBoardName 校验。
_PCB_RECREATE_JS = r"""
const a = __CLI__.args || {};
const waitReady = async () => {
  try { return await eda.dmt_Project.waitForReady(); } catch (e) { return false; }
};
const snapshot = async () => ({
  boards: ((await eda.dmt_Board.getAllBoardsInfo()) || []).map(b => ({
    name: b.name,
    schematic: b.schematic && b.schematic.uuid
      ? { name: b.schematic.name, uuid: b.schematic.uuid,
          pages: (b.schematic.page || []).map(p => ({ name: p.name, uuid: p.uuid })) }
      : null,
    pcb: b.pcb && b.pcb.uuid ? { name: b.pcb.name, uuid: b.pcb.uuid } : null,
  })),
  pcbs: ((await eda.dmt_Pcb.getAllPcbsInfo()) || []).map(p => ({
    uuid: p.uuid, name: p.name, parentBoardName: p.parentBoardName || null,
  })),
});
const before = await snapshot();
const wanted = String(a.board || '').trim();
let board = null;
if (wanted) {
  board = before.boards.find(b => b.name === wanted) || null;
} else {
  const candidates = before.boards.filter(b => b.schematic && b.schematic.uuid);
  if (candidates.length === 1) board = candidates[0];
  else if (candidates.length === 0) throw new Error('工程里没有带原理图的板子，先建板子和原理图');
  else throw new Error('工程里有多块板子，请传 board 指定板子名：' + candidates.map(b => b.name).join(', '));
}
if (!board) throw new Error('找不到板子: ' + wanted);
if (!board.schematic || !board.schematic.uuid) {
  throw new Error('板子 ' + board.name + ' 没有关联原理图，无法重建 PCB（EDA 只能通过 原理图+PCB 建板）');
}
const originalBoard = board.name;
const schUuid = board.schematic.uuid;
const deleteExisting = a.delete_existing !== false;
let deleted = null;
if (board.pcb && board.pcb.uuid) {
  if (!deleteExisting) {
    throw new Error('板子 ' + originalBoard + ' 下已有 PCB ' + board.pcb.name +
      '；EDA 不支持一块板挂两块 PCB，重建请设 delete_existing=true（默认）');
  }
  await eda.dmt_Pcb.deletePcb(board.pcb.uuid);
  await waitReady();
  const checked = await snapshot();
  if (checked.pcbs.some(p => p.uuid === board.pcb.uuid)) {
    throw new Error('删除旧 PCB 失败: ' + board.pcb.name);
  }
  deleted = { uuid: board.pcb.uuid, name: board.pcb.name };
}
const pcbUuid = await eda.dmt_Pcb.createPcb();
await waitReady();
if (!pcbUuid) throw new Error('createPcb 返回空，新 PCB 未创建');
let newBoard = null;
try { newBoard = await eda.dmt_Board.createBoard(schUuid, pcbUuid); } catch (e) { newBoard = null; }
await waitReady();
if (!newBoard) {
  try { await eda.dmt_Pcb.deletePcb(pcbUuid); await waitReady(); } catch (e) {}
  throw new Error('createBoard(schematicUuid, pcbUuid) 返回空，已清理新建的游离 PCB');
}
let renamed = false;
if (newBoard !== originalBoard) {
  try { renamed = await eda.dmt_Board.modifyBoardName(newBoard, originalBoard); } catch (e) { renamed = false; }
  await waitReady();
}
const after = await snapshot();
const finalBoard = after.boards.find(b => b.name === originalBoard)
  || after.boards.find(b => b.name === newBoard) || null;
const finalPcb = after.pcbs.find(p => p.uuid === pcbUuid) || null;
const ok = !!(finalBoard && finalBoard.schematic && finalBoard.schematic.uuid === schUuid &&
              finalBoard.pcb && finalBoard.pcb.uuid === pcbUuid &&
              finalPcb && finalPcb.parentBoardName === finalBoard.name);
if (!ok) {
  throw new Error('重建后回读校验失败: board=' + JSON.stringify(finalBoard) + ' pcb=' + JSON.stringify(finalPcb));
}
return {
  board: finalBoard.name,
  schematic: finalBoard.schematic,
  deleted_pcb: deleted,
  pcb: finalPcb,
  created_board: newBoard,
  renamed: renamed,
  boards: after.boards,
  pcbs: after.pcbs,
};
"""


# 路由/渲染模块热重载：后端进程首次 import 后会一直用 sys.modules 里的旧模块，
# 改了 cortexia_pcb_router.py / cortexia_pcb_render.py 要重启后端才生效。
# 模块自己在 import 时记下 `_LOADED_MTIME`，这里每次比对文件 mtime，变了就
# importlib.reload（实测 ~6ms），没变直接复用，不用重启后端。
_MODULE_STATE: dict[str, tuple[float, object]] = {}
_MODULE_LOCK = __import__("threading").RLock()


def _fresh_module(name: str, root: Path):
    import importlib
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        mtime = (Path(root) / f"{name}.py").stat().st_mtime
    except OSError:
        mtime = None
    mod = sys.modules.get(name)
    if mod is None:
        mod = importlib.import_module(name)
        _MODULE_STATE[name] = (mtime, mod)
        return mod
    loaded = getattr(mod, "_LOADED_MTIME", None)
    with _MODULE_LOCK:
        # loaded is None：进程里缓存的是加 _LOADED_MTIME 之前的旧版本，重载一次换新
        if mtime is not None and (loaded is None or loaded != mtime):
            try:
                mod = importlib.reload(mod)
            except Exception:
                pass
            _MODULE_STATE[name] = (mtime, mod)
    return mod


def _pcb_router(root: Path):
    return _fresh_module("cortexia_pcb_router", root)


# 每会话最近一次已知 DRC 结果（count/passed）。pcb_check_drc 和每次 pcb_route 收尾都会更新，
# 供 pcb_route 的「回归护栏」比较：增量补布如果让 DRC 变差就自动回滚，避免越补越坏。
_LAST_DRC: dict[str, dict] = {}


def _pcb_render(root: Path):
    mod = _fresh_module("cortexia_pcb_render", root)
    # 渲染模块持有一份 router 引用，router 重载后要让它也指向新模块
    router = sys.modules.get("cortexia_pcb_router")
    if router is not None and getattr(mod, "pcb", None) is not router:
        try:
            mod.pcb = router
        except Exception:
            pass
    return mod


def _pcb_incremental(root: Path):
    return _fresh_module("cortexia_pcb_incremental", root)


def _pcb_key(act, sid: str) -> str:
    """快照归属键：优先用 PCB uuid（跨会话/重启仍能对上同一块板）。"""
    val = act.get("value") if isinstance(act, dict) else None
    if isinstance(val, dict):
        key = str(val.get("uuid") or val.get("pcb") or "").strip()
        if key:
            return "pcb:" + key
    return "sid:" + str(sid or "").strip()


def _pcb_autobackup(root: Path, pcb, act, sid: str, reason: str):
    """PCB 写操作前自动留底（首次为基线，之后进历史）；失败不阻断操作。

    测试/未激活 PCB 场景下 act 没有 pcb/uuid 信息，直接跳过。
    """
    val = act.get("value") if isinstance(act, dict) else None
    if not isinstance(val, dict) or not (val.get("uuid") or val.get("pcb")):
        return None
    try:
        inc = _pcb_incremental(root)
        snap = inc.auto_snapshot(root, _pcb_key(act, sid), pcb, sid, reason=reason)
        return {k: snap.get(k) for k in ("id", "role", "skipped", "baseline_id")}
    except Exception as exc:  # noqa: BLE001 - 留底失败不影响正式修改
        return {"error": str(exc)}


def _attach_backup(result: dict, backup):
    if backup and isinstance(result, dict) and result.get("ok") is not False:
        result["backup"] = backup
    return result


def _dialog_guard(root: Path, sid: str, auto_confirm: bool = True):
    """检查 EDA 当前是否有模态弹窗；纯告警（只有一个确认类按钮）自动点掉。

    返回 (texts, clicked)：texts 是各弹窗的原文，供工具结果附 warning。
    这样 EDA 的"内层/盲埋孔"这类警告不会再把画布操作卡住等人点。
    """
    try:
        extra = _fresh_module("cortexia_eda_extra", root)
        code = getattr(extra, "COMMON", "") + getattr(extra, "EDA_DIALOG", "")
        if not code.strip():
            return [], False
        listed = _invoke_code(root, sid, code, {"action": "list"}, 15000)
        if not isinstance(listed, dict) or listed.get("ok") is False:
            return [], False
        val = listed.get("value") if isinstance(listed.get("value"), dict) else listed
        dialogs = val.get("dialogs") if isinstance(val, dict) else None
        if not isinstance(dialogs, list) or not dialogs:
            return [], False
        texts: list[str] = []
        clicked = False
        cancel_like = {"取消", "关闭", "否", "不保存", "放弃", "cancel", "close",
                       "no", "dismiss", "discard"}
        for d in dialogs:
            if not isinstance(d, dict):
                continue
            txt = str(d.get("text") or "").strip()
            if txt:
                texts.append(txt[:800])
            btns = [b for b in (d.get("buttons") or []) if isinstance(b, dict)]
            enabled = [b for b in btns if not b.get("disabled")]
            confirm_only = (len(enabled) == 1
                            and str(enabled[0].get("text") or "").strip().lower()
                            not in cancel_like)
            if auto_confirm and confirm_only:
                try:
                    res = _invoke_code(root, sid, code, {"action": "confirm"}, 10000)
                    if isinstance(res, dict) and res.get("ok") is not False:
                        clicked = True
                except Exception:  # noqa: BLE001 - 关弹窗失败不阻断主线
                    pass
        return texts, clicked
    except Exception:  # noqa: BLE001
        return [], False


def _pcb_route_fail(code: str, message: str, hint: str = "", data: dict | None = None) -> dict:
    """pcb_route 前置/执行失败的 v2 封套。"""
    try:
        import cortexia_tool_runtime as _tr
        return _tr.fail_result(code, message, hint=hint, data=data,
                               next_actions=[hint] if hint else None)
    except Exception:  # noqa: BLE001
        out = _fail(message)
        if hint:
            out["hint"] = hint
        if data:
            out.update(data)
        return out


def _pcb_route_finish(ctx, pcb, sid: str, args: dict, result: dict, backup) -> dict:
    """布线后收尾：跑 pcb_audit / pcb_check_drc 收证据，决定 status / undo / next_actions。"""
    try:
        import cortexia_tool_runtime as _tr
        iso_now = _tr.iso_now
        error_info = _tr.error_info
        make_meta = _tr.make_meta
        spec_version = _tr.SPEC_VERSION
    except Exception:  # noqa: BLE001
        def iso_now():
            return time.strftime("%Y-%m-%dT%H:%M:%S")
        error_info = None
        make_meta = None
        spec_version = 2

    failed_nets = list(result.get("failed_nets") or [])
    failures = [f for f in (result.get("failures") or []) if isinstance(f, dict)]
    routed_nets = result.get("routed_nets")
    if not isinstance(routed_nets, list):
        routed_nets = []
    warnings: list[str] = []
    evidence: list[dict] = []
    next_actions: list[str] = []

    # 布线过程中 EDA 可能弹「内层/盲埋孔」警告；先清掉再跑审计，否则审计画布调用会被挡住
    try:
        dlg_texts, _dlg_clicked = _dialog_guard(_root(ctx), sid)
        if dlg_texts:
            warnings.extend("EDA 弹窗：" + t for t in dlg_texts[:3])
    except Exception:  # noqa: BLE001
        pass
    ub = result.get("upgrade_blocked")
    if ub:
        warnings.append("升四层被 EDA 拒绝，已退回两层方案：" + str(ub)[:300])
        next_actions.append("内层对象/盲埋孔规则需人工清理；或保持两层：先保连通、铺铜贴板框、再收间距")

    undo = None
    if isinstance(backup, dict) and backup.get("id"):
        undo = {"available": True, "kind": "snapshot", "token": backup.get("id"),
                "role": backup.get("role"), "restore_tool": "pcb_rollback",
                "note": "pcb_route 前自动留底；pcb_rollback(to=token 或 'last') 恢复"}
    elif backup is None:
        warnings.append("未生成回滚快照（PCB uuid 不可用或留底被跳过）")
    elif isinstance(backup, dict) and backup.get("error"):
        warnings.append("回滚快照生成失败：" + str(backup.get("error")))

    verify_on = args.get("verify") is not False
    has_audit = callable(getattr(pcb, "audit_board", None))
    has_drc = callable(getattr(pcb, "_drc_summary", None))
    verify_failed: list[str] = []
    verify_unavailable = False
    drc_count_after = None
    drc_passed_after = None
    regressed_rolled_back = False
    if verify_on and not (has_audit or has_drc):
        warnings.append("当前布线器不支持 pcb_audit / pcb_check_drc 验证，未收集证据")
    elif verify_on:
        rem_fn = getattr(ctx, "remaining_ms", None)
        remaining = rem_fn() if callable(rem_fn) else None
        if remaining is not None and remaining <= 500:
            verify_unavailable = True
            warnings.append("deadline 已用尽，布线后未执行审计/DRC 验证")
        else:
            ts = iso_now()
            req_names = ("routing_complete", "pad_short")
            if has_audit:
                try:
                    audit_res = pcb.audit_board(sid)
                except Exception as exc:  # noqa: BLE001
                    audit_res = None
                    verify_unavailable = True
                    warnings.append(f"pcb_audit 验证未执行：{type(exc).__name__}: {exc}")
                if isinstance(audit_res, dict):
                    rule_map = {r.get("rule"): r for r in (audit_res.get("rules") or [])
                                if isinstance(r, dict)}
                    req_state = {n: bool((rule_map.get(n) or {}).get("ok", True)) for n in req_names}
                    req_ok = all(req_state.values())
                    failed_rules = [str(r.get("rule")) for r in (audit_res.get("rules") or [])
                                    if isinstance(r, dict) and not r.get("ok")]
                    other_failed = [x for x in failed_rules if x not in req_names]
                    if other_failed:
                        warnings.append("pcb_audit 非布线规则未通过：" + ", ".join(other_failed[:8]))
                    ev_summary = "; ".join(f"{n}={req_state[n]}" for n in req_names)
                    if other_failed:
                        ev_summary += f"; 其他未通过 {len(other_failed)} 项"
                    evidence.append({
                        "kind": "audit", "source": "pcb_audit", "ok": req_ok,
                        "summary": ev_summary,
                        "data": {"passed": audit_res.get("passed"),
                                 "total": audit_res.get("total"),
                                 "failed": failed_rules[:20],
                                 "require": req_state},
                        "ts": ts,
                    })
                    if not req_ok:
                        bad = [n for n in req_names if not req_state[n]]
                        verify_failed.append("pcb_audit:" + ",".join(bad))
            rem_fn2 = getattr(ctx, "remaining_ms", None)
            remaining2 = rem_fn2() if callable(rem_fn2) else None
            if has_drc and not verify_unavailable and remaining2 is not None and remaining2 <= 500:
                verify_unavailable = True
                warnings.append("deadline 已用尽，跳过 pcb_check_drc 验证")
            elif has_drc and not verify_unavailable:
                try:
                    drc_res = pcb._drc_summary(sid, limit=30)
                except Exception as exc:  # noqa: BLE001
                    drc_res = None
                    verify_unavailable = True
                    warnings.append(f"pcb_check_drc 验证未执行：{type(exc).__name__}: {exc}")
                if isinstance(drc_res, dict):
                    if drc_res.get("error") or drc_res.get("passed") is None:
                        verify_unavailable = True
                        warnings.append("pcb_check_drc 未返回结果："
                                        + str(drc_res.get("error") or "passed=None"))
                        drc_ok = False
                    else:
                        drc_ok = bool(drc_res.get("passed"))
                    drc_count_after = drc_res.get("count")
                    drc_passed_after = drc_res.get("passed")
                    evidence.append({
                        "kind": "drc", "source": "pcb_check_drc", "ok": drc_ok,
                        "summary": f"passed={drc_res.get('passed')}; count={drc_res.get('count')}",
                        "data": {"passed": drc_res.get("passed"),
                                 "count": drc_res.get("count"),
                                 "items": (drc_res.get("items") or [])[:8]},
                        "ts": ts,
                    })
                    if drc_res.get("passed") is False:
                        verify_failed.append("pcb_check_drc:passed=false")
    else:
        warnings.append("verify=false，未运行 pcb_audit / pcb_check_drc")

    # 回归护栏：增量补布（非 clear_existing）且仍有失败网时，如果 DRC 比该会话上次已知更差，
    # 说明这批补线往拥挤区灌了废线；自动回滚到本次布线前的快照，避免「越补越坏」。
    if (drc_count_after is not None and failed_nets
            and not bool(args.get("clear_existing"))
            and args.get("no_regression_guard") is not True
            and isinstance(backup, dict) and backup.get("id")):
        baseline = _LAST_DRC.get(sid) or {}
        base_count = baseline.get("count")
        if base_count is not None and drc_count_after > base_count:
            try:
                inc = _pcb_incremental(_root(ctx))
                act2 = _ensure_pcb_active(_root(ctx), sid)
                key2 = _pcb_key(act2, sid) if act2.get("ok") else ("sid:" + str(sid))
                rb = inc.revert(_root(ctx), key2, pcb, sid, to=str(backup.get("id")))
                regressed_rolled_back = bool(rb.get("reverted"))
                result["regression_guard"] = {
                    "before": base_count, "after": drc_count_after,
                    "rolled_back": regressed_rolled_back,
                    "remaining": rb.get("remaining_changes"),
                }
                if regressed_rolled_back:
                    warnings.append(
                        f"DRC 从 {base_count} 劣化到 {drc_count_after}，已自动回滚本次补线到布线前")
                else:
                    warnings.append(
                        f"DRC 从 {base_count} 劣化到 {drc_count_after}，回滚未生效，请手动 pcb_rollback")
            except Exception as exc:  # noqa: BLE001 - 护栏失败不影响结果返回
                warnings.append(f"回归护栏回滚异常：{type(exc).__name__}: {exc}")
    # 记录本会话当前已知 DRC（回滚成功则维持回滚后的旧值）
    if drc_count_after is not None and not regressed_rolled_back:
        _LAST_DRC[sid] = {"count": drc_count_after, "passed": drc_passed_after}

    status = "success"
    err_code = ""
    error_msg = ""
    if failed_nets:
        status = "partial"
        err_code = "PARTIAL"
        parts = []
        kinds: dict[str, int] = {}
        for f in failures:
            dg = f.get("diagnosis") or {}
            kind = dg.get("kind") or (f.get("reason") or "unroutable")
            kinds[kind] = kinds.get(kind, 0) + 1
        for f in failures[:8]:
            dg = f.get("diagnosis") or {}
            kind = dg.get("kind") or (f.get("reason") or "unroutable")
            parts.append(f"{f.get('net')}({kind}, 扩展 {f.get('expanded', 0)}, "
                         f"剩 {f.get('edges_remaining', 0)} 边)")
        dropped = result.get("dropped_nets") or []
        error_msg = (f"布线未完成：{len(failed_nets)} 个网络未布通："
                     + "；".join(parts or [str(n) for n in failed_nets[:8]]))
        if dropped:
            error_msg += "；被 clear_existing 清掉却没重布：" + ",".join(dropped)
        next_actions = []
        if dropped:
            next_actions.append("把被清掉的网络加入 nets 一起重布：" + ",".join(dropped))
        if kinds.get("local_blocked"):
            next_actions.append("局部堵死(local_blocked)：腾开焊盘旁的器件/走线，或在焊盘处打过孔换层、临时缩线宽；加 node_budget 无效")
        if kinds.get("congestion"):
            next_actions.append("整板拥堵(congestion)：把这些网挪内层（需用户同意升 4 层）、放宽间距或改布局")
        if kinds.get("budget"):
            next_actions.append("budget：单独布该网或提高 node_budget；提高后仍不通说明确实被堵，别再堆预算")
        if kinds.get("deadline"):
            next_actions.append("deadline：分批布或提高超时")
        next_actions.append("每类都先单独布该网，别整板重布；同参数重跑不会变")
    if verify_failed:
        if status == "success":
            status = "partial"
            err_code = "VERIFY_FAILED"
            error_msg = "布线已写入但验证未通过：" + "；".join(verify_failed)
            next_actions = [
                "按 evidence 失败项修正后重跑 pcb_audit / pcb_check_drc",
                "或 pcb_rollback(to=undo.token 或 'last') 回滚到布线前",
            ]
        else:
            error_msg += "；验证未通过：" + "；".join(verify_failed)
    elif verify_unavailable and status == "success":
        status = "partial"
        err_code = "PARTIAL"
        error_msg = "布线已写入，但审计/DRC 验证未完成：" + "；".join(warnings[-2:] or ["验证超时或不可用"])
        next_actions = ["单独运行 pcb_audit 与 pcb_check_drc 确认结果"]

    if regressed_rolled_back:
        status = "partial"
        err_code = "REGRESSED_ROLLED_BACK"
        g = result.get("regression_guard") or {}
        error_msg = (f"补布使 DRC 从 {g.get('before')} 劣化到 {g.get('after')}，已自动回滚到补布前；"
                     "同参重试不会变，先换策略（腾焊盘/换层/删挡线/分批）再补")
        next_actions = [
            "本次补线已回滚，板子回到补布前状态；不要用同样参数再补",
            "先 pcb_check_drc 确认当前基线，再针对 local_blocked/congestion 换策略",
        ]

    n_vias = result.get("vias", 0)
    n_segs = result.get("segments", 0)
    if status == "success":
        summary = f"布线完成：{len(routed_nets)} 个网络连通（{n_segs} 段 / {n_vias} 个过孔）"
        if evidence and all(e.get("ok") for e in evidence):
            summary += "，审计与 DRC 通过"
    else:
        summary = error_msg[:300] if error_msg else "布线只完成了一部分"

    result["ok"] = status == "success"
    if status == "success":
        result.pop("error_code", None)
    else:
        result["error"] = error_msg or summary
        result["error_code"] = err_code or "PARTIAL"

    meta_error = None
    if status != "success":
        code = result.get("error_code") or "INTERNAL"
        if error_info is not None:
            try:
                info = error_info(code)
                meta_error = {"category": info["category"], "retryable": info["retryable"],
                              "reason": str(error_msg or summary)[:500]}
            except Exception:  # noqa: BLE001
                meta_error = {"category": "internal", "retryable": False,
                              "reason": str(error_msg or summary)[:500]}
        else:
            meta_error = {"category": "internal", "retryable": False,
                          "reason": str(error_msg or summary)[:500]}
    if make_meta is not None:
        result["_meta"] = make_meta(
            status=status, summary=summary, evidence=evidence, undo=undo,
            warnings=warnings, next_actions=next_actions, error=meta_error,
            spec_version=spec_version)
    else:
        result["_meta"] = {"spec_version": 2, "status": status, "summary": summary,
                           "error": meta_error, "evidence": evidence, "undo": undo,
                           "warnings": warnings, "next_actions": next_actions}
    return result


def _sch_runtime_scope(ctx, sch_layout):
    """把 ctx 的取消/进度/deadline 接进原理图布局引擎的等待与规划循环。"""
    abort_fn = _abort_check
    check = getattr(ctx, "check_abort", None)
    if callable(check):
        abort_fn = check
    progress_fn = None
    pfn = getattr(ctx, "progress", None)
    if callable(pfn):
        def progress_fn(phase, message="", current=None, total=None, **detail):  # noqa: F811
            try:
                pfn(phase, message, current, total, **detail)
            except Exception:  # noqa: BLE001
                pass
    deadline_at = getattr(ctx, "deadline_at", None)
    return sch_layout.tool_scope(abort_check=abort_fn, progress=progress_fn,
                                 deadline_at=deadline_at)


def _execute_inner(tool_name: str, args: dict, ctx) -> dict:
    root = _root(ctx)
    tid = str(getattr(ctx, "task_id", "") or "")
    import cortexia_abort
    cortexia_abort.check(tid or None)
    token = _TASK_ID.set(tid)
    try:
        extra = _fresh_module("cortexia_eda_extra", root)
        bridge = SimpleNamespace(
            ok=_ok,
            fail=_fail,
            prefer_visible=lambda a: _prefer_visible(root, a),
            any_session=lambda a: _any_session(root, a),
            ensure_pcb_active=lambda sid: _ensure_pcb_active(root, sid),
            ensure_sch_active=lambda sid: _ensure_sch_active(root, sid),
            invoke=lambda sid, code, payload, timeout_ms: _invoke_code(root, sid, code, payload, timeout_ms),
        )
        extra_result = extra.execute(tool_name, args, root, bridge)
        if extra_result is not None:
            return extra_result

        if tool_name == "eda_status":
            doctor = _run(root, ["doctor"])
            mode = _run(root, ["mode", "query"])
            sessions = _sessions(root)
            alive = [s for s in sessions if s.get("status") == "alive"]
            return _ok(
                connected=bool(doctor.get("ok") and (doctor.get("value") or {}).get("connected")),
                doctor=doctor.get("value") if doctor.get("ok") else doctor.get("error"),
                mode=(mode.get("value") or {}).get("mode") if mode.get("ok") else None,
                sessions=alive,
                alive_count=len(alive),
            )

        if tool_name == "eda_sessions":
            sessions = _sessions(root)
            alive = [s for s in sessions if s.get("status") == "alive"]
            return _ok(sessions=alive, total=len(sessions))

        if tool_name == "eda_open":
            path = str(args.get("path") or "").strip()
            headless = args.get("headless", True)
            cmd = ["open"]
            if path:
                p = Path(path)
                # 允许直接给工程目录：自动找目录下的 .eprj3 / .eprj2 / .eprj
                if p.is_dir():
                    for suffix in (".eprj3", ".eprj2", ".eprj"):
                        hits = sorted(p.glob(f"*{suffix}"))
                        if hits:
                            p = hits[0]
                            break
                if not p.is_file():
                    return _fail(f"项目文件不存在: {path}（可给 .eprj3 文件或工程目录）")
                cmd += ["--path", str(p)]
            cmd += ["--headless", "true" if headless else "false"]
            return _run(root, cmd)

        if tool_name == "eda_close":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            for s in _sessions(root):
                if s.get("sessionId") == sid and s.get("origin") == "user":
                    return _fail("拒绝关闭用户手动打开的会话（origin=user），请让用户自己关闭")
            return _run(root, ["session", "close", "--session", sid, "--destroy"])

        if tool_name == "eda_invoke":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            code = args.get("code")
            code_file = args.get("code_file")
            if not code and not code_file:
                return _fail("code 和 code_file 至少给一个")
            timeout_ms = int(args.get("timeout_ms") or DEFAULT_TIMEOUT_MS)
            timeout_ms = max(1000, min(timeout_ms, MAX_TIMEOUT_MS))
            cmd = ["invoke", "--session", sid, "--timeout", str(timeout_ms)]
            ext_uuid = str(args.get("ext_uuid") or "").strip()
            if ext_uuid:
                cmd += ["--ext-uuid", ext_uuid]
            fn_name = str(args.get("fn") or "").strip()
            if fn_name:
                cmd += ["--fn", fn_name]
            stdin_text = None
            if code_file:
                path = Path(str(code_file))
                if not path.is_file():
                    return _fail(f"code_file 不存在: {code_file}")
                cmd += ["--code-file", str(path)]
            else:
                # 走 stdin 绕开 Windows 32KB 命令行长度限制
                cmd += ["--code-file", "-"]
                stdin_text = str(code)
            if args.get("args") is not None:
                cmd += ["--args", json.dumps(args["args"], ensure_ascii=False)]
            res = _run(root, cmd, timeout_ms=timeout_ms, stdin_text=stdin_text)
            _add_code_hint(res, stdin_text or "")
            return res

        if tool_name == "eda_doc_api":
            cmd = ["doc", "api"]
            if args.get("search"):
                cmd += ["--search", str(args["search"])]
            else:
                if args.get("class_name"):
                    cmd += ["--class-name", str(args["class_name"])]
                if args.get("method_name"):
                    cmd += ["--method-name", str(args["method_name"])]
            return _run(root, cmd)

        if tool_name == "eda_doc_format":
            cmd = ["doc", "format"]
            if args.get("search"):
                cmd += ["--search", str(args["search"])]
            elif args.get("class_name"):
                cmd += ["--class-name", str(args["class_name"])]
            return _run(root, cmd)

        if tool_name == "eda_validate":
            file = str(args.get("file") or "").strip()
            if not file:
                return _fail("缺少 file")
            if not Path(file).is_file():
                return _fail(f"文件不存在: {file}")
            cmd = ["format", "validate", "--file", file]
            if args.get("lenient"):
                cmd += ["--lenient", "true"]
            if args.get("no_schema"):
                cmd += ["--no-schema", "true"]
            if args.get("max_problems"):
                cmd += ["--max-problems", str(int(args["max_problems"]))]
            if args.get("fail_on_problem"):
                cmd += ["--fail-on-problem"]
            return _run(root, cmd)

        if tool_name == "eda_functions":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            return _run(root, ["functions", "--session", sid])

        if tool_name == "eda_mode":
            target = str(args.get("target") or "").strip()
            if not target:
                return _run(root, ["mode", "query"])
            if target not in ("offline", "half_offline"):
                return _fail("target 只支持 offline / half_offline")
            return _run(root, ["mode", "switch", "--target", target])

        if tool_name == "sch_read":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            data = sch_layout.read_schematic(sid, args.get("schematic"), args.get("page"))
            comps = data.get("components") or []
            labels = data.get("labels") or []
            wires = data.get("wires") or []
            flags = data.get("flags") or []
            return _ok(
                session=sid,
                target=data.get("target"),
                components=[
                    {"designator": c.get("designator"), "name": c.get("name"),
                     "x": c.get("x"), "y": c.get("y"), "bbox": c.get("bbox"),
                     "pins": [{"number": p.get("number"), "name": p.get("name"),
                               "x": p.get("x"), "y": p.get("y"),
                               "id": p.get("id"), "noConnected": bool(p.get("noConnected"))}
                              for p in (c.get("pins") or [])]}
                    for c in comps
                ],
                labels=[{"id": l.get("id"), "net": l.get("net"), "x": l.get("x"), "y": l.get("y")}
                        for l in labels],
                net_flags=[{"id": f.get("id"), "net": f.get("net"), "x": f.get("x"),
                            "y": f.get("y"), "rotation": f.get("rotation")}
                           for f in flags],
                texts=[{"id": t.get("id"), "text": t.get("text"), "x": t.get("x"), "y": t.get("y")}
                       for t in (data.get("texts") or [])],
                wires=[{"id": w.get("id"), "net": w.get("net"), "line": w.get("line")} for w in wires],
                wires_count=len(wires),
            )

        if tool_name == "sch_layout":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            groups = args.get("groups") or None
            with _sch_runtime_scope(ctx, sch_layout):
                result = sch_layout.layout_schematic(
                    sid, groups=groups,
                    schematic=args.get("schematic"), page=args.get("page"),
                    apply=bool(args.get("apply", True)),
                    draw_frames=bool(args.get("draw_frames", True)),
                    sheet_width=args.get("sheet_width"), zone_width=args.get("zone_width"),
                    page_size=args.get("page_size"),
                    clean_orphans=bool(args.get("clean_orphans", True)),
                    verify=bool(args.get("verify", True)),
                    wire_first=bool(args.get("wire_first", True)),
                    auto_nc=bool(args.get("auto_nc", True)),
                )
            return result if isinstance(result, dict) else _fail("布局返回格式异常")

        if tool_name == "sch_audit":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            return _ok(**sch_layout.audit_schematic(
                sid, schematic=args.get("schematic"), page=args.get("page")))

        if tool_name == "sch_no_connect":
            items = args.get("items") or args.get("pins")
            if not isinstance(items, list) or not items:
                return _fail("缺少非空的 items（每项: {designator, pin, noConnect?}）")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            with _sch_runtime_scope(ctx, sch_layout):
                result = sch_layout.set_no_connect(
                    sid, items, schematic=args.get("schematic"), page=args.get("page"),
                    timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("设置非连接返回格式异常")

        if tool_name == "sch_add_net_flags":
            flags = args.get("flags")
            if not isinstance(flags, list) or not flags:
                return _fail("缺少非空的 flags（每项: {type, net, x, y}）")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            with _sch_runtime_scope(ctx, sch_layout):
                result = sch_layout.add_net_flags(
                    sid, flags, schematic=args.get("schematic"), page=args.get("page"),
                    timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("放置网络符号返回格式异常")

        if tool_name == "sch_route_nets":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 300000), MAX_TIMEOUT_MS))
            with _sch_runtime_scope(ctx, sch_layout):
                result = sch_layout.route_nets(
                    sid, schematic=args.get("schematic"), page=args.get("page"),
                    apply=bool(args.get("apply", True)),
                    wire_first=bool(args.get("wire_first", True)),
                    auto_nc=bool(args.get("auto_nc", True)),
                    verify=bool(args.get("verify", True)),
                    timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("重布线返回格式异常")

        if tool_name == "sch_rect_list":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            res = sch_layout.list_rectangles(
                sid, schematic=args.get("schematic"), page=args.get("page"),
                layout_frames_only=bool(args.get("layout_frames_only", False)))
            return res if isinstance(res, dict) else _fail("读取矩形返回格式异常")

        if tool_name == "sch_rect_remove":
            ids = args.get("ids")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表，或改用 layout_frames_only=true")
            if not ids and not bool(args.get("layout_frames_only", False)):
                return _fail("缺少 ids 或 layout_frames_only=true")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            with _sch_runtime_scope(ctx, sch_layout):
                res = sch_layout.remove_rectangles(
                    sid, ids=ids,
                    layout_frames_only=bool(args.get("layout_frames_only", False)),
                    remove_titles=bool(args.get("remove_titles", True)),
                    schematic=args.get("schematic"), page=args.get("page"),
                    timeout_ms=timeout_ms)
            return res if isinstance(res, dict) else _fail("删除矩形返回格式异常")

        if tool_name == "pcb_review":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.review_board(
                sid, stage=str(args.get("stage") or "during")))

        if tool_name == "pcb_audit":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.audit_board(sid))

        if tool_name == "pcb_place":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_place") if args.get("apply") is not False else None
            opts = {k: args[k] for k in ("margin", "max_radius", "apply", "fixed") if args.get(k) is not None}
            return _attach_backup(_ok(**pcb.resolve_overlaps(sid, **opts)), backup)

        if tool_name == "pcb_ca_place":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_ca_place") if args.get("apply") is not False else None
            opts = {k: args[k] for k in ("grid_step", "iterations", "stride", "apply", "groups", "relations", "fixed") if args.get(k) is not None}
            if tid:
                opts["task_id"] = tid
            deadline_at = getattr(ctx, "deadline_at", None)
            if deadline_at is not None:
                opts["deadline_at"] = deadline_at
            progress_fn = getattr(ctx, "progress", None)
            if callable(progress_fn):
                def _ca_progress(phase, message="", current=None, total=None, **detail):
                    try:
                        progress_fn(phase, message, current, total, **detail)
                    except Exception:  # noqa: BLE001
                        pass
                opts["progress"] = _ca_progress
            return _attach_backup(_ok(**pcb.ca_place(sid, **opts)), backup)

        if tool_name == "pcb_layout":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.layout_map(sid))

        if tool_name == "pcb_move":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_move")
            opts = {}
            if args.get("post_text") is not None:
                opts["post_text"] = bool(args["post_text"])
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.move_components(sid, args.get("moves") or [], **opts)), backup)

        if tool_name == "pcb_move_text":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            items = args.get("items")
            if not isinstance(items, list) or not items:
                return _fail("缺少非空的 items（每项给 designator / id / text 之一，以及 x/y 或 cx/cy）")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_move_text")
            return _attach_backup(_ok(**pcb.move_text(sid, items)), backup)

        if tool_name == "pcb_normalize_text":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_normalize_text")
            return _attach_backup(_ok(**pcb.normalize_text(sid)), backup)

        if tool_name in ("pcb_add_texts", "pcb_label_pins", "pcb_place_designators",
                         "pcb_add_cutout", "pcb_add_holes"):
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            if tool_name == "pcb_add_texts":
                texts = args.get("texts")
                if not isinstance(texts, list) or not texts:
                    return _fail("缺少非空的 texts")
            if tool_name == "pcb_add_holes":
                holes = args.get("holes")
                if not isinstance(holes, list) or not holes:
                    return _fail("缺少非空的 holes")
            if tool_name == "pcb_add_cutout" and not args.get("rect") and not args.get("outline"):
                return _fail("缺少 rect 或 outline")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            if tool_name in ("pcb_label_pins", "pcb_place_designators"):
                apply = args.get("apply")
                do_backup = True if apply is None else bool(apply)
            else:
                do_backup = True
            backup = _pcb_autobackup(root, pcb, act, sid, tool_name) if do_backup else None
            if tool_name == "pcb_add_texts":
                return _attach_backup(_ok(**pcb.add_texts(sid, args.get("texts") or [])), backup)
            if tool_name == "pcb_label_pins":
                apply = args.get("apply")
                return _attach_backup(_ok(**pcb.label_connector_pins(
                    sid, apply=True if apply is None else bool(apply))), backup)
            if tool_name == "pcb_place_designators":
                apply = args.get("apply")
                opts = {"apply": True if apply is None else bool(apply)}
                if tid:
                    opts["task_id"] = tid
                return _attach_backup(_ok(**pcb.place_designators(sid, **opts)), backup)
            if tool_name == "pcb_add_cutout":
                opts = {}
                if args.get("width") is not None:
                    opts["width"] = float(args["width"])
                return _attach_backup(_ok(**pcb.add_cutout(
                    sid, rect=args.get("rect"), outline=args.get("outline"), **opts)), backup)
            return _attach_backup(_ok(**pcb.add_holes(sid, args.get("holes") or [])), backup)

        if tool_name == "pcb_resize_pads":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            items = args.get("items")
            if items is not None:
                if not isinstance(items, list):
                    return _fail("items 必须是列表")
                if not items:
                    return _fail("缺少非空的 items，或改用 designator")
            if items is None and not args.get("designator"):
                return _fail("缺少 items 或 designator")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("items", "designator", "numbers", "width", "height", "scale",
                    "delta_width", "delta_height", "apply", "min_ring", "min_size")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.resize_pads(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_remove_texts":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            ids = args.get("ids")
            texts = args.get("texts")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表（缺少要删除的文字 id）")
            if texts is not None and (not isinstance(texts, list) or not texts):
                return _fail("texts 必须是非空列表（缺少要匹配的文字内容）")
            if not ids and not texts and not bool(args.get("connector_power_labels", False)):
                return _fail("缺少 ids / texts / connector_power_labels=true 之一")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("ids", "texts", "layer", "connector_power_labels", "apply")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.remove_texts(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_remove_vias":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            ids = args.get("ids")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表（缺少要删除的过孔 id）")
            if not ids and not bool(args.get("on_pad", False)):
                return _fail("缺少 ids 或 on_pad=true")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("ids", "on_pad", "apply")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.remove_vias(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_autoroute":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            layers = args.get("layers") or [1, 2]
            res = pcb.autoroute(
                sid, nets=args.get("nets"), existing=args.get("existing") or "keep",
                optimization=args.get("optimization") or "ULTRA_FAST",
                rounds=int(args.get("rounds") or 1), pf_passes=int(args.get("pf_passes") or 4),
                layers=layers, timeout_s=float(args.get("timeout_s") or 1500))
            return _ok(**res)

        if tool_name == "pcb_visualize":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb_render = _pcb_render(_root(ctx))
            return _ok(**pcb_render.render_board(
                sid, out_path=args.get("out_path"), scale=args.get("scale")))

        if tool_name == "pcb_check_drc":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            limit = int(args.get("limit") or 30)
            res = pcb._drc_summary(sid, limit=max(1, min(limit, 200)))
            if res.get("passed") is None and res.get("error"):
                return _fail(str(res["error"]))
            if res.get("count") is not None:
                _LAST_DRC[sid] = {"count": res.get("count"), "passed": res.get("passed")}
            return _ok(**res)

        if tool_name == "pcb_clear_routing":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_clear_routing")
            opts = {"nets": args["nets"]} if args.get("nets") else {}
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.clear_routing(sid, **opts)), backup)

        if tool_name == "pcb_via_in_pad":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                sid, err = _prefer_visible(root, args)
                if err:
                    return _fail(err)
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            dry = bool(args.get("dry_run"))
            backup = None if dry else _pcb_autobackup(root, pcb, act, sid, "pcb_via_in_pad")
            keys = ("designators", "nets", "pads", "via_hole", "via_diameter",
                    "min_diameter", "copper_clearance", "hole_gap", "dry_run", "rebuild")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                res = pcb.via_in_pad(sid, **opts)
            except cortexia_abort.Aborted:
                raise
            except Exception as exc:  # noqa: BLE001
                return _fail(f"{type(exc).__name__}: {exc}")
            if not res.get("ok"):
                return _fail(str(res.get("error") or res))
            return _attach_backup(_ok(**res), backup)

        if tool_name == "pcb_recreate":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {
                "board": str(args.get("board") or "").strip(),
                "delete_existing": args.get("delete_existing", True) is not False,
            }
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            res = _invoke_code(root, sid, _PCB_RECREATE_JS, payload, timeout_ms)
            if not res.get("ok"):
                return res
            value = res.get("value")
            if isinstance(value, dict):
                return _ok(session=sid, **value)
            return res

        if tool_name == "pcb_route":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _pcb_route_fail("INVALID_ARG", "缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _pcb_route_fail(
                    "NOT_READY",
                    "PCB 未就绪或工程里没有 PCB："
                    + str(act.get("error") or act.get("value") or ""),
                    hint="确认 EDA 工程已打开且 PCB 页可激活后重试")
            pcb = _pcb_router(_root(ctx))
            lock_key = _pcb_key(act, sid)
            lock_fn = getattr(ctx, "lock", None)
            lock_ctx = (lock_fn(lock_key, "exclusive", 5.0) if callable(lock_fn)
                        else contextlib.nullcontext())
            with lock_ctx:
                backup = _pcb_autobackup(root, pcb, act, sid, "pcb_route")
                keys = ("grid", "clearance", "track", "sensitive_clearance", "stub_distance",
                        "clear_existing", "chunk", "layers", "nets", "ripup_nets",
                        "keep_existing", "finish", "auto_adjust_layout",
                        "layout_rounds", "layout_step", "layout_fixed",
                        "net_widths", "net_order", "allow_vias", "power_net",
                        "node_budget", "net_budget", "route_plane_as_signal")
                opts = {k: args[k] for k in keys if args.get(k) is not None}
                if tid:
                    opts["task_id"] = tid
                deadline_at = getattr(ctx, "deadline_at", None)
                if deadline_at is not None:
                    opts["deadline_at"] = deadline_at
                progress_fn = getattr(ctx, "progress", None)
                if callable(progress_fn):
                    def _route_progress(ev):
                        try:
                            detail = dict(ev.get("detail") or {})
                            progress_fn(ev.get("phase") or "route",
                                        ev.get("message") or "",
                                        ev.get("current"), ev.get("total"),
                                        force=bool(ev.get("force")), **detail)
                        except Exception:  # noqa: BLE001 - 进度失败不影响布线
                            pass
                    opts["progress"] = _route_progress
                try:
                    route_data = pcb.route_board(sid, **opts)
                except cortexia_abort.Aborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    return _pcb_route_fail("INTERNAL", f"{type(exc).__name__}: {exc}",
                                           data={"backup": backup} if backup else None)
                result = dict(route_data or {})
                if backup:
                    result["backup"] = backup
                return _pcb_route_finish(ctx, pcb, sid, args, result, backup)

        if tool_name == "pcb_baseline":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            key = _pcb_key(act, sid)
            action = str(args.get("action") or "save").strip().lower()
            if action == "list":
                return _ok(**inc.list_snapshots(root, key))
            if action != "save":
                return _fail("action 只支持 save / list")
            pcb = _pcb_router(root)
            res = inc.save_snapshot(root, key, pcb, sid, kind="baseline",
                                    label=str(args.get("label") or ""),
                                    note=str(args.get("note") or ""))
            return _ok(key=key, **res)

        if tool_name == "pcb_diff":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            pcb = _pcb_router(root)
            try:
                res = inc.diff_against(root, _pcb_key(act, sid), pcb, sid,
                                       against=str(args.get("against") or "baseline"))
            except ValueError as exc:
                return _fail(str(exc))
            return _ok(key=_pcb_key(act, sid), **res)

        if tool_name == "pcb_rollback":
            # 缺 session_id 时用 _prefer_visible 解析（含自动开可见窗口），
            # 这样撤销链路也能自愈，不用上层自己瞎挑会话。
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            pcb = _pcb_router(root)
            try:
                res = inc.revert(root, _pcb_key(act, sid), pcb, sid,
                                 to=str(args.get("to") or "last"),
                                 dry_run=bool(args.get("dry_run")))
            except (ValueError, RuntimeError) as exc:
                return _fail(str(exc))
            return _ok(key=_pcb_key(act, sid), **res)

        if tool_name == "eda_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return _fail("缺少 query（必填）。可用参数：query、limit、session_id、timeout_ms")
            sid, err = _any_session(root, args)
            if err:
                return _fail(err)
            code = r"""
const a = __CLI__.args || {};
const q = String(a.query || '');
const limit = Math.max(1, Math.min(50, Number(a.limit) || 10));
const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
const items = (await eda.lib_Device.search(q)) || [];
const picked = items.slice(0, limit).map(function (it) {
  return {
    name: it.name,
    uuid: it.uuid,
    libraryUuid: it.libraryUuid,
    lcsc: it.supplierId,
    footprint: it.footprintName || it.footprint || null,
    description: it.description || it.comment || null
  };
});
return { query: q, systemLibrary: sysLib, total: items.length, items: picked };
"""
            return _invoke_code(
                root, sid, code,
                {"query": query, "limit": int(args.get("limit") or 10)},
                int(args.get("timeout_ms") or DEFAULT_TIMEOUT_MS))

        if tool_name == "eda_paths":
            sid, err = _any_session(root, args)
            if err:
                return _fail(err)
            code = r"""
const out = { halfOffline: await eda.sys_Environment.isHalfOfflineMode() };
async function safe(key, fn) {
  try { out[key] = await fn(); } catch (e) { out[key] = null; out[key + 'Error'] = String((e && e.message) || e); }
}
await safe('projects', () => eda.sys_FileSystem.getProjectsPaths());
await safe('eda', () => eda.sys_FileSystem.getEdaPath());
await safe('libraries', () => eda.sys_FileSystem.getLibrariesPaths());
return out;
"""
            return _invoke_code(root, sid, code, None)

        if tool_name == "eda_documents":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            code = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const schematics = [], pcbs = [];
for (const b of (info.data || [])) {
  if (b.schematic && b.schematic.page) {
    for (const p of b.schematic.page) {
      schematics.push({ schematic: b.schematic.name, page: p.name, uuid: p.uuid });
    }
  }
  if (b.pcb) pcbs.push({ pcb: b.pcb.name, uuid: b.pcb.uuid });
}
return {
  project: info.uuid,
  name: info.name || (info.data && info.data[0] && info.data[0].name) || null,
  schematics: schematics,
  pcbs: pcbs
};
"""
            return _invoke_code(root, sid, code, None)

        if tool_name == "eda_open_document":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            wait_ms = max(1000, int(args.get("timeout_ms") or 60000))
            payload = {
                "uuid": str(args.get("uuid") or "").strip(),
                "schematic": args.get("schematic"),
                "page": args.get("page"),
                "pcb": args.get("pcb"),
                "timeout_ms": wait_ms,
            }
            code = r"""
const a = __CLI__.args || {};
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
let target = a.uuid || '';
if (!target) {
  for (const b of (info.data || [])) {
    if (a.pcb && b.pcb && b.pcb.name === a.pcb) target = b.pcb.uuid;
    if (b.schematic && b.schematic.page) {
      for (const p of b.schematic.page) {
        const okSch = !a.schematic || b.schematic.name === a.schematic;
        if (a.page && okSch && p.name === a.page) target = p.uuid;
      }
    }
  }
}
if (!target) throw new Error('找不到目标文档，先用 eda_documents 列出 uuid');
const tabId = await eda.dmt_EditorControl.openDocument(target);
if (!tabId) throw new Error('openDocument 返回空 tabId，文档可能无法打开');
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, Number(a.timeout_ms) || 60000);
return { uuid: target, tabId: tabId, ready: !!ready };
"""
            # 内层等待比 CLI 超时短 10s，先返回 ready 状态而不是被 CLI 判超时
            result = _invoke_code(root, sid, code, payload, wait_ms + 10000)
            value = result.get("value") if isinstance(result, dict) else None
            if isinstance(value, dict) and value.get("ready") is False:
                value["session"] = sid
                value["hint"] = ("文档未就绪。headless 会话 openDocument 后 ready 恒为 false，"
                                 "文件层操作请改用可见会话：eda_open(headless=false) 或用户已开的窗口。")
            return result

        if tool_name in (
            "sch_place_components", "sch_add_net_labels",
            "sch_add_wires", "sch_connect_pins",
            "sch_update_components", "sch_replace_components",
            "sch_remove_primitives", "sch_add_texts", "sch_remove_pin_wires",
        ):
            api_name, list_key = {
                "sch_place_components": ("placeComponents", "parts"),
                "sch_add_net_labels": ("addNetLabels", "labels"),
                "sch_add_wires": ("addWires", "wires"),
                "sch_connect_pins": ("connectPins", "connections"),
                "sch_update_components": ("updateComponents", "updates"),
                "sch_replace_components": ("replaceComponents", "replacements"),
                "sch_remove_primitives": ("removePrimitives", "items"),
                "sch_add_texts": ("addTexts", "texts"),
                "sch_remove_pin_wires": ("removePinWires", "items"),
            }[tool_name]
            items = args.get(list_key)
            if not isinstance(items, list) or not items:
                return _fail(f"缺少非空的 {list_key}")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {list_key: items}
            for key in ("projectId", "schematicName", "pageName"):
                if args.get(key):
                    payload[key] = args[key]
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 180000), MAX_TIMEOUT_MS))
            code = f"return await external.cortexia.{api_name}(__CLI__.args);"
            result = _invoke_code(root, sid, code, payload, timeout_ms)
            if isinstance(result, dict) and result.get("ok") is False:
                if "未注册" in str(result.get("error") or ""):
                    result["hint"] = (
                        "Cortexia EDA Bridge 扩展未加载或是旧版本：在 EDA「高级→扩展管理器」导入 "
                        "eda-extension/build/dist 下的最新 .eext，重启 EDA 后再试。")
            return result

        if tool_name in (
            "pcb_state", "pcb_add_components", "pcb_add_tracks", "pcb_add_vias",
            "pcb_set_outline", "pcb_set_copper_layers",
            "pcb_export", "pcb_sync_schematic",
        ):
            spec = {
                "pcb_state": ("pcbState", None),
                "pcb_add_components": ("pcbAddComponents", "components"),
                "pcb_add_tracks": ("pcbAddTracks", "tracks"),
                "pcb_add_vias": ("pcbAddVias", "vias"),
                "pcb_set_outline": ("pcbSetBoardOutline", ("rect", "outline")),
                "pcb_set_copper_layers": ("pcbSetCopperLayers", "count"),
                "pcb_export": ("pcbExport", "dir"),
                "pcb_sync_schematic": ("pcbSyncSchematic", None),
            }[tool_name]
            api_name, required = spec
            # C：源头拦截会触发 EDA 盲埋孔弹窗的操作
            if tool_name == "pcb_add_vias":
                via_items = args.get("vias") if isinstance(args.get("vias"), list) else []
                bad = set()
                for v in via_items:
                    if not isinstance(v, dict):
                        continue
                    vt = str(v.get("viaType") or v.get("via_type") or "").strip().lower()
                    if vt in ("blind", "buried", "blind_buried", "blindburied") \
                            or v.get("designRuleBlindViaName"):
                        bad.add(vt or "blind/buried")
                if bad:
                    return _fail(
                        "不支持盲孔/埋孔（viaType=" + ",".join(sorted(bad)) + "）："
                        "内层对象和盲埋孔规则会让 EDA 弹窗并阻断画布操作。过孔只用通孔（1-N）；"
                        "确需盲埋孔请人工在 EDA 里改叠层并处理内层。",
                        error_code="INVALID_ARG")
            if tool_name == "pcb_set_copper_layers" and not args.get("confirm"):
                return _fail(
                    "改铜层数会重建叠层、触发 EDA 盲埋孔规则检查，内层已有图元时会被拒绝。"
                    "必须显式传 confirm=true；一般直接用 pcb_route 自动按需升层即可。",
                    error_code="INVALID_ARG")
            if required:
                keys = required if isinstance(required, tuple) else (required,)
                if not any(args.get(k) for k in keys):
                    return _fail("缺少 " + " 或 ".join(keys))
                for k in keys:
                    v = args.get(k)
                    if isinstance(v, list) and not v:
                        return _fail(f"缺少非空的 {k}")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {k: v for k, v in args.items()
                       if k not in ("session_id", "timeout_ms", "confirm")}
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 180000), MAX_TIMEOUT_MS))
            code = f"return await external.cortexia.{api_name}(__CLI__.args);"
            result = _invoke_code(root, sid, code, payload, timeout_ms)
            try:
                dlg_texts, _dlg_clicked = _dialog_guard(root, sid)
                if dlg_texts and isinstance(result, dict):
                    result.setdefault("_dialog_warnings", dlg_texts[:3])
            except Exception:  # noqa: BLE001
                pass
            if isinstance(result, dict) and result.get("ok") is False:
                if "未注册" in str(result.get("error") or ""):
                    result["hint"] = (
                        "Cortexia EDA Bridge 扩展未加载或是旧版本：在 EDA「高级→扩展管理器」导入 "
                        "eda-extension/build/dist 下的最新 .eext（PCB 批次需要 0.3.0+），重启 EDA 后再试。")
            return result

        if tool_name == "eda_ext_call":
            ns = str(args.get("namespace") or "").strip()
            api = str(args.get("api") or "").strip()
            if not ns or not api:
                return _fail("缺少 namespace 或 api")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            code = ("const a = __CLI__.args; "
                    "return await external[a.namespace][a.api](a.args || {});")
            payload = {"namespace": ns, "api": api, "args": args.get("args") or {}}
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            return _invoke_code(root, sid, code, payload, timeout_ms)

        return _fail(f"未知工具: {tool_name}")
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, cortexia_abort.Aborted):
            raise
        try:
            import cortexia_tool_runtime as _tr
            if isinstance(exc, (_tr.ToolTimeout, _tr.ToolBudgetExceeded, _tr.ResourceBusy)):
                raise
        except ImportError:
            pass
        if isinstance(exc, TimeoutError):
            return _fail(f"{type(exc).__name__}: {exc}", error_code="TIMEOUT")
        return _fail(f"{type(exc).__name__}: {exc}")
    finally:
        _TASK_ID.reset(token)


# ---------------------------------------------------------------------------
# v2 统一出口：业务判定 / 证据 / 错误码 / 封套
# ---------------------------------------------------------------------------

_EXPORT_TOOLS = {"pcb_export", "sch_export"}
_INVOKE_TOOLS = {"eda_invoke", "eda_ext_call"}


def _infer_error_code(message: str) -> str:
    text = str(message or "")
    low = text.lower()
    if any(h in low for h in _UNAVAILABLE_HINTS):
        return "EXTERNAL_UNAVAILABLE"
    if any(h in low for h in _NOT_READY_HINTS):
        return "NOT_READY"
    if "找不到 lceda-pro" in text:
        return "EXTERNAL_UNAVAILABLE"
    if "拒绝关闭用户" in text or "denied" in low:
        return "DENIED"
    if "不存在" in text or "未找到" in text:
        return "NOT_FOUND"
    if any(k in text for k in ("缺少", "必须", "只支持", "非空", "不能为", "不支持")):
        return "INVALID_ARG"
    return "INTERNAL"


def _json_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else -1
    except OSError:
        return -1


def _check_exports(result: dict) -> dict | None:
    value = result.get("value")
    if not isinstance(value, dict):
        return None
    exported_raw = value.get("exported")
    failed_raw = value.get("failed")
    if exported_raw is None and failed_raw is None:
        return None
    files: list[dict] = []
    bad: list[str] = []
    for item in exported_raw or []:
        if not isinstance(item, dict):
            continue
        path_str = str(item.get("path") or "").strip()
        path = Path(path_str) if path_str else None
        size = _json_size(path) if path is not None else -1
        ok_file = size > 0
        files.append({"format": item.get("format"), "path": path_str,
                      "bytes": size if ok_file else 0, "ok": ok_file})
        if not ok_file:
            bad.append(path_str or str(item.get("format") or "?"))
    failed = [f for f in (failed_raw or []) if isinstance(f, dict)]
    return {"dir": value.get("dir"), "exported": files, "failed": failed, "bad": bad}


def _finalize_result(tool_name: str, args: dict, result: dict, ctx, meta_spec: dict,
                     started: float) -> dict:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        import cortexia_tool_runtime as _tr
        make_meta = _tr.make_meta
        error_info = _tr.error_info
    except Exception:  # noqa: BLE001
        make_meta = None
        error_info = None

    warnings: list[str] = []
    raw_warn = result.get("warnings")
    if isinstance(raw_warn, list):
        warnings.extend(str(w) for w in raw_warn if w)
    dlg_warn = result.get("_dialog_warnings")
    if isinstance(dlg_warn, list):
        warnings.extend("EDA 弹窗：" + str(t) for t in dlg_warn if t)
    evidence: list[dict] = []
    artifacts: list[dict] = []
    next_actions: list[str] = []

    ok = result.get("ok")
    if ok is None:
        ok = not result.get("error")
    status = "success" if ok else "failed"
    code = str(result.get("error_code") or "").strip()
    error_msg = str(result.get("error") or "").strip()
    effect = str((meta_spec or {}).get("effect") or "write")

    # 已有 v2 封套（理论上只有 pcb_route）直接放行，避免覆盖它的字段
    existing_meta = result.get("_meta")
    if isinstance(existing_meta, dict) and int(existing_meta.get("spec_version") or 0) >= 2:
        return result

    # ---- 导出类：产物文件存在且非空 ----
    if tool_name in _EXPORT_TOOLS and status == "success":
        info = _check_exports(result)
        if info is not None:
            files = info["exported"]
            failed = info["failed"]
            bad = info["bad"]
            good = [f for f in files if f.get("ok")]
            for f in good:
                artifacts.append({"kind": "file", "path": f["path"],
                                  "size": f.get("bytes"), "format": f.get("format")})
            ev_ok = bool(good) and not failed and not bad
            summary_ev = f"导出 {len(good)}/{len(files)} 个文件有效"
            if failed:
                summary_ev += f"，{len(failed)} 个格式失败"
            if bad:
                summary_ev += f"，{len(bad)} 个文件缺失或为空"
            evidence.append({"kind": "artifact", "source": tool_name, "ok": ev_ok,
                             "summary": summary_ev,
                             "data": {"files": files[:20], "failed": failed[:10],
                                      "bad": bad[:10], "dir": info.get("dir")},
                             "ts": ts})
            if not ev_ok:
                if good and not bad:
                    status = "partial"
                    code = "PARTIAL"
                    error_msg = "导出部分失败：" + summary_ev
                else:
                    status = "failed" if not good else "partial"
                    code = "VERIFY_FAILED" if bad else ("EXTERNAL_ERROR" if not good else "PARTIAL")
                    error_msg = "导出产物校验失败：" + summary_ev
                next_actions.append("检查导出目录写权限/覆盖参数，或缩小 formats 后重试")
                if bad and good:
                    warnings.append("部分导出文件缺失或为空：" + ", ".join(bad[:5]))
        else:
            # 只有真实导出返回带 exported/failed 字段时才验证；测试桩可能只回 {}
            if args.get("dry_run") is not True and result.get("value") is not None:
                warnings.append("导出结果未包含 exported/failed 字段，未验证产物文件")

    # ---- eda_invoke：JS 跑完 ≠ 业务成功 ----
    if tool_name == "eda_invoke" and status == "success":
        value = result.get("value")
        if isinstance(value, dict) and isinstance(value.get("ok"), bool):
            if value["ok"]:
                evidence.append({"kind": "self", "source": tool_name, "ok": True,
                                 "summary": "JS 返回 value.ok=true", "data": {},
                                 "ts": ts})
            else:
                status = "failed"
                code = "EXTERNAL_ERROR"
                error_msg = str(value.get("error") or value.get("message")
                                or "eda_invoke 脚本返回 value.ok=false")
                evidence.append({"kind": "self", "source": tool_name, "ok": False,
                                 "summary": error_msg[:200], "data": {"value_ok": False},
                                 "ts": ts})
                next_actions.append("读取 value 里的错误/返回内容后修正脚本，再重试")
        else:
            status = "partial"
            code = "PARTIAL"
            error_msg = "eda_invoke 已执行，但返回值无法判定业务是否成功（未验证）"
            warnings.append("eda_invoke 返回值没有布尔 ok，无法确认业务结果")
            evidence.append({"kind": "self", "source": tool_name, "ok": False,
                             "summary": "返回结果无法判定业务成功（未验证）",
                             "data": {"value_type": type(value).__name__}, "ts": ts})
            next_actions = ["在 JS 末尾返回 {ok: true/false, ...} 以便判定业务结果，"
                            "或用对应读工具回读确认"]

    # ---- 扩展调用返回 value.ok=false → partial ----
    if status == "success" and tool_name not in _EXPORT_TOOLS and tool_name not in _INVOKE_TOOLS:
        value = result.get("value")
        if isinstance(value, dict) and value.get("ok") is False:
            status = "partial"
            code = "PARTIAL"
            error_msg = str(value.get("error") or f"{tool_name} 执行了但业务返回 ok=false")
            warnings.append("扩展接口返回 ok=false，部分步骤可能未生效")
            evidence.append({"kind": "self", "source": tool_name, "ok": False,
                             "summary": error_msg[:200], "data": {}, "ts": ts})

    # ---- sch_layout：写入步骤有失败 → partial ----
    if tool_name == "sch_layout" and status == "failed":
        errs = result.get("errors")
        if isinstance(errs, list) and errs:
            status = "partial"
            code = "PARTIAL"
            error_msg = f"原理图布局部分步骤执行失败：{len(errs)} 步，{str(errs)[:200]}"
            next_actions = ["查看 errors 定位失败步骤，或重跑 sch_layout"]

    # ---- sch_layout：验收审计 check ----
    if tool_name == "sch_layout" and isinstance(result.get("check"), dict):
        check = result["check"]
        ok_check = bool(check.get("ok"))
        counts = check.get("counts") or {}
        evidence.append({"kind": "audit", "source": "sch_audit", "ok": ok_check,
                         "summary": ("原理图验收审计通过" if ok_check
                                     else f"原理图验收审计未通过：{counts}"),
                         "data": {"counts": counts,
                                  "problems": (check.get("problems") or [])[:10]},
                         "ts": ts})
        if status == "success" and not ok_check:
            status = "partial"
            code = "VERIFY_FAILED"
            error_msg = f"原理图布局已写入，但验收审计未通过：{counts}"
            next_actions = ["按 check.problems 调整 groups / page_size / wire_first 后重跑 sch_layout",
                            "或单独跑 sch_audit 查看未通过项"]
    if tool_name == "sch_layout" and status == "success" and args.get("verify") is False:
        warnings.append("verify=false，未执行原理图验收审计")

    # ---- pcb_ca_place：候选布局几何证据 ----
    if tool_name == "pcb_ca_place" and status == "success" and "violations" in result:
        applied = bool(args.get("apply"))
        violations = result.get("violations") or []
        blocked = result.get("apply_blocked")
        rem_s = result.get("remaining_shorts")
        rem_o = result.get("remaining_overlaps")
        if applied and ("applied" in result or blocked):
            ok_geo = not blocked and rem_s == 0 and rem_o == 0
            evidence.append({"kind": "geometry", "source": "pcb_ca_place", "ok": ok_geo,
                             "summary": (f"已应用，剩余短路 {rem_s} / 重叠 {rem_o}"
                                         if ok_geo else
                                         f"未应用或存在几何冲突：violations={len(violations)}, "
                                         f"剩余短路 {rem_s}, 重叠 {rem_o}"),
                             "data": {"violations": violations[:10],
                                      "remaining_shorts": rem_s,
                                      "remaining_overlaps": rem_o,
                                      "apply_blocked": bool(blocked)}, "ts": ts})
            if not ok_geo:
                status = "partial"
                code = "VERIFY_FAILED"
                error_msg = ("候选布局违规，未应用：" +
                             (str((blocked or {}).get("reason") or "")
                              if isinstance(blocked, dict) else "")
                             or "布局后仍有短路/重叠")
                next_actions = ["查看 violations 调整 fixed / groups / relations 后重跑 pcb_ca_place"]
        else:
            feasible = result.get("candidate_feasible")
            evidence.append({"kind": "preview", "source": "pcb_ca_place",
                             "ok": bool(feasible) if feasible is not None else not violations,
                             "summary": (f"预览候选布局：violations={len(violations)}, "
                                         f"剩余短路 {rem_s}, 重叠 {rem_o}"),
                             "data": {"violations": violations[:10],
                                      "candidate_feasible": feasible,
                                      "remaining_shorts": rem_s,
                                      "remaining_overlaps": rem_o}, "ts": ts})

    # ---- 审计 / DRC 证据 ----
    def _pick(res: dict, key: str):
        if key in res:
            return res[key]
        val = res.get("value")
        if isinstance(val, dict) and key in val:
            return val[key]
        return None

    if tool_name == "pcb_check_drc" and status == "success":
        passed = _pick(result, "passed")
        count = _pick(result, "count")
        evidence.append({"kind": "drc", "source": "pcb_check_drc",
                         "ok": bool(passed) if passed is not None else False,
                         "summary": f"passed={passed}; count={count}",
                         "data": {"passed": passed, "count": count,
                                  "items": (_pick(result, "items") or [])[:10]}, "ts": ts})
    if tool_name == "pcb_audit" and status == "success":
        rules = [r for r in (result.get("rules") or []) if isinstance(r, dict)]
        if rules:
            failed_rules = [str(r.get("rule")) for r in rules if not r.get("ok")]
            evidence.append({"kind": "audit", "source": "pcb_audit",
                             "ok": not failed_rules,
                             "summary": (f"审计通过 {result.get('passed')}/{result.get('total')}"
                                         if not failed_rules else
                                         f"审计未通过 {len(failed_rules)} 项：" + ", ".join(failed_rules[:8])),
                             "data": {"passed": result.get("passed"),
                                      "total": result.get("total"),
                                      "failed": failed_rules[:20]}, "ts": ts})
    if tool_name == "sch_audit":
        problems = _pick(result, "problems") or []
        editor_overlaps = (_pick(result, "editor_overlaps") or {}).get("overlaps") or []
        evidence.append({"kind": "audit", "source": "sch_audit",
                         "ok": not problems and not editor_overlaps,
                         "summary": f"问题 {len(problems)} 项；编辑器重叠 {len(editor_overlaps)} 项",
                         "data": {"problems": problems[:10],
                                  "editor_overlaps": editor_overlaps[:10]}, "ts": ts})
        if status == "failed" and not error_msg:
            code = "VERIFY_FAILED"
            error_msg = f"原理图审计未通过：{len(problems)} 项问题 / 编辑器重叠 {len(editor_overlaps)} 项"
            next_actions = ["按 problems 修正原理图后重跑 sch_audit"]
    if tool_name in ("sch_drc", "sch_verify_netlist") and status == "success":
        if _pick(result, "passed") is not None or _pick(result, "count") is not None:
            passed = _pick(result, "passed")
            count = _pick(result, "count")
            evidence.append({"kind": "drc" if tool_name == "sch_drc" else "audit",
                             "source": tool_name,
                             "ok": bool(passed) if passed is not None else False,
                             "summary": f"passed={passed}; count={count}",
                             "data": {"passed": passed, "count": count}, "ts": ts})

    # ---- 工具自身没给 error_code 时按错误文本归类 ----
    if status != "success":
        if not code:
            code = _infer_error_code(error_msg)
        if not error_msg:
            error_msg = f"{tool_name} 执行失败（{code}）"
        result["ok"] = False
        result["error"] = error_msg
        result["error_code"] = code
        if not next_actions:
            info = error_info(code) if error_info is not None else {"retryable": False}
            if info.get("retryable"):
                next_actions.append("外部服务暂不可用/未就绪，稍后重试或先调 eda_status 检查连接")
            elif code in ("VERIFY_FAILED", "PARTIAL"):
                next_actions.append("查看 _meta.evidence 未通过项，修正后重跑验证")
            elif code == "INVALID_ARG":
                next_actions.append("核对工具参数说明后重试")
    else:
        result.pop("error_code", None)

    # ---- undo：从 backup / 已有 undo 字段提取 ----
    undo = None
    if isinstance(result.get("undo"), dict):
        undo = dict(result["undo"])
    backup = result.get("backup")
    if undo is None and isinstance(backup, dict) and backup.get("id"):
        undo = {"available": True, "kind": "snapshot", "token": backup.get("id"),
                "role": backup.get("role"), "restore_tool": "pcb_rollback",
                "note": f"{tool_name} 前自动留底；tool_undo(token=...) 或 "
                        f"pcb_rollback(to=token 或 'last') 恢复"}

    # ---- artifacts：图像类输出 ----
    for key in ("image_paths",):
        vals = result.get(key)
        if isinstance(vals, list):
            for path_str in vals[:10]:
                if isinstance(path_str, str) and path_str.strip():
                    artifacts.append({"kind": "file", "path": path_str.strip()})
    if tool_name == "eda_render_view" and isinstance(result.get("value"), dict):
        p = result["value"].get("path") or result["value"].get("file")
        if p:
            artifacts.append({"kind": "file", "path": str(p)})

    # ---- summary ----
    if status == "success":
        if tool_name in _EXPORT_TOOLS and evidence:
            summary = evidence[0].get("summary") or f"{tool_name} 完成"
        elif tool_name == "sch_layout":
            summary = (f"原理图布局完成：{result.get('components')} 个器件 / "
                       f"{result.get('wires')} 根导线")
        elif tool_name == "pcb_ca_place":
            summary = f"候选布局计算完成（迭代 {result.get('iterations')} 轮）"
        elif tool_name == "pcb_check_drc":
            summary = f"DRC 完成：passed={result.get('passed')}, count={result.get('count')}"
        elif tool_name == "pcb_audit":
            summary = f"PCB 审计完成：passed={result.get('passed')}/{result.get('total')}"
        else:
            summary = f"{tool_name} 完成"
    else:
        summary = error_msg[:300]

    meta_error = None
    if status != "success" and error_info is not None:
        try:
            info = error_info(code)
            meta_error = {"category": info["category"], "retryable": info["retryable"],
                          "reason": str(error_msg)[:500]}
        except Exception:  # noqa: BLE001
            meta_error = None

    dedup_warn = list(dict.fromkeys(warnings))
    if make_meta is not None:
        result["_meta"] = make_meta(
            status=status, summary=summary, evidence=evidence, undo=undo,
            artifacts=artifacts, warnings=dedup_warn, next_actions=next_actions,
            error=meta_error, spec_version=2)
    else:
        result["_meta"] = {"spec_version": 2, "status": status, "summary": summary,
                           "error": meta_error, "evidence": evidence, "undo": undo,
                           "artifacts": artifacts, "warnings": dedup_warn,
                           "next_actions": next_actions}
    return result


def execute(tool_name: str, args: dict, ctx) -> dict:
    """插件出口：包一层 v2 统一封套 + 资源锁；pcb_route 自己已经产出 v2 封套。"""
    args = args if isinstance(args, dict) else {}
    meta_spec = _plugin_tool_meta(tool_name)
    started = time.monotonic()
    held: list = []
    tok_ctx = _CTX.set(ctx)
    tok_tool = _TOOL.set(tool_name)
    tok_held = _HELD_LOCKS.set(held)
    try:
        _acquire_pre_lock(ctx, tool_name, args, meta_spec, held)
        result = _execute_inner(tool_name, args, ctx)
        if not isinstance(result, dict):
            result = _fail(f"{tool_name} 返回了非 dict 结果: {type(result).__name__}")
        return _finalize_result(tool_name, args, result, ctx, meta_spec, started)
    finally:
        for cm in reversed(held):
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        _HELD_LOCKS.reset(tok_held)
        _TOOL.reset(tok_tool)
        _CTX.reset(tok_ctx)
