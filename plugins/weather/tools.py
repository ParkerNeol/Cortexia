"""weather 插件入口：把 cortexia_weather 的预报接进对话工具。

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
    if tool_name != "weather_query":
        return _fail(f"未知工具: {tool_name}")

    args = args or {}
    place = str(args.get("place") or "").strip()
    city = str(args.get("city") or "").strip()
    if not place and not city:
        return _fail("缺少 place（地点）")
    try:
        days = int(args.get("days") or 3)
    except (TypeError, ValueError):
        days = 3
    days = max(1, min(days, 4))

    try:
        import cortexia_weather as weather
    except Exception as exc:  # noqa: BLE001
        return _fail(f"天气模块不可用: {exc}")

    root = _root(ctx)
    try:
        geo = weather.geocode(place, city, root=root)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"定位失败: {exc}")
    if not geo or not geo.get("adcode"):
        return _fail(f"找不到地点: {place or city}")

    try:
        data = weather.forecast(geo["adcode"], root=root)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"取天气失败: {exc}")
    if not data:
        return _fail("天气服务没有返回数据")

    casts = []
    for cast in (data.get("casts") or [])[:days]:
        casts.append({
            "date": cast.get("date"),
            "weather": cast.get("dayweather") or cast.get("nightweather") or "",
            "high": cast.get("daytemp"),
            "low": cast.get("nighttemp"),
            "wind": cast.get("daywind") or "",
            "power": cast.get("daypower") or "",
        })
    return _ok(
        place=geo.get("city") or place or city,
        region=geo.get("formatted") or "",
        days=len(casts),
        casts=casts,
    )
