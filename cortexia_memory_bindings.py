#!/usr/bin/env python3
"""cortexia_memory_bindings — 记忆-动作绑定（Phase 2）

把"可执行记忆"（默认两层板、器件封装、禁写路径这类约束）落成声明式规则，
在工具分发前强制检查，而不是写进 prompt 靠模型自觉。

数据：.cortexia/memory_bindings.json（可用 CORTEXIA_MEMORY_BINDINGS_FILE 覆盖）

    {
      "bindings": [
        {
          "id": "b_pcb_layers",
          "enabled": true,
          "when": {"tools": ["pcb_route"]},
          "target": {"param": "layers"},
          "constraint": {"kind": "enum", "value": 2},
          "enforcement": "block",          // block | warn
          "apply_default": false,          // true 时参数缺失自动填 value
          "reason": "默认两层板，升四层要先请示",
          "source_memory": "mem_20260110_1"
        }
      ]
    }

precheck(tool_name, input) 返回：
    {"action": "allow"}
    {"action": "block", "message": ..., "binding": ...}
    {"action": "warn",  "message": ..., "binding": ...}
    {"action": "default", "param": ..., "value": ..., "binding": ...}
任何异常都返回 {"action": "allow"}，绑定层绝不阻断工具主流程（除非显式 block）。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

_lock = threading.RLock()


def _path() -> Path:
    override = os.environ.get("CORTEXIA_MEMORY_BINDINGS_FILE")
    if override:
        return Path(override)
    try:
        from cortexia_workspace import VAULT_DIR

        return Path(VAULT_DIR) / ".cortexia" / "memory_bindings.json"
    except Exception:
        return Path(__file__).resolve().parent / ".cortexia" / "memory_bindings.json"


def load() -> list[dict]:
    path = _path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, list):
        return [b for b in data if isinstance(b, dict)]
    if isinstance(data, dict):
        items = data.get("bindings")
        if isinstance(items, list):
            return [b for b in items if isinstance(b, dict)]
    return []


def _as_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except Exception:
        return None


def _violates(constraint: dict, value) -> bool:
    """判断参数值是否违反约束。未知 kind 一律视为不违反（fail-open）。"""
    kind = str(constraint.get("kind") or "").strip()
    want = constraint.get("value")
    if kind == "enum":
        return str(value) != str(want)
    if kind == "eq":
        return str(value) != str(want)
    if kind == "in":
        allowed = constraint.get("values") or want or []
        return str(value) not in {str(x) for x in allowed}
    if kind in ("max", "min"):
        num = _as_number(value)
        lim = _as_number(want)
        if num is None or lim is None:
            return False
        return num > lim if kind == "max" else num < lim
    return False


def _tool_matches(b: dict, tool_name: str) -> bool:
    target = b.get("target") or {}
    when = b.get("when") or {}
    tools = target.get("tools") or when.get("tools") or []
    if not tools:
        return False
    return tool_name in {str(t) for t in tools}


def precheck(tool_name: str, tool_input: dict) -> dict:
    """工具执行前检查。返回 allow / block / warn / default。"""
    try:
        with _lock:
            bindings = load()
    except Exception:
        return {"action": "allow"}
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    for b in bindings:
        try:
            if not b.get("enabled", True):
                continue
            if not _tool_matches(b, tool_name):
                continue
            target = b.get("target") or {}
            param = str(target.get("param") or "").strip()
            if not param:
                continue
            constraint = b.get("constraint") or {}
            reason = str(b.get("reason") or b.get("id") or "")
            bid = str(b.get("id") or "")
            has_param = param in tool_input
            value = tool_input.get(param)

            # 参数缺失：可选择自动填默认值（让记忆真正"做一件事"）
            if not has_param:
                if b.get("apply_default") and constraint.get("value") is not None:
                    return {"action": "default", "param": param,
                            "value": constraint.get("value"),
                            "message": f"记忆约束 {bid}：自动采用 {param}={constraint.get('value')}（{reason}）",
                            "binding": b}
                continue

            if not _violates(constraint, value):
                continue

            override = (tool_input.get("override")
                        or tool_input.get("_memory_override")
                        or tool_input.get("reason"))
            if override:
                return {"action": "warn",
                        "message": f"记忆约束 {bid} 被显式 override：{str(override)[:80]}",
                        "binding": b}
            enforcement = str(b.get("enforcement") or "warn")
            if enforcement == "block":
                return {
                    "action": "block",
                    "message": (f"违反记忆约束 {bid}：{reason}。参数 {param}={value!r}。"
                                f"如确需如此，请传 override 说明理由。"),
                    "binding": b,
                }
            return {"action": "warn",
                    "message": f"记忆约束 {bid}：参数 {param}={value!r} 不符合预期 {constraint}",
                    "binding": b}
        except Exception:
            continue
    return {"action": "allow"}


def describe() -> list[dict]:
    """给健康检查/调试用：列出已登记绑定。"""
    return load()
