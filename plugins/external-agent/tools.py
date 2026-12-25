"""external-agent 插件：把外部 CLI agent 调度暴露成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations


def _root(ctx):
    return getattr(ctx, "vault_dir", None)


def execute(tool_name: str, args: dict, ctx) -> dict:
    try:
        import cortexia_external_agent as ext
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"外部 agent 模块不可用: {exc}"}

    args = args or {}
    root = _root(ctx)

    if tool_name == "ext_platforms":
        return {"ok": True, "platforms": ext.list_platforms()}

    if tool_name == "ext_dispatch":
        task = str(args.get("task") or "").strip()
        if not task:
            return {"ok": False, "error": "缺少 task（任务描述）"}
        result = ext.dispatch(
            task,
            platform=str(args.get("platform") or "codebuddy"),
            cwd=args.get("cwd"),
            context=str(args.get("context") or ""),
            timeout_seconds=args.get("timeout_seconds"),
            model=args.get("model"),
            max_turns=args.get("max_turns"),
            root=root,
            session_id=str(getattr(ctx, "session_id", "") or ""),
        )
        if isinstance(result, dict) and result.get("ok") and result.get("run_id"):
            run_id = str(result["run_id"])
            try:
                import cortexia_jobs as jobs
                job = jobs.register_external(
                    run_id, root,
                    session_id=str(getattr(ctx, "session_id", "") or ""),
                    task_id=str(getattr(ctx, "task_id", "") or ""),
                    tool="ext_dispatch")
                result["job_id"] = run_id
                result["job_status"] = (job or {}).get("status", "running")
            except Exception:  # noqa: BLE001 - job 登记失败不影响派发
                result.setdefault("job_id", run_id)
        return result

    if tool_name == "ext_status":
        run_id = str(args.get("run_id") or "").strip() or None
        data = ext.status(run_id, root=root)
        if run_id and isinstance(data, dict) and data.get("ok"):
            run = data["run"]
            return {
                "ok": True,
                "job_id": run.get("id"),
                "run": {
                    "id": run.get("id"),
                    "platform": run.get("platform"),
                    "task": run.get("task"),
                    "status": run.get("status"),
                    "result": str(run.get("result") or "")[:4000],
                    "error": run.get("error", ""),
                    "steps": run.get("steps", [])[-30:],
                    "acceptance": run.get("acceptance", {}),
                    "write_back": run.get("write_back", {}),
                },
            }
        return data if isinstance(data, dict) else {"ok": False, "error": "读取失败"}

    if tool_name == "ext_accept":
        run_id = str(args.get("run_id") or "").strip()
        if not run_id:
            return {"ok": False, "error": "缺少 run_id"}
        mode = str(args.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "objective", "llm", "manual"):
            mode = "auto"
        expect = args.get("expect_files")
        expect_files = [str(x) for x in expect] if isinstance(expect, list) else None
        kw = args.get("keywords")
        keywords = [str(x) for x in kw] if isinstance(kw, list) else None
        return ext.accept(
            run_id,
            mode=mode,
            expect_files=expect_files,
            write_back=bool(args.get("write_back", True)),
            keywords=keywords,
            root=root,
        )

    if tool_name == "ext_cancel":
        run_id = str(args.get("run_id") or "").strip()
        if not run_id:
            return {"ok": False, "error": "缺少 run_id"}
        try:
            import cortexia_jobs as jobs
            res = jobs.cancel(run_id, root)
        except Exception:  # noqa: BLE001 - job 层异常退回直接取消
            res = None
        if not isinstance(res, dict):
            res = ext.cancel(run_id, root=root)
        if isinstance(res, dict):
            res.setdefault("run_id", run_id)
            res.setdefault("job_id", run_id)
        return res

    return {"ok": False, "error": f"external-agent 不认识工具: {tool_name}"}
