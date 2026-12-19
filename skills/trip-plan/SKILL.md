---
name: trip-plan
description: 当用户要做一日游/多日游行程规划、问去哪吃去哪玩、或要一份地图+行程单时使用，先问清需求再调工具产出 markdown 行程单和地图页
---

# 行程规划（trip-map + trip-research 插件）

## 铁律：先问后做

用户说「我想元旦去天津玩」这类模糊需求时，**不要直接调工具**。先问清下面这些，一次问完，问完再动手。问题越具体越显专业。

### 必问清单

1. **时间**：哪天？几天？几点出发、几点必须回？
2. **人数**：几个人？有没有老人小孩？走不动路吗？
3. **出发地**：从哪出发？（决定第一段交通）
4. **交通**：地铁/公交/打车/自驾/步行？能接受单程多久？
5. **预算**：人均餐饮预算？门票预算？总预算？
6. **口味**：想吃什么？（本地特色/网红店/老字号）忌口？要不要正餐还是小吃为主？
7. **兴趣**：重点玩什么？（历史/建筑/博物馆/夜景/购物/演出）
8. **强度**：一天几个点？能走多久？要不要留休息时间？
9. **必去/必吃**：有没有非去不可的地方、非吃不可的东西？
10. **特殊**：要不要坐游船/看演出？有没有预约要求？天气敏感吗？

问完把答案整理成一句确认：「我按 X 人、Y 时间、Z 交通、预算 W 来排，对吗？」

## 工具调用顺序

### 第 1 步：取点

```
trip_plan_seed(city, themes=[景点名...], limit=2)   # 景点
food_search(city, keywords=[美食名...], limit=5, min_rating=4.0)  # 美食
activity_search(city, keywords=[活动名...], limit=3)  # 活动
```

- `food_search` 返回店名/地址/坐标/人均/评分/营业时间，**按评分和人均筛**
- `activity_search` 返回场所，游船/演出这类只有场所没有场次

### 第 2 步：补攻略（按需）

高德给不了「哪家好吃」「游船几点开」，用：

```
web_research(query="天津灌汤包哪家好吃", max_results=5)  # 百度搜，返回标题/链接/摘要
fetch_page(url, max_chars=8000)  # 读详情页正文
```

- `web_research` 用百度，中文长尾词效果好
- 摘要里常直接有答案（人均、推荐菜、评价），够用就别再 fetch_page
- 拿到的链接**要交给用户**，标「来自网络攻略，仅供参考」

### 第 3 步：排顺序算路线

```
trip_route_legs(points=[{lng,lat},...], mode="walk"|"transit"|"drive", city)
```

- 用户说地铁出行就 `mode="transit"`，返回线路名、上下车站、步行段
- 按地理邻近排顺序，别让用户来回跑

### 第 4 步：产出两份交付物

**markdown 行程单**：
```
trip_brief(trip={meta, spots, legs, foods, activities, tips}, out_dir)
```

**地图页**：
```
trip_render_map(trip={同上}, out_dir)  # 同目录，产出 index.html
```

两份用同一个 `out_dir`，如 `workspace/trips/2027-01-01/`。

## trip JSON 结构

```json
{
  "meta": {"title","date","weekday","origin":{"name","lng","lat"},
           "weather":{"text","temp"},"bounds":{可选}},
  "spots": [{"id","name","lng","lat","arrive","stay","kind","note"}],
  "legs": [{"from":"s1","to":"s2","mode","minutes","distance","polyline":[[lng,lat]]}],
  "foods": [{"name","lng","lat","theme","cost","rating","opentime","address"}],
  "activities": [{"name","lng","lat","opentime","address","link"}],
  "tips": ["注意事项"]
}
```

- `foods`/`activities` 直接把搜索结果的 `items` 贴进去
- `bounds` 可省，渲染器从所有点自动算
- `legs.polyline` 贴 `trip_route_legs` 返回的

## 地图图层

- 蓝色编号圆点 = 行程点
- 橙色小圆 = 美食
- 紫色小方块 = 活动

## 注意事项

- 坐标全是 GCJ-02，高德返回的直接用
- 营业时间/场次/门票**查不到就写「未查到」**，别编
- 放假安排没核实前写「以官方通知为准」
- 地铁「左门右门下车」「几点人多」高德没有，别硬编，写「未查到」
- 渲染返回 `warn` 说明有点在图外，减点或缩 bounds

## 常见失败

- `高德接口拒绝：INVALID_USER_KEY` → config 里 Key 失效
- `web_research 搜索失败` → Playwright/Chromium 没装，或网络问题
- 美食活动点全在图外 → bounds 太小，检查坐标

最后校验: 2026-11-29
