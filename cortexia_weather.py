#!/usr/bin/env python3
"""cortexia_weather — 行程天气预警。

对未来几天有地点/城市的日程查预报，用阈值规则推导雨雪、大风、降温、高温、沙尘雾霾。

供应商（.cortexia/proactive.json 的 weather.provider）：
- open-meteo（默认）：免密钥，Open-Meteo 地理编码 + 预报，稳定覆盖中国城市
- amap：高德地理编码 + 4 天预报，需要 config.amap.webservice_key 有效

缓存：
- geo_cache.json：地点 → 城市/坐标，30 天
- weather_cache.json：城市 → 预报，3 小时
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox
import cortexia_schedule as schedule

VAULT_DIR = outbox.VAULT_DIR
AMAP_GEO = "https://restapi.amap.com/v3/geocode/geo"
AMAP_WEATHER = "https://restapi.amap.com/v3/weather/weatherInfo"
OPEN_METEO_GEO = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FORECAST = "https://api.open-meteo.com/v1/forecast"

GEO_TTL_DAYS = 30
PRECIP_WORDS = ("雨", "雪", "雷", "冰雹", "冻雨")
LOW_VIS_WORDS = ("沙尘", "扬沙", "浮尘", "雾", "霾")

_WMO_TEXT = {
    0: "晴", 1: "多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "冻雨", 57: "冻雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "强阵雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹",
}


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

def read_amap_key(root: str | Path | None = None) -> str:
    key = os.environ.get("AMAP_WEBSERVICE_KEY", "").strip()
    if key:
        return key
    path = Path(root or VAULT_DIR) / ".cortexia" / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        return str((cfg.get("amap") or {}).get("webservice_key") or "").strip()
    except (OSError, ValueError):
        return ""


def _http_json(url: str, params: dict) -> dict:
    import requests

    response = requests.get(url, params=params, timeout=20,
                            headers={"User-Agent": "Cortexia/1.0"})
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError(f"接口返回非 JSON：{response.text[:200]}")
    if not isinstance(data, dict):
        raise RuntimeError("接口返回格式异常")
    return data


def _load_cache(name: str, root: str | Path | None) -> dict:
    path = outbox.proactive_dir(root) / f"{name}.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(name: str, data: dict, root: str | Path | None) -> None:
    outbox.atomic_write_json(outbox.proactive_dir(root) / f"{name}.json", data)


def _first_str(value) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def _to_int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _fresh(entry: dict, now: datetime, hours: float = 0, days: float = 0) -> bool:
    at = outbox.parse_iso(entry.get("at", ""))
    if not at:
        return False
    return now - at < timedelta(hours=hours, days=days)


def _provider(cfg: dict) -> str:
    return str((cfg.get("weather") or {}).get("provider")
               or "open-meteo").strip().lower()


def _adcode_matches(adcode: str, provider: str) -> bool:
    if not adcode:
        return False
    if provider == "amap":
        return not adcode.startswith("om:")
    return adcode.startswith("om:")


# ---------------------------------------------------------------------------
# 高德（可选）
# ---------------------------------------------------------------------------

def _amap_geocode(place: str, city: str, fetch) -> dict | None:
    params = {"address": place or city, "key": read_amap_key()}
    if city:
        params["city"] = city
    data = (fetch or _http_json)(AMAP_GEO, params)
    if str(data.get("status")) != "1":
        raise RuntimeError(f"高德接口拒绝：{data.get('info')}（{data.get('infocode')}）")
    geocodes = data.get("geocodes") or []
    if not geocodes:
        return None
    item = geocodes[0]
    location = _first_str(item.get("location"))
    lat = lon = None
    if "," in location:
        try:
            lon, lat = (float(x) for x in location.split(",")[:2])
        except ValueError:
            lat = lon = None
    return {
        "city": _first_str(item.get("city")) or _first_str(item.get("province")),
        "adcode": _first_str(item.get("adcode")),
        "formatted": _first_str(item.get("formatted_address")),
        "lat": lat,
        "lon": lon,
    }


def _amap_forecast(adcode: str, fetch) -> dict | None:
    data = (fetch or _http_json)(AMAP_WEATHER, {
        "city": adcode, "extensions": "all", "key": read_amap_key(),
    })
    if str(data.get("status")) != "1":
        raise RuntimeError(f"高德接口拒绝：{data.get('info')}（{data.get('infocode')}）")
    forecasts = data.get("forecasts") or []
    if not forecasts:
        return None
    first = forecasts[0]
    casts = []
    for cast in (first.get("casts") or []):
        casts.append({
            "date": str(cast.get("date") or ""),
            "week": str(cast.get("week") or ""),
            "dayweather": str(cast.get("dayweather") or ""),
            "nightweather": str(cast.get("nightweather") or ""),
            "daytemp": _to_int(cast.get("daytemp")),
            "nighttemp": _to_int(cast.get("nighttemp")),
            "daywind": str(cast.get("daywind") or ""),
            "daypower": str(cast.get("daypower") or ""),
            "nightwind": str(cast.get("nightwind") or ""),
            "nightpower": str(cast.get("nightpower") or ""),
        })
    return {
        "city": _first_str(first.get("city")),
        "adcode": _first_str(first.get("adcode")) or adcode,
        "reporttime": str(first.get("reporttime") or ""),
        "casts": casts,
    }


# ---------------------------------------------------------------------------
# Open-Meteo（默认，免密钥）
# ---------------------------------------------------------------------------

def _open_meteo_geocode(place: str, city: str, fetch) -> dict | None:
    fetch = fetch or _http_json
    query = place or city
    data = fetch(OPEN_METEO_GEO, {
        "name": query, "count": 1, "language": "zh", "format": "json",
    })
    results = data.get("results") or []
    if not results and city and city != query:
        data = fetch(OPEN_METEO_GEO, {
            "name": city, "count": 1, "language": "zh", "format": "json",
        })
        results = data.get("results") or []
    if not results:
        return None
    item = results[0]
    try:
        lat = float(item.get("latitude"))
        lon = float(item.get("longitude"))
    except (TypeError, ValueError):
        return None
    name = str(item.get("name") or city or place)
    return {
        "city": name,
        "adcode": f"om:{lat:.4f},{lon:.4f}",
        "formatted": " ".join(
            str(x) for x in (item.get("admin1"), item.get("admin2"))
            if x
        ),
        "lat": lat,
        "lon": lon,
    }


def _beaufort(kmh: float) -> int:
    for limit, level in ((1, 0), (6, 1), (12, 2), (20, 3), (29, 4), (39, 5),
                         (50, 6), (62, 7), (75, 8), (89, 9), (103, 10),
                         (118, 11)):
        if kmh < limit:
            return level
    return 12


def _wmo_text(code) -> str:
    try:
        return _WMO_TEXT.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def _open_meteo_forecast(adcode: str, fetch) -> dict | None:
    try:
        _, rest = adcode.split(":", 1)
        lat, lon = (float(x) for x in rest.split(",", 1))
    except (ValueError, TypeError):
        return None
    data = (fetch or _http_json)(OPEN_METEO_FORECAST, {
        "latitude": lat,
        "longitude": lon,
        "daily": ("weather_code,temperature_2m_max,temperature_2m_min,"
                  "precipitation_probability_max,wind_speed_10m_max,"
                  "wind_gusts_10m_max"),
        "timezone": "Asia/Shanghai",
        "forecast_days": 4,
    })
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    codes = daily.get("weather_code") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    speeds = daily.get("wind_speed_10m_max") or []
    gusts = daily.get("wind_gusts_10m_max") or []

    casts = []
    for i, date_str in enumerate(dates):
        code = codes[i] if i < len(codes) else None
        text = _wmo_text(code) or "未知"
        high = _to_int(highs[i]) if i < len(highs) else None
        low = _to_int(lows[i]) if i < len(lows) else None
        speed = gusts[i] if i < len(gusts) else (speeds[i] if i < len(speeds) else 0)
        try:
            level = _beaufort(float(speed))
        except (TypeError, ValueError):
            level = 0
        casts.append({
            "date": str(date_str),
            "week": "",
            "dayweather": text,
            "nightweather": text,
            "daytemp": high,
            "nighttemp": low,
            "daywind": "阵风",
            "daypower": str(level),
            "nightwind": "阵风",
            "nightpower": str(level),
        })
    if not casts:
        return None
    return {
        "city": "",
        "adcode": adcode,
        "reporttime": "",
        "casts": casts,
    }


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def geocode(place: str, city: str = "", root: str | Path | None = None,
            now: datetime | None = None, fetch=None,
            cfg: dict | None = None) -> dict | None:
    place = (place or "").strip()
    city = (city or "").strip()
    if not place and not city:
        return None
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    provider = _provider(cfg)
    cache = _load_cache("geo_cache", root)
    key = f"{provider}|{city}|{place}"
    entry = cache.get(key)
    if entry and _fresh(entry, now, days=GEO_TTL_DAYS):
        return entry.get("value") if not entry.get("miss") else None

    value = None
    if provider == "amap":
        value = _amap_geocode(place, city, fetch)
    else:
        value = _open_meteo_geocode(place, city, fetch)
    if value:
        cache[key] = {"at": outbox.to_iso(now), "value": value}
    else:
        cache[key] = {"at": outbox.to_iso(now), "miss": True}
    _save_cache("geo_cache", cache, root)
    return value


def forecast(adcode: str, root: str | Path | None = None,
             now: datetime | None = None, fetch=None,
             cfg: dict | None = None) -> dict | None:
    adcode = str(adcode or "").strip()
    if not adcode:
        return None
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    ttl_hours = float((cfg.get("weather") or {}).get("cache_hours", 3))
    cache = _load_cache("weather_cache", root)
    entry = cache.get(adcode)
    if entry and _fresh(entry, now, hours=ttl_hours):
        return entry.get("value")

    if adcode.startswith("om:"):
        value = _open_meteo_forecast(adcode, fetch)
    else:
        value = _amap_forecast(adcode, fetch)
    if value:
        cache[adcode] = {"at": outbox.to_iso(now), "value": value}
        _save_cache("weather_cache", cache, root)
    return value


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------

def power_level(text: str) -> int:
    numbers = [int(n) for n in re.findall(r"\d+", str(text or ""))]
    return max(numbers) if numbers else 0


def analyze(casts: list[dict], day, cfg: dict) -> list[dict]:
    """对某一天做阈值判断，返回 [{rule, severity, text, advice}]。"""
    target = day.isoformat() if hasattr(day, "isoformat") else str(day)
    index = next((i for i, c in enumerate(casts) if c.get("date") == target), None)
    if index is None:
        return []
    cast = casts[index]
    prev = casts[index - 1] if index > 0 else None
    weather_cfg = cfg.get("weather") or {}
    wind_threshold = int(weather_cfg.get("wind_level", 6))
    temp_drop = int(weather_cfg.get("temp_drop", 8))
    high_temp = int(weather_cfg.get("high_temp", 35))

    alerts = []
    weather = f"{cast.get('dayweather', '')} {cast.get('nightweather', '')}".strip()
    if any(word in weather for word in PRECIP_WORDS):
        advice = "注意保暖防滑" if "雪" in weather else "带伞，注意路面湿滑"
        alerts.append({
            "rule": "precip",
            "severity": "medium",
            "text": f"有降水：{weather}",
            "advice": advice,
        })

    level = max(power_level(cast.get("daypower")),
                power_level(cast.get("nightpower")))
    if level >= wind_threshold:
        severity = "high" if level >= 8 else "medium"
        wind = cast.get("daywind") or cast.get("nightwind") or "大风"
        alerts.append({
            "rule": "wind",
            "severity": severity,
            "text": f"{wind} {level} 级",
            "advice": "考虑改期，出门注意高空坠物" if level >= 8 else "出门注意防风",
        })

    today_temp = cast.get("daytemp")
    prev_temp = prev.get("daytemp") if prev else None
    if today_temp is not None and prev_temp is not None:
        drop = prev_temp - today_temp
        if drop >= temp_drop:
            severity = "high" if drop >= 10 else "medium"
            alerts.append({
                "rule": "temp_drop",
                "severity": severity,
                "text": f"较前一天降温 {drop}°C（{prev_temp}°C → {today_temp}°C）",
                "advice": "注意加衣，早晚温差大",
            })

    if today_temp is not None and today_temp >= high_temp:
        alerts.append({
            "rule": "heat",
            "severity": "medium",
            "text": f"最高温 {today_temp}°C",
            "advice": "防暑降温，避免长时间户外",
        })

    if any(word in weather for word in LOW_VIS_WORDS):
        alerts.append({
            "rule": "visibility",
            "severity": "low",
            "text": f"能见度较差：{weather}",
            "advice": "出行注意路况",
        })
    return alerts


def match_condition(cast: dict, condition: dict, cfg: dict) -> bool:
    """某天预报是否满足用户自定义条件（rain/snow/wind/cold/hot/fog）。"""
    trigger = str(condition.get("trigger") or "").strip().lower()
    text = f"{cast.get('dayweather', '')} {cast.get('nightweather', '')}".strip()
    weather_cfg = cfg.get("weather") or {}
    if trigger in ("rain", "雨", "下雨"):
        return "雨" in text
    if trigger in ("snow", "雪", "下雪"):
        return "雪" in text
    if trigger in ("precip", "precipitation", "降水"):
        return any(word in text for word in PRECIP_WORDS)
    if trigger in ("wind", "大风", "windy"):
        level = max(power_level(cast.get("daypower")),
                    power_level(cast.get("nightpower")))
        return level >= int(weather_cfg.get("wind_level", 6))
    if trigger in ("cold", "降温", "变冷"):
        low = int(weather_cfg.get("cold_temp", 0))
        daytemp = cast.get("daytemp")
        return daytemp is not None and daytemp <= low
    if trigger in ("hot", "高温", "热"):
        high = int(weather_cfg.get("high_temp", 35))
        daytemp = cast.get("daytemp")
        return daytemp is not None and daytemp >= high
    if trigger in ("fog", "雾", "霾"):
        return any(word in text for word in LOW_VIS_WORDS)
    return False


def render_condition_alert(event: dict, condition: dict, cast: dict) -> str:
    day = schedule.event_date(event)
    when = day.strftime("%m-%d") if day else ""
    text = f"{cast.get('dayweather', '')} {cast.get('nightweather', '')}".strip()
    message = condition.get("message") or event.get("title") or "注意天气变化"
    place = event.get("place") or event.get("city") or ""
    lines = [
        "**条件提醒**",
        f"- {when} {text}" + (f"（{place}）" if place else ""),
        f"- {message}",
    ]
    return "\n".join(lines)


def render_alert(event: dict, alert: dict) -> str:
    day = schedule.event_date(event)
    when = day.strftime("%m-%d") if day else ""
    start = schedule.start_datetime(event)
    if start and not event.get("all_day"):
        when += f" {start.strftime('%H:%M')}"
    place = event.get("place") or event.get("city") or ""
    lines = [
        "**天气预警**",
        f"- {when} {event.get('title', '')}" + (f"（{place}）" if place else ""),
        f"- {alert['text']}",
        f"- 建议：{alert['advice']}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 巡检
# ---------------------------------------------------------------------------

def alerts_for_events(events: list[dict], root: str | Path | None = None,
                      now: datetime | None = None, cfg: dict | None = None,
                      fetch=None) -> list[dict]:
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    provider = _provider(cfg)
    watch_days = int((cfg.get("weather") or {}).get("watch_days", 3))
    today = now.date()
    horizon = today + timedelta(days=watch_days)

    candidates = []
    for event in events:
        if event.get("status") != "active":
            continue
        day = schedule.event_date(event)
        if not day or day < today or day > horizon:
            continue
        place = event.get("place") or event.get("city") or ""
        if not place and not event.get("adcode"):
            # 条件提醒常省略城市，退回 weather.default_city
            if isinstance(event.get("condition"), dict):
                place = str((cfg.get("weather") or {}).get("default_city") or "").strip()
                if place:
                    event["city"] = place
            if not place:
                continue
        candidates.append(event)

    # 按城市编码分组，一次请求覆盖同城所有事件
    by_adcode: dict[str, list[dict]] = {}
    for event in candidates:
        adcode = str(event.get("adcode") or "").strip()
        city = str(event.get("city") or "").strip()
        if adcode and not _adcode_matches(adcode, provider):
            adcode = ""  # 换了供应商，旧编码作废
        if not adcode:
            try:
                geo = geocode(place=event.get("place") or city, city=city,
                              root=root, now=now, fetch=fetch, cfg=cfg)
            except Exception:  # noqa: BLE001 - 单个地点失败不影响其它
                continue
            if not geo or not geo.get("adcode"):
                continue
            adcode = geo["adcode"]
            # 回写城市信息，下次不用再查
            try:
                schedule.update_event(event["id"],
                                      {"city": city or geo.get("city", ""),
                                       "adcode": adcode}, root=root)
            except Exception:  # noqa: BLE001
                pass
        by_adcode.setdefault(adcode, []).append(event)

    alerts = []
    for adcode, group in by_adcode.items():
        try:
            data = forecast(adcode, root=root, now=now, fetch=fetch, cfg=cfg)
        except Exception:  # noqa: BLE001 - 一个城市失败不影响其它
            continue
        if not data:
            continue
        casts = data.get("casts") or []
        for event in group:
            day = schedule.event_date(event)
            if not day:
                continue
            condition = event.get("condition")
            if (isinstance(condition, dict)
                    and condition.get("type", "weather") == "weather"):
                cast = next((c for c in casts
                             if c.get("date") == day.isoformat()), None)
                if cast is None or not match_condition(cast, condition, cfg):
                    continue
                trigger = condition.get("trigger", "")
                alerts.append({
                    "event": event,
                    "dedupe_key": f"weather:{event.get('id')}:"
                                  f"{day.isoformat()}:cond:{trigger}",
                    "rule": f"cond:{trigger}",
                    "severity": "medium",
                    "priority": "normal",
                    "body": render_condition_alert(event, condition, cast),
                })
                continue
            for alert in analyze(casts, day, cfg):
                dedupe = f"weather:{event.get('id')}:{day.isoformat()}:{alert['rule']}"
                draft = dict(alert)
                draft.update({
                    "event": event,
                    "dedupe_key": dedupe,
                    "priority": "high" if alert["severity"] == "high" else "normal",
                    "body": render_alert(event, alert),
                })
                alerts.append(draft)
    return alerts


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, fetch=None) -> dict:
    """跑一轮天气巡检，把预警放进 outbox。"""
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    alerts = alerts_for_events(schedule.load_events(root), root=root,
                               now=now, cfg=cfg, fetch=fetch)
    enqueued = 0
    for alert in alerts:
        item = outbox.enqueue(
            "weather", alert["dedupe_key"], "天气预警", alert["body"],
            priority=alert["priority"], root=root, now=now, cfg=cfg,
            data={"event_id": alert["event"].get("id"),
                  "rule": alert["rule"],
                  "severity": alert["severity"]},
        )
        if item:
            enqueued += 1
    return {"alerts": len(alerts), "enqueued": enqueued}
