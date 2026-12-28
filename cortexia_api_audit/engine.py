import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from typing import Dict, List, Tuple

# Windows 控制台默认 GBK，强制 UTF-8 输出避免 emoji 编码报错
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# 读取配置文件（YAML）
import yaml

def load_config(config_path: str = "config/default.yaml") -> Dict:
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def parse_timestamp(timestamp_str: str) -> datetime:
    return datetime.fromisoformat(timestamp_str.replace("+00:00", ""))

def calculate_time_window(log_entries: List[Dict], window_seconds: int = 1) -> List[Dict]:
    """
    按时间窗口分组，用于统计每秒调用次数。
    """
    # 按时间排序（确保有序）
    sorted_entries = sorted(log_entries, key=lambda x: parse_timestamp(x["timestamp"]))

    # 创建时间窗口分组
    windows = []
    current_window_start = None
    current_window = []

    for entry in sorted_entries:
        ts = parse_timestamp(entry["timestamp"])

        if current_window_start is None:
            current_window_start = ts.replace(second=ts.second // window_seconds * window_seconds)
            current_window.append(entry)
        else:
            window_end = current_window_start + timedelta(seconds=window_seconds)
            if ts < window_end:
                current_window.append(entry)
            else:
                # 结束当前窗口，开始新窗口
                windows.append({
                    "start": current_window_start.isoformat(),
                    "end": window_end.isoformat(),
                    "entries": current_window,
                    "count": len(current_window)
                })
                current_window_start = ts.replace(second=ts.second // window_seconds * window_seconds)
                current_window = [entry]

    # 添加最后一个窗口
    if current_window:
        windows.append({
            "start": current_window_start.isoformat(),
            "end": (current_window_start + timedelta(seconds=window_seconds)).isoformat(),
            "entries": current_window,
            "count": len(current_window)
        })

    return windows

def detect_frequency_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测高频异常：按来源 IP 在 1 秒时间窗口内统计调用次数，超过阈值即告警。
    以来源 IP 为粒度，避免多个正常用户叠加造成误报；同时保留真实的方法、路径与来源。
    """
    anomalies = []
    threshold = config.get("max_calls_per_second", 10)
    windows = calculate_time_window(log_entries, window_seconds=1)

    for window in windows:
        # 按来源 IP 细分当前窗口
        per_ip = {}
        for e in window["entries"]:
            ip = e.get("ip") or e.get("source_ip") or "unknown"
            per_ip.setdefault(ip, []).append(e)

        for ip, entries in per_ip.items():
            if len(entries) > threshold:
                rep = entries[0]
                anomalies.append({
                    "type": "frequency_anomaly",
                    "message": f"来源 {ip} 在 1 秒内调用 {len(entries)} 次，超过阈值 {threshold}",
                    "window_start": window["start"],
                    "window_end": window["end"],
                    "method": rep.get("method", ""),
                    "path": rep.get("path", ""),
                    "source_ip": ip,
                    "confidence": 0.95
                })

    return anomalies

def detect_response_time_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测响应时间过长：超过最大允许时间。
    """
    anomalies = []
    max_response_time_ms = config.get("max_response_time_ms", 2000)

    for entry in log_entries:
        response_time = entry.get("response_time_ms", 0)
        if response_time > max_response_time_ms:
            anomalies.append({
                "type": "response_time_anomaly",
                "message": f"响应时间 {response_time}ms，超过阈值 {max_response_time_ms}ms",
                "timestamp": entry["timestamp"],
                "method": entry["method"],
                "path": entry["path"],
                "ip": entry["ip"],
                "confidence": 0.85
            })

    return anomalies

def detect_parameter_distribution_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测参数分布异常：对 /api/login 接口的请求体大小做均值±2σ 离群点分析。
    每条异常携带原始时间、方法、来源 IP，确保风险聚合能正确归因。
    """
    anomalies = []
    login_entries = [e for e in log_entries if e.get("path") == "/api/login"]

    if len(login_entries) < 2:
        return anomalies

    sizes = [e.get("request_size_bytes", 0) for e in login_entries]
    mean = sum(sizes) / len(sizes)
    std = (sum((x - mean) ** 2 for x in sizes) / len(sizes)) ** 0.5

    if std == 0:
        return anomalies

    # 简单的离群点检测：超过均值±2σ
    for entry, size in zip(login_entries, sizes):
        if abs(size - mean) > 2 * std:
            anomalies.append({
                "type": "parameter_distribution_anomaly",
                "message": f"请求体大小 {size}B，偏离正常分布（均值={mean:.1f}, 标准差={std:.1f}）",
                "timestamp": entry["timestamp"],
                "method": entry.get("method", ""),
                "path": entry["path"],
                "ip": entry.get("ip", ""),
                "value": size,
                "confidence": 0.75
            })

    return anomalies

def detect_status_code_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测状态码异常：非 2xx 响应视为异常，5xx 置信度更高。
    """
    anomalies = []

    for entry in log_entries:
        status = entry.get("status_code", 0)
        if status < 200 or status >= 300:
            confidence = 0.90 if status >= 500 else 0.70
            anomalies.append({
                "type": "status_code_anomaly",
                "message": f"状态码 {status}，非 2xx 响应",
                "timestamp": entry["timestamp"],
                "method": entry["method"],
                "path": entry["path"],
                "ip": entry["ip"],
                "confidence": confidence
            })

    return anomalies

def detect_user_agent_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测 User-Agent 异常：空 UA 或不在白名单内的 UA。
    """
    anomalies = []
    allowed_uas = config.get("allowed_user_agents", [])

    for entry in log_entries:
        ua = entry.get("user_agent", "")
        if not ua:
            anomalies.append({
                "type": "user_agent_anomaly",
                "message": "User-Agent 为空",
                "timestamp": entry["timestamp"],
                "ip": entry["ip"],
                "confidence": 0.90
            })
        elif not any(ua.startswith(allowed) for allowed in allowed_uas):
            anomalies.append({
                "type": "user_agent_anomaly",
                "message": f"User-Agent 不在白名单: {ua}",
                "timestamp": entry["timestamp"],
                "ip": entry["ip"],
                "confidence": 0.70
            })

    return anomalies

def detect_ip_behavior_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测 IP 行为异常：白名单外 IP 发起的请求。
    """
    anomalies = []
    allowed_ips = set(config.get("allowed_ips", []))

    from collections import defaultdict
    ip_counts = defaultdict(int)
    for entry in log_entries:
        ip_counts[entry["ip"]] += 1

    for ip, count in ip_counts.items():
        if ip not in allowed_ips:
            anomalies.append({
                "type": "ip_behavior_anomaly",
                "message": f"白名单外 IP {ip} 共发起 {count} 次请求",
                "ip": ip,
                "count": count,
                "confidence": 0.80
            })

    return anomalies

def _percentile(sorted_vals: List[float], p: float) -> float:
    """计算排序数组的百分位数（线性插值）。"""
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    idx = (n - 1) * p
    lo = int(idx)
    hi = min(lo + 1, n - 1)
    frac = idx - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def detect_baseline_deviation(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    行为基线检测：按接口路径分组，用 IQR 学习正常分布，
    标记响应时间、请求体大小与响应体大小的统计离群点。发现"看似正常但偏离常态"的隐性异常。
    样本数不足 5 的接口不参与，避免小样本误报。
    """
    anomalies = []
    min_samples = config.get("min_baseline_samples", 5)

    from collections import defaultdict
    groups = defaultdict(list)
    for entry in log_entries:
        groups[entry["path"]].append(entry)

    for path, entries in groups.items():
        if len(entries) < min_samples:
            continue

        # 分别对响应时间、请求体大小与响应体大小做 IQR 检测
        for feature, label in (("response_time_ms", "响应时间"),
                               ("request_size_bytes", "请求体大小"),
                               ("response_size_bytes", "响应体大小")):
            values = sorted(e.get(feature, 0) for e in entries)
            q1 = _percentile(values, 0.25)
            q3 = _percentile(values, 0.75)
            iqr = q3 - q1
            if iqr == 0:
                continue
            lower = q1 - 1.5 * iqr
            upper = q3 + 1.5 * iqr

            for e in entries:
                val = e.get(feature, 0)
                if val < lower or val > upper:
                    # 偏离倍数作为置信度依据
                    nearest = lower if val < lower else upper
                    dev = abs(val - nearest) / iqr if iqr else 0
                    confidence = round(min(0.60 + 0.10 * min(dev, 3), 0.85), 2)
                    direction = "低于" if val < lower else "高于"
                    anomalies.append({
                        "type": "baseline_deviation",
                        "message": f"{path} {label} {val} 偏离基线（正常区间 {lower:.0f}~{upper:.0f}，{direction}）",
                        "timestamp": e["timestamp"],
                        "method": e["method"],
                        "path": path,
                        "ip": e["ip"],
                        "feature": feature,
                        "value": val,
                        "confidence": confidence
                    })

    return anomalies

# 可疑注入 / 路径遍历特征（大小写不敏感）
_INJECTION_PATTERNS = [
    r"\.\./", r"\.\.\\", r"%2e%2e", r"%2f", r"%5c",
    r"<script", r"union\s+select", r"'\s+or\s+'", r"drop\s+table",
    r"\b(?:or|and)\s+\d+\s*=\s*\d+", r"exec\s*\(", r"';", r"--",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)


def detect_path_injection(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测路径注入/遍历：path 中含 ../、编码遍历、SQL 注入、脚本注入等可疑模式。
    """
    anomalies = []
    for entry in log_entries:
        path = entry.get("path", "")
        match = _INJECTION_RE.search(path)
        if match:
            anomalies.append({
                "type": "path_injection",
                "message": f"路径含可疑注入特征 '{match.group()}': {path}",
                "timestamp": entry["timestamp"],
                "method": entry["method"],
                "path": path,
                "ip": entry.get("ip", ""),
                "confidence": 0.92,
            })
    return anomalies


def detect_method_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测请求方法滥用：对配置中标记为只读的接口，若被写方法访问则告警。
    """
    anomalies = []
    readonly_paths = set(config.get("readonly_paths", []))
    write_methods = {"POST", "PUT", "DELETE", "PATCH"}
    if not readonly_paths:
        return anomalies

    for entry in log_entries:
        method = entry.get("method", "")
        path = entry.get("path", "")
        if path in readonly_paths and method in write_methods:
            anomalies.append({
                "type": "method_anomaly",
                "message": f"只读接口 {path} 被写方法 {method} 访问",
                "timestamp": entry["timestamp"],
                "method": method,
                "path": path,
                "ip": entry.get("ip", ""),
                "confidence": 0.88,
            })
    return anomalies

def detect_login_bruteforce(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测登录爆破/撞库：对登录接口统计认证失败（401/403），
    按来源 IP 聚合，失败次数超过阈值则告警。
    """
    anomalies = []
    login_paths = set(config.get("login_paths", []))
    max_failures = config.get("max_login_failures", 5)
    if not login_paths:
        return anomalies

    from collections import defaultdict
    ip_failures = defaultdict(int)
    ip_last_time = {}
    for entry in log_entries:
        if entry.get("path") not in login_paths:
            continue
        status = entry.get("status_code", 0)
        if status in (401, 403):
            ip = entry.get("ip", "")
            ip_failures[ip] += 1
            ip_last_time[ip] = entry.get("timestamp", "")

    for ip, count in ip_failures.items():
        if count > max_failures:
            confidence = round(min(0.70 + 0.05 * min(count - max_failures, 6), 0.95), 2)
            anomalies.append({
                "type": "login_bruteforce",
                "message": f"来源 {ip} 在登录接口失败 {count} 次，超过阈值 {max_failures}（疑似爆破/撞库）",
                "ip": ip,
                "failure_count": count,
                "last_time": ip_last_time.get(ip, ""),
                "confidence": confidence,
            })

    return anomalies

def detect_scanning_anomaly(log_entries: List[Dict], config: Dict) -> List[Dict]:
    """
    检测接口扫描/枚举：同一来源 IP 在短时间内探测大量不同的不存在路径（404/403），
    典型为目录扫描、接口枚举。单个请求本身不超频率阈值，需按 IP 聚合不同路径数才能识别。
    """
    anomalies = []
    scan_codes = set(config.get("scan_status_codes", [404, 403]))
    threshold = config.get("scan_distinct_paths_threshold", 5)

    from collections import defaultdict
    ip_paths = defaultdict(set)
    for entry in log_entries:
        if entry.get("status_code", 0) not in scan_codes:
            continue
        ip = entry.get("ip") or entry.get("source_ip") or "unknown"
        ip_paths[ip].add(entry.get("path", ""))

    for ip, paths in ip_paths.items():
        if len(paths) >= threshold:
            confidence = round(min(0.75 + 0.03 * min(len(paths) - threshold, 5), 0.92), 2)
            anomalies.append({
                "type": "scanning_anomaly",
                "message": f"来源 {ip} 探测了 {len(paths)} 个不同的不存在路径（疑似接口扫描/枚举）",
                "ip": ip,
                "distinct_paths": len(paths),
                "sample_paths": sorted(paths)[:5],
                "confidence": confidence,
            })

    return anomalies

def _read_new_lines(path: str, offset: int):
    """
    从字节偏移 offset 处读取新增的完整行并解析，返回 (log_entries, 新偏移, 跳过行数)。
    仅消费以换行结尾的完整行，避免读到写入中的半行；无新增时返回原偏移。
    """
    from .parser import parse_line

    try:
        size = os.path.getsize(path)
    except OSError:
        return [], offset, 0
    if size <= offset:
        return [], offset, 0

    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()

    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset, 0

    complete = data[: last_nl + 1]
    new_offset = offset + len(complete)

    entries = []
    skipped = 0
    for raw in complete.splitlines():
        entry = parse_line(raw.decode("utf-8", errors="replace"))
        if entry is not None:
            entries.append(entry)
        else:
            skipped += 1

    return entries, new_offset, skipped


def _prune_by_event_time(entries: List[Dict], window_seconds: int) -> List[Dict]:
    """
    按事件时间保留最近 window_seconds 秒内的日志，作为 watch 模式跨批次检测的上下文。
    以批次内最新事件时间为基准（而非墙钟），兼容历史日志回放；window_seconds <= 0 表示不裁剪。
    """
    if window_seconds <= 0 or not entries:
        return entries
    stamped = [e for e in entries if e.get("timestamp")]
    if not stamped:
        return entries
    latest = max(parse_timestamp(e["timestamp"]) for e in stamped)
    cutoff = latest - timedelta(seconds=window_seconds)
    return [e for e in stamped if parse_timestamp(e["timestamp"]) >= cutoff]


def _anomaly_fingerprint(category: str, anomaly: Dict) -> str:
    """
    生成异常指纹用于 watch 模式跨轮去重：单条日志类异常由时间戳等字段定位，
    聚合类异常由计数/状态字段定位；状态变化（如爆破次数增加）会产生新指纹并重新告警。
    """
    parts = [category, str(anomaly.get("ip") or anomaly.get("source_ip") or "")]
    for key in ("timestamp", "window_start", "last_time", "path", "feature",
                "value", "failure_count", "distinct_paths"):
        v = anomaly.get(key)
        if v not in (None, ""):
            parts.append(f"{key}={v}")
    return "|".join(parts)


def _filter_new_anomalies(results: Dict, prev_fps: set) -> Tuple[Dict, set]:
    """过滤出相对上一轮新出现的异常，返回 (新结果, 本轮全部指纹)。"""
    new_results = {}
    current_fps = set()
    for category, anomalies in results.items():
        if category == "risk_summary":
            continue
        fresh = []
        for a in anomalies:
            fp = _anomaly_fingerprint(category, a)
            current_fps.add(fp)
            if fp not in prev_fps:
                fresh.append(a)
        new_results[category] = fresh
    return new_results, current_fps


def _run_detectors(log_entries: List[Dict], config: Dict) -> Dict:
    """对一批已解析日志执行全部检测器，返回按类别分组的异常结果（未聚合）。"""
    results = {}

    if config.get("enable_frequency_anomaly", True):
        freq_anomalies = detect_frequency_anomaly(log_entries, config)
        results["frequency_anomaly"] = freq_anomalies

    if config.get("enable_response_time_anomaly", True):
        resp_anomalies = detect_response_time_anomaly(log_entries, config)
        results["response_time_anomaly"] = resp_anomalies

    if config.get("enable_parameter_distribution_anomaly", True):
        param_anomalies = detect_parameter_distribution_anomaly(log_entries, config)
        results["parameter_distribution_anomaly"] = param_anomalies

    if config.get("enable_status_code_anomaly", True):
        status_anomalies = detect_status_code_anomaly(log_entries, config)
        results["status_code_anomaly"] = status_anomalies

    if config.get("enable_user_agent_anomaly", True):
        ua_anomalies = detect_user_agent_anomaly(log_entries, config)
        results["user_agent_anomaly"] = ua_anomalies

    if config.get("enable_ip_behavior_anomaly", True):
        ip_anomalies = detect_ip_behavior_anomaly(log_entries, config)
        results["ip_behavior_anomaly"] = ip_anomalies

    if config.get("enable_baseline_deviation", True):
        baseline_anomalies = detect_baseline_deviation(log_entries, config)
        results["baseline_deviation"] = baseline_anomalies

    if config.get("enable_path_injection", True):
        injection_anomalies = detect_path_injection(log_entries, config)
        results["path_injection"] = injection_anomalies

    if config.get("enable_method_anomaly", True):
        method_anomalies = detect_method_anomaly(log_entries, config)
        results["method_anomaly"] = method_anomalies

    if config.get("enable_login_bruteforce", True):
        bruteforce_anomalies = detect_login_bruteforce(log_entries, config)
        results["login_bruteforce"] = bruteforce_anomalies

    if config.get("enable_scanning_anomaly", True):
        scanning_anomalies = detect_scanning_anomaly(log_entries, config)
        results["scanning_anomaly"] = scanning_anomalies

    return results


def _report_results(results: Dict, config: Dict):
    """对检测结果做风险聚合，并输出 JSON/HTML 报告、告警与摘要。"""
    # 4. 风险聚合：按来源 IP 计算综合风险分与可信度评级
    from .scoring import aggregate_risk
    results["risk_summary"] = aggregate_risk(results, config)

    # 5. 输出结果到 JSON
    output_dir = config.get("output_dir", "reports/")
    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = os.path.join(output_dir, f"report_{timestamp}.json")

    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    # 5.1 生成人类可读的 HTML 审计报告
    from .reporter import render_html_report
    html_path = report_path.replace(".json", ".html")
    readable_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    render_html_report(results, html_path, readable_time)

    # 5.2 输出告警（高风险/可疑来源醒目提示 + 落盘 + 可选 webhook）
    from .alerter import emit_alerts
    emit_alerts(results, config.get("alert_dir", "alerts/"), config.get("alert_webhook", ""))

    # 6. 打印摘要
    total_anomalies = sum(len(v) for k, v in results.items() if k != "risk_summary")
    flagged_ips = results["risk_summary"]["total_ips_flagged"]
    print(f"[OK] 检测完成！共发现 {total_anomalies} 个异常行为，标记 {flagged_ips} 个来源 IP")

    if total_anomalies > 0:
        print(f"📁 JSON 报告: {report_path}")
        print(f"📁 HTML 报告: {html_path}")
    else:
        print("🟢 未发现异常行为。")
    return results


def _load_all_entries(log_path: str):
    """读取整个日志文件并解析，返回 (log_entries, 跳过行数)。"""
    from .parser import parse_line

    # 读取日志文件（经格式适配层归一化）
    with open(log_path, "r", encoding="utf-8") as f:
        raw_lines = f.readlines()

    log_entries = []
    skipped = 0
    for line in raw_lines:
        entry = parse_line(line)
        if entry is not None:
            log_entries.append(entry)
        else:
            skipped += 1
    return log_entries, skipped


def run_once(log_path: str, config: Dict):
    """单次模式：读取整个日志文件并执行一轮完整检测。"""
    log_entries, skipped = _load_all_entries(log_path)

    if skipped:
        print(f"⚠️ 跳过 {skipped} 行无法解析的日志")
    if not log_entries:
        print("✗ 未解析到任何有效日志，请检查日志格式是否为 JSON Lines 或 Combined Log Format")
        return

    return _report_results(_run_detectors(log_entries, config), config)


def _print_suggestions(suggestion: Dict, log_path: str, total: int):
    """把配置建议草案打印为可直接粘贴的 YAML 片段 + 接口画像表。"""
    print(f"[配置建议] 基于 {log_path} 的 {total} 条日志生成（仅供人工审核后写入配置文件）：")

    print("\n# 建议的只读接口（仅被 GET/HEAD 访问、成功率 >= 80%、样本充足）")
    if suggestion["readonly_paths"]:
        print("readonly_paths:")
        for p in suggestion["readonly_paths"]:
            print(f'  - "{p}"')
    else:
        print("# 无")

    print("\n# 建议的登录接口（出现过 401/403 认证失败）")
    if suggestion["login_paths"]:
        print("login_paths:")
        for p in suggestion["login_paths"]:
            print(f'  - "{p}"')
    else:
        print("# 无")

    print("\n# 接口画像（按请求数从高到低）")
    print("  请求数  成功率   平均ms    P95ms  方法        状态码       路径")
    for item in suggestion["endpoint_profile"]:
        methods = ",".join(item["methods"])
        codes = ",".join(f"{code}:{cnt}" for code, cnt in item["status_codes"].items())
        print(
            f"  {item['requests']:>6}  {item['success_rate']:>6.2f}  "
            f"{item['avg_response_time_ms']:>7}  {item['p95_response_time_ms']:>7}  "
            f"{methods:<10}  {codes:<11}  {item['path']}"
        )


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


_WATCH_STATE_VERSION = 1
_DEFAULT_WATCH_STATE_FILE = "state/watch_state.json"


def _normalize_path(path: str) -> str:
    """归一化路径，用于判断状态文件与当前日志是否指向同一文件。"""
    return os.path.normcase(os.path.abspath(path))


def _load_watch_state(state_path: str, log_path: str):
    """
    加载 watch 持久化状态；文件不存在、损坏、版本不符或绑定的日志路径不同时返回 None。
    返回 {"offset": int, "buffer": list, "prev_fps": set}。
    """
    if not os.path.exists(state_path):
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"⚠️ 读取监控状态失败，将按无状态启动: {exc}")
        return None

    if not isinstance(state, dict) or state.get("version") != _WATCH_STATE_VERSION:
        print("⚠️ 监控状态文件版本不符，将按无状态启动")
        return None
    if _normalize_path(str(state.get("log_path", ""))) != _normalize_path(log_path):
        print(f"⚠️ 监控状态文件绑定的是其他日志（{state.get('log_path')}），将按无状态启动")
        return None

    offset = state.get("offset")
    buffer = state.get("buffer")
    prev_fps = state.get("prev_fps")
    if (not isinstance(offset, int) or offset < 0
            or not isinstance(buffer, list) or not isinstance(prev_fps, list)):
        print("⚠️ 监控状态文件字段无效，将按无状态启动")
        return None

    return {
        "offset": offset,
        "buffer": buffer,
        "prev_fps": set(str(fp) for fp in prev_fps),
    }


def _save_watch_state(state_path: str, log_path: str, offset: int,
                      buffer: List[Dict], prev_fps: set) -> bool:
    """
    原子写入 watch 持久化状态（先写临时文件再替换），避免进程中断留下半截文件。
    保存失败仅告警，不中断监控。
    """
    state = {
        "version": _WATCH_STATE_VERSION,
        "log_path": os.path.abspath(log_path),
        "offset": offset,
        "buffer": buffer,
        "prev_fps": sorted(prev_fps),
    }
    tmp_path = state_path + ".tmp"
    try:
        state_dir = os.path.dirname(state_path)
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp_path, state_path)
        return True
    except OSError as exc:
        print(f"⚠️ 保存监控状态失败: {exc}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return False


def _watch_iteration(log_path: str, offset: int, buffer: List[Dict], prev_fps: set,
                     config: Dict, window_seconds: int):
    """
    执行一轮 watch 增量处理（不 sleep）：检查截断/轮转、读取新增完整行、
    合并滑动窗口上下文并检测、过滤已告警指纹。
    返回 (新 offset, 新 buffer, 新 prev_fps, new_results)；文件无新增时 new_results 为 None。
    """
    size = _file_size(log_path)
    if size < offset:
        print(f"[监控] 日志文件被截断或轮转（{size} < {offset} 字节），从头重新读取")
        offset = 0
        buffer = []
        prev_fps = set()

    entries, new_offset, skipped = _read_new_lines(log_path, offset)
    if new_offset == offset:
        return offset, buffer, prev_fps, None
    offset = new_offset
    if skipped:
        print(f"⚠️ 跳过 {skipped} 行无法解析的日志")
    if not entries:
        return offset, buffer, prev_fps, None

    print(f"[监控] 检测到 {len(entries)} 条新增日志，开始检测...")
    # 用滑动窗口内的历史日志补齐上下文，让爆破/扫描/基线等聚合类检测跨批次生效
    buffer.extend(entries)
    buffer = _prune_by_event_time(buffer, window_seconds)
    results = _run_detectors(buffer, config)
    new_results, prev_fps = _filter_new_anomalies(results, prev_fps)
    return offset, buffer, prev_fps, new_results


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="接口测谎仪3.0 - 智能接口行为审计系统",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  python detector/main.py                          # 单次分析默认样本日志\n"
               "  python detector/main.py --log nginx_access.log   # 分析真实日志\n"
               "  python detector/main.py --config my_rules.yaml   # 自定义规则配置\n"
               "  python detector/main.py --suggest-config         # 根据日志生成配置建议草案\n"
               "  python detector/main.py --watch                  # 实时监控日志追加\n"
               "  python detector/main.py --watch --interval 10   # 每10秒检测一次\n"
               "  python detector/main.py --watch --state-file ''  # 单次监控，不持久化状态"
    )
    parser.add_argument("--log", default="sample.log", help="接口日志文件路径（默认 sample.log）")
    parser.add_argument("--config", default="config/default.yaml", help="配置文件路径")
    parser.add_argument("--output", default=None, help="报告输出目录（覆盖配置文件中的 output_dir）")
    parser.add_argument("--alert-dir", default=None, help="告警输出目录（覆盖配置文件中的 alert_dir）")
    parser.add_argument("--suggest-config", action="store_true", help="仅分析日志并输出配置建议草案，不执行检测")
    parser.add_argument("--watch", action="store_true", help="实时监控模式，持续检测日志追加")
    parser.add_argument("--interval", type=int, default=5, help="监控检测间隔秒数（默认 5）")
    parser.add_argument("--state-file", default=None,
                        help="监控状态持久化文件路径（覆盖配置 watch_state_file；传空字符串禁用）")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.output:
        config["output_dir"] = args.output
    if args.alert_dir:
        config["alert_dir"] = args.alert_dir

    if args.suggest_config:
        entries, skipped = _load_all_entries(args.log)
        if skipped:
            print(f"⚠️ 跳过 {skipped} 行无法解析的日志")
        if not entries:
            print("✗ 未解析到任何有效日志，请检查日志格式是否为 JSON Lines 或 Combined Log Format")
            return
        from .advisor import suggest_config
        _print_suggestions(suggest_config(entries, config), args.log, len(entries))
        return

    if args.watch:
        window_seconds = config.get("watch_window_seconds", 60)
        state_path = args.state_file if args.state_file is not None else config.get(
            "watch_state_file", _DEFAULT_WATCH_STATE_FILE)
        print(f"[监控] 启动实时监控: {args.log}，每 {args.interval}s 检查一次（上下文窗口 {window_seconds}s，Ctrl+C 停止）")
        state = _load_watch_state(state_path, args.log) if state_path else None
        if state:
            offset = state["offset"]
            buffer: List[Dict] = state["buffer"]
            prev_fps = state["prev_fps"]
            print(f"[监控] 已从状态文件恢复: offset={offset}，上下文 {len(buffer)} 条，已告警指纹 {len(prev_fps)} 个")
        else:
            # 从当前文件末尾开始，仅处理启动后追加的新增日志，不重复读取历史
            offset = _file_size(args.log)
            buffer = []
            prev_fps = set()
        if state_path:
            _save_watch_state(state_path, args.log, offset, buffer, prev_fps)
        try:
            while True:
                time.sleep(args.interval)
                new_offset, new_buffer, new_prev_fps, new_results = _watch_iteration(
                    args.log, offset, buffer, prev_fps, config, window_seconds)
                changed = new_offset != offset
                offset, buffer, prev_fps = new_offset, new_buffer, new_prev_fps
                if new_results is not None:
                    if any(new_results.values()):
                        _report_results(new_results, config)
                    else:
                        print("[监控] 本轮无新增异常")
                if changed and state_path:
                    _save_watch_state(state_path, args.log, offset, buffer, prev_fps)
        except KeyboardInterrupt:
            print("\n[监控] 已停止")
    else:
        run_once(args.log, config)


if __name__ == "__main__":
    main()