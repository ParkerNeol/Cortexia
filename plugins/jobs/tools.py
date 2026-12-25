"""jobs 插件：job_status / job_wait / job_cancel，直连 cortexia_jobs。"""

from __future__ import annotations

import time


def _root(ctx):
    return getattr(ctx, "vault_dir", None)


def _meta(status: str, summary: str, *, job_id: str = "", evidence=None, data=None,
          error=None, next_actions=None, warnings=None) -> dict:
    import cortexia_tool_runtime as runtime
    out = dict(data or {})
    out["ok"] = status in ("success", "running")
    if job_id:
        out["job_id"] = job_id
    meta = runtime.make_meta(status=status, summary=summary, evidence=evidence,
                             error=error, next_actions=next_actions, warnings=warnings,
                             spec_version=2)
    if job_id:
        meta["job_id"] = job_id
    if status not in ("success", "running"):
        code = error.get("code") if isinstance(error, dict) else None
        if code:
            out["error_code"] = code
        if isinstance(error, dict) and error.get("reason"):
            out["error"] = str(error.get("reason"))
    out["_meta"] = meta
    return out


def _error(code: str, message: str) -> dict:
    import cortexia_tool_runtime as runtime
    info = runtime.error_info(code)
    return {"category": info["category"], "retryable": info["retryable"],
            "reason": str(message)[:500], "code": code}


def _job_data(job: dict) -> dict:
    return {
        "job_id": job.get("id"),
        "job": job,
        "job_status": job.get("status"),
        "progress": job.get("progress"),
        "result": job.get("result"),
        "error": job.get("error") or "",
    }


def _terminal_envelope(job: dict) -> dict:
    jid = str(job.get("id") or "")
    st = str(job.get("status") or "")
    data = _job_data(job)
    error_text = str(job.get("error") or "")
    if st == "completed":
        result = job.get("result")
        if isinstance(result, dict):
            rmeta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
            rstatus = str(rmeta.get("status") or "")
            if rstatus in ("partial", "failed", "aborted", "timeout", "budget_exceeded") or result.get("ok") is False:
                status = rstatus if rstatus in ("partial", "failed", "aborted", "timeout", "budget_exceeded") else "failed"
                code = str(result.get("error_code") or "PARTIAL")
                msg = str(result.get("error") or job.get("result_summary") or f"job {status}")
                out = _meta(status, f"job {jid} {status}：{msg}"[:300], job_id=jid,
                            evidence=rmeta.get("evidence") if isinstance(rmeta.get("evidence"), list) else None,
                            data=data, error=_error(code, msg))
                if status in ("aborted", "timeout") and not out.get("ok"):
                    pass
                return out
        summary = f"job {jid} 完成" + (f"：{job.get('result_summary')}" if job.get("result_summary") else "")
        return _meta("success", summary[:300], job_id=jid, data=data,
                     next_actions=["若任务是外部 agent：用 ext_accept 验收结果"])
    if st == "cancelled":
        out = _meta("aborted", f"job {jid} 已取消", job_id=jid, data=data,
                    error=_error("ABORTED", error_text or "job 已取消"))
        out["aborted"] = True
        return out
    if st == "timeout":
        return _meta("timeout", f"job {jid} 超时", job_id=jid, data=data,
                     error=_error("TIMEOUT", error_text or "job 超时"))
    code = str(job.get("error_code") or "INTERNAL")
    return _meta("failed", f"job {jid} 失败：{error_text or st}"[:300], job_id=jid,
                 data=data, error=_error(code, error_text or f"job {st}"),
                 next_actions=["查看 error 和 result 后决定是否重试或重新派发"])


def _is_terminal(job: dict) -> bool:
    import cortexia_jobs as jobs
    return str(job.get("status") or "") in jobs.TERMINAL_STATUSES


def _cmd_job_status(args: dict, ctx) -> dict:
    import cortexia_jobs as jobs
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return _meta("failed", "缺少 job_id", error=_error("INVALID_ARG", "缺少 job_id"))
    job = jobs.get(job_id, _root(ctx))
    if job is None:
        return _meta("failed", f"未找到 job: {job_id}", job_id=job_id,
                     error=_error("NOT_FOUND", f"未找到 job: {job_id}"))
    st = str(job.get("status") or "")
    data = _job_data(job)
    summary = f"job {job_id} 状态：{st}"
    prog = job.get("progress") or {}
    if prog.get("message"):
        summary += f"（{prog.get('message')}）"
    return _meta("success", summary[:300], job_id=job_id, data=data)


def _cmd_job_wait(args: dict, ctx) -> dict:
    import cortexia_jobs as jobs
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return _meta("failed", "缺少 job_id", error=_error("INVALID_ARG", "缺少 job_id"))
    try:
        timeout_s = float(args.get("timeout_s") if args.get("timeout_s") is not None else 60)
    except (TypeError, ValueError):
        timeout_s = 60.0
    timeout_s = max(1.0, min(timeout_s, 300.0))
    started = time.monotonic()
    deadline = started + timeout_s
    last_prog = 0.0
    while True:
        job = jobs.get(job_id, _root(ctx))
        if job is None:
            return _meta("failed", f"未找到 job: {job_id}", job_id=job_id,
                         error=_error("NOT_FOUND", f"未找到 job: {job_id}"))
        if _is_terminal(job):
            return _terminal_envelope(job)
        check = getattr(ctx, "check_abort", None)
        if callable(check):
            check()
        now = time.monotonic()
        if now - last_prog >= 2.0:
            last_prog = now
            pfn = getattr(ctx, "progress", None)
            if callable(pfn):
                prog = job.get("progress") or {}
                try:
                    pfn("wait", f"等待 job {job_id}（{job.get('status')}）"
                        + (f"：{prog.get('message')}" if prog.get("message") else ""),
                        force=False, elapsed_s=round(now - started, 1),
                        job_id=job_id, job_status=job.get("status"))
                except Exception:  # noqa: BLE001
                    pass
        if now >= deadline:
            data = _job_data(job)
            prog = job.get("progress") or {}
            summary = f"job {job_id} 仍在运行（已等 {timeout_s:.0f}s）"
            if prog.get("message"):
                summary += f"：{prog.get('message')}"
            return _meta("running", summary[:300], job_id=job_id, data=data,
                         next_actions=[f"继续 job_wait(job_id={job_id}, timeout_s=...) 或 job_status(job_id={job_id})"])
        time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))


def _cmd_job_cancel(args: dict, ctx) -> dict:
    import cortexia_jobs as jobs
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        return _meta("failed", "缺少 job_id", error=_error("INVALID_ARG", "缺少 job_id"))
    res = jobs.cancel(job_id, _root(ctx))
    if not res.get("ok"):
        code = str(res.get("error_code") or "PRECONDITION_FAILED")
        msg = str(res.get("error") or "取消失败")
        data = {"job": res.get("job")} if res.get("job") else {}
        return _meta("failed", msg[:300], job_id=job_id, data=data,
                     error=_error(code, msg))
    job = res.get("job") or jobs.get(job_id, _root(ctx)) or {}
    status = str(res.get("status") or "cancelled")
    data = _job_data(job) if isinstance(job, dict) and job else {"job_status": status}
    return _meta("success", f"job {job_id} 取消请求已受理（{status}）", job_id=job_id,
                 data=data,
                 evidence=[{"kind": "self", "source": "job_cancel", "ok": True,
                            "summary": f"status={status}", "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}])


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args if isinstance(args, dict) else {}
    try:
        if tool_name == "job_status":
            return _cmd_job_status(args, ctx)
        if tool_name == "job_wait":
            return _cmd_job_wait(args, ctx)
        if tool_name == "job_cancel":
            return _cmd_job_cancel(args, ctx)
        return _meta("failed", f"jobs 不认识工具: {tool_name}",
                     error=_error("NOT_FOUND", f"未知工具 {tool_name}"))
    except Exception as exc:  # noqa: BLE001
        import cortexia_abort
        import cortexia_tool_runtime as runtime
        if isinstance(exc, (cortexia_abort.Aborted, runtime.ToolTimeout,
                            runtime.ToolBudgetExceeded, runtime.ResourceBusy)):
            raise
        return _meta("failed", f"jobs 执行失败: {exc}",
                     error=_error("INTERNAL", f"{type(exc).__name__}: {exc}"))
