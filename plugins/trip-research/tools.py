"""trip-research 插件入口：行程调研工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。

四个工具：
- food_search / activity_search：高德 POI 搜索，快、稳、覆盖全国
- web_research：localclaw 开 Edge 搜 Bing，OCR 读结果，慢路径按需用
- trip_brief：把行程数据渲染成 markdown 行程单
"""

from __future__ import annotations

import json
import os
from datetime import date as _date
from pathlib import Path

PLACE_URL = "https://restapi.amap.com/v3/place/text"


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _read_key() -> str:
    key = os.environ.get("AMAP_WEBSERVICE_KEY", "").strip()
    if key:
        return key
    try:
        cfg = json.loads((Path(__file__).resolve().parents[2] / ".cortexia" / "config.json")
                         .read_text(encoding="utf-8"))
        return str((cfg.get("amap") or {}).get("webservice_key") or "").strip()
    except (OSError, ValueError):
        return ""


def _amap_get(url: str, params: dict) -> dict:
    import requests

    key = _read_key()
    if not key:
        raise RuntimeError("未配置高德 Key（AMAP_WEBSERVICE_KEY 或 config.amap.webservice_key）")
    r = requests.get(url, params={"key": key, **params}, timeout=20)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"接口返回非 JSON：{r.text[:200]}")
    if str(data.get("status")) != "1":
        raise RuntimeError(f"高德接口拒绝：{data.get('info')}（{data.get('infocode')}）")
    return data


def _num(v):
    """高德 biz_ext 里的数值字段可能是 [] 或字符串，统一成 float 或 None。"""
    if v in (None, "", [], "[]"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _poi_to_item(p: dict, theme: str) -> dict | None:
    loc = p.get("location") or ""
    if "," not in loc:
        return None
    try:
        lng, lat = (float(x) for x in loc.split(","))
    except ValueError:
        return None
    biz = p.get("biz_ext") if isinstance(p.get("biz_ext"), dict) else {}
    addr = p.get("address")
    return {
        "theme": theme,
        "name": p.get("name"),
        "lng": round(lng, 6), "lat": round(lat, 6),
        "type": p.get("type"),
        "address": addr if isinstance(addr, str) else "",
        "tel": biz.get("tel") if isinstance(biz.get("tel"), str) else "",
        "cost": _num(biz.get("cost")),
        "rating": _num(biz.get("rating")),
        "opentime": biz.get("opentime2") if isinstance(biz.get("opentime2"), str) else "",
        "source": "amap.place.text",
    }


_CLOSED_MARKERS = ("暂停营业", "停业", "已关闭", "歇业", "装修中")


def _is_closed(item: dict) -> bool:
    name = item.get("name") or ""
    return any(m in name for m in _CLOSED_MARKERS)


def _search_pois(city: str, keywords: list[str], limit: int,
                 min_rating: float = 0.0) -> dict:
    if not city:
        return _fail("缺少 city")
    if not keywords:
        return _fail("缺少 keywords")
    items = []
    errors = []
    seen = set()
    for kw in keywords:
        try:
            data = _amap_get(PLACE_URL, {
                "keywords": str(kw), "city": city, "citylimit": "true",
                "offset": str(min(max(limit, 1), 25)), "page": "1", "extensions": "all"})
        except Exception as exc:  # noqa: BLE001 - 单个关键词失败不影响其它
            errors.append({"keyword": str(kw), "error": str(exc)})
            continue
        for p in (data.get("pois") or [])[:limit]:
            item = _poi_to_item(p, str(kw))
            if item is None:
                continue
            if _is_closed(item):
                continue
            if min_rating and (item["rating"] is None or item["rating"] < min_rating):
                continue
            # 同名同址视为重复（不同关键词可能搜到同一家）
            dedup_key = (item["name"], item["lng"], item["lat"])
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            items.append(item)
    result = _ok(city=city, count=len(items), items=items)
    if errors:
        result["errors"] = errors
    return result


def _food_search(args: dict) -> dict:
    return _search_pois(
        str(args.get("city") or "").strip(),
        args.get("keywords") or [],
        int(args.get("limit") or 5),
        float(args.get("min_rating") or 0.0),
    )


def _activity_search(args: dict) -> dict:
    return _search_pois(
        str(args.get("city") or "").strip(),
        args.get("keywords") or [],
        int(args.get("limit") or 5),
    )


# ---------------------------------------------------------------- web_research

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _web_research(args: dict) -> dict:
    """用 Playwright 无头浏览器搜百度，直接读 DOM 拿标题/链接/摘要。

    独立无头实例，不碰用户已开的浏览器，不抢焦点。百度对中文长尾词
    结果质量远好于 Bing。
    """
    query = str(args.get("query") or "").strip()
    if not query:
        return _fail("缺少 query")
    max_results = int(args.get("max_results") or 5)

    try:
        from urllib.parse import quote
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Playwright 不可用：{exc}")

    url = f"https://www.baidu.com/s?wd={quote(query)}"
    results = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True,
                                        args=["--disable-blink-features=AutomationControlled"])
            try:
                page = browser.new_page(user_agent=_UA, locale="zh-CN")
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                for it in page.query_selector_all("div.result, div.c-container"):
                    h = it.query_selector("h3")
                    a = it.query_selector("h3 a")
                    if not h or not a:
                        continue
                    title = h.inner_text().strip()
                    href = a.get_attribute("href") or ""
                    if not title or not href:
                        continue
                    # 百度类名带 hash 不稳定，取整条文本去掉标题行当摘要
                    full = it.inner_text().strip()
                    snippet = full.replace(title, "", 1).strip()
                    snippet = " ".join(snippet.split())[:200]
                    results.append({
                        "title": title,
                        "url": href,
                        "snippet": snippet,
                    })
                    if len(results) >= max_results:
                        break
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        return _fail(f"搜索失败：{exc}")

    return _ok(query=query, url=url, count=len(results), results=results,
               note="url 是百度跳转链，用 fetch_page 打开会自动解析到真实页面")


def _fetch_page(args: dict) -> dict:
    """用 Playwright 打开单个 URL，返回正文文本。用于读攻略详情页。"""
    url = str(args.get("url") or "").strip()
    if not url:
        return _fail("缺少 url")
    max_chars = int(args.get("max_chars") or 8000)

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Playwright 不可用：{exc}")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent=_UA, locale="zh-CN")
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
                final_url = page.url
                # 优先取正文容器，避开导航栏噪音
                text = ""
                for sel in ("#J-lemma-content", ".lemma-summary", "article",
                            "main", "#content", ".content"):
                    el = page.query_selector(sel)
                    if el:
                        t = el.inner_text().strip()
                        if len(t) > 200:
                            text = t
                            break
                if not text:
                    text = page.inner_text("body")
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        return _fail(f"抓取失败：{exc}")

    import re
    text = re.sub(r"\n{3,}", "\n\n", text or "").strip()
    return _ok(url=url, final_url=final_url, chars=len(text),
               truncated=len(text) > max_chars, text=text[:max_chars])


# ---------------------------------------------------------------- trip_brief

def _fmt_minutes(m) -> str:
    try:
        m = int(m)
    except (TypeError, ValueError):
        return ""
    if m < 60:
        return f"{m} 分钟"
    h, mm = divmod(m, 60)
    return f"{h} 小时" + (f" {mm} 分" if mm else "")


def _md_escape(s) -> str:
    return str(s or "").replace("|", "\\|").replace("\n", " ")


def _render_brief(trip: dict, out_dir: str | None, ctx) -> dict:
    if not isinstance(trip, dict):
        return _fail("trip 必须是对象")
    meta = trip.get("meta") or {}
    spots = trip.get("spots") or []
    legs = trip.get("legs") or []
    foods = trip.get("foods") or []
    activities = trip.get("activities") or []
    tips = trip.get("tips") or []

    title = meta.get("title") or "行程单"
    date = meta.get("date") or ""
    weekday = meta.get("weekday") or ""
    origin = (meta.get("origin") or {}).get("name") or ""
    weather = meta.get("weather") or {}
    weather_txt = f'{weather.get("text","")} {weather.get("temp","")}'.strip()

    leg_by_from = {}
    for leg in legs:
        leg_by_from.setdefault(leg.get("from"), leg)

    L = []
    L.append(f"# {title}\n")
    head = [x for x in (date, weekday, weather_txt, f"出发：{origin}" if origin else "") if x]
    if head:
        L.append("> " + " · ".join(head) + "\n")

    L.append("## 行程\n")
    if not spots:
        L.append("_（无行程点）_\n")
    for i, s in enumerate(spots, 1):
        arrive = s.get("arrive") or ""
        stay = s.get("stay") or ""
        kind = s.get("kind") or ""
        name = s.get("name") or ""
        sub = " · ".join(x for x in (arrive, stay, kind) if x)
        L.append(f"### {i}. {name}" + (f"　`{sub}`" if sub else ""))
        note = s.get("note") or ""
        if note:
            L.append(f"- 注意：{note}")
        leg = leg_by_from.get(s.get("id"))
        if leg:
            mode_cn = {"walk": "步行", "drive": "驾车", "transit": "公交/地铁"}.get(leg.get("mode"), leg.get("mode") or "")
            dur = _fmt_minutes(leg.get("minutes"))
            dist = leg.get("distance")
            seg = "，".join(x for x in (mode_cn, dur, f"{dist} 米" if dist else "") if x)
            nxt = next((x for x in spots if x.get("id") == leg.get("to")), None)
            if seg:
                L.append(f"- 前往下一站（{nxt.get('name') if nxt else ''}）：{seg}")
        L.append("")

    if foods:
        L.append("## 美食推荐\n")
        L.append("| 店名 | 关键词 | 人均 | 评分 | 营业时间 | 地址 |")
        L.append("| --- | --- | --- | --- | --- | --- |")
        for f in foods:
            L.append("| {} | {} | {} | {} | {} | {} |".format(
                _md_escape(f.get("name")),
                _md_escape(f.get("theme")),
                f'¥{f["cost"]:.0f}' if isinstance(f.get("cost"), (int, float)) else "—",
                f.get("rating") if f.get("rating") is not None else "—",
                _md_escape(f.get("opentime")) or "—",
                _md_escape(f.get("address")) or "—",
            ))
        L.append("")

    if activities:
        L.append("## 活动\n")
        for a in activities:
            line = f"- **{a.get('name')}**"
            extra = " · ".join(x for x in (a.get("opentime"), a.get("address")) if x)
            if extra:
                line += f"　{extra}"
            L.append(line)
            if a.get("link"):
                L.append(f"  - 参考：{a['link']}")
        L.append("")

    if tips:
        L.append("## 注意事项\n")
        for t in tips:
            L.append(f"- {t}")
        L.append("")

    L.append("---\n")
    L.append("_信息来自高德 POI 与公开网页，营业时间/场次以现场为准。_\n")

    md = "\n".join(L)

    root = Path(ctx.workspace.root)
    if out_dir:
        p = Path(out_dir)
        target = p if p.is_absolute() else (root / p)
    else:
        d = date or _date.today().isoformat()
        target = root / "workspace" / "trips" / str(d)
    target.mkdir(parents=True, exist_ok=True)
    out = target / "行程单.md"
    out.write_text(md, encoding="utf-8")
    return _ok(path=str(out), bytes=out.stat().st_size, spots=len(spots),
               foods=len(foods), activities=len(activities))


def execute(tool_name: str, args: dict, ctx) -> dict:
    if tool_name == "food_search":
        return _food_search(args)
    if tool_name == "activity_search":
        return _activity_search(args)
    if tool_name == "web_research":
        return _web_research(args)
    if tool_name == "fetch_page":
        return _fetch_page(args)
    if tool_name == "trip_brief":
        return _render_brief(args.get("trip") or {}, args.get("out_dir"), ctx)
    return _fail(f"未知工具: {tool_name}")
