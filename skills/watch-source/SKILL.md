---
name: watch-source
description: 当用户要求持续关注某个网站、栏目或话题（有新消息就告诉他/推给他）时使用，把它登记成信息源而不是日程
---

# 信息源订阅

「提醒我周五交材料」是日程，用 `schedule_add`。
「帮我盯着 XX 网站，有新消息告诉我」是订阅，用 `watch_add`。
判断看有没有具体要做的事和时间点，不要看字面里有没有「关注」。

## 登记信息源

1. 找到会持续更新的列表页 URL，不是单篇文章。高校/公司站点一般是
   `/xxx/list.htm`、`/news/`、`/notice/` 这种栏目页。
2. 先抓一次看结构，确认标题和链接能解析：

```bash
python cortexia-ai.py proactive watch --dry-run
```

或直接调用工具 `watch_scan` 验证。

3. 调 `watch_add`，填 `name`、`url`、`topics`。
   - `topics` 写用户真正关心的词，用来让 LLM 筛条目。
   - 列表页混着导航链接时，用 `url_include` 只留正文，例如
     `/c\\d+a\\d+/page\\.htm`。
   - 标题需要收窄时用 `include` 正则。
   - 页面是 JS 渲染、静态抓不到链接时设 `render: true`。

## 常见站点结构

高校 CMS 列表项通常是：

```html
<a href="/2026/0912/c22276a401455/page.htm">
  <div class="tit">标题</div>
  <div class="desc">摘要</div>
  <div class="date">2026-09</div>
</a>
```

`cortexia_watch` 会按 `tit/desc/date/time` 这些 class 拆字段；
没有这些 class 时退回取整个 `<a>` 的文本。

## 推送怎么走

- 按 `interval_hours` 定期扫描，新条目经 LLM 按 `topics` 筛选后进 `pending`
- 每日摘要默认关闭（`watch.digest_enabled`，默认 false）；打开后才在 `watch.digest_at`
  （默认 18:30）汇总成一条「信息摘要」进 outbox，去重键 `digest:<日期>`
- 关闭时新内容留在 `watch_state.json`，用 `watch_scan` 或 `proactive watch` 查看
- 企业微信和桌面通知各自拉队列，互不影响

## 排查

- 扫不到条目：`watch_scan` 看 `stats.scanned/new/kept`，先确认 URL 和
  `url_include` 是否把内容过滤掉了
- 有新增但没推送：`proactive outbox` 看队列，确认没进静默时段、没超日配额
- 连续抓取失败 3 次会静音 24 小时，看 `watch_state.json` 的 `muted_until`
- 改 `tools.py` 需要重启后端，改 `watch_sources.json` 立即生效

最后校验: 2026-12-10
