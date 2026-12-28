"""
风险聚合模块：将各检测器产出的零散异常按来源 IP 汇总，
计算综合风险分与可信度评级，让报告从"一堆告警"升级为"可决策的评级"。
"""
from typing import Dict, List
from collections import defaultdict


def _extract_ip(anomaly: Dict) -> str:
    """从异常记录中提取来源 IP，兼容 ip / source_ip 字段。"""
    return anomaly.get("ip") or anomaly.get("source_ip") or "unknown"


_DEFAULT_WEIGHTS = {"anomaly_count": 0.4, "type_diversity": 0.3, "avg_confidence": 0.3}
_DEFAULT_THRESHOLDS = {"suspicious": 0.3, "high": 0.6}


def _verdict(risk_score: float, thresholds: Dict = None) -> str:
    """根据风险分与评级阈值给出可信度评级。"""
    t = thresholds or _DEFAULT_THRESHOLDS
    if risk_score < t.get("suspicious", 0.3):
        return "可信"
    elif risk_score < t.get("high", 0.6):
        return "可疑"
    return "高风险"


def aggregate_risk(results: Dict, config: Dict = None) -> Dict:
    """
    按来源 IP 聚合所有异常，计算综合风险分与可信度评级。

    风险分 = 加权求和 / 权重总和，默认权重：
      0.4 * 异常数归一化 + 0.3 * 类型多样性 + 0.3 * 平均置信度
      - 异常数归一化：min(异常数 / 5, 1)，异常越多风险越高
      - 类型多样性：命中的异常类型数 / 总类型数，多维交叉印证风险更高
      - 平均置信度：该 IP 下所有异常的平均置信度

    权重与评级阈值可通过 config 中的 risk_score_weights /
    risk_verdict_thresholds 覆盖（权重自动归一化）。
    """
    config = config or {}
    weights = dict(_DEFAULT_WEIGHTS)
    weights.update(config.get("risk_score_weights") or {})
    thresholds = dict(_DEFAULT_THRESHOLDS)
    thresholds.update(config.get("risk_verdict_thresholds") or {})
    total_weight = (
        weights["anomaly_count"] + weights["type_diversity"] + weights["avg_confidence"]
    )
    if total_weight <= 0:
        weights = dict(_DEFAULT_WEIGHTS)
        total_weight = 1.0

    ip_anomalies = defaultdict(list)

    for category, anomalies in results.items():
        if category == "risk_summary":
            continue
        if not anomalies:
            continue
        for a in anomalies:
            ip = _extract_ip(a)
            ip_anomalies[ip].append({
                "category": category,
                "confidence": a.get("confidence", 0.5),
                "message": a.get("message", ""),
            })

    active_categories = sum(1 for v in results.values() if v)
    summaries = []

    for ip, items in ip_anomalies.items():
        count = len(items)
        types = sorted(set(it["category"] for it in items))
        type_diversity = len(types) / active_categories if active_categories else 0.0
        avg_conf = sum(it["confidence"] for it in items) / count

        weighted = (
            weights["anomaly_count"] * min(count / 5.0, 1.0)
            + weights["type_diversity"] * type_diversity
            + weights["avg_confidence"] * avg_conf
        )
        risk_score = round(min(weighted / total_weight, 1.0), 2)

        summaries.append({
            "ip": ip,
            "anomaly_count": count,
            "anomaly_types": types,
            "avg_confidence": round(avg_conf, 2),
            "risk_score": risk_score,
            "verdict": _verdict(risk_score, thresholds),
        })

    # 风险分从高到低排序，可疑来源排前面
    summaries.sort(key=lambda x: x["risk_score"], reverse=True)

    return {
        "total_ips_flagged": len(summaries),
        "risk_assessments": summaries,
    }
