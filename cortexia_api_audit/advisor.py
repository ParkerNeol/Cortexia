"""
配置建议模块：从历史访问日志中统计接口的真实使用方式，
输出一份可人工审核的配置建议草案（只读接口、登录接口与接口画像），
降低首次接入真实日志时手工编写配置的成本。

注意：建议结果仅供人工确认后写入配置文件，不会自动信任任何来源。
来源 IP / User-Agent 白名单涉及信任判断，不自动建议。
"""
from collections import Counter, defaultdict
from typing import Dict, List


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


def suggest_config(log_entries: List[Dict], config: Dict = None) -> Dict:
    """
    基于日志分析给出配置建议草案：
      - readonly_paths：全程仅收到 GET/HEAD、且 2xx 成功率不低于 80% 的接口
        （样本数 >= min_baseline_samples）
      - login_paths：出现过 401/403 认证失败的接口（失败 >= 2 次）
      - endpoint_profile：每个接口的请求数、方法、成功率、平均/P95 响应时间与状态码分布
    """
    config = config or {}
    min_samples = config.get("min_baseline_samples", 5)

    path_methods = defaultdict(set)
    path_counts = Counter()
    path_ok = Counter()
    path_status = defaultdict(Counter)
    path_times = defaultdict(list)
    auth_fail_paths = Counter()

    for entry in log_entries:
        path = (entry.get("path") or "").strip()
        if not path:
            continue
        method = (entry.get("method") or "").upper()
        status = entry.get("status_code", 0)
        path_counts[path] += 1
        path_methods[path].add(method)
        path_status[path][status] += 1
        if 200 <= status < 300:
            path_ok[path] += 1
        rt = entry.get("response_time_ms") or 0
        if rt > 0:
            path_times[path].append(rt)
        if status in (401, 403):
            auth_fail_paths[path] += 1

    readonly_paths = sorted(
        p for p, methods in path_methods.items()
        if methods <= {"GET", "HEAD"}
        and path_counts[p] >= min_samples
        and path_ok[p] / path_counts[p] >= 0.8
    )
    login_paths = sorted(p for p, cnt in auth_fail_paths.items() if cnt >= 2)

    profile = []
    for path, count in path_counts.most_common():
        times = sorted(path_times.get(path, []))
        avg_rt = round(sum(times) / len(times), 1) if times else 0
        profile.append({
            "path": path,
            "requests": count,
            "methods": sorted(path_methods[path]),
            "success_rate": round(path_ok[path] / count, 2),
            "avg_response_time_ms": avg_rt,
            "p95_response_time_ms": round(_percentile(times, 0.95), 1),
            "status_codes": dict(sorted(path_status[path].items())),
        })

    return {
        "readonly_paths": readonly_paths,
        "login_paths": login_paths,
        "endpoint_profile": profile,
    }
