"""spark 插件入口：把 cortexia_spark（火花 · 创新能力）接进对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
"""

from __future__ import annotations


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _root(ctx):
    vault = getattr(ctx, "vault_dir", None)
    return vault if vault else None


def execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}
    try:
        import cortexia_spark as spark
    except Exception as exc:  # noqa: BLE001
        return _fail(f"火花引擎不可用: {exc}")

    root = _root(ctx)
    if tool_name == "spark_list":
        try:
            limit = int(args.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        ideas = spark.list_ideas(root=root, limit=max(1, min(limit, 50)))
        return _ok(count=len(ideas), ideas=[
            {"id": i.get("id"), "title": i.get("title"), "direction": i.get("direction_name") or i.get("direction"),
             "composite": i.get("composite"), "one_liner": i.get("one_liner"), "created_at": i.get("created_at")}
            for i in ideas
        ])

    if tool_name == "spark_ideas":
        direction = str(args.get("direction") or "").strip()
        try:
            rounds = int(args.get("rounds") or 0) or None
        except (TypeError, ValueError):
            rounds = None
        aim = str(args.get("aim") or "").strip()
        try:
            res = spark.run_round(root=root, direction_key=direction, rounds=rounds,
                                  aim=aim, spin=not direction)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"火花生成失败: {exc}")
        idea = res["idea"]
        rounds_hist = []
        for h in res.get("rounds") or []:
            rounds_hist.append({
                "round": h["round"], "best": h["best"], "best_score": h["best_score"],
                "titles": [{"title": c["title"], "composite": c["_composite"],
                            "scores": c["scores"]} for c in h["candidates"][:4]],
            })
        return _ok(idea=idea, direction=res["direction"], converged=res.get("converged"),
                   rounds=rounds_hist)

    if tool_name == "spark_save":
        ref = args.get("ref")
        note = str(args.get("note") or "").strip()
        try:
            res = spark.save_to_zone(ref, root=root, note=note, origin="chat")
        except Exception as exc:  # noqa: BLE001
            return _fail(f"收藏失败: {exc}")
        if not res.get("ok"):
            return _fail(res.get("error") or "收藏失败")
        item = res.get("item") or {}
        return _ok(already=bool(res.get("already")), save_id=item.get("save_id"),
                   idea_id=item.get("idea_id"), title=item.get("title"),
                   note=item.get("note"))

    if tool_name == "spark_saved":
        try:
            limit = int(args.get("limit") or 30)
        except (TypeError, ValueError):
            limit = 30
        items = spark.list_saved(root=root, limit=max(1, min(limit, 100)))
        return _ok(count=len(items), items=[
            {"save_id": it.get("save_id"), "idea_id": it.get("idea_id"),
             "title": it.get("title"), "one_liner": it.get("one_liner"),
             "direction": it.get("direction_name") or it.get("direction"),
             "composite": it.get("composite"), "note": it.get("note"),
             "saved_at": it.get("saved_at")}
            for it in items
        ])

    if tool_name == "spark_unsave":
        ref = str(args.get("ref") or "").strip()
        if not ref:
            return _fail("需要提供 ref（save_id 或 idea_id）")
        try:
            res = spark.remove_from_zone(ref, root=root)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"移除失败: {exc}")
        if not res.get("ok"):
            return _fail(res.get("error") or "移除失败")
        return _ok(removed=res.get("removed"))

    return _fail(f"未知工具: {tool_name}")
