#!/usr/bin/env python3
"""cortexia_llm_health — LLM 后端健康状态与冷却

每次 LLM 调用结束由 cortexia_llm_meter.record 汇报成败：
  - 成功：清空失败计数，记录最近成功时间和平均耗时
  - 失败：按错误类型累计；鉴权失败（401/403）立即冷却，其它错误连续失败
    达到阈值后冷却，连续失败越多冷却越久（封顶 600 秒）
路由方（cortexia_llm_ops._hedged_call / cortexia-ai.py 的 failover / 工具循环后端
排序）读这里：健康后端排前面，冷却中的排最后——只有健康后端都不行时才会兜底去试。
状态落盘 .cortexia/llm_health.json，跨进程（API / CLI / 后台）共享。
环境变量 CORTEXIA_LLM_HEALTH=off 关闭记录与冷却（测试/离线用）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
STATE_PATH = VAULT_DIR / ".cortexia" / "llm_health.json"

COOLDOWN_AUTH = 600.0       # 鉴权类（401/403/Key 无效）冷却 10 分钟
COOLDOWN_QUOTA = 20.0       # 429 / 限流 / 额度
COOLDOWN_BASE = 45.0        # 其它错误连续失败后的基础冷却
COOLDOWN_MAX = 600.0
FAIL_THRESHOLD = 2          # 其它错误连续失败到这个次数才冷却

_AUTH_PAT = re.compile(
    r"401|403|unauthor|forbidden|invalid.{0,10}(api.?key|token)|"
    r"(api.?key|token).{0,10}(invalid|missing|expired)|not authorized|"
    r"authentication|鉴权|未授权|密钥.{0,4}(无效|错误|过期)",
    re.IGNORECASE,
)
_QUOTA_PAT = re.compile(
    r"429|rate.?limit|too many requests|quota|insufficient|余额|额度|限流",
    re.IGNORECASE,
)

_LOCK = threading.RLock()
_CACHE: dict = {"mtime_ns": None, "data": None}


def close_handlers() -> None:
    """测试用：清掉模块缓存和环境开关（不删磁盘文件）。"""
    global _CACHE
    with _LOCK:
        _CACHE = {"mtime_ns": None, "data": None}


def disabled() -> bool:
    flag = os.environ.get("CORTEXIA_LLM_HEALTH", "").strip().lower()
    return flag in ("off", "0", "false", "no", "disable", "disabled")


def classify_error(error: str) -> str:
    text = str(error or "")
    if _AUTH_PAT.search(text):
        return "auth"
    if _QUOTA_PAT.search(text):
        return "quota"
    return "other"


def _key(backend: str, model: str) -> str:
    return f"{str(backend or '').strip()}|{str(model or '').strip()}"


def _empty_state() -> dict:
    return {"version": 1, "entries": {}}


def _load() -> dict:
    """读磁盘状态；文件 mtime 没变就用缓存。调用方须持有 _LOCK。"""
    try:
        st = STATE_PATH.stat()
    except OSError:
        _CACHE["mtime_ns"] = None
        _CACHE["data"] = _empty_state()
        return _CACHE["data"]
    if _CACHE.get("data") is not None and _CACHE.get("mtime_ns") == st.st_mtime_ns:
        return _CACHE["data"]
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            data = _empty_state()
    except Exception:
        data = _empty_state()
    _CACHE["mtime_ns"] = st.st_mtime_ns
    _CACHE["data"] = data
    return data


def _save(data: dict) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_name(
            f"{STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass
    try:
        _CACHE["mtime_ns"] = STATE_PATH.stat().st_mtime_ns
    except OSError:
        _CACHE["mtime_ns"] = None
    _CACHE["data"] = data


def record(backend: str, model: str, ok: bool, ms: int = 0,
           error: str = "") -> None:
    """汇报一次调用的结果。任何异常都吞掉，不能拖垮调用方。"""
    if disabled():
        return
    name = str(backend or "").strip()
    if not name:
        return
    mid = str(model or "").strip()
    now = time.time()
    with _LOCK:
        data = _load()
        entries = data.setdefault("entries", {})
        key = _key(name, mid)
        entry = entries.get(key)
        if not isinstance(entry, dict):
            entry = {}
        entry["backend"] = name
        entry["model"] = mid
        try:
            ms_int = max(int(ms or 0), 0)
        except (TypeError, ValueError):
            ms_int = 0
        if ok:
            entry["failures"] = 0
            entry["cooldown_until"] = 0
            entry["last_ok_at"] = now
            entry["ok_count"] = int(entry.get("ok_count") or 0) + 1
            if ms_int:
                prev = float(entry.get("ema_ms") or 0)
                entry["ema_ms"] = round(
                    ms_int if not prev else prev * 0.7 + ms_int * 0.3, 1)
        else:
            failures = int(entry.get("failures") or 0) + 1
            entry["failures"] = failures
            entry["fail_count"] = int(entry.get("fail_count") or 0) + 1
            entry["last_error"] = str(error or "").strip()[:200]
            entry["last_error_at"] = now
            kind = classify_error(error)
            entry["last_error_kind"] = kind
            cooldown = 0.0
            if kind == "auth":
                cooldown = COOLDOWN_AUTH
            elif kind == "quota":
                cooldown = COOLDOWN_QUOTA
            elif failures >= FAIL_THRESHOLD:
                cooldown = min(
                    COOLDOWN_MAX,
                    COOLDOWN_BASE * (2 ** (failures - FAIL_THRESHOLD)))
            if cooldown > 0:
                entry["cooldown_until"] = max(
                    float(entry.get("cooldown_until") or 0), now + cooldown)
        entries[key] = entry
        data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save(data)


def _entry(backend: str, model: str, data: dict | None = None) -> dict:
    entries = (data or {}).get("entries") or {}
    entry = entries.get(_key(backend, model))
    return entry if isinstance(entry, dict) else {}


def cooldown_remaining(backend: str, model: str) -> float:
    """还剩多少秒冷却；不在冷却返回 0。"""
    if disabled():
        return 0.0
    try:
        with _LOCK:
            entry = _entry(str(backend or ""), str(model or ""), _load())
        rem = float(entry.get("cooldown_until") or 0) - time.time()
        return rem if rem > 0 else 0.0
    except Exception:
        return 0.0


def is_healthy(backend: str, model: str) -> bool:
    return cooldown_remaining(backend, model) <= 0


def healthy_first(items: Iterable, key=None) -> list:
    """稳定排序：不在冷却中的排前面，冷却中的按冷却剩余时间排后面。

    key(item) -> (backend_name, model)。默认把 item 当 (backend, model) 元组。
    """
    items = list(items)
    if disabled() or len(items) < 2:
        return items
    key_fn = key or (lambda it: (it[0], it[1]))
    try:
        with _LOCK:
            data = _load()
            now = time.time()

            def rank(item, index):
                try:
                    backend, model = key_fn(item)
                except Exception:
                    return (0, 0.0, index)
                entry = _entry(str(backend or ""), str(model or ""), data)
                rem = float(entry.get("cooldown_until") or 0) - now
                if rem > 0:
                    return (1, rem, index)
                return (0, 0.0, index)

            return [
                item for _, item in sorted(
                    enumerate(items), key=lambda pair: rank(pair[1], pair[0]))
            ]
    except Exception:
        return items


def snapshot() -> dict:
    """给诊断/测试用：每个后端的健康状态。"""
    with _LOCK:
        data = _load()
    now = time.time()
    rows = []
    for key, entry in sorted((data.get("entries") or {}).items()):
        if not isinstance(entry, dict):
            continue
        rem = float(entry.get("cooldown_until") or 0) - now
        rows.append({
            "backend": entry.get("backend") or key.split("|", 1)[0],
            "model": entry.get("model") or "",
            "healthy": rem <= 0,
            "cooldown_remaining_s": round(rem, 1) if rem > 0 else 0.0,
            "failures": int(entry.get("failures") or 0),
            "ok_count": int(entry.get("ok_count") or 0),
            "fail_count": int(entry.get("fail_count") or 0),
            "last_error_kind": entry.get("last_error_kind") or "",
            "last_error": entry.get("last_error") or "",
            "ema_ms": entry.get("ema_ms") or 0,
        })
    return {"updated_at": data.get("updated_at") or "", "entries": rows}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "reset":
        with _LOCK:
            _save(_empty_state())
        print("llm health state cleared")
    else:
        print(json.dumps(snapshot(), ensure_ascii=False, indent=2))
