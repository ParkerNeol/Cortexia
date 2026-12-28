---
name: api-audit
description: 当用户要审计接口访问日志、排查爬虫/刷接口/路径注入/登录爆破/接口扫描，或给某个日志生成检测规则建议时使用。底层是接口测谎仪3.0 内核（cortexia_api_audit）。
---

# 接口行为审计（api-audit）

读接口访问日志，识别异常调用行为并按来源 IP 给出风险评级。不是防火墙，是「可信度评分员」。

## 什么时候用

- 用户给一份接口日志（nginx/apache 的 access.log，或每行一个 JSON 的日志），问有没有异常、有没有爬虫、有没有被攻击。
- 用户想给某个接口做行为基线，先看看真实的只读接口/登录接口和接口画像。
- 排查安全事件：频率暴涨、SQL 注入/目录穿越、登录爆破、大量 404/403 扫描。

不要用网页搜索或 curl 去查——直接用这两个工具。

## 工具

| 工具 | 作用 | 落盘 |
|------|------|------|
| `api_audit_run` | 跑 11 类检测 → 风险评级 + JSON/HTML 报告 + 告警文件 | 是（可 write_reports=false 关掉） |
| `api_audit_suggest` | 生成配置建议：建议的只读/登录接口 + 每个接口画像 | 否（只读） |

日志路径用工作区相对路径或绝对路径都行。默认报告落在 `.cortexia/api_audit/reports`，告警在 `.cortexia/api_audit/alerts`。

## 支持的日志格式

- JSON Lines：每行一个对象，含 timestamp/method/path/ip/user_agent/status_code/response_time_ms 等标准字段。
- Nginx / Apache Combined：标准 Web 访问日志。Combined 不含响应时间和请求体大小，相关检测自动跳过。

无法解析的行会被跳过，结果里有 `skipped_lines`。

## 怎么读结果

`api_audit_run` 返回：`entries`（有效行）、`total_anomalies`（异常总数）、`flagged_ips`（被标记来源数）、`high_risk` / `suspicious`（按风险分排序的来源列表，含 risk_score、anomaly_types、avg_confidence）、`reports`（json/html/alerts 路径）。

给用户汇报时：先给总数和被标记来源，再点名高风险 IP 及其命中类型和建议动作。风险评级口径：可信 < 0.3，可疑 0.3–0.6，高风险 > 0.6（可在配置里改权重与阈值）。

## 校准规则

`api_audit_suggest` 先看真实使用方式，把建议的只读接口（全程 GET/HEAD 且成功率高）、登录接口（出现过 401/403）写进自定义配置再跑 `api_audit_run`。建议结果仅供人工审核，不自动信任任何来源 IP/UA。

## 常见失败

- 日志格式不认识 → 返回空/大量 skipped，先确认是 JSON Lines 还是 Combined。
- 自定义配置读取失败 → 需要 PyYAML；内嵌默认配置不需要。
- 报告目录写不进去 → 显式传 output_dir 到一个可写目录。

最后校验: 2026-12-28
