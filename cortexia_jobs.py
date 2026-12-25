#!/usr/bin/env python3
"""cortexia_jobs — 长任务（job）注册表与后台执行框架（Tool Runtime Spec v2 2.12）。

用于超过同步上限或需要跨多轮观察的任务：
  - 工具声明 long_running=true 后返回 _meta.status="running" + job_id；
  - 本地任务在工作线程里跑，进度写 .cortexia/jobs/<job_id>.json；
  - 外部 agent（ext_dispatch）的运行状态映射成同一种 job 快照，job_id = run_id；
  - 通用工具 job_wait / job_status / job_cancel（plugins/jobs）；
  - Esc / 任务取消通过 watcher 与 cancel_for_task 自动传播；
  - 后端重启后进程内找不到的 running 任务标 interrupted。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cortexia_workspace import VAULT_DIR

JOBS_DIRNAME = "jobs"
TERMINAL_STATUSES = ("completed", "failed", "cancelled", "timeout", "interrupted")

_LOCK = threading.RLock()
_RUNNING: dict[str, dict] = {}
_WATCHING: set[str] = set()


def _now_iso() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _root(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR)


def _jobs_dir(root: str | Path | None = None) -> Path:
    path = _root(root) / ".cortexia" / JOBS_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _job_path(job_id: str, root: str | Path | None = None) -> Path:
    safe = "".join(ch for ch in str(job_id) if ch.isalnum() or ch in "_-")
    return _jobs_dir(root) / f"{safe}.json"


def _new_job_id() -> str:
    return f"job_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _read_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_job(job: dict, root: str | Path | None = None) -> None:
    job["updated_at"] = _now_iso()
    path = _job_path(job["id"], root)
    payload = json.dumps(job, ensure_ascii=False, indent=2, default=str)
    with _LOCK:
        for attempt in range(6):
            tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)
                return
            except (PermissionError, OSError):
                time.sleep(0.02 * (attempt + 1))
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
        try:
            path.write_text(payload, encoding="utf-8")
        except OSError:
            pass


def _base_job(job_id: str, tool: str, args: dict | None, session_id: str, task_id: str,
              kind: str = "local", external_run_id: str = "") -> dict:
    try:
        import cortexia_tool_runtime as runtime
        args_keys = runtime.args_keys(args or {})
        args_preview = runtime.redact_args_preview(args or {})
    except Exception:  # noqa: BLE001
        args_keys, args_preview = [], {}
    now = _now_iso()
    return {
        "id": job_id,
        "kind": kind,
        "tool": tool,
        "status": "running",
        "created_at": now,
        "started_at": now,
        "finished_at": "",
        "updated_at": now,
        "session_id": str(session_id or ""),
        "task_id": str(task_id or ""),
        "args_keys": args_keys,
        "args": args_preview,
        "progress": {"phase": "queued", "message": "", "current": None,
                     "total": None, "pct": None, "updated_at": now},
        "progress_events": 0,
        "result_summary": "",
        "error": "",
        "error_code": "",
        "duration_ms": 0,
        "result": None,
        "external_run_id": str(external_run_id or ""),
    }


# ---------------------------------------------------------------------------
# 本地任务
# ---------------------------------------------------------------------------

def submit(tool: str, run_fn, *, args: dict | None = None,
           root: str | Path | None = None, session_id: str = "",
           task_id: str = "", timeout_s: float | None = None,
           cancel_fn=None, job_id: str | None = None,
           meta: dict | None = None) -> dict:
    """提交一个本地后台任务。

    run_fn(progress, cancel_event) -> dict：progress(phase, message, current=None,
    total=None, **detail) 上报进度；cancel_event 置位时应尽快返回。
    """
    job_id = job_id or _new_job_id()
    base = _root(root)
    job = _base_job(job_id, tool, args, session_id, task_id, kind="local")
    if isinstance(meta, dict):
        job["meta"] = dict(meta)
    _write_job(job, base)
    cancel_event = threading.Event()
    done = threading.Event()
    state = {"thread": None, "cancel": cancel_event, "done": done,
             "cancel_fn": cancel_fn, "reason": "", "timeout_s": timeout_s,
             "started_mono": time.monotonic()}
    with _LOCK:
        _RUNNING[job_id] = state
    th = threading.Thread(target=_run_local, args=(job_id, base, run_fn, state),
                          name=f"cortexia-job-{job_id}", daemon=True)
    state["thread"] = th
    th.start()
    threading.Thread(target=_watch_job, args=(job_id, base, session_id, task_id, state),
                     name=f"cortexia-job-watch-{job_id}", daemon=True).start()
    return job


def _run_local(job_id: str, root: Path, run_fn, state: dict) -> None:
    cancel_event: threading.Event = state["cancel"]

    def progress(phase: str, message: str = "", current=None, total=None, **detail) -> None:
        job = _read_file(_job_path(job_id, root)) or {}
        if not job:
            return
        try:
            cur = int(current) if current is not None else None
        except (TypeError, ValueError):
            cur = None
        try:
            tot = int(total) if total is not None else None
        except (TypeError, ValueError):
            tot = None
        job["progress"] = {
            "phase": str(phase or ""), "message": str(message or "")[:300],
            "current": cur, "total": tot,
            "pct": round(cur / tot, 3) if (cur is not None and tot) else None,
            "updated_at": _now_iso(), "detail": detail or {},
        }
        job["progress_events"] = int(job.get("progress_events") or 0) + 1
        _write_job(job, root)

    try:
        result = run_fn(progress, cancel_event)
    except Exception as exc:  # noqa: BLE001
        import cortexia_abort
        name = type(exc).__name__
        if isinstance(exc, cortexia_abort.Aborted) or cancel_event.is_set():
            state["reason"] = state.get("reason") or "cancelled"
            result = None
        elif isinstance(exc, TimeoutError) or name == "ToolTimeout":
            state["reason"] = "timeout"
            result = None
        else:
            result = {"ok": False, "error": f"{name}: {exc}", "error_code": "INTERNAL"}
    finally:
        pass

    job = _read_file(_job_path(job_id, root)) or {"id": job_id}
    if job.get("status") in TERMINAL_STATUSES:
        # 取消/超时已由 watcher 落盘，保留终态，只补结果
        if isinstance(result, dict):
            job["result"] = result
            _write_job(job, root)
        with _LOCK:
            _RUNNING.pop(job_id, None)
        state["done"].set()
        return
    reason = state.get("reason") or ("cancelled" if cancel_event.is_set() else "")
    status = "completed"
    error = ""
    error_code = ""
    meta = result.get("_meta") if isinstance(result, dict) and isinstance(result.get("_meta"), dict) else {}
    if reason == "timeout":
        status = "timeout"
        error = f"job 超过 {state.get('timeout_s')} 秒未结束，已中止"
        error_code = "TIMEOUT"
    elif reason in ("cancelled", "aborted"):
        status = "cancelled"
        error = "job 已取消"
        error_code = "ABORTED"
    elif isinstance(result, dict):
        meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
        mstatus = str(meta.get("status") or "")
        if mstatus == "timeout":
            status, error_code = "timeout", "TIMEOUT"
        elif mstatus == "aborted":
            status, error_code = "cancelled", "ABORTED"
        elif mstatus == "failed" or result.get("ok") is False:
            status, error_code = "failed", str(result.get("error_code") or "INTERNAL")
        error = str(result.get("error") or "")
    job["status"] = status
    job["error"] = error
    job["error_code"] = error_code
    job["finished_at"] = _now_iso()
    job["duration_ms"] = int((time.monotonic() - state["started_mono"]) * 1000)
    job["result"] = result
    if status == "completed":
        job["result_summary"] = str(meta.get("summary") or "job 完成")[:300]
    else:
        job["result_summary"] = (error or f"job {status}")[:300]
    _write_job(job, root)
    with _LOCK:
        _RUNNING.pop(job_id, None)
    state["done"].set()


def _watch_job(job_id: str, root: Path, session_id: str, task_id: str, state: dict) -> None:
    """Esc / 任务取消 / 超时监控：置取消标志并通知执行器的 cancel_fn。"""
    cancel: threading.Event = state["cancel"]
    done: threading.Event = state["done"]
    started = state["started_mono"]
    timeout_s = state.get("timeout_s")
    while not done.is_set() and not cancel.is_set():
        if timeout_s and time.monotonic() - started > float(timeout_s):
            state["reason"] = "timeout"
            cancel.set()
            _notify_cancel(state)
            break
        try:
            import cortexia_abort
            if cortexia_abort.is_aborted(task_id or None):
                state["reason"] = "cancelled"
                cancel.set()
                _notify_cancel(state)
                _mark_cancelled(job_id, root, "操作已取消（Esc）")
                break
        except Exception:  # noqa: BLE001
            pass
        done.wait(0.2)


def _notify_cancel(state: dict) -> None:
    fn = state.get("cancel_fn")
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def _mark_cancelled(job_id: str, root: Path, message: str, status: str = "cancelled",
                    error_code: str = "ABORTED") -> bool:
    job = _read_file(_job_path(job_id, root))
    if not job or job.get("status") in TERMINAL_STATUSES:
        return False
    job["status"] = status
    job["error"] = message
    job["error_code"] = error_code
    job["finished_at"] = _now_iso()
    job["result_summary"] = message[:300]
    _write_job(job, root)
    return True


# ---------------------------------------------------------------------------
# 外部 agent 任务（job_id = run_id）
# ---------------------------------------------------------------------------

_EXT_STATUS_MAP = {
    "running": "running",
    "succeeded": "completed",
    "completed": "completed",
    "failed": "failed",
    "timeout": "timeout",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
}


def _sync_external_job(run_id: str, root: Path, *, session_id: str = "",
                       task_id: str = "", tool: str = "ext_dispatch",
                       run: dict | None = None) -> dict | None:
    try:
        import cortexia_external_agent as ext
    except Exception:  # noqa: BLE001
        return None
    if run is None:
        data = ext.status(run_id, root=root)
        if not isinstance(data, dict) or not data.get("ok"):
            return None
        run = data.get("run") or {}
    if not isinstance(run, dict) or not run.get("id"):
        return None
    existing = _read_file(_job_path(run_id, root)) or {}
    job = existing or _base_job(run_id, tool, {}, session_id, task_id,
                                kind="external", external_run_id=run_id)
    job["id"] = run_id
    job["kind"] = "external"
    job["tool"] = job.get("tool") or tool
    job["external_run_id"] = run_id
    job["session_id"] = str(run.get("origin_session_id") or job.get("session_id") or "")
    if task_id:
        job["task_id"] = str(task_id)
    if session_id and not job.get("session_id"):
        job["session_id"] = str(session_id)
    job["created_at"] = job.get("created_at") or run.get("created_at") or _now_iso()
    job["started_at"] = job.get("started_at") or run.get("created_at") or job["created_at"]
    status = _EXT_STATUS_MAP.get(str(run.get("status") or ""), "failed")
    job["status"] = status
    job["finished_at"] = str(run.get("finished_at") or "") if status in TERMINAL_STATUSES else ""
    steps = run.get("steps") or []
    last = steps[-1] if steps and isinstance(steps[-1], dict) else {}
    job["progress"] = {
        "phase": "external" if status == "running" else status,
        "message": (f"{last.get('tool') or ''} {last.get('input') or ''}".strip()[:300]
                    if last else str(run.get("status") or "")),
        "current": len(steps), "total": None, "pct": None, "updated_at": _now_iso(),
    }
    job["progress_events"] = len(steps)
    job["error"] = str(run.get("error") or "")
    job["error_code"] = ("" if status == "completed" else
                         {"timeout": "TIMEOUT", "cancelled": "ABORTED",
                          "interrupted": "INTERNAL"}.get(status, "EXTERNAL_ERROR"))
    result = None
    if status in TERMINAL_STATUSES:
        result = {
            "ok": status == "completed",
            "run_id": run_id,
            "status": run.get("status"),
            "platform": run.get("platform"),
            "task": run.get("task"),
            "result": str(run.get("result") or "")[:8000],
            "error": run.get("error", ""),
            "steps": steps[-30:],
            "acceptance": run.get("acceptance", {}),
            "write_back": run.get("write_back", {}),
            "log_path": run.get("log_path", ""),
        }
        if status != "completed":
            result["error_code"] = job["error_code"]
        job["result"] = result
        job["result_summary"] = (str(run.get("result") or "")[:300] if status == "completed"
                                 else str(run.get("error") or f"外部任务 {status}")[:300])
        try:
            created = datetime.fromisoformat(str(run.get("created_at")))
            finished = datetime.fromisoformat(str(run.get("finished_at") or job["finished_at"]))
            job["duration_ms"] = max(0, int((finished - created).total_seconds() * 1000))
        except Exception:  # noqa: BLE001
            pass
    _write_job(job, root)
    return job


def register_external(run_id: str, root: str | Path | None = None, *, session_id: str = "",
                      task_id: str = "", tool: str = "ext_dispatch") -> dict | None:
    """把一次外部 agent 运行登记成 job（job_id = run_id），并挂 Esc 监控。"""
    base = _root(root)
    job = _sync_external_job(run_id, base, session_id=session_id, task_id=task_id, tool=tool)
    if job is None:
        return None
    _start_external_watch(run_id, base, task_id)
    return job


def _start_external_watch(run_id: str, root: Path, task_id: str) -> None:
    key = f"{root}|{run_id}"
    with _LOCK:
        if key in _WATCHING:
            return
        _WATCHING.add(key)

    def _watch() -> None:
        try:
            while True:
                job = _sync_external_job(run_id, root)
                if not job or job.get("status") in TERMINAL_STATUSES:
                    return
                try:
                    import cortexia_abort
                    if cortexia_abort.is_aborted(task_id or None):
                        try:
                            import cortexia_external_agent as ext
                            ext.cancel(run_id, root=root)
                        except Exception:  # noqa: BLE001
                            pass
                        return
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.25)
        finally:
            with _LOCK:
                _WATCHING.discard(key)

    threading.Thread(target=_watch, name=f"cortexia-job-ext-{run_id}", daemon=True).start()


# ---------------------------------------------------------------------------
# 查询 / 等待 / 取消
# ---------------------------------------------------------------------------

def _maybe_recover(job: dict, root: Path) -> dict:
    if job.get("status") != "running":
        return job
    job_id = str(job.get("id") or "")
    with _LOCK:
        alive = job_id in _RUNNING
    if alive:
        return job
    # 线程可能刚写完终态并退出：重读一次，避免把 completed 覆盖成 interrupted
    fresh = _read_file(_job_path(job_id, root))
    if fresh and fresh.get("status") != "running":
        return fresh
    # 本地任务进程内找不到执行线程 → 后端重启/进程退出，标 interrupted
    job["status"] = "interrupted"
    job["error"] = job.get("error") or "后台任务已不在（后端重启或进程退出），无法确认执行结果"
    job["error_code"] = "INTERNAL"
    job["finished_at"] = job.get("finished_at") or _now_iso()
    job["result_summary"] = job["error"]
    _write_job(job, root)
    return job


def get(job_id: str, root: str | Path | None = None,
        *, task_id: str = "", tool: str = "ext_dispatch") -> dict | None:
    """读取 job 快照；外部 run 自动同步，丢失执行线程的本地 running 标 interrupted。"""
    job_id = str(job_id or "").strip()
    if not job_id:
        return None
    base = _root(root)
    path = _job_path(job_id, base)
    existing = _read_file(path)
    is_external = job_id.startswith("ext_") or (existing or {}).get("kind") == "external"
    if is_external:
        job = _sync_external_job(job_id, base, task_id=task_id,
                                 tool=(existing or {}).get("tool") or tool)
        if job is not None:
            return job
    if existing is None:
        return None
    if existing.get("kind") == "local":
        return _maybe_recover(existing, base)
    return existing


def wait(job_id: str, timeout_s: float = 60.0, root: str | Path | None = None,
         poll_s: float = 0.15) -> dict | None:
    """阻塞等待 job 结束或超时；返回最后一次快照（超时仍未结束时 status=running）。"""
    deadline = time.monotonic() + max(0.0, float(timeout_s or 0))
    while True:
        job = get(job_id, root)
        if job is None:
            return None
        if job.get("status") in TERMINAL_STATUSES:
            return job
        if time.monotonic() >= deadline:
            return job
        time.sleep(min(poll_s, max(0.01, deadline - time.monotonic())))


def cancel(job_id: str, root: str | Path | None = None, source: str = "") -> dict:
    """取消一个 job：本地任务置取消事件并落盘；外部任务委托 ext.cancel。"""
    job_id = str(job_id or "").strip()
    base = _root(root)
    job = get(job_id, base)
    if job is None:
        return {"ok": False, "error": f"未找到 job: {job_id}", "error_code": "NOT_FOUND"}
    if job.get("status") in TERMINAL_STATUSES:
        return {"ok": False, "error": f"job 已结束（{job.get('status')}），不能取消",
                "error_code": "PRECONDITION_FAILED", "job": job}
    if job.get("kind") == "external" or job_id.startswith("ext_"):
        try:
            import cortexia_external_agent as ext
            res = ext.cancel(job_id, root=base)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"取消外部任务失败: {exc}",
                    "error_code": "EXTERNAL_ERROR"}
        if isinstance(res, dict) and res.get("ok"):
            return {"ok": True, "job_id": job_id, "status": res.get("status") or "cancelling",
                    "job": get(job_id, base)}
        return res if isinstance(res, dict) else {"ok": False, "error": "取消失败"}
    with _LOCK:
        state = _RUNNING.get(job_id)
    if state is not None:
        if not state.get("reason"):
            state["reason"] = "cancelled"
        state["cancel"].set()
        _notify_cancel(state)
    _mark_cancelled(job_id, base, source or "job 已取消")
    return {"ok": True, "job_id": job_id, "status": "cancelled", "job": get(job_id, base)}


def cancel_for_task(task_id: str, root: str | Path | None = None, source: str = "") -> int:
    """把取消传播给某个 task_id 下所有 running 的 job；返回取消数量。"""
    task_id = str(task_id or "")
    if not task_id:
        return 0
    base = _root(root)
    targets: list[str] = []
    with _LOCK:
        for job_id, state in list(_RUNNING.items()):
            job = _read_file(_job_path(job_id, base)) or {}
            if str(job.get("task_id") or "") == task_id:
                targets.append(job_id)
    for path in _jobs_dir(base).glob("*.json"):
        job = _read_file(path)
        if not job or job.get("status") != "running":
            continue
        if str(job.get("task_id") or "") == task_id and job.get("id") not in targets:
            targets.append(str(job.get("id")))
    n = 0
    for job_id in targets:
        res = cancel(job_id, base, source=source or "任务取消")
        if res.get("ok"):
            n += 1
    return n


def list_jobs(root: str | Path | None = None, *, session_id: str = "",
              limit: int = 50) -> list[dict]:
    base = _root(root)
    ids: list[str] = []
    for path in sorted(_jobs_dir(base).glob("*.json")):
        job = _read_file(path)
        if job and job.get("id"):
            ids.append(str(job["id"]))
    try:
        import cortexia_external_agent as ext
        for item in ext.active_runs(session_id=session_id or None, root=base):
            rid = str(item.get("id") or "")
            if rid and rid not in ids:
                ids.append(rid)
    except Exception:  # noqa: BLE001
        pass
    out: list[dict] = []
    for job_id in ids:
        job = get(job_id, base)
        if not job:
            continue
        if session_id and job.get("session_id") != session_id:
            continue
        out.append(job)
    out.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
    return out[:limit] if limit else out
