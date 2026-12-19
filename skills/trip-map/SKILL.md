---
name: trip-map
description: 当用户要做一日游/多日游行程规划并想要一张地图页面时使用，按取点→算路线→渲染 index.html 三步走
---

# 行程地图（map-trip 插件）

三个工具按顺序调，不要跳步。全程不需要人填坐标。

## 第 1 步：取候选点

```
trip_plan_seed(city="天津", themes=["古文化街","五大道","意式风情区","瓷房子","天津之眼"], limit=2)
```

- `themes` 是用户想去的主题/景点名，一次给全
- `limit` 控制每个主题取几个，默认 3。取 2 通常够，多了会混进公交站、停车场
- 返回 `pois` 列表，每项含 `name/lng/lat/type/address/opentime`
- 同名地点会重复出现（景点 + 附近车站），**自己按 `type` 筛掉交通设施类**，只留景点/街区

## 第 2 步：排顺序 + 算路线

先按地理邻近把候选压成 5-7 个点排好顺序，再：

```
trip_route_legs(points=[{lng,lat},{lng,lat},...], mode="walk", city="天津")
```

- `points` 必须是有序的，相邻两点算一段
- `mode`：`walk` 步行 / `drive` 驾车 / `transit` 公交地铁（transit 必填 `city`）
- 返回 `legs`，每段含 `minutes/distance/polyline`
- 单段失败会带 `error` 字段，跳过那一段继续

## 第 3 步：渲染页面

把前两步拼成 trip JSON 交给 `trip_render_map`：

```json
{
  "meta": {
    "title": "天津一日游 · 2027-01-01", "date": "2027-01-01", "weekday": "周五",
    "origin": {"name": "出发地", "lng": 117.354, "lat": 39.118},
    "weather": {"text": "晴", "temp": "-3~5℃"},
    "bounds": {"minLng": ..., "maxLng": ..., "minLat": ..., "maxLat": ...}
  },
  "spots": [
    {"id": "s1", "name": "古文化街", "lng": 117.192, "lat": 39.144,
     "arrive": "09:30", "stay": "90min", "kind": "景点", "note": "9 点后开"}
  ],
  "legs": [
    {"from": "s1", "to": "s2", "mode": "walk", "minutes": 18,
     "polyline": [[117.192,39.144],[117.205,39.142]]}
  ],
  "tips": ["元旦人流集中，建议 9 点前到"]
}
```

- `bounds` 可以省略，渲染器会从 spots 自动算
- `legs` 的 `from/to` 用 spots 的 `id`，`polyline` 直接贴 `trip_route_legs` 返回的
- 返回 `{path, spots, zoom, bytes, open_hint}`，把 `path` 交给用户，双击打开

## 注意事项

- **坐标全是 GCJ-02**，高德返回的直接用，别转 WGS84
- **zoom 自动算**，不用手填；返回里有 `warn` 说明有点落在图外，缩小 bounds 或减点
- **没 Key 也能跑**，底图是占位网格，圆点折线照画。Key 在 `.cortexia/config.json` 的 `amap.webservice_key`
- **营业时间/门票写来源**，查不到写「未查到」，别编
- **放假安排没核实前**，页面写「按当天规划，具体以官方通知为准」

## 常见失败

- `高德接口拒绝：INVALID_USER_KEY` → Key 没配或过期，检查 config
- `amap_rejected: 静态地图返回非图片` → 静态地图额度用完或 Key 无静态图权限
- 圆点全挤在一起 → bounds 给太小，或 zoom 被顶到上限，检查坐标是否录错

最后校验: 2026-11-29
