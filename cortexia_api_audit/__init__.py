"""cortexia_api_audit — 接口行为审计引擎（接口测谎仪3.0 内核）

把「接口测谎仪3.0」的 Python 检测引擎接进 Cortexia：读接口访问日志
（JSON Lines / Nginx-Apache Combined），跑 11 个检测器，按来源 IP 聚合
风险评级，可产出 JSON/HTML 报告与告警文件。

对外只暴露两个高层函数，供 plugins/api-audit 调用：

    analyze_log(log_path, config=None, output_dir=None, alert_dir=None,
                write_reports=True) -> dict
    suggest_log(log_path, config=None) -> dict

核心逻辑全部复用本包内的 parser/scoring/reporter/alerter/advisor/engine，
不要在这里重写检测规则。配置默认值内嵌在 DEFAULT_CONFIG，可直接用 yaml
文件覆盖（PyYAML 缺失时只能走内嵌默认值）。
"""

from __future__ import annotations

import copy
import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime
from typing import Dict, Optional

from . import advisor, alerter, engine, reporter, scoring

DEFAULT_CONFIG: Dict = {
    # 行为阈值
    "max_calls_per_second": 10,
    "min_response_time_ms": 50,
    "max_response_time_ms": 2000,
    "min_baseline_samples": 5,
    # 白名单
    "allowed_ips": ["192.168.1.1", "10.0.0.5"],
    "allowed_user_agents": [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Python-HTTPClient",
    ],
    # 只读接口 / 登录接口 / 扫描检测
    "readonly_paths": ["/api/user/profile", "/api/data/feed", "/api/order/list"],
    "login_paths": ["/api/login"],
    "max_login_failures": 5,
    "scan_status_codes": [404, 403],
    "scan_distinct_paths_threshold": 5,
    # 检测规则开关
    "enable_frequency_anomaly": True,
    "enable_parameter_distribution_anomaly": True,
    "enable_response_time_anomaly": True,
    "enable_status_code_anomaly": True,
    "enable_user_agent_anomaly": True,
    "enable_ip_behavior_anomaly": True,
    "enable_baseline_deviation": True,
    "enable_path_injection": True,
    "enable_method_anomaly": True,
    "enable_login_bruteforce": True,
    "enable_scanning_anomaly": True,
    # 风险评分
    "risk_score_weights": {"anomaly_count": 0.4, "type_diversity": 0.3, "avg_confidence": 0.3},
    "risk_verdict_thresholds": {"suspicious": 0.3, "high": 0.6},
    # 输出
    "output_dir": "reports/",
    "alert_dir": "alerts/",
    "alert_webhook": "",
    "watch_window_seconds": 60,
}


def load_config(config_path: Optional[str] = None) -> Dict:
    """返回配置字典：内嵌默认值 +（可选）yaml 文件覆盖。"""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not config_path:
        return cfg
    try:
        import yaml  # 延迟导入，缺 PyYAML 时不拖垮默认路径
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取自定义配置需要 PyYAML: {exc}") from exc
    with open(config_path, "r", encoding="utf-8") as f:
        loaded = yaml.safe_load(f) or {}
    if isinstance(loaded, dict):
        cfg.update(loaded)
    return cfg


def _count_anomalies(results: Dict) -> int:
    return sum(len(v) for k, v in results.items() if k != "risk_summary")


def analyze_log(
    log_path: str,
    config: Optional[Dict] = None,
    output_dir: Optional[str] = None,
    alert_dir: Optional[str] = None,
    write_reports: bool = True,
) -> Dict:
    """单次全量分析一个日志文件。

    返回精简摘要字典；write_reports=True 时同时落盘 JSON/HTML 报告与告警文件。
    """
    if not os.path.isfile(log_path):
        raise FileNotFoundError(f"日志文件不存在: {log_path}")
    cfg = dict(DEFAULT_CONFIG if config is None else config)
    if output_dir:
        cfg["output_dir"] = output_dir
    if alert_dir:
        cfg["alert_dir"] = alert_dir

    entries, skipped = engine._load_all_entries(log_path)
    results = engine._run_detectors(entries, cfg)
    results["risk_summary"] = scoring.aggregate_risk(results, cfg)
    total = _count_anomalies(results)

    paths = {"json": "", "html": "", "alerts": ""}
    if write_reports:
        odir = cfg.get("output_dir") or "reports/"
        os.makedirs(odir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        json_path = os.path.join(odir, f"report_{ts}.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        html_path = json_path[:-5] + ".html"
        reporter.render_html_report(
            results, html_path, datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        # emit_alerts 会往 stdout 打印告警，这里静音，只保留落盘副作用
        with redirect_stdout(io.StringIO()):
            alert_path = alerter.emit_alerts(
                results, cfg.get("alert_dir") or "alerts/", cfg.get("alert_webhook", "")
            )
        paths = {"json": json_path, "html": html_path, "alerts": alert_path or ""}

    assessments = results["risk_summary"].get("risk_assessments", [])
    flagged = [a for a in assessments if a.get("verdict") in ("高风险", "可疑")]
    return {
        "ok": True,
        "log": log_path,
        "entries": len(entries),
        "skipped_lines": skipped,
        "total_anomalies": total,
        "flagged_ips": results["risk_summary"].get("total_ips_flagged", 0),
        "high_risk": [a for a in assessments if a.get("verdict") == "高风险"],
        "suspicious": [a for a in assessments if a.get("verdict") == "可疑"],
        "reports": paths,
    }


def suggest_log(log_path: str, config: Optional[Dict] = None) -> Dict:
    """基于历史日志生成配置建议草案（只读接口 / 登录接口 / 接口画像）。"""
    if not os.path.isfile(log_path):
        raise FileNotFoundError(f"日志文件不存在: {log_path}")
    cfg = dict(DEFAULT_CONFIG if config is None else config)
    entries, skipped = engine._load_all_entries(log_path)
    suggestion = advisor.suggest_config(entries, cfg)
    return {
        "ok": True,
        "log": log_path,
        "entries": len(entries),
        "skipped_lines": skipped,
        **suggestion,
    }
