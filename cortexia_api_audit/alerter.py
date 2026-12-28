"""
告警模块：对高风险与可疑来源输出醒目告警，并落盘告警记录，
支撑运维场景下的即时处置。

控制台使用 ASCII 标记（[ALERT]/[WARN]）以避免终端编码问题，
告警文件记录需立即处置的来源、命中类型与建议动作。
"""
import json
import os
import urllib.request
from datetime import datetime
from typing import Dict, List


_VERDICT_ACTION = {
    "高风险": "立即核查来源并考虑阻断",
    "可疑": "持续观察，必要时人工复核",
    "可信": "无需处置",
}


def _format_line(verdict: str, a: Dict) -> str:
    types = "、".join(a.get("anomaly_types", []))
    return (
        f"[{verdict}] 来源 {a.get('ip')}  风险分={a.get('risk_score')}  "
        f"异常数={a.get('anomaly_count')}  命中: {types}"
    )


def _post_webhook(webhook_url: str, payload: Dict, timeout: int = 5) -> bool:
    """
    将告警以 JSON POST 到 webhook；网络异常或非 2xx 仅打印提示，不中断主流程。
    """
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                print(f"⚠️ webhook 返回非 2xx 状态码: {resp.status}")
            return ok
    except Exception as exc:  # 网络故障不拖垮检测流程
        print(f"⚠️ webhook 推送失败: {exc}")
        return False


def emit_alerts(results: Dict, alert_dir: str = "alerts", webhook_url: str = "") -> str:
    """
    输出告警：控制台打印 + 落盘告警文件 + 可选 webhook 推送。返回告警文件路径。
    仅对高风险、可疑来源告警，可信来源不产生告警。
    """
    risk_summary = results.get("risk_summary", {})
    assessments = risk_summary.get("risk_assessments", [])

    high = [a for a in assessments if a.get("verdict") == "高风险"]
    suspicious = [a for a in assessments if a.get("verdict") == "可疑"]

    if not high and not suspicious:
        print("[OK] 无高风险或可疑来源，无需告警")
        return ""

    # 控制台醒目告警
    for a in high:
        print("[ALERT] " + _format_line("高风险", a))
        print(f"        建议: {_VERDICT_ACTION['高风险']}")
    for a in suspicious:
        print("[WARN]  " + _format_line("可疑", a))
        print(f"        建议: {_VERDICT_ACTION['可疑']}")

    # 落盘告警文件
    os.makedirs(alert_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    alert_path = os.path.join(alert_dir, f"alerts_{ts}.txt")

    lines = [
        f"接口测谎仪3.0 告警记录  生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"高风险来源: {len(high)}  可疑来源: {len(suspicious)}",
        "=" * 60,
    ]
    for a in high:
        lines.append(_format_line("高风险", a))
        lines.append(f"  建议动作: {_VERDICT_ACTION['高风险']}")
    for a in suspicious:
        lines.append(_format_line("可疑", a))
        lines.append(f"  建议动作: {_VERDICT_ACTION['可疑']}")

    with open(alert_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"📁 告警记录: {alert_path}")

    # 可选 webhook 推送（配置了 alert_webhook 才发送）
    if webhook_url:
        payload = {
            "event": "interface_liar_detector_alert",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "high_risk": high,
            "suspicious": suspicious,
        }
        if _post_webhook(webhook_url, payload):
            print(f"📡 webhook 已推送: {webhook_url}")
    return alert_path
