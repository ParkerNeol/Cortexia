#!/usr/bin/env python3
"""cortexia_llm_meter — LLM 调用计量

记录每次 LLM 调用用了哪个后端、哪个模型、发了多少 token、花了多久，
并在每次调用后打一行机器可读的输出，供 Web 端解析成「发了多少力」。

输出格式（一行，固定前缀）：
    [LLM-METER] {"backend": "tju-llm", "model": "tju-llm-max", "tier": "capable",
                 "ok": true, "prompt_tokens": 1234, "completion_tokens": 56,
                 "total_tokens": 1290, "ms": 3210, "stage": "Layer 3"}

只做记录和打印，不改变 LLM 调用行为。
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

METER_PREFIX = "[LLM-METER]"

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CST = timezone(timedelta(hours=8))
USAGE_FILENAME = "llm_usage.jsonl"
USAGE_KEEP_DAYS = 90
_PRUNE_EVERY = 500

_append_lock = threading.Lock()
_append_count = 0
_hint_local = threading.local()
_event_local = threading.local()
# 当前提取阶段（Layer 3 / Layer 2 / Layer 1），线程本地：并发调用各自携带，互不覆盖
_stage_local = threading.local()


def set_event_sink(sink) -> None:
    """当前线程的计量事件回调；None 表示不发。"""
    _event_local.sink = sink


def get_event_sink():
    return getattr(_event_local, "sink", None)


def clear_event_sink() -> None:
    _event_local.sink = None

# 当前正在尝试的后端（由 failover 设置，底层调用记录时带上）
_backend_hint: str = ""
# 本次会话的调用记录（由会话提取流程在开始/结束时收集，用于写提取日志）
_session_entries: Optional[list] = None


def begin_session() -> None:
    """开始收集本次会话的所有 LLM 调用记录。"""
    global _session_entries
    _session_entries = []


def end_session() -> list:
    """结束收集并返回本次会话的调用记录列表。"""
    global _session_entries
    entries = _session_entries or []
    _session_entries = None
    return entries


def set_stage(stage: str) -> None:
    """标记当前线程处于哪个提取阶段，随后的 LLM 调用都会带上它。

    阶段是线程本地的：并发调用（预暖、语义召回、工具循环等）各设各的，
    不会互相覆盖或清空别人的阶段。
    """
    _stage_local.stage = stage or ""


def get_stage() -> str:
    return getattr(_stage_local, "stage", "")


def set_backend_hint(hint: str) -> None:
    """标记当前线程正在尝试的后端（如 "tju-llm · tju-llm-max"）。"""
    _hint_local.backend_hint = hint or ""


def get_backend_hint() -> str:
    return getattr(_hint_local, "backend_hint", "")


def estimate_tokens(text: str) -> int:
    """粗估 token 数：中文约 1 字 1 token，英文约 4 字符 1 token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    other = len(text) - cjk
    return cjk + max(1, other // 4) if other else cjk


def usage_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / USAGE_FILENAME


def _append_usage(entry: dict, root: str | Path | None = None) -> None:
    """把一次调用追加到本地 JSONL。失败不影响 LLM 调用。"""
    global _append_count
    payload = {"ts": datetime.now(CST).isoformat(timespec="seconds"), **entry}
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _append_lock:
        try:
            path = usage_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            _append_count += 1
            if _append_count % _PRUNE_EVERY == 0:
                _prune_usage(path)
        except OSError:
            pass


def append_external(entries, root: str | Path | None = None) -> int:
    """追加外部来源的计量条目（如 agent 会话文件里解析出的真实用量）。

    保留条目自带的 ts；返回实际写入条数。失败返回 0，不影响调用方。
    """
    if not entries:
        return 0
    global _append_count
    written = 0
    with _append_lock:
        try:
            path = usage_path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    payload = dict(entry)
                    if not payload.get("ts"):
                        payload["ts"] = datetime.now(CST).isoformat(timespec="seconds")
                    fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    written += 1
                    _append_count += 1
                    if _append_count % _PRUNE_EVERY == 0:
                        _prune_usage(path)
        except OSError:
            return written
    return written


def _prune_usage(path: Path) -> None:
    cutoff = (datetime.now(CST) - timedelta(days=USAGE_KEEP_DAYS)).date().isoformat()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        kept = []
        for line in lines:
            try:
                ts = str(json.loads(line).get("ts") or "")[:10]
            except (ValueError, TypeError):
                continue
            if ts and ts >= cutoff:
                kept.append(line)
        if len(kept) == len(lines):
            return
        tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def usage_summary(days: int = 7, root: str | Path | None = None,
                  now: datetime | None = None) -> dict:
    """按天 + 后端/模型聚合 token 和平均响应时间。"""
    now = now or datetime.now(CST)
    days = max(1, min(int(days or 7), 90))
    cutoff = (now - timedelta(days=days - 1)).date().isoformat()
    path = usage_path(root)
    buckets: dict[tuple[str, str, str], dict] = {}
    totals = {"calls": 0, "ok_calls": 0, "prompt_tokens": 0,
              "completion_tokens": 0, "total_tokens": 0,
              "cache_read_tokens": 0, "cache_creation_tokens": 0, "ms": 0}
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                continue
            ts = str(entry.get("ts") or "")
            if ts[:10] < cutoff:
                continue
            day = ts[:10]
            backend = str(entry.get("backend") or "?")
            model = str(entry.get("model") or "")
            key = (day, backend, model)
            row = buckets.setdefault(key, {
                "date": day, "backend": backend, "model": model,
                "calls": 0, "ok_calls": 0, "prompt_tokens": 0,
                "completion_tokens": 0, "total_tokens": 0,
                "cache_read_tokens": 0, "cache_creation_tokens": 0, "ms": 0,
            })
            pt = int(entry.get("prompt_tokens") or 0)
            ct = int(entry.get("completion_tokens") or 0)
            tt = int(entry.get("total_tokens") or (pt + ct))
            cr = int(entry.get("cache_read_tokens") or 0)
            cc = int(entry.get("cache_creation_tokens") or 0)
            ms = int(entry.get("ms") or 0)
            row["calls"] += 1
            row["prompt_tokens"] += pt
            row["completion_tokens"] += ct
            row["total_tokens"] += tt
            row["cache_read_tokens"] += cr
            row["cache_creation_tokens"] += cc
            totals["calls"] += 1
            totals["prompt_tokens"] += pt
            totals["completion_tokens"] += ct
            totals["total_tokens"] += tt
            totals["cache_read_tokens"] += cr
            totals["cache_creation_tokens"] += cc
            if entry.get("ok"):
                row["ok_calls"] += 1
                row["ms"] += ms
                totals["ok_calls"] += 1
                totals["ms"] += ms

    rows = list(buckets.values())
    for row in rows:
        ms = row.pop("ms", 0)
        row["avg_ms"] = round(ms / row["ok_calls"]) if row["ok_calls"] else 0
    rows.sort(key=lambda r: (r["date"], r["total_tokens"]), reverse=True)
    totals["avg_ms"] = (round(totals.pop("ms") / totals["ok_calls"])
                        if totals["ok_calls"] else 0)
    return {
        "days": days,
        "generated_at": now.isoformat(timespec="seconds"),
        "rows": rows,
        "totals": totals,
    }


def record(
    backend: str,
    model: str,
    tier: str,
    ok: bool,
    started_at: float,
    prompt_text: str = "",
    completion_text: str = "",
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
    error: str = "",
) -> dict:
    """记录一次 LLM 调用并打印计量行，返回计量 dict。"""
    ms = int((time.time() - started_at) * 1000)
    estimated = prompt_tokens is None or completion_tokens is None
    pt = prompt_tokens if prompt_tokens is not None else estimate_tokens(prompt_text)
    ct = completion_tokens if completion_tokens is not None else estimate_tokens(completion_text)
    hint = get_backend_hint()
    backend_name = backend or hint or "?"
    if backend and " · " in hint and not hint.startswith(backend):
        backend_name = hint
    entry = {
        "backend": backend_name,
        "model": model or "",
        "tier": tier or "",
        "stage": get_stage(),
        "ok": bool(ok),
        "prompt_tokens": int(pt),
        "completion_tokens": int(ct),
        "total_tokens": int(pt) + int(ct),
        "ms": ms,
        "estimated": estimated,
    }
    if error:
        entry["error"] = error[:200]
    if _session_entries is not None:
        _session_entries.append(entry)
    _append_usage(entry)
    # 健康状态：失败的后端进冷却，路由时自动跳过
    try:
        import cortexia_llm_health as _llm_health

        _llm_health.record(backend, entry["model"], bool(ok), ms=ms,
                           error="" if ok else str(error or ""))
    except Exception:
        pass
    sink = get_event_sink()
    if sink is not None:
        try:
            sink({
                "type": "llm",
                "backend": backend_name,
                "model": entry["model"],
                "tier": entry["tier"],
                "ok": entry["ok"],
                "ms": entry["ms"],
                "tokens": entry["total_tokens"],
                "stage": entry["stage"],
            })
        except Exception:
            pass
    try:
        print(f"{METER_PREFIX} {json.dumps(entry, ensure_ascii=False)}", flush=True)
    except Exception:
        pass
    return entry


def parse_line(line: str) -> Optional[dict]:
    """解析一行计量输出；不是计量行返回 None。"""
    stripped = line.strip()
    if not stripped.startswith(METER_PREFIX):
        return None
    try:
        return json.loads(stripped[len(METER_PREFIX):].strip())
    except json.JSONDecodeError:
        return None
