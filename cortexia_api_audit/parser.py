"""
日志格式适配层：将不同来源的接口日志归一化为引擎所需的标准字段，
让检测引擎无需关心原始日志格式。

支持格式：
  1. JSON Lines —— 每行一个 JSON 对象，字段直接为标准字段
  2. Nginx / Apache Combined Log Format —— 最常见的 Web 访问日志
"""
import json
import re
from datetime import datetime
from typing import Dict, Optional


# Combined Log Format:
# 192.168.1.1 - - [28/Dec/2026:01:14:22 +0800] "GET /api/x HTTP/1.1" 200 2048 "-" "Mozilla/5.0"
_COMBINED_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<request>[^"]*)" (?P<status>\d+|-) (?P<resp_size>\d+|-) '
    r'"(?P<referer>[^"]*)" "(?P<ua>[^"]*)"'
)


def _parse_combined_time(raw: str) -> str:
    """把 '28/Dec/2026:01:14:22 +0800' 转成 ISO 时间字符串。"""
    try:
        dt = datetime.strptime(raw, "%d/%b/%Y:%H:%M:%S %z")
        return dt.isoformat()
    except ValueError:
        return raw


def _from_combined(g: Dict) -> Dict:
    """把 Combined 日志分组转换为标准字段。
    combined 日志不含响应时间与请求体大小，相关字段置 0，对应检测会自动跳过。
    """
    request = g.get("request", "")
    parts = request.split()
    method = parts[0] if parts and parts[0] != "-" else "GET"
    path = parts[1] if len(parts) > 1 and parts[1] != "-" else "/"

    status = g.get("status", "0")
    status = int(status) if status.isdigit() else 0

    resp_size = g.get("resp_size", "0")
    resp_size = int(resp_size) if resp_size.isdigit() else 0

    return {
        "timestamp": _parse_combined_time(g.get("time", "")),
        "method": method,
        "path": path,
        "ip": g.get("ip", ""),
        "user_agent": g.get("ua", ""),
        "status_code": status,
        "response_time_ms": 0,
        "request_size_bytes": 0,
        "response_size_bytes": resp_size,
    }


def parse_line(line: str) -> Optional[Dict]:
    """解析单行日志，返回标准字段 dict；无法解析或空行返回 None。"""
    line = line.strip()
    if not line:
        return None

    # 1. JSON Lines
    if line.startswith("{"):
        try:
            data = json.loads(line)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            return None

    # 2. Combined Log Format
    m = _COMBINED_RE.match(line)
    if m:
        return _from_combined(m.groupdict())

    return None
