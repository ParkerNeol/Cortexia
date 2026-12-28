"""
HTML 报告渲染模块：将检测结果渲染为自包含的 HTML 审计报告，
带风险等级色标与异常明细表，无需外部依赖，可直接在浏览器打开。
"""
import html
from typing import Dict


_VERDICT_COLOR = {
    "高风险": "#e74c3c",
    "可疑": "#f39c12",
    "可信": "#2ecc71",
}

_CATEGORY_LABEL = {
    "frequency_anomaly": "频率异常",
    "response_time_anomaly": "响应时间异常",
    "parameter_distribution_anomaly": "参数分布异常",
    "status_code_anomaly": "状态码异常",
    "user_agent_anomaly": "User-Agent 异常",
    "ip_behavior_anomaly": "IP 行为异常",
    "baseline_deviation": "行为基线偏离",
    "path_injection": "路径注入/遍历",
    "method_anomaly": "请求方法滥用",
    "login_bruteforce": "登录爆破/撞库",
    "scanning_anomaly": "接口扫描/枚举",
}


def _first(d: Dict, *keys, default="-"):
    """按优先级取第一个存在且非空的字段。"""
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return default


def _esc(text) -> str:
    return html.escape(str(text))


def render_html_report(results: Dict, html_path: str, generated_at: str) -> str:
    """渲染 HTML 报告并写入文件，返回文件路径。"""
    # ---- 总览统计 ----
    detection_results = {k: v for k, v in results.items() if k != "risk_summary"}
    total_anomalies = sum(len(v) for v in detection_results.values())
    active_types = sum(1 for v in detection_results.values() if v)

    risk_summary = results.get("risk_summary", {})
    flagged_ips = risk_summary.get("total_ips_flagged", 0)
    assessments = risk_summary.get("risk_assessments", [])
    high_risk = sum(1 for a in assessments if a.get("verdict") == "高风险")

    # ---- 风险评估卡片 ----
    risk_cards = []
    for a in assessments:
        color = _VERDICT_COLOR.get(a.get("verdict", "可信"), "#95a5a6")
        types = "、".join(
            _CATEGORY_LABEL.get(t, t) for t in a.get("anomaly_types", [])
        )
        risk_cards.append(
            f"""
            <div class="risk-card" style="border-left:6px solid {color}">
              <div class="risk-head">
                <span class="risk-ip">{_esc(a.get('ip'))}</span>
                <span class="risk-verdict" style="background:{color}">{_esc(a.get('verdict'))}</span>
              </div>
              <div class="risk-score">风险分 <strong>{a.get('risk_score')}</strong></div>
              <div class="risk-meta">
                <span>异常数：{a.get('anomaly_count')}</span>
                <span>平均置信度：{a.get('avg_confidence')}</span>
              </div>
              <div class="risk-types">命中类型：{_esc(types)}</div>
            </div>"""
        )
    risk_cards_html = "\n".join(risk_cards) if risk_cards else "<p class='empty'>无标记来源</p>"

    # ---- 异常明细表 ----
    sections = []
    for category, anomalies in detection_results.items():
        if not anomalies:
            continue
        label = _CATEGORY_LABEL.get(category, category)
        rows = []
        for a in anomalies:
            rows.append(
                f"""
                <tr>
                  <td>{_esc(_first(a, 'timestamp', 'window_start'))}</td>
                  <td>{_esc(_first(a, 'method'))}</td>
                  <td>{_esc(_first(a, 'path'))}</td>
                  <td>{_esc(_first(a, 'ip', 'source_ip'))}</td>
                  <td>{_esc(_first(a, 'message'))}</td>
                  <td>{a.get('confidence', '-')}</td>
                </tr>"""
            )
        rows_html = "\n".join(rows)
        sections.append(
            f"""
            <section class="detail">
              <h3>{_esc(label)} <span class="count">({len(anomalies)})</span></h3>
              <table>
                <thead>
                  <tr><th>时间</th><th>方法</th><th>路径</th><th>来源 IP</th><th>说明</th><th>置信度</th></tr>
                </thead>
                <tbody>{rows_html}</tbody>
              </table>
            </section>"""
        )
    sections_html = "\n".join(sections) if sections else "<p class='empty'>无异常明细</p>"

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>接口测谎仪3.0 · 审计报告</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Segoe UI", "Microsoft YaHei", sans-serif; margin: 0; background:#f4f6f8; color:#2c3e50; }}
  .wrap {{ max-width: 960px; margin: 0 auto; padding: 32px 24px; }}
  h1 {{ font-size: 24px; margin: 0 0 4px; }}
  .meta {{ color:#7f8c8d; font-size: 13px; margin-bottom: 24px; }}
  .cards {{ display:flex; gap:16px; flex-wrap:wrap; margin-bottom:28px; }}
  .stat {{ flex:1; min-width:140px; background:#fff; border-radius:10px; padding:18px 20px; box-shadow:0 1px 4px rgba(0,0,0,.06); }}
  .stat .num {{ font-size:28px; font-weight:700; }}
  .stat .lbl {{ font-size:13px; color:#7f8c8d; margin-top:2px; }}
  h2 {{ font-size:17px; margin:28px 0 12px; border-bottom:2px solid #ecf0f1; padding-bottom:8px; }}
  .risk-grid {{ display:grid; gap:14px; }}
  .risk-card {{ background:#fff; border-radius:10px; padding:16px 18px; box-shadow:0 1px 4px rgba(0,0,0,.06); }}
  .risk-head {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; }}
  .risk-ip {{ font-weight:600; font-size:15px; }}
  .risk-verdict {{ color:#fff; font-size:12px; padding:3px 12px; border-radius:20px; }}
  .risk-score {{ font-size:14px; margin-bottom:6px; }}
  .risk-meta {{ display:flex; gap:18px; font-size:13px; color:#566573; margin-bottom:4px; }}
  .risk-types {{ font-size:13px; color:#7f8c8d; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border-radius:10px; overflow:hidden; box-shadow:0 1px 4px rgba(0,0,0,.06); font-size:13px; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid #ecf0f1; }}
  th {{ background:#f8f9fa; color:#566573; font-weight:600; }}
  .count {{ color:#7f8c8d; font-weight:400; font-size:14px; }}
  .empty {{ color:#7f8c8d; background:#fff; padding:16px; border-radius:10px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>接口测谎仪3.0 · 审计报告</h1>
  <div class="meta">生成时间：{_esc(generated_at)}</div>

  <div class="cards">
    <div class="stat"><div class="num">{total_anomalies}</div><div class="lbl">异常总数</div></div>
    <div class="stat"><div class="num">{active_types}</div><div class="lbl">命中类型数</div></div>
    <div class="stat"><div class="num">{flagged_ips}</div><div class="lbl">标记来源 IP</div></div>
    <div class="stat"><div class="num" style="color:{_VERDICT_COLOR['高风险']}">{high_risk}</div><div class="lbl">高风险来源</div></div>
  </div>

  <h2>风险评估</h2>
  <div class="risk-grid">{risk_cards_html}</div>

  <h2>异常明细</h2>
  {sections_html}
</div>
</body>
</html>"""

    with open(html_path, "w", encoding="utf-8") as f:
        f.write(page)
    return html_path
