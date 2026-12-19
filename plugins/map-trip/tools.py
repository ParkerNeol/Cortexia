"""map-trip 插件入口：把行程渲染成自包含的 index.html。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。

设计要点：
- 底图用高德静态地图接口取，转 base64 内联；没有 Key 时画一张占位底图，
  圆点与折线照常渲染，方便先验证像素换算。
- zoom 不写死，按 bounds 反推一个能装下所有点的级别，再校验每个点都落在图内。
- 坐标一律按 GCJ-02 处理（高德返回的就是 GCJ-02）。
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
from datetime import date as _date
from pathlib import Path

TILE = 256
MAX_ZOOM = 17
MIN_ZOOM = 8
DEFAULT_SIZE = (1024, 1024)  # 高德静态图单边上限 1024
STATICMAP_URL = "https://restapi.amap.com/v3/staticmap"
PLACE_URL = "https://restapi.amap.com/v3/place/text"
WALK_URL = "https://restapi.amap.com/v3/direction/walking"
DRIVE_URL = "https://restapi.amap.com/v3/direction/driving"
TRANSIT_URL = "https://restapi.amap.com/v3/direction/transit/integrated"


# ---------------------------------------------------------------- 墨卡托换算

def world_px(lng: float, lat: float, zoom: int) -> tuple[float, float]:
    """经纬度 -> 该 zoom 下全球像素坐标（Web 墨卡托）。"""
    n = TILE * (2 ** zoom)
    x = (lng + 180.0) / 360.0 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def _all_points(trip: dict) -> list[dict]:
    """spots + foods + activities 里所有带坐标的点。"""
    pts = []
    for key in ("spots", "foods", "activities"):
        for p in trip.get(key) or []:
            if p.get("lng") is not None and p.get("lat") is not None:
                pts.append(p)
    return pts


def _bounds_of(trip: dict) -> tuple[float, float, float, float]:
    """地图范围：优先按行程点（spots）算，美食/活动不参与定范围。

    美食活动点常分散在远处（如郊区店），若纳入会把 zoom 拉得很低，
    导致市区行程点挤成一团。spots 为空时才回退到全部点。
    """
    meta = trip.get("meta") or {}
    b = meta.get("bounds")
    if isinstance(b, dict) and all(k in b for k in ("minLng", "maxLng", "minLat", "maxLat")):
        return float(b["minLng"]), float(b["maxLng"]), float(b["minLat"]), float(b["maxLat"])
    pts = [p for p in (trip.get("spots") or [])
           if p.get("lng") is not None and p.get("lat") is not None]
    if not pts:
        pts = _all_points(trip)
    if not pts:
        raise ValueError("trip 里既没有 meta.bounds 也没有带坐标的点，无法确定范围")
    lngs = [float(p["lng"]) for p in pts]
    lats = [float(p["lat"]) for p in pts]
    return min(lngs), max(lngs), min(lats), max(lats)


def _center(bounds) -> tuple[float, float]:
    minlng, maxlng, minlat, maxlat = bounds
    return (minlng + maxlng) / 2, (minlat + maxlat) / 2


def _fit_zoom(bounds, w: int, h: int, pad: float = 0.85) -> int:
    """反推能装下 bounds 的最大 zoom，留 pad 边距。"""
    minlng, maxlng, minlat, maxlat = bounds
    for z in range(MAX_ZOOM, MIN_ZOOM - 1, -1):
        x0, y0 = world_px(minlng, maxlat, z)  # 左上
        x1, y1 = world_px(maxlng, minlat, z)  # 右下
        if (x1 - x0) <= w * pad and (y1 - y0) <= h * pad:
            return z
    return MIN_ZOOM


def project(trip: dict, w: int, h: int, zoom: int) -> dict:
    """算出底图左上角像素、各点像素坐标、各段折线像素坐标。"""
    cx, cy = _center(_bounds_of(trip))
    ox, oy = world_px(cx, cy, zoom)
    left, top = ox - w / 2, oy - h / 2

    def to_px(lng, lat):
        x, y = world_px(float(lng), float(lat), zoom)
        return round(x - left, 1), round(y - top, 1)

    dots = []
    for s in trip.get("spots", []):
        x, y = to_px(s["lng"], s["lat"])
        dots.append({"id": s.get("id", ""), "name": s.get("name", ""), "x": x, "y": y})

    lines = []
    for leg in trip.get("legs", []):
        pts = leg.get("polyline") or []
        lines.append({"from": leg.get("from", ""), "to": leg.get("to", ""),
                      "mode": leg.get("mode", ""), "minutes": leg.get("minutes"),
                      "points": [to_px(a, b) for a, b in pts]})

    def layer(key):
        out = []
        off = 0
        for p in trip.get(key) or []:
            if p.get("lng") is None or p.get("lat") is None:
                continue
            x, y = to_px(p["lng"], p["lat"])
            # 超出图范围的点不画（通常是远处的店），只计数
            if not (0 <= x <= w and 0 <= y <= h):
                off += 1
                continue
            out.append({"name": p.get("name", ""), "x": x, "y": y,
                        "theme": p.get("theme", ""), "rating": p.get("rating"),
                        "cost": p.get("cost"), "opentime": p.get("opentime", "")})
        return out, off

    foods, food_off = layer("foods")
    acts, act_off = layer("activities")
    return {"center": (cx, cy), "zoom": zoom, "dots": dots, "lines": lines,
            "foods": foods, "activities": acts,
            "foods_off": food_off, "acts_off": act_off,
            "size": (w, h)}


def _out_of_bounds(proj: dict) -> list[str]:
    w, h = proj["size"]
    bad = []
    for d in proj.get("dots", []):
        if not (0 <= d["x"] <= w and 0 <= d["y"] <= h):
            bad.append(d.get("name") or d.get("id") or "")
    return bad


# ---------------------------------------------------------------- 底图

def _placeholder_png(w: int, h: int, zoom: int, center) -> bytes:
    """无 Key 时的占位底图：浅色网格 + 说明文字，让圆点有参照。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (w, h), (238, 242, 246))
    d = ImageDraw.Draw(img)
    step = 60
    for x in range(0, w, step):
        d.line([(x, 0), (x, h)], fill=(222, 228, 234), width=1)
    for y in range(0, h, step):
        d.line([(0, y), (w, y)], fill=(222, 228, 234), width=1)
    msg = f"占位底图 · zoom {zoom} · 中心 {center[0]:.4f},{center[1]:.4f}"
    hint = "设置 AMAP_WEBSERVICE_KEY 后重新生成可显示真实底图"
    d.text((16, 16), msg, fill=(120, 132, 144))
    d.text((16, 34), hint, fill=(150, 160, 172))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _fetch_staticmap(key: str, center, zoom: int, w: int, h: int) -> bytes:
    """取高德静态底图。返回 JSON 时报错，不把错误 JSON 当 PNG。"""
    import requests

    params = {"key": key, "location": f"{center[0]:.6f},{center[1]:.6f}",
              "zoom": zoom, "size": f"{w}*{h}"}
    r = requests.get(STATICMAP_URL, params=params, timeout=20)
    ctype = r.headers.get("content-type", "")
    if not ctype.startswith("image"):
        try:
            info = r.json().get("info", "")
        except ValueError:
            info = r.text[:200]
        raise RuntimeError(f"amap_rejected: 静态地图返回非图片（{info}）")
    return r.content


def _read_key() -> str:
    key = os.environ.get("AMAP_WEBSERVICE_KEY", "").strip()
    if key:
        return key
    try:
        cfg = json.loads((Path(__file__).resolve().parents[2] / ".cortexia" / "config.json")
                         .read_text(encoding="utf-8"))
        amap = cfg.get("amap") or {}
        return str(amap.get("webservice_key") or "").strip()
    except (OSError, ValueError):
        return ""


# ---------------------------------------------------------------- HTML 模板

def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def build_html(trip: dict, bg_b64: str, proj: dict, has_key: bool) -> str:
    """纯标注地图：不画路线，只标点。点上有可拖动、可编辑的便签。"""
    meta = trip.get("meta") or {}
    title = meta.get("title") or "行程地图"
    w, h = proj["size"]
    vw = min(w, 680)
    vh = round(vw * h / w)
    spots = trip.get("spots", [])
    tips = trip.get("tips") or []

    # 所有标注点：景点(蓝)、美食(橙)、活动(紫)
    markers = []
    for i, d in enumerate(proj["dots"], 1):
        s = next((x for x in spots if x.get("id") == d["id"]), {})
        sub = " · ".join(x for x in (s.get("arrive"), s.get("stay"), s.get("kind")) if x)
        note = s.get("note") or ""
        label = d["name"] + (f"\n{sub}" if sub else "") + (f"\n{note}" if note else "")
        markers.append({"id": d["id"] or f"spot{i}", "name": d["name"], "x": d["x"], "y": d["y"],
                        "kind": "spot", "idx": i, "label": label})
    for j, f in enumerate(proj.get("foods", []), 1):
        bits = []
        if f.get("theme"):
            bits.append(f["theme"])
        if isinstance(f.get("cost"), (int, float)):
            bits.append(f'¥{f["cost"]:.0f}')
        if f.get("rating") is not None:
            bits.append(f'★{f["rating"]}')
        label = f["name"] + (f"\n{' · '.join(bits)}" if bits else "")
        markers.append({"id": f"food{j}", "name": f["name"], "x": f["x"], "y": f["y"],
                        "kind": "food", "idx": j, "label": label})
    for k, a in enumerate(proj.get("activities", []), 1):
        label = a["name"] + (f"\n{a['opentime']}" if a.get("opentime") else "")
        markers.append({"id": f"act{k}", "name": a["name"], "x": a["x"], "y": a["y"],
                        "kind": "act", "idx": k, "label": label})

    import json as _json
    markers_json = _json.dumps(markers, ensure_ascii=False)

    # 侧栏
    side = []
    for i, s in enumerate(spots, 1):
        meta_line = " · ".join(x for x in (s.get("arrive"), s.get("stay"), s.get("kind")) if x)
        note = s.get("note") or ""
        side.append(
            f'<li class="spot" data-id="{_esc(s.get("id",""))}">'
            f'<span class="idx">{i}</span>'
            f'<div class="body"><div class="name">{_esc(s.get("name",""))}</div>'
            f'<div class="meta">{_esc(meta_line)}</div>'
            f'{f"<div class=spot-note>{_esc(note)}</div>" if note else ""}'
            f'</div></li>')
    tips_html = "".join(f"<li>{_esc(t)}</li>" for t in tips)

    food_side = []
    for f in trip.get("foods") or []:
        bits = []
        if f.get("theme"):
            bits.append(_esc(f["theme"]))
        if isinstance(f.get("cost"), (int, float)):
            bits.append(f'¥{f["cost"]:.0f}')
        if f.get("rating") is not None:
            bits.append(f'★{f["rating"]}')
        if f.get("opentime"):
            bits.append(_esc(f["opentime"]))
        addr = f.get("address") or ""
        food_side.append(
            f'<li class="food-item"><div class="name">{_esc(f.get("name",""))}</div>'
            f'<div class="meta">{_esc(" · ".join(bits))}</div>'
            f'{f"<div class=addr>{_esc(addr)}</div>" if addr else ""}'
            f'</li>')
    act_side = []
    for a in trip.get("activities") or []:
        bits = [x for x in (a.get("opentime"), a.get("address")) if x]
        act_side.append(
            f'<li class="act-item"><div class="name">{_esc(a.get("name",""))}</div>'
            f'<div class="meta">{_esc(" · ".join(bits))}</div></li>')

    weather = meta.get("weather") or {}
    weather_txt = f'{_esc(weather.get("text",""))} {_esc(weather.get("temp",""))}'.strip() if weather else ""
    date_txt = _esc(meta.get("date", ""))
    weekday = _esc(meta.get("weekday", ""))
    origin = meta.get("origin") or {}
    origin_txt = _esc(origin.get("name", "")) if origin else ""
    banner = "" if has_key else (
        '<div class="banner">未配置高德 Key，当前为占位底图。</div>')

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: #f1f5f9; color: #0f172a; }}
  header {{ padding: 16px 20px 8px; }}
  header h1 {{ margin: 0 0 4px; font-size: 20px; }}
  header .sub {{ color: #64748b; font-size: 13px; }}
  .banner {{ margin: 8px 20px; padding: 8px 12px; border-radius: 8px;
            background: #fef3c7; color: #92400e; font-size: 13px; }}
  .layout {{ display: flex; gap: 16px; padding: 12px 20px 24px; align-items: flex-start; }}
  .map-viewport {{ position: relative; flex: 0 0 auto; width: {vw}px; height: {vh}px;
                  border-radius: 12px; overflow: hidden; cursor: grab;
                  box-shadow: 0 4px 20px rgba(15,23,42,.12); background: #eef2f6; }}
  .map-viewport.dragging {{ cursor: grabbing; }}
  .map-stage {{ position: absolute; top: 0; left: 0; width: {w}px; height: {h}px;
               transform-origin: 0 0; will-change: transform; }}
  .map-stage img {{ display: block; width: {w}px; height: {h}px; pointer-events: none; }}
  .marker {{ position: absolute; transform: translate(-50%, -50%); cursor: pointer; z-index: 2; }}
  .pin {{ display: flex; align-items: center; justify-content: center; border-radius: 50%;
         border: 2px solid #fff; box-shadow: 0 1px 4px rgba(0,0,0,.3); color: #fff;
         font-weight: 700; }}
  .pin.spot {{ width: 26px; height: 26px; background: #0ea5e9; font-size: 13px; }}
  .pin.food {{ width: 18px; height: 18px; background: #f97316; font-size: 0; }}
  .pin.act {{ width: 18px; height: 18px; background: #8b5cf6; border-radius: 4px; font-size: 0; }}
  .marker.active .pin {{ outline: 3px solid rgba(14,165,233,.4); }}
  .note {{ position: absolute; left: 50%; top: 0; transform: translate(-50%, 0);
          min-width: 90px; max-width: 220px; padding: 6px 10px; border-radius: 8px;
          background: #fff; border: 1px solid #cbd5e1; box-shadow: 0 3px 12px rgba(15,23,42,.15);
          font-size: 12px; line-height: 1.4; white-space: pre-wrap; word-break: break-word;
          cursor: move; z-index: 3; display: none; }}
  .note.show {{ display: block; }}
  .note.spot {{ border-left: 4px solid #0ea5e9; }}
  .note.food {{ border-left: 4px solid #f97316; }}
  .note.act {{ border-left: 4px solid #8b5cf6; }}
  .note[contenteditable="true"] {{ cursor: text; outline: 2px solid #0ea5e9; background: #f8fafc; }}
  .note .del {{ position: absolute; top: -8px; right: -8px; width: 18px; height: 18px;
               border-radius: 50%; background: #ef4444; color: #fff; border: none; cursor: pointer;
               font-size: 12px; line-height: 1; display: none; }}
  .note.show .del {{ display: block; }}
  .zoom-ctrl {{ position: absolute; right: 12px; bottom: 12px; display: flex; flex-direction: column;
               gap: 6px; z-index: 10; }}
  .zoom-ctrl button {{ width: 34px; height: 34px; border: none; border-radius: 8px; cursor: pointer;
                      background: rgba(255,255,255,.95); color: #0f172a; font-size: 20px; font-weight: 700;
                      box-shadow: 0 2px 8px rgba(15,23,42,.18); line-height: 1; }}
  .zoom-ctrl button:hover {{ background: #fff; }}
  .toolbar {{ position: absolute; left: 12px; top: 12px; z-index: 10; display: flex; gap: 6px; }}
  .toolbar button {{ padding: 6px 10px; border: none; border-radius: 8px; cursor: pointer;
                    background: rgba(255,255,255,.95); color: #0f172a; font-size: 12px;
                    box-shadow: 0 2px 8px rgba(15,23,42,.18); }}
  .toolbar button:hover {{ background: #fff; }}
  .zoom-hint {{ position: absolute; left: 12px; bottom: 12px; z-index: 5; font-size: 11px;
               color: #475569; background: rgba(255,255,255,.85); padding: 3px 8px; border-radius: 6px; }}
  aside {{ flex: 1 1 280px; min-width: 260px; max-width: 420px; }}
  aside h2 {{ font-size: 14px; color: #475569; margin: 0 0 8px; }}
  ul.spots {{ list-style: none; margin: 0; padding: 0; }}
  li.spot {{ display: flex; gap: 10px; padding: 10px 12px; margin-bottom: 8px;
            background: #fff; border-radius: 10px; border: 1px solid #e2e8f0; cursor: pointer; }}
  li.spot.active {{ border-color: #0ea5e9; box-shadow: 0 0 0 2px rgba(14,165,233,.15); }}
  li.spot .idx {{ flex: 0 0 24px; height: 24px; border-radius: 50%; background: #0ea5e9;
                 color: #fff; font-size: 12px; font-weight: 700; display: flex;
                 align-items: center; justify-content: center; }}
  li.spot .name {{ font-weight: 600; font-size: 14px; }}
  li.spot .meta {{ color: #64748b; font-size: 12px; margin-top: 2px; }}
  li.spot .spot-note {{ color: #b45309; font-size: 12px; margin-top: 4px; }}
  .tips {{ margin-top: 16px; padding: 12px; background: #fff; border-radius: 10px;
          border: 1px solid #e2e8f0; }}
  .tips h2 {{ margin-bottom: 6px; }}
  .tips ul {{ margin: 0; padding-left: 18px; color: #475569; font-size: 13px; line-height: 1.7; }}
  .block {{ margin-top: 16px; padding: 12px; background: #fff; border-radius: 10px;
           border: 1px solid #e2e8f0; }}
  .block h2 {{ font-size: 14px; color: #475569; margin: 0 0 8px; display: flex; align-items: center; gap: 6px; }}
  .lg {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; }}
  .lg-food {{ background: #f97316; }}
  .lg-act {{ background: #8b5cf6; border-radius: 2px; }}
  ul.foods, ul.acts {{ list-style: none; margin: 0; padding: 0; }}
  li.food-item, li.act-item {{ padding: 6px 0; border-bottom: 1px dashed #eef2f7; }}
  li.food-item:last-child, li.act-item:last-child {{ border-bottom: none; }}
  li.food-item .name, li.act-item .name {{ font-weight: 600; font-size: 13px; }}
  li.food-item .meta, li.act-item .meta {{ color: #64748b; font-size: 12px; margin-top: 2px; }}
  li.food-item .addr {{ color: #94a3b8; font-size: 11px; margin-top: 1px; }}
</style>
</head>
<body>
<header>
  <h1>{_esc(title)}</h1>
  <div class="sub">{" · ".join(x for x in (date_txt, weekday, weather_txt, ("出发：" + origin_txt) if origin_txt else "") if x)}</div>
</header>
{banner}
<div class="layout">
  <div class="map-viewport" id="viewport">
    <div class="map-stage" id="stage">
      <img src="data:image/png;base64,{bg_b64}" alt="底图">
      <svg id="arrows" width="{w}" height="{h}" style="position:absolute;inset:0;pointer-events:none;overflow:visible">
        <defs>
          <marker id="arrowhead" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">
            <path d="M0,0 L6,3 L0,6 Z" fill="#64748b"/>
          </marker>
        </defs>
      </svg>
      <div id="markers"></div>
    </div>
    <div class="toolbar">
      <button id="showall">显示全部便签</button>
      <button id="hideall">隐藏全部</button>
      <button id="export">导出便签</button>
    </div>
    <div class="zoom-ctrl">
      <button id="zin" title="放大">+</button>
      <button id="zout" title="缩小">−</button>
      <button id="zreset" title="复位" style="font-size:13px">⟲</button>
    </div>
    <div class="zoom-hint">滚轮缩放 · 拖拽平移 · 点圆点看便签 · 双击便签编辑</div>
  </div>
  <aside>
    <h2>行程时间轴</h2>
    <ul class="spots">{"".join(side)}</ul>
    {f'<div class="block"><h2>美食推荐 <span class="lg lg-food"></span></h2><ul class="foods">{"".join(food_side)}</ul></div>' if food_side else ''}
    {f'<div class="block"><h2>活动 <span class="lg lg-act"></span></h2><ul class="acts">{"".join(act_side)}</ul></div>' if act_side else ''}
    {f'<div class="tips"><h2>注意事项</h2><ul>{tips_html}</ul></div>' if tips else ''}
  </aside>
</div>
<script>
(function () {{
  var MARKERS = {markers_json};
  var W = {w}, H = {h}, VW = {vw}, VH = {vh};
  var vp = document.getElementById('viewport');
  var stage = document.getElementById('stage');
  var layer = document.getElementById('markers');
  var arrows = document.getElementById('arrows');
  var ARROW_NS = 'http://www.w3.org/2000/svg';
  var STORE = 'cortexia-trip-notes-' + {_json.dumps(title)};

  // 读本地保存的便签位置与内容
  var saved = {{}};
  try {{ saved = JSON.parse(localStorage.getItem(STORE) || '{{}}'); }} catch (e) {{}}

  // 建标记
  var els = {{}};
  MARKERS.forEach(function (m) {{
    var wrap = document.createElement('div');
    wrap.className = 'marker ' + m.kind;
    wrap.style.left = m.x + 'px';
    wrap.style.top = m.y + 'px';
    wrap.dataset.id = m.id;
    var pin = document.createElement('div');
    pin.className = 'pin ' + m.kind;
    pin.textContent = m.kind === 'spot' ? m.idx : '';
    wrap.appendChild(pin);

    var note = document.createElement('div');
    note.className = 'note ' + m.kind;
    var st = saved[m.id] || {{}};
    note.textContent = st.text !== undefined ? st.text : m.label;
    // 便签位置：相对标记的偏移
    var ox = st.ox !== undefined ? st.ox : 0;
    var oy = st.oy !== undefined ? st.oy : -34;
    note.style.left = 'calc(50% + ' + ox + 'px)';
    note.style.top = oy + 'px';
    note.dataset.ox = ox; note.dataset.oy = oy;

    var del = document.createElement('button');
    del.className = 'del'; del.textContent = '×'; del.title = '隐藏此便签';
    note.appendChild(del);
    wrap.appendChild(note);
    layer.appendChild(wrap);
    // 箭头：从圆点连到便签
    var arrow = document.createElementNS(ARROW_NS, 'line');
    arrow.setAttribute('stroke', m.kind === 'spot' ? '#0ea5e9' : (m.kind === 'food' ? '#f97316' : '#8b5cf6'));
    arrow.setAttribute('stroke-width', '1.5');
    arrow.setAttribute('stroke-dasharray', '4 3');
    arrow.setAttribute('marker-end', 'url(#arrowhead)');
    arrow.style.display = 'none';
    arrows.appendChild(arrow);
    els[m.id] = {{wrap: wrap, note: note, pin: pin, arrow: arrow, mx: m.x, my: m.y}};

    // 点圆点切换便签
    pin.addEventListener('click', function (e) {{
      e.stopPropagation();
      note.classList.toggle('show');
      wrap.classList.toggle('active', note.classList.contains('show'));
      updateArrow(m.id);
    }});
    // 删除/隐藏
    del.addEventListener('click', function (e) {{
      e.stopPropagation();
      note.classList.remove('show'); wrap.classList.remove('active');
      updateArrow(m.id);
    }});
    // 双击编辑
    note.addEventListener('dblclick', function (e) {{
      e.stopPropagation();
      note.contentEditable = 'true';
      note.focus();
      document.execCommand && document.execCommand('selectAll', false, null);
    }});
    note.addEventListener('blur', function () {{
      note.contentEditable = 'false';
      persist(m.id);
    }});
    note.addEventListener('input', function () {{ persist(m.id); }});

    // 拖动便签
    var ndrag = false, nx = 0, ny = 0;
    note.addEventListener('mousedown', function (e) {{
      if (note.contentEditable === 'true') return;
      if (e.target.classList.contains('del')) return;
      ndrag = true; nx = e.clientX; ny = e.clientY;
      e.stopPropagation(); e.preventDefault();
    }});
    window.addEventListener('mousemove', function (e) {{
      if (!ndrag) return;
      var dx = (e.clientX - nx) / scale, dy = (e.clientY - ny) / scale;
      nx = e.clientX; ny = e.clientY;
      var oox = parseFloat(note.dataset.ox) + dx;
      var ooy = parseFloat(note.dataset.oy) + dy;
      note.dataset.ox = oox; note.dataset.oy = ooy;
      note.style.left = 'calc(50% + ' + oox + 'px)';
      note.style.top = ooy + 'px';
      updateArrow(m.id);
    }});
    window.addEventListener('mouseup', function () {{
      if (ndrag) {{ ndrag = false; persist(m.id); }}
    }});
  }});

  function persist(id) {{
    var e = els[id]; if (!e) return;
    saved[id] = {{text: e.note.textContent, ox: parseFloat(e.note.dataset.ox), oy: parseFloat(e.note.dataset.oy)}};
    try {{ localStorage.setItem(STORE, JSON.stringify(saved)); }} catch (err) {{}}
  }}

  // 便签字号反向缩放，保持可读
  function updateNoteScale() {{
    var inv = 1 / scale;
    Object.keys(els).forEach(function (id) {{
      var n = els[id].note;
      n.style.transform = 'translate(-50%, 0) scale(' + inv + ')';
      n.style.transformOrigin = 'top center';
    }});
    updateAllArrows();
  }}

  // 箭头：圆点中心 → 便签靠近圆点那条边的中点
  function updateArrow(id) {{
    var e = els[id]; if (!e) return;
    var a = e.arrow;
    if (!e.note.classList.contains('show')) {{ a.style.display = 'none'; return; }}
    a.style.display = '';
    // 便签在 stage 坐标下的实际矩形
    var nr = e.note.getBoundingClientRect();
    var sr = stage.getBoundingClientRect();
    // 转成 stage 内部坐标（除以 scale）
    var nx = (nr.left - sr.left) / scale, ny = (nr.top - sr.top) / scale;
    var nw = nr.width / scale, nh = nr.height / scale;
    // 便签矩形中心
    var ncx = nx + nw / 2, ncy = ny + nh / 2;
    // 圆点中心
    var px = e.mx, py = e.my;
    // 找便签矩形上离圆点最近的点（边中点）
    var ex, ey;
    if (ncy < py) {{ ex = ncx; ey = ny + nh; }}        // 便签在圆点上方 → 连便签底边中点
    else if (ncy > py) {{ ex = ncx; ey = ny; }}         // 便签在下方 → 连顶边中点
    else {{ ex = (ncx < px ? nx + nw : nx); ey = ncy; }} // 同高 → 连左右边中点
    a.setAttribute('x1', px); a.setAttribute('y1', py);
    a.setAttribute('x2', ex); a.setAttribute('y2', ey);
  }}
  function updateAllArrows() {{
    Object.keys(els).forEach(updateArrow);
  }}

  // 侧栏联动
  var items = document.querySelectorAll('li.spot');
  items.forEach(function (it) {{
    it.addEventListener('click', function () {{
      var id = it.dataset.id;
      var e = els[id]; if (!e) return;
      Object.keys(els).forEach(function (k) {{ els[k].wrap.classList.remove('active'); els[k].note.classList.remove('show'); }});
      e.note.classList.add('show'); e.wrap.classList.add('active');
      items.forEach(function (x) {{ x.classList.toggle('active', x === it); }});
      updateAllArrows();
    }});
  }});

  document.getElementById('showall').addEventListener('click', function () {{
    Object.keys(els).forEach(function (k) {{ els[k].note.classList.add('show'); }});
    updateAllArrows();
  }});
  document.getElementById('hideall').addEventListener('click', function () {{
    Object.keys(els).forEach(function (k) {{ els[k].note.classList.remove('show'); }});
    updateAllArrows();
  }});
  document.getElementById('export').addEventListener('click', function () {{
    var out = {{}};
    MARKERS.forEach(function (m) {{
      var e = els[m.id];
      out[m.id] = {{name: m.name, kind: m.kind, text: e.note.textContent,
                    ox: parseFloat(e.note.dataset.ox), oy: parseFloat(e.note.dataset.oy)}};
    }});
    var blob = new Blob([JSON.stringify(out, null, 2)], {{type: 'application/json'}});
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = '便签.json';
    a.click();
  }});

  // 缩放平移
  var MIN = Math.max(VW / W, VH / H), MAX = 4;
  var scale = MIN, tx = 0, ty = 0;
  function clamp() {{
    scale = Math.min(MAX, Math.max(MIN, scale));
    var sw = W * scale, sh = H * scale;
    if (sw <= VW) {{ tx = (VW - sw) / 2; }} else {{ tx = Math.min(0, Math.max(VW - sw, tx)); }}
    if (sh <= VH) {{ ty = (VH - sh) / 2; }} else {{ ty = Math.min(0, Math.max(VH - sh, ty)); }}
  }}
  function apply() {{
    clamp();
    stage.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + scale + ')';
    updateNoteScale();
  }}
  function zoomAt(cx, cy, factor) {{
    var ns = Math.min(MAX, Math.max(MIN, scale * factor));
    tx = cx - (cx - tx) * (ns / scale);
    ty = cy - (cy - ty) * (ns / scale);
    scale = ns; apply();
  }}
  vp.addEventListener('wheel', function (e) {{
    e.preventDefault();
    var r = vp.getBoundingClientRect();
    zoomAt(e.clientX - r.left, e.clientY - r.top, e.deltaY < 0 ? 1.15 : 1 / 1.15);
  }}, {{ passive: false }});

  var dragging = false, lx = 0, ly = 0;
  vp.addEventListener('mousedown', function (e) {{
    if (e.target.closest('.zoom-ctrl') || e.target.closest('.toolbar')) return;
    if (e.target.closest('.note') || e.target.closest('.pin')) return;
    dragging = true; lx = e.clientX; ly = e.clientY; vp.classList.add('dragging');
  }});
  window.addEventListener('mousemove', function (e) {{
    if (!dragging) return;
    tx += e.clientX - lx; ty += e.clientY - ly; lx = e.clientX; ly = e.clientY; apply();
  }});
  window.addEventListener('mouseup', function () {{ dragging = false; vp.classList.remove('dragging'); }});

  document.getElementById('zin').addEventListener('click', function () {{ zoomAt(VW/2, VH/2, 1.3); }});
  document.getElementById('zout').addEventListener('click', function () {{ zoomAt(VW/2, VH/2, 1/1.3); }});
  document.getElementById('zreset').addEventListener('click', function () {{ scale = MIN; tx = 0; ty = 0; apply(); }});

  apply();
}})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- 入口

def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _resolve_out_dir(ctx, trip: dict, out_dir: str | None) -> Path:
    root = Path(ctx.workspace.root)
    if out_dir:
        p = Path(out_dir)
        return p if p.is_absolute() else (root / p)
    d = (trip.get("meta") or {}).get("date") or _date.today().isoformat()
    return root / "workspace" / "trips" / str(d)


def _render(trip: dict, ctx, out_dir: str | None) -> dict:
    if not isinstance(trip, dict):
        return _fail("trip 必须是对象")
    if not _all_points(trip):
        return _fail("trip 里没有任何带坐标的点（spots/foods/activities 都为空）")

    w, h = DEFAULT_SIZE
    bounds = _bounds_of(trip)
    zoom = _fit_zoom(bounds, w, h)
    proj = project(trip, w, h, zoom)

    key = _read_key()
    if key:
        try:
            bg = _fetch_staticmap(key, proj["center"], zoom, w, h)
        except Exception as exc:  # noqa: BLE001 - 取图失败退回占位，不中断
            bg = _placeholder_png(w, h, zoom, proj["center"])
            bg_note = f"静态地图取图失败，已用占位底图：{exc}"
        else:
            bg_note = ""
    else:
        bg = _placeholder_png(w, h, zoom, proj["center"])
        bg_note = ""

    html = build_html(trip, base64.b64encode(bg).decode("ascii"), proj, bool(key))

    target = _resolve_out_dir(ctx, trip, out_dir)
    target.mkdir(parents=True, exist_ok=True)
    out = target / "index.html"
    out.write_text(html, encoding="utf-8")

    oob = _out_of_bounds(proj)
    result = _ok(
        path=str(out),
        spots=len(proj["dots"]),
        foods=len(proj["foods"]),
        activities=len(proj["activities"]),
        zoom=zoom,
        size=[w, h],
        bytes=out.stat().st_size,
        has_key=bool(key),
        open_hint=f"双击打开 {out}",
    )
    if bg_note:
        result["note"] = bg_note
    if oob:
        result["warn"] = f"以下行程点落在图外（可缩小 bounds 或降 zoom）：{', '.join(oob)}"
    off = []
    if proj.get("foods_off"):
        off.append(f"{proj['foods_off']} 家美食")
    if proj.get("acts_off"):
        off.append(f"{proj['acts_off']} 个活动")
    if off:
        result["note"] = (result.get("note", "") + f" 另有 {'、'.join(off)}在市区范围外未画到图上（行程单里仍有）。").strip()
    return result


# ---------------------------------------------------------------- 取点与路线

def _amap_get(url: str, params: dict) -> dict:
    """调高德 Web 服务接口，status!=1 时抛错。"""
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


def _split_loc(loc: str) -> tuple[float, float]:
    lng, lat = loc.split(",")
    return float(lng), float(lat)


def _parse_polyline(poly: str) -> list[list[float]]:
    pts = []
    for seg in (poly or "").split(";"):
        seg = seg.strip()
        if not seg:
            continue
        try:
            lng, lat = seg.split(",")
            pts.append([round(float(lng), 6), round(float(lat), 6)])
        except ValueError:
            continue
    return pts


def _seed(args: dict) -> dict:
    city = str(args.get("city") or "").strip()
    themes = args.get("themes") or []
    if not city:
        return _fail("缺少 city")
    if isinstance(themes, str):
        themes = [themes]
    if not themes:
        return _fail("缺少 themes（要搜索的主题词列表）")

    limit = int(args.get("limit") or 3)
    pois = []
    seen = set()
    closed_markers = ("暂停营业", "停业", "已关闭", "歇业", "装修中")
    for theme in themes:
        try:
            data = _amap_get(PLACE_URL, {
                "keywords": str(theme), "city": city, "citylimit": "true",
                "offset": str(min(limit, 25)), "page": "1", "extensions": "all"})
        except Exception as exc:  # noqa: BLE001 - 单个主题失败不影响其它
            pois.append({"theme": str(theme), "error": str(exc)})
            continue
        for p in (data.get("pois") or [])[:limit]:
            loc = p.get("location") or ""
            if "," not in loc:
                continue
            name = p.get("name") or ""
            if any(m in name for m in closed_markers):
                continue
            lng, lat = _split_loc(loc)
            key = (name, round(lng, 6), round(lat, 6))
            if key in seen:
                continue
            seen.add(key)
            biz = p.get("biz_ext") if isinstance(p.get("biz_ext"), dict) else {}
            pois.append({
                "theme": str(theme),
                "name": p.get("name"),
                "lng": lng, "lat": lat,
                "type": p.get("type"),
                "address": p.get("address") if isinstance(p.get("address"), str) else "",
                "opentime": biz.get("opentime2") or "",
                "tel": biz.get("tel") or "",
                "source": "amap.place.text",
            })
    return _ok(city=city, count=len(pois), pois=pois)


def _legs(args: dict) -> dict:
    points = args.get("points") or []
    mode = str(args.get("mode") or "walk").strip()
    if not isinstance(points, list) or len(points) < 2:
        return _fail("points 至少需要两个点")

    def fmt(pt):
        if isinstance(pt, dict):
            return f"{float(pt['lng']):.6f},{float(pt['lat']):.6f}"
        return f"{float(pt[0]):.6f},{float(pt[1]):.6f}"

    city = str(args.get("city") or "")
    legs = []
    for i in range(len(points) - 1):
        origin, dest = fmt(points[i]), fmt(points[i + 1])
        try:
            if mode == "walk":
                data = _amap_get(WALK_URL, {"origin": origin, "destination": dest})
                path = ((data.get("route") or {}).get("paths") or [{}])[0]
                minutes = round(int(path.get("duration") or 0) / 60)
                distance = int(path.get("distance") or 0)
                poly = []
                for step in path.get("steps") or []:
                    poly.extend(_parse_polyline(step.get("polyline") or ""))
            elif mode == "drive":
                data = _amap_get(DRIVE_URL, {"origin": origin, "destination": dest,
                                             "extensions": "all"})
                path = ((data.get("route") or {}).get("paths") or [{}])[0]
                minutes = round(int(path.get("duration") or 0) / 60)
                distance = int(path.get("distance") or 0)
                poly = []
                for step in path.get("steps") or []:
                    poly.extend(_parse_polyline(step.get("polyline") or ""))
            elif mode == "transit":
                data = _amap_get(TRANSIT_URL, {"origin": origin, "destination": dest,
                                               "city": city, "cityd": city})
                tr = ((data.get("route") or {}).get("transits") or [{}])[0]
                minutes = round(int(tr.get("duration") or 0) / 60)
                distance = int(tr.get("distance") or 0)
                poly = []
                for seg in tr.get("segments") or []:
                    walking = seg.get("walking") or {}
                    poly.extend(_parse_polyline(walking.get("polyline") or ""))
                    bus = seg.get("bus") or {}
                    # 一个 segment 里有多条可选公交线，只取第一条（推荐线），
                    # 否则多条线路的完整轨迹会叠成一团乱线
                    lines = bus.get("buslines") or []
                    if lines:
                        poly.extend(_parse_polyline(lines[0].get("polyline") or ""))
            else:
                return _fail(f"未知 mode: {mode}（walk/drive/transit）")
        except Exception as exc:  # noqa: BLE001 - 单段失败记下来继续
            legs.append({"from_index": i, "to_index": i + 1, "mode": mode, "error": str(exc)})
            continue
        # 折线首尾对齐到真实起终点：公交/步行路径的起止是站点，不是景点，
        # 不补的话折线跟景点圆点断开
        def _pt(pt):
            if isinstance(pt, dict):
                return [round(float(pt["lng"]), 6), round(float(pt["lat"]), 6)]
            return [round(float(pt[0]), 6), round(float(pt[1]), 6)]
        start_ll, end_ll = _pt(points[i]), _pt(points[i + 1])
        if poly:
            if poly[0] != start_ll:
                poly.insert(0, start_ll)
            if poly[-1] != end_ll:
                poly.append(end_ll)
        else:
            poly = [start_ll, end_ll]
        legs.append({
            "from_index": i, "to_index": i + 1, "mode": mode,
            "minutes": minutes, "distance": distance,
            "polyline": poly,
        })
    return _ok(mode=mode, count=len(legs), legs=legs)


def execute(tool_name: str, args: dict, ctx) -> dict:
    if tool_name == "trip_render_map":
        return _render(args.get("trip") or {}, ctx, args.get("out_dir"))
    if tool_name == "trip_plan_seed":
        return _seed(args)
    if tool_name == "trip_route_legs":
        return _legs(args)
    return _fail(f"未知工具: {tool_name}")
