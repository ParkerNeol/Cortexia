"""task-runtime 插件：把长程任务运行时暴露成对话工具。

权限由框架层按 manifest 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path


def _root(ctx):
    root = getattr(ctx, "vault_dir", None)
    if root is None:
        from cortexia_workspace import VAULT_DIR
        root = VAULT_DIR
    return Path(root)


def _session(ctx) -> str:
    return str(getattr(ctx, "session_id", "") or "")


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str, code: str = "") -> dict:
    out = {"ok": False, "error": message}
    if code:
        out["error_code"] = code
    return out


def _import_runtime():
    import cortexia_task_runtime as tr
    return tr


def _resolve(task_id: str, ctx):
    tr = _import_runtime()
    tid = str(task_id or "").strip()
    if tid:
        return tr.get_task(tid, root=_root(ctx))
    task = tr.active_task(session_id=_session(ctx), root=_root(ctx))
    if task is None:
        raise tr.TaskError("没有活动任务；先 task_create，或传 task_id", "NOT_FOUND")
    return task


def _locked(ctx, fn):
    """所有任务写操作串行化；资源锁拿不到时返回 BUSY 而不是抛穿框架。"""
    cm = nullcontext()
    lock = getattr(ctx, "lock", None)
    if callable(lock):
        try:
            cm = lock("tasks:store", mode="exclusive", timeout_s=5.0)
        except Exception as exc:  # ResourceBusy 或测试桩
            name = type(exc).__name__
            if name == "ResourceBusy" or "busy" in str(exc).lower():
                return _fail(str(exc) or "任务存储忙", "BUSY")
            cm = nullcontext()
    try:
        with cm:
            return fn()
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if name == "TaskError":
            return _fail(str(exc), getattr(exc, "code", "INVALID_ARG"))
        if name == "ResourceBusy":
            return _fail(str(exc), "BUSY")
        return _fail(f"{name}: {exc}", "INTERNAL")


def _payload(task: dict, **extra) -> dict:
    tr = _import_runtime()
    task = tr.public_task(task)
    return _ok(
        task=task,
        brief=tr.render_brief(task),
        gate=tr.completion_report(task, run_commands=False),
        **extra,
    )


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    tr = _import_runtime()

    if tool_name == "task_create":
        def run():
            task = tr.create_task(
                goal=str(args.get("goal") or ""),
                title=str(args.get("title") or ""),
                constraints=args.get("constraints"),
                acceptance=args.get("acceptance"),
                milestones=args.get("milestones"),
                budget=args.get("budget"),
                session_id=_session(ctx),
                chat_task_id=str(getattr(ctx, "task_id", "") or ""),
                root=_root(ctx),
                task_id=str(args.get("task_id") or ""),
            )
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_plan":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.plan_task(
                task["id"],
                milestones=args.get("milestones"),
                acceptance=args.get("acceptance"),
                constraints=args.get("constraints"),
                goal=str(args.get("goal") or ""),
                title=str(args.get("title") or ""),
                budget=args.get("budget"),
                root=_root(ctx),
            )
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_status":
        tid = str(args.get("task_id") or "").strip()
        try:
            if tid:
                task = tr.get_task(tid, root=_root(ctx))
            else:
                task = tr.active_task(session_id=_session(ctx), root=_root(ctx))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc), getattr(exc, "code", "INTERNAL"))
        if task is None:
            return _ok(task=None, brief="", gate={}, message="当前会话没有活动任务")
        return _payload(task)

    if tool_name == "task_list":
        try:
            items = tr.list_tasks(
                root=_root(ctx),
                status=str(args.get("status") or ""),
                session_id=str(args.get("session_id") or ""),
                limit=int(args.get("limit") or 50),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc), "INTERNAL")
        return _ok(count=len(items), tasks=[tr.public_task(t) for t in items])

    if tool_name == "task_checkpoint":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.checkpoint_task(
                task["id"],
                summary=str(args.get("summary") or ""),
                next_actions=args.get("next_actions"),
                status=str(args.get("status") or ""),
                artifacts=args.get("artifacts"),
                decisions=args.get("decisions"),
                milestone_id=str(args.get("milestone_id") or ""),
                milestone_status=str(args.get("milestone_status") or ""),
                root=_root(ctx),
            )
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_resume":
        try:
            task = _resolve(args.get("task_id"), ctx)
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc), getattr(exc, "code", "NOT_FOUND"))
        return _payload(task, resumed=True)

    if tool_name == "task_note":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.add_note(task["id"], str(args.get("kind") or "fact"),
                               str(args.get("text") or ""), root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_evidence":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            aid = str(args.get("acceptance_id") or "").strip()
            passed = bool(args.get("passed"))
            detail = str(args.get("detail") or "")
            evidence = args.get("evidence") if isinstance(args.get("evidence"), dict) else {}
            found = None
            for owner, item, _owner_id in tr._walk_acceptance(task):
                if str(item.get("id")) == aid:
                    item["passed"] = passed
                    item["last_checked"] = tr._now_iso()
                    item["detail"] = detail
                    item["last_evidence"] = evidence
                    found = item
                    break
            if found is None:
                return _fail(f"验收项不存在: {aid}", "NOT_FOUND")
            task = tr.save_task(task, root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_milestone":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.update_milestone(
                task["id"], str(args.get("milestone_id") or ""),
                str(args.get("status") or ""), note=str(args.get("note") or ""),
                evidence=args.get("evidence"), root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_report":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.add_report(
                task["id"], str(args.get("text") or ""),
                title=str(args.get("title") or ""), root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_verify":
        try:
            task = _resolve(args.get("task_id"), ctx)
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc), getattr(exc, "code", "NOT_FOUND"))
        report = tr.verify_task(task["id"],
                                run_commands=bool(args.get("run_commands", True)),
                                root=_root(ctx))
        fresh = tr.get_task(task["id"], root=_root(ctx))
        return _payload(fresh, report=report,
                        **({"error_code": "VERIFY_FAILED"} if not report.get("ok") else {}))

    if tool_name == "task_complete":
        try:
            task = _resolve(args.get("task_id"), ctx)
            result = tr.complete_task(task["id"],
                                      run_commands=bool(args.get("run_commands", True)),
                                      root=_root(ctx))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc), getattr(exc, "code", "INTERNAL"))
        if result.get("ok"):
            return _payload(result["task"], completed=True, report=result.get("report"))
        return {
            "ok": False,
            "error": result.get("error") or "验收未通过",
            "error_code": result.get("error_code") or "VERIFY_FAILED",
            "task": result.get("task"),
            "report": result.get("report"),
            "remaining": result.get("remaining") or [],
            "brief": tr.render_brief(result.get("task") or {}),
        }

    if tool_name == "task_block":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.block_task(task["id"], str(args.get("reason") or ""),
                                 needs=str(args.get("needs") or ""), root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    if tool_name == "task_cancel":
        def run():
            task = _resolve(args.get("task_id"), ctx)
            task = tr.cancel_task(task["id"], str(args.get("reason") or ""), root=_root(ctx))
            return _payload(task)
        return _locked(ctx, run)

    return _fail(f"task-runtime 插件不认识工具: {tool_name}", "NOT_FOUND")
