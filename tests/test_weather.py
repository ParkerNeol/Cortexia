#!/usr/bin/env python3
"""test_weather.py — 天气预警单元测试

运行:
    python tests/test_weather.py
"""

import sys
import tempfile
from datetime import datetime
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_schedule as sc
import cortexia_weather as w


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _now() -> datetime:
    return datetime(2026, 12, 8, 10, 0, tzinfo=ob.CST)


CASTS = [
    {"date": "2026-12-10", "dayweather": "晴", "nightweather": "晴",
     "daytemp": 10, "nighttemp": 2, "daywind": "西北风", "daypower": "1-3",
     "nightwind": "西北风", "nightpower": "1-3"},
    {"date": "2026-12-11", "dayweather": "小雨", "nightweather": "中雨",
     "daytemp": 2, "nighttemp": -1, "daywind": "北风", "daypower": "7",
     "nightwind": "北风", "nightpower": "5"},
]


def _weather_stub(url, params):
    assert url == w.AMAP_WEATHER
    return {"status": "1", "forecasts": [{
        "city": "北京市", "adcode": "110000", "reporttime": "2026-12-08 10:00:00",
        "casts": CASTS,
    }]}


def _geo_stub(url, params):
    assert url == w.AMAP_GEO
    return {"status": "1", "geocodes": [{
        "city": "北京市", "province": "北京市", "adcode": "110000",
        "formatted_address": "北京市",
    }]}


def test_power_level():
    assert w.power_level("1-3") == 3
    assert w.power_level("≤3") == 3
    assert w.power_level("7") == 7
    assert w.power_level("") == 0
    print("  [OK] 风力解析\n")


def test_analyze_rules():
    cfg = ob.load_config(_tmp())
    alerts = w.analyze(CASTS, datetime(2026, 12, 11).date(), cfg)
    rules = {a["rule"] for a in alerts}
    assert "precip" in rules
    assert "wind" in rules
    assert "temp_drop" in rules
    wind = next(a for a in alerts if a["rule"] == "wind")
    assert wind["severity"] == "medium"
    drop = next(a for a in alerts if a["rule"] == "temp_drop")
    assert "8°C" in drop["text"]

    hot = [{"date": "2026-12-12", "dayweather": "晴", "nightweather": "晴",
            "daytemp": 36, "nighttemp": 28, "daypower": "1-3", "nightpower": "1-3"}]
    hot_rules = {a["rule"] for a in w.analyze(hot, datetime(2026, 12, 12).date(), cfg)}
    assert "heat" in hot_rules

    windy = [{"date": "2026-12-12", "dayweather": "晴", "nightweather": "晴",
              "daytemp": 10, "nighttemp": 2, "daypower": "8-9",
              "nightpower": "6"}]
    high = next(a for a in w.analyze(windy, datetime(2026, 12, 12).date(), cfg)
                if a["rule"] == "wind")
    assert high["severity"] == "high"
    print("  [OK] 阈值规则\n")


def test_geocode_cache():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["weather"]["provider"] = "amap"
    calls = {"n": 0}

    def stub(url, params):
        calls["n"] += 1
        return _geo_stub(url, params)

    first = w.geocode("北京", root=root, now=now, fetch=stub, cfg=cfg)
    second = w.geocode("北京", root=root, now=now, fetch=stub, cfg=cfg)
    assert first["adcode"] == "110000"
    assert second["adcode"] == "110000"
    assert calls["n"] == 1
    print("  [OK] 地理编码缓存\n")


def test_forecast_cache():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["weather"]["provider"] = "amap"
    calls = {"n": 0}

    def stub(url, params):
        calls["n"] += 1
        return _weather_stub(url, params)

    first = w.forecast("110000", root=root, now=now, fetch=stub, cfg=cfg)
    second = w.forecast("110000", root=root, now=now, fetch=stub, cfg=cfg)
    assert first["casts"][1]["dayweather"] == "小雨"
    assert second["adcode"] == "110000"
    assert calls["n"] == 1
    print("  [OK] 预报缓存\n")


def test_alerts_and_dedupe():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["weather"]["provider"] = "amap"
    sc.add_event({
        "title": "找导师", "date": "2026-12-11", "start": "15:00",
        "place": "北京", "city": "北京", "confidence": 0.9,
    }, root=root, now=now, cfg=cfg)

    def fetch(url, params):
        return _weather_stub(url, params) if url == w.AMAP_WEATHER \
            else _geo_stub(url, params)

    first = w.run(now=now, root=root, cfg=cfg, fetch=fetch)
    assert first["alerts"] >= 3
    assert first["enqueued"] == first["alerts"]
    pending = ob.pending_for("wecom", now=now, root=root, cfg=cfg)
    assert len(pending) == first["alerts"]

    second = w.run(now=now, root=root, cfg=cfg, fetch=fetch)
    assert second["enqueued"] == 0
    assert len(ob.pending_for("wecom", now=now, root=root, cfg=cfg)) == first["alerts"]
    print("  [OK] 预警生成与去重\n")


def test_event_without_place_is_skipped():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    sc.add_event({"title": "找导师", "date": "2026-12-11", "confidence": 0.9},
                 root=root, now=now, cfg=cfg)
    alerts = w.alerts_for_events(sc.load_events(root), root=root, now=now,
                                 cfg=cfg, fetch=_weather_stub)
    assert alerts == []
    print("  [OK] 没地点不猜天气\n")


def test_open_meteo_provider():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)  # 默认 open-meteo
    sc.add_event({
        "title": "去学院交材料", "date": "2026-12-11", "start": "09:00",
        "place": "天津", "city": "天津", "confidence": 0.9,
    }, root=root, now=now, cfg=cfg)

    def fetch(url, params):
        if url == w.OPEN_METEO_GEO:
            return {"results": [{
                "name": "天津市", "latitude": 39.13, "longitude": 117.2,
                "admin1": "天津",
            }]}
        assert url == w.OPEN_METEO_FORECAST
        return {"daily": {
            "time": ["2026-12-10", "2026-12-11"],
            "weather_code": [0, 61],
            "temperature_2m_max": [10, 2],
            "temperature_2m_min": [1, -1],
            "precipitation_probability_max": [0, 80],
            "wind_speed_10m_max": [10, 50],
            "wind_gusts_10m_max": [15, 62],
        }}

    geo = w.geocode("天津", root=root, now=now, fetch=fetch, cfg=cfg)
    assert geo["adcode"].startswith("om:")
    data = w.forecast(geo["adcode"], root=root, now=now, fetch=fetch, cfg=cfg)
    assert data["casts"][1]["dayweather"] == "小雨"
    assert data["casts"][1]["daypower"] == "8"

    stats = w.run(now=now, root=root, cfg=cfg, fetch=fetch)
    assert stats["alerts"] >= 3
    print("  [OK] Open-Meteo 兜底\n")


def test_condition_alert():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["weather"]["provider"] = "amap"
    cfg["weather"]["default_city"] = "北京"

    # 不传城市，靠 default_city 兜底；12-11 是小雨，rain 条件命中
    sc.add_event({
        "title": "下雨带伞", "date": "2026-12-11",
        "condition": {"trigger": "rain", "message": "出门带伞"},
        "confidence": 0.95,
    }, root=root, now=now, cfg=cfg)

    def fetch(url, params):
        return _weather_stub(url, params) if url == w.AMAP_WEATHER \
            else _geo_stub(url, params)

    alerts = w.alerts_for_events(sc.load_events(root), root=root, now=now,
                                 cfg=cfg, fetch=fetch)
    cond = [a for a in alerts if str(a["rule"]).startswith("cond:")]
    assert len(cond) == 1, alerts
    assert "带伞" in cond[0]["body"], cond[0]["body"]
    assert cond[0]["dedupe_key"].endswith("cond:rain")

    # 下雪条件在同一个小雨天不命中
    root2 = _tmp()
    sc.add_event({
        "title": "下雪提醒", "date": "2026-12-11", "city": "北京",
        "condition": {"trigger": "snow", "message": "下雪了"},
        "confidence": 0.95,
    }, root=root2, now=now, cfg=cfg)
    alerts2 = w.alerts_for_events(sc.load_events(root2), root=root2, now=now,
                                  cfg=cfg, fetch=fetch)
    cond2 = [a for a in alerts2 if str(a["rule"]).startswith("cond:")]
    assert cond2 == [], alerts2
    print("  [OK] 条件提醒（命中/不命中/默认城市）\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  天气预警 — 单元测试")
    print("=" * 50)
    print()

    test_power_level()
    test_analyze_rules()
    test_geocode_cache()
    test_forecast_cache()
    test_alerts_and_dedupe()
    test_event_without_place_is_skipped()
    test_condition_alert()
    test_open_meteo_provider()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
