"""trigger 插件入口：把条件触发器暴露成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations


def _root(ctx):
    return getattr(ctx, "vault_dir", None)


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def execute(tool_name: str, args: dict, ctx) -> dict:
    try:
        import cortexia_triggers as trig
    except Exception as exc:  # noqa: BLE001
        return _fail(f"触发器模块不可用: {exc}")

    args = args or {}
    root = _root(ctx)

    if tool_name == "trigger_add":
        name = str(args.get("name") or "").strip()
        code = str(args.get("code") or "")
        message = str(args.get("message") or "").strip()
        if not name:
            return _fail("缺少 name（触发器名称）")
        if not code.strip():
            return _fail("缺少 code（脚本全文）")
        ok, reason = trig.validate_script(code)
        if not ok:
            return _fail(f"脚本未通过校验：{reason}")
        try:
            trigger = trig.add_trigger(
                name, code, message,
                fire_once=bool(args.get("fire_once", True)),
                interval_seconds=int(args.get("interval_seconds") or 300),
                cooldown_seconds=int(args.get("cooldown_seconds") or 0),
                status="pending",
                root=root,
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(f"创建触发器失败: {exc}")
        return _ok(
            id=trigger["id"],
            status=trigger["status"],
            message="已创建，待用户批准后启用（调用 trigger_approve 或回复「批准」）",
        )

    if tool_name == "trigger_list":
        try:
            triggers = trig.list_triggers(root=root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"读取触发器失败: {exc}")
        return _ok(triggers=[{
            "id": t.get("id"),
            "name": t.get("name"),
            "status": t.get("status"),
            "fire_once": t.get("fire_once"),
            "interval_seconds": t.get("interval_seconds"),
            "message": t.get("message"),
            "code": t.get("code"),
            "last_result": t.get("last_result"),
            "last_error": t.get("last_error"),
        } for t in triggers])

    if tool_name == "trigger_approve":
        trigger_id = str(args.get("id") or "").strip()
        if not trigger_id:
            return _fail("缺少 id")
        if not trig.approve_trigger(trigger_id, root=root):
            return _fail("未找到该触发器")
        return _ok(id=trigger_id, status="active")

    if tool_name == "trigger_cancel":
        trigger_id = str(args.get("id") or "").strip()
        if not trigger_id:
            return _fail("缺少 id")
        if not trig.cancel_trigger(trigger_id, root=root):
            return _fail("未找到该触发器")
        return _ok(id=trigger_id, status="cancelled")

    if tool_name == "trigger_run_now":
        trigger_id = str(args.get("id") or "").strip()
        if not trigger_id:
            return _fail("缺少 id")
        trigger = trig.get_trigger(trigger_id, root=root)
        if not trigger:
            return _fail("未找到该触发器")
        try:
            result = trig.run_script(trigger, root=root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"执行失败: {exc}")
        return _ok(id=trigger_id, result=result)

    return _fail(f"未知工具: {tool_name}")
