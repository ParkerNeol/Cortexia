#!/usr/bin/env python3
"""cortexia_tool_api — 机器可读工具接口

给脚本、定时任务和其他 agent 用的稳定入口：list / describe / invoke，
stdout 只输出一个 JSON。工具都是只读的，执行逻辑复用现有模块。

在线/离线：
  - chain_stats / chain_recall / memory_search / session_list / plugin_list
    直接读磁盘，进程内执行。
  - memory_open 依赖聊天会话里的句柄，句柄在 API 进程内存中；API 没跑时
    返回 API_REQUIRED，不假装成功。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API_DEFAULT = "http://127.0.0.1:8765"
API_TIMEOUT = 15.0
# chain.recall 可能触发一次 LLM 重排，实测接近 10 秒，搜索单独放宽
API_SEARCH_TIMEOUT = 45.0


class ToolError(Exception):
    def __init__(self, code: str, message: str, hint: str = "",
                 exit_code: int = 1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.exit_code = exit_code

    def to_dict(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        import cortexia_tool_runtime as runtime
        info = runtime.error_info(self.code)
        return {
            "ok": False,
            "error": err,
            "_meta": runtime.make_meta(
                status="failed", summary=self.message[:200],
                error={"category": info["category"],
                       "retryable": info["retryable"],
                       "reason": self.message[:500]}),
        }


def _require_str(args: dict, name: str, hint: str = "") -> str:
    value = str(args.get(name) or "").strip()
    if not value:
        raise ToolError("MISSING_ARG", f"缺少参数 {name}", hint, exit_code=2)
    return value


def _int_arg(args: dict, name: str, default: int,
             low: int, high: int) -> int:
    try:
        value = int(args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _float_arg(args: dict, name: str, default: float,
               low: float, high: float) -> float:
    try:
        value = float(args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


# ---------------------------------------------------------------------------
# 工具 handlers
# ---------------------------------------------------------------------------

def _chain_stats(args: dict, session_id: str, vault_dir: Path) -> dict:
    from cortexia_chain import ChainGraph

    return ChainGraph().stats()


def _chain_recall(args: dict, session_id: str, vault_dir: Path) -> dict:
    from cortexia_chain import ChainGraph
    from cortexia_note_search import rule_content_tokens, rule_query_tokens

    keywords = args.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    query = str(args.get("query") or "").strip()
    if query and not keywords:
        keywords = [query]
    if not keywords:
        raise ToolError("MISSING_ARG", "缺少 query 或 keywords",
                        "例如 --input '{\"query\":\"transformer\"}'",
                        exit_code=2)

    tokens: list[str] = []
    content_kw: list[str] = []
    for kw in keywords:
        text = str(kw or "").strip()
        if not text:
            continue
        tokens.extend(rule_query_tokens(text))
        content_kw.extend(rule_content_tokens(text))
    if not tokens:
        raise ToolError("INVALID_INPUT", "关键词分词后为空", exit_code=2)

    dimension = str(args.get("dimension") or "").strip()
    results = ChainGraph().recall(
        tokens,
        top_k=_int_arg(args, "top_k", 5, 1, 20),
        min_confidence=_float_arg(args, "min_confidence", 0.35, 0.0, 1.0),
        dimensions=[dimension] if dimension else None,
        include_explicit_only=bool(args.get("include_explicit_only")),
        content_keywords=content_kw or None,
        query_text=" ".join(str(k) for k in keywords),
    )
    return {
        "keywords": tokens,
        "results": [
            {
                "tail_id": r.get("tail_id"),
                "title": r["tail"].title,
                "score": round(float(r.get("score") or 0), 4),
                "matched_keywords": list(r.get("matched_keywords") or []),
                "summary": (r["tail"].summary or "")[:160],
                "age": getattr(r["tail"], "age_label", ""),
                "is_note": bool(getattr(r["tail"], "is_note", False)),
            }
            for r in results
        ],
    }


def _memory_search(args: dict, session_id: str, vault_dir: Path) -> dict:
    from cortexia_memory_search import search

    query = _require_str(args, "query", "用用户原话里的实词")
    scope = str(args.get("scope") or "all")
    if scope not in ("all", "facts", "chain"):
        raise ToolError("INVALID_INPUT", f"scope 不支持: {scope}",
                        "可选 all / facts / chain", exit_code=2)
    limit = _int_arg(args, "limit", 8, 1, 30)
    # 带 session 时走 API，让句柄分配在 API 进程里，后续 memory_open 才能解析。
    # API 没跑或版本旧就退回离线检索，只是结果不带句柄。
    if session_id:
        try:
            result = _api_post("/memory/search", {
                "session_id": session_id,
                "query": query,
                "scope": scope,
                "limit": limit,
            }, timeout=API_SEARCH_TIMEOUT)
            if isinstance(result, dict) and result.get("ok") is not False:
                return result
        except ToolError as exc:
            if exc.code not in ("API_REQUIRED", "API_OUTDATED"):
                raise
            offline = search(query, scope=scope, limit=limit)
            offline["api_fallback"] = True
            offline["hint"] = "API 未响应，本次结果没有句柄，memory_open 不可用。"
            return offline
    return search(query, scope=scope, limit=limit)


def _api_url() -> str:
    return (os.environ.get("CORTEXIA_API_URL") or API_DEFAULT).rstrip("/")


def _api_post(path: str, payload: dict,
              timeout: float = API_TIMEOUT) -> dict:
    url = _api_url() + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ToolError(
                "API_OUTDATED",
                f"Cortexia API 缺少 /memory/open（{url}）",
                "后端是旧版本，重启 cortexia_api.py 或 Desktop 后再试。",
            )
        raise ToolError("API_ERROR", f"API 返回 HTTP {exc.code}: {url}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolError(
            "API_REQUIRED",
            f"连接不到 Cortexia API（{url}）: {exc}",
            "memory_open 依赖 API 进程里的会话句柄；先启动 cortexia_api.py（8765 端口）。",
        )
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ToolError("API_BAD_RESPONSE", f"API 返回的不是 JSON: {exc}")


def _api_port(url: str) -> int:
    try:
        return int(url.rsplit(":", 1)[-1].split("/")[0])
    except (ValueError, IndexError):
        return 8765


def _api_healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url + "/health", timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:  # noqa: BLE001
        return False


def _start_api(url: str, vault_dir: Path) -> bool:
    """API 没起时尝试后台拉起 cortexia_api.py，等它就绪。成功返回 True。"""
    if _api_healthy(url):
        return True
    script = Path(vault_dir) / "cortexia_api.py"
    if not script.is_file():
        return False
    port = _api_port(url)
    log_path = Path(vault_dir) / ".cortexia" / "tool_api_server.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(log_path, "a", encoding="utf-8")
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        subprocess.Popen(
            [sys.executable, "-u", str(script), "--port", str(port)],
            cwd=str(script.parent), stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log.close()
    except Exception:  # noqa: BLE001
        return False
    for _ in range(40):  # 最多等约 20 秒
        if _api_healthy(url):
            return True
        time.sleep(0.5)
    return False


def _api_post_or_start(path: str, payload: dict, vault_dir: Path,
                       timeout: float = API_TIMEOUT) -> dict:
    try:
        return _api_post(path, payload, timeout=timeout)
    except ToolError as exc:
        if exc.code != "API_REQUIRED":
            raise
        url = _api_url()
        if _start_api(url, vault_dir) or _api_healthy(url):
            return _api_post(path, payload, timeout=timeout)
        raise


def _memory_open(args: dict, session_id: str, vault_dir: Path) -> dict:
    ref = _require_str(args, "ref", "记忆句柄，如 m3")
    if not session_id:
        raise ToolError(
            "SESSION_REQUIRED",
            "memory_open 需要 --session",
            "句柄只在分配它的聊天会话内有效；用 session_list 找会话 ID。",
            exit_code=2,
        )
    try:
        from cortexia_memory_refs import resolve

        local = resolve(session_id, ref)
    except Exception:
        local = None
    if local is not None:
        from cortexia_memory_search import open_detail

        return open_detail(ref, session_id,
                           _int_arg(args, "max_chars", 6000, 500, 20000))

    result = _api_post_or_start("/memory/open", {
        "session_id": session_id,
        "ref": ref,
        "max_chars": _int_arg(args, "max_chars", 6000, 500, 20000),
    }, vault_dir)
    if not isinstance(result, dict):
        raise ToolError("API_BAD_RESPONSE", "API 返回格式不对")
    if result.get("ok") is False:
        raise ToolError(
            str(result.get("code") or "UNKNOWN_REF"),
            str(result.get("error") or "句柄不可用"),
            str(result.get("hint") or ""),
        )
    return result


def _session_list(args: dict, session_id: str, vault_dir: Path) -> dict:
    from cortexia_session_extract import list_session_logs

    rows = list_session_logs(vault_dir,
                             limit=_int_arg(args, "limit", 20, 1, 200))
    return {"sessions": rows}


def _plugin_list(args: dict, session_id: str, vault_dir: Path) -> dict:
    from cortexia_plugins import discover_plugins, plugin_tools

    plugins = discover_plugins()
    owners = {
        tool_name: plugin.name
        for tool_name, (plugin, _tool) in plugin_tools(plugins).items()
    }
    out = []
    for name in sorted(plugins):
        plugin = plugins[name]
        out.append({
            "name": name,
            "version": plugin.version,
            "description": plugin.description,
            "enabled": plugin.enabled,
            "error": plugin.error,
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "risk": tool.risk,
                    "active": owners.get(tool.name) == name,
                    **_tool_meta_summary(tool.name, tool, plugin.name),
                }
                for tool in plugin.tools
            ],
        })
    return {"plugins": out}


def _tool_meta_summary(name: str, tool, plugin_name: str) -> dict:
    """manifest v2 元数据摘要（tool list / plugin_list 共用）。"""
    import cortexia_tool_runtime as runtime
    spec = runtime.resolve_tool_spec(name, tool, plugin_name)
    return {
        "effect": spec["effect"],
        "idempotent": spec["idempotent"],
        "timeout_ms": spec["timeout_ms"],
        "long_running": spec["long_running"],
        "progress": spec["progress"],
        "cost_hint": spec["cost_hint"],
        "resource": spec["resource"],
        "spec_version": runtime.SPEC_VERSION if spec["v2_declared"] else runtime.LEGACY_SPEC_VERSION,
    }


TOOL_SPECS: dict[str, dict] = {
    "chain_stats": {
        "description": "链图统计：链首、链尾、边、维度分布。只读。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "handler": _chain_stats,
    },
    "chain_recall": {
        "description": "按关键词或整句召回链图链尾。确定性分词，不调 LLM。只读。",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "整句查询"},
                "keywords": {
                    "type": "array", "items": {"type": "string"},
                    "description": "关键词列表；和 query 二选一",
                },
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20,
                          "description": "最多返回几条，默认 5"},
                "min_confidence": {"type": "number", "minimum": 0, "maximum": 1,
                                   "description": "最低匹配度，默认 0.35"},
                "dimension": {"type": "string",
                              "description": "只查某个维度，如 knowledge / emotion"},
                "include_explicit_only": {"type": "boolean",
                                          "description": "是否包含 explicit_only 链首"},
            },
            "required": [],
        },
        "handler": _chain_recall,
    },
    "memory_search": {
        "description": "按线索查事实层和链尾记忆。只读。带 session 时链尾结果会附句柄。",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要查的线索"},
                "scope": {"type": "string", "enum": ["all", "facts", "chain"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30},
            },
            "required": ["query"],
        },
        "handler": _memory_search,
    },
    "memory_open": {
        "description": "按会话句柄 m1/m2 取链尾或笔记全文、日期和关联链首。需要 API 在跑。只读。",
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "记忆句柄，如 m3"},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 20000},
            },
            "required": ["ref"],
        },
        "handler": _memory_open,
        "requires_session": True,
    },
    "session_list": {
        "description": "列出最近的会话日志。只读。",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
        },
        "handler": _session_list,
    },
    "plugin_list": {
        "description": "列出已安装插件及其工具、risk 和启用状态。只读。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "handler": _plugin_list,
    },
}


def list_tools() -> dict:
    tools = []
    for name in sorted(TOOL_SPECS):
        spec = TOOL_SPECS[name]
        tools.append(_public_tool_entry(name, spec))
    return {"ok": True, "tools": tools, "spec_version": 2}


def _public_tool_entry(name: str, spec: dict) -> dict:
    import cortexia_tool_runtime as runtime
    return {
        "name": name,
        "description": spec["description"],
        "risk": "readonly",
        "requires_session": bool(spec.get("requires_session")),
        "input_schema": spec["input_schema"],
        "spec_version": runtime.SPEC_VERSION,
        "effect": "read",
        "idempotent": True,
        "cost_hint": "fast",
    }


def describe_tool(name: str) -> dict:
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise ToolError("UNKNOWN_TOOL", f"没有这个工具: {name}",
                        "先调 tool list 看可用工具。", exit_code=2)
    return {"ok": True, "tool": _public_tool_entry(name, spec)}


def invoke(name: str, args: dict | None = None, session_id: str = "",
           vault_dir: Path | str | None = None) -> dict:
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise ToolError("UNKNOWN_TOOL", f"没有这个工具: {name}",
                        "先调 tool list 看可用工具。", exit_code=2)
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("INVALID_INPUT", "input 必须是 JSON 对象",
                        "例如 --input '{\"query\":\"链图\"}'", exit_code=2)
    if vault_dir is None:
        try:
            from cortexia_workspace import VAULT_DIR
            vault_dir = VAULT_DIR
        except Exception:
            vault_dir = Path.cwd()
    import time
    import cortexia_tool_runtime as runtime

    started = time.monotonic()
    try:
        data = spec["handler"](args, session_id, Path(vault_dir))
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError("INTERNAL", f"{name} 执行失败: {exc}")
    duration_ms = int((time.monotonic() - started) * 1000)
    meta = runtime.make_meta(
        status="success", summary=f"{name} 完成", duration_ms=duration_ms)
    return {"ok": True, "tool": name, "data": data, "_meta": meta}


def recent_runs(limit: int = 20, status: str = "", since: str = "") -> dict:
    """读取工具调用账本 .cortexia/tool_runs.jsonl 的最近记录（新的在前）。"""
    import cortexia_tool_runtime as runtime
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 20
    rows = runtime.get_ledger().read(limit=limit, status=status, since=since)
    return {"ok": True, "count": len(rows), "runs": rows}


def run_check(strict: bool = False) -> dict:
    """校验全部工具 manifest 与运行时元数据（tool check）。"""
    import cortexia_tool_runtime as runtime
    return runtime.check_tool_runtime(strict=bool(strict))
