#!/usr/bin/env python3
"""cortexia_query_gate — 对话记忆闸门（LLM）

替代两套硬编码信号词：
  - explicit_topic：用户是否主动进入情绪/心理/情感话题
  - memory_probe：用户是否在指出助手忘记/遗漏，或要求回忆之前说过的事

每句话只调一次 LLM，进程内和磁盘都缓存。失败返回保守值（都 false），
不拖垮回答；召回本身还有链图和事实层兜底。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CACHE_PATH = VAULT_DIR / ".cortexia" / "query_gate_cache.json"

GATE_VERSION = 1
CACHE_TTL_SECONDS = 30 * 24 * 3600

SYSTEM = """你是对话记忆闸门。判断一条用户消息的两个语义属性，只输出 JSON：
{"explicit_topic": false, "memory_probe": false}

explicit_topic：用户是否主动把话题带进自己的情绪、情感、心理、创伤、关系困扰。
- "我最近很焦虑" / "又想起前女友" → true
- "焦虑的生理机制是什么" / "今天好累" → false（知识问题或普通状态）

memory_probe：用户是否在指出助手忘记/遗漏，或要求回忆之前说过的事。
- "你忘了，我之前说过我吃鱼油" / "我不是说过吗" / "你还记得我上次说的吗" → true
- "我们之前聊过什么"（开放回忆）→ false，那是 recall 路由
- "我忘了带钥匙" → false

拿不准时两个都输出 false。只输出 JSON，不要解释。"""


def _read_cache() -> dict:
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("version") != GATE_VERSION:
        return {}
    rows = data.get("rows")
    return rows if isinstance(rows, dict) else {}


def _write_cache(rows: dict) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(json.dumps(
            {"version": GATE_VERSION, "rows": rows},
            ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


_MEM: dict[str, dict] = {}


def remember(message: str, data: dict) -> None:
    """把别处（路由 LLM）已经算出的闸门结果写进缓存，省一次同文案调用。

    只认显式给出的字段；两个都缺就不写，免得把默认值当结论缓存住。
    """
    text = (message or "").strip()
    if not text or not isinstance(data, dict):
        return
    if "explicit_topic" not in data and "memory_probe" not in data:
        return
    value = {"explicit_topic": _flag(data, "explicit_topic"),
             "memory_probe": _flag(data, "memory_probe")}
    _MEM[text] = value
    try:
        rows = _read_cache()
        rows[_key(text)] = {"at": time.time(), **value}
        _write_cache(rows)
    except Exception:
        pass


def _flag(data, name: str) -> bool:
    value = data.get(name) if isinstance(data, dict) else None
    return value is True or str(value).strip().lower() in ("1", "true", "yes")


def classify(message: str) -> dict:
    """返回 {"explicit_topic": bool, "memory_probe": bool}。"""
    text = (message or "").strip()
    empty = {"explicit_topic": False, "memory_probe": False}
    if not text:
        return empty
    if text in _MEM:
        return _MEM[text]

    rows = _read_cache()
    key = _key(text)
    row = rows.get(key)
    if isinstance(row, dict) and time.time() - float(row.get("at") or 0) <= CACHE_TTL_SECONDS:
        value = {"explicit_topic": bool(row.get("explicit_topic")),
                 "memory_probe": bool(row.get("memory_probe"))}
        _MEM[text] = value
        return value

    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            _MEM[text] = empty
            return empty
        data = llm_ops.call_operation_json("memory.query_gate", SYSTEM, text)
    except Exception:  # noqa: BLE001 - 闸门失败按保守值走
        _MEM[text] = empty
        return empty
    if not isinstance(data, dict):
        _MEM[text] = empty
        return empty

    value = {"explicit_topic": _flag(data, "explicit_topic"),
             "memory_probe": _flag(data, "memory_probe")}
    _MEM[text] = value
    rows[key] = {"at": time.time(), **value}
    _write_cache(rows)
    return value


def explicit_topic_requested(message: str) -> bool:
    return bool(classify(message).get("explicit_topic"))


def memory_probe_requested(message: str) -> bool:
    return bool(classify(message).get("memory_probe"))


def reset_cache() -> None:
    _MEM.clear()
    if CACHE_PATH.exists():
        CACHE_PATH.unlink()
