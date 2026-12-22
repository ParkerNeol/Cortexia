#!/usr/bin/env python3
"""cortexia_task_intent — 任务类型/流程判定（LLM）

判断用户当前请求是不是硬件设计长流程（建工程、选型、画原理图、布局布线、
导出 BOM/Gerber 等），或者是这类长流程的续接（例如「继续」且上下文是硬件设计）。

主路径走 LLM 操作 intent.hardware_flow；LLM 关闭/失败时退回确定性兜底，
不拖垮工具循环。结果进程内 + 磁盘缓存，同一句话只判一次。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CACHE_PATH = VAULT_DIR / ".cortexia" / "task_intent_cache.json"

GATE_VERSION = 1
CACHE_TTL_SECONDS = 30 * 24 * 3600

SYSTEM = """你是任务类型判定器。判断用户当前这句话是不是「硬件设计长流程」，只输出 JSON：
{"hardware_design": true/false}

hardware_design = true：
- 要求实际设计/制作/生成一块电路板、模块、电源、PCB、原理图，或对现有硬件工程做改板/布线/导出；
- 或明确是在续接上一轮没做完的硬件设计任务（如「继续」「按方案做」且上下文在讲硬件设计）。

hardware_design = false：
- 硬件知识问答、原理询问、选型原则讨论（如「DCDC 的纹波怎么算」「电源芯片怎么选型」）；
- 普通软件/文档/闲聊任务；
- 只是提到硬件名词但没有实际设计动作。

拿不准时输出 false。只输出 JSON，不要解释。"""


# 确定性兜底：只在 LLM 操作关闭或调用失败时使用，不是意图判断的主路径。
_FALLBACK_NOUNS = (
    r"(模块|电路板|电路|板卡|原理图|PCB|DCDC|DC-DC|降压|升压|稳压|LDO|电源|"
    r"MCU|单片机|芯片|BOM|Gerber|坐标文件|元器件|选型)"
)
_FALLBACK_ACTIONS = r"(设计|做|画|绘制|布线|布局|走线|打样|生成|导出|出|选型|搭|改|布)"
_FALLBACK_CONTINUE = r"(继续|接着|往下|下一步|执行|按默认|按你说的|按方案|按这个)"


def _prompt_text(value) -> str:
    """user_prompt 可能是字符串，也可能是带图片的 content parts 列表。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" or "text" in item:
                    parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(value or "")


def _split_prompt(text: str) -> tuple[str, str]:
    """拆出当前用户消息和附带的上下文块。"""
    text = text or ""
    first, _, rest = text.partition("\n")
    current = first.strip()
    if current.startswith("用户消息："):
        current = current[len("用户消息："):].strip()
    elif current.startswith("用户消息:"):
        current = current[len("用户消息:"):].strip()
    return current or text.strip(), rest.strip()


def _llm_payload(text: str) -> str:
    current, context = _split_prompt(text)
    payload = f"用户消息：{current}"
    if context:
        payload += f"\n\n对话上下文：\n{context[:1200]}"
    return payload


def fallback_hardware_design_task(text) -> bool:
    """LLM 不可用时的确定性兜底，保留原有行为。"""
    raw = _prompt_text(text)
    if not re.search(_FALLBACK_NOUNS, raw):
        return False
    current, _context = _split_prompt(raw)
    if re.search(_FALLBACK_NOUNS, current) and re.search(_FALLBACK_ACTIONS, current):
        return True
    if re.search(_FALLBACK_CONTINUE, current) and len(current) <= 40:
        return True
    return False


def _flag(data) -> bool:
    if not isinstance(data, dict):
        return False
    for name in ("hardware_design", "hardware_flow"):
        if name in data:
            value = data.get(name)
            return value is True or str(value).strip().lower() in ("1", "true", "yes")
    return False


def _key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _running_tests() -> bool:
    """单元测试进程不写磁盘缓存，避免污染仓库 .cortexia/。"""
    if "pytest" in sys.modules:
        return True
    prog = os.path.basename(sys.argv[0] or "")
    return prog.startswith("test_") or prog.startswith("test-")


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


_MEM: dict[str, bool] = {}


def reset_cache() -> None:
    _MEM.clear()
    if CACHE_PATH.exists():
        CACHE_PATH.unlink()


def is_hardware_design_task(text) -> bool:
    """判断当前请求是否属于硬件设计长流程（含续接）。"""
    raw = _prompt_text(text)
    if not raw.strip():
        return False
    if raw in _MEM:
        return _MEM[raw]

    key = _key(raw)
    rows = _read_cache()
    row = rows.get(key)
    if isinstance(row, dict) and time.time() - float(row.get("at") or 0) <= CACHE_TTL_SECONDS:
        value = bool(row.get("hardware_design"))
        _MEM[raw] = value
        return value

    value = None
    cacheable = False
    llm_enabled = False
    try:
        import cortexia_llm_ops as llm_ops

        llm_enabled = bool(llm_ops.enabled())
        if llm_enabled:
            data = llm_ops.call_operation_json(
                "intent.hardware_flow", SYSTEM, _llm_payload(raw))
            if isinstance(data, dict) and (
                    "hardware_design" in data or "hardware_flow" in data):
                value = _flag(data)
                cacheable = True
    except Exception:
        value = None

    if value is None:
        value = fallback_hardware_design_task(raw)
        # LLM 明确关闭时缓存兜底结果；LLM 开启但调用失败时不缓存，下次还会重试
        cacheable = not llm_enabled

    if cacheable:
        _MEM[raw] = value
        if not _running_tests():
            rows[key] = {"at": time.time(), "hardware_design": value}
            _write_cache(rows)
    return value
