---
name: schedule
description: 当用户要查看、新增、改期或取消日程/提醒，或要导入/查看课程表时使用，含日期时间格式、合并规则和提醒槽位排查
---

# 日程与提醒

日程数据在 `memory/schedule/events.json`，提醒由 `cortexia_proactive_daemon` 按槽位出队推送。

## 两条路径，别搞混

1. 后台自动抽取：每次聊完，API 会用 LLM 从对话里抽事件静默落库。
   用户只是说「晚点提醒我」「记一下明天要干嘛」时，**不需要你动手**，也不要去读源码或用 shell 验证。
2. 工具直连：只有用户明确要「看看我最近有什么安排」「把 X 改到几点」「取消那个提醒」时，
   才调用 `schedule_list` / `schedule_add` / `schedule_cancel`。

## 工具

- `schedule_list`: 参数 `days`（默认 14）。返回未来日程的 id/title/start/status/remind_minutes。
- `schedule_add`: 参数 `title`（必须）、`date`（YYYY-MM-DD，必须）、`time`（HH:MM，可空=全天）、
  `remind_minutes`（提前几分钟，数组，可空）、`place`（可空）、`city`（条件提醒查天气用）、
  `condition`（条件提醒，见下）。同标题、同一天（±1 天内相似）会自动合并更新，不会重复建。
- `schedule_cancel`: 参数 `query`，按标题相似度取消最近匹配的 active 日程。

## 条件提醒（天气）

用户说「如果/要是明天下雨就提醒我带伞」这类**带条件**的提醒时，用 `schedule_add` 并带
`condition`：`{"trigger": "rain", "message": "出门带伞"}`。`trigger` 取 rain/snow/precip/
wind/cold/hot/fog；`date` 填条件针对的那天，`city` 填城市（用户常驻城市可省略，有默认）。
守护进程当天会查天气，**命中才推**，不命中不打扰。不要自己先查一次天气再决定建不建——
条件要存下来，天气会变，当天再判断。

## 课程表

- `course_import`: 用户发课程表文件（Excel/Word，说「这是我的课程表」）或口头报课时后调用。
  参数 `courses` 是结构化课程数组，每项必填 `name`/`weekday`(1-7，周一=1)/`start`/`end`(HH:MM)，
  选填 `weeks`（周次列表如 [1,3,5]，整学期不填）、`pattern`（all/odd 单周/even 双周，weeks 不填时用）、
  `place`、`teacher`。附件原文先用 read_file 或对话里的附件内容看，列含义看表头，不要按固定列位猜。
  `semester_start`（开学日期 YYYY-MM-DD）有把握才填；解析尽量全，坏的字段宁可留空也不编造。
- `course_list`: 查看已存课程表。`course_clear`: 清空重导（学期结束或课表改版时）。

## 日期时间

- 日期一律 `YYYY-MM-DD`。用户说「明天」就换算成明天的具体日期，不要传中文。
- 钟点用 24 小时制 `HH:MM`。没提时间就不填，建成全天事件。
- 用户说「晚上」这类模糊时间，按常识给一个钟点（如 20:00），并在回复里说明。

## 提醒槽位

有钟点的事件默认在 T-120、T-30 和前一天 20:00 提醒；全天事件在前一天 20:00。
想准点提醒要显式传 `remind_minutes`（如 `[0]` 或 `[10]`），默认规则不会在事件当下触发。

## 常见失败

- `schedule_add` 返回 rejected：日期早于昨天，或标题为空，或置信度规则没满足。
  改成合法日期/更明确的标题再试，不要把同一件事反复重试。
- `schedule_cancel` 找不到：标题差太远。先用 `schedule_list` 拿准确标题再取消。
- 不要为了「验证提醒逻辑」去读 `cortexia_schedule.py` 或跑守护进程；投递是否成功由守护进程负责，
  你只需要确认事件已创建（返回的 event 里 status=active）。

最后校验: 2026-12-11
