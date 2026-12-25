"""tool-undo 插件：通用撤销 tool_undo(run_id | token)。

按工具账本里的 undo_token / restore_tool 分发到实际恢复工具：
  - PCB 快照 → pcb_rollback(session_id, to=token)
  - token 直接给 last / baseline 时交给 pcb_rollback
"""

from __future__ import annotations

import json
import time
from pathlib import Path


def _root(ctx) -> Path:
    return Path(getattr(ctx, "vault_dir", None) or ".")


def _ledger_entries(root: Path, limit: int = 5000) -> list[dict]:
    path = root / ".cortexia" / "tool_runs.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in reversed(lines[-limit:]):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _find_entry(root: Path, run_id: str, token: str) -> dict | None:
    rows = _ledger_entries(root)
    if run_id:
        for row in rows:
            if str(row.get("run_id") or "") == run_id:
                return row
        if token:
            for row in rows:
                if str(row.get("undo_token") or "") == token:
                    return row
        return None
    if token:
        for row in rows:
            if str(row.get("undo_token") or "") == token:
                return row
    return None


def _resolve_restore_tool(entry: dict, token: str) -> str:
    tool = str(entry.get("restore_tool") or "").strip()
    if tool:
        return tool
    undo = entry.get("undo") if isinstance(entry.get("undo"), dict) else {}
    tool = str(undo.get("restore_tool") or "").strip()
    if tool:
        return tool
    resource = str(entry.get("resource") or "")
    entry_tool = str(entry.get("tool") or "")
    if resource.startswith("pcb:") or entry_tool.startswith("pcb_") or token in ("last", "baseline"):
        return "pcb_rollback"
    return ""


def _pick_session(ctx, root: Path, args: dict) -> tuple[str, str]:
    sid = str(args.get("session_id") or "").strip()
    if sid:
        return sid, ""
    from cortexia_plugins import execute_plugin_tool
    res = execute_plugin_tool("eda_sessions", {}, ctx)
    sessions = res.get("sessions") if isinstance(res, dict) else None
    if not isinstance(sessions, list) or not sessions:
        return "", "没有打开的编辑器会话，先调 eda_open 或手动打开 EDA 工程再撤销"
    alive = [s for s in sessions if isinstance(s, dict) and s.get("status") == "alive"]
    pool = alive or [s for s in sessions if isinstance(s, dict)]
    visible = [s for s in pool if not s.get("headless")]
    if len(visible) == 1:
        return str(visible[0].get("sessionId") or ""), ""
    if len(pool) == 1:
        return str(pool[0].get("sessionId") or ""), ""
    if visible:
        return str(visible[0].get("sessionId") or ""), ""
    return str(pool[0].get("sessionId") or ""), ""


def execute(tool_name: str, args: dict, ctx) -> dict:
    import cortexia_tool_runtime as runtime
    if tool_name != "tool_undo":
        return runtime.fail_result("NOT_FOUND", f"tool-undo 不认识工具: {tool_name}")
    args = args if isinstance(args, dict) else {}
    run_id = str(args.get("run_id") or "").strip()
    token = str(args.get("token") or "").strip()
    if not run_id and not token:
        return runtime.fail_result("INVALID_ARG", "缺少 run_id 或 token",
                                   hint="从工具结果的 _meta.run_id 或 _meta.undo.token 取")
    root = _root(ctx)

    # token=last/baseline 可直接交给 pcb_rollback
    if not run_id and token in ("last", "baseline"):
        entry = {"tool": "pcb_rollback", "undo_token": token,
                 "resource": "pcb:", "restore_tool": "pcb_rollback"}
        restore_tool = "pcb_rollback"
        restore_token = token
    else:
        entry = _find_entry(root, run_id, token)
        if entry is None:
            return runtime.fail_result(
                "NOT_FOUND",
                f"账本里找不到对应的撤销记录（run_id={run_id or '-'}, token={token or '-'}）",
                hint="确认工具调用带 session_id 并已写入 .cortexia/tool_runs.jsonl")
        restore_tool = _resolve_restore_tool(entry, token)
        if not restore_tool:
            return runtime.fail_result(
                "PRECONDITION_FAILED",
                f"这次调用（{entry.get('tool')}）没有可用的撤销方式",
                hint="只有支持快照留底的工具能撤销")
        restore_token = token or str(entry.get("undo_token") or "")
        if not restore_token:
            return runtime.fail_result("PRECONDITION_FAILED",
                                       f"这次调用（{entry.get('tool')}）没有 undo_token")

    if restore_tool == "pcb_rollback":
        if args.get("dry_run"):
            return runtime.ok_result(
                {"run_id": run_id, "token": restore_token, "restore_tool": restore_tool,
                 "would_call": {"tool": "pcb_rollback",
                                "args": {"session_id": args.get("session_id") or "<auto>",
                                         "to": restore_token}}},
                summary=f"将调用 pcb_rollback(to={restore_token}) 恢复快照")
        sid, err = _pick_session(ctx, root, args)
        if err:
            return runtime.fail_result("NOT_READY", err,
                                       hint="打开 EDA 工程或传 session_id 后重试")
        params = {"session_id": sid, "to": restore_token}
        from cortexia_plugins import execute_plugin_tool
        res = execute_plugin_tool("pcb_rollback", params, ctx)
        if not isinstance(res, dict):
            return runtime.fail_result("EXTERNAL_ERROR", "pcb_rollback 返回格式异常")
        rmeta = res.get("_meta") if isinstance(res.get("_meta"), dict) else {}
        rstatus = str(rmeta.get("status") or "")
        ok = res.get("ok") is True and rstatus in ("", "success")
        data = {"run_id": run_id or str(entry.get("run_id") or ""),
                "token": restore_token, "restore_tool": restore_tool,
                "session_id": sid, "result": res}
        if ok:
            evidence = list(rmeta.get("evidence") or [])
            evidence.append({"kind": "self", "source": "tool_undo", "ok": True,
                             "summary": f"pcb_rollback 已恢复到 {restore_token}",
                             "data": {"token": restore_token}, "ts": runtime.iso_now()})
            return runtime.ok_result(
                data, summary=f"已通过 pcb_rollback 恢复到快照 {restore_token}",
                evidence=evidence, warnings=rmeta.get("warnings") or [])
        code = str(res.get("error_code") or "INTERNAL")
        msg = str(res.get("error") or f"pcb_rollback 失败（{code}）")
        return runtime.fail_result(
            code, f"撤销失败：{msg}", data=data,
            status="partial" if rstatus == "partial" else "failed",
            evidence=rmeta.get("evidence") or [])

    return runtime.fail_result(
        "PRECONDITION_FAILED",
        f"暂不支持自动分发 restore_tool={restore_tool}",
        hint="PCB 快照目前走 pcb_rollback；其它恢复工具后续接入")
