#!/usr/bin/env python3
"""cortexia-ai — 副脑 CLI 工具

自动读取 Obsidian 经验笔记并调用 Claude API 执行 AI 辅助任务。

用法:
    cortexia-ai pattern-extract --domain 技术 --limit 5
    cortexia-ai adversarial --suggestion "..." --context "..."
    cortexia-ai weekly-review --week 24

配置:
    首次运行时会提示输入 API Key，保存到 ~/.cortexia/config.json
    或设置环境变量 ANTHROPIC_API_KEY
"""

import argparse
import json
import os
import sys
import shutil
import re
import warnings
import yaml
from datetime import datetime, date
from pathlib import Path
from typing import Optional
import concurrent.futures
import time

# ANSI terminal control
_DIM = "\033[2m"
_RST = "\033[0m"
_DIM_RST = _DIM + _RST

# 单次 LLM 调用的输出上限。三层提取要把整段会话原样抄进 session_parts，
# 4096 不够用（长会话会被截断成非法 YAML），可用环境变量覆盖。
LLM_MAX_TOKENS = int(os.environ.get("CORTEXIA_LLM_MAX_TOKENS", "16000"))

try:
    import frontmatter
except ImportError:
    frontmatter = None

try:
    import msgpack as _msgpack
except ImportError:
    _msgpack = None

from cortexia_graph import NoteGraph, build_graph, extract_wikilinks
from cortexia_changelog import Changelog, cmd_changelog
from cortexia_experience import cmd_experience
from cortexia_health import cmd_health_check as _cmd_health_check_impl, cmd_fix_links as _cmd_fix_links_impl
from cortexia_chain import ChainGraph
from cortexia_session_extract import (
    cmd_session_extract,
    cmd_session_append,
    cmd_session_import,
    cmd_session_finish,
    cmd_session_handoff,
    cmd_session_export,
    cmd_session_list,
    cmd_session_auto,
    cmd_memory_facts,
    cmd_memory_candidates,
    cmd_memory_maintain,
    cmd_memory_commitments,
)
from cortexia_session_discover import cmd_session_discover
from cortexia_project_scaffold import cmd_scaffold
import cortexia_llm_meter as _meter
from cortexia_llm_content import (
    backend_supports_vision,
    content_chars,
    content_to_text,
    has_image,
    to_anthropic_content,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# 数据根：安装版由 Electron 通过 CORTEXIA_HOME 指向 userData，源码运行回落到代码目录。
# 代码目录另存为 CODE_DIR，定位 cortexia-ai.py / 子脚本时用它。
CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CONFIG_DIR = VAULT_DIR / ".cortexia"

# 过滤 urllib3 InsecureRequestWarning（verify=False 时的 SSL 警告）
warnings.filterwarnings("ignore", message=".*Unverified HTTPS request.*")
CONFIG_FILE = CONFIG_DIR / "config.json"

# 全局安静模式：对话时抑制 LLM 后端诊断消息
_quiet_mode = False

def _llm_log(*args, **kwargs):
    """LLM 后端诊断日志（安静模式下不输出，编码异常也不影响主流程）。"""
    if _quiet_mode:
        return
    try:
        print(*args, **kwargs)
    except Exception:
        pass

# Auto-migrate from old ~/.cortexia/ location if new location doesn't exist yet
_old_config = Path.home() / ".cortexia"
if not CONFIG_DIR.exists() and _old_config.exists():
    import shutil
    try:
        shutil.copytree(str(_old_config), str(CONFIG_DIR), dirs_exist_ok=False)
    except Exception:
        pass


def get_config() -> dict:
    """Read API configuration from file or environment."""
    cfg = {
        "api_key": os.environ.get("ANTHROPIC_API_KEY"),
        "llm_backend": os.environ.get("CORTEXIA_LLM_BACKEND", "anthropic"),
    }

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    # Load additional config from file (ingest settings, etc.)
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            file_cfg = json.load(f)
            cfg.update(file_cfg)

    # Allow per-vault config overrides
    vault_cfg = CONFIG_DIR / "vault_config.json"
    if vault_cfg.exists():
        with open(vault_cfg, "r", encoding="utf-8") as f:
            vc = json.load(f)
            if "llm_backend" in vc:
                cfg["llm_backend"] = vc["llm_backend"]

    if cfg["api_key"]:
        return cfg

    # If llm_backends multi-backend config is present, skip interactive prompt
    if cfg.get("llm_backends") and isinstance(cfg["llm_backends"], list):
        return cfg

    # Fall back to interactive prompt for API key
    cfg_file_exists = CONFIG_FILE.exists()
    if cfg_file_exists:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            file_cfg = json.load(f)
            cfg.update(file_cfg)

    # Prompt for API key
    backend = cfg.get("llm_backend", "anthropic")
    if backend in ("openai", "openai_compat"):
        print("Cortexia AI — 首次运行")
        print("=" * 40)
        print("需要 LLM API Key 和 endpoint。")
        print()
        endpoint = input("请输入 OpenAI 兼容 endpoint (如 https://dashscope.aliyuncs.com/compatible-mode/v1): ").strip()
        api_key = input("请输入 API Key: ").strip()
        model = input("请输入 model (如 qwen-plus): ").strip() or "qwen-plus"
        if not api_key:
            print("错误: API Key 不能为空")
            raise ValueError("API Key 不能为空")
        cfg["api_key"] = api_key
        cfg["llm_endpoint"] = endpoint
        cfg["llm_model"] = model
    else:
        print("Cortexia AI — 首次运行")
        print("=" * 40)
        print("需要 Anthropic API Key 来调用 Claude。")
        print("获取地址: https://console.anthropic.com/settings/keys")
        print()
        api_key = input("请输入 API Key: ").strip()
        if not api_key:
            print("错误: API Key 不能为空")
            raise ValueError("API Key 不能为空")
        cfg["api_key"] = api_key

    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)

    print("配置已保存到", CONFIG_FILE)
    return cfg


def _get_llm_info(cfg: dict) -> tuple[str, str, str]:
    """Return (backend, api_key, optional_endpoint_or_model)."""
    backend = cfg.get("llm_backend", "anthropic")
    api_key = cfg["api_key"]
    if backend in ("openai", "openai_compat"):
        endpoint = cfg.get("llm_endpoint", "")
        model = cfg.get("llm_model", "qwen-plus")
        return backend, api_key, f"{endpoint}|{model}"
    return backend, api_key, ""


def call_llm(
    system_prompt: str,
    user_prompt: str,
    api_key: str,
    backend: str = "anthropic",
    extra: str = "",
    on_token: callable = None,
    auth_header: str = "",
    auth_prefix: str | None = None,
    model_override: str = "",
    endpoint_override: str = "",
    tier: str = "",
    backend_name: str = "",
    max_tokens_override: int = 0,
) -> str:
    """Unified LLM call: supports both Anthropic Claude and OpenAI-compatible APIs.

    on_token: 当不为 None 时启用流式输出，每个 token 通过此回调传递。
    Never calls sys.exit() — returns "ERROR: ..." prefix on failure.
    extra is a pipe-delimited string: for 'openai' it is 'endpoint|model'.

    可选覆盖项：
      auth_header      自定义认证头（默认 Authorization / x-api-key）
      auth_prefix      认证值前缀（None 表示按头类型取默认）
      model_override   覆盖模型名（用于模型映射）
      endpoint_override 覆盖请求地址（Anthropic 代理也支持）
    """
    if backend == "openai" or backend == "openai_compat":
        parts = extra.split("|") if extra else []
        endpoint = endpoint_override or (parts[0] if parts else "")
        model = model_override or (parts[1] if len(parts) > 1 else "qwen-plus")

        if not endpoint:
            return "ERROR: OpenAI compat mode requires llm_endpoint in config"

        header = auth_header or "Authorization"
        if auth_prefix is None:
            prefix = "Bearer " if header.lower() == "authorization" else ""
        else:
            prefix = auth_prefix

        # 隐私遮罩：出网前替换敏感值，流式回调同步还原占位符
        sp_out, up_out, on_token_out, unmask_result = _apply_privacy(
            system_prompt, user_prompt, on_token,
        )

        _USAGE_SINK.clear()
        started = time.time()
        result = _call_openai_compat(
            endpoint, model, api_key, sp_out, up_out,
            on_token=on_token_out, auth_header=header, auth_prefix=prefix,
            max_tokens=max_tokens_override,
        )
        result = unmask_result(result)
        _meter_call(model, sp_out, up_out, result, started,
                    backend, tier, backend_name)
        return result

    # Default: Anthropic Claude
    header = auth_header or "x-api-key"
    if auth_prefix is None:
        prefix = "Bearer " if header.lower() == "authorization" else ""
    else:
        prefix = auth_prefix

    # 隐私遮罩：出网前替换敏感值，流式回调同步还原占位符
    sp_out, up_out, on_token_out, unmask_result = _apply_privacy(
        system_prompt, user_prompt, on_token,
    )

    _USAGE_SINK.clear()
    started = time.time()
    result = _call_anthropic(
        sp_out, up_out, api_key,
        endpoint=endpoint_override,
        model=model_override,
        auth_header=header,
        auth_prefix=prefix,
        on_token=on_token_out,
        max_tokens=max_tokens_override,
    )
    result = unmask_result(result)
    _meter_call(model_override or "claude", sp_out, up_out, result,
                started, backend, tier, backend_name)
    return result


def _apply_privacy(
    system_prompt: str,
    user_prompt,
    on_token: callable = None,
):
    """出网前的隐私遮罩入口（cortexia_privacy 未启用/关闭时零开销直通）。

    返回 (遮罩后的 system, 遮罩后的 user, 还原后的 on_token 回调, 还原函数)。
    关闭时原样返回，不产生任何正则开销。
    """
    try:
        import cortexia_privacy

        engine = cortexia_privacy.get_engine()
    except Exception:
        return system_prompt, user_prompt, on_token, (lambda text: text)

    if not engine.enabled:
        return system_prompt, user_prompt, on_token, (lambda text: text)

    sp_out = engine.mask_text(system_prompt or "")[0]
    up_out = engine.mask_content(user_prompt)

    unmasker = cortexia_privacy.StreamUnmasker(engine)
    if on_token is not None:
        def _stream_out(chunk: str) -> None:
            on_token(unmasker.feed(chunk))

        def _unmask(text: str) -> str:
            tail = unmasker.finish()
            return engine.unmask_text(text + tail) if tail else engine.unmask_text(text)
    else:
        _stream_out = on_token
        _unmask = engine.unmask_text

    return sp_out, up_out, _stream_out, _unmask


def _meter_call(model: str, system_prompt: str, user_prompt: str, result: str,
                started: float, backend: str = "", tier: str = "",
                backend_name: str = "") -> None:
    """把一次底层 LLM 调用记进计量器（后端名由上层 failover 补全）。"""
    usage = _USAGE_SINK.pop() if _USAGE_SINK else {}
    _USAGE_SINK.clear()
    ok = bool(result) and not result.startswith("ERROR:")
    _meter.record(
        backend=backend_name or backend,
        model=model,
        tier=tier,
        ok=ok,
        started_at=started,
        prompt_text=(system_prompt or "") + content_to_text(user_prompt),
        completion_text=result if ok else "",
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        error="" if ok else (result or "(empty)"),
    )


# ---------------------------------------------------------------------------
# Multi-backend failover
# ---------------------------------------------------------------------------


def _model_tier(value, fallback: str = "fast") -> str:
    tier = str(value or "").strip().lower()
    if tier in ("fast", "capable"):
        return tier
    return "capable" if str(fallback or "").strip().lower() == "capable" else "fast"


def _provider_models(provider: dict) -> list[dict]:
    """把供应商配置里的模型列表规范化。

    新配置用 models 数组；旧配置从 model / model_map 推导。
    每个模型：{id, tier, supports_image, multimodal, modality}
    """
    if not isinstance(provider, dict):
        return []
    default_tier = _model_tier(provider.get("tier"), "fast")
    legacy_supports = bool(provider.get("supports_vision", False))
    models: list[dict] = []
    seen: set[str] = set()

    def add(model_id, tier, supports, multimodal, api_type="", max_tokens=0,
            api="", kind="chat", modality=""):
        mid = str(model_id or "").strip()
        if not mid or mid in seen:
            return
        seen.add(mid)
        kind_value = str(api_type or "").strip().lower()
        if kind_value not in ("openai", "openai_compat", "anthropic"):
            kind_value = ""
        try:
            mt = int(max_tokens or 0)
        except (TypeError, ValueError):
            mt = 0
        try:
            import cortexia_llm_config as _llm_cfg
            mod = _llm_cfg.norm_modality(modality)
            if not mod:
                mod = _llm_cfg.model_modality({
                    "modality": "",
                    "kind": kind,
                    "supports_image": supports,
                    "multimodal": multimodal,
                })
        except Exception:
            mod = str(modality or "").strip().lower() or (
                "embedding" if str(kind) == "embedding"
                else "multimodal" if supports or multimodal else "text"
            )
        models.append({
            "id": mid,
            "tier": _model_tier(tier, default_tier),
            "supports_image": bool(supports),
            "multimodal": bool(multimodal),
            "modality": mod,
            "type": kind_value,
            "api": str(api or "").strip(),
            "kind": "embedding" if str(kind) == "embedding" else "chat",
            "max_tokens": mt if mt > 0 else 0,
        })

    raw = provider.get("models")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            supports = bool(item.get(
                "supports_image", item.get("supports_vision", legacy_supports)))
            multimodal = bool(item.get("multimodal", supports))
            try:
                import cortexia_llm_config as _llm_cfg
                kind = _llm_cfg.model_kind(item)
            except Exception:
                kind = "embedding" if str(item.get("kind")) == "embedding" else "chat"
            add(item.get("id") or item.get("model"), item.get("tier"),
                supports, multimodal,
                item.get("type") or item.get("api_type"),
                item.get("max_tokens"),
                item.get("api") or item.get("api_id") or "",
                kind,
                item.get("modality") or "")
    if models:
        return models

    # 旧配置：先按供应商默认层级取默认模型，再补 model_map 里的其它模型
    mm = provider.get("model_map")
    mm = mm if isinstance(mm, dict) else {}
    add(provider.get("model"), default_tier, legacy_supports, legacy_supports)
    for tier in ("fast", "capable"):
        add(mm.get(tier), tier, legacy_supports, legacy_supports)
    add(mm.get("primary"), default_tier, legacy_supports, legacy_supports)
    return models


def _backend_entry(provider: dict, model: dict) -> dict:
    """把（供应商, 模型）合成一个可调用的后端条目。

    协议、端点、认证头按模型选的 API 格式解析；旧配置没有 apis 时由
    cortexia_llm_config 合成默认的一条。
    """
    try:
        import cortexia_llm_config as llm_cfg

        api = llm_cfg.resolve_api(provider, model)
        kind = llm_cfg.model_kind(model)
        modality = llm_cfg.model_modality(model)
    except Exception:
        api, kind, modality = {}, "chat", str(model.get("modality") or "text")
    bk = model.get("type") or api.get("type") or provider.get("type", "anthropic")
    endpoint = api.get("endpoint") or provider.get("endpoint", "")
    auth_header = api.get("auth_header") or provider.get("auth_header", "")
    auth_prefix = api.get("auth_prefix")
    if auth_prefix is None:
        auth_prefix = provider.get("auth_prefix") if "auth_prefix" in provider else None
    supports = bool(model.get("supports_image"))
    try:
        max_tokens = int(model.get("max_tokens") or provider.get("max_tokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    return {
        "name": provider.get("name", ""),
        "type": bk,
        "kind": kind,
        "api": api.get("id", ""),
        "api_key": provider.get("api_key", ""),
        "endpoint": endpoint,
        "model": str(model.get("id") or ""),
        "model_map": {},
        "auth_header": auth_header,
        "auth_prefix": auth_prefix,
        "priority": provider.get("priority", 99),
        "capacity": provider.get("capacity", 1),
        "context_size": provider.get("context_size", 0) or 0,
        "tier": _model_tier(model.get("tier"), provider.get("tier") or "fast"),
        "enabled": True,
        "supports_vision": supports,
        "multimodal": bool(model.get("multimodal")),
        "modality": modality,
        "max_tokens": max_tokens,
        "capabilities": ["vision"] if supports else [],
    }


def _all_backend_entries(cfg: dict, kind: str = "chat") -> list[dict]:
    """把所有启用供应商的模型展开成独立后端条目，按优先级稳定排序。

    kind="chat" 只返回对话模型；向量等专用模型不进聊天 failover。
    """
    backends = cfg.get("llm_backends")
    if not (isinstance(backends, list) and backends):
        return []
    entries: list[dict] = []
    for provider in backends:
        if not isinstance(provider, dict) or provider.get("enabled", True) is False:
            continue
        for model in _provider_models(provider):
            if kind and (model.get("kind") or "chat") != kind:
                continue
            entries.append(_backend_entry(provider, model))
    entries.sort(key=lambda item: item.get("priority", 99))
    return entries


def _modality_supports(modality: str, requirement: str) -> bool:
    try:
        import cortexia_llm_config as _llm_cfg
        return _llm_cfg.modality_supports(modality, requirement)
    except Exception:
        req = str(requirement or "").strip().lower()
        mod = str(modality or "text").strip().lower()
        if not req or req == "chat":
            return mod != "embedding"
        if req == "vision":
            return mod in ("multimodal", "image_understand", "image_both")
        return True


def _entry_modality(entry: dict) -> str:
    """后端条目的模态：优先显式 modality，否则按视觉标记推导。"""
    explicit = str(entry.get("modality") or "").strip().lower()
    if explicit:
        return explicit
    if entry.get("kind") == "embedding":
        return "embedding"
    if entry.get("supports_vision") or entry.get("supports_image"):
        return "multimodal"
    return "text"


def _backend_model(b: dict, tier: str = "") -> str:
    """选模型：优先 models 数组里第一个对话模型，其次 model_map，最后默认 model。"""
    models = b.get("models")
    if isinstance(models, list) and models:
        normalized = _provider_models(b)
        for model in normalized:
            if (model.get("kind") or "chat") == "chat":
                return model["id"]
        if normalized:
            return normalized[0]["id"]

    model = b.get("model", "")
    mm = b.get("model_map")
    if isinstance(mm, dict):
        for key in ("default", "primary", "fast", "capable"):
            value = mm.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return model


# 429 限流重试：批量抽取（事实/承诺分块）时高频调用容易触发，
# 退避重试同一后端，不要立刻换下一个
LLM_429_RETRIES = 3
LLM_429_BACKOFF = 4.0


def call_llm_with_failover(
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    on_token: callable = None,
    primary_override: str = "",
    exclude: set[str] | None = None,
    requires_vision: bool = False,
) -> str:
    """Call LLM with backend failover.

    Tries backends in priority order (primary_backend first), cascading to all
    backends on failure. requires_vision 时只尝试具备视觉能力的后端。

    exclude: 跳过这些后端名；用于对冲调用，避免慢后端被重复请求。

    Returns the first successful response string.
    If ALL backends fail, returns "ERROR: All N backends failed. Last: ..."
    Never calls sys.exit().
    """
    excluded = set(exclude or ())
    backends = _all_backend_entries(cfg)
    primary_name = primary_override or cfg.get("primary_backend", "")
    if primary_name:
        backends.sort(key=lambda b: 0 if b.get("name") == primary_name else 1)
    if excluded:
        backends = [b for b in backends if b.get("name") not in excluded]
    if requires_vision:
        backends = [b for b in backends if _backend_supports_vision(b)]
    # 失败冷却中的后端排到最后，健康后端优先（稳定的，不改变原有优先级）
    try:
        import cortexia_llm_health as _llm_health

        backends = _llm_health.healthy_first(
            backends,
            key=lambda b: (str(b.get("name") or ""), str(_backend_model(b) or "")),
        )
    except Exception:
        pass

    if not backends:
        if requires_vision:
            return "ERROR: 没有支持视觉的 LLM 后端"
        print("  [LLM] 没有配置可用的 LLM 后端", flush=True)
        return "ERROR: No LLM backends configured"

    last_error = ""
    total = len(backends)
    _meter.set_backend_hint("")
    for i, b in enumerate(backends):
        model = _backend_model(b)
        if b["type"] in ("openai", "openai_compat"):
            extra = f"{b['endpoint']}|{model}"
        else:
            extra = ""

        label = f"  [LLM] → 后端 {i+1}/{total} ({b.get('name', '?')})"
        _meter.set_backend_hint(f"{b.get('name', '?')} · {model}")
        for attempt in range(LLM_429_RETRIES + 1):
            try:
                result = call_llm(
                    system_prompt, user_prompt,
                    b["api_key"], b["type"], extra,
                    on_token=on_token,
                    auth_header=b.get("auth_header", ""),
                    auth_prefix=b.get("auth_prefix", None),
                    model_override=model,
                    endpoint_override=b.get("endpoint", ""),
                    backend_name=b.get("name", ""),
                    max_tokens_override=int(b.get("max_tokens") or 0),
                )
            except Exception as e:
                result = f"ERROR: {e}"

            if result and not result.startswith("ERROR:"):
                _llm_log(f"  [LLM] OK {b.get('name', '?')}")
                return result

            # 429 是瞬时限流，退避重试同一后端，不要立刻换下一个
            if "429" in (result or "") and attempt < LLM_429_RETRIES:
                wait = LLM_429_BACKOFF * (attempt + 1)
                _llm_log(
                    f"  [LLM] {b.get('name', '?')} 限流，{wait:.0f}s 后重试 "
                    f"({attempt + 1}/{LLM_429_RETRIES})", flush=True,
                )
                time.sleep(wait)
                continue
            break

        last_error = (result[:100] if result else "(empty response)")
        if total > 1:
            _llm_log(f"{label}: {last_error}", flush=True)

    error_msg = f"ERROR: All {len(backends)} backends failed. Last: {last_error}"
    _llm_log(f"  [LLM] {error_msg}", flush=True)
    return error_msg


def _call_llm_with_preferred(
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    preferred_backend: dict | None = None,
) -> str:
    """Try a preferred backend first, then fallback to the normal failover chain.

    Used by parallel ingest to distribute load across multiple backends
    (each worker gets a different preferred backend).
    """
    if preferred_backend:
        b = preferred_backend
        model = _backend_model(b)
        if b["type"] in ("openai", "openai_compat"):
            extra = f"{b['endpoint']}|{model}"
        else:
            extra = ""
        result = call_llm(
            system_prompt, user_prompt,
            b["api_key"], b["type"], extra,
            auth_header=b.get("auth_header", ""),
            auth_prefix=b.get("auth_prefix"),
            model_override=model if b["type"] not in ("openai", "openai_compat") else "",
            endpoint_override=b.get("endpoint", "") if b["type"] not in ("openai", "openai_compat") else "",
        )
        if result and not result.startswith("ERROR:"):
            return result
    # Fallback to normal failover
    return call_llm_with_failover(cfg, system_prompt, user_prompt)


# ---------------------------------------------------------------------------
# Parallel execution
# ---------------------------------------------------------------------------


def call_llm_parallel(
    cfg: dict,
    tasks: list[tuple[str, str]],
    max_workers: int = 3,
) -> list[str]:
    """Dispatch multiple LLM calls in parallel via ThreadPoolExecutor.

    Each task is (system_prompt, user_prompt) and goes through
    call_llm_with_failover independently (each has its own failover chain).
    Returns list of result strings in the same order as tasks.
    On per-task failure, that entry contains the error string.
    """
    results: list[str | None] = [None] * len(tasks)

    def _run_one(idx: int, sp: str, up: str) -> None:
        results[idx] = call_llm_with_failover(cfg, sp, up)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        fs = [
            pool.submit(_run_one, i, sp, up)
            for i, (sp, up) in enumerate(tasks)
        ]
        concurrent.futures.wait(fs)

    return [r or "ERROR: task did not return a result" for r in results]


def allocate_tasks(
    items: list,
    num_groups: int,
) -> list[list]:
    """Split items into num_groups roughly equal groups (round-robin).

    Example: 10 items, 3 groups → group 0: [0,3,6,9], group 1: [1,4,7],
             group 2: [2,5,8]
    Used by parallel ingest to distribute files across backends.
    """
    if num_groups < 1:
        num_groups = 1
    groups: list[list] = [[] for _ in range(num_groups)]
    for i, item in enumerate(items):
        groups[i % num_groups].append(item)
    return groups


def allocate_tasks_weighted(
    sized_items: list[tuple],
    backends: list[dict],
) -> list[list]:
    """Split items across backends by capacity, weighted by actual content size.

    贪心算法：按内容量从大到小分配，每次塞给当前负载率最低的后端。
    大文件优先给高 capacity 后端，小文件填空隙。
    最终每个后端的负载 ≈ capacity / total_capacity。

    sized_items: [(item, content_size), ...]  content_size 为字节数
    backends: 后端列表，每个必须有 capacity 字段

    Example:
        tju-llm  capacity=5 → 负载约 50%（处理大文件）
        xunfei   capacity=2 → 负载约 20%
        local    capacity=1 → 负载约 10%
    """
    if not backends:
        return [[item for item, _ in sized_items]]

    n_backends = len(backends)
    capacities = [max(b.get("capacity", 1), 1) for b in backends]
    groups: list[list] = [[] for _ in range(n_backends)]
    loads: list[int] = [0] * n_backends  # 累计分配的内容量

    # 按内容量从大到小排序（大文件优先分配）
    sorted_items = sorted(sized_items, key=lambda x: -x[1])

    for item, size in sorted_items:
        # 找负载率 (load / capacity) 最低的后端
        best_idx = min(
            range(n_backends),
            key=lambda i: loads[i] / capacities[i],
        )
        groups[best_idx].append(item)
        loads[best_idx] += size

    return groups


# ---------------------------------------------------------------------------
# Anthropic Claude call
# ---------------------------------------------------------------------------


def _call_anthropic(
    system_prompt: str,
    user_prompt: str,
    api_key: str,
    on_token: callable = None,
    endpoint: str = "",
    model: str = "",
    auth_header: str = "x-api-key",
    auth_prefix: str = "",
    max_tokens: int = 0,
) -> str:
    """Call Anthropic Claude API. 当 on_token 不为 None 时流式输出。

    配置了自定义 endpoint / 模型 / 认证头时，跳过 SDK 走直连 HTTP，
    以便 Anthropic 兼容代理也能生效。
    """
    model_name = model or "claude-sonnet-4-5-20250514"
    max_tokens_value = max_tokens or LLM_MAX_TOKENS
    content = to_anthropic_content(user_prompt)
    # 只有地址或认证方式被覆盖时才绕过 SDK；单纯换模型仍走 SDK。
    custom = bool(
        endpoint or auth_prefix or auth_header != "x-api-key"
    )

    if not custom:
        try:
            from anthropic import Anthropic
            client = Anthropic(api_key=api_key, timeout=60)
            if on_token:
                full = []
                with client.messages.stream(
                    model=model_name,
                    max_tokens=max_tokens_value,
                    temperature=0.0,
                    system=system_prompt,
                    messages=[{"role": "user", "content": content}],
                ) as stream:
                    for text in stream.text_stream:
                        full.append(text)
                        on_token(text)
                return "".join(full)
            # Non-streaming
            msg = client.messages.create(
                model=model_name,
                max_tokens=max_tokens_value,
                temperature=0.0,
                timeout=30,
                system=system_prompt,
                messages=[{"role": "user", "content": content}],
            )
            return "\n".join(block.text for block in msg.content if hasattr(block, "text"))
        except ImportError:
            pass

    # Fallback: direct HTTP request
    try:
        import urllib.request
        import urllib.error
    except ImportError:
        print("错误: 需要 anthropic Python SDK 或 http 模块。")
        print("运行: pip install anthropic")
        return "ERROR: anthropic package not installed"

    system_for_api = system_prompt
    messages = [{"role": "user", "content": content}]

    data = json.dumps({
        "model": model_name,
        "max_tokens": max_tokens_value,
        "temperature": 0.0,
        "system": system_for_api,
        "messages": messages,
    }).encode("utf-8")

    base = (endpoint or "https://api.anthropic.com").rstrip("/")
    if base.endswith("/v1/messages"):
        url = base
    elif base.endswith("/v1"):
        url = f"{base}/messages"
    else:
        url = f"{base}/v1/messages"

    header_name = auth_header or "x-api-key"
    header_value = f"{auth_prefix}{api_key}" if auth_prefix else api_key
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        header_name: header_value,
    }

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            text = chr(10).join(
                block["text"] for block in result["content"]
                if block.get("type") == "text"
            )
            if on_token and text:
                on_token(text)
            return text
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        _llm_log(f"API 错误 ({e.code}): {body}")
        return f"ERROR: HTTP {e.code}: {body[:200]}"
    except Exception as e:
        _llm_log(f"API 错误: {e}")
        return f"ERROR: {e}"


# 最近一次底层调用的 usage，由 call_llm 读取后清空
_USAGE_SINK: list = []


def _openai_chat_url(endpoint: str) -> str:
    """OpenAI 兼容聊天地址。端点已是完整 completions 路径时不再重复拼接。"""
    base = (endpoint or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions") or base.endswith("/completions"):
        return base
    return f"{base}/chat/completions"


def _call_openai_compat(
    endpoint: str,
    model: str,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
    on_token: callable = None,
    auth_header: str = "Authorization",
    auth_prefix: str = "Bearer ",
    max_tokens: int = 0,
) -> str:
    """Call an OpenAI-compatible API.

    当 on_token 不为 None 时流式输出（SSE）。
    优先使用 requests 库，不可用时回退到 curl（curl 不支持流式）。
    """
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})

    data = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens or LLM_MAX_TOKENS,
        "temperature": 0.0,
    }
    if on_token:
        data["stream"] = True

    url = _openai_chat_url(endpoint)
    header_name = auth_header or "Authorization"
    header_value = f"{auth_prefix}{api_key}" if auth_prefix else api_key
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        header_name: header_value,
    }

    # 服务端返回的 usage（流式时从最后一个 chunk 里拿），供 call_llm 记计量
    usage = {"prompt_tokens": None, "completion_tokens": None}
    _USAGE_SINK.append(usage)

    # 方案一：用 requests 库（最稳定）
    try:
        import requests as _req
        try:
            if on_token:
                # 流式请求（连接超时 10s，避免后端不可用时长时间等待）
                resp = _req.post(url, json=data, headers=headers, stream=True, timeout=(10, 120), verify=False)
                if resp.status_code != 200:
                    err = resp.text[:500] if resp.text else f"HTTP {resp.status_code}"
                    _llm_log(f"API 错误 (HTTP {resp.status_code}): {err}")
                    return f"ERROR: HTTP {resp.status_code}"
                full_text = []
                for line in resp.iter_lines():
                    if not line:
                        continue
                    line_str = line.decode("utf-8", errors="replace")
                    if line_str.startswith("data: "):
                        payload = line_str[6:]
                        if payload.strip() == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload)
                            if isinstance(chunk.get("usage"), dict):
                                usage["prompt_tokens"] = chunk["usage"].get("prompt_tokens")
                                usage["completion_tokens"] = chunk["usage"].get("completion_tokens")
                            choices = chunk.get("choices")
                            if not choices:  # 空列表或 None 跳过
                                continue
                            delta = choices[0].get("delta", {})
                            if "content" in delta:
                                t = delta["content"]
                                full_text.append(t)
                                on_token(t)
                        except json.JSONDecodeError:
                            continue
                return "".join(full_text)
            # 非流式请求
            resp = _req.post(url, json=data, headers=headers, timeout=120, verify=False)
            if resp.status_code != 200:
                err = resp.text[:500] if resp.text else f"HTTP {resp.status_code}"
                _llm_log(f"API 错误 (HTTP {resp.status_code}): {err}")
                return f"ERROR: HTTP {resp.status_code}"
            body = resp.json()
            if "choices" not in body or not body["choices"]:
                err_msg = body.get("error", {}).get("message", str(body)[:300])
                _llm_log(f"API 错误: {err_msg}")
                return f"ERROR: 响应无 choices: {err_msg}"
            if isinstance(body.get("usage"), dict):
                usage["prompt_tokens"] = body["usage"].get("prompt_tokens")
                usage["completion_tokens"] = body["usage"].get("completion_tokens")
            return body["choices"][0]["message"]["content"]
        except Exception as e:
            if on_token:
                if full_text:
                    # 流式部分成功：已有 tokens → 返回累积文本，不尝试 curl
                    return "".join(full_text)
                _llm_log(f"  [LLM] 流式请求失败: {e}")
                return f"ERROR: stream failed: {e}"
            _llm_log(f"  [LLM] requests 失败: {e}，回退到 curl")
    except ImportError:
        pass

    # 方案二：回退到 curl（处理 SSL 重协商等极端情况）
    import subprocess
    import json as _json

    data_str = _json.dumps(data, ensure_ascii=False)
    curl_cmd = [
        "curl", "-k", "-s", "-X", "POST",
        url,
        "-H", "Content-Type: application/json; charset=utf-8",
        "-H", f"{header_name}: {header_value}",
        "--data-binary", "@-",
    ]

    try:
        result = subprocess.run(
            curl_cmd,
            input=data_str.encode("utf-8"),
            capture_output=True,
            timeout=120,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace") if result.stderr else ""
        if result.returncode != 0:
            err = stderr[:500] if stderr else "unknown"
            _llm_log(f"API 错误 (curl exit {result.returncode}): {err}")
            return f"ERROR: curl exit {result.returncode}: {err}"

        body = _json.loads(stdout)
        if "choices" not in body or not body["choices"]:
            err_msg = body.get("error", {}).get("message", _json.dumps(body, ensure_ascii=False)[:300])
            _llm_log(f"API 错误: {err_msg}")
            return f"ERROR: curl 响应无 choices: {err_msg}"
        if isinstance(body.get("usage"), dict):
            usage["prompt_tokens"] = body["usage"].get("prompt_tokens")
            usage["completion_tokens"] = body["usage"].get("completion_tokens")
        return body["choices"][0]["message"]["content"]
    except subprocess.TimeoutExpired:
        _llm_log("API 错误: 请求超时 (120秒)")
        return "ERROR: curl 请求超时 120s"
    except (_json.JSONDecodeError, KeyError, IndexError, FileNotFoundError) as e:
        _llm_log(f"API 错误: {e}")
        return f"ERROR: curl 响应解析失败: {e}"


# Legacy alias for backward compatibility
call_claude = _call_anthropic


# ---------------------------------------------------------------------------
# Native tool calling (model-driven, no keyword routing)
# ---------------------------------------------------------------------------

TOOL_LOOP_MAX_STEPS = 40
# 单轮工具调用总量上限：到顶后要求模型用已有结果作答，避免无限搜索
MAX_TOOL_CALLS_PER_TURN = 30
# 硬件设计要串起选型/建工程/放置/排版/布线/导出，一套流程几十到几百次调用，
# 所以给单独额度，并且预算耗尽时自动续期，不让用户再打一次「继续」
HW_DEFAULT_STEPS = 180
HW_DEFAULT_CALLS = 320
HW_CONTINUATION_SLICES = 2
HW_CONTINUATION_STEPS = 80
HW_CONTINUATION_CALLS = 120
# 同一工具 + 同一参数连续调用超过这个次数就直接拦截，不只是提醒
MAX_IDENTICAL_CALLS = 3
# 修改类任务：预算末尾预留给写入和回读，不能让探索把额度吃光
DELIVERY_BUDGET_RESERVE = 5
DELIVERY_EXTRA_CALLS = 6
DELIVERY_NUDGE_LIMIT = 2
WRITE_TOOLS = {"write_file", "apply_patch"}

# 空响应急救：模型（尤其长上下文下的推理/thinking 模型）可能返回 0 个 token、
# 空文本且无工具调用。这不是“做完了”，循环不能把它当最终回答直接返回。
EMPTY_RESPONSE_RETRIES = 2
_EMPTY_RESPONSE_NUDGE = (
    "上一轮没有返回任何内容。基于上面的对话和工具结果继续："
    "需要调工具就直接调；否则直接给出简洁的最终回答（说清完成了什么/还差什么）。"
)
_EMPTY_RESPONSE_FALLBACK = (
    "模型没有返回最终回答（连续空响应）。工具调用已执行 {calls} 次，"
    "最后一步状态见上方处理过程；请再发一次「继续」或缩小任务范围重试。"
)

# 硬件设计是长流程：一旦开始，同一轮内做完，不要每走一步停下来问“要不要继续”
HW_FLOW_NUDGE_LIMIT = 4
_HW_NOUNS = (
    r"(模块|电路板|电路|板卡|原理图|PCB|DCDC|DC-DC|降压|升压|稳压|LDO|电源|"
    r"MCU|单片机|芯片|BOM|Gerber|坐标文件|元器件|选型)"
)
_HW_ACTIONS = r"(设计|做|画|绘制|布线|布局|走线|打样|生成|导出|出|选型|搭|改|布)"
_HW_PROGRESS_TOOLS = {
    "eda_open", "eda_invoke", "sch_layout", "sch_audit",
    "sch_route_nets", "sch_no_connect", "sch_add_net_flags",
    "pcb_route", "pcb_audit", "pcb_place", "pcb_ca_place",
    "pcb_layout", "pcb_move", "pcb_move_text", "pcb_visualize", "pcb_clear_routing",
    "write_file", "apply_patch",
}

_DELIVERY_VERBS = r"(改|修|写|落盘|编辑|创建|删除|实现|重构|补|替换|更新)"


def _requires_delivery(text: str) -> bool:
    """用户是不是在要求实际修改文件，而不是问问题或要一段代码看看。"""
    text = text or ""
    # user_prompt 由「用户消息：...\n\n<记忆/上下文块>」拼成，只看用户那句
    first_line = text.split("\n", 1)[0]
    if first_line.startswith("用户消息："):
        text = first_line
    if re.search(
        r"(改一下|改改|改掉|修复|修一下|写进|写入|落盘|保存到|删除|替换|补上|加上|更新一下)",
        text,
    ):
        return True
    if re.search(
        r"(按这个|按上面|按方案|继续|直接|现在|帮我|给我|把).{0,12}" + _DELIVERY_VERBS,
        text,
    ):
        return True
    return bool(re.search(
        r"\b(fix|edit|modify|refactor|implement|apply patch|write (?:to|file|it))\b",
        text, re.IGNORECASE,
    ))


def _promises_edit(text: str) -> bool:
    """模型是不是在说“我一会儿/下一轮再改”，但没有真的调用工具。"""
    text = text or ""
    if re.search(
        r"(先|马上|现在|接下来|随后|下一轮|我这就|我来|准备).{0,16}"
        r"(写|改|落盘|编辑|创建|删除|补|替换|实现|修)",
        text,
    ):
        return True
    return bool(re.search(
        r"\b(?:i(?:'ll| will)|next|first)\b.{0,24}"
        r"(?:write|edit|modify|create|fix|patch)\b",
        text, re.IGNORECASE,
    ))


def _needs_clarification(text: str) -> bool:
    """真正缺信息时才允许先问，不要拿“要我改吗”挡掉已经批准的动作。"""
    return bool(re.search(
        r"(哪个文件|哪一个|请提供|需要你确认|需要更多信息|不确定路径)",
        text or "",
    ))


def _is_hardware_design_task(text: str) -> bool:
    """当前请求是不是硬件设计长流程，或是它的「继续」。

    主路径交给 LLM 操作 intent.hardware_flow 做语义判断（cortexia_task_intent），
    LLM 关闭或失败时退回确定性兜底，不拖垮工具循环。
    """
    try:
        import cortexia_task_intent

        return cortexia_task_intent.is_hardware_design_task(text)
    except Exception:
        pass
    # 极端兜底：模块不可用时保留最小判断
    text = text or ""
    return bool(re.search(_HW_NOUNS, text) and re.search(_HW_ACTIONS, text))


def _stalled_hardware(text: str) -> bool:
    """模型在硬件流程中途停下：承诺下一步、要用户给料号、问要不要继续，或自报未解决项。"""
    text = text or ""
    if re.search(r"(下一轮|下一步|接下来|随后|这一轮没做完|这轮没做完|本轮没做完)", text):
        return True
    if re.search(r"(未解决项|残留.{0,10}(问题|项)|还有.{0,10}未解决|仍有.{0,10}(未通过|问题))", text):
        return True
    return bool(re.search(
        r"(卡点|缺.{0,6}(编号|料号|型号|器件)|请.{0,4}(提供|给)|先生给|"
        r"要不要|还是先|先.{0,6}再继续)",
        text,
    ))


def _audit_failure_from_tool(name: str, result) -> tuple[str | None, str | None]:
    """从 sch/pcb 审计类工具结果里提取未通过项。

    返回 (scope, detail)：scope 为 "sch"/"pcb"；detail 为空串表示已通过（清除未解决状态），
    非空表示仍未解决的项摘要；None 表示这个工具结果不携带审计状态。
    """
    if not isinstance(result, dict):
        return None, None
    # 优先读统一封套里的 evidence：v2 工具的验证证据直达交付闸门
    meta = result.get("_meta")
    if isinstance(meta, dict):
        evidence = meta.get("evidence")
        if isinstance(evidence, list) and evidence:
            items = [e for e in evidence if isinstance(e, dict)]
            failed = [e for e in items if e.get("ok") is False]
            scopes = set()
            for ev in items:
                src = str(ev.get("source") or "").lower()
                if src.startswith("pcb"):
                    scopes.add("pcb")
                elif src.startswith("sch"):
                    scopes.add("sch")
            if len(scopes) == 1:
                scope = next(iter(scopes))
                if failed:
                    detail = ", ".join(
                        str(ev.get("summary") or ev.get("source") or "?")
                        for ev in failed[:8])
                    return scope, detail
                return scope, ""
    if name in ("sch_audit", "sch_layout", "sch_route_nets"):
        check = result if name == "sch_audit" else (result.get("check") or {})
        if not isinstance(check, dict):
            return None, None
        counts = check.get("counts")
        if not isinstance(counts, dict):
            return None, None
        bad = {}
        for k, v in counts.items():
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if n > 0:
                bad[k] = n
        if bad:
            detail = ", ".join(f"{k}={v}" for k, v in sorted(bad.items()))
            return "sch", detail
        return "sch", ""
    if name == "pcb_audit":
        rules = result.get("rules")
        if isinstance(rules, list) and rules:
            failed = [r for r in rules if isinstance(r, dict) and not r.get("ok")]
            if failed:
                detail = ", ".join(str(r.get("rule") or "?") for r in failed[:8])
                return "pcb", detail
            return "pcb", ""
        return None, None
    if name == "pcb_review":
        audit = result.get("audit")
        if isinstance(audit, dict) and isinstance(audit.get("failed"), list):
            failed = audit.get("failed") or []
            if failed:
                detail = ", ".join(
                    str(x.get("rule") or "?") if isinstance(x, dict) else str(x)
                    for x in failed[:8])
                return "pcb", detail
            if isinstance(audit.get("passed"), int) and isinstance(audit.get("total"), int):
                return "pcb", ""
        return None, None
    return None, None


_DELIVERY_NUDGE = (
    "你刚才只说明了计划，没有调用写入工具。不要承诺下一步——"
    "现在直接调用 write_file 或 apply_patch 完成修改；写完后用 read_file 或 "
    "grep_search 回读改动点，再给用户 diff 摘要。"
)
_BUDGET_WARNING = (
    "剩余工具调用不足 {remain} 次。停止继续读文件或搜索；"
    "立即用 write_file 或 apply_patch 交付修改，再用一次 read_file / grep_search 回读验证。"
)
_HW_BUDGET_WARNING = (
    "剩余工具调用不足 {remain} 次。停止 eda_doc_api 和逐个探查，用已确认的签名把放置/打标/"
    "排版/布线用成批 eda_invoke 和 sch_layout / pcb_route 做完，然后导出，最后统一汇报。"
)
_EMERGENCY_NUDGE = (
    "本轮已经到调用上限，但还没有实际修改任何文件。额外给 {extra} 次调用，"
    "只允许用于写入和回读验证，不要再做探索。"
)
_HW_CONTINUATION_NUDGE = (
    "硬件流程的额度刚刚用完，已自动续期（第 {slice}/{limit} 段），"
    "还能再用 {steps} 步 / {calls} 次调用。任务没做完就继续做，不要停在这里汇报，"
    "也不要问用户要不要继续。"
)
_VERIFY_NUDGE = (
    "写入工具已成功返回。现在必须回读改动点：用 read_file / grep_search，"
    "或用 execute_command 跑 git diff，确认内容真的落盘，再回答用户。"
)
_TASK_BUDGET_NUDGE = (
    "任务的执行预算已用尽。不要再开新的探索或大批量操作；"
    "先把当前进展、产物路径、未完成项和下一步写入 task_checkpoint，"
    "再基于已有结果给用户一个清楚的阶段汇报。"
)
_TASK_CONTINUE_NUDGE = (
    "任务闸门拦截：任务还没有通过验收，不能现在结束。未完成项：{remaining}。"
    "按任务简报继续做：完成一个里程碑就 task_checkpoint；"
    "如果确实被外部条件阻塞，调用 task_block 说明缺什么；"
    "只有 task_verify / task_complete 通过后才能把完成当最终答案。"
    "验收通过后，先回答用户最初提出的问题或要求（例如「开始探索」就给出下一步），"
    "不要只汇报任务已闭环。"
)
_HW_UNRESOLVED_NUDGE = (
    "审计还有未通过的项：{detail}。不要带着未解决项交付。"
    "继续找办法修：原理图问题优先重跑 sch_layout / sch_route_nets（跨分区信号改用网络标签、"
    "同分区信号用导线、电源/地符号按引脚方向旋转、标签避让器件和导线），"
    "PCB 按失败项用 pcb_place / pcb_move_text / pcb_label_pins / pcb_route 修完；"
    "每次修改后重新跑 sch_audit / pcb_audit / pcb_review(stage=after)，直到 counts 全 0、"
    "审计全过。现有工具覆盖不到而用手工 eda_invoke 或新逻辑解决时，最终汇报里单独加"
    "「可固化方法」一节：写明问题 → 解决办法 → 建议固化到哪个工具。"
    "只有证明确实是工具/EDA 做不到的硬约束才作为未解决项汇报，并列出已尝试过的办法。"
)
_HW_FLOW_NUDGE = (
    "这是硬件设计长流程，不要在中途停下汇报或问「要不要继续」。"
    "继续用 eda_* / sch_* / pcb_* 工具把本轮做完："
    "选型 → 建工程 → 放器件 → 原理图排版与审计 → PCB 布局布线 → 导出 BOM/Gerber/坐标文件。"
    "工具定义用一次 tool_search 的 select: 批量取（eda_status,eda_open,eda_invoke,sch_read,"
    "sch_layout,sch_audit,pcb_route,pcb_audit,pcb_place），不要逐个搜；"
    "API 签名技能里已有，别反复 eda_doc_api；放置和打标在一次 eda_invoke 里循环做完。"
    "工具报错或提示「结果不会变」时换参数/换工具，不要原样重试；连通性交给 sch_audit 判定，"
    "不要反复读引脚坐标。"
    "某个料没有 C 编号或参数查不到时，按已确认的关键参数（耐压/电流/精度/封装/饱和电流）"
    "找参数相近的平替料并在方案里标注「平替」，不要停下来等用户给编号；"
    "实在取不到编号的料，把型号+关键参数写进方案/BOM 并标「待补编号」，先完成其余部分。"
    "全部做完后再一次性汇报工程路径、导出文件和未解决项。"
)
_STRATEGY_NUDGE = (
    "这些工具本轮已连续失败：{detail}。不要再按同一条路重试，换策略："
    "换工具 / 换参数 / 换会话模式（headless 打不开文档就用非 headless 会话）/ "
    "先确认前置条件，或把这个阻塞写清楚后继续能做的其它部分。"
)

# 原地打转看门狗：修改类/硬件流程里，连续多少步没有任何「有效进展」就提醒 / 中止。
# 有效进展 = 非临时目录的写入成功、带撤销信息的写操作成功、审计/验证全部通过、
# 或带修改语义的命令（--apply / write_text / pcb_pour 等）。
# 只在修改类任务或硬件流程里启用，纯问答/调研任务不受影响。
STALL_NUDGE_AT = 6
STALL_WARN_AT = 10
STALL_STOP_AT = 14
# 连续多少步「只有只读 EDA 诊断」仍算数（清零停摆计数）。硬件排障要先读规则/查图元/跑
# DRC 才能定位，这段不该被当原地打转砍掉；额度用完后诊断读不再清零，照常会中止。
STALL_DIAG_BUDGET = 12
QUALITY_STALL_NUDGE_AT = 3
QUALITY_STALL_STOP_AT = 6
# 同一族命令（数字归一后的骨架相同，例如 tmp/pour_probe15.py 和 pour_probe16.py）
# 在近期窗口里重复到这些次数时提醒：这是在排查，不是在修复。
PROBE_FAMILY_NUDGE_AT = 3
PROBE_FAMILY_WARN_AT = 6
PROBE_FAMILY_WINDOW = 16

_PLUGIN_WRITE_TOOLS = {
    "pcb_pour", "pcb_add_fill", "pcb_route", "pcb_place", "pcb_ca_place",
    "pcb_layout", "pcb_move", "pcb_move_text", "pcb_clear_routing",
    "pcb_add_components", "pcb_add_tracks", "pcb_add_vias", "pcb_set_outline",
    "pcb_set_copper_layers", "pcb_export", "pcb_sync_schematic",
    "pcb_rollback", "pcb_modify_tracks", "pcb_remove_vias",
    "sch_layout", "sch_place_components", "sch_add_net_labels", "sch_add_wires",
    "sch_connect_pins", "sch_update_components", "sch_replace_components",
    "sch_remove_primitives", "sch_add_texts", "sch_remove_pin_wires",
    "sch_route_nets",
}
_AUDIT_TOOLS = {"pcb_audit", "pcb_review", "sch_audit", "pcb_check_drc", "sch_drc"}
_MUTATING_COMMAND_PAT = re.compile(
    r"(--apply\b|--write\b|--commit\b|apply_patch|\bwrite_text\b|\bwriteFile\b|"
    r"saveFile|SaveFile|saveFileToFileSystem|\.save\(|open\([^)\n]{0,80},\s*['\"]w|"
    r"placeComponents|replaceComponents|addNetLabels|addWires|connectPins|"
    r"updateComponents|removePrimitives|createProject|createSchematic|importChanges|"
    r"setBoardOutline|addComponents|addTracks|addVias|removePinWires|addTexts|"
    r"\b(pcb_pour|pcb_add_fill|pcb_route|pcb_place|pcb_ca_place|pcb_move|"
    r"pcb_move_text|pcb_add_tracks|pcb_add_vias|pcb_set_outline|pcb_clear_routing|"
    r"pcb_rollback|eda_invoke|sch_layout|sch_place_components|sch_add_net_labels|"
    r"sch_add_wires|sch_connect_pins|sch_update_components|sch_remove_primitives)\b)",
    re.IGNORECASE,
)


def _is_scratch_path(path: str) -> bool:
    """临时/探测脚本路径：写到 tmp/ 下的文件不算任务进展。"""
    p = str(path or "").replace("\\", "/").strip().lower()
    while p.startswith("./"):
        p = p[2:]
    return (p.startswith("tmp/") or p.startswith("temp/")
            or p.startswith("workspace/tmp/") or p.startswith("workspace/.spill/")
            or "/tmp/" in p)


def _tool_progress_signal(name: str, tool_input: dict, result) -> bool:
    """这次工具调用是否算「有效进展」——看门狗用它决定是否清零停摆计数。"""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    meta = result.get("_meta") if isinstance(result, dict) else None
    # undo 快照 = 板子/文件被真正改过。partial（部分网络没布通、DRC 还没清）
    # 不等于「没动」，所以只要带 undo 就算进展，死结交质量看门狗按指标兜底。
    # 必须在 _result_failed 判断之前：_result_failed 把 partial 也算未完成。
    if isinstance(meta, dict) and meta.get("undo"):
        return True
    if name == "eda_invoke" and isinstance(result, dict):
        # eda_invoke 是通用 JS 执行：代码里出现写操作（place/wire/save/create…）
        # 且封套是 success/partial，就算真实改动（partial 只是业务结果无法判定）。
        code = str(tool_input.get("code") or "")
        if code and _MUTATING_COMMAND_PAT.search(code):
            status = str(meta.get("status") or "") if isinstance(meta, dict) else ""
            if status in ("success", "partial"):
                return True
    if _result_failed(result):
        return False
    if name in WRITE_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("path") or "")
        return not _is_scratch_path(path)
    if not isinstance(result, dict):
        return False
    if isinstance(meta, dict):
        evidence = meta.get("evidence")
        if isinstance(evidence, list) and evidence:
            items = [e for e in evidence if isinstance(e, dict)]
            if (items and any(e.get("ok") is True for e in items)
                    and all(e.get("ok") is not False for e in items)):
                return True
    if name == "pcb_pour":
        action = str(tool_input.get("action") or "").lower()
        return action not in ("", "list", "get", "info", "show")
    if name in _PLUGIN_WRITE_TOOLS:
        return True
    if name == "eda_invoke":
        # eda_invoke 是通用 JS 执行：只有代码里出现写操作（place/wire/save/route…）
        # 才算真实改动；纯读取的 invoke 不当进展。
        code = str(tool_input.get("code") or "")
        return bool(_MUTATING_COMMAND_PAT.search(code))
    if name == "execute_command":
        cmd = str(tool_input.get("command") or "")
        return bool(_MUTATING_COMMAND_PAT.search(cmd))
    if name in _AUDIT_TOOLS:
        # 审计/DRC：证据里全部通过才算进展；未通过的审计不算（否则“审计失败→再审计”会清零停摆）
        if isinstance(meta, dict) and isinstance(meta.get("evidence"), list) and meta.get("evidence"):
            items = [e for e in meta["evidence"] if isinstance(e, dict)]
            return bool(items) and all(e.get("ok") is True for e in items)
        return True
    return False


_QUALITY_TOOL_HINTS = ("drc", "audit", "pcb_route", "pcb_review")


# 纯只读 EDA 诊断工具：读设计规则、查图元、跑 DRC/审计、读原理图等。它们不改板，
# 但在硬件排障里必须先读才能定位。_tool_diag_signal 判定一次调用是否属于这类，
# 供停摆看门狗在「只诊断还没动手」的早期阶段不被误杀（额度见 STALL_DIAG_BUDGET）。
_EDA_DIAG_TOOLS = {
    "pcb_drc_config", "pcb_query", "pcb_state", "pcb_net_info", "pcb_layers",
    "pcb_dfm", "pcb_diff", "pcb_check_drc", "pcb_audit", "pcb_review",
    "pcb_connectivity",
    "sch_read", "sch_audit", "sch_drc", "sch_verify_netlist",
    "eda_documents", "eda_boards", "eda_schematic_pages",
    "eda_document_control", "eda_markers", "eda_status", "eda_sessions",
    # 硬件流程早期的建工程/开文档/选型搜索：不改板，但都是向前推进的必要步骤，
    # 不该被停摆看门狗当成「原地打转」（额度见 STALL_DIAG_BUDGET）。
    "eda_search", "eda_lib_search", "eda_paths", "eda_open",
    "eda_open_document", "eda_project_manage",
}
# 既可写也可读的工具：只有这些 action 才算「诊断读」。
_DIAG_READ_ACTIONS = {
    "pcb_pour": {"list", "get", "info", "status", "verify"},
    "pcb_drc_config": {"get", "list_configs", "get_config", "pour_connect_get"},
    "pcb_netclass": {"list"},
    "pcb_diff_pair": {"list"},
    "pcb_equal_length": {"list"},
    "pcb_pad_pair_group": {"list"},
    "pcb_layers": {"list", "stackup"},
    "pcb_net_info": {"all", "info", "primitives", "length"},
    "pcb_add_keepout": {"list", "get"},
    "pcb_modify_tracks": {"list"},
    "pcb_modify_vias": {"list"},
    "pcb_remove_components": {"list"},
}


def _tool_diag_signal(name: str, tool_input: dict, result) -> bool:
    """这次调用是否算「只读 EDA 诊断进展」。

    只在 _tool_progress_signal 判为无进展时作为补充信号使用：把读规则/查图元/跑 DRC
    这类不改板但必要的步骤也算作进展，让硬件排障能先诊断再动手。失败/中止不算。
    """
    if name not in _EDA_DIAG_TOOLS and name not in _DIAG_READ_ACTIONS:
        return False
    if not isinstance(result, dict) or _result_failed(result):
        return False
    action = ""
    if isinstance(tool_input, dict):
        action = str(tool_input.get("action") or "").lower()
    allowed = _DIAG_READ_ACTIONS.get(name)
    if allowed is not None:
        return action in allowed
    # 纯读工具（pcb_query/pcb_state/sch_read/eda_documents 等）没有 action 限制
    return True


def _quality_signal(name: str, result):
    """从硬件/EDA 结果里抽一个「越低越好」的质量指标，用于死结看门狗。

    返回 (family, value)：family 相同的指标互相比，value 越小越好。取不到返回 None。
    """
    if not isinstance(result, dict):
        return None
    n = str(name or "")
    if not any(k in n for k in _QUALITY_TOOL_HINTS):
        return None
    meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
    evidence = meta.get("evidence")
    if isinstance(evidence, list):
        for e in evidence:
            if not isinstance(e, dict):
                continue
            data = e.get("data") if isinstance(e.get("data"), dict) else {}
            c = data.get("count")
            if isinstance(c, (int, float)):
                return ("pcb_drc", float(c))
    for key in ("count", "drc_count", "violations"):
        v = result.get(key)
        if isinstance(v, (int, float)):
            return ("pcb_drc", float(v))
    val = result.get("value")
    if isinstance(val, dict) and isinstance(val.get("count"), (int, float)):
        return ("pcb_drc", float(val["count"]))
    fn = result.get("failed_nets")
    if isinstance(fn, list):
        return ("pcb_failed_nets", float(len(fn)))
    failed = result.get("failed")
    if isinstance(failed, list):
        return ("pcb_audit_failed", float(len(failed)))
    s = result.get("summary")
    if isinstance(s, str):
        m = re.search(r"count=(\d+)", s)
        if m:
            return ("pcb_drc", float(m.group(1)))
    return None


def _call_family(tool_name: str, tool_input: dict) -> str:
    """execute_command 的「命令骨架」：数字抹平成 #，用来识别换汤不换药的探测脚本。"""
    if tool_name != "execute_command":
        return ""
    cmd = str((tool_input or {}).get("command") or "")
    if not cmd.strip():
        return ""
    sig = re.sub(r"\d+", "#", cmd)
    sig = re.sub(r"\s+", " ", sig).strip()
    return sig[:160]


def _stall_call_key(tool_name: str, tool_input: dict) -> str:
    """停摆看门狗用：一次调用的精确签名（工具名 + 排序后的参数）。"""
    try:
        args = json.dumps(tool_input or {}, ensure_ascii=False, sort_keys=True)
    except Exception:
        args = str(tool_input)
    return f"{tool_name}({args[:400]})"


def _stall_call_family(tool_name: str, tool_input: dict) -> str:
    """停摆看门狗用：一次调用的「族」——命令骨架或工具+action。

    同一族的重复调用（例如 tmp/pour_probe15.py / pour_probe16.py，或反复
    pcb_route 同一种策略）才算「重复的无意义尝试」；不同参数的 eda_search
    仍算同族，但正常选型阶段会被诊断信号豁免，不会被误判。
    """
    fam = _call_family(tool_name, tool_input)
    if fam:
        return fam
    action = ""
    if isinstance(tool_input, dict):
        action = str(tool_input.get("action") or "").strip().lower()
    return f"{tool_name}:{action}" if action else tool_name


def _stall_block_targets(steps: list) -> dict[str, str]:
    """从停摆期间的逐步调用里挑出该被中止的重复尝试。

    steps: [[(key, family), ...], ...]，每个元素是一步里发出的调用。
    返回 {目标: 说明}，目标是 family 或精确 key；本轮后续命中即拒绝执行。
    优先锁「重复出现的族/签名」；若整段没有字面重复，则锁最后一步的族
    （当前正在空转的那个动作），而不是把整个任务中止。
    """
    from collections import Counter

    fam_counts: Counter = Counter()
    key_counts: Counter = Counter()
    for step in steps:
        for key, family in step:
            if family:
                fam_counts[family] += 1
            if key:
                key_counts[key] += 1
    targets: dict[str, str] = {}
    for family, count in fam_counts.items():
        if count >= 2:
            targets[family] = f"重复 {count} 次"
    for key, count in key_counts.items():
        if count >= 2 and key not in targets:
            targets[key] = f"重复 {count} 次"
    if not targets and steps and steps[-1]:
        for _key, family in steps[-1]:
            if family:
                targets[family] = "最后一步仍在空转"
    return targets


_STALL_NUDGE = (
    "已经连续 {steps} 步没有产生可验证的进展（本轮已用时 {minutes} 分钟、工具调用 {calls} 次）。"
    "别再继续同类试探。先用一句话说清：目前确认了什么、还缺哪个决定性事实。"
    "然后二选一：1) 直接做一次真实修改（写入/apply/pcb_* 修改类工具），再跑一次审计验证；"
    "2) 如果确认是工具能力或 EDA 规则限制，停止排查，把已尝试的办法和证据如实汇报为阻塞。"
)
_STALL_WARN_NUDGE = (
    "仍未取得进展（已连续 {steps} 步无有效改动，用时 {minutes} 分钟）。"
    "再出现 {remain} 步无进展，这串重复尝试会被中止（本轮任务继续，不整体中止）。"
    "现在必须做出取舍：要么落一次真实修改并验证，要么换工具/换路径继续做其它部分。"
)
_STALL_ABORT_NOTE = (
    "本轮已强制中止：连续 {steps} 步没有任何可验证的进展"
    "（用时 {minutes} 分钟、工具调用 {calls} 次）。不要再调用工具，"
    "基于已有结果直接回答：已经完成了什么、当前卡在哪个客观约束、还缺什么条件。"
    "不要用「下一步我打算…」这种计划式结尾，也不要把操作步骤或方案菜单甩给我挑——"
    "能自己决定的就在下一轮直接接着做，做不了就一句话说清卡在哪。"
)
_STALL_FOOTER = (
    "\n\n[已中止本轮：连续 {steps} 步无有效进展，用时 {minutes} 分钟、调用 {calls} 次。"
    "以上为中止时的阶段汇报。]"
)
# 停摆看门狗的新语义：不整体中止本轮任务，只中止「重复且无意义的那个尝试」，
# 让模型换工具/换参数/换路径继续做任务的其它部分。
_STALL_ATTEMPT_ABORT_NOTE = (
    "这次重复的无意义尝试已中止：{targets} 连续 {steps} 步没有产生可验证的进展"
    "（用时 {minutes} 分钟、工具调用 {calls} 次）。本轮任务继续，不整体中止。"
    "别再重复这些调用，换工具/换参数/换路径，继续做任务的其它部分；"
    "若确实被工具能力或 EDA 规则挡住，一句话说清卡点后收尾。"
)
_STALL_ATTEMPT_BLOCKED = (
    "已中止这个重复尝试（{target}）：它连续没有产生有效进展，本轮不再执行。"
    "换别的工具/参数/路径，或先完成任务的其它部分。"
)
_QUALITY_STALL_NUDGE = (
    "质量指标没有改善（{detail}）。工具虽然每次都“成功”，但结果在原地打转。"
    "禁止再用原来的路径重试：换一个根因假设，比如从“重布走线”改成“先调设计规则/线宽/层策略”，"
    "或改“先保连通、铺铜贴框、再收间距”的分步顺序。"
)
# 布线/DRC 卡住时的专用排查手册：别再拿相同参数重跑布线器，先读失败原因、再读实现。
_ROUTER_DEBUG_PLAYBOOK = (
    "布线/DRC 卡住别把布线器当黑盒重跑，按这个顺序排查："
    "1) 先读结果里的 failures[].reason：budget/deadline 是搜索爆预算、不是没路——缩小范围分批布"
    "（nets=[...] 逐组）或单独重跑难网；unroutable 是局部拥堵（常见于连接器细间距逃逸）——换 net_order "
    "先布最挤的网、减小线宽/间距，或对难网用 pcb_add_tracks/pcb_add_vias 人工给几何，或 pcb_move 微调布局后 "
    "pcb_diff 增量布。"
    "2) 仍不明白就去读实现：cortexia_pcb_router.py 的 route_board / _build_router / astar，确认它有几层信号层、"
    "过孔代价、节点/网络预算、布线顺序，别猜。"
    "3) 禁止用完全相同的参数再跑一次 pcb_route。"
)
_QUALITY_STALL_ABORT = (
    "本轮强制中止：关键指标连续 {rounds} 次没有改善（{detail}）。"
    "不要继续调用工具，直接回答：已经试过哪些策略、各自的指标变化、当前卡在哪个硬约束。"
    "不要用「下一步我打算…」这种计划式结尾，也不要把步骤/方案菜单丢给我执行；能自己决定的就直接接着做。"
    "只有花钱/不可逆删除/改硬件规格（层数·器件型号·封装·板框）/对外发送这类硬边界才列出来等我确认。"
)
_PROBE_FAMILY_NUDGE = (
    "你已经用同一类命令重复探测 {count} 次（{family}），每次都要付出工具耗时和上下文。"
    "重复同类探测不会自己得出结论：先写清「这次探测想验证哪个假设、如果结果为 A/B 分别怎么做」；"
    "如果答案不改变下一步动作，就不要跑。"
)
_PROBE_FAMILY_WARN = (
    "同类探测已经 {count} 次（{family}）。立刻停止继续写/跑探测脚本："
    "把已知事实收敛成一次修改或一个阻塞结论；工具做不到的硬约束直接汇报。"
)
TOOL_RESULT_MAX_CHARS = 12_000
# 429 限流重试：同后端最多再试 2 次，退避 3s / 6s
TOOL_CALL_RETRIES = 2
TOOL_CALL_RETRY_BACKOFF = 3.0


def _event_preview(result, limit: int = 200) -> str:
    """把工具结果压成一行预览，供流式事件展示。"""
    if isinstance(result, str):
        text = result
    else:
        try:
            text = json.dumps(result, ensure_ascii=False)
        except Exception:
            text = str(result)
    text = text.replace("\n", " ").strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _tool_result_text(result, session_id: str = "", tool_name: str = "") -> str:
    """把工具返回的 dict 压成模型可读的文本。

    超长时全文落盘到 workspace/.spill/，上下文里只留头尾预览和路径，
    模型可以用 read_file 回读，不再永久丢失中间内容。
    """
    if isinstance(result, str):
        text = result
    else:
        try:
            text = json.dumps(result, ensure_ascii=False)
        except Exception:
            text = str(result)
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text

    try:
        from cortexia_spill import spill_text
        from cortexia_workspace import DEFAULT_WORKSPACE

        spilled = spill_text(
            text,
            workspace_root=DEFAULT_WORKSPACE,
            session_id=session_id or "default",
            tool_name=tool_name or "tool",
        )
        # 落盘路径写进 _meta.artifacts，模型和账本都能知道完整输出在哪
        if isinstance(result, dict) and "全文已保存到工作区" in spilled:
            match = re.search(r"全文已保存到工作区 ([^。\s]+)。", spilled)
            if match:
                meta = result.get("_meta")
                if not isinstance(meta, dict):
                    meta = {}
                    result["_meta"] = meta
                artifacts = meta.get("artifacts")
                if not isinstance(artifacts, list):
                    artifacts = []
                    meta["artifacts"] = artifacts
                item = {"kind": "spill", "path": match.group(1)}
                if item not in artifacts:
                    artifacts.append(item)
        return spilled
    except Exception:
        # 落盘不可用时退回截断，保证循环不中断
        return text[:TOOL_RESULT_MAX_CHARS] + "\n... [工具结果已截断]"


def _anthropic_messages(tool_messages: list) -> list:
    """把统一的工具消息转换成 Anthropic messages 格式。"""
    out: list = []
    for item in tool_messages:
        role = item.get("role")
        if role == "assistant" and item.get("tool_calls"):
            blocks = []
            if item.get("content"):
                blocks.append({"type": "text", "text": content_to_text(item["content"])})
            for call in item["tool_calls"]:
                blocks.append({
                    "type": "tool_use",
                    "id": call["id"],
                    "name": call["name"],
                    "input": call.get("input") or {},
                })
            out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            out.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": item["tool_call_id"],
                    "content": item.get("content") or "",
                }],
            })
        elif item.get("content"):
            out.append({"role": role, "content": to_anthropic_content(item["content"])})
    return out


def _openai_messages(system_prompt: str, tool_messages: list) -> list:
    """把统一的工具消息转换成 OpenAI chat 格式。"""
    out: list = []
    if system_prompt:
        out.append({"role": "system", "content": system_prompt})
    for item in tool_messages:
        role = item.get("role")
        if role == "assistant" and item.get("tool_calls"):
            out.append({
                "role": "assistant",
                "content": item.get("content") or None,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("input") or {}, ensure_ascii=False),
                        },
                    }
                    for call in item["tool_calls"]
                ],
            })
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": item["tool_call_id"],
                "content": item.get("content") or "",
            })
        elif item.get("content"):
            out.append({"role": role, "content": item["content"]})
    return out


def _call_anthropic_tools(
    backend: dict,
    system_prompt: str,
    tool_messages: list,
    tools: list,
) -> tuple[str, list, str]:
    """Anthropic 协议一次请求。返回 (文本, 工具调用, 错误)。"""
    model = _backend_model(backend)
    payload = {
        "model": model,
        "max_tokens": int(backend.get("max_tokens") or LLM_MAX_TOKENS),
        "system": system_prompt,
        "messages": _anthropic_messages(tool_messages),
    }
    # 服务端只接受非空 tools；不带工具的操作（分词、概念抽取等）不能传 []
    if tools:
        payload["tools"] = tools
    base = (backend.get("endpoint") or "https://api.anthropic.com").rstrip("/")
    if base.endswith("/v1/messages"):
        url = base
    elif base.endswith("/v1"):
        url = f"{base}/messages"
    else:
        url = f"{base}/v1/messages"
    header_name = backend.get("auth_header") or "x-api-key"
    prefix = backend.get("auth_prefix")
    if prefix is None:
        prefix = ""
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        header_name: f"{prefix}{backend.get('api_key', '')}",
    }
    try:
        import requests as _req
        resp = _req.post(url, json=payload, headers=headers, timeout=(10, 120), verify=False)
        if resp.status_code != 200:
            return "", [], f"HTTP {resp.status_code}: {resp.text[:300]}"
        body = resp.json()
    except ImportError:
        import urllib.request
        import urllib.error
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return "", [], f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}"
        except Exception as e:
            return "", [], str(e)
    except Exception as e:
        return "", [], str(e)

    texts: list[str] = []
    calls: list = []
    for block in body.get("content") or []:
        if block.get("type") == "text":
            texts.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            calls.append({
                "id": block.get("id") or f"toolu_{len(calls)}",
                "name": block.get("name", ""),
                "input": block.get("input") or {},
            })
    return "\n".join(t for t in texts if t), calls, ""


def _call_openai_tools(
    backend: dict,
    system_prompt: str,
    tool_messages: list,
    tools: list,
) -> tuple[str, list, str]:
    """OpenAI 兼容协议一次请求。返回 (文本, 工具调用, 错误)。"""
    model = _backend_model(backend)
    endpoint = (backend.get("endpoint") or "").rstrip("/")
    if not endpoint:
        return "", [], "endpoint 未配置"
    payload = {
        "model": model,
        "messages": _openai_messages(system_prompt, tool_messages),
        "max_tokens": int(backend.get("max_tokens") or LLM_MAX_TOKENS),
        "temperature": 0.0,
    }
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    # OpenAI 协议用 parameters，Anthropic 用 input_schema
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]
        payload["tool_choice"] = "auto"
    header_name = backend.get("auth_header") or "Authorization"
    prefix = backend.get("auth_prefix")
    if prefix is None:
        prefix = "Bearer " if header_name.lower() == "authorization" else ""
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        header_name: f"{prefix}{backend.get('api_key', '')}",
    }
    url = _openai_chat_url(endpoint)
    try:
        import requests as _req
        resp = _req.post(
            url, json=payload, headers=headers,
            timeout=(10, 120), verify=False,
        )
        if resp.status_code != 200:
            return "", [], f"HTTP {resp.status_code}: {resp.text[:300]}"
        body = resp.json()
    except ImportError:
        import urllib.request
        import urllib.error
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return "", [], f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}"
        except Exception as e:
            return "", [], str(e)
    except Exception as e:
        return "", [], str(e)

    choices = body.get("choices") or []
    if not choices:
        return "", [], f"响应无 choices: {str(body)[:200]}"
    message = choices[0].get("message") or {}
    calls = []
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except json.JSONDecodeError:
            args = {}
        calls.append({
            "id": call.get("id") or f"call_{len(calls)}",
            "name": fn.get("name", ""),
            "input": args if isinstance(args, dict) else {},
        })
    return message.get("content") or "", calls, ""


def _backend_supports_vision(backend: dict) -> bool:
    """后端是否具备看图能力：视觉标记或模态属于理解类。"""
    if backend_supports_vision(backend):
        return True
    return _modality_supports(_entry_modality(backend), "vision")


def _select_call_backends(cfg: dict, requires_vision: bool = False,
                          backend_name: str = "", model: str = "") -> list[dict]:
    """工具调用选后端。

    所有启用供应商的对话模型按优先级排；给了 backend_name/model（来自设置页
    「工具循环」操作）时，把选中的（供应商, 模型）条目插到最前面，其余仍作为
    失败兜底；带图请求只留视觉后端。带图时如果选中的后端自己支持视觉，仍然
    置顶（否则模型看了图就被换到优先级靠前的另一个后端）；不支持视觉的自然被
    过滤掉，退回按优先级的视觉后端。
    """
    backends = get_backends_for_tier(cfg)
    if backend_name or model:
        chosen = None
        for b in backends:
            if backend_name and b.get("name") != backend_name:
                continue
            if model and b.get("model") != model:
                continue
            chosen = b
            break
        if chosen is None and backend_name:
            for provider in cfg.get("llm_backends") or []:
                if not isinstance(provider, dict):
                    continue
                if provider.get("name") != backend_name:
                    continue
                if provider.get("enabled", True) is False:
                    continue
                models = [
                    m for m in _provider_models(provider)
                    if (m.get("kind") or "chat") == "chat"
                ]
                pick = None
                if model:
                    pick = next((m for m in models if m.get("id") == model), {"id": model})
                elif models:
                    pick = models[0]
                if pick:
                    chosen = _backend_entry(provider, pick)
                break
        if chosen is not None:
            backends = [chosen] + [
                b for b in backends
                if not (b.get("name") == chosen.get("name")
                        and b.get("model") == chosen.get("model"))
            ]
    if requires_vision:
        backends = [b for b in backends if _backend_supports_vision(b)]
    # 失败冷却中的后端排到最后（工具循环选定的模型也一样，死了就让位给健康的）
    try:
        import cortexia_llm_health as _llm_health

        backends = _llm_health.healthy_first(
            backends,
            key=lambda b: (str(b.get("name") or ""),
                           str(b.get("model") or _backend_model(b) or "")),
        )
    except Exception:
        pass
    return backends


def call_llm_with_tools(
    cfg: dict,
    system_prompt: str,
    tool_messages: list,
    tools: list,
    requires_vision: bool = False,
    backend_name: str = "",
    model: str = "",
) -> tuple[str, list, str]:
    """依次尝试后端，返回第一个成功的 (文本, 工具调用, 错误)。

    模型原生 Function Calling：由模型自己决定调用哪个工具，不做任何前置意图推断。
    429 限流是瞬时的，同一个后端重试几次再换下一个。
    requires_vision: 消息里带图片时，只尝试声明了视觉能力的后端。
    backend_name/model: 设置页「工具循环」操作选定的后端/模型，命中时置顶优先。
    """
    backends = _select_call_backends(cfg, requires_vision, backend_name, model)
    if not backends:
        return "", [], ("没有支持视觉的 LLM 后端" if requires_vision
                        else "没有可用的 LLM 后端")
    # 隐私遮罩：工具消息与工具调用参数出网前替换敏感值，
    # 返回的文本和工具调用参数再还原（还原后的参数用于真实执行工具）
    try:
        import cortexia_privacy

        _privacy_engine = cortexia_privacy.get_engine()
    except Exception:
        _privacy_engine = None
    if _privacy_engine is not None and _privacy_engine.enabled:
        sp_out = _privacy_engine.mask_text(system_prompt or "")[0]
        tool_messages_out = [
            {
                **item,
                "content": _privacy_engine.mask_content(item.get("content")),
                "tool_calls": (
                    [{**c, "input": _privacy_engine.mask_content(c.get("input"))}
                     for c in item.get("tool_calls") or []]
                    if item.get("tool_calls") else None
                ),
            }
            for item in tool_messages
        ]
    else:
        sp_out, tool_messages_out = system_prompt, tool_messages

    last_error = ""
    for backend in backends:
        kind = backend.get("type", "anthropic")
        model_name = _backend_model(backend)
        _meter.set_backend_hint(f"{backend.get('name', '?')} · {model_name}")
        for attempt in range(TOOL_CALL_RETRIES + 1):
            started = time.time()
            if kind in ("openai", "openai_compat"):
                text, calls, error = _call_openai_tools(
                    backend, sp_out, tool_messages_out, tools
                )
            else:
                text, calls, error = _call_anthropic_tools(
                    backend, sp_out, tool_messages_out, tools
                )
            if (_privacy_engine is not None and _privacy_engine.enabled
                    and not error):
                text = _privacy_engine.unmask_text(text)
                calls = [
                    {**c, "input": _privacy_engine.unmask_args(c.get("input") or {})}
                    for c in calls
                ]
            # 空响应（无文本、无工具调用）不算成功：换下一个后端兜底，
            # 别把空字符串当最终回答返回给循环。
            if not error and not (text or "").strip() and not calls:
                error = "模型返回空内容（没有文本也没有工具调用）"
            _meter.record(
                backend=backend.get("name", "?"),
                model=model_name,
                tier="",
                ok=not error,
                started_at=started,
                prompt_text=(sp_out or "") + _messages_meter_text(tool_messages_out),
                completion_text=text or "",
                error=error or "",
            )
            if not error:
                _llm_log(f"  [LLM] OK {backend.get('name', '?')} (tools)")
                return text, calls, ""
            last_error = error
            if "429" in error and attempt < TOOL_CALL_RETRIES:
                wait = TOOL_CALL_RETRY_BACKOFF * (attempt + 1)
                _llm_log(
                    f"  [LLM] {backend.get('name', '?')} 限流，{wait}s 后重试 "
                    f"({attempt + 1}/{TOOL_CALL_RETRIES})",
                    flush=True,
                )
                time.sleep(wait)
                continue
            _llm_log(f"  [LLM] 工具调用失败 {backend.get('name', '?')}: {error[:200]}", flush=True)
            break
    return "", [], last_error or "没有可用的 LLM 后端"


def run_tool_loop(
    cfg: dict,
    system_prompt: str,
    user_prompt: str,
    tools: list,
    execute_tool,
    max_steps: int = TOOL_LOOP_MAX_STEPS,
    session_id: str = "",
    on_event=None,
    requires_vision: bool = False,
    task_id: str = "",
    background: bool = False,
    max_tool_calls: int | None = None,
    task_brief_fn=None,
    task_observe_fn=None,
    task_gate_fn=None,
    task_checkpoint_fn=None,
    task_report_fn=None,
    task_budget: dict | None = None,
) -> tuple[str, list]:
    """模型自主调用工具的多轮循环。

    background=True 时用于后台工作者：关掉对话交付门控和硬件设计流程
    （不要求 write_file/apply_patch、不自动追加步数额度）。

    execute_tool(name, input) -> dict：执行一个工具（内部负责权限与路径校验）。
    on_event(event: dict)：可选进度回调，用于流式推送。事件类型：
        {"type": "step", "step": n, "max": max_steps}
        {"type": "tool_start", "tool": name, "input": {...}}
        {"type": "tool_result", "tool": name, "ok": bool, "preview": str}
    返回 (最终回答, 工具调用记录)。
    """
    def _emit(event: dict) -> None:
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception:
            pass

    messages: list = [{"role": "user", "content": user_prompt}]
    trace: list = []
    try:
        vision_capable = bool(_select_call_backends(cfg, requires_vision=True))
    except Exception:
        vision_capable = requires_vision
    repeat_counts: dict[tuple, int] = {}
    # 工具循环用哪个模型：设置页「模型操作 → 工具循环」(tools.loop) 选定的后端/模型，
    # 留空则沿用会话层级的默认后端。
    loop_backend = ""
    loop_model = ""
    try:
        import cortexia_llm_ops as _llm_ops

        _loop_sel = _llm_ops.resolve("tools.loop", cfg)
        loop_backend = _loop_sel.get("backend") or ""
        loop_model = _loop_sel.get("model") or ""
    except Exception:
        pass
    loop_cfg = cfg.get("tool_loop") or {}
    max_calls = int(loop_cfg.get("max_tool_calls") or MAX_TOOL_CALLS_PER_TURN)
    if loop_cfg.get("max_steps"):
        max_steps = int(loop_cfg["max_steps"])
    if max_tool_calls is not None:
        max_calls = max(1, int(max_tool_calls))
    task_budget = task_budget or {}
    if task_budget.get("max_steps"):
        max_steps = max(max_steps, int(task_budget["max_steps"]))
    if task_budget.get("max_tool_calls"):
        max_calls = max(max_calls, int(task_budget["max_tool_calls"]))
    task_wall_limit = float(task_budget.get("max_wall_seconds") or 0)
    loop_started = time.monotonic()
    task_gate_nudges = 0
    task_compact_checkpointed = False
    total_calls = 0
    budget_hit = False
    requires_delivery = (False if background else _requires_delivery(user_prompt))
    hardware_flow = (False if background else _is_hardware_design_task(user_prompt))
    hw_continuations = 0
    hw_cont_limit = int(loop_cfg.get("hardware_continuations", HW_CONTINUATION_SLICES))
    # 收益递减续写（学习 CC tokenBudget）：配置了 char_budget 时启用，按累计输出
    # 字符是否还在增长决定续写还是停，替代纯粹的"硬件续几段"。
    char_budget = int(task_budget.get("char_budget")
                      or loop_cfg.get("char_budget") or 0)
    budget_tracker = new_budget_tracker()
    output_chars = 0
    if hardware_flow:
        # 硬件流程要串起选型/建工程/放置/排版/布线/导出，额度要够一整块板的完整流程
        max_calls = max(max_calls, int(loop_cfg.get("hardware_max_tool_calls")
                                       or HW_DEFAULT_CALLS))
        max_steps = max(max_steps, int(loop_cfg.get("hardware_max_steps")
                                       or HW_DEFAULT_STEPS))
    hw_nudges = 0
    empty_retries = 0
    write_done = False
    read_after_write = False
    verify_nudged = False
    delivery_nudges = 0
    budget_warned = False
    emergency_used = False
    fail_streak: dict[str, int] = {}
    strategy_blocked: set[str] = set()
    strategy_nudged: set[str] = set()
    hw_audit_fail: dict[str, str] = {"sch": "", "pcb": ""}
    hw_audit_nudges = 0
    # 原地打转看门狗（可在 config.tool_loop 覆盖；设为 0 关闭对应档位）
    stall_nudge_at = int(loop_cfg.get("stall_nudge_at", STALL_NUDGE_AT) or 0)
    stall_warn_at = int(loop_cfg.get("stall_warn_at", STALL_WARN_AT) or 0)
    stall_stop_at = int(loop_cfg.get("stall_stop_at", STALL_STOP_AT) or 0)
    stall_steps = 0
    stall_aborted = False
    # 停摆看门狗命中的「重复无意义尝试」：本轮不再执行这些族/签名，但不中止整个任务。
    stall_blocked: dict[str, str] = {}
    stall_step_calls: list = []
    stall_aborts = 0
    # 纯只读 EDA 诊断（读设计规则、查图元、跑 DRC/审计）本身不改板，但在硬件排障里是
    # 必须的步骤。给它有限额度：连续若干步「只有诊断读」时也清零停摆计数，避免在
    # 「先诊断再下手」阶段被误判原地打转中止；额度用完后诊断读不再清零，仍会正常中止。
    stall_diag_budget = int(loop_cfg.get("stall_diag_budget", STALL_DIAG_BUDGET) or 0)
    diag_streak = 0
    # 质量指标看门狗（DRC 违规数 / 未连通网络数等连续不改善就算死结）
    quality_stall_nudge_at = int(loop_cfg.get("quality_stall_nudge_at", QUALITY_STALL_NUDGE_AT) or 0)
    quality_stall_stop_at = int(loop_cfg.get("quality_stall_stop_at", QUALITY_STALL_STOP_AT) or 0)
    qm_best: dict[str, float] = {}
    qm_stall: dict[str, int] = {}
    probe_window: list[str] = []
    probe_nudge_level: dict[str, int] = {}

    step = 0
    while True:
        if step >= max_steps:
            # 步数用尽：先看收益递减续写（配置了 char_budget 时），
            # 否则退回硬件流程的固定续段。
            if char_budget > 0:
                decision, binfo = check_budget(budget_tracker, char_budget, output_chars)
                if decision == "continue":
                    max_calls += HW_CONTINUATION_CALLS
                    max_steps += HW_CONTINUATION_STEPS
                    budget_warned = False
                    messages.append({"role": "user", "content": binfo.get("nudge") or ""})
                    continue
                _emit({"type": "phase", "phase": "budget_stop",
                       "detail": f"预算约 {binfo.get('pct', 0)}%"
                                 + ("，收益递减" if binfo.get("diminishing") else "")})
                break
            if hardware_flow and hw_continuations < hw_cont_limit:
                hw_continuations += 1
                max_calls += HW_CONTINUATION_CALLS
                max_steps += HW_CONTINUATION_STEPS
                budget_warned = False
                messages.append({
                    "role": "user",
                    "content": _HW_CONTINUATION_NUDGE.format(
                        slice=hw_continuations, limit=hw_cont_limit,
                        steps=HW_CONTINUATION_STEPS, calls=HW_CONTINUATION_CALLS),
                })
                continue
            break
        step += 1
        _emit({"type": "step", "step": step, "max": max_steps})
        try:
            import cortexia_abort
            if cortexia_abort.is_aborted(task_id or None):
                return cortexia_abort.abort_message(task_id or None), trace
        except Exception:
            pass
        if task_wall_limit and time.monotonic() - loop_started > task_wall_limit:
            if task_checkpoint_fn:
                try:
                    task_checkpoint_fn("任务时间预算耗尽，自动保存检查点")
                except Exception:
                    pass
            messages.append({"role": "user", "content": _TASK_BUDGET_NUDGE})
            break
        if (task_checkpoint_fn and not task_compact_checkpointed
                and len(str(messages)) > TOOL_LOOP_CONTEXT_BUDGET // 3):
            try:
                task_checkpoint_fn("上下文压缩前自动检查点")
                task_compact_checkpointed = True
            except Exception:
                pass
        messages = _clear_old_tool_results(messages)
        _pre_compact_chars = _messages_chars(messages)
        messages = _compact_tool_messages(cfg, messages, session_id=session_id)
        if _messages_chars(messages) < _pre_compact_chars:
            _post_compact_cleanup(repeat_counts)
        try:
            import cortexia_llm_meter as _lm

            previous_stage = _lm.get_stage()
            _lm.set_stage(f"工具循环 第{step}步")
        except Exception:
            _lm = None
        step_system_prompt = system_prompt
        if task_brief_fn is not None:
            try:
                brief = task_brief_fn() or ""
            except Exception:
                brief = ""
            if brief:
                step_system_prompt = f"{system_prompt}\n\n{brief}"
        try:
            text, calls, error = call_llm_with_tools(
                cfg, step_system_prompt, messages, tools,
                requires_vision=requires_vision,
                backend_name=loop_backend, model=loop_model)
        finally:
            if _lm is not None:
                try:
                    _lm.set_stage(previous_stage)
                except Exception:
                    pass
        output_chars += len(text or "")
        if error:
            return f"ERROR: {error}", trace
        if not calls:
            # 空响应（文本为空、也没调工具）：模型没给出任何可用输出，
            # 直接当最终回答会让整轮以空消息结束（前几轮空转就是这么来的）。
            if not (text or "").strip():
                if empty_retries < EMPTY_RESPONSE_RETRIES:
                    empty_retries += 1
                    _emit({"type": "phase", "phase": "retry",
                           "detail": f"模型返回空响应，重试 {empty_retries}/{EMPTY_RESPONSE_RETRIES}"})
                    # 不追加空 assistant 消息（Anthropic 会跳过空内容导致连续 user）
                    messages.append({"role": "user", "content": _EMPTY_RESPONSE_NUDGE})
                    continue
                return _EMPTY_RESPONSE_FALLBACK.format(calls=total_calls), trace
            empty_retries = 0
            # 硬件流程：审计还有未通过项时不能结束交付，拉回去继续修
            if hardware_flow:
                unresolved = [f"{scope}: {detail}"
                              for scope, detail in hw_audit_fail.items() if detail]
                if unresolved and hw_audit_nudges < HW_FLOW_NUDGE_LIMIT:
                    hw_audit_nudges += 1
                    messages.append({"role": "assistant", "content": text})
                    messages.append({
                        "role": "user",
                        "content": _HW_UNRESOLVED_NUDGE.format(detail="；".join(unresolved)),
                    })
                    continue
            # 硬件设计长流程中途停下 → 拉回继续做，别把进度汇报当最终回答
            if (hardware_flow and hw_nudges < HW_FLOW_NUDGE_LIMIT
                    and _stalled_hardware(text)):
                hw_nudges += 1
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": _HW_FLOW_NUDGE})
                continue
            # 只说了“我来改/先写入”但没有真的调用工具时，不要把它当最终回答
            if (requires_delivery and not write_done
                    and delivery_nudges < DELIVERY_NUDGE_LIMIT
                    and not _needs_clarification(text)
                    and (_promises_edit(text) or step == 0)):
                delivery_nudges += 1
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": _DELIVERY_NUDGE})
                continue
            task_gate = {}
            if task_gate_fn is not None and not background and not _needs_clarification(text):
                try:
                    task_gate = task_gate_fn() or {}
                except Exception:
                    task_gate = {}
                if (task_gate and not task_gate.get("ready")
                        and task_gate.get("should_continue")
                        and task_gate_nudges < 2):
                    task_gate_nudges += 1
                    if task_checkpoint_fn is not None:
                        try:
                            task_checkpoint_fn("任务闸门触发：继续执行未完成项")
                        except Exception:
                            pass
                    messages.append({"role": "assistant", "content": text})
                    remaining = "；".join((task_gate.get("remaining") or [])[:8])
                    messages.append({
                        "role": "user",
                        "content": _TASK_CONTINUE_NUDGE.format(
                            remaining=remaining or task_gate.get("summary") or "未完成"),
                    })
                    continue
            notice = ""
            if task_gate and not task_gate.get("ready"):
                remaining = "；".join((task_gate.get("remaining") or [])[:8])
                notice = (f"\n\n[任务未完成：{task_gate.get('summary') or '还有未通过项'}。"
                          f"{remaining}]")
            if requires_delivery and not write_done and not hardware_flow:
                notice = ("\n\n[未完成实际修改：本轮没有调用写入工具，"
                          "以上只是说明，不是已落盘的改动。]")
            elif write_done and not read_after_write:
                notice = ("\n\n[已写入但没有回读验证：请下一轮先 read_file / grep_search "
                          "确认改动真的落盘，再继续。]")
            return (text or "") + notice, trace
        messages.append({"role": "assistant", "content": text, "tool_calls": calls})
        empty_retries = 0

        task_hints: list[str] = []
        step_hints: list[str] = []
        step_progress = False
        step_diag = False
        step_quality_seen = False
        step_quality_improved = False
        step_calls: list = []
        for call in calls:
            if total_calls >= max_calls:
                budget_hit = True
                break
            total_calls += 1
            name = call["name"]
            tool_input = call.get("input") or {}
            stall_key = _stall_call_key(name, tool_input)
            stall_fam = _stall_call_family(name, tool_input)
            step_calls.append((stall_key, stall_fam))
            count, reminder = _repeat_reminder(repeat_counts, name, tool_input)
            _emit({"type": "tool_start", "tool": name, "input": tool_input})
            try:
                import cortexia_abort
                if cortexia_abort.is_aborted(task_id or None):
                    return cortexia_abort.abort_message(task_id or None), trace
            except Exception:
                pass
            executed = False
            if stall_key in stall_blocked or stall_fam in stall_blocked:
                target = stall_fam if stall_fam in stall_blocked else stall_key
                result = {
                    "error": _STALL_ATTEMPT_BLOCKED.format(target=target),
                    "error_code": "REPEATED_ATTEMPT_ABORTED",
                    "ok": False,
                }
            elif name in strategy_blocked or fail_streak.get(name, 0) >= STRATEGY_BLOCK_AT:
                result = {
                    "error": f"{name} 本轮已连续失败 {fail_streak.get(name, 0)} 次，"
                             "已暂停该工具。请换工具或换方式，或把阻塞说明清楚后继续其它部分。"
                }
                strategy_blocked.add(name)
            elif count > MAX_IDENTICAL_CALLS:
                result = {
                    "error": f"同一调用（{name}）已连续 {count - 1} 次，"
                             "结果不会变。请换参数、换工具，或直接基于已有信息回答。"
                }
            elif (emergency_used and requires_delivery and not write_done
                  and name not in WRITE_TOOLS and name != "read_file"):
                result = {
                    "error": "当前是交付额度：只允许 write_file / apply_patch "
                             "和 read_file 回读，不能再做探索。"
                }
            else:
                executed = True
                try:
                    result = execute_tool(name, tool_input)
                except Exception as exc:
                    result = {"error": f"{name} 执行失败: {exc}"}
            trace.append({"name": name, "input": tool_input, "result": result})
            if executed and _tool_progress_signal(name, tool_input, result):
                step_progress = True
            elif executed and _tool_diag_signal(name, tool_input, result):
                step_diag = True
            if executed:
                q = _quality_signal(name, result)
                if q:
                    step_quality_seen = True
                    qfam, qval = q
                    prev_q = qm_best.get(qfam)
                    if prev_q is None or qval < prev_q:
                        qm_best[qfam] = qval
                        qm_stall[qfam] = 0
                        step_quality_improved = True
                    else:
                        qm_stall[qfam] = qm_stall.get(qfam, 0) + 1
                family = _call_family(name, tool_input)
                if family:
                    probe_window.append(family)
                    if len(probe_window) > PROBE_FAMILY_WINDOW:
                        del probe_window[:len(probe_window) - PROBE_FAMILY_WINDOW]
                    fam_count = probe_window.count(family)
                    level = probe_nudge_level.get(family, 0)
                    if fam_count >= PROBE_FAMILY_WARN_AT and level < 2:
                        probe_nudge_level[family] = 2
                        step_hints.append(_PROBE_FAMILY_WARN.format(
                            count=fam_count, family=family[:120]))
                    elif fam_count >= PROBE_FAMILY_NUDGE_AT and level < 1:
                        probe_nudge_level[family] = 1
                        step_hints.append(_PROBE_FAMILY_NUDGE.format(
                            count=fam_count, family=family[:120]))
            stage_reports: list = []
            if task_observe_fn is not None and isinstance(result, dict):
                try:
                    directive = task_observe_fn(name, result) or {}
                except Exception:
                    directive = {}
                hint = str(directive.get("message") or "").strip()
                if hint:
                    task_hints.append("[任务看门狗] " + hint)
                if isinstance(directive.get("reports"), list):
                    stage_reports = directive["reports"]
            if hardware_flow:
                scope, detail = _audit_failure_from_tool(name, result)
                if scope and detail is not None:
                    hw_audit_fail[scope] = detail
            if executed:
                fail_streak[name] = (fail_streak.get(name, 0) + 1
                                     if _result_hard_failed(result) else 0)
            if name in WRITE_TOOLS and not _result_failed(result):
                write_done = True
            elif (write_done and name in
                  ("read_file", "grep_search", "glob_files", "execute_command")
                  and not _result_failed(result)):
                read_after_write = True
            _emit({
                "type": "tool_result",
                "tool": name,
                "ok": not _result_failed(result),
                "preview": _event_preview(result),
                **_result_event_fields(result),
            })
            if stage_reports and task_report_fn is not None:
                # 阶段成果汇报：只发事件/推送，不中断循环、不等用户
                try:
                    task_report_fn(stage_reports)
                except Exception:
                    pass
            if result.get("aborted"):
                return cortexia_abort.abort_message(task_id or None), trace
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": _tool_result_text(result, session_id=session_id, tool_name=name),
            })

            # 工具返回截图路径时：配置了图片识别模型就先走 vision.recognize（流式里能看到
            # 这次模型调用），识别结果作为文字回给主模型；主模型本身能看图时再把原图附上。
            if isinstance(result, dict):
                image_paths = result.get("image_paths") or result.get("_images") or []
                vision_ready = False
                try:
                    import cortexia_llm_ops as _vops
                    vision_ready = bool(
                        _vops.enabled()
                        and (_vops.operation_configured("vision.recognize", cfg) or vision_capable)
                    )
                except Exception:
                    _vops = None
                    vision_ready = False
                if image_paths and (vision_capable or vision_ready):
                    parts: list = []
                    for raw_path in image_paths[:2]:
                        try:
                            from cortexia_files import _encode_image_part

                            part, _img_err = _encode_image_part(Path(str(raw_path)))
                        except Exception:
                            part = None
                        if part:
                            parts.append(part)
                    if parts:
                        vision_text = ""
                        if vision_ready and _vops is not None:
                            try:
                                vision_text = _vops.call_operation(
                                    "vision.recognize",
                                    "你是图像理解助手。只描述图中能确认的内容，不要猜测。",
                                    [{"type": "text", "text": (
                                        f"工具 {name} 返回了一张图片。请识别可见文字、标注、"
                                        "界面元素、表格/图表和布局，供主模型继续判断。")}, *parts],
                                    requires_vision=True,
                                ) or ""
                                if str(vision_text).startswith("ERROR:"):
                                    vision_text = ""
                            except Exception:
                                vision_text = ""
                        hint = "这是刚截取的屏幕，请结合图像判断。"
                        if vision_text.strip():
                            hint = (f"工具 {name} 返回的图片识别结果：\n{vision_text.strip()}\n\n"
                                    + hint)
                        if vision_capable:
                            messages.append({"role": "user", "content": [
                                {"type": "text", "text": hint}, *parts]})
                            requires_vision = True
                        else:
                            messages.append({"role": "user", "content": hint})

            if reminder:
                messages.append({"role": "user", "content": reminder})

            if ((requires_delivery or hardware_flow) and not write_done
                    and not budget_warned
                    and total_calls >= max_calls - DELIVERY_BUDGET_RESERVE):
                budget_warned = True
                remain = max(max_calls - total_calls, 0)
                messages.append({
                    "role": "user",
                    "content": (_HW_BUDGET_WARNING if hardware_flow
                                else _BUDGET_WARNING).format(remain=remain),
                })

        # 任务看门狗提示必须等所有 tool 响应回填后再发，否则会插在
        # assistant(tool_calls) 和 tool 消息之间，破坏消息顺序。
        for hint in task_hints:
            messages.append({"role": "user", "content": hint})
        for hint in step_hints:
            messages.append({"role": "user", "content": hint})

        # 质量指标看门狗：DRC 违规数 / 未连通网络数这些「越低越好」的指标连续不变，
        # 就算每次工具都成功、也说明在原地打转（死结），必须换策略或中止。
        if (qm_stall and (requires_delivery or hardware_flow or write_done)
                and not budget_hit):
            q_max = max(qm_stall.values())
            if quality_stall_stop_at and q_max >= quality_stall_stop_at:
                bad = ", ".join(
                    f"{fam}={qm_best.get(fam):g} 停留 {qm_stall[fam]} 次"
                    for fam in qm_stall if qm_stall[fam] >= quality_stall_stop_at)
                stall_steps = max(stall_steps, q_max)
                stall_aborted = True
                try:
                    import cortexia_experience as _ce
                    _ce.record_low_efficiency(
                        "quality_stall", f"质量指标连续不降：{bad}",
                        session_id=session_id,
                        tool=",".join(sorted(qm_stall)))
                except Exception:
                    pass
                messages.append({
                    "role": "user",
                    "content": _QUALITY_STALL_ABORT.format(rounds=q_max, detail=bad),
                })
                break
            if (quality_stall_nudge_at and q_max >= quality_stall_nudge_at
                    and step_quality_seen and not step_quality_improved):
                step_progress = False
                bad = ", ".join(
                    f"{fam}={qm_best.get(fam):g} 停留 {qm_stall[fam]} 次"
                    for fam in qm_stall if qm_stall[fam] >= quality_stall_nudge_at)
                nudge = _QUALITY_STALL_NUDGE.format(detail=bad)
                # 布线/DRC 卡住时附上专用排查手册（读失败原因→读实现→禁止同参重跑）
                if any(fam in ("pcb_failed_nets", "pcb_drc")
                       for fam in qm_stall if qm_stall[fam] >= quality_stall_nudge_at):
                    nudge += "\n" + _ROUTER_DEBUG_PLAYBOOK
                messages.append({
                    "role": "user",
                    "content": nudge,
                })

        # 原地打转看门狗：修改类任务 / 硬件流程里连续没有有效进展就提醒。
        # 语义：到阈值不是把整轮任务砍掉，而是仅中止「重复且无意义的那个尝试」
        # （把命中族/签名加入 stall_blocked 后继续循环），让模型换工具/换参数/换路径，
        # 继续做任务其它部分。真正做不完会由步数/调用预算收口。
        # 「有效进展」见 _tool_progress_signal：写到 tmp/ 的探测脚本、只读命令、
        # 失败/超时的工具都不算；但纯只读 EDA 诊断与硬件选型/建工程步骤在额度内
        # 算进展（_tool_diag_signal + STALL_DIAG_BUDGET），让流程能先准备再动手。
        if (requires_delivery or hardware_flow or write_done) and not budget_hit:
            if step_progress or step_quality_improved:
                # 有真实改动，或关键指标（DRC/未连网络）在改善，都算进展：
                # 否则“这轮把 DRC 从 268 降到 47、然后花几步看数据”会被当成原地打转砍掉。
                # 有了真实进展说明之前的死结已换开，解除对旧重复尝试的封锁，允许重新使用。
                stall_steps = 0
                diag_streak = 0
                stall_step_calls.clear()
                stall_blocked.clear()
            elif step_diag and stall_diag_budget and diag_streak < stall_diag_budget:
                # 只读 EDA 诊断/选型/建工程（读规则、查图元、跑 DRC、搜料、开文档）：
                # 硬件流程早期先准备再动手，不算原地打转。额度用完后不再清零。
                diag_streak += 1
                stall_steps = 0
                stall_step_calls.clear()
            else:
                if not step_diag:
                    diag_streak = 0
                stall_steps += 1
                stall_step_calls.append(step_calls)
                stall_minutes = max(int((time.monotonic() - loop_started) / 60.0), 1)
                if stall_stop_at and stall_steps >= stall_stop_at:
                    targets = _stall_block_targets(stall_step_calls)
                    stall_blocked.update(targets)
                    stall_aborts += 1
                    shown = ", ".join(
                        f"{str(k)[:80]}（{v}）" for k, v in list(targets.items())[:4]
                    ) or "本轮重复调用"
                    try:
                        import cortexia_experience as _ce
                        _ce.record_low_efficiency(
                            "stall",
                            f"连续 {stall_steps} 步无有效进展，已中止重复尝试：{shown}",
                            session_id=session_id, tool=locals().get("name", ""))
                    except Exception:
                        pass
                    messages.append({
                        "role": "user",
                        "content": _STALL_ATTEMPT_ABORT_NOTE.format(
                            targets=shown, steps=stall_steps,
                            minutes=stall_minutes, calls=total_calls),
                    })
                    # 只中止重复尝试，不 break：本轮任务继续执行其它部分。
                    stall_steps = 0
                    diag_streak = 0
                    stall_step_calls.clear()
                elif stall_warn_at and stall_steps == stall_warn_at:
                    messages.append({
                        "role": "user",
                        "content": _STALL_WARN_NUDGE.format(
                            steps=stall_steps, minutes=stall_minutes,
                            remain=max(stall_stop_at - stall_steps, 1)),
                    })
                elif stall_nudge_at and stall_steps == stall_nudge_at:
                    messages.append({
                        "role": "user",
                        "content": _STALL_NUDGE.format(
                            steps=stall_steps, minutes=stall_minutes,
                            calls=total_calls),
                    })

        # 同一工具连续失败多次就强制换策略，不允许死磕同一条路
        strategy_hits = []
        for tool_name, streak in list(fail_streak.items()):
            if streak >= STRATEGY_ADJUST_AT and tool_name not in strategy_nudged:
                strategy_nudged.add(tool_name)
                strategy_hits.append(f"{tool_name}×{streak}")
                if streak >= STRATEGY_BLOCK_AT:
                    strategy_blocked.add(tool_name)
        if strategy_hits:
            messages.append({
                "role": "user",
                "content": _STRATEGY_NUDGE.format(detail=", ".join(strategy_hits)),
            })

        if write_done and not read_after_write and not verify_nudged:
            verify_nudged = True
            messages.append({"role": "user", "content": _VERIFY_NUDGE})

        if budget_hit:
            if hardware_flow and hw_continuations < hw_cont_limit:
                # 硬件流程额度用尽但还没做完：自动续期一段，别让用户再喊一次「继续」
                hw_continuations += 1
                max_calls += HW_CONTINUATION_CALLS
                max_steps += HW_CONTINUATION_STEPS
                budget_hit = False
                budget_warned = False
                messages.append({
                    "role": "user",
                    "content": _HW_CONTINUATION_NUDGE.format(
                        slice=hw_continuations, limit=hw_cont_limit,
                        steps=HW_CONTINUATION_STEPS, calls=HW_CONTINUATION_CALLS),
                })
                continue
            if (requires_delivery and not hardware_flow
                    and not write_done and not emergency_used):
                # 探索把预算吃光时，额外给一小段只能用于交付的额度
                emergency_used = True
                max_calls += DELIVERY_EXTRA_CALLS
                budget_hit = False
                messages.append({
                    "role": "user",
                    "content": _EMERGENCY_NUDGE.format(extra=DELIVERY_EXTRA_CALLS),
                })
                continue
            messages.append({
                "role": "user",
                "content": "本轮工具调用已达上限。请基于以上工具结果直接回答用户，不要再调用工具。",
            })
            break

    # 看门狗强制中止时已经给过收尾指令，不再追加「步数用尽」提示（避免模型以为还能继续）
    stall_footer = ""
    if stall_aborted:
        stall_footer = _STALL_FOOTER.format(
            steps=stall_steps,
            minutes=max(int((time.monotonic() - loop_started) / 60.0), 1),
            calls=total_calls)
    else:
        # 步数用尽：再请求一次，要求模型基于已有结果直接作答
        messages.append({
            "role": "user",
            "content": "工具调用步数已用尽。请基于以上工具结果直接回答用户，不要再调用工具。",
        })
    final_system_prompt = system_prompt
    if task_brief_fn is not None:
        try:
            brief = task_brief_fn() or ""
        except Exception:
            brief = ""
        if brief:
            final_system_prompt = f"{system_prompt}\n\n{brief}"
    text, _, error = call_llm_with_tools(
        cfg, final_system_prompt, messages, [], requires_vision=requires_vision,
        backend_name=loop_backend, model=loop_model)
    if error:
        return f"ERROR: {error}", trace
    text = (text or "").strip()
    if not text:
        return _EMPTY_RESPONSE_FALLBACK.format(calls=total_calls) + stall_footer, trace
    if stall_aborted:
        text += stall_footer
    elif requires_delivery and not write_done and not hardware_flow:
        text += ("\n\n[未完成实际修改：本轮没有调用写入工具，"
                 "以上只是说明，不是已落盘的改动。]")
    elif write_done and not read_after_write:
        text += ("\n\n[已写入但没有回读验证：请下一轮先 read_file / grep_search "
                 "确认改动真的落盘，再继续。]")
    if task_gate_fn is not None and not background:
        try:
            gate = task_gate_fn() or {}
        except Exception:
            gate = {}
        if gate and not gate.get("ready"):
            remaining = "；".join((gate.get("remaining") or [])[:8])
            text += (f"\n\n[任务未完成：{gate.get('summary') or '还有未通过项'}。"
                     f"{remaining}]")
    return text, trace


# 连续重复调用同一工具同一参数时，在这些次数上注入提醒（不阻断）
REPEAT_REMINDER_THRESHOLDS = (3, 5, 8)

# 同一工具连续失败（换参数也算）到这个次数，注入“换策略”提醒；到更高次数直接暂停该工具
STRATEGY_ADJUST_AT = 3
STRATEGY_BLOCK_AT = 6

# 工具循环内的上下文预算：超过后压缩旧段
TOOL_LOOP_CONTEXT_BUDGET = 120_000
TOOL_LOOP_RETAIN_MESSAGES = 10

# 旧工具结果微清理：只清单条 tool 消息，不调 LLM、不改对话结构。
# 预算真正超标时再交给 _compact_tool_messages 做整体摘要。
TOOL_RESULT_KEEP_RECENT = 6
TOOL_RESULT_CLEAR_MIN_CHARS = 1_500
TOOL_RESULT_CLEAR_KEEP_HEAD = 600
_TOOL_RESULT_CLEARED = (
    "[旧工具结果已清理：内容较长且已不在最近几步。"
    "需要时重新调用该工具，或按落盘路径用 read_file 回读]"
)

_COMPACT_INSTRUCTION = """把上面的对话压缩成一份结构化检查点，让另一个模型能无损接续工作。
严格按下面的 Markdown 结构输出，每一节都要保留，用简短的条目而不是段落，空的地方写 (none)：

## 主要请求与意图
## 关键技术概念
## 涉及的文件
## 错误与修复
## 待办事项
## 当前进展
## 下一步
## 关键上下文

规则：
- 保留确切的文件路径、命令、错误原文、标识符和数值。
- 忠实记录用户的明确要求和纠正。
- 不要提到这次压缩本身。
- 只输出检查点文本，不要调用工具。"""


def _messages_meter_text(messages: list) -> str:
    """计量用文本：图片只留标记，不把 base64 计进 token 估算。"""
    lines: list[str] = []
    for item in messages or []:
        role = item.get("role", "?")
        lines.append(f"{role}: {content_to_text(item.get('content'))}")
        for call in item.get("tool_calls") or []:
            lines.append(
                f"{role} tool {call.get('name')}: "
                f"{json.dumps(call.get('input') or {}, ensure_ascii=False)}"
            )
    return "\n".join(lines)


def _messages_chars(messages: list) -> int:
    total = 0
    for item in messages:
        total += content_chars(item.get("content"))
        for call in item.get("tool_calls") or []:
            total += len(json.dumps(call, ensure_ascii=False))
    return total


def _clear_old_tool_results(messages: list) -> list:
    """把较旧的工具结果压成开头预览，最近几条保持完整。

    只处理 role=tool 的单条消息，不调 LLM、不改对话结构。错误和中止结果
    不清——那些通常很短，而且模型常需要回看原文。长度不到阈值的也不清，
    避免为了省几十个字符反复重写消息。
    """
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if len(tool_idx) <= TOOL_RESULT_KEEP_RECENT:
        return messages
    stale = set(tool_idx[:-TOOL_RESULT_KEEP_RECENT])
    out: list = []
    changed = False
    for i, item in enumerate(messages):
        if i not in stale:
            out.append(item)
            continue
        content = item.get("content")
        if (not isinstance(content, str)
                or len(content) <= TOOL_RESULT_CLEAR_MIN_CHARS
                or '"error"' in content[:200]
                or '"aborted"' in content[:200]):
            out.append(item)
            continue
        head = content[:TOOL_RESULT_CLEAR_KEEP_HEAD].rstrip()
        # 落盘结果的路径在头 4K 之后，清理时要单独保留，否则模型失去回读入口
        spill_note = ""
        if "全文已保存到工作区" in content:
            match = re.search(r"全文已保存到工作区 ([^。]+)。", content)
            if match:
                spill_note = (
                    f"\n\n[全文曾保存到 {match.group(1)}，"
                    "可用 read_file / grep_search 回读]"
                )
        cleared = dict(item)
        cleared["content"] = f"{head}{spill_note}\n\n{_TOOL_RESULT_CLEARED}"
        out.append(cleared)
        changed = True
    return out if changed else messages


def _compact_tool_messages(cfg: dict, messages: list, session_id: str = "") -> list:
    """工具循环内压缩：超预算时把旧段折叠成一条结构化摘要。

    保留第一条用户消息（原始任务）和最近若干条消息，中间部分交给 LLM 摘要。
    有 session_id 时优先走"会话记忆驱动"压缩（摘要写回会话笔记，可复用）；
    否则退回一次性整段摘要。摘要失败时退回无模型的工具结果裁剪，保证循环不中断。
    """
    if _messages_chars(messages) <= TOOL_LOOP_CONTEXT_BUDGET:
        return messages
    if len(messages) <= TOOL_LOOP_RETAIN_MESSAGES + 2:
        return messages

    if session_id:
        noted = _compact_with_notes(cfg, messages, session_id)
        if noted is not None and _messages_chars(noted) < _messages_chars(messages):
            return noted

    head = messages[:1]
    tail = messages[-TOOL_LOOP_RETAIN_MESSAGES:]
    middle = messages[1:-TOOL_LOOP_RETAIN_MESSAGES]
    if not middle:
        return messages

    transcript = _render_transcript(middle)
    try:
        import cortexia_llm_ops as _llm_ops

        summary = _llm_ops.call_operation(
            "chat.compact", "你是一个上下文压缩器。",
            f"{transcript}\n\n{_COMPACT_INSTRUCTION}",
        )
        if not summary:
            summary = call_llm_with_failover(
                cfg, "你是一个上下文压缩器。", f"{transcript}\n\n{_COMPACT_INSTRUCTION}"
            )
    except Exception:
        summary = ""

    if not summary or summary.startswith("ERROR:"):
        # 摘要不可用：至少把旧工具结果裁剪到预算内
        middle = [_prune_message(item) for item in middle]
        return _drop_orphan_tools(head + middle + tail)

    checkpoint = {
        "role": "user",
        "content": (
            "这是一份自动生成的检查点，压缩了先前一段对话以节省上下文。"
            "把其中的内容当作已确立的背景，直接在此基础上继续，不要复述它。\n\n"
            f"<compacted-summary>\n{summary.strip()}\n</compacted-summary>"
        ),
    }
    return _drop_orphan_tools(head + [checkpoint] + tail)


def _render_transcript(messages: list) -> str:
    lines: list[str] = []
    for item in messages:
        role = item.get("role")
        if role == "assistant":
            if item.get("content"):
                lines.append(f"助手：{item['content']}")
            for call in item.get("tool_calls") or []:
                lines.append(f"助手调用工具 {call.get('name')}：{json.dumps(call.get('input') or {}, ensure_ascii=False)}")
        elif role == "tool":
            lines.append(f"工具结果：{item.get('content') or ''}")
        else:
            lines.append(f"用户：{content_to_text(item.get('content'))}")
    return "\n".join(lines)


def _prune_message(item: dict) -> dict:
    """把单条消息的内容裁到头 4K + 尾 1K。"""
    content = item.get("content")
    if not isinstance(content, str) or len(content) <= 5_000:
        return item
    pruned = dict(item)
    pruned["content"] = (
        content[:4_000]
        + "\n\n[... 中间内容已裁剪 ...]\n\n"
        + content[-1_000:]
    )
    return pruned


_COMPACT_NOTES_MERGE = """把下面这段即将从上下文里丢弃的对话，合并进已有的会话笔记，输出完整笔记。
已有的会话笔记是更早阶段累积的结论，必须保留；用新对话更新它。

已有笔记：
{previous}

即将丢弃的对话：
{transcript}

输出更新后的完整笔记，固定四节（每节用短条目，空的写 (none)）：
## 目标与当前进展
## 用户明确要求与纠正
## 已确认的事实与结论
## 未决问题与下一步

规则：
- 保留确切的文件路径、命令、错误原文、标识符、数值。
- 用户明确纠正过的东西必须保留，写清楚"不要做什么"。
- 只根据材料整理，不要编。
- 不要提到"压缩""丢弃"这类过程本身。
- 只输出笔记，不要调用工具。"""


def _compact_with_notes(cfg: dict, messages: list, session_id: str) -> list | None:
    """会话记忆驱动的压缩：把中段并入会话笔记，用累积笔记当压缩摘要。

    相比纯 LLM 一次性重摘要，摘要结果写回会话笔记，变成可复用/可注入/可恢复的
    记忆，而不是丢掉。失败返回 None，由调用方退回旧的整段摘要逻辑。
    """
    if not session_id:
        return None
    head = messages[:1]
    tail = messages[-TOOL_LOOP_RETAIN_MESSAGES:]
    middle = messages[1:-TOOL_LOOP_RETAIN_MESSAGES]
    if not middle:
        return None
    try:
        import cortexia_session_memory as _sm

        previous = _sm.load(session_id) or "(none)"
    except Exception:
        return None
    transcript = _render_transcript(middle)
    prompt = _COMPACT_NOTES_MERGE.format(
        previous=previous[-2400:], transcript=transcript)
    notes = ""
    try:
        import cortexia_llm_ops as _llm_ops

        notes = _llm_ops.call_operation(
            "chat.compact", "你是一个会话笔记整理器。", prompt) or ""
        if not notes or notes.startswith("ERROR:"):
            notes = call_llm_with_failover(
                cfg, "你是一个会话笔记整理器。", prompt)
    except Exception:
        notes = ""
    if not notes or notes.startswith("ERROR:"):
        return None
    try:
        _sm.save_raw(session_id, notes)
    except Exception:
        pass
    checkpoint = {
        "role": "user",
        "content": (
            "这是本会话到目前为止累积的进展笔记，压缩了先前一段对话。"
            "把其中的内容当作已确立的背景，直接在此基础上继续，不要复述它。\n\n"
            f"<session-notes>\n{notes.strip()}\n</session-notes>"
        ),
    }
    return _drop_orphan_tools(head + [checkpoint] + tail)


# 收益递减续写：没到预算且不在打转就继续，打转就停（学习 CC 的 tokenBudget）。
BUDGET_COMPLETION_PCT = 0.9
BUDGET_DIMINISH_CHARS = 500


def _drop_orphan_tools(messages: list) -> list:
    """删掉找不到对应 assistant tool_calls 的 tool 消息。

    压缩边界可能把 assistant(tool_calls) 留在被折叠的中段、把它的 tool 结果留在尾部，
    形成 orphan tool_result，OpenAI/Anthropic 都会报错。这里从前往后扫，保证每条
    tool 消息的 tool_call_id 都能在前面找到声明，否则丢弃该条。
    """
    declared: set[str] = set()
    out: list = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            for c in m.get("tool_calls") or []:
                cid = c.get("id")
                if cid:
                    declared.add(cid)
            out.append(m)
        elif role == "tool":
            if m.get("tool_call_id") in declared:
                out.append(m)
            # else：孤儿 tool 结果，丢弃
        else:
            out.append(m)
    return out


def new_budget_tracker() -> dict:
    return {"continuations": 0, "last": 0, "last_delta": 0}


def check_budget(tracker: dict, budget_chars: int, turn_chars: int) -> tuple[str, dict]:
    """判断是否继续续写。

    返回 ("continue", {"pct", "nudge"}) 或 ("stop", {"diminishing", "pct"})。
    预算 <= 0 一律 stop（不启用续写）。
    """
    if not budget_chars or budget_chars <= 0:
        return "stop", {"diminishing": False, "pct": 0}
    pct = int(round(turn_chars / budget_chars * 100))
    delta = turn_chars - int(tracker.get("last") or 0)
    diminishing = (
        int(tracker.get("continuations") or 0) >= 3
        and delta < BUDGET_DIMINISH_CHARS
        and int(tracker.get("last_delta") or 0) < BUDGET_DIMINISH_CHARS
    )
    if not diminishing and turn_chars < budget_chars * BUDGET_COMPLETION_PCT:
        tracker["continuations"] = int(tracker.get("continuations") or 0) + 1
        tracker["last"] = turn_chars
        tracker["last_delta"] = delta
        nudge = (
            f"上下文预算已用到约 {pct}%，还有余量。任务没做完就继续做，"
            "不要停在这里汇报，也不要问用户要不要继续。"
        )
        return "continue", {"pct": pct, "nudge": nudge}
    return "stop", {"diminishing": diminishing, "pct": pct}


def _post_compact_cleanup(repeat_counts: dict) -> None:
    """压缩后清理按消息/工具调用序列索引的状态。

    只清与"最近几步连续相同调用"相关的计数——压缩把消息段折叠后，跨越压缩边界的
    连续重复统计不再成立。停滞/质量看门狗衡量的是行为，不依赖消息 id，故意不清。
    """
    try:
        repeat_counts.clear()
    except Exception:
        pass


def _result_failed(result) -> bool:
    """工具结果算不算失败（未完成）：优先看统一封套 _meta.status。

    success / running 才算成功；partial / failed / aborted / timeout /
    budget_exceeded 都算未完成（aborted 仍按旧语义不算失败连击）。
    没有 _meta 的旧结果退回看 error / ok。
    """
    if not isinstance(result, dict):
        return False
    if result.get("aborted"):
        return False
    meta = result.get("_meta")
    if isinstance(meta, dict):
        status = str(meta.get("status") or "").strip().lower()
        if status:
            return status not in ("success", "running")
    return bool(result.get("error")) or result.get("ok") is False


def _result_hard_failed(result) -> bool:
    """算不算「该工具真的失败了」——用于连续失败计数/暂停工具。

    与 _result_failed 的区别：partial 但如果带 undo（确实改了东西）不算硬失败，
    避免 pcb_route 正常的部分成功（少数网络没通）被当成连续失败把工具锁死。
    """
    if not isinstance(result, dict):
        return False
    if result.get("aborted"):
        return False
    meta = result.get("_meta")
    if isinstance(meta, dict):
        status = str(meta.get("status") or "").strip().lower()
        if status == "partial":
            return not bool(meta.get("undo"))
        if status:
            return status not in ("success", "running")
    return bool(result.get("error")) or result.get("ok") is False


def _result_event_fields(result) -> dict:
    """从 _meta 里摘出流式 tool_result 事件要带的字段。"""
    if not isinstance(result, dict):
        return {}
    meta = result.get("_meta")
    if not isinstance(meta, dict):
        return {}
    evidence = meta.get("evidence")
    evidence_ok = None
    if isinstance(evidence, list) and evidence:
        evidence_ok = all(
            bool(e.get("ok")) for e in evidence if isinstance(e, dict))
    return {
        "run_id": meta.get("run_id") or "",
        "status": meta.get("status") or "",
        "duration_ms": meta.get("duration_ms") or 0,
        "summary": meta.get("summary") or "",
        "evidence_ok": evidence_ok,
    }


def _repeat_reminder(repeat_counts: dict, tool_name: str, tool_input: dict) -> tuple[int, str]:
    """记录一次调用，返回 (连续次数, 提醒文本)。

    只统计完全相同的调用（工具名 + 参数，参数按 key 排序后比较）。
    不同调用会重置计数，避免把交替调用误判成循环。
    """
    try:
        key = (tool_name, json.dumps(tool_input, ensure_ascii=False, sort_keys=True))
    except Exception:
        key = (tool_name, str(tool_input))

    previous = repeat_counts.get(key, 0)
    repeat_counts.clear()
    repeat_counts[key] = previous + 1
    count = repeat_counts[key]
    if count not in REPEAT_REMINDER_THRESHOLDS:
        return count, ""

    preview = key[1][:300]
    if count == REPEAT_REMINDER_THRESHOLDS[0]:
        return count, (
            f"你已经连续 {count} 次用完全相同的参数调用 {tool_name}。"
            "先仔细看上一次的结果，判断是继续等、换个参数，还是直接基于已有信息回答。"
        )
    return count, (
        f"提醒：{tool_name} 已被连续调用 {count} 次，参数完全一样：{preview}\n"
        "重复同样的调用不会得到新信息。请改变做法，或者直接用现有结果作答。"
    )


# ---------------------------------------------------------------------------
# Markdown / YAML helpers
# ---------------------------------------------------------------------------

def safe_write(path: Path, content: str, encoding: str = "utf-8") -> bool:
    """Write text file with error handling. Returns True on success."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding=encoding)
        return True
    except (OSError, PermissionError) as e:
        print(f"  写入失败 {path}: {e}")
        return False




def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a Markdown string into frontmatter (YAML) and body.

    Normalizes 'tags' field (string→list) and auto-migrates domain→tags.
    """
    # Strip UTF-8 BOM (Windows Notepad often adds it)
    if text and text[0] == "﻿":
        text = text[1:]
    if frontmatter:
        post = frontmatter.loads(text)
        fm = dict(post)
        body = post.content
    else:
        # Fallback: manual YAML extraction
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return {}, text
        yaml_lines = []
        start = 1
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
            yaml_lines.append(lines[i])
        yaml_text = "\n".join(yaml_lines)
        body = "\n".join(lines[start:])
        fm = _simple_yaml_parse(yaml_text)
    # Normalize tags field
    if "tags" in fm:
        if isinstance(fm["tags"], str):
            fm["tags"] = [t.strip() for t in fm["tags"].split(",") if t.strip()]
        elif not isinstance(fm["tags"], list):
            fm["tags"] = [str(fm["tags"])]
    elif not isinstance(fm.get("tags"), list):
        fm["tags"] = []
    # Lazy migrate: domain → tags if tags empty
    if not fm.get("tags") and fm.get("domain"):
        domains = fm["domain"]
        if isinstance(domains, str):
            domains = [d.strip() for d in domains.split(",") if d.strip()]
        if isinstance(domains, list) and domains:
            fm["tags"] = domains
    return fm, body


def _simple_yaml_parse(text: str) -> dict:
    """Very basic YAML parser for simple key: [value] structures.

    Handles:
      - string values: "text"
      - array values: [a, b, c]
      - number values: 0.5, 3
      - empty values: (nothing after colon)
    """
    result = {}
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            # Array: [a, b, c]
            items = [
                item.strip().strip('"').strip("'")
                for item in value[1:-1].split(",")
                if item.strip()
            ]
            result[key] = items
        elif value.startswith('"') and value.endswith('"'):
            result[key] = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            result[key] = value[1:-1]
        else:
            try:
                result[key] = int(value)
            except ValueError:
                try:
                    result[key] = float(value)
                except ValueError:
                    result[key] = value if value else None
    return result


def read_experience_notes(
    vault_dir: Path,
    domain: Optional[str] = None,
    limit: int = 5,
    since: Optional[date] = None,
) -> list[dict]:
    """Read experience note files, returning parsed frontmatter + body."""
    notes = []
    exp_dir = vault_dir / "经验"
    if not exp_dir.exists():
        exp_dir = vault_dir / "知识"
    if not exp_dir.exists():
        return notes

    for md_file in sorted(exp_dir.rglob("*.md"), reverse=True):
        if since and md_file.stat().st_mtime < datetime.combine(since, datetime.min.time()).timestamp():
            continue
        text = md_file.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        if fm.get("type") != "经验":
            continue
        if domain and domain not in fm.get("domain", []):
            continue
        notes.append({
            "path": md_file.relative_to(vault_dir),
            "title": md_file.stem,
            "frontmatter": fm,
            "body": body,
        })
        if len(notes) >= limit:
            break

    return notes


# ---------------------------------------------------------------------------
# Ingest helpers — file I/O, slug, movement
# ---------------------------------------------------------------------------

def extract_text_from_file(file_path: Path) -> str:
    """Extract readable text from .md, .txt, .pdf, or .docx files."""
    suffix = file_path.suffix.lower()

    if suffix in (".md", ".txt"):
        return file_path.read_text(encoding="utf-8").strip()

    elif suffix == ".pdf":
        try:
            import fitz  # PyMuPDF
        except ImportError:
            print(f"  跳过 {file_path.name}: 需要 'pip install pymupdf'")
            return ""
        try:
            import time as _time
            doc = fitz.open(str(file_path))
            total = len(doc)
            if total == 0:
                doc.close()
                return ""

            # 预检：读前3页判断是否为扫描件/图片PDF
            scanned_pages = 0
            for i in range(min(3, total)):
                page = doc[i]
                text = page.get_text().strip()
                images = page.get_images()
                if len(text) < 20 and images:
                    scanned_pages += 1

            is_scanned = scanned_pages >= 2  # 前3页中≥2页无文字有图
            if is_scanned:
                print(f"  [{file_path.name}] ⚠️ 疑似扫描件/图片PDF，文字内容极少，尝试提取中...")

            # 逐页提取带超时（每页5秒）和进度
            text_parts = []
            for i in range(total):
                t0 = _time.time()
                page = doc[i]
                try:
                    page_text = page.get_text().strip()
                except Exception:
                    page_text = ""
                elapsed = _time.time() - t0
                if elapsed > 5:
                    print(f"  [{file_path.name}] 第{i+1}页耗时{elapsed:.0f}s，继续...")
                if page_text:
                    text_parts.append(page_text)
                # 进度：每5页或首尾页提示
                if total > 10 and (i == 0 or i == total - 1 or (i + 1) % 10 == 0):
                    print(f"  [{file_path.name}] 提取进度: {i+1}/{total}页", end="\r", flush=True)

            doc.close()
            if total > 10:
                print()  # 换行清除进度行
            result = "\n\n".join(text_parts).strip()

            if is_scanned and len(result) < 100:
                print(f"  [{file_path.name}] ⚠️ 提取文字极少（{len(result)}字符），可能是纯图片PDF，建议OCR处理")
            return result
        except Exception as e:
            print(f"  读取PDF失败 {file_path.name}: {e}")
            return ""

    elif suffix in (".docx",):
        try:
            from docx import Document
        except ImportError:
            print(f"  跳过 {file_path.name}: 需要 'pip install python-docx'")
            return ""
        try:
            doc = Document(str(file_path))
            return "\n".join(p.text for p in doc.paragraphs).strip()
        except Exception as e:
            print(f"  读取DOCX失败 {file_path.name}: {e}")
            return ""

    else:
        try:
            return file_path.read_text(encoding="utf-8").strip()
        except Exception:
            return ""


def chunk_text(
    text: str,
    max_chars: int = 12000,
    overlap: int = 500,
) -> list[tuple[int, str, int, int]]:
    """Split text by character count, breaking at paragraph boundaries.

    Pure size-based chunking — no heading hierarchy assumptions.
    Each chunk targets max_chars, then walks backward to the nearest
    paragraph break (\\n\\n) for clean split. Overlap prepends tail
    context from previous chunk.

    Args:
        text: Full document text.
        max_chars: Target max chars per chunk.
        overlap: Chars of tail from previous chunk to prepend to next chunk.

    Returns:
        [(index, chunk_text, start_pos, end_pos), …]  (0-based index)
    """
    if len(text) <= max_chars:
        return [(0, text, 0, len(text))]

    chunks: list[tuple[int, str, int, int]] = []
    start = 0

    def _prev_break(pos: int) -> int:
        """Walk backward from pos to nearest paragraph break or newline."""
        if pos >= len(text):
            pos = len(text)
        lookback = text[max(0, pos - 1000):pos]
        # Paragraph break
        idx = lookback.rfind('\n\n')
        if idx != -1:
            return max(0, pos - 1000) + idx + 2
        # Single newline
        idx = lookback.rfind('\n')
        if idx != -1:
            return max(0, pos - 1000) + idx + 1
        # No break found — split at position anyway
        return pos

    def _next_break(pos: int) -> int:
        """Walk forward from pos to nearest paragraph break or newline."""
        lookahead = text[pos:pos + 1000]
        # Paragraph break
        idx = lookahead.find('\n\n')
        if idx != -1:
            return pos + idx + 2
        # Single newline
        idx = lookahead.find('\n')
        if idx != -1:
            return pos + idx + 1
        # Fallback
        return min(len(text), pos + max_chars)

    chunk_idx = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            end = _prev_break(end)
            # Ensure each chunk has at least 1000 chars (avoid tiny tail chunks)
            if end - start < 1000 and end < len(text):
                end = _next_break(end)
        else:
            end = len(text)

        chunk_text_str = text[start:end]

        # Prepend overlap from previous chunk
        if chunk_idx > 0:
            ov = text[max(0, start - overlap):start]
            # Find last paragraph break in overlap region for clean context boundary
            ov_break = ov.rfind('\n')
            if ov_break != -1 and ov_break < len(ov) - 1:
                ov = ov[ov_break + 1:]
            if not chunk_text_str.startswith('\n'):
                chunk_text_str = '\n' + chunk_text_str
            chunk_text_str = ov + chunk_text_str

        chunks.append((chunk_idx, chunk_text_str, start, end))
        chunk_idx += 1
        start = end

    return chunks


def slugify(text: str) -> str:
    """Generate a filename-safe slug from Chinese/English text."""
    s = text.strip().lower()
    s = re.sub(r'[\s_]+', '-', s)
    s = re.sub(r'[^\w\-一-鿿]', '', s)
    s = re.sub(r'-+', '-', s)
    s = s.strip('-')
    return s[:30] if s else "untitled"


def unique_filepath(path: Path) -> Path:
    """If path exists, append _2, _3, etc. until unique."""
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    counter = 2
    while (parent / f"{stem}_{counter}{suffix}").exists():
        counter += 1
    return parent / f"{stem}_{counter}{suffix}"


def move_to_processed(source: Path, vault_dir: Path) -> Path:
    """Move a file to 已处理/ with a timestamp prefix."""
    processed_dir = vault_dir / "已处理"
    processed_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = processed_dir / f"{timestamp}_{source.name}"
    dest = unique_filepath(dest)
    shutil.move(str(source), str(dest))
    return dest


def _get_primary_group(fm: dict) -> str:
    """Get the primary grouping name from domain, tags, or fallback."""
    if fm.get("domain"):
        domains = fm["domain"]
        if isinstance(domains, str):
            domains = [d.strip() for d in domains.split(",") if d.strip()]
        if isinstance(domains, list) and domains and domains[0] != "未分类":
            return domains[0]
    if fm.get("tags"):
        tags = fm["tags"]
        if isinstance(tags, list) and tags:
            return tags[0]
        if isinstance(tags, str):
            return tags.strip()
    return "未分类"


def write_experience_note(
    fm: dict, body: str, slug: str, vault_dir: Path
) -> Path:
    """Write an experience note to 知识/{domain}/{date}-{slug}.md.

    经验目录已并入 知识/，靠 frontmatter 的 type: 经验 区分。
    Handles domain as array [a, b] or string "a, b".
    Falls back to tags[0] if domain is empty.
    """
    domains = fm.get("domain", [])
    # Normalize domain: string -> list
    if isinstance(domains, str):
        domains = [d.strip() for d in domains.split(",") if d.strip()]
    if not isinstance(domains, list) or not domains:
        domains = ["未分类"]
    fm["domain"] = domains  # store back as list for YAML serialization

    primary_domain = _get_primary_group(fm)
    exp_dir = vault_dir / "知识" / primary_domain
    exp_dir.mkdir(parents=True, exist_ok=True)

    date_str = date.today().strftime("%Y-%m-%d")
    filename = f"{date_str}-{slug}.md"
    target = exp_dir / filename
    target = unique_filepath(target)

    # Reconstruct YAML frontmatter
    fm_lines = ["---"]
    for key, value in fm.items():
        if isinstance(value, list):
            fm_lines.append(f"{key}: [{', '.join(str(v) for v in value)}]")
        elif isinstance(value, bool):
            fm_lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, float):
            fm_lines.append(f"{key}: {value}")
        elif isinstance(value, int):
            fm_lines.append(f"{key}: {value}")
        elif value is None:
            fm_lines.append(f"{key}: ")
        else:
            if " " in str(value) or "\n" in str(value):
                fm_lines.append(f'{key}: "{value}"')
            else:
                fm_lines.append(f'{key}: {value}')
    fm_lines.append("---")

    content = "\n".join(fm_lines) + "\n\n" + body
    target.write_text(content, encoding="utf-8")
    return target


def update_wikilinks(target_path: Path, related_titles: list[str]) -> None:
    """Replace placeholder '- [[]]' lines with actual wikilinks."""
    text = target_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    new_lines = []
    in_related = False
    placeholder_count = 0
    link_idx = 0

    for line in lines:
        if line.strip() == "## 相关经验":
            in_related = True
            new_lines.append(line)
            continue

        if in_related and placeholder_count < 2:
            if re.match(r'^-\s*\[\s*\[\s*\]\s*\]', line):
                if link_idx < len(related_titles):
                    new_lines.append(f"- [[{related_titles[link_idx]}]]")
                    link_idx += 1
                else:
                    new_lines.append("- [[]]")
                placeholder_count += 1
                continue

        if in_related and line.strip() and not line.startswith("-"):
            in_related = False

        new_lines.append(line)

    target_path.write_text("\n".join(new_lines), encoding="utf-8")


def update_frontmatter_field(filepath: Path, key: str, value) -> bool:
    """Update a single YAML frontmatter field in a markdown file.
    Handles various value types (str, int, float, list).
    Returns True if updated, False if field not found.
    """
    text = filepath.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return False
    pattern = re.compile(rf'^{re.escape(key)}\s*:')
    for i in range(1, end):
        if pattern.match(lines[i]):
            if isinstance(value, list):
                new_val = f"{key}: [{', '.join(str(v) for v in value)}]"
            elif isinstance(value, bool):
                new_val = f"{key}: {'true' if value else 'false'}"
            elif isinstance(value, (int, float)):
                new_val = f"{key}: {value}"
            elif value is None:
                new_val = f"{key}: "
            else:
                sv = str(value)
                if " " in sv or "\n" in sv:
                    new_val = f'{key}: "{value}"'
                else:
                    new_val = f"{key}: {value}"
            lines[i] = new_val
            filepath.write_text("\n".join(lines), encoding="utf-8")
            return True
    if isinstance(value, list):
        new_line = f"{key}: [{', '.join(str(v) for v in value)}]"
    elif isinstance(value, (int, float)):
        new_line = f"{key}: {value}"
    else:
        new_line = f'{key}: "{value}"' if value else f"{key}: "
    lines.insert(end, new_line)
    filepath.write_text("\n".join(lines), encoding="utf-8")
    return True


def append_activation_log(note_path: Path, log_entry: dict) -> None:
    """Append an activation log entry to the bottom of a note.
    log_entry fields: date, situation, strategy, result, deviation, new_confidence, failure_condition.
    """
    text = note_path.read_text(encoding="utf-8")
    activation_header = "## 激活日志"
    log_text = (
        f"\n### {log_entry['date']}（第 {log_entry['activation_number']} 次激活）\n"
        f"- 情境：{log_entry.get('situation', '')}\n"
        f"- 策略：{log_entry.get('strategy', '')}\n"
        f"- 结果：{log_entry.get('result', '')}\n"
        f"- 偏差：{log_entry.get('deviation', '')}\n"
        f"- 更新 confidence: {log_entry.get('old_confidence', '')} \u2192 {log_entry.get('new_confidence', '')}\n"
    )
    if log_entry.get("failure_condition"):
        log_text += f"- 新增失效条件：{log_entry['failure_condition']}\n"
    if activation_header in text:
        text += log_text
    else:
        text += f"\n\n{activation_header}\n{log_text}"
    note_path.write_text(text, encoding="utf-8")


def find_similar_notes(text: str, vault_dir: Path, limit: int = 5) -> list[dict]:
    """Find experience notes related to the given text by keyword matching."""
    exp_dir = vault_dir / "经验"
    if not exp_dir.exists():
        exp_dir = vault_dir / "知识"
    if not exp_dir.exists():
        return []
    words = set(re.findall(r'[\w\u4e00-\u9fff]{2,}', text.lower()))
    stop_words = {"我们", "他们", "这个", "那个", "什么", "怎么", "可以", "没有", "自己",
                  "一个", "知道", "因为", "所以", "但是", "如果", "还是", "就是", "虽然",
                  "而且", "然后", "最后", "开始", "现在", "已经", "觉得", "需要", "是否",
                  "不是", "可能", "比如", "还有", "之后", "之前", "应该", "不能", "不会"}
    keywords = words - stop_words
    if not keywords:
        return []
    scored = []
    for md_file in exp_dir.rglob("*.md"):
        try:
            c = md_file.read_text(encoding="utf-8")[:2000].lower()
            fm, _ = parse_frontmatter(c)
            if fm.get("type") != "经验":
                continue
            score = sum(1 for w in keywords if w in c)
            if score > 0:
                scored.append({"path": md_file.relative_to(vault_dir),
                               "title": md_file.stem,
                               "frontmatter": fm,
                               "score": score})
        except Exception:
            continue
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:limit]


def write_ignore_note(
    source_file: Path, reason: str, vault_dir: Path
) -> Path:
    """Write a reason note to 元笔记/忽略/."""
    ignore_dir = vault_dir / "元笔记" / "忽略"
    ignore_dir.mkdir(parents=True, exist_ok=True)

    date_str = date.today().strftime("%Y-%m-%d")
    note_name = f"{date_str}_{slugify(source_file.stem)}_ignored.md"
    target = ignore_dir / note_name
    target = unique_filepath(target)

    content = (
        f'---\ntype: 忽略理由\nsource: "{source_file.name}"\n'
        f'date: {date_str}\nreason: "{reason}"\n---\n\n'
        f"# 忽略说明\n\n来源文件：{source_file.name}\n\n原因：{reason}\n"
    )
    target.write_text(content, encoding="utf-8")
    return target


def write_error_note(
    source_file: Path, error_msg: str, vault_dir: Path
) -> Path:
    """Write an error note to 元笔记/忽略/."""
    ignore_dir = vault_dir / "元笔记" / "忽略"
    ignore_dir.mkdir(parents=True, exist_ok=True)

    date_str = date.today().strftime("%Y-%m-%d")
    note_name = f"{date_str}_{slugify(source_file.stem)}_error.md"
    target = ignore_dir / note_name
    target = unique_filepath(target)

    content = (
        f'---\ntype: 处理错误\nsource: "{source_file.name}"\n'
        f'date: {date_str}\nerror: "{error_msg[:200]}"\n---\n\n'
        f"# 处理错误\n\n来源文件：{source_file.name}\n\n"
        f"错误信息：{error_msg}\n"
    )
    target.write_text(content, encoding="utf-8")
    return target


def list_ingest_files(vault_dir: Path) -> list[Path]:
    """Return processable files from 待处理/ directory."""
    ingest_dir = vault_dir / "待处理"
    if not ingest_dir.exists():
        return []

    valid_suffixes = {".md", ".txt", ".pdf", ".docx"}
    files = []
    for f in sorted(ingest_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in valid_suffixes:
            files.append(f)
    return files


def parse_multi_type_result(result: str) -> list[tuple[str, dict, str]]:
    """Parse AI response containing multiple ===TYPE: xxx=== blocks.

    Returns list of (note_type, frontmatter_dict, body_text).
    """
    if not result or result.strip() == "NO_EXPERIENCE_FOUND":
        return []

    type_blocks = []
    # Split on ===TYPE: markers, preserving type names
    parts = re.split(r'===TYPE:\s*', result)
    for part in parts[1:]:  # skip anything before first ===TYPE:
        part = part.strip()
        # Extract type name (first line)
        lines = part.splitlines()
        if not lines:
            continue
        type_name = lines[0].strip().rstrip('=')
        # Everything after the type line is YAML+body
        content = "\n".join(lines[1:]).strip()
        if not content:
            continue
        # Strip code fences
        if content.startswith("```"):
            fence_lines = content.splitlines()
            content = "\n".join(fence_lines[1:-1]) if len(fence_lines) > 2 else content
        fm, body = parse_frontmatter(content)
        if fm:  # only add if we got something parseable
            type_blocks.append((type_name, fm, body))

    return type_blocks


def write_typed_note(
    note_type: str, fm: dict, body: str, slug: str, vault_dir: Path
) -> Path:
    """Write a note to the correct folder based on its type.

    Types map to:
    - 经验  -> 知识/{domain}/（经验目录已并入知识，靠 type 区分）
    - 想法  -> 知识/{domain}/
    - 知识  -> 知识/{domain}/
    - 创新  -> 知识/{domain}/
    - 画像  -> 元笔记/个人画像/
    - 系统设定 -> 元笔记/系统设定/{domain}/
    - 模板  -> 元笔记/交互模板/

    Falls back to tags[0] if domain is empty.
    """
    # Normalize domain
    domains = fm.get("domain", [])
    if isinstance(domains, str):
        domains = [d.strip() for d in domains.split(",") if d.strip()]
    if not isinstance(domains, list) or not domains:
        domains = ["未分类"]
    fm["domain"] = domains

    # Determine folder
    primary = _get_primary_group(fm)
    if note_type == "画像":
        out_dir = vault_dir / "元笔记" / "个人画像"
    elif note_type == "系统设定":
        out_dir = vault_dir / "元笔记" / "系统设定" / primary
    elif note_type == "模板":
        out_dir = vault_dir / "元笔记" / "交互模板"
    else:
        # 经验, 想法, 知识, 创新 all go to 知识/
        out_dir = vault_dir / "知识" / primary

    out_dir.mkdir(parents=True, exist_ok=True)

    # Filename
    date_str = date.today().strftime("%Y-%m-%d")
    filename = f"{date_str}-{slug}.md"
    target = out_dir / filename
    target = unique_filepath(target)

    # Auto-set updated_at
    fm["updated_at"] = date.today().isoformat()

    # Reconstruct YAML frontmatter
    fm_lines = ["---"]
    for key, value in fm.items():
        if isinstance(value, list):
            fm_lines.append(f"{key}: [{', '.join(str(v) for v in value)}]")
        elif isinstance(value, bool):
            fm_lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, float):
            fm_lines.append(f"{key}: {value}")
        elif isinstance(value, int):
            fm_lines.append(f"{key}: {value}")
        elif value is None:
            fm_lines.append(f"{key}: ")
        else:
            if " " in str(value) or "\n" in str(value):
                fm_lines.append(f'{key}: "{value}"')
            else:
                fm_lines.append(f'{key}: {value}')
    fm_lines.append("---")

    content = "\n".join(fm_lines) + "\n\n" + body
    target.write_text(content, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Auto-link: 新笔记 → 提取概念 → 匹配旧笔记 → 写入 [[链接]]
# ---------------------------------------------------------------------------

_AUTO_LINK_CACHE = None  # lazy load

def _load_link_cache(vault_dir: Path) -> dict:
    """加载笔记概念缓存 {rel_path: {concepts: [], summary: ""}}"""
    global _AUTO_LINK_CACHE
    if _AUTO_LINK_CACHE is not None:
        return _AUTO_LINK_CACHE
    cache_file = vault_dir / ".cortexia" / "note_abstracts.json"
    if cache_file.exists():
        try:
            _AUTO_LINK_CACHE = json.loads(cache_file.read_text(encoding="utf-8"))
            return _AUTO_LINK_CACHE
        except Exception:
            pass
    _AUTO_LINK_CACHE = {}
    return _AUTO_LINK_CACHE


def _save_link_cache(vault_dir: Path):
    """保存笔记概念缓存"""
    global _AUTO_LINK_CACHE
    if _AUTO_LINK_CACHE is None:
        return
    cache_file = vault_dir / ".cortexia" / "note_abstracts.json"
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(_AUTO_LINK_CACHE, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _get_note_concepts(note_path: Path, cfg: dict, tier: str = "fast",
                       preferred_backend: dict | None = None) -> dict | None:
    """用 LLM 提取一篇笔记的核心概念。返回 {"concepts": [...], "summary": "..."}"""
    text = note_path.read_text(encoding="utf-8")
    # 去掉 frontmatter
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            body = parts[2].strip()
    if len(body) > 2000:
        body = body[:2000]

    prompt = (
        "分析以下笔记内容，输出 JSON（只输出 JSON，不要其他内容）：\n\n"
        + body + "\n\n"
        + '{"concepts": ["概念1", "概念2", "概念3"], "summary": "一句话总结（20字以内）"}'
    )
    try:
        if preferred_backend:
            result = _call_llm_with_preferred(
                cfg, "你是一个概念提取器。", prompt, preferred_backend
            )
            if result and not result.startswith("ERROR:"):
                data = _parse_json_block(result)
                if data:
                    return {"concepts": data.get("concepts", [])[:5], "summary": data.get("summary", "")[:50]}
        # fallback
        result = call_llm_with_failover(cfg, "你是一个概念提取器。", prompt).strip()
        if result and not result.startswith("ERROR:"):
            data = _parse_json_block(result)
            if data:
                return {"concepts": data.get("concepts", [])[:5], "summary": data.get("summary", "")[:50]}
    except Exception:
        pass
    return None


def _parse_json_block(result: str) -> dict | None:
    """从 LLM 回复里抠出 JSON 对象（容忍 ``` 围栏和前后杂字）。"""
    result = (result or "").strip()
    if result.startswith("```"):
        result = result.split("\n", 1)[1] if "\n" in result else result[3:]
        result = result.rsplit("\n```", 1)[0] if "\n```" in result else result
    try:
        data = json.loads(result)
        return data if isinstance(data, dict) else None
    except Exception:
        pass
    start, end = result.find("{"), result.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(result[start:end + 1])
            return data if isinstance(data, dict) else None
        except Exception:
            return None
    return None


def auto_link_new_note(note_path: Path, vault_dir: Path, cfg: dict, tier: str = "fast",
                       preferred_backend: dict | None = None):
    """对新笔记提取概念，匹配旧笔记，写入 [[链接]]。"""
    rel = str(note_path.relative_to(vault_dir)).replace("\\", "/")
    cache = _load_link_cache(vault_dir)

    # 1. 尝试提取概念（短笔记可能失败）
    new_abstract = _get_note_concepts(note_path, cfg, tier, preferred_backend)
    new_concepts = set(c.lower().strip() for c in new_abstract["concepts"] if c) if new_abstract else set()

    # 2. 读取 frontmatter 获取 tags/dir
    _text_all = note_path.read_text(encoding="utf-8")
    _fm, _ = parse_frontmatter(_text_all)
    note_tags = set(_fm.get("tags") if isinstance(_fm.get("tags"), list)
                    else [s.strip() for s in _fm.get("tags", "").split(",") if s.strip()]
                    if isinstance(_fm.get("tags"), str) else [])
    note_dir = str(Path(rel).parent)

    # 3. 多策略匹配
    scored = []
    for rel_path, ab in cache.items():
        if rel_path == rel:
            continue
        old_concepts = set(c.lower().strip() for c in ab.get("concepts", []) if c)
        old_tags = set(ab.get("tags", []))
        # 旧缓存没有 dir 字段 → 从路径反推
        old_dir = ab.get("dir", "") or str(Path(rel_path).parent)

        best = 0.0
        # 策略1：概念 Jaccard 相似度
        if new_concepts and old_concepts:
            overlap = len(new_concepts & old_concepts)
            total = len(new_concepts | old_concepts)
            best = max(best, overlap / total if total > 0 else 0)
        # 策略2：标签重叠（权重 0.6）
        if best < 0.01 and note_tags and old_tags:
            tag_overlap = len(note_tags & old_tags)
            tag_total = len(note_tags | old_tags)
            best = max(best, tag_overlap / tag_total * 0.6 if tag_total > 0 else 0)
        # 策略3：同目录后备（权重 0.15）
        if best < 0.01 and old_dir and old_dir == note_dir:
            best = max(best, 0.15)
        if best > 0:
            scored.append((best, rel_path, ab.get("summary", "")))

    scored.sort(key=lambda x: -x[0])

    # 策略4（终极后备）：标题关键词匹配
    if not scored:
        stem = Path(rel).stem.lower()
        # 按 -_ 切分，滤掉纯数字、ignored、停用词
        kw_candidates = re.split(r'[-_ ]+', stem)
        keywords = set()
        for w in kw_candidates:
            w = w.strip()
            if not w or w.isdigit() or w == 'ignored':
                continue
            if w in {'of', 'the', 'and', 'or', 'in', 'for', 'to', 'a', 'an', 'is', 'on', 'at', 'by'}:
                continue
            keywords.add(w)
        if keywords:
            kw_scored = []
            for rel_path, ab in cache.items():
                if rel_path == rel:
                    continue
                old_stem = Path(rel_path).stem.lower()
                old_kw = set(re.split(r'[-_ ]+', old_stem))
                old_kw = {w for w in old_kw if w.strip() and not w.isdigit() and w != 'ignored'}
                overlap = len(keywords & old_kw)
                if overlap > 0:
                    kw_scored.append((overlap * 0.1, rel_path, ab.get("summary", "")))
            kw_scored.sort(key=lambda x: -x[0])
            scored = kw_scored[:3]

    top = scored[:3]

    # 4. 不论有没有匹配，都写入缓存供后续匹配
    cache[rel] = {
        "concepts": list(new_concepts),
        "summary": new_abstract.get("summary", "") if new_abstract else "",
        "tags": list(note_tags),
        "dir": note_dir,
    }
    _save_link_cache(vault_dir)

    if not top:
        return

    # 读取新笔记，追加 [[相关笔记]]
    current = note_path.read_text(encoding="utf-8")
    link_lines = ["\n## 相关笔记"]
    for score, rel_path, summary in top:
        display = Path(rel_path).stem  # 完整文件名（图构建器靠这个做精确匹配）
        link_lines.append(f"- [[{display}]]")
    link_text = "\n".join(link_lines)

    if "## 相关笔记" in current:
        # 已存在，追加到已有列表后面（去重）
        before, after = current.split("## 相关笔记", 1)
        existing_links = set()
        for line in after.split("\n"):
            m = re.match(r"- \[\[(.+?)\]\]", line.strip())
            if m:
                existing_links.add(m.group(1))
        new_lines = []
        for line in link_lines[1:]:  # skip "相关笔记" header
            m = re.match(r"- \[\[(.+?)\]\]", line)
            if m and m.group(1) not in existing_links:
                new_lines.append(line)
        if new_lines:
            current = before + "## 相关笔记" + after.rstrip() + "\n" + "\n".join(new_lines) + "\n"
            note_path.write_text(current, encoding="utf-8")
    else:
        current = current.rstrip() + "\n" + link_text + "\n"
        note_path.write_text(current, encoding="utf-8")

    # 补反向链接：在 B、C、D 的底部追加 [[A]]
    my_stem = Path(rel).stem
    for score, rel_path, summary in top:
        tgt_path = vault_dir / rel_path
        if not tgt_path.exists():
            continue
        try:
            tgt_text = tgt_path.read_text(encoding="utf-8")
            if f"[[{my_stem}]]" not in tgt_text:
                tgt_text = tgt_text.rstrip() + f"\n\n[[{my_stem}]]\n"
                tgt_path.write_text(tgt_text, encoding="utf-8")
        except Exception:
            continue
    title_display = Path(rel).stem.split("-", 2)[-1] if "-" in Path(rel).stem else Path(rel).stem
    print(f"  [link] {title_display} → 已关联 {len(top)} 篇笔记")


# ---------------------------------------------------------------------------
# Web Search — 记忆不足时从网络补充知识
# ---------------------------------------------------------------------------

# 可配置的搜索接入点（在 config.json 中设置 search_provider）
# "duckduckgo" = 免费但墙内不可用
# "custom:URL" = 自定义搜索 API, URL 需支持 ?q=QUERY 格式

SEARCH_PROVIDER = os.environ.get("CORTEXIA_SEARCH_PROVIDER", "duckduckgo")


def _search_duckduckgo(query: str, max_results: int) -> list[dict]:
    """Use DuckDuckGo HTML search (free, may be blocked in China)."""
    import requests
    from bs4 import BeautifulSoup

    url = "https://html.duckduckgo.com/html/"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    resp = requests.post(url, data={"q": query}, headers=headers, timeout=3)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    for result in soup.select(".result"):
        if len(results) >= max_results:
            break
        title_el = result.select_one(".result__title a")
        snippet_el = result.select_one(".result__snippet")
        if title_el:
            href = title_el.get("href", "")
            if "uddg=" in str(href):
                from urllib.parse import parse_qs, urlparse
                parsed = urlparse(str(href))
                qs = parse_qs(parsed.query)
                real_url = qs.get("uddg", [str(href)])[0]
            else:
                real_url = str(href)
            results.append({
                "title": title_el.get_text(strip=True),
                "snippet": snippet_el.get_text(strip=True) if snippet_el else "",
                "url": real_url,
            })
    return results


def _search_custom(query: str, max_results: int, endpoint: str) -> list[dict]:
    """Use a custom search API endpoint (configurable in config.json)."""
    import requests

    headers = {"User-Agent": "Cortexia/1.0"}
    try:
        # 支持 {query} 占位符替换，或 ?q=QUERY 自动追加
        if "{query}" in endpoint:
            url = endpoint.replace("{query}", requests.utils.quote(query))
        else:
            sep = "&" if "?" in endpoint else "?"
            url = f"{endpoint}{sep}q={requests.utils.quote(query)}"
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        # 尝试常见返回格式：Bing / Google Custom Search / 通用
        items = data.get("webPages", {}).get("value", data.get("items", data.get("results", [])))
        if not items and isinstance(data, list):
            items = data
        results = []
        for item in items[:max_results]:
            results.append({
                "title": item.get("name", item.get("title", "")),
                "snippet": item.get("snippet", item.get("body", "")),
                "url": item.get("url", item.get("link", "")),
            })
        return results
    except Exception:
        return []


def web_search(query: str, max_results: int = 5) -> list[dict]:
    """搜索网络获取相关知识。返回 [{"title":..., "snippet":..., "url":...}, ...]

    搜索方式按优先级：
    1. 如果 config.json 中有 search_provider=custom:URL，用自定义API
    2. 默认用 DuckDuckGo（免费，但墙内需全局代理）
    """
    import requests

    # 检查配置文件中的自定义搜索
    cfg_path = CONFIG_DIR / "config.json"
    if cfg_path.exists():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            search_cfg = cfg.get("search_provider", "").strip()
            if search_cfg.startswith("custom:"):
                endpoint = search_cfg.split(":", 1)[1]
                results = _search_custom(query, max_results, endpoint)
                if results:
                    return results
                return []
        except Exception:
            pass

    # 默认：DuckDuckGo
    try:
        results = _search_duckduckgo(query, max_results)
        return results
    except requests.exceptions.ConnectTimeout:
        return []
    except requests.exceptions.Timeout:
        return []
    except Exception:
        return []


_EXTRACTION_SYSTEM_PROMPT = (
    "你是一位知识萃取专家兼知识库图书管理员。你擅长从任意文本中提取多种类型的个人知识原子：\n"
    "经验、想法、知识点、创新点、个人画像、系统设定、交互模板。\n"
    "\n"
    "规则：\n"
    "1. 如果文本中没有任何值得提取的内容，只输出：NO_EXPERIENCE_FOUND\n"
    "2. 对于每种类型，用 ===TYPE: 类型名=== 分隔（类型名用中文：经验、想法、知识、创新、画像、系统设定、模板）\n"
    "3. 每种类型的输出 = YAML frontmatter + Markdown body，严格按照指定格式\n"
    "4. domain 和 数组类字段必须用方括号数组格式：[a, b, c]\n"
    "5. tags 是 domain 的补充字段（Obsidian风格），同样使用数组格式 [标签1, 标签2]\n"
    "6. 如果某个字段无法确定，使用 \"-\" 表示\n"
    "7. 不要输出任何解释文字，只输出 ===TYPE=== 分隔的内容块\n"
    "8. 写作风格参考 vault 根目录的 writing_rules.md（反 AI 腔规则：禁用开场套话、形容词堆砌、空泛收尾；先结论后展开；宁短勿水）\n"
)

_EXTRACTION_USER_PROMPT = (
    "请分析以下文本，提取所有有价值的内容。\n"
    "\n"
    "文本内容：\n"
    "\"\"\"\n"
    "{extracted_text}\n"
    "\"\"\"\n"
    "\n"
    "一、如果有【经验】（问题→行动→结果→反思），用以下格式输出：\n"
    "\n"
    "===TYPE: 经验===\n"
    "---\n"
    "type: 经验\n"
    "domain: [领域1, 领域2]\n"
    "tags: [标签1, 标签2]\n"
    "mood: 情绪变化描述\n"
    "energy: 高/中/低\n"
    "confidence: 0.5\n"
    'trigger: "触发情境"\n'
    'outcome: "结果"\n'
    'cost: "代价"\n'
    "pattern_tag: [标签1, 标签2]\n"
    "---\n"
    "\n"
    "# 经验原子: {{标题}}\n"
    "\n"
    "## 情境\n> ...\n"
    "## 当时的假设\n> ...\n"
    "## 行动链\n1. ...\n2. ...\n"
    "## 预期结果 vs 实际结果\n- 预期：... - 实际：...\n"
    "## 偏差分析\n> ...\n"
    "## 情绪/能量状态\n- 开始时：... - 结束时：...\n"
    "\n"
    "二、如果有【想法】（灵感、点子、假说、创意），用以下格式输出：\n"
    "\n"
    "===TYPE: 想法===\n"
    "---\n"
    "type: 想法\n"
    "domain: [领域1, 领域2]\n"
    "tags: [标签1, 标签2]\n"
    "status: 待验证|已验证|已放弃\n"
    "feasibility: 高|中|低\n"
    "confidence: 0.5\n"
    'trigger: "什么触发了这个想法"\n'
    "---\n"
    "\n"
    "# 想法: {{标题}}\n"
    "\n"
    "## 核心想法\n> 用1-2句话描述这个想法\n"
    "## 为什么值得做\n> ...\n"
    "## 下一步行动\n- [ ] ...\n"
    "\n"
    "三、如果有【知识点】（学到的事实、概念、理论），用以下格式输出：\n"
    "\n"
    "===TYPE: 知识===\n"
    "---\n"
    "type: 知识\n"
    "domain: [领域1, 领域2]\n"
    "tags: [标签1, 标签2]\n"
    "topic: 主题名\n"
    "key_points: [要点1, 要点2]\n"
    "confidence: 0.8\n"
    'source: "来源（必填；若无明确来源标注 [未核实]）"\n'
    "---\n"
    "\n"
    "# 知识点: {{标题}}\n"
    "\n"
    "## 核心概念\n> 用1-2句话解释\n"
    "## 为什么重要\n> ...\n"
    "## 与其他知识的关系\n- [[]]\n"
    "\n"
    "四、如果有【创新点】（新方法、独特视角、原创思考），用以下格式输出：\n"
    "\n"
    "===TYPE: 创新===\n"
    "---\n"
    "type: 创新\n"
    "domain: [领域1, 领域2]\n"
    "tags: [标签1, 标签2]\n"
    "novelty: 创新点简述\n"
    "application: 应用场景\n"
    "contrast: 与现有方法的区别\n"
    "confidence: 0.6\n"
    "---\n"
    "\n"
    "# 创新: {{标题}}\n"
    "\n"
    "## 创新点\n> 详细描述\n"
    "## 与传统对比\n> 为什么更好/更不同\n"
    "## 应用场景\n> 在什么情况下可以用\n"
    "\n"
    "五、如果有【个人画像】（偏好、习惯、价值观、人设），用以下格式输出：\n"
    "\n"
    "===TYPE: 画像===\n"
    "---\n"
    "type: 画像\n"
    "category: 偏好|习惯|价值观|技能|人设\n"
    "context: 在什么情境下体现\n"
    "confidence: 0.7\n"
    "---\n"
    "\n"
    "# 画像: {{标题}}\n"
    "\n"
    "## 描述\n> 这个特质是什么\n"
    "## 体现情境\n> 在什么情况下表现出来\n"
    "## 相关画像\n- [[]]\n"
    "\n"
    "六、如果有【系统设定】（用户明确给出的行为规则、人格设定、交互偏好、能力边界），用以下格式输出：\n"
    "\n"
    "===TYPE: 系统设定===\n"
    "---\n"
    "type: 系统设定\n"
    "domain: [Cortexia配置]\n"
    "tags: [标签1, 标签2]\n"
    "setting_type: 行为规则|人格设定|交互偏好|能力边界\n"
    "scope: 全局|对话|领域\n"
    "confidence: 0.7\n"
    'trigger: "什么情境下激活这项设定"\n'
    "---\n"
    "\n"
    "# 系统设定: {{标题}}\n"
    "\n"
    "## 设定内容\n> 明确写出的规则或偏好\n"
    "## 触发条件\n> 什么情境下激活这项设定\n"
    "## 来源\n- 用户直接表述\n- 从语境中推断\n"
    "\n"
    "七、如果有【交互模板】（用户偏好的回答结构、提问方式、报告格式），用以下格式输出：\n"
    "\n"
    "===TYPE: 模板===\n"
    "---\n"
    "type: 模板\n"
    "domain: [领域1, 领域2]\n"
    "tags: [标签1, 标签2]\n"
    "template_type: 回答结构|提问方式|报告格式\n"
    "usage: 高频使用|偶尔使用\n"
    "confidence: 0.6\n"
    "---\n"
    "\n"
    "# 模板: {{标题}}\n"
    "\n"
    "## 结构\n> 回答的固定框架\n"
    "## 适用场景\n> 什么时候用这个模板\n"
    "## 示例\n> 一个实际使用的例子\n"
    "\n"
    "重要提醒：\n"
    "- 可以同时输出多种类型（用 ===TYPE: xxx=== 分隔）\n"
    "- domain 必须是数组格式：[领域1, 领域2] 不要写成字符串\n"
    "- 如果文本完全不包含某种类型，就不要输出该类型\n"
    "- 如果全部都不包含，只输出 NO_EXPERIENCE_FOUND\n"
)

_RELATED_SYSTEM_PROMPT = (
    "你是一位知识图谱连接器。你的任务是根据经验笔记的内容和领域，\n"
    "找出与该笔记相关的已有经验笔记，并返回相关笔记的文件名。\n"
    "只返回严格相关的笔记，不要强行关联。\n"
    "如果没有任何相关笔记，返回：NO_MATCHES\n"
)

_RELATED_USER_PROMPT = (
    "新经验笔记信息：\n"
    "\n"
    "标题：{new_title}\n"
    "领域：{domains}\n"
    "情境：{trigger}\n"
    "行动链：{action_chain_summary}\n"
    "\n"
    "以下是最近5条同领域的已有经验笔记：\n"
    "{existing_notes_text}\n"
    "\n"
    "请返回与该新经验相关的已有笔记文件名，用逗号分隔。\n"
    "例如：2026-06-14-相关笔记.md, 2026-06-10-另一条.md\n"
)


def call_claude(system_prompt: str, user_prompt: str, api_key: str) -> str:
    """Call Claude API and return the response text.

    Uses the Anthropic SDK if available, falls back to HTTP API.
    """
    try:
        from anthropic import Anthropic
        client = Anthropic(api_key=api_key, timeout=30)
        msg = client.messages.create(
            model="claude-sonnet-4-5-20250514",
            max_tokens=4096,
            timeout=30,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
        )
        return "\n".join(block.text for block in msg.content if hasattr(block, "text"))
    except ImportError:
        pass

    # Fallback: direct HTTP request
    try:
        import urllib.request
        import urllib.error
    except ImportError:
        print("错误: 需要 anthropic Python SDK 或 http 模块。")
        print("运行: pip install anthropic")
        return "ERROR: anthropic package not installed"

    system_for_api = system_prompt
    messages = [{"role": "user", "content": user_prompt}]

    data = json.dumps({
        "model": "claude-sonnet-4-5-20250514",
        "max_tokens": LLM_MAX_TOKENS,
        "temperature": 0.0,
        "system": system_for_api,
        "messages": messages,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=data,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            return "\n".join(
                block["text"] for block in result["content"]
                if block.get("type") == "text"
            )
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        _llm_log(f"API 错误 ({e.code}): {body}")
        return f"ERROR: HTTP {e.code}: {body[:200]}"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Adversarial fusion prompts
# ---------------------------------------------------------------------------

_ADVERSARIAL_EXPERIENCE_PROMPT = (
    "你是一位经验丰富的实践者（副脑A）。你的任务是：\n"
    "1. 基于已有的经验笔记，找到与目标笔记相似的情境\n"
    "2. 建议可复用的策略\n"
    "3. 给出历史成功率和置信度\n"
    "4. 如果找不到相似经验，诚实说明\n\n"
    "目标笔记信息：\n"
    "标题：{title}\n"
    "类型：{type}\n"
    "领域：{domain}\n"
    "内容：{content}\n\n"
    "已有相关经验笔记：\n"
    "{related_notes}\n\n"
    "请以 Markdown 格式输出，包含：相似情境、建议策略、置信度评估。"
)

_ADVERSARIAL_SKEPTIC_PROMPT = (
    "你是一位严格的质疑者（副脑B）。你的任务是：\n"
    "1. 找出目标笔记建议与当前情境的差异\n"
    "2. 评估历史经验的置信度是否被高估\n"
    "3. 提出风险点和备选方案\n"
    "4. 给出降级建议\n\n"
    "目标笔记信息：\n"
    "标题：{title}\n"
    "类型：{type}\n"
    "领域：{domain}\n"
    "内容：{content}\n\n"
    "已有相关经验笔记：\n"
    "{related_notes}\n\n"
    "请以 Markdown 格式输出，包含：情境差异、置信度修正、风险点、备选方案。"
)

_ADVERSARIAL_FUSION_PROMPT = (
    "你是一位决策融合专家。请综合以下两个视角的分析，生成带置信度的推荐方案：\n\n"
    "经验派观点：\n{experience_view}\n\n"
    "质疑派观点：\n{skeptic_view}\n\n"
    "目标笔记信息：\n"
    "标题：{title}\n"
    "类型：{type}\n"
    "领域：{domain}\n\n"
    "请以 Markdown 格式输出融合结论，包含：\n"
    "1. 综合推荐方案及置信度\n"
    "2. 关键决策点\n"
    "3. 切换条件"
)

def cmd_pattern_extract(args, vault_dir: Path) -> None:
    """Extract cross-domain patterns from recent experience notes."""
    cfg = get_config()
    tier = args.tier or "capable"

    # Read experience notes
    domain = args.domain if hasattr(args, "domain") and args.domain else None
    limit = getattr(args, "limit", 5)
    notes = read_experience_notes(vault_dir, domain=domain, limit=limit)

    if not notes:
        print("没有找到匹配的经验笔记。")
        print("尝试减少 --limit 或指定 --domain。")
        return

    # Build prompt
    system_prompt = (
        "你是一位认知科学家，擅长从个人经验中提取可迁移的模式。"
        "你的输出应该是精确的 Markdown，可以直接存入 Obsidian。"
    )

    note_texts = []
    for i, note in enumerate(notes, 1):
        fm = note["frontmatter"]
        note_texts.append(
            f"### 经验 {i}: {note['title']}\n"
            f"领域: {fm.get('domain', [])}\n"
            f"情境: {note['body'].splitlines()[0] if note['body'] else '(空)'}\n"
            f"行动链: {note['body']}\n"
        )

    user_prompt = (
        "你是一位认知科学家。请分析以下经验笔记，提取可迁移模式：\n\n"
        + "\n".join(note_texts)
        + "\n要求：\n"
        "1. 提取3个跨领域策略（命名+定义+适用条件）\n"
        "2. 指出这些经验的共同盲区\n"
        "3. 生成1个待验证假设\n"
        "4. 输出格式：Markdown，可直接存入Obsidian"
    )

    print("正在调用 AI 进行模式提取...")
    result = call_llm_with_failover(cfg, system_prompt, user_prompt)

    # Save result
    output_dir = vault_dir / "元笔记"
    output_dir.mkdir(parents=True, exist_ok=True)
    date_str = date.today().strftime("%Y-%m-%d")
    output_file = output_dir / f"模式提取_{date_str}.md"

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(f"# 模式提取报告 ({date_str})\n\n{result}\n")

    print(f"\n结果已保存到: {output_file}")
    try:
        Changelog(vault_dir).append("pattern-extract", f"跨领域模式提取")
    except Exception:
        pass

    print("\n" + result)


def cmd_adversarial(args, vault_dir: Path) -> None:
    """Run adversarial challenge against an经验建议."""
    cfg = get_config()
    tier = args.tier or "capable"
    api_key = cfg["api_key"]
    backend = cfg.get("llm_backend", "anthropic")
    extra = ""
    if backend in ("openai", "openai_compat"):
        extra =f"{cfg.get('llm_endpoint', '')}|{cfg.get('llm_model', 'qwen-plus')}"

    suggestion = args.suggestion
    context = args.context

    system_prompt = (
        "你是一位严格的质疑者。你对经验建议进行压力测试，"
        "找出情境差异和潜在风险。你的输出是精确的 Markdown。"
    )

    user_prompt = (
        f"你是一位严格的质疑者。请对以下经验建议进行压力测试：\n\n"
        f"经验建议：{suggestion}\n"
        f"当前情境：{context}\n\n"
        f"要求：\n"
        f"1. 找出情境差异（至少3个）\n"
        f"2. 评估历史经验的置信度\n"
        f"3. 提出风险点和备选方案\n"
        f"4. 输出：带置信度的决策树"
    )

    print("正在调用 AI 进行对抗质疑...")
    result = call_llm_with_failover(cfg, system_prompt, user_prompt)

    print(f"\n{'=' * 50}")
    print(f"对抗质疑结果")
    print(f"{'=' * 50}\n")
    print(result)


def cmd_weekly_review(args, vault_dir: Path) -> None:
    """Generate a weekly review report from this week's experience notes."""
    cfg = get_config()
    tier = args.tier or "capable"
    api_key = cfg["api_key"]
    backend = cfg.get("llm_backend", "anthropic")
    extra = ""
    if backend in ("openai", "openai_compat"):
        extra =f"{cfg.get('llm_endpoint', '')}|{cfg.get('llm_model', 'qwen-plus')}"

    week_num = args.week if hasattr(args, "week") and args.week else None

    # Calculate date range for the given week
    today = date.today()
    if week_num:
        # Find the Monday of the specified week
        start_of_year = date(today.year, 1, 1)
        days_to_add = (week_num - 1) * 7 - start_of_year.weekday()
        if days_to_add < 0:
            days_to_add += 7
        week_start = start_of_year + __import__("datetime").timedelta(days=days_to_add)
        week_end = week_start + __import__("datetime").timedelta(days=6)
        print(f"复盘周次: {week_num} ({week_start} ~ {week_end})")
        notes = read_experience_notes(vault_dir, since=week_start)
    else:
        # Use current ISO week
        week_start = today - __import__("datetime").timedelta(days=today.weekday())
        week_end = week_start + __import__("datetime").timedelta(days=6)
        print(f"本周: {week_start} ~ {week_end}")
        notes = read_experience_notes(vault_dir, since=week_start)

    if not notes:
        print("本周还没有经验笔记。先记录一些经验，然后再进行复盘。")
        return

    system_prompt = (
        "你是一位个人知识管理教练。请基于用户的经验笔记，"
        "生成结构化的复盘报告。输出应该是精确的 Markdown。"
    )

    note_texts = []
    for i, note in enumerate(notes, 1):
        fm = note["frontmatter"]
        note_texts.append(
            f"### 经验 {i}: {note['title']}\n"
            f"领域: {fm.get('domain', [])}, 结果: {fm.get('outcome', '?')}\n"
            f"{note['body']}"
        )

    user_prompt = (
        "你是一位个人知识管理教练。请基于以下本周经验笔记，生成复盘报告：\n\n"
        + "\n".join(note_texts)
        + "\n\n要求：\n"
        "1. 总结3个新经验\n"
        "2. 识别1个可升级为准知识的经验\n"
        "3. 发现1个跨领域意外链接\n"
        "4. 提出1个待验证假设\n"
        "5. 输出：Markdown格式经验报告"
    )

    print(f"\n找到 {len(notes)} 条本周经验笔记，正在调用 AI 生成复盘...")
    result = call_llm_with_failover(cfg, system_prompt, user_prompt)

    # Save result
    output_dir = vault_dir / "元笔记" / "每周复盘"
    output_dir.mkdir(parents=True, exist_ok=True)
    date_str = today.strftime("%Y-%m-%d")
    week_label = week_num if week_num else today.isocalendar()[1]
    output_file = output_dir / f"经验报告_{date_str}.md"

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(f"# 本周经验报告 ({week_label}周)\n\n{result}\n")

    print(f"\n结果已保存到: {output_file}")
    print("\n" + result)


def _process_ingest_file(
    file_path: Path, vault_dir: Path, cfg: dict, tier: str, dry_run: bool,
    writing_rules: bool = False,
    preferred_backend: dict | None = None,
) -> dict:
    """Process a single file for ingest. Returns stats dict for this file.

    Thread-safe: writes to different output files; no shared mutable state.
    When preferred_backend is set, tries it first before failover chain.
    """
    label = file_path.name
    stats = {"processed": 1, "extracted": 0, "skipped": 0, "errors": 0}
    print(f"  [{label}] 读取文件…", flush=True)

    # Step 1: Extract text
    text = extract_text_from_file(file_path)
    if not text:
        print(f"  [{label}] 跳过: 无法提取文本")
        if not dry_run:
            write_ignore_note(file_path, "无法提取文本", vault_dir)
            move_to_processed(file_path, vault_dir)
        stats["skipped"] = 1
        return stats
    print(f"  [{label}] 文本 {len(text)} 字符", flush=True)

    # Step 2: Length check
    if len(text) < 50:
        print(f"  [{label}] 跳过: 文本过短")
        if not dry_run:
            write_ignore_note(file_path, "文本过短，不足以提取经验", vault_dir)
            move_to_processed(file_path, vault_dir)
        stats["skipped"] = 1
        return stats

    # Step 2b: .md 文件已有 frontmatter（已结构化）→ 直接归入知识库，跳过 LLM 提取
    _ext = file_path.suffix.lower()
    if _ext == ".md" and text.lstrip().startswith("---"):
        fm, _ = parse_frontmatter(text)
        if fm:  # 有有效 frontmatter，说明是已结构化的笔记
            print(f"  [{label}] 已有 frontmatter，直接归入知识库", flush=True)
            _type = fm.get("type", "").strip() or "知识"
            _domain = fm.get("domain", "")
            _domain_str = _domain if isinstance(_domain, str) else (_domain[0] if isinstance(_domain, list) and _domain else "")
            target_dir = vault_dir / _type / (_domain_str if _domain_str else "Cortexia系统")
            target_dir.mkdir(parents=True, exist_ok=True)
            target_file = unique_filepath(target_dir / file_path.name)
            if not dry_run:
                import shutil
                shutil.copy2(file_path, target_file)
                move_to_processed(file_path, vault_dir)
                try:
                    _rel = str(target_file.relative_to(vault_dir)).replace("\\", "/")
                    auto_link_new_note(target_file, vault_dir, cfg, tier, preferred_backend)
                    _inject_notes_to_chain([_rel], vault_dir)
                except Exception:
                    pass
            print(f"  [{label}] → {_type}/{_domain_str}/{target_file.name} （已有 frontmatter，跳过 LLM）")
            stats["extracted"] = 1
            return stats

    # Step 3: Determine chunk backend and size, then chunk
    chunk_backend = None
    # 指定了优先后端（Web 端按任务选后端）时不再走本地分块，整篇交给该后端
    _fast_bks = [] if preferred_backend else get_backends_for_tier(cfg)
    if _fast_bks:
        chunk_backend = _fast_bks[0]
        # 探测本地后端是否可用（5s 超时），避免死等 120s 才放弃
        try:
            import requests as _req_probe
            _probe_url = _openai_chat_url(chunk_backend.get("endpoint", ""))
            _req_probe.post(_probe_url, json={
                "model": chunk_backend.get("model", ""),
                "messages": [{"role": "user", "content": "."}],
                "max_tokens": 1,
            }, headers={"Content-Type": "application/json"}, timeout=5)
        except Exception as _probe_err:
            print(f"  [{label}] 本地后端无响应（{_probe_err}），改由主后端处理")
            chunk_backend = None
    # Scale chunk size for small-context backends (local models often 4K ctx)
    _chunk_size = 12000
    if chunk_backend:
        _ctx = chunk_backend.get("context_size", 0) or 4096  # safe default for local
        # Chinese: ~1 char = ~0.7 tokens; aim for 60% of context
        _chunk_size = max(2000, min(12000, int(_ctx / 0.7 * 0.6)))
    elif preferred_backend:
        # 指定的后端上下文通常 32K+，按 60% 留余量，超长文档仍分块
        _ctx = preferred_backend.get("context_size", 0) or 32768
        _chunk_size = max(12000, min(40000, int(_ctx / 0.7 * 0.6)))
    chunks = chunk_text(text, max_chars=_chunk_size)
    is_multi_chunk = len(chunks) > 1
    if is_multi_chunk:
        print(f"  [{label}] 大文件 ({len(text)} 字符，每块 ~{_chunk_size})，已切为 {len(chunks)} 块")

    all_type_blocks: list[tuple[str, dict, str]] = []
    seen_slugs: set[str] = set()
    chunk_errors = 0
    _consecutive_errs = 0

    for chunk_idx, chunk_text_content, cs, ce in chunks:
        chunk_tag = f"{label}[{chunk_idx+1}/{len(chunks)}]" if is_multi_chunk else label
        chunk_pct = f" ({cs/len(text)*100:.0f}-{ce/len(text)*100:.0f}%)" if is_multi_chunk else ""
        _progress = f"[{chunk_idx+1}/{len(chunks)}]" if is_multi_chunk else ""
        if is_multi_chunk:
            print(f"  [{chunk_tag}] 正在提取{chunk_pct}...", end="", flush=True)
        else:
            print(f"  [{chunk_tag}] 正在提取{chunk_pct}...", flush=True)

        try:
            system_prompt = _EXTRACTION_SYSTEM_PROMPT
            if writing_rules:
                wr_path = vault_dir / "writing_rules.md"
                if wr_path.exists():
                    wr_text = wr_path.read_text(encoding="utf-8")
                    system_prompt += f"\n附加写作规则（覆盖默认风格，严格执行）：\n{wr_text}\n"
            # For multi-chunk, add context hint
            if is_multi_chunk:
                system_prompt += (
                    f"\n\n注意：这是长文档的第 {chunk_idx+1}/{len(chunks)} 部分，"
                    f"只需提取当前片段中的内容。避免推导之前或之后片段未提及的信息。"
                )
            user_prompt = _EXTRACTION_USER_PROMPT.format(extracted_text=chunk_text_content)
            # 分块模式：用 fast backend 逐块提取。失败时不跨 tier 兜底（分块是尽力而为）
            if chunk_backend:
                extra = f"{chunk_backend['endpoint']}|{chunk_backend['model']}"
                result = call_llm(
                    system_prompt, user_prompt,
                    chunk_backend["api_key"], chunk_backend["type"], extra,
                )
                if not result or result.startswith("ERROR:"):
                    print(f"\n  [{chunk_tag}] 本地模型失败")
                    result = ""
            else:
                result = _call_llm_with_preferred(cfg, system_prompt, user_prompt, preferred_backend)
        except SystemExit:
            print(f"\n  [{chunk_tag}] API 调用失败")
            chunk_errors += 1
            _consecutive_errs += 1
            if _consecutive_errs >= 2:
                print(f"  [{label}] 连续 {_consecutive_errs} 块失败，跳过剩余 {len(chunks)-chunk_idx-1} 块")
                break
            continue
        except Exception as e:
            print(f"\n  [{chunk_tag}] API 错误: {e}")
            chunk_errors += 1
            _consecutive_errs += 1
            if _consecutive_errs >= 2:
                print(f"  [{label}] 连续 {_consecutive_errs} 块失败，跳过剩余 {len(chunks)-chunk_idx-1} 块")
                break
            continue

        result = result.strip()

        # NO_EXPERIENCE_FOUND per chunk is fine — just means this chunk has nothing
        if result == "NO_EXPERIENCE_FOUND":
            print(f" 无内容", flush=True)
            _consecutive_errs = 0
            continue

        type_blocks = parse_multi_type_result(result)
        if not type_blocks:
            print(f" 解析失败", flush=True)
            # Save raw response for debugging only on first failure
            if not dry_run:
                debug_dir = vault_dir / "元笔记" / "调试"
                debug_dir.mkdir(parents=True, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                debug_file = debug_dir / f"{ts}_{slugify(file_path.stem)}_chunk{chunk_idx}_raw.txt"
                debug_file.write_text(result, encoding="utf-8")
            _consecutive_errs = 0
            continue

        # Dedup against previously extracted blocks
        new_count = 0
        for note_type, fm, body in type_blocks:
            title = fm.get("title", "") or fm.get("topic", "") or fm.get("novelty", "") or file_path.stem
            slug = slugify(title)
            if not slug or slug == "untitled":
                slug = slugify(file_path.stem)[:20]
            if not slug:
                slug = "untitled"
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            all_type_blocks.append((note_type, fm, body))
            new_count += 1

        _consecutive_errs = 0
        print(f" ✓ +{new_count}条", flush=True)

    # 中途跳出（后端挂了）：剩余文本整段发给默认后端，不分块
    if _consecutive_errs >= 2 and chunk_idx < len(chunks) - 1:
        _remaining_text = "\n\n".join(c[1] for c in chunks[chunk_idx:])
        print(f"\n  [{label}] 本地后端中断，剩余 {len(_remaining_text)} 字符整段交由默认后端...")
        try:
            _sys = _EXTRACTION_SYSTEM_PROMPT
            _usr = _EXTRACTION_USER_PROMPT.format(extracted_text=_remaining_text)
            _result = _call_llm_with_preferred(cfg, _sys, _usr, preferred_backend)
            if _result and not _result.startswith("ERROR:"):
                _result = _result.strip()
                if _result != "NO_EXPERIENCE_FOUND":
                    _blocks = parse_multi_type_result(_result)
                    for _note_type, _fm, _body in (_blocks or []):
                        _title = _fm.get("title", "") or _fm.get("topic", "") or file_path.stem
                        _slug = slugify(_title) or slugify(file_path.stem)
                        if _slug and _slug not in seen_slugs:
                            seen_slugs.add(_slug)
                            all_type_blocks.append((_note_type, _fm, _body))
                    print(f"  ✓ +{len(_blocks or [])}条（默认后端）")
        except Exception:
            print(f"  [{label}] 默认后端正段提取失败")

    # After all chunks processed: decide what to do
    if not all_type_blocks:
        if chunk_errors > 0:
            print(f"  [{label}] 错误: 所有块均处理失败")
            if not dry_run:
                write_error_note(file_path, "所有块 API 调用失败", vault_dir)
                move_to_processed(file_path, vault_dir)
            stats["errors"] = 1
            return stats
        elif chunk_backend and is_multi_chunk:
            # 第一个后端全块无内容 — 换默认后端重试
            print(f"  [{label}] 默认后端无提取结果，换默认调度重试...")
            chunks = chunk_text(text)  # use default larger chunk size
            all_type_blocks.clear()
            seen_slugs.clear()
            chunk_errors = 0
            chunk_backend = None  # 走默认后端路径
            # Jump back into the chunk loop (reuse the same loop below)
            # We handle this by setting up and re-entering the for loop
            for chunk_idx, chunk_text_content, cs, ce in chunks:
                chunk_tag = f"{label}[{chunk_idx+1}/{len(chunks)}]" if len(chunks) > 1 else label
                chunk_pct = f" ({cs/len(text)*100:.0f}-{ce/len(text)*100:.0f}%)" if len(chunks) > 1 else ""
                if len(chunks) > 1:
                    print(f"  [{chunk_tag}] 正在提取{chunk_pct}...", end="", flush=True)
                else:
                    print(f"  [{chunk_tag}] 正在提取...")
                try:
                    system_prompt = _EXTRACTION_SYSTEM_PROMPT
                    if writing_rules:
                        wr_path = vault_dir / "writing_rules.md"
                        if wr_path.exists():
                            wr_text = wr_path.read_text(encoding="utf-8")
                            system_prompt += f"\n附加写作规则（覆盖默认风格，严格执行）：\n{wr_text}\n"
                    if len(chunks) > 1:
                        system_prompt += (
                            f"\n\n注意：这是长文档的第 {chunk_idx+1}/{len(chunks)} 部分，"
                            f"只需提取当前片段中的内容。避免推导之前或之后片段未提及的信息。"
                        )
                    user_prompt = _EXTRACTION_USER_PROMPT.format(extracted_text=chunk_text_content)
                    result = _call_llm_with_preferred(cfg, system_prompt, user_prompt, preferred_backend)
                except SystemExit:
                    print(f"\n  [{chunk_tag}] API 调用失败")
                    chunk_errors += 1
                    continue
                except Exception as e:
                    print(f"\n  [{chunk_tag}] API 错误: {e}")
                    chunk_errors += 1
                    continue
                result = result.strip()
                if result == "NO_EXPERIENCE_FOUND":
                    print(f" 无内容", flush=True)
                    continue
                type_blocks = parse_multi_type_result(result)
                if not type_blocks:
                    print(f" 解析失败", flush=True)
                    if not dry_run:
                        debug_dir = vault_dir / "元笔记" / "调试"
                        debug_dir.mkdir(parents=True, exist_ok=True)
                        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                        debug_file = debug_dir / f"{ts}_{slugify(file_path.stem)}_chunk{chunk_idx}_raw.txt"
                        debug_file.write_text(result, encoding="utf-8")
                    continue
                new_c = 0
                for note_type, fm, body in type_blocks:
                    title = fm.get("title", "") or fm.get("topic", "") or fm.get("novelty", "") or file_path.stem
                    slug = slugify(title)
                    if not slug or slug == "untitled":
                        slug = slugify(file_path.stem)[:20]
                    if not slug:
                        slug = "untitled"
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                    all_type_blocks.append((note_type, fm, body))
                    new_c += 1
                print(f" +{new_c}条", flush=True)
            # After retry, re-evaluate
            if not all_type_blocks:
                print(f"  [{label}] 跳过: 默认后端也无提取结果")
                if not dry_run:
                    write_ignore_note(file_path, "文本中未包含任何可提取的内容", vault_dir)
                    move_to_processed(file_path, vault_dir)
                stats["skipped"] = 1
                return stats
        else:
            print(f"  [{label}] 跳过: 全部块均无可提取内容")
            if not dry_run:
                write_ignore_note(file_path, "文本中未包含任何可提取的内容", vault_dir)
                move_to_processed(file_path, vault_dir)
            stats["skipped"] = 1
            return stats

    # Step 5: Write each deduped typed note
    type_labels = {"经验": "经验", "想法": "想法", "知识": "知识点", "创新": "创新点", "画像": "画像", "系统设定": "系统设定", "模板": "模板"}
    written_rels: list[str] = []
    for note_type, fm, body in all_type_blocks:
        title = fm.get("title", "") or fm.get("topic", "") or fm.get("novelty", "") or file_path.stem
        slug = slugify(title)
        if not slug or slug == "untitled":
            slug = slugify(file_path.stem)[:20]
        if not slug:
            slug = "untitled"
        note_path = write_typed_note(note_type, fm, body, slug, vault_dir)
        label_type = type_labels.get(note_type, note_type)
        print(f"  [{label}] {label_type}: {note_path}")
        try:
            written_rels.append(str(note_path.relative_to(vault_dir)).replace("\\", "/"))
        except ValueError:
            pass
        # Auto-link new note against existing notes
        if not dry_run:
            try:
                auto_link_new_note(note_path, vault_dir, cfg, tier, preferred_backend)
            except Exception:
                pass
        stats["extracted"] += 1

    # Move source file
    if not dry_run:
        move_to_processed(file_path, vault_dir)
        # 新笔记进链图：否则要等下一次 chain import-notes 才可召回
        _inject_notes_to_chain(written_rels, vault_dir)

    return stats


def _load_import_state(vault_dir: Path) -> dict:
    """读 note_import_state.json（路径按 vault 算，不用模块里写死的 VAULT_DIR）。"""
    p = vault_dir / ".cortexia" / "note_import_state.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def _inject_notes_to_chain(rels: list[str], vault_dir: Path) -> None:
    """把刚写入的知识笔记挂进链图（链首沿用导入器的 tag/domain 规则）。

    链图数据目录默认在 Cortexia 根目录，vault 是别的目录时（测试沙箱）
    不注入，避免污染真实链图。
    """
    if not rels:
        return
    try:
        from cortexia_chain import ChainGraph
        from cortexia_note_import import (
            load_note, build_head_frequency, heads_for_note, iter_notes, save_state,
            DEFAULT_MIN_HEAD_FREQ,
        )
    except ImportError:
        return
    if ChainGraph().data_dir.resolve() != (vault_dir / ".cortexia" / "chain_graph").resolve():
        return
    try:
        all_notes = [n for n in (load_note(p, vault_dir) for p in iter_notes(vault_dir)) if n]
        tag_freq, dom_freq = build_head_frequency(all_notes)
        by_rel = {n["rel"]: n for n in all_notes}
        cg = ChainGraph()
        added = 0
        for rel in rels:
            note = by_rel.get(rel)
            if not note:
                continue
            heads = heads_for_note(note, tag_freq, dom_freq, DEFAULT_MIN_HEAD_FREQ)
            if not heads:
                continue
            # 同一路径的旧链尾先删掉：add_project 按标题+摘要判重，
            # 内容改过但标题没变时会复用旧链尾、旧链首边残留
            _old = cg.get_note_tail(rel)
            if _old:
                cg.remove_tail(_old)
            cg.add_project(
                keywords=heads,
                session_id="note:" + rel,
                title=note["title"],
                summary=note["summary"],
                content="",
                dimension=note.get("dimension", "knowledge"),
                source_path=rel,
                domain=note.get("domain", ""),
            )
            added += 1
        if added:
            # 同步导入状态，免得下次 import-notes 把这些笔记当成新笔记再处理一遍
            try:
                state = _load_import_state(vault_dir)
                for rel in rels:
                    note = by_rel.get(rel)
                    if note:
                        state[rel] = note["mtime"]
                save_state(state)
            except Exception:
                pass
            print(f"  [ChainGraph] 已挂入 {added} 篇新笔记")
    except Exception as e:
        print(f"  [ChainGraph] 新笔记挂入失败: {e}")


def _resolve_ingest_backend(cfg: dict, name: str) -> dict | None:
    """按后端名找配置（Web 端按任务指定后端用）。找不到返回 None。"""
    name = (name or "").strip()
    if not name:
        return None
    for b in cfg.get("llm_backends", []) or []:
        if b.get("enabled", True) is False:
            continue
        if b.get("name") == name:
            bk = b.get("type", "openai_compat")
            return {
                "name": b.get("name", ""),
                "type": bk,
                "api_key": b.get("api_key", ""),
                "endpoint": b.get("endpoint", ""),
                "model": b.get("model", ""),
                "model_map": b.get("model_map") if isinstance(b.get("model_map"), dict) else {},
                "auth_header": b.get("auth_header", ""),
                "auth_prefix": b.get("auth_prefix") if "auth_prefix" in b else None,
                "context_size": b.get("context_size", 0) or 0,
                "tier": b.get("tier", "fast"),
            }
    return None


def _refresh_abstracts_for(files: list[Path], vault_dir: Path, cfg: dict, tier: str,
                           preferred_backend: dict | None = None) -> None:
    """给本次新写入的笔记补概念/摘要，写进 note_abstracts.json。

    只处理缓存里还没有的笔记；每篇一次 LLM 调用，失败就跳过。
    """
    cache_file = vault_dir / ".cortexia" / "note_abstracts.json"
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    except Exception:
        cache = {}
    # 本次运行后才写出的笔记（按修改时间粗筛）
    cutoff = time.time() - 3600
    candidates: list[Path] = []
    for root in ("知识", "准知识"):
        base = vault_dir / root
        if not base.exists():
            continue
        for p in base.rglob("*.md"):
            try:
                if p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            rel = str(p.relative_to(vault_dir)).replace("\\", "/")
            if rel not in cache:
                candidates.append(p)
    if not candidates:
        return
    print(f"  更新摘要缓存: {len(candidates)} 篇")
    updated = 0
    for p in candidates:
        rel = str(p.relative_to(vault_dir)).replace("\\", "/")
        data = _get_note_concepts(p, cfg, tier, preferred_backend)
        if not data:
            continue
        fm, _ = parse_frontmatter(p.read_text(encoding="utf-8"))
        tags = fm.get("tags", [])
        if isinstance(tags, str):
            tags = [s.strip() for s in tags.split(",") if s.strip()]
        cache[rel] = {
            "concepts": data.get("concepts", []),
            "summary": data.get("summary", ""),
            "tags": tags if isinstance(tags, list) else [],
            "dir": str(Path(rel).parent),
        }
        updated += 1
    if updated:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            print(f"  摘要缓存已更新 {updated} 篇")
        except Exception as e:
            print(f"  摘要缓存写入失败: {e}")


def cmd_ingest(args, vault_dir: Path) -> None:
    """Ingest raw files from 待处理/, extract experience notes, link related experiences."""
    cfg = get_config()
    tier = args.tier or "fast"
    preferred_backend = _resolve_ingest_backend(cfg, getattr(args, "backend", "") or "")
    if getattr(args, "backend", "") and not preferred_backend:
        print(f"  未找到后端「{args.backend}」，改用默认后端链")

    # Determine which files to process
    dry_run = args.dry_run

    if hasattr(args, "file") and args.file:
        file_path = (vault_dir / args.file).resolve()
        if not str(file_path).startswith(str(vault_dir.resolve())):
            print(f"路径无效: {file_path}")
            sys.exit(1)
        if not file_path.exists():
            print(f"文件不存在: {file_path}")
            sys.exit(1)
        files = [file_path]
    elif hasattr(args, "all") and args.all:
        all_files = list_ingest_files(vault_dir)
        processed_dir = vault_dir / "已处理"
        if processed_dir.exists():
            for f in sorted(processed_dir.iterdir()):
                if f.is_file() and f.suffix.lower() in {".md", ".txt", ".pdf", ".docx"}:
                    all_files.append(f)
        files = all_files
    else:
        files = list_ingest_files(vault_dir)

    # Apply --domain content filter
    domain_filter = getattr(args, "domain", None)
    if domain_filter:
        import re as _re
        domain_terms = _re.findall(r'[\w一-鿿]{2,}', domain_filter)
        if not domain_terms:
            domain_terms = [domain_filter]
        before = len(files)
        filtered = []
        for f in files:
            try:
                preview = f.read_text(encoding="utf-8")[:800]
                name = f.name.lower()
                matched = any(t.lower() in name or t in preview for t in domain_terms)
                if matched:
                    filtered.append(f)
            except Exception:
                filtered.append(f)  # keep on error
        files = filtered
        skipped = before - len(files)
        if skipped:
            print(f"  领域过滤 [{"、".join(domain_terms)}]: 跳过 {skipped} 个无关文件")
        if not files:
            print("没有匹配的文件。")
            return

    # Apply --limit
    total_available = len(files)
    limit = getattr(args, "limit", 0)
    if limit > 0 and len(files) > limit:
        files = files[:limit]

    if not files:
        print("待处理目录为空，没有需要处理的文件。")
        return
    if limit > 0:
        print(f"限制处理 {limit} 个文件（共 {total_available} 个可用）")

    print(f"找到 {len(files)} 个待处理文件\n")
    wr_flag = getattr(args, "writing_rules", False)

    # Decide: parallel or sequential?
    # Get available backends
    backends = get_backends_for_tier(cfg)
    num_backends = len(backends) if backends else 1

    if preferred_backend:
        # 指定了后端：单线程跑，不做后端间分发
        parallel = False
    else:
        parallel = (getattr(args, "parallel", False) or (num_backends >= 2 and len(files) > 1)) and len(files) > 1

    if parallel:
        # Auto-scale: default = backend count (not hardcoded 3)
        explicit_workers = getattr(args, "max_workers", 0)
        if explicit_workers > 0:
            max_workers = min(explicit_workers, len(files), 16)
        else:
            max_workers = min(num_backends, len(files), 16)
        caps_info = ", ".join(f"{b.get('name','?')}×{b.get('capacity',1)}" for b in backends[:max_workers])
        # 按文件内容量（字节）做贪心分配
        sized = [(f, f.stat().st_size) for f in files]
        total_bytes = sum(s for _, s in sized)
        file_groups = allocate_tasks_weighted(sized, backends[:max_workers])
        print(f"并行模式: {max_workers} 线程, {total_bytes/1024:.0f}KB 内容, {num_backends} 个后端（capacity: {caps_info}）")
        stats_list: list[dict] = [None] * len(file_groups)  # type: ignore

        def _run_group(group_idx: int, group_files: list) -> dict:
            # 各线程分一个优先后端，与加权分配一致
            preferred = backends[group_idx % max_workers] if num_backends > 1 else None
            group_stats = {"processed": 0, "extracted": 0, "skipped": 0, "errors": 0}
            for f in group_files:
                s = _process_ingest_file(f, vault_dir, cfg, tier, dry_run,
                                          writing_rules=wr_flag,
                                          preferred_backend=preferred)
                for k in group_stats:
                    group_stats[k] += s[k]
            return group_stats

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(_run_group, i, g): i
                for i, g in enumerate(file_groups) if g
            }
            for fut in concurrent.futures.as_completed(fut_map):
                gi = fut_map[fut]
                stats_list[gi] = fut.result()

        # Aggregate
        stats = {"processed": 0, "extracted": 0, "skipped": 0, "errors": 0}
        for s in stats_list:
            if s:
                for k in stats:
                    stats[k] += s[k]
    else:
        # Sequential mode (original behavior)
        stats = {"processed": 0, "extracted": 0, "skipped": 0, "errors": 0}
        total = len(files)
        for idx, file_path in enumerate(files, 1):
            print(f"[{idx}/{total}] 处理: {file_path.name}")
            s = _process_ingest_file(file_path, vault_dir, cfg, tier, dry_run, writing_rules=wr_flag,
                                     preferred_backend=preferred_backend)
            for k in stats:
                stats[k] += s[k]
            print()

    # Auto-activation detection (prompt once after all files)
    if stats["extracted"] > 0 and not dry_run:
        all_notes = read_experience_notes(vault_dir, limit=5)
        if all_notes:
            print("检测到已有经验笔记。")
            try:
                if sys.__stdin__ and sys.__stdin__.isatty():
                    ans = input("是否检查本次提取是否复用了已有经验？[y/N]: ").strip().lower()
                    if ans == "y":
                        print("  请手动运行: python cortexia-ai.py activate -f \"知识/xxx/笔记文件.md\"")
                        print("  来记录经验复用结果。")
            except (EOFError, OSError):
                pass  # non-interactive mode, skip prompt

    # 新笔记的概念摘要缓存（Web 知识页读 note_abstracts.json 展示摘要/概念）
    if stats["extracted"] > 0 and not dry_run:
        try:
            _refresh_abstracts_for(files, vault_dir, cfg, tier, preferred_backend)
        except Exception as _e:
            print(f"  摘要缓存更新失败: {_e}")

    # Summary
    remaining = len(list_ingest_files(vault_dir))
    print("=" * 50)
    print("处理完成")
    if parallel:
        load_lines = []
        for gi, gs in enumerate(stats_list):
            if gs and gs["processed"] > 0:
                group_files = file_groups[gi]
                total_kb = sum(f.stat().st_size for f in group_files if f.exists()) / 1024
                load_lines.append(f"    线程{gi}: {len(group_files)} 文件 ({total_kb:.0f}KB)")
        print(f"  模式: 并行 ({max_workers} 线程)")
        for l in load_lines:
            print(l)
    print(f"  处理文件: {stats['processed']}")
    print(f"  提取经验: {stats['extracted']}")
    print(f"  跳过:     {stats['skipped']}")
    print(f"  错误:     {stats['errors']}")
    if remaining > 0:
        print(f"  待处理目录剩余: {remaining} 个文件")
    if dry_run:
        print("(dry-run 模式，文件未移动)")

    # Changelog
    try:
        clog = Changelog(vault_dir)
        clog.append("ingest", f"处理 {stats['extracted']} 个文件 ({stats['errors']} 错误)", [f.name for f in files])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Commands: fuse, chat, watch, auto-review
# ---------------------------------------------------------------------------

def get_backends_for_tier(cfg: dict, tier: str = "") -> list[dict]:
    """Return ALL enabled chat backends, sorted by priority.

    tier 参数保留只为兼容旧调用方，不再按层级过滤。
    Each backend dict has fully-populated keys (type, api_key, endpoint, model, priority).
    If no llm_backends array, synthesises one entry from legacy config fields.
    Never raises.
    """
    backends = cfg.get("llm_backends")
    if isinstance(backends, list) and backends:
        return _all_backend_entries(cfg)

    # Legacy single-backend config
    bk = cfg.get("llm_backend", "anthropic")
    return [{
        "name": "legacy",
        "type": bk,
        "api_key": cfg.get("api_key", ""),
        "endpoint": cfg.get("llm_endpoint", ""),
        "model": cfg.get("llm_model", "qwen-plus"),
        "model_map": {},
        "auth_header": "",
        "auth_prefix": None,
        "priority": 0,
        "capacity": 1,
        "context_size": 0,
        "tier": "",
        "enabled": True,
        "supports_vision": backend_supports_vision(cfg),
        "modality": "multimodal" if backend_supports_vision(cfg) else "text",
        "capabilities": [],
    }]


def config_has_vision_backend(cfg: dict, tier: str = "") -> bool:
    """是否配置了可用的视觉后端。图片附件据此决定走原图还是 OCR 回退。

    不按 tier 过滤：调用失败会跨 tier 兜底，只要启用列表里有视觉后端就能用。
    """
    if not isinstance(cfg, dict):
        return False
    backends = cfg.get("llm_backends")
    if isinstance(backends, list):
        for b in backends:
            if not isinstance(b, dict) or b.get("enabled", True) is False:
                continue
            if any(_modality_supports(model.get("modality"), "vision")
                   or model.get("supports_image") for model in _provider_models(b)):
                return True
        return False
    return backend_supports_vision(cfg)


def get_primary_backend(cfg: dict, primary_override: str = "") -> dict | None:
    """返回配置中标记为主力的后端，或第一个后端降级。

    primary_override: 可选，覆盖 primary_backend 名称（用于会话级切换）。
    """
    primary_name = primary_override or cfg.get("primary_backend", "")
    backends = [
        b for b in cfg.get("llm_backends", [])
        if b.get("enabled", True) is not False
    ]
    if primary_name:
        for b in backends:
            if b.get("name") == primary_name:
                break
        else:
            b = backends[0] if backends else None
    else:
        b = backends[0] if backends else None
    if not b:
        return None
    models = _provider_models(b)
    if models:
        chosen = next(
            (m for m in models if (m.get("kind") or "chat") == "chat"),
            models[0],
        )
        return _backend_entry(b, chosen)

    bk = b.get("type", "openai_compat")
    supports = backend_supports_vision(b)
    return {
        "name": b.get("name", ""),
        "type": bk,
        "api_key": b.get("api_key", ""),
        "endpoint": b.get("endpoint", ""),
        "model": b.get("model", ""),
        "model_map": b.get("model_map") if isinstance(b.get("model_map"), dict) else {},
        "auth_header": b.get("auth_header", ""),
        "auth_prefix": b.get("auth_prefix") if "auth_prefix" in b else None,
        "context_size": b.get("context_size", 0) or 0,
        "tier": b.get("tier", "fast"),
        "supports_vision": supports,
        "multimodal": False,
        "modality": "multimodal" if supports else "text",
        "capabilities": ["vision"] if supports else [],
    }


def _llm_prep(cfg: dict, tier: str = "") -> tuple[str, str, str]:
    """Legacy: return (api_key, backend, extra) for the FIRST backend.

    Kept for backward compatibility. New code should use call_llm_with_failover().
    """
    backends = get_backends_for_tier(cfg)
    if not backends:
        return "", "", ""
    b = backends[0]
    if b["type"] in ("openai", "openai_compat"):
        return b["api_key"], b["type"], f"{b['endpoint']}|{b['model']}"
    return b["api_key"], b["type"], ""


def _read_note_texts(vault_dir: Path, note_paths: list[str]) -> list[dict]:
    """Read full content of specified note files."""
    notes = []
    for p in note_paths:
        full = vault_dir / p
        if not full.exists():
            continue
        text = full.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        notes.append({"title": full.stem, "frontmatter": fm, "body": body[:2000], "path": p})
    return notes


def cmd_fuse(args, vault_dir: Path) -> None:
    """Adversarial fusion: run experience-agent vs skeptic-agent analysis.

    Use --file for existing notes, --query for ad-hoc questions.
    """
    cfg = get_config()
    tier = args.tier or "capable"

    # Query mode: ad-hoc adversarial fusion against a current question
    if args.query:
        content = args.query[:3000]
        note_type = "经验"
        domain = args.domain or "未分类"
        title = "当前问题"
        query_kw = args.query[:100]

        # Find related notes by keyword matching
        related = find_similar_notes(args.query, vault_dir, limit=5)
        related_text = "\n".join(f"- {n['title']}: {n['body'][:200]}" for n in related) or "(无)"

        print(f"对抗融合分析: 针对问题")
        ellipsis = "..." if len(args.query) > 80 else ""
        print(f'  "{args.query[:80]}{ellipsis}"')
        print("=" * 50)

        # Build prompts for both agents
        exp_prompt = (
            f"你是一位经验丰富的实践者（副脑A）。你的任务是：\n"
            f"1. 基于已有的经验笔记，找到与当前问题相似的情境\n"
            f"2. 建议可复用的策略\n"
            f"3. 给出历史成功率和置信度\n"
            f"4. 如果找不到相似经验，诚实说明\n\n"
            f"当前问题：{args.query}\n\n"
            f"已有相关经验笔记：\n{related_text}\n\n"
            f"请以 Markdown 格式输出，包含：相似情境、建议策略、置信度评估。"
        )
        skp_prompt = (
            f"你是一位严格的质疑者（副脑B）。你的任务是：\n"
            f"1. 找出经验建议与当前情境的差异\n"
            f"2. 评估置信度是否被高估\n"
            f"3. 提出风险点和备选方案\n"
            f"4. 给出降级建议\n\n"
            f"当前问题：{args.query}\n\n"
            f"已有相关经验笔记：\n{related_text}\n\n"
            f"请以 Markdown 格式输出，包含：情境差异、置信度修正、风险点、备选方案。"
        )

        # Step 1: Experience agent + Skeptic agent (parallel if flag set)
        if getattr(args, "parallel", False):
            print("副脑A (经验派) + 副脑B (质疑派) 并行分析中...")
            results = call_llm_parallel(cfg, [
                ("你是经验派实践者。", exp_prompt),
                ("你是严格质疑者。", skp_prompt),
            ], max_workers=2)
            exp_view, skp_view = results[0], results[1]
        else:
            print("副脑A (经验派) 分析中...")
            exp_view = call_llm_with_failover(cfg, "你是经验派实践者。", exp_prompt)
            print("副脑B (质疑派) 分析中...")
            skp_view = call_llm_with_failover(cfg, "你是严格质疑者。", skp_prompt)

        # Step 2: Fusion (always depends on both views)
        print("融合分析中...")
        fusion_prompt = (
            f"你是一位决策融合专家。请综合以下两个视角的分析，生成带置信度的推荐方案：\n\n"
            f"经验派观点：\n{exp_view}\n\n"
            f"质疑派观点：\n{skp_view}\n\n"
            f"当前问题：{args.query}\n\n"
            f"请以 Markdown 格式输出融合结论，包含：\n"
            f"1. 综合推荐方案及置信度\n"
            f"2. 关键决策点\n"
            f"3. 切换条件"
        )
        fusion = call_llm_with_failover(cfg, "你是决策融合专家。", fusion_prompt)

        # Print result
        print(f"\n{'=' * 55}")
        print(f"对抗融合结果")
        print(f"{'=' * 55}\n")
        print(f"【经验派观点】\n{exp_view}\n")
        print(f"【质疑派观点】\n{skp_view}\n")
        print(f"【融合结论】\n{fusion}\n")

        # Save
        out_dir = vault_dir / "元笔记" / "对抗分析"
        out_dir.mkdir(parents=True, exist_ok=True)
        date_str = date.today().strftime("%Y-%m-%d")
        slug = slugify(query_kw)[:20] or "query"
        out_file = out_dir / f"{date_str}_{slug}_fusion.md"
        out_file = unique_filepath(out_file)
        out_file.write_text(
            f"---\ntype: 对抗分析\ntarget_type: query\ndate: {date_str}\n"
            f'query: "{args.query[:200]}"\n---\n\n'
            f"# 对抗分析: 当前问题\n\n"
            f"## 问题\n{args.query}\n\n"
            f"## 相关经验\n{related_text}\n\n"
            f"## 经验派观点\n\n{exp_view}\n\n"
            f"## 质疑派观点\n\n{skp_view}\n\n"
            f"## 融合结论\n\n{fusion}\n",
            encoding="utf-8"
        )
        print(f"对抗分析已保存到: {out_file}")
        # Changelog
        try:
            clog = Changelog(vault_dir)
            clog.append("fuse", f"实时对抗融合: {args.query[:50]}")
        except Exception:
            pass
        return

    # File mode: original behavior
    if not args.file:
        print("请指定 --file 目标笔记路径 或 --query 当前问题")
        return
    target_file = (vault_dir / args.file).resolve()
    if not target_file.exists() or not str(target_file).startswith(str(vault_dir.resolve())):
        print(f"路径无效或不存在: {target_file}")
        return

    text = target_file.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)
    note_type = fm.get("type", "经验")
    domain = fm.get("domain", [])
    if isinstance(domain, list):
        domain = ", ".join(domain)
    content = body[:3000]

    # Find related notes
    related = []
    search_domain = fm.get("domain", [None])[0] if isinstance(fm.get("domain"), list) else None
    if search_domain:
        related = read_experience_notes(vault_dir, domain=search_domain, limit=3)
    related_text = "\n".join(f"- {n['title']}: {n['body'][:200]}" for n in related) or "(无)"

    print(f"对抗融合分析: {target_file.name}")
    print("=" * 50)

    # Step 1: Experience agent + Skeptic agent (parallel if flag set)
    def _fuse_prompt(ppt: str, pfmt: dict) -> str:
        return ppt.format(**pfmt)

    fuse_fmt = dict(title=target_file.stem, type=note_type, domain=domain,
                    content=content, related_notes=related_text)

    if getattr(args, "parallel", False):
        print("副脑A (经验派) + 副脑B (质疑派) 并行分析中...")
        results = call_llm_parallel(cfg, [
            ("你是经验派实践者。", _ADVERSARIAL_EXPERIENCE_PROMPT.format(**fuse_fmt)),
            ("你是严格质疑者。", _ADVERSARIAL_SKEPTIC_PROMPT.format(**fuse_fmt)),
        ], max_workers=2)
        exp_view, skp_view = results[0], results[1]
    else:
        print("副脑A (经验派) 分析中...")
        exp_view = call_llm_with_failover(cfg, "你是经验派实践者。",
            _ADVERSARIAL_EXPERIENCE_PROMPT.format(**fuse_fmt))
        print("副脑B (质疑派) 分析中...")
        skp_view = call_llm_with_failover(cfg, "你是严格质疑者。",
            _ADVERSARIAL_SKEPTIC_PROMPT.format(**fuse_fmt))

    # Step 2: Fusion
    print("融合分析中...")
    fusion = call_llm_with_failover(cfg, "你是决策融合专家。",
        _ADVERSARIAL_FUSION_PROMPT.format(
            title=target_file.stem, type=note_type, domain=domain,
            experience_view=exp_view, skeptic_view=skp_view
        ))

    # Save
    out_dir = vault_dir / "元笔记" / "对抗分析"
    out_dir.mkdir(parents=True, exist_ok=True)
    date_str = date.today().strftime("%Y-%m-%d")
    out_file = out_dir / f"{date_str}_{slugify(target_file.stem)}_fusion.md"
    out_file = unique_filepath(out_file)
    out_file.write_text(
        f"---\ntype: 对抗分析\ntarget_type: {note_type}\n"
        f'target_file: "{args.file}"\ndate: {date_str}\n'
        f"---\n\n"
        f"# 对抗分析: {target_file.stem}\n\n"
        f"## 经验派观点\n\n{exp_view}\n\n"
        f"## 质疑派观点\n\n{skp_view}\n\n"
        f"## 融合结论\n\n{fusion}\n",
        encoding="utf-8"
    )
    print(f"\n对抗分析已保存到: {out_file}")

    # Changelog
    try:
        clog = Changelog(vault_dir)
        clog.append("fuse", f"对抗融合: {target_file.stem}")
    except Exception:
        pass


def cmd_activate(args, vault_dir: Path) -> None:
    """Record an experience activation: track reuse, update confidence, append log."""
    cfg = get_config()
    tier = args.tier or "capable"

    target_file = (vault_dir / args.file).resolve()
    if not target_file.exists() or not str(target_file).startswith(str(vault_dir.resolve())):
        print(f"路径无效或不存在: {target_file}")
        return

    text = target_file.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)
    if fm.get("type") != "经验":
        print(f"目标笔记不是经验类型 (type={fm.get('type', '?')})")
        return

    old_confidence = float(fm.get("confidence", 0.5))
    activation_count = int(fm.get("activation_count", 0))
    new_count = activation_count + 1
    domains = fm.get("domain", [])
    title = target_file.stem

    print(f"\n正在激活经验: {title}")
    print(f"  原 confidence: {old_confidence}")
    print(f"  当前激活次数: {activation_count}")
    print()

    # Interactive Q&A
    print("=" * 50)
    print("请回答以下问题以记录复用结果：")
    print()

    situation = input("[1/3] 这次情境与原始情境的差异？\n> ").strip()
    result = input("[2/3] 复用结果？（成功/部分成功/失败）\n> ").strip()
    update_suggestion = input("[3/3] 如果更新这条经验，你会添加什么？\n> ").strip()

    # Call AI to evaluate new confidence
    system_prompt = (
        "你是一位经验评估专家。根据用户对经验复用的描述，"
        "评估新的置信度。只返回一个0.0到1.0之间的数字，不要返回其他内容。"
    )
    user_prompt = (
        f"原始经验标题：{title}\n"
        f"领域：{domains}\n"
        f"原置信度：{old_confidence}\n"
        f"激活次数：{activation_count}\n"
        f"情境差异：{situation}\n"
        f"复用结果：{result}\n"
        f"更新建议：{update_suggestion}\n\n"
        "请评估新的置信度（0.0~1.0）："
    )

    print("\n  正在评估置信度...")
    response = call_llm_with_failover(cfg, system_prompt, user_prompt).strip()

    try:
        new_confidence = float(response)
        new_confidence = max(0.0, min(1.0, new_confidence))
    except ValueError:
        # Fallback: adjust based on result
        new_confidence = old_confidence
        if "失败" in result or "部分成功" in result:
            new_confidence = max(0.1, old_confidence - 0.2)
        elif "成功" in result:
            new_confidence = min(1.0, old_confidence + 0.1)

    # Determine failure condition
    failure_condition = ""
    if "失败" in result or "部分成功" in result:
        failure_condition = update_suggestion

    # Build and append activation log
    today = date.today().isoformat()
    log_entry = {
        "date": today,
        "activation_number": new_count,
        "situation": situation,
        "strategy": fm.get("pattern_tag", "—"),
        "result": result,
        "deviation": update_suggestion,
        "old_confidence": old_confidence,
        "new_confidence": new_confidence,
        "failure_condition": failure_condition,
    }

    append_activation_log(target_file, log_entry)

    # Update frontmatter
    update_frontmatter_field(target_file, "confidence", new_confidence)
    update_frontmatter_field(target_file, "activation_count", new_count)

    # If failure, also add failure condition to frontmatter
    if failure_condition:
        existing_failures = fm.get("failure_conditions", [])
        if isinstance(existing_failures, str):
            existing_failures = [existing_failures]
        if update_suggestion not in existing_failures:
            existing_failures.append(update_suggestion)
            update_frontmatter_field(target_file, "failure_conditions", existing_failures)

    print(f"\n更新完成:")
    print(f"  - confidence: {old_confidence} → {new_confidence}")
    print(f"  - activation_count: {activation_count} → {new_count}")
    if failure_condition:
        print(f"  - 新增失效条件")
    print(f"  - 已追加到激活日志")

    # Changelog
    try:
        clog = Changelog(vault_dir)
        clog.append("activate", f"激活经验: {target_file.stem} (confidence {old_confidence}→{new_confidence})")
    except Exception:
        pass


def cmd_promote(args, vault_dir: Path) -> None:
    """Promote experiences to quasi-knowledge when conditions are met."""
    cfg = get_config()
    tier = args.tier or "fast"

    if args.list:
        # Scan for candidates: activation_count >= 3 AND confidence >= 0.7
        candidates = []
        exp_dir = vault_dir / "经验"
        if not exp_dir.exists():
            exp_dir = vault_dir / "知识"
        if exp_dir.exists():
            for md_file in sorted(exp_dir.rglob("*.md"), reverse=True):
                fm, body = parse_frontmatter(md_file.read_text(encoding="utf-8")[:2000])
                if fm.get("type") != "经验":
                    continue
                ac = int(fm.get("activation_count", 0))
                cf = float(fm.get("confidence", 0))
                if ac >= 3 and cf >= 0.7:
                    candidates.append({
                        "file": str(md_file.relative_to(vault_dir)),
                        "title": md_file.stem,
                        "activation_count": ac,
                        "confidence": cf,
                    })

        if not candidates:
            print("没有满足条件的待升级经验。")
            print("条件：activation_count >= 3 且 confidence >= 0.7")
            return

        print(f"\n待升级经验（满足条件）：\n")
        for i, c in enumerate(candidates, 1):
            print(f"  [{i}] {c['title']}")
            print(f"      activation: {c['activation_count']}, confidence: {c['confidence']}")
        return

    if args.file:
        target_file = vault_dir / args.file
        if not target_file.exists():
            print(f"文件不存在: {target_file}")
            return

        text = target_file.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        if fm.get("type") != "经验":
            print(f"目标笔记不是经验类型 (type={fm.get('type', '?')})")
            return

        ac = int(fm.get("activation_count", 0))
        cf = float(fm.get("confidence", 0))
        if ac < 3 or cf < 0.7:
            print(f"条件不满足：activation={ac} (需≥3), confidence={cf} (需≥0.7)")
            cont = input("是否仍要继续升级？[y/N]: ").strip().lower()
            if cont != "y":
                return

        # Generate quasi-knowledge draft
        print("\n正在生成准知识草稿...\n")
        system_prompt = (
            "你是一位知识提炼专家。将个人经验转化为通用的准知识（quasi-knowledge）。\n"
            "去除个人情绪和具体情境，保留可迁移的策略和模式。"
        )
        user_prompt = (
            f"请将以下经验笔记转化为准知识格式。\n\n"
            f"标题：{target_file.stem}\n"
            f"领域：{fm.get('domain', [])}\n"
            f"内容：\n{body}\n\n"
            f"请输出以下格式：\n"
            f"---\ntype: 准知识\ndomain: [领域]\npattern_tag: [标签]\n---\n\n"
            f"# 准知识: {{标题}}\n\n"
            f"## 策略\n1. ...\n\n"
            f"## 适用条件\n- ...\n\n"
            f"## 失效条件\n- ...\n\n"
            f"## 来源经验\n- [[{target_file.stem}]]\n"
        )

        draft = call_llm_with_failover(cfg, system_prompt, user_prompt)

        print(draft)
        print()

        # User confirmation
        ans = input("确认写入准知识？[y/n/edit]: ").strip().lower()

        if ans == "edit":
            print("\n草稿已保存到临时文件，编辑后重启 promote 命令。")
            # Save draft for manual editing
            draft_dir = vault_dir / "元笔记" / "调试"
            draft_dir.mkdir(parents=True, exist_ok=True)
            draft_file = draft_dir / f"promote_draft_{target_file.stem}.md"
            draft_file.write_text(draft, encoding="utf-8")
            print(f"临时文件: {draft_file}")
            try:
                Changelog(vault_dir).append("promote", f"草稿待编辑: {target_file.stem}")
            except Exception:
                pass
            return

        if ans == "y":
            # Parse the draft frontmatter
            draft_fm, draft_body = parse_frontmatter(draft)
            if not draft_fm:
                # Use default frontmatter
                draft_fm = {
                    "type": "准知识",
                    "domain": fm.get("domain", ["未分类"]),
                    "pattern_tag": fm.get("pattern_tag", []),
                    "source": target_file.stem,
                    "confidence": cf,
                }
                draft_body = draft

            # Write to 准知识/模式谱系/
            out_dir = vault_dir / "准知识" / "模式谱系"
            out_dir.mkdir(parents=True, exist_ok=True)
            date_str = date.today().strftime("%Y-%m-%d")
            out_file = out_dir / f"{date_str}_{slugify(target_file.stem)}.md"
            out_file = unique_filepath(out_file)

            # Write YAML frontmatter
            fm_lines = ["---"]
            for key, value in draft_fm.items():
                if isinstance(value, list):
                    fm_lines.append(f"{key}: [{', '.join(str(v) for v in value)}]")
                elif isinstance(value, bool):
                    fm_lines.append(f"{key}: {'true' if value else 'false'}")
                elif isinstance(value, (int, float)):
                    fm_lines.append(f"{key}: {value}")
                elif value is None:
                    fm_lines.append(f"{key}: ")
                else:
                    if " " in str(value):
                        fm_lines.append(f'{key}: "{value}"')
                    else:
                        fm_lines.append(f"{key}: {value}")
            fm_lines.append("---")

            out_content = "\n".join(fm_lines) + "\n\n" + draft_body
            out_file.write_text(out_content, encoding="utf-8")

            # Add wikilink in original experience note
            update_wikilinks(target_file, [out_file.stem])

            print(f"\n已写入：{out_file}")
            print(f"原经验笔记已添加链接到准知识。")
            try:
                Changelog(vault_dir).append("promote", f"经验→准知识: {target_file.stem}")
            except Exception:
                pass
        else:
            print("已取消。")

        return

    # No args: show help
    print("用法: python cortexia-ai.py promote --list   # 查看待升级经验")
    print("      python cortexia-ai.py promote -f <笔记> # 升级指定经验")


def cmd_wander(args, vault_dir: Path) -> None:
    """Wander mode: random walk through notes, discover cross-domain patterns."""
    cfg = get_config()
    tier = args.tier or "fast"

    depth = args.depth
    from_dir = args.from_dir
    to_dir = args.to_dir

    # Collect candidate notes
    all_notes = []
    for d in [vault_dir / "知识"]:
        if d.exists():
            all_notes.extend(list(d.rglob("*.md")))

    if not all_notes:
        print("没有可漫游的笔记。")
        return

    # Filter by from_dir if specified
    if from_dir:
        from_path = vault_dir / from_dir
        all_notes = [n for n in all_notes if str(n).startswith(str(from_path))]
        if not all_notes:
            print(f"在 {from_dir} 中没有找到笔记。")
            return

    # Random walk
    import random as _random
    start = _random.choice(all_notes)
    current = start
    path_notes = [current]

    for step in range(depth - 1):
        text = current.read_text(encoding="utf-8")
        links = re.findall(r'\[\[([^\]]+)\]\]', text)
        # Filter to actual note links (not template placeholders)
        links = [l for l in links if "tp." not in l and l.strip()]

        if not links:
            break

        # Try to find a linked note file
        found = False
        for link in links:
            # Look for the linked file
            for ext in [".md", ""]:
                linked_path = current.parent / f"{link}{ext}"
                if linked_path.exists():
                    if to_dir:
                        to_path = vault_dir / to_dir
                        if not str(linked_path).startswith(str(to_path)):
                            continue
                    current = linked_path
                    path_notes.append(current)
                    found = True
                    break
            if found:
                break

        if not found:
            break

    # Build path description
    path_desc = " → ".join(n.stem for n in path_notes)

    print(f"启动漫游模式...")
    print(f"  起点：{start.relative_to(vault_dir)}")
    print(f"  路径：{path_desc}")
    print()

    # AI discovery
    notes_content = ""
    for i, n in enumerate(path_notes, 1):
        try:
            fm, body = parse_frontmatter(n.read_text(encoding="utf-8")[:1500])
            notes_content += f"\n### 节点 {i}: {n.stem}\n领域: {fm.get('domain', '—')}\n{body[:500]}\n"
        except Exception:
            continue

    print("正在分析跨领域模式...")
    system_prompt = "你擅长发现跨领域联系和隐含模式。"
    user_prompt = (
        f"以下是漫游路径中的笔记序列：\n{notes_content}\n\n"
        f"路径：{path_desc}\n\n"
        f"请分析这条漫游路径，发现：\n"
        f"1. 这些笔记之间的底层共同模式\n"
        f"2. 跨领域链接的具体描述\n"
        f"3. 待验证的假设（基于这些链接）\n"
        f"4. 行动建议\n\n"
        f"输出格式：Markdown，可直接存入 Obsidian。"
    )

    result = call_llm_with_failover(cfg, system_prompt, user_prompt)

    # Save result
    out_dir = vault_dir / "元笔记" / "意外发现"
    out_dir.mkdir(parents=True, exist_ok=True)
    date_str = date.today().strftime("%Y-%m-%d")
    out_file = out_dir / f"{date_str}_wander_{slugify(start.stem)}.md"
    out_file = unique_filepath(out_file)

    report = (
        f"---\ntype: 意外发现\ndate: {date_str}\n"
        f"path: [{', '.join(n.stem for n in path_notes)}]\ndepth: {len(path_notes)}\n"
        f"---\n\n"
        f"# 意外发现\n\n"
        f"## 起点\n[[{start.stem}]]\n\n"
        f"## 漫游路径\n"
    )
    for i, n in enumerate(path_notes, 1):
        rel = n.relative_to(vault_dir)
        report += f"{i}. [[{rel}]]\n"
    report += (
        f"\n## 意外发现\n\n{result}\n"
        f"\n## 漫游报告\n\n路径：{path_desc}\n"
        f"深度：{len(path_notes)}\n"
    )

    out_file.write_text(report, encoding="utf-8")
    print(f"\n{result}")
    print(f"\n漫游报告已保存到: {out_file}")

    # Extract mode: also run pattern extraction on the path
    if args.extract:
        print("\n正在提取路径模式...")
        extract_prompt = (
            f"请分析以下漫游路径中的笔记，提取可迁移的跨领域策略：\n"
            f"{notes_content}\n\n"
            f"要求：\n1. 提取3个跨领域策略\n2. 指出共同盲区\n3. 生成1个待验证假设"
        )
        extract_result = call_llm_with_failover(cfg, "你是一位认知科学家。", extract_prompt)
        extract_file = out_dir / f"{date_str}_wander_{slugify(start.stem)}_extract.md"
        extract_file.write_text(
            f"---\ntype: 模式提取\nsource: wander\npath: {path_desc}\ndate: {date_str}\n---\n\n"
            f"# 漫游模式提取: {start.stem}\n\n{extract_result}\n",
            encoding="utf-8"
        )
        print(f"模式提取已保存到: {extract_file}")


def cmd_chat(args, vault_dir: Path) -> None:
    """Conversational input: type text directly and have it extracted.

    Supports --interactive (interactive Q&A for experience capture)
    and --quick (skip Q&A, mark as raw).
    """
    cfg = get_config()
    tier = args.tier or "fast"

    # Get text from args, stdin, or file
    text = args.text
    if args.file:
        fp = (vault_dir / args.file).resolve()
        if not fp.exists():
            print(f"文件不存在: {fp}")
            return
        text = extract_text_from_file(fp)
    elif not text:
        print("请输入文本 (Ctrl+Z 回车结束):")
        try:
            text = sys.stdin.read()
        except KeyboardInterrupt:
            return

    if not text or len(text.strip()) < 20:
        print("文本过短，无法处理")
        return

    # Interactive mode: ask questions before extraction
    if args.interactive:
        # Detect types first
        print("正在分析笔记类型...")
        type_detect_prompt = (
            "分析以下文本，只返回它属于的笔记类型（用逗号分隔，从以下选择：经验、想法、知识、创新、画像、系统设定、模板）。\n"
            "如果包含多种类型，全部列出。如果一篇都不属于，返回：无\n\n"
            f"文本：\n{text[:2000]}"
        )
        type_result = call_llm_with_failover(cfg, "你擅长对文本进行分类。", type_detect_prompt).strip()
        detected_types = [t.strip() for t in type_result.split("，") if t.strip() in ("经验", "想法", "知识", "创新", "画像", "系统设定", "模板")]

        if detected_types:
            # Load questions config
            q_file = CONFIG_DIR / "questions.yml"
            questions = _load_questions(q_file)

            print(f"\n检测到笔记类型：{'、'.join(detected_types)}")
            print("开始交互式追问...\n")

            qa_pairs = []
            for nt in detected_types:
                nt_questions = questions.get(nt, [])
                if not nt_questions:
                    continue
                print(f"\n【{nt}类型追问】")
                for i, q in enumerate(nt_questions, 1):
                    answer = input(f"  [{i}/{len(nt_questions)}] {q}\n  > ").strip()
                    qa_pairs.append((q, answer))

            # Prepend Q&A to text for richer extraction
            if qa_pairs:
                qa_text = "\n\n【交互式追问记录】\n"
                for q, a in qa_pairs:
                    qa_text += f"Q: {q}\nA: {a}\n"
                text = qa_text + "\n\n【原始输入】\n" + text

    print("正在分析...")

    # 长文本自动分块（PDF 可能提取出数万字符）
    CHUNK_LIMIT = 3000
    if len(text) > CHUNK_LIMIT:
        chunks = [text[i:i+CHUNK_LIMIT] for i in range(0, len(text), CHUNK_LIMIT)]
        print(f"  文本较长（{len(text)} 字符），已切为 {len(chunks)} 块逐块提取")

    system_prompt = _EXTRACTION_SYSTEM_PROMPT
    if getattr(args, "writing_rules", False):
        wr_path = vault_dir / "writing_rules.md"
        if wr_path.exists():
            wr_text = wr_path.read_text(encoding="utf-8")
            system_prompt += f"\n附加写作规则（覆盖默认风格，严格执行）：\n{wr_text}\n"

    if len(text) > CHUNK_LIMIT:
        all_type_blocks = []
        total_chunks = (len(text) + CHUNK_LIMIT - 1) // CHUNK_LIMIT
        for idx in range(total_chunks):
            chunk_text = text[idx * CHUNK_LIMIT:(idx + 1) * CHUNK_LIMIT]
            print(f"  处理第 {idx+1}/{total_chunks} 块...", end="\r", flush=True)
            chunk_system = system_prompt
            if total_chunks > 1:
                chunk_system += (
                    f"\n\n注意：这是长文档的第 {idx+1}/{total_chunks} 部分，"
                    f"只需提取当前片段中的内容。避免推导之前或之后片段未提及的信息。"
                )
            try:
                chunk_result = call_llm_with_failover(
                    cfg, chunk_system,
                    _EXTRACTION_USER_PROMPT.format(extracted_text=chunk_text),
                ).strip()
                if chunk_result and chunk_result != "NO_EXPERIENCE_FOUND":
                    blocks = parse_multi_type_result(chunk_result)
                    all_type_blocks.extend(blocks)
            except Exception as e:
                print(f"\n  第{idx+1}块提取出错: {e}")
        if total_chunks > 1:
            print()
        result = ""
        type_blocks = all_type_blocks
    else:
        user_prompt = _EXTRACTION_USER_PROMPT.format(extracted_text=text)
        result = call_llm_with_failover(cfg, system_prompt, user_prompt)
        result = result.strip()
        if result == "NO_EXPERIENCE_FOUND":
            print("未找到可提取的内容。")
            return
        type_blocks = parse_multi_type_result(result)
        if not type_blocks:
            print("解析失败，原始响应:")
            print(result[:500])
            return

    type_labels = {"经验": "经验", "想法": "想法", "知识": "知识点", "创新": "创新点", "画像": "画像", "系统设定": "系统设定", "模板": "模板"}
    for note_type, fm, body in type_blocks:
        title = fm.get("title", "") or fm.get("topic", "") or "untitled"
        slug = slugify(title)

        # Quick mode: mark as raw
        if args.quick:
            fm["status"] = "raw"

        note_path = write_typed_note(note_type, fm, body, slug, vault_dir)
        label = type_labels.get(note_type, note_type)
        print(f"  [{label}] {note_path}")

        # Auto-link new note
        try:
            auto_link_new_note(note_path, vault_dir, cfg, tier)
        except Exception:
            pass

    print(f"共提取 {len(type_blocks)} 条笔记。")

    # Auto-activation detection
    if not args.quick:
        for note_type, fm, body in type_blocks:
            if note_type == "经验":
                title = fm.get("title", "") or "untitled"
                similar = find_similar_notes(f"{title} {body[:500]} {fm.get('trigger', '')} {fm.get('domain', [])}", vault_dir, limit=3)
                if similar:
                    print(f"\n检测到可能复用了已有经验：")
                    for s in similar[:2]:
                        print(f"  [[{s['title']}]] (匹配度: {s['score']})")
                    ans = input("是否记录这些经验的激活结果？[y/N]: ").strip().lower()
                    if ans == "y":
                        for s in similar[:2]:
                            print(f"\n记录 [[{s['title']}]] 的激活结果...")
                            # Quick-activate: use the just-extracted note content as context
                            old_fm = s["frontmatter"]
                            old_conf = float(old_fm.get("confidence", 0.5))
                            old_count = int(old_fm.get("activation_count", 0))
                            result_text = input(f"  复用 [[{s['title']}]] 的结果？（成功/部分成功/失败）\n> ").strip()
                            deviation = input(f"  与经验 [[{s['title']}]] 的偏差？\n> ").strip()
                            new_conf = old_conf
                            if "失败" in result_text or "部分成功" in result_text:
                                new_conf = max(0.1, old_conf - 0.2)
                            elif "成功" in result_text:
                                new_conf = min(1.0, old_conf + 0.1)
                            note_path = vault_dir / s["path"]
                            append_activation_log(note_path, {
                                "date": date.today().isoformat(),
                                "activation_number": old_count + 1,
                                "situation": body[:200],
                                "strategy": old_fm.get("pattern_tag", "—"),
                                "result": result_text,
                                "deviation": deviation,
                                "old_confidence": old_conf,
                                "new_confidence": new_conf,
                                "failure_condition": deviation if "失败" in result_text or "部分成功" in result_text else "",
                            })
                            update_frontmatter_field(note_path, "confidence", new_conf)
                            update_frontmatter_field(note_path, "activation_count", old_count + 1)
                            print(f"  [[{s['title']}]] 激活记录完成")
                    break  # Only prompt once per chat session


def _load_questions(q_file: Path) -> dict:
    """Load interactive questions from questions.yml; create default if not exists."""
    default_questions = {
        "经验": [
            "你最初的假设是什么？",
            "实际结果与预期的最大偏差？",
            "当时的能量/情绪状态？",
            "如果重来，你会改变哪个决策点？",
            "这个策略在什么情境下会失效？",
            "你当时犹豫了什么？为什么最终选择这个方案？",
        ],
        "想法": [
            "这个灵感来自什么触发？",
            "如果实现，最大的阻碍是什么？",
            "48 小时后，你还觉得它重要吗？",
        ],
        "知识": [
            "这个知识解决过你什么问题？",
            "它和哪些已有知识矛盾或互补？",
            "你验证过它的准确性吗？来源可靠吗？",
        ],
        "创新": [
            "这个创新的核心洞察是什么？",
            "它与现有方案相比最大的优势在哪里？",
            "实现它需要什么前提条件？",
        ],
        "画像": [
            "这个偏好体现在哪些日常行为中？",
            "这个习惯对你的工作效率有多大影响？",
            "这个价值观在什么情境下会被挑战？",
        ],
        "系统设定": [
            "这条设定适用于所有场景还是特定领域？",
            "如果这条设定与其他规则冲突，优先哪个？",
            "设定触发的明确信号是什么？",
        ],
        "模板": [
            "这个模板适用的典型场景是什么？",
            "模板中哪些部分是可变的、哪些是固定的？",
            "这个模板的预期输出长度和格式？",
        ],
    }

    if q_file.exists():
        try:
            import yaml
            with open(q_file, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or default_questions
        except ImportError:
            # Fallback: simple parser
            try:
                text = q_file.read_text(encoding="utf-8")
                result = {}
                current_type = None
                for line in text.splitlines():
                    if line.strip().endswith(":") and not line.startswith(" "):
                        current_type = line.strip().rstrip(":")
                        result[current_type] = []
                    elif line.strip().startswith("- ") and current_type:
                        result[current_type].append(line.strip()[2:].strip())
                if result:
                    return result
            except Exception:
                pass

    # Create default
    q_file.parent.mkdir(parents=True, exist_ok=True)
    yaml_lines = []
    for nt, qs in default_questions.items():
        yaml_lines.append(f"{nt}:")
        for q in qs:
            yaml_lines.append(f"  - \"{q}\"")
    q_file.write_text("\n".join(yaml_lines), encoding="utf-8")
    return default_questions


def cmd_watch(args, vault_dir: Path) -> None:
    """Watch 待处理/ directory for new files and auto-process."""
    import time as _time

    ingest_dir = vault_dir / "待处理"
    ingest_dir.mkdir(parents=True, exist_ok=True)

    interval = args.interval
    batch_size = getattr(args, "batch_size", 0) or 0
    parallel = getattr(args, "parallel", False) and batch_size > 0

    print(f"守护模式启动: 监控 {ingest_dir}")
    print(f"扫描间隔: {interval}秒 | Ctrl+C 停止")
    if parallel:
        print(f"批量模式: 积累 {batch_size} 个文件后并行处理")
    print()

    seen = set(f.name for f in list_ingest_files(vault_dir))

    try:
        while True:
            current = set()
            new_files = []
            for f in sorted(ingest_dir.iterdir()):
                if f.is_file() and f.suffix.lower() in {".md", ".txt", ".pdf", ".docx"}:
                    current.add(f.name)
                    if f.name not in seen:
                        new_files.append(f)

            if new_files:
                if parallel:
                    # Batch mode: accumulate and process in parallel
                    for f in new_files:
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] 新文件: {f.name}")
                    if len(new_files) >= batch_size:
                        print(f"批量处理 {len(new_files)} 个文件（并行）...")
                        cfg = get_config()
                        tier = args.tier or "fast"
                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=min(batch_size, len(new_files))
                        ) as pool:
                            def _watch_process(fpath: Path) -> None:
                                text = extract_text_from_file(fpath)
                                if text and len(text) >= 50:
                                    up = _EXTRACTION_USER_PROMPT.format(extracted_text=text)
                                    try:
                                        r = call_llm_with_failover(cfg, _EXTRACTION_SYSTEM_PROMPT, up)
                                        r = r.strip()
                                        if r != "NO_EXPERIENCE_FOUND":
                                            blocks = parse_multi_type_result(r)
                                            for nt, fm, body in blocks:
                                                sl = slugify(fm.get("title", "") or fpath.stem)
                                                np = write_typed_note(nt, fm, body, sl, vault_dir)
                                                print(f"  [{nt}] {np}")
                                                try:
                                                    auto_link_new_note(np, vault_dir, cfg, tier)
                                                except Exception:
                                                    pass
                                    except Exception as e:
                                        print(f"  处理失败 {fpath.name}: {e}")
                                move_to_processed(fpath, vault_dir)
                            list(pool.map(_watch_process, new_files))
                    else:
                        print(f"  积累中... ({len(new_files)}/{batch_size})")
                else:
                    # Process each new file immediately (original behavior)
                    for f in new_files:
                        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 新文件: {f.name}")
                        text = extract_text_from_file(f)
                        if text and len(text) >= 50:
                            cfg = get_config()
                            tier = args.tier or "fast"
                            user_prompt = _EXTRACTION_USER_PROMPT.format(extracted_text=text)
                            try:
                                result = call_llm_with_failover(cfg, _EXTRACTION_SYSTEM_PROMPT, user_prompt)
                                result = result.strip()
                                if result != "NO_EXPERIENCE_FOUND":
                                    blocks = parse_multi_type_result(result)
                                    for nt, fm, body in blocks:
                                        slug = slugify(fm.get("title", "") or f.stem)
                                        np = write_typed_note(nt, fm, body, slug, vault_dir)
                                        print(f"  [{nt}] {np}")
                                        # 自动补链
                                        try:
                                            auto_link_new_note(np, vault_dir, cfg, tier)
                                        except Exception:
                                            pass
                                else:
                                    print("  (无可提取内容)")
                            except Exception as e:
                                print(f"  处理失败: {e}")
                        move_to_processed(f, vault_dir)
            seen = current
            _time.sleep(interval)
    except KeyboardInterrupt:
        print("\n守护模式已停止。")


def cmd_auto_review(args, vault_dir: Path) -> None:
    """Automated weekly review: run pattern-extract + weekly-review + vitality decay."""
    cfg = get_config()
    tier = args.tier or "fast"

    week = args.week

    out_dir = vault_dir / "元笔记" / "自动复盘"
    out_dir.mkdir(parents=True, exist_ok=True)
    date_str = date.today().strftime("%Y-%m-%d")
    wlabel = week or date.today().isocalendar()[1]

    print(f"自动复盘: 第{wlabel}周")
    print()

    # Prepare both analyses' data (independent)
    # 1. Pattern extract data
    pattern_notes = read_experience_notes(vault_dir, limit=10)
    pattern_text = ""
    if pattern_notes:
        pattern_text = "\n".join(f"- {n['title']}: {n['body'][:300]}" for n in pattern_notes)

    # 2. Weekly review data
    week_start = date.today()
    try:
        from datetime import timedelta
        week_start = date.today() - timedelta(days=date.today().weekday())
    except Exception:
        pass
    week_notes_list = read_experience_notes(vault_dir, since=week_start)
    week_text = ""
    if week_notes_list:
        week_text = "\n".join(
            f"- {n['title']}: domain={n['frontmatter'].get('domain', [])}\n{n['body'][:200]}"
            for n in week_notes_list
        )

    # Run both LLM calls (parallel if both have data)
    tasks = []
    labels = []
    if pattern_text:
        tasks.append((
            "你是一位认知科学家。",
            f"分析以下经验笔记，提取3个跨领域策略、共同盲区、1个待验证假设。\n{pattern_text}",
        ))
        labels.append(("1/3 模式提取", f"模式提取_{date_str}.md", f"# 模式提取 ({wlabel}周)\n\n"))
    if week_text:
        tasks.append((
            "你是个人知识管理教练。",
            f"以下是本周经验笔记。总结新经验、识别可升级为准知识的经验、发现跨领域链接、提出待验证假设。\n{week_text}",
        ))
        labels.append(("2/3 周报生成", f"周报_{date_str}.md", f"# 本周经验报告 ({wlabel}周)\n\n"))

    if not tasks:
        print("没有足够的笔记数据，跳过分析。")
    elif len(tasks) > 1 and getattr(args, "parallel", False):
        print(f"并行运行: {labels[0][0]} + {labels[1][0]}...")
        results = call_llm_parallel(cfg, tasks, max_workers=2)
        for (lbl, fname, header), r in zip(labels, results):
            if r and not r.startswith("ERROR:"):
                fpath = out_dir / fname
                fpath.write_text(f"{header}{r}", encoding="utf-8")
                print(f"  {lbl}已保存: {fpath}")
    else:
        for (lbl, fname, header), (sp, up) in zip(labels, tasks):
            print(f"{lbl}...")
            r = call_llm_with_failover(cfg, sp, up)
            if r and not r.startswith("ERROR:"):
                fpath = out_dir / fname
                fpath.write_text(f"{header}{r}", encoding="utf-8")
                print(f"  {lbl}已保存: {fpath}")

    # 3. Vitality decay
    if args.full:
        print("3/3 活力值衰减...")
        all_notes = read_experience_notes(vault_dir, limit=999)
        if all_notes:
            today = date.today()
            for n in all_notes:
                fm = n["frontmatter"]
                last_reviewed_str = fm.get("last_reviewed", "")
                if last_reviewed_str and last_reviewed_str != "-":
                    try:
                        lr = datetime.strptime(str(last_reviewed_str)[:10], "%Y-%m-%d").date()
                        months_passed = max(0, (today.year - lr.year) * 12 + today.month - lr.month)
                        if months_passed > 0:
                            old_count = int(fm.get("activation_count", 0))
                            new_count = max(0, old_count - months_passed)
                            if old_count != new_count:
                                act_str = f"activation_count: {old_count}"
                                new_str = f"activation_count: {new_count}"
                                # Update activation_count in the file
                                fp = vault_dir / n["path"]
                                content = fp.read_text(encoding="utf-8")
                                if act_str in content:
                                    content = content.replace(act_str, new_str)
                                    # Also update last_reviewed
                                    content = re.sub(
                                        r"last_reviewed:.*",
                                        f"last_reviewed: {date_str}",
                                        content,
                                        count=1
                                    )
                                    fp.write_text(content, encoding="utf-8")
                    except (ValueError, TypeError):
                        pass
            print(f"  活力值衰减完成 (扫描 {len(all_notes)} 条经验)")

    print(f"\n自动复盘完成。结果保存在: {out_dir}")

    # Changelog
    try:
        clog = Changelog(vault_dir)
        clog.append("auto-review", f"第{wlabel}周自动复盘{' (含活力衰减)' if args.full else ''}")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Project system — helpers
# ---------------------------------------------------------------------------

def _init_project(vault_dir: Path, name: str) -> Path:
    """Create a new project container with directory structure and metadata."""
    import yaml
    slug = slugify(name)
    project_dir = vault_dir / "项目" / slug
    meta_dir = project_dir / ".cortexia"

    for d in [meta_dir, project_dir / "对话记录", project_dir / "提取笔记",
              project_dir / "决策日志", project_dir / "文件输入"]:
        d.mkdir(parents=True, exist_ok=True)

    # Interactive initial profile
    print(f"\n创建项目: {name}")
    print("请记录初始画像：")
    energy = input("  精力状态 (高/中/低) [高]: ").strip() or "高"
    mood = input("  情绪状态 (兴奋/专注/焦虑/平静) [兴奋]: ").strip() or "兴奋"
    conf = input("  初始自信度 (0.0~1.0) [0.7]: ").strip() or "0.7"
    pressure = input("  压力水平 (高/中/低) [中]: ").strip() or "中"
    support = input("  团队支持 (有/无) [有]: ").strip() or "有"

    # Detect related projects
    related = []
    projects_dir = vault_dir / "项目"
    if projects_dir.exists():
        for p in projects_dir.iterdir():
            if p.is_dir() and p.name != slug:
                pm = p / ".cortexia" / "project.yml"
                if pm.exists():
                    related.append(p.name)

    if related:
        print(f"\n检测到已有项目: {', '.join(related)}")

    project = {
        "project_id": f"{slug}-{date.today().strftime('%Y')}",
        "name": name,
        "status": "进行",
        "created_at": date.today().isoformat(),
        "completed_at": None,
        "paused_at": None,
        "initial_profile": {
            "energy": energy, "mood": mood,
            "confidence": float(conf),
            "pressure_level": pressure,
            "team_support": support,
        },
        "current_profile": {
            "energy": energy, "mood": mood,
            "confidence": float(conf),
            "pressure_level": pressure,
            "team_support": support,
        },
        "stats": {
            "total_sessions": 0, "total_messages": 0,
            "decision_points": 0, "extracted_notes": 0,
            "activated_experiences": 0, "new_patterns": 0,
        },
        "related_projects": related,
        "internalization": {
            "status": "未开始",
            "promoted_to_quasi": 0,
            "promoted_to_knowledge": 0,
            "personal_methodology": None,
        },
    }

    with open(meta_dir / "project.yml", "w", encoding="utf-8") as f:
        yaml.dump(project, f, allow_unicode=True, default_flow_style=False)

    print(f"\n项目已创建: {project_dir}")
    print("目录结构:")
    print(f"  {project_dir.name}/")
    print(f"    ├── .cortexia/")
    print(f"    ├── 对话记录/")
    print(f"    ├── 提取笔记/")
    print(f"    ├── 决策日志/")
    print(f"    └── 文件输入/")
    return project_dir


def _load_project(project_dir: Path) -> dict:
    """Load project.yml from a project directory."""
    import yaml
    pm = project_dir / ".cortexia" / "project.yml"
    if not pm.exists():
        print(f"项目文件不存在: {pm}")
        return {}
    with open(pm, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _save_project(project_dir: Path, project: dict) -> None:
    """Save project.yml."""
    import yaml
    pm = project_dir / ".cortexia" / "project.yml"
    with open(pm, "w", encoding="utf-8") as f:
        yaml.dump(project, f, allow_unicode=True, default_flow_style=False)


def _update_project_stats(project_dir: Path, updates: dict) -> dict:
    """Update specific stats fields in project.yml."""
    project = _load_project(project_dir)
    if not project:
        return {}
    stats = project.setdefault("stats", {})
    for k, v in updates.items():
        stats[k] = stats.get(k, 0) + v
    _save_project(project_dir, project)
    return project


def _detect_signals(text: str) -> list[dict]:
    """Detect real-time signals in conversation text.

    Returns list of dicts: {type, keyword, confidence}
    """
    signals = []
    patterns = [
        ("决策点", ["考虑", "选型", "决定", "选择", "对比", "比较", "权衡", "方案"]),
        ("经验激活", ["上次", "之前", "踩过坑", "以前", "曾经", "老办法", "原来"]),
        ("情绪标记", ["担心", "焦虑", "兴奋", "累", "疲惫", "烦躁", "开心", "沮丧", "迷茫"]),
        ("直觉预警", ["感觉不对", "不确定", "直觉", "不太对", "说不清"]),
        ("突破时刻", ["终于", "搞定了", "成功了", "解决了", "找到了"]),
        ("失败挫败", ["失败了", "搞不定", "不行", "卡住", "没辙", "放弃了"]),
    ]

    text_lower = text.lower()
    for signal_type, keywords in patterns:
        for kw in keywords:
            if kw in text_lower:
                signals.append({
                    "type": signal_type,
                    "keyword": kw,
                    "confidence": 0.8 if len(kw) >= 4 else 0.6,
                })
    return signals


def _generate_question_chain(signal_type: str) -> list[str]:
    """Generate questioning chain based on detected signal type."""
    chains = {
        "决策点": [
            "核心约束是什么？成本、时间、还是可维护性？",
            "你之前做过类似选型吗？感觉如何？",
            "如果选 A，你最大的顾虑是什么？如果选 B 呢？",
            "有没有办法 30 分钟内验证这个选择？",
        ],
        "经验激活": [
            "上次的具体情况是什么样的？",
            "当时的情境和这次有什么不同？",
            "当时的情绪状态如何？这会影响判断吗？",
            "如果重来，你会在哪一步改变做法？",
            "这次你打算怎么避免上次的问题？",
        ],
        "情绪标记": [
            "这个情绪的来源是什么？",
            "这个状态对你的判断有什么影响？",
        ],
        "直觉预警": [
            "这个直觉具体指向什么？",
            "有什么蛛丝马迹让你产生这种感觉？",
            "如果验证这个直觉，最快的方法是什么？",
        ],
        "突破时刻": [
            "关键转折点是什么？",
            "这个突破可以提炼成可复用的方法吗？",
        ],
        "失败挫败": [
            "具体在哪个环节失败？",
            "这次失败的上下文是什么？",
            "如果重新来一次，你会改变什么？",
        ],
    }
    return chains.get(signal_type, [])


# ---------------------------------------------------------------------------
# Project commands
# ---------------------------------------------------------------------------

def cmd_project_init(args, vault_dir: Path) -> None:
    """Create a new project container."""
    name = args.name
    _init_project(vault_dir, name)


def cmd_project_chat(args, vault_dir: Path) -> None:
    """Project-scoped conversation with real-time sensing."""
    cfg = get_config()
    tier = args.tier or "capable"

    slug = slugify(args.name)
    project_dir = vault_dir / "项目" / slug
    if not project_dir.exists():
        print(f"项目不存在: {project_dir}")
        print("请先运行: python cortexia-ai.py project init -n \"{args.name}\"")
        return

    project = _load_project(project_dir)
    if not project:
        return

    text = args.text or ""
    if not text:
        print(f"项目: {project['name']} (状态: {project['status']})")
        print("请输入文本 (Ctrl+Z 回车结束):")
        try:
            text = sys.stdin.read()
        except KeyboardInterrupt:
            return

    if not text or len(text.strip()) < 10:
        print("文本过短")
        return

    print(f"\n[{project['name']}] 实时分析中...")

    # Signal detection
    signals = _detect_signals(text)
    if signals:
        print(f"\n检测到信号:")
        for s in signals:
            print(f"  [{s['type']}] \"{s['keyword']}\"")

    # Update session stats
    stats_updates = {"total_messages": 1}

    # Decision point → auto adversarial fusion
    has_decision = any(s["type"] == "决策点" for s in signals)
    if has_decision:
        print(f"\n检测到决策点，自动启动对抗融合...")
        stats_updates["decision_points"] = 1
        # Run fuse --query style
        related = find_similar_notes(text, vault_dir, limit=3)
        related_text = "\n".join(f"- {n['title']}: {n['body'][:200]}" for n in related) or "(无)"

        exp_prompt = (
            f"你是一位经验丰富的实践者。分析以下问题，给出建议策略：\n{text}\n\n"
            f"相关经验：\n{related_text}\n\n"
            f"输出：建议策略 + 置信度评估"
        )
        skp_prompt = (
            f"你是一位严格质疑者。分析以下问题，找出风险：\n{text}\n\n"
            f"相关经验：\n{related_text}\n\n"
            f"输出：情境差异 + 风险点 + 备选方案"
        )

        print("  副脑A (经验派)...")
        exp_view = call_llm_with_failover(cfg, "你是经验丰富的实践者。", exp_prompt)
        print("  副脑B (质疑派)...")
        skp_view = call_llm_with_failover(cfg, "你是严格质疑者。", skp_prompt)
        print("  融合分析...")
        fusion = call_llm_with_failover(cfg, "你是决策融合专家。",
            f"融合以下两方观点，给出推荐方案：\n经验派：{exp_view}\n质疑派：{skp_view}\n问题：{text}")

        # Save decision log
        log_dir = project_dir / "决策日志"
        log_dir.mkdir(parents=True, exist_ok=True)
        date_str = date.today().strftime("%Y-%m-%d-%H%M%S")
        (log_dir / f"{date_str}_decision.md").write_text(
            f"# 决策点\n\n日期：{date.today().isoformat()}\n\n"
            f"## 上下文\n{text}\n\n## 经验派\n{exp_view}\n\n"
            f"## 质疑派\n{skp_view}\n\n## 融合结论\n{fusion}\n",
            encoding="utf-8"
        )

        print(f"\n【经验派】\n{exp_view}\n")
        print(f"【质疑派】\n{skp_view}\n")
        print(f"【融合结论】\n{fusion}\n")

    # Experience activation signal
    has_activation = any(s["type"] == "经验激活" for s in signals)
    if has_activation:
        similar = find_similar_notes(text, vault_dir, limit=3)
        if similar:
            print(f"检测到可能复用了已有经验：")
            for s in similar:
                print(f"  [[{s['title']}]] (匹配度: {s['score']})")
            ans = input("是否记录激活结果？[y/N]: ").strip().lower()
            if ans == "y":
                stats_updates["activated_experiences"] = 1

    # Emotional signal → update profile
    has_emotion = [s for s in signals if s["type"] == "情绪标记"]
    if has_emotion:
        emotion_kw = has_emotion[0]["keyword"]
        # Simple emotion-to-mood mapping
        mood_map = {
            "兴奋": "兴奋", "开心": "兴奋",
            "焦虑": "焦虑", "担心": "焦虑", "烦躁": "焦虑",
            "累": "疲惫", "疲惫": "疲惫", "沮丧": "沮丧", "迷茫": "迷茫",
        }
        for kw, mood in mood_map.items():
            if kw in emotion_kw:
                project["current_profile"]["mood"] = mood
                _save_project(project_dir, project)
                print(f"\n画像更新: mood → {mood}")
                break

    # Full extraction
    user_prompt = _EXTRACTION_USER_PROMPT.format(extracted_text=text)
    result = call_llm_with_failover(cfg, _EXTRACTION_SYSTEM_PROMPT, user_prompt)
    result = result.strip()

    if result and result != "NO_EXPERIENCE_FOUND":
        blocks = parse_multi_type_result(result)
        if blocks:
            for nt, fm, body in blocks:
                title = fm.get("title", "") or "untitled"
                slug = slugify(title)
                # Write to project's 提取笔记/
                note_dir = project_dir / "提取笔记"
                note_dir.mkdir(parents=True, exist_ok=True)
                date_str = date.today().strftime("%Y-%m-%d")
                filename = f"{date_str}_{slug}.md"
                note_path = note_dir / filename
                note_path = unique_filepath(note_path)

                fm_lines = ["---"]
                for k, v in fm.items():
                    if isinstance(v, list):
                        fm_lines.append(f"{k}: [{', '.join(str(x) for x in v)}]")
                    elif isinstance(v, (int, float)):
                        fm_lines.append(f"{k}: {v}")
                    elif isinstance(v, bool):
                        fm_lines.append(f"{k}: {'true' if v else 'false'}")
                    else:
                        fm_lines.append(f'{k}: "{v}"' if " " in str(v) else f"{k}: {v}")
                fm_lines.append("---")

                # Also link to global vault
                vault_note = write_typed_note(nt, fm, body, slug, vault_dir)

                note_path.write_text("\n".join(fm_lines) + "\n\n" + body, encoding="utf-8")
                print(f"  [{nt}] {note_path}")
                print(f"  [{nt}] {vault_note} (已同步到全局)")
            stats_updates["extracted_notes"] = len(blocks)

    # Save conversation log
    conv_dir = project_dir / "对话记录"
    conv_dir.mkdir(parents=True, exist_ok=True)
    date_str = date.today().strftime("%Y-%m-%d")
    conv_file = conv_dir / f"{date_str}.md"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    conv_entry = f"\n### {timestamp}\n\n{text}\n"
    conv_file.write_text(conv_entry, encoding="utf-8") if not conv_file.exists() else \
        conv_file.write_text(conv_file.read_text(encoding="utf-8") + conv_entry, encoding="utf-8")

    # Questioning chains
    asked_types = set()
    for s in signals:
        if s["type"] not in asked_types:
            questions = _generate_question_chain(s["type"])
            if questions:
                print(f"\n【{s['type']}追问】")
                for i, q in enumerate(questions[:3], 1):
                    print(f"  [{i}] {q}")
                asked_types.add(s["type"])

    stats_updates["total_sessions"] = 0  # sessions counted by distinct days
    _update_project_stats(project_dir, stats_updates)


def cmd_project_status(args, vault_dir: Path) -> None:
    """Show project status and stats."""
    slug = slugify(args.name)
    project_dir = vault_dir / "项目" / slug
    if not project_dir.exists():
        print(f"项目不存在: {project_dir}")
        return
    project = _load_project(project_dir)
    if not project:
        return

    print(f"\n{'=' * 50}")
    print(f"项目: {project['name']}")
    print(f"状态: {project['status']}")
    print(f"{'=' * 50}")
    print(f"创建: {project.get('created_at', '?')}")
    if project.get("paused_at"):
        print(f"暂停: {project['paused_at']}")
    if project.get("completed_at"):
        print(f"完成: {project['completed_at']}")

    print(f"\n当前画像:")
    cp = project.get("current_profile", {})
    print(f"  精力: {cp.get('energy', '?')}")
    print(f"  情绪: {cp.get('mood', '?')}")
    print(f"  自信度: {cp.get('confidence', '?')}")
    print(f"  压力: {cp.get('pressure_level', '?')}")

    stats = project.get("stats", {})
    print(f"\n统计:")
    for k, v in stats.items():
        print(f"  {k}: {v}")

    if project.get("related_projects"):
        print(f"\n关联项目: {', '.join(project['related_projects'])}")

    # Count conv days
    conv_dir = project_dir / "对话记录"
    conv_count = len(list(conv_dir.glob("*.md"))) if conv_dir.exists() else 0
    print(f"对话天数: {conv_count}")

    internal = project.get("internalization", {})
    if internal.get("status") != "未开始":
        print(f"\n能力内化: {internal['status']}")
        print(f"  已升级准知识: {internal.get('promoted_to_quasi', 0)}")
        print(f"  已升级知识: {internal.get('promoted_to_knowledge', 0)}")


def cmd_project_pause(args, vault_dir: Path) -> None:
    """Pause a project."""
    slug = slugify(args.name)
    project_dir = vault_dir / "项目" / slug
    if not project_dir.exists():
        print(f"项目不存在: {project_dir}")
        return
    project = _load_project(project_dir)
    if not project:
        return

    project["status"] = "暂停"
    project["paused_at"] = date.today().isoformat()
    _save_project(project_dir, project)

    print(f"\n项目已暂停: {project['name']}")
    print(f"暂停时间: {project['paused_at']}")
    print("记忆处于活跃状态，随时可以用 project resume 唤醒。")


def cmd_project_resume(args, vault_dir: Path) -> None:
    """Resume a paused project."""
    slug = slugify(args.name)
    project_dir = vault_dir / "项目" / slug
    if not project_dir.exists():
        print(f"项目不存在: {project_dir}")
        return
    project = _load_project(project_dir)
    if not project:
        return

    old_profile = project.get("current_profile", {}).copy()
    project["status"] = "进行"
    project["paused_at"] = None
    _save_project(project_dir, project)

    print(f"\n唤醒项目: {project['name']}")

    # Profile change detection
    new_profile = project.get("current_profile", {})
    for key in ["energy", "mood", "confidence"]:
        old_val = old_profile.get(key, "?")
        new_val = new_profile.get(key, "?")
        if old_val != new_val:
            print(f"  画像变化: {key} {old_val} → {new_val}")

    # Preload related experiences
    if project.get("related_projects"):
        print(f"\n关联项目经验已就绪: {', '.join(project['related_projects'])}")


def cmd_project_complete(args, vault_dir: Path) -> None:
    """Complete a project with capability internalization ritual."""
    cfg = get_config()
    tier = args.tier or "capable"

    slug = slugify(args.name)
    project_dir = vault_dir / "项目" / slug
    if not project_dir.exists():
        print(f"项目不存在: {project_dir}")
        return
    project = _load_project(project_dir)
    if not project:
        return

    print(f"\n{'=' * 50}")
    print(f"[OK] 完成项目: {project['name']}")
    print(f"启动能力内化仪式...")
    print(f"{'=' * 50}\n")

    # Gather all project notes
    note_dir = project_dir / "提取笔记"
    all_notes = []
    if note_dir.exists():
        all_notes = list(note_dir.glob("*.md"))

    # Decision logs
    dec_dir = project_dir / "决策日志"
    decisions = list(dec_dir.glob("*.md")) if dec_dir.exists() else []

    # Round 1: Experience promotion candidates
    print("【轮次 1/5】经验升级确认")
    print("-" * 40)
    if all_notes:
        notes_text = "\n".join(f"- {n.stem}: {n.read_text(encoding='utf-8')[:300]}" for n in all_notes[:5])
        prompt = (
            f"分析以下项目笔记，识别可升级为准知识的经验：\n{notes_text}\n\n"
            f"输出可升级的候选及理由。"
        )
        result = call_llm_with_failover(cfg, "你是知识提炼专家。", prompt)
        print(result)
        ans = input("\n是否升级这些经验？[y/N]: ").strip().lower()
        if ans == "y":
            project["internalization"]["promoted_to_quasi"] = len(all_notes)
    else:
        print("  无提取笔记。")

    # Round 2: Personal methodology naming
    print(f"\n【轮次 2/5】个人方法论命名")
    print("-" * 40)
    if all_notes:
        notes_text = "\n".join(f"- {n.stem}" for n in all_notes)
        prompt = (
            f"分析以下项目笔记标题，提取跨笔记重复模式：\n{notes_text}\n\n"
            f"输出：1. 发现的重复模式 2. 建议的方法论名称 3. 定义"
        )
        result = call_llm_with_failover(cfg, "你擅长发现模式。", prompt)
        print(result)
        method_name = input("\n请为这个方法论命名（留空跳过）: ").strip()
        if method_name:
            method_dir = vault_dir / "知识" / "方法论"
            method_dir.mkdir(parents=True, exist_ok=True)
            method_file = method_dir / f"{slugify(method_name)}.md"
            method_file.write_text(
                f"---\ntype: 方法论\nname: {method_name}\nsource_project: {project['name']}\ndate: {date.today().isoformat()}\n---\n\n"
                f"# {method_name}\n\n{result}\n\n"
                f"## 来源项目\n- [[{project['name']}]]\n",
                encoding="utf-8"
            )
            print(f"方法论已保存: {method_file}")
            project["internalization"]["personal_methodology"] = method_name

    # Round 3: Profile comparison
    print(f"\n【轮次 3/5】画像对比")
    print("-" * 40)
    ip = project.get("initial_profile", {})
    cp = project.get("current_profile", {})
    changed = []
    for key in ["energy", "mood", "confidence", "pressure_level"]:
        if ip.get(key) != cp.get(key):
            changed.append(f"  {key}: {ip.get(key, '?')} → {cp.get(key, '?')}")
    if changed:
        print("项目前后画像变化：")
        for c in changed:
            print(c)
        prompt = (
            f"项目前后画像变化：\n初始：{ip}\n当前：{cp}\n\n"
            f"请分析这些变化说明了什么？"
        )
        result = call_llm_with_failover(cfg, "你是个人发展分析师。", prompt)
        print(f"\n{result}")
    else:
        print("  画像无显著变化。")

    # Round 4: Cross-project discoveries
    print(f"\n【轮次 4/5】意外发现确认")
    print("-" * 40)
    related = project.get("related_projects", [])
    if related:
        prompt = (
            f"项目 {project['name']} 与以下项目关联：{', '.join(related)}\n"
            f"请分析这些项目之间可能存在的跨领域模式或意外链接。"
        )
        result = call_llm_with_failover(cfg, "你擅长跨领域联系。", prompt)
        print(result)
    else:
        print("  无关联项目。")

    # Round 5: Hypotheses
    print(f"\n【轮次 5/5】待验证假设")
    print("-" * 40)
    prompt = (
        f"基于项目 {project['name']} 的经验，生成 1-2 个待验证假设。\n"
        f"项目笔记：\n"
        + "\n".join(f"- {n.stem}" for n in all_notes[:5]) if all_notes else "无笔记"
    )
    result = call_llm_with_failover(cfg, "你擅长提出可验证假设。", prompt)
    print(result)
    ans = input("\n是否保存这些假设？[y/N]: ").strip().lower()
    if ans == "y":
        hyp_dir = vault_dir / "元笔记" / "假设验证"
        hyp_dir.mkdir(parents=True, exist_ok=True)
        hypo_file = hyp_dir / f"{date.today().isoformat()}_{slug}_hypotheses.md"
        hypo_file.write_text(
            f"---\ntype: 假设验证\nsource_project: {project['name']}\ndate: {date.today().isoformat()}\n---\n\n"
            f"# 项目假设: {project['name']}\n\n{result}\n",
            encoding="utf-8"
        )
        print(f"假设已保存: {hypo_file}")

    # Generate project review
    project["status"] = "完成"
    project["completed_at"] = date.today().isoformat()
    project["internalization"]["status"] = "已完成"
    _save_project(project_dir, project)

    review_file = project_dir / "项目复盘.md"
    conv_dir = project_dir / "对话记录"
    conv_count = len(list(conv_dir.glob("*.md"))) if conv_dir.exists() else 0
    review_content = (
        f"---\ntype: 项目复盘\nproject: {project['name']}\n"
        f"status: 完成\ncreated: {project['created_at']}\n"
        f"completed: {project['completed_at']}\n---\n\n"
        f"# 项目复盘: {project['name']}\n\n"
        f"## 基本信息\n- 创建: {project['created_at']}\n- 完成: {project['completed_at']}\n"
        f"- 对话天数: {conv_count}\n- 提取笔记: {len(all_notes)}\n"
        f"- 决策日志: {len(decisions)}\n\n"
        f"## 画像变化\n- 精力: {ip.get('energy', '?')} → {cp.get('energy', '?')}\n"
        f"- 情绪: {ip.get('mood', '?')} → {cp.get('mood', '?')}\n"
        f"- 自信度: {ip.get('confidence', '?')} → {cp.get('confidence', '?')}\n\n"
        f"## 能力内化\n- 方法论: {project['internalization'].get('personal_methodology', '无')}\n"
        f"- 准知识升级: {project['internalization'].get('promoted_to_quasi', 0)}\n\n"
        f"## 关联项目\n- {', '.join(project.get('related_projects', ['无']))}\n"
    )
    review_file.write_text(review_content, encoding="utf-8")
    print(f"\n{'=' * 50}")
    print(f"[OK] 能力内化完成！")
    print(f"项目复盘已保存: {review_file}")
    print(f"{'=' * 50}")


CLOUDS_DIR = CONFIG_DIR / "clouds"

# ---------------------------------------------------------------------------
# Prompt Cloud — 从 YAML 文件加载的云团式 prompt 系统
# 每个 prompt 有 ring（core/inner/outer）、trigger、links，像云团一样组织
# ---------------------------------------------------------------------------

def _load_prompt_clouds() -> dict:
    """从 云团/prompt-*.yaml 加载 prompt clouds，返回 id→dict 映射。"""
    import yaml as _y
    clouds = {}
    prompt_dir = CLOUDS_DIR
    if not prompt_dir.exists():
        return clouds
    for f in sorted(prompt_dir.glob("prompt-*.yaml")):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                pc = _y.safe_load(fh) or {}
            pid = pc.get("id", f.stem)
            clouds[pid] = {
                "id": pid,
                "name": pc.get("name", pid),
                "ring": pc.get("ring", "outer"),
                "trigger": pc.get("trigger", "never"),
                "keywords": pc.get("keywords", []),
                "session_key": pc.get("session_key", ""),
                "links": pc.get("links", []),
                "content": pc.get("content", ""),
            }
        except Exception as e:
            print(f"  [prompt] 加载失败: {f.name}: {e}")
    return clouds


PROMPT_CLOUDS = _load_prompt_clouds()


def select_prompts(session_state_dict: dict, user_text: str) -> list[str]:
    """基于 ring + trigger + links 选择 prompt。

    规则：
    - core ring: 始终加载
    - inner ring: session state 匹配时加载
    - outer ring: keyword 匹配 或 session state 匹配时加载
    - links: 选中一个 prompt 时，自动加载其 links 中的 prompt（去重）
    """
    selected = set()
    pending = set()

    # 第一轮：根据 trigger 选择
    for pid, pc in PROMPT_CLOUDS.items():
        trigger = pc.get("trigger", "never")
        ring = pc.get("ring", "outer")

        if trigger == "always" and ring == "core":
            selected.add(pid)
            for link in pc.get("links", []):
                pending.add(link)
            continue

        if trigger == "keyword":
            keywords = pc.get("keywords", [])
            if any(kw in user_text for kw in keywords):
                selected.add(pid)
                for link in pc.get("links", []):
                    pending.add(link)
                continue

        if trigger == "session":
            sk = pc.get("session_key", "")
            if sk and session_state_dict.get(sk):
                selected.add(pid)
                for link in pc.get("links", []):
                    pending.add(link)
                continue

    # 第二轮：处理 cross-links
    while pending:
        pid = pending.pop()
        if pid in selected or pid not in PROMPT_CLOUDS:
            continue
        selected.add(pid)
        for link in PROMPT_CLOUDS[pid].get("links", []):
            if link not in selected:
                pending.add(link)

    # 返回：core → inner → outer
    ring_order = {"core": 0, "inner": 1, "outer": 2}
    return sorted(selected, key=lambda pid: ring_order.get(
        PROMPT_CLOUDS.get(pid, {}).get("ring", "outer"), 9))


def build_prompt_from_clouds(selected_ids: list[str], dynamic_vars: dict = None) -> str:
    if dynamic_vars is None:
        dynamic_vars = {}
    parts = []
    for pid in selected_ids:
        pc = PROMPT_CLOUDS.get(pid)
        if not pc:
            continue
        content = pc.get("content", "")
        # 内容为空时从动态变量获取（行为规则、偏好、画像等）
        if not content:
            content = dynamic_vars.get(pid, "")
        if content:
            parts.append(content)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# 链图命令（取代旧云团）
# ---------------------------------------------------------------------------

def cmd_chain_stats(args, vault_dir):
    """显示链图统计信息。"""
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    s = cg.stats()
    print(f"  链首（关键词）: {s['heads_count']}")
    if s.get("hubs_count"):
        print(f"  记忆簇（hub）:  {s['hubs_count']}（{s['hub_edges']} 条成员边）")
    print(f"  链尾（项目）:   {s['tails_count']}"
          f"（笔记 {s['note_tails_count']} / 会话 {s['session_tails_count']}）")
    print(f"  H→T 边:        {s['edges_count']}")
    print(f"  引力边:         {s['gravity_edges']}")
    print(f"  相关度边:       {s['relevance_edges']}")
    print(f"  脉线数:         {s['pulse_lines']}")
    print(f"  均链首/链尾:    {s['avg_heads_per_tail']}")
    print(f"  均链尾/链首:    {s['avg_tails_per_head']}")

    print("\n─ 维度分布 ─")
    for dim, info in s["dimensions"].items():
        if info["heads"] == 0 and info["tails"] == 0:
            continue
        extra = f"，{info['explicit_only_heads']} 个 explicit_only" if info["explicit_only_heads"] else ""
        print(f"  {info['name']:<14} 链首 {info['heads']:3d}  链尾 {info['tails']:3d}  边 {info['edges']:3d}{extra}")

    # 显示 Top 链首/链尾
    print(f"\n─ Top 链首（最常用关键词）─")
    for item in cg.get_top_heads(10):
        print(f"  {item['tail_count']:3d} 链尾  ←  {item['keyword']}  [{item['dimension']}]")
    print(f"\n─ Top 链尾（最活跃项目）─")
    for item in cg.get_top_tails(10):
        print(f"  {item['head_count']:3d} 链首  →  {item['title']}")


def cmd_chain_show(args, vault_dir):
    """显示链尾详情。"""
    from cortexia_chain import ChainGraph, show_chain
    cg = ChainGraph()
    if args.tail_id not in cg.tails:
        print(f"  链尾不存在: {args.tail_id}")
        print(f"  可用链尾: {list(cg.tails.keys())[:10]}")
        return
    print(show_chain(cg, args.tail_id))


def cmd_chain_add(args, vault_dir):
    """手动添加一个链尾（项目）。"""
    from cortexia_chain import ChainGraph
    if not args.keywords:
        print("  需要至少一个关键词（--keywords）")
        return
    cg = ChainGraph()
    tid = cg.add_project(
        keywords=args.keywords,
        session_id=args.session or "cli",
        title=args.title or "CLI 添加",
        summary=args.summary or "",
        dimension=getattr(args, "dimension", None) or "knowledge",
        recall_policy=getattr(args, "recall_policy", None),
    )
    print(f"✅ 链尾已创建: {tid}")
    print(f"  链首: {', '.join(args.keywords)}")
    print(f"  维度: {getattr(args, 'dimension', None) or 'knowledge'}")


def cmd_chain_recall(args, vault_dir):
    """根据关键词召回相关链尾。"""
    from cortexia_chain import ChainGraph
    from cortexia_note_search import query_tokens, content_tokens
    if not args.keywords:
        print("  需要关键词")
        return
    cg = ChainGraph()
    # 关键词先分词：传整句（"体脂率怎么降"）时整串匹配不到任何链首
    tokens: list[str] = []
    content_kw: list[str] = []
    for kw in args.keywords:
        tokens.extend(query_tokens(kw))
        content_kw.extend(content_tokens(kw))
    results = cg.recall(
        tokens, top_k=args.top_k or 5,
        min_confidence=args.min_confidence or 0.6,
        dimensions=[args.dimension] if getattr(args, "dimension", None) else None,
        include_explicit_only=getattr(args, "include_explicit_only", False),
        content_keywords=content_kw or None,
        query_text=" ".join(args.keywords),
    )
    if results:
        print(f"  找到 {len(results)} 个相关链尾：\n")
        for r in results:
            matched = ", ".join(r["matched_keywords"][:4])
            print(f"  [{r['score']:.0%}] {r['tail'].title}")
            print(f"         {matched}")
            if r['tail'].summary:
                print(f"         {r['tail'].summary[:100]}")
            print()
    else:
        print("  无匹配结果")


def cmd_chain_rebuild(args, vault_dir):
    """重建所有引力/相关度缓存。"""
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    cg._recompute_all_gravity()
    cg._recompute_all_relevance()
    cg.save()
    s = cg.stats()
    print(f"✅ 缓存重建完成")
    print(f"  引力边: {s['gravity_edges']}  相关度边: {s['relevance_edges']}")


def cmd_chain_pulse(args, vault_dir):
    """手动添加脉线。"""
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    cg.add_pulse(args.tail_a, args.tail_b)
    print(f"✅ 脉线已加固: {args.tail_a} ↔ {args.tail_b}")


def cmd_chain_remove(args, vault_dir):
    """删除链尾及其关联边；可选清理空链首。"""
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    removed, missing = [], []
    for tid in args.tail_ids:
        if cg.remove_tail(tid):
            removed.append(tid)
        else:
            missing.append(tid)

    pruned_heads = 0
    if getattr(args, "prune_heads", False) and removed:
        # 只清会话产生的空链首：笔记链首（带 "领域:xx" 别名）可能暂时没有链尾，保留
        for hid in [h for h, tids in cg.head_to_tail.items() if not tids]:
            head = cg.heads.get(hid)
            if head is None or any(a.startswith("领域:") for a in head.aliases):
                continue
            del cg.head_to_tail[hid]
            cg.heads.pop(hid, None)
            pruned_heads += 1
        if pruned_heads:
            cg._rebuild_reverse_index()
            cg.mark_dirty("heads")
    # 删链尾后引力/相关度缓存可能残留旧边，统一重建一次
    if removed:
        cg._recompute_all_gravity()
        cg._recompute_all_relevance()
    cg.save()

    print(f"✅ 已删除链尾 {len(removed)} 个")
    for tid in removed:
        print(f"  - {tid}")
    if missing:
        print(f"  未找到: {', '.join(missing)}")
    if getattr(args, "prune_heads", False):
        print(f"  清理空链首: {pruned_heads} 个")


def cmd_chain_tails(args, vault_dir):
    """列出所有链尾。"""
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    if not cg.tails:
        print("  暂无链尾。运行 session 并对话后会自动生成。")
        return
    note_tails = [t for t in cg.tails.values() if t.is_note]
    session_tails = [t for t in cg.tails.values() if not t.is_note]
    print(f"  共 {len(cg.tails)} 个链尾"
          f"（笔记 {len(note_tails)} / 会话 {len(session_tails)}）：\n")
    # 默认只列会话链尾，笔记链尾用 --notes 查看
    if getattr(args, "notes", False):
        shown = sorted(note_tails, key=lambda t: t.created_at or "", reverse=True)
        if getattr(args, "limit", 0):
            shown = shown[:args.limit]
        for tail in shown:
            heads = cg.get_heads_for_tail(tail.id)
            kw = ", ".join(h.keyword for h in heads[:4])
            print(f"  {tail.title[:50]:50s}  ← {kw}")
        return
    for tid, tail in sorted(cg.tails.items(),
                            key=lambda x: x[1].created_at, reverse=True):
        if tail.is_note:
            continue
        heads = cg.get_heads_for_tail(tid)
        kw = ", ".join(h.keyword for h in heads[:4])
        extra = "..." if len(heads) > 4 else ""
        print(f"  {tid[:20]:20s}  {tail.title[:40]:40s}  ← {kw}{extra}")


def cmd_chain_import_notes(args, vault_dir):
    """知识笔记批量导入链图（Phase 3）。"""
    import subprocess
    cmd = [sys.executable, "-I", str(CODE_DIR / "cortexia_note_import.py"), "--vault", str(vault_dir)]
    if args.apply:
        cmd.append("--apply")
    if args.min_head_freq:
        cmd.extend(["--min-head-freq", str(args.min_head_freq)])
    if getattr(args, "rebuild_only", False):
        cmd.append("--rebuild-only")
    if getattr(args, "json", False):
        cmd.append("--json")
    subprocess.run(cmd, cwd=str(vault_dir))
# CLI entry point
# ---------------------------------------------------------------------------


def cmd_authorize(args, vault_dir: Path) -> None:
    """授权 LocalClaw 设备控制。"""
    try:
        from cortexia_localclaw.permission import PermissionManager
        pm = PermissionManager()
        pm.set_level("confirmed")
        print("  ✓ LocalClaw 已授权（当前级别: confirmed）")
        print("  使用 /permission autonomous 切换到无弹窗模式")
        print("  使用 /permission readonly 切换到只读模式")
    except ImportError as e:
        print(f"  ✗ 授权失败: {e}")
        print("  请确保已安装依赖: pip install pyautogui pillow opencv-python")


def cmd_workspace(args, vault_dir: Path) -> None:
    """查看或设置 AI 工具的工作区根目录。"""
    from cortexia_workspace import CONFIG_FILE, DEFAULT_WORKSPACE, Workspace

    action = getattr(args, "workspace_command", None) or "show"

    if action == "show":
        ws = Workspace()
        print(f"  工作区根目录: {ws.root}")
        if ws.is_project_root:
            print("  模式: 项目根（可改 Cortexia 自身代码，敏感路径受保护）")
        elif ws.root == DEFAULT_WORKSPACE.resolve():
            print("  模式: 默认 workspace/（只能改工作区内的文件）")
        else:
            print("  模式: 自定义目录")
        print(f"  配置文件: {CONFIG_FILE}")
        return

    if action == "set":
        target = args.path
        if target in ("default", "reset"):
            cfg = {}
            if CONFIG_FILE.exists():
                try:
                    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                except Exception:
                    cfg = {}
            cfg.pop("workspace_root", None)
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"  ✓ 已恢复默认工作区: {DEFAULT_WORKSPACE}")
            return

        path = Path(target).expanduser()
        if not path.is_absolute():
            path = (vault_dir / path).resolve()
        if not path.exists():
            print(f"  ✗ 目录不存在: {path}")
            return
        if not path.is_dir():
            print(f"  ✗ 不是目录: {path}")
            return

        cfg = {}
        if CONFIG_FILE.exists():
            try:
                cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
        cfg["workspace_root"] = str(path)
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ws = Workspace()
        print(f"  ✓ 工作区已设置为: {ws.root}")
        if ws.is_project_root:
            print("  注意: 这是项目根，.git/.env/config.json/node_modules 等路径禁止写入")


def cmd_permission(args, vault_dir: Path) -> None:
    """设置 LocalClaw 权限级别。"""
    try:
        from cortexia_localclaw.permission import PermissionManager
        pm = PermissionManager()
        if args.level:
            pm.set_level(args.level)
            print(f"  ✓ 权限级别已设置为: {args.level}")
        else:
            print(f"  当前权限级别: {pm.level.value}")
            print("  可用级别: readonly / confirmed / autonomous")
    except ImportError as e:
        print(f"  ✗ 权限管理不可用: {e}")


def cmd_claw_status(args, vault_dir: Path) -> None:
    """查看 LocalClaw 状态。"""
    try:
        from cortexia_localclaw.permission import PermissionManager
        from cortexia_localclaw.executor import ClawLogger
        pm = PermissionManager()
        print(f"  LocalClaw 状态:")
        print(f"    权限级别: {pm.level.value}")
        logger = ClawLogger(vault_dir)
        logs = logger.get_recent_logs(5)
        print(f"    日志目录: .cortexia/logs/claw/")
        print(f"    最近操作: {len(logs)} 条")
        if logs:
            print(f"    最新: {logs[-1].get('time','')[:19]} — {'✓' if logs[-1].get('success') else '✗'} {logs[-1].get('step_id','')}")
    except ImportError as e:
        print(f"  LocalClaw 未安装: {e}")
        print("  运行 pip install pyautogui pillow opencv-python 后可用")


def cmd_claw_log(args, vault_dir: Path) -> None:
    """查看 LocalClaw 最近操作日志。"""
    try:
        from cortexia_localclaw.executor import ClawLogger
        logger = ClawLogger(vault_dir)
        logs = logger.get_recent_logs(args.limit)
        if not logs:
            print("  (暂无操作日志)")
            return
        print(f"  最近 {len(logs)} 条操作:")
        for log in logs:
            icon = "✓" if log.get("success") else "✗"
            print(f"  {icon} {log.get('time','')[:19]} | {log.get('step_id','')} | {log.get('error','')[:50] or 'OK'}")
    except ImportError as e:
        print(f"  日志不可用: {e}")


def cmd_auto(args, vault_dir: Path) -> None:
    """Run autonomous agent with file-editing capabilities.

    If a task argument is given → one-shot mode.
    If no task argument → enter interactive REPL (natural language conversation).
    """
    from cortexia_agent import run_agent_task, run_interactive_session

    auto_yes = args.yes

    # No task → interactive session REPL
    if not args.task:
        run_interactive_session(vault_dir, auto_yes=auto_yes)
        return

    # One-shot task
    task = args.task.strip()
    print(f"\n{'='*55}")
    print(f"  Cortexia 自主代理模式")
    print(f"{'='*55}")
    print(f"  任务: {task[:150]}{'...' if len(task) > 150 else ''}")
    if auto_yes:
        print(f"  模式: 自动确认")
    else:
        print(f"  模式: 交互确认")
    print(f"{'='*55}\n")

    result = run_agent_task(task, vault_dir, auto_yes=auto_yes)

    print(f"\n{'='*55}")
    print(f"  执行结果")
    print(f"{'='*55}\n")
    print(result)


# ---------------------------------------------------------------------------
# Knowledge graph commands (基于 cortexia_knowledge_graph.py)
# ---------------------------------------------------------------------------

def _get_kg(vault_dir):
    from cortexia_knowledge_graph import KnowledgeGraph
    return KnowledgeGraph(vault_dir)

def cmd_graph_add_edge(args, vault_dir):
    kg = _get_kg(vault_dir)
    attrs = {"confidence": args.confidence}
    result = kg.add_edge(args.from_id, args.to_id, args.type, attrs)
    if "error" in result:
        print(f"  失败: {result['error']}")
    else:
        print(f"  [添加边] {args.from_id} --[{args.type}]--> {args.to_id}")
        print(f"  已完成")
        try:
            Changelog(vault_dir).append("graph", f"添加边: {args.from_id} --[{args.type}]--> {args.to_id}")
        except Exception:
            pass

def cmd_graph_neighbors(args, vault_dir):
    kg = _get_kg(vault_dir)
    r = kg.neighbors(args.node_id, depth=args.depth, direction=args.direction)
    print(f"\n  [{r['node']}] 邻居: {r['total_neighbors']} (深度 {r['depth']})")
    for n in r["neighbors"]:
        print(f"    {n.get('title','?')} ({n.get('type','?')}) [{n.get('id','?')}]")
    if r["edges"]:
        print()
        for e in r["edges"]:
            f = kg._title(e["from"]); t = kg._title(e["to"])
            rv = " (逆)" if e.get("_reverse") else ""
            print(f"    {f} --[{e['type']}]--> {t}{rv}")

def cmd_graph_path(args, vault_dir):
    kg = _get_kg(vault_dir)
    paths = kg.find_path(args.from_id, args.to_id, max_depth=args.max_depth)
    print(f"\n  路径数: {len(paths)}")
    for i, path in enumerate(paths, 1):
        print(f"  --- Path {i} ---")
        for e in path:
            print(f"    {kg._title(e['from'])} --[{e['type']}]--> {kg._title(e['to'])}")

def cmd_graph_context(args, vault_dir):
    kg = _get_kg(vault_dir)
    ctx = kg.compile_context(args.entity_id, max_chars=args.max_chars)
    print(f"\n  上下文 [{args.entity_id}]:")
    print(ctx)

def cmd_graph_stats(args, vault_dir):
    kg = _get_kg(vault_dir)
    s = kg.stats()
    print(f"  实体: {s['entities']['total']}")
    for t, c in sorted(s['entities']['by_type'].items()):
        print(f"    {t}: {c}")
    print(f"  边: {s['edges']['total']}")
    for t, c in sorted(s['edges']['by_type'].items()):
        print(f"    {t}: {c}")

def cmd_graph_entities(args, vault_dir):
    kg = _get_kg(vault_dir)
    ents = kg.list_entities(args.type)
    print(f"  实体: {len(ents)}")
    for e in ents:
        print(f"    [{e['type']}] {e['title']} ({e['id']})")

def cmd_graph_export(args, vault_dir):
    kg = _get_kg(vault_dir)
    out = vault_dir / "图谱" / "graph.graphml"
    out.write_text(kg.export_graphml(), encoding="utf-8")
    print(f"  导出到 {out}")


# ---------------------------------------------------------------------------
# Academic search commands (移植自 AutoSci: PKU DAIR Lab)
# ---------------------------------------------------------------------------

def cmd_academic_search(args, vault_dir: Path) -> None:
    """搜索学术论文（arXiv + Semantic Scholar）。"""
    try:
        from cortexia_academic import search_papers
    except ImportError:
        print("错误: 需要安装 cortexia_academic 模块。")
        return

    print(f"\n  [搜索] 关键词: {args.query}")
    print(f"  [来源] {args.source}")
    result = search_papers(args.query, sources={"all": ["arxiv", "s2"], "arxiv": ["arxiv"], "s2": ["s2"]}.get(args.source, ["arxiv", "s2"]), limit=args.limit)

    papers = result.get("papers", [])
    if not papers:
        print(f"\n未找到匹配的论文。")
        return

    print(f"\n  [结果] 共 {result.get('total', 0)} 篇论文\n")
    for i, p in enumerate(papers, 1):
        title = p.get("title", "?")
        authors = p.get("authors", [])
        author_str = ", ".join(authors[:3])
        if len(authors) > 3:
            author_str += " et al."
        year = p.get("year", "?")
        source = p.get("_source", "?")
        print(f"  {i}. {title}")
        print(f"     {author_str} ({year}) [{source}]")
        if p.get("arxiv_id"):
            print(f"     https://arxiv.org/abs/{p['arxiv_id']}")
        if p.get("citations") is not None:
            print(f"     引用: {p['citations']}")
        abstract = p.get("abstract", "")
        if abstract:
            print(f"     {abstract[:150]}...")
        print()


def cmd_academic_fetch(args, vault_dir: Path) -> None:
    """获取论文详细信息（引用 + 参考文献）。"""
    try:
        from cortexia_academic import fetch_paper
    except ImportError:
        print("错误: 需要安装 cortexia_academic 模块。")
        return

    print(f"\n  [获取论文] arXiv ID: {args.arxiv_id}")
    result = fetch_paper(args.arxiv_id)

    details = result.get("details", {})
    if details:
        print(f"\n  ┌─ 论文信息")
        print(f"  │ 标题: {details.get('title', '?')}")
        print(f"  │ 作者: {details.get('authors', [])}")
        print(f"  │ 年份: {details.get('year', '?')}")
        print(f"  │ 会议: {details.get('venue', '?')}")
        print(f"  │ 引用: {details.get('citation_count', 0)}")
        tldr = details.get("tldr", "")
        if tldr:
            print(f"  │ TLDR: {tldr}")
        print(f"  │ URL: {details.get('arxiv_url', '?')}")
        abstract = details.get("abstract", "")
        if abstract:
            print(f"  │\n  │ 摘要:")
            for line in abstract.split("\n")[:10]:
                print(f"  │   {line.strip()}")
        print()

    citations = result.get("citations", [])
    if citations and not isinstance(citations[0], dict) or (isinstance(citations[0], dict) and "error" not in citations[0]):
        print(f"  ┌─ 引用该论文 ({len(citations)} 篇)")
        for i, c in enumerate(citations[:10], 1):
            title = c.get("title", "?")
            if c.get("_is_influential"):
                title += " [重要引用]"
            print(f"  │ {i}. {title}")
        if len(citations) > 10:
            print(f"  │ ... 还有 {len(citations) - 10} 篇")
        print()

    references = result.get("references", [])
    if references and not isinstance(references[0], dict) or (isinstance(references[0], dict) and "error" not in references[0]):
        print(f"  ┌─ 参考文献 ({len(references)} 篇)")
        for i, r in enumerate(references[:10], 1):
            print(f"  │ {i}. {r.get('title', '?')}")
        if len(references) > 10:
            print(f"  │ ... 还有 {len(references) - 10} 篇")
        print()

    if result.get("details_error"):
        print(f"  [警告] 详情获取失败: {result['details_error']}")


def cmd_academic_daily(args, vault_dir: Path) -> None:
    """获取每日 arXiv 论文。"""
    try:
        from cortexia_academic import search_arxiv
    except ImportError:
        print("错误: 需要安装 cortexia_academic 模块。")
        return

    print(f"\n  [每日 arXiv] 最近 {args.hours} 小时, 分类: {args.categories or '默认'}")
    papers = search_arxiv(hours=args.hours, categories=args.categories, max_results=args.limit)

    if not papers:
        print("\n未获取到论文。")
        return

    print(f"\n  [结果] {len(papers)} 篇新论文\n")
    for i, p in enumerate(papers, 1):
        title = p.get("title", "?")
        authors = ", ".join(p.get("authors", [])[:3])
        arxiv_id = p.get("arxiv_id", "")
        cat = p.get("category", "")
        print(f"  {i}. [{cat}] {title}")
        print(f"     {authors}")
        print(f"     https://arxiv.org/abs/{arxiv_id}")
        print()


    # ---- CLI handlers for ingest and novelty ----


def cmd_ingest_paper(args, vault_dir):
    """CLI handler for 'ingest-paper' subcommand."""
    from cortexia_ingest import ingest_paper

    result = ingest_paper(
        args.source,
        vault_dir=Path(args.vault) if args.vault else vault_dir,
        download_pdf=not args.no_pdf,
        extract_text=not args.no_extract,
    )

    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("success"):
        print(f"\n✓ 论文笔记已创建: {result.get('path', '')}")
        if result.get("graph"):
            print(f"  图谱实体: papers/{result.get('slug', '')}")
    else:
        print(f"\n✗ 失败: {result.get('error', '未知错误')}")


def cmd_novelty(args, vault_dir):
    """CLI handler for 'novelty' subcommand."""
    from cortexia_novelty import check_novelty

    result = check_novelty(args.idea, args.domain, Path(args.vault) if args.vault else vault_dir)

    print(f"\n{'='*60}")
    print(f"  新颖性检测: {args.idea}")
    print(f"{'='*60}")
    print(f"\n  评分: {result['novelty_score']}/10 — {result['verdict']}")
    print(f"\n  [检索结果]")
    d = result.get("details", {})
    print(f"    学术论文: {d.get('academic_found', 0)} 篇相关")
    print(f"    知识库:   {d.get('kb_found', 0)} 条相关")
    print(f"    网络:     {d.get('web_found', 0)} 条相关")

    if result.get("overlaps"):
        print(f"\n  [重叠分析]")
        for o in result["overlaps"]:
            print(f"    • {o}")

    if result.get("existing_work"):
        print(f"\n  [相关已有工作]")
        for w in result["existing_work"][:5]:
            print(f"    • {w['title']} ({w['source']})")

    if result.get("suggestions"):
        print(f"\n  [改进建议]")
        for s in result["suggestions"]:
            print(f"    • {s}")

    if result.get("llm_assessment"):
        print(f"\n  [LLM 评估摘要]")
        lines = result["llm_assessment"].split("\n")[:8]
        for l in lines:
            if l.strip():
                print(f"    {l.strip()}")

    # Changelog
    try:
        Cl = Changelog(vault_dir)
        desc = f"新颖性检测: {args.idea[:60]}" + ("…" if len(args.idea) > 60 else "")
        Cl.append("novelty", desc)
    except Exception:
        pass


def cmd_health_check(args, vault_dir: Path) -> None:
    """知识库体检入口：传递 LLM 函数给 health-check 引擎。"""
    cfg = get_config()
    tier = getattr(args, "tier", None) or "capable"

    def _llm_wrapper(system_prompt: str, user_prompt: str) -> str:
        return call_llm_with_failover(cfg, system_prompt, user_prompt)

    _cmd_health_check_impl(args, vault_dir, llm_func=_llm_wrapper)


def cmd_llm_drift(args, vault_dir: Path) -> None:
    """供应商漂移巡检入口：status / probe / verify（设置页和命令行走这里）。"""
    import json as _json

    import cortexia_llm_drift as _drift

    action = getattr(args, "llm_drift_command", None) or "status"
    if action == "status":
        st = _drift.status(vault_dir)
        if getattr(args, "json", False):
            print(_json.dumps(st, ensure_ascii=False))
        else:
            print(_drift.format_status(st))
        return
    if action == "probe":
        if getattr(args, "all", False):
            res = _drift.run(root=vault_dir, dry_run=False)
        else:
            res = _drift.check_provider(args.name, root=vault_dir)
        print(_json.dumps(res, ensure_ascii=False))
        return
    if action == "verify":
        res = _drift.verify_provider(
            args.name,
            root=vault_dir,
            model=getattr(args, "model", "") or "",
            enroll=getattr(args, "enroll", "") or "",
        )
        print(_json.dumps(res, ensure_ascii=False))
        return
    print(f"未知 llm-drift 子命令: {action}")
    sys.exit(2)



def cmd_plugin(args, vault_dir: Path) -> None:
    """插件管理：列出、校验、启用/禁用。"""
    from cortexia_plugins import (
        check_plugins,
        discover_plugins,
        plugin_tools,
        set_plugin_enabled,
    )

    action = getattr(args, "plugin_command", None) or "list"

    if action == "check":
        problems = check_plugins()
        if not problems:
            print("插件校验通过。")
            return
        for problem in problems:
            print(f"  ✗ {problem}")
        sys.exit(1)

    if action in ("enable", "disable"):
        name = args.name
        try:
            path = set_plugin_enabled(name, action == "enable")
        except Exception as exc:
            print(f"操作失败: {exc}")
            sys.exit(1)
        print(f"已{'启用' if action == 'enable' else '禁用'} {name}（{path}）")
        return

    plugins = discover_plugins()
    if getattr(args, "json", False):
        owners = {
            tool_name: plugin.name
            for tool_name, (plugin, _t) in plugin_tools(plugins).items()
        }
        payload = []
        for name in sorted(plugins):
            plugin = plugins[name]
            payload.append({
                "name": name,
                "version": plugin.version,
                "description": plugin.description,
                "path": str(plugin.path),
                "enabled": plugin.enabled,
                "error": plugin.error,
                "tools": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "risk": tool.risk,
                        "active": owners.get(tool.name) == name,
                    }
                    for tool in plugin.tools
                ],
            })
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not plugins:
        print("没有已安装的插件。插件放在 plugins/<name>/plugin.json。")
        return
    owners = {tool_name: plugin.name for tool_name, (plugin, _t) in plugin_tools(plugins).items()}
    for name in sorted(plugins):
        plugin = plugins[name]
        if plugin.error:
            print(f"✗ {name}  [清单错误]")
            print(f"    {plugin.error}")
            continue
        state = "启用" if plugin.enabled else "禁用"
        version = f" v{plugin.version}" if plugin.version else ""
        print(f"{'●' if plugin.enabled else '○'} {name}{version}  [{state}]  {plugin.description}")
        print(f"    {plugin.path}")
        for tool in plugin.tools:
            active = " " if owners.get(tool.name) == name else "!"
            print(f"    {active} {tool.name:<20} risk={tool.risk:<9} {tool.description[:60]}")


def cmd_skill_check(args, vault_dir: Path) -> None:
    """技能静态校验入口。"""
    from cortexia_skill_check import run_check
    from cortexia_skills import SKILL_ROOTS

    sys.exit(run_check(
        strict=getattr(args, "strict", False),
        code_dir=CODE_DIR,
        skill_roots=SKILL_ROOTS,
    ))


def cmd_external_agent(args, vault_dir: Path) -> None:
    """外部 agent 平台设置（供设置页读写配置和测试连接）。"""
    import cortexia_external_agent as ext
    import cortexia_external_agent_spec as ext_spec

    action = getattr(args, "external_command", None) or "show"

    def _load_json(raw, label: str):
        try:
            return json.loads(raw or "{}")
        except json.JSONDecodeError as exc:
            print(json.dumps({"ok": False, "error": f"{label}不是合法 JSON: {exc}"},
                             ensure_ascii=False))
            sys.exit(2)

    try:
        if action == "show":
            payload = ext.get_settings(vault_dir)
        elif action == "save":
            patch = _load_json(args.json, "参数")
            payload = {"ok": True, **ext.save_settings(patch, vault_dir)}
        elif action == "test":
            patch = _load_json(args.json, "参数") if getattr(args, "json", None) else None
            payload = ext.test_connection(patch, vault_dir)
        elif action == "spec":
            payload = ext_spec.spec_view()
        elif action == "list":
            payload = {"agents": ext_spec.normalize_config(
                ext._read_config_file(vault_dir))["agents"]}
        elif action == "agent-add":
            agent = _load_json(args.json, "agent")
            payload = ext.add_agent(agent, vault_dir)
        elif action == "agent-update":
            agent = _load_json(args.json, "agent")
            payload = ext.update_agent(str(args.id or agent.get("id") or ""), agent, vault_dir)
        elif action == "agent-remove":
            payload = ext.remove_agent(args.id, vault_dir)
        elif action == "runs":
            session = str(getattr(args, "session", "") or "").strip() or None
            if getattr(args, "active", False):
                runs = ext.active_runs(session, root=vault_dir)
            else:
                data = ext.status(None, root=vault_dir)
                runs = data.get("runs", []) if isinstance(data, dict) else []
                if session:
                    runs = [r for r in runs if r.get("origin_session_id") == session]
            payload = {"ok": True, "runs": runs}
        elif action == "cancel":
            run_id = str(getattr(args, "run_id", "") or "").strip()
            payload = ext.cancel(run_id, root=vault_dir)
        else:
            payload = {"ok": False, "error": f"未知子命令: {action}"}
            print(json.dumps(payload, ensure_ascii=False))
            sys.exit(2)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(payload, ensure_ascii=False))


def cmd_fix_links(args, vault_dir: Path) -> None:
    """断链自动修复入口。"""
    _cmd_fix_links_impl(vault_dir, dry_run=args.dry_run)


def cmd_embedding(args, vault_dir: Path) -> None:
    """链尾向量索引：构建、查看、试检索。"""
    import json as _json

    import cortexia_embeddings as emb
    from cortexia_chain import ChainGraph

    tails = list(ChainGraph().tails.values())
    command = getattr(args, "embed_command", "status") or "status"
    if command == "build":
        stats = emb.build_index(tails, force=bool(getattr(args, "force", False)))
        print(_json.dumps(stats, ensure_ascii=False))
        return
    if command == "query":
        picked = emb.retrieve_tails(args.text, tails,
                                    top_k=int(getattr(args, "top_k", 8) or 8))
        if not picked:
            print("索引不可用或尚未建立，先跑：python cortexia-ai.py embedding build")
            return
        for index, tail in enumerate(picked, 1):
            print(f"{index:>2}. {tail.title} :: {(tail.summary or '')[:70]}")
        return
    print(_json.dumps(emb.index_status(tails), ensure_ascii=False, indent=2))


def cmd_spark(args, vault_dir: Path) -> None:
    """火花：跑一轮 / 列表 / 收藏（火花专区）。供桌面 BFF 与 CLI 共用。"""
    import json as _json

    import cortexia_spark as spark
    import cortexia_outbox as outbox

    root = vault_dir
    sub = getattr(args, "spark_command", None) or "list"

    if sub == "run":
        res = spark.run_round(root=root, direction_key=getattr(args, "direction", "") or "",
                              rounds=getattr(args, "rounds", 0) or None,
                              aim=getattr(args, "aim", "") or "",
                              spin=(not getattr(args, "direction", "")))
        print(_json.dumps(res.get("idea") or {}, ensure_ascii=False, indent=2))
        return

    if sub == "pending":
        saved_ids = {str(it.get("idea_id")) for it in spark.list_saved(root=root, limit=500)}
        items = []
        for it in outbox.list_items(root=root, include_shadow=False):
            if it.get("kind") != "spark":
                continue
            if "desktop" not in (it.get("channels") or []):
                continue
            item_id = it.get("id", "")
            if (outbox.ack_dir(root) / f"{item_id}.desktop").exists():
                continue
            idea_id = str((it.get("data") or {}).get("idea_id")
                          or it.get("dedupe_key", "").split(":", 1)[-1])
            items.append({
                "item_id": item_id, "idea_id": idea_id,
                "title": it.get("title", ""), "body": it.get("body", ""),
                "plain": it.get("plain", ""), "created_at": it.get("created_at", ""),
                "saved": idea_id in saved_ids,
            })
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        print(_json.dumps({"pending": items}, ensure_ascii=False, indent=2))
        return

    if sub == "saved":
        items = spark.list_saved(root=root, limit=int(getattr(args, "limit", 100) or 100))
        print(_json.dumps({"saved": items}, ensure_ascii=False, indent=2))
        return

    if sub == "save":
        res = spark.save_to_zone(getattr(args, "ref", None), root=root,
                                 note=getattr(args, "note", "") or "", origin="desktop")
        print(_json.dumps(res, ensure_ascii=False))
        return

    if sub == "unsave":
        res = spark.remove_from_zone(getattr(args, "ref", ""), root=root)
        print(_json.dumps(res, ensure_ascii=False))
        return

    if sub == "ack":
        ok = outbox.ack(getattr(args, "item_id", ""), "desktop", root=root)
        print(_json.dumps({"ok": bool(ok)}, ensure_ascii=False))
        return

    # 默认 list
    ideas = spark.list_ideas(root=root, limit=int(getattr(args, "limit", 20) or 20))
    print(_json.dumps({"ideas": ideas}, ensure_ascii=False, indent=2))


def cmd_llm_ops(args, vault_dir: Path) -> None:
    """LLM 操作登记与按操作选模型。"""
    import cortexia_llm_ops as ops

    sub = getattr(args, "llm_ops_command", None) or "list"

    if sub == "list":
        data = {
            "enabled": ops.enabled(),
            "operations": ops.list_operations(),
            "model_variables": ops.get_model_variables(),
        }
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return
        print(f"LLM 操作：{'已启用' if data['enabled'] else '已关闭'}")
        print()
        variables = data["model_variables"]
        if variables:
            print("模型变量：")
            for name, item in variables.items():
                target = item.get("backend") or "默认"
                if item.get("model"):
                    target += f" / {item['model']}"
                print(f"  {name} → {target}")
            print()
        current_group = ""
        for op in data["operations"]:
            if op["group"] != current_group:
                current_group = op["group"]
                print(f"[{current_group}]")
            target = op["backend"] or "默认"
            if op["model"]:
                target += f" / {op['model']}"
            if op.get("model_variable"):
                target = f"变量 {op['model_variable']}（→ {target}）"
            print(f"  {op['key']:<22} {op['label']:<12} → {target}")
            if op.get("fallback_backend") or op.get("fallback_model"):
                fb = op.get("fallback_backend") or "默认"
                if op.get("fallback_model"):
                    fb += f" / {op['fallback_model']}"
                print(f"      副模型 → {fb}")
            if op.get("backstop_backend") or op.get("backstop_model"):
                bs = op.get("backstop_backend") or "默认"
                if op.get("backstop_model"):
                    bs += f" / {op['backstop_model']}"
                print(f"      兜底模型 → {bs}")
        return

    if sub == "set":
        try:
            result = ops.set_operation(
                args.key, backend=args.backend or "",
                model=args.model or "",
                fallback_backend=getattr(args, "fallback_backend", "") or "",
                fallback_model=getattr(args, "fallback_model", "") or "",
                model_variable=getattr(args, "model_variable", "") or "",
                fallback_model_variable=getattr(args, "fallback_model_variable", "") or "",
                backstop_backend=getattr(args, "backstop_backend", "") or "",
                backstop_model=getattr(args, "backstop_model", "") or "",
                backstop_model_variable=getattr(args, "backstop_model_variable", "") or "",
            )
        except KeyError as e:
            print(f"错误：{e}")
            sys.exit(1)
        target = result["backend"] or "默认"
        if result["model"]:
            target += f" / {result['model']}"
        if result.get("model_variable"):
            target = f"变量 {result['model_variable']}（→ {target}）"
        print(f"{result['key']} → {target}")
        if result.get("fallback_backend") or result.get("fallback_model"):
            fb = result.get("fallback_backend") or "默认"
            if result.get("fallback_model"):
                fb += f" / {result['fallback_model']}"
            print(f"  副模型 → {fb}")
        if result.get("backstop_backend") or result.get("backstop_model"):
            bs = result.get("backstop_backend") or "默认"
            if result.get("backstop_model"):
                bs += f" / {result['backstop_model']}"
            print(f"  兜底模型 → {bs}")
        return

    if sub in ("enable", "disable"):
        cfg = ops._read_config_file()
        cfg["llm_operations_enabled"] = sub == "enable"
        ops._write_config_file(cfg)
        print(f"llm_operations_enabled = {cfg['llm_operations_enabled']}")
        return

    print("未知子命令，可用：list / set / enable / disable")
    sys.exit(1)


# ═══════════════════════════════════════════════════════════════════════════
# Claude Code 集成命令（cortexia-ai.py claude <subcommand>）
# ═══════════════════════════════════════════════════════════════════════════

def cmd_claude_init(args, vault_dir: Path) -> None:
    """初始化 Claude Code 会话追踪。"""
    session_name = args.name or ""
    project = args.project or ""
    from cortexia_session_extract import _ensure_dir, _now
    session_dir = vault_dir / "project" / "_sessions"
    _ensure_dir(session_dir)
    lock_file = session_dir / ".session_lock"
    from datetime import datetime
    import uuid
    sid = "cc_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    try:
        lock_file.write_text(sid, encoding="utf-8")
        log_file = session_dir / f"{sid}.log"
        if not log_file.exists():
            with open(log_file, "w", encoding="utf-8") as f:
                f.write(f"# 会话 {sid}\n")
                f.write(f"# 开始时间: {_now()}\n")
                f.write(f"# 来源: Claude Code\n")
                f.write(f"# 名称: {session_name}\n" if session_name else "")
                f.write(f"# 项目: {project}\n" if project else "")
                f.write(f"# {'=' * 40}\n\n")
        print(f"\n  ✅ Claude Code 会话已初始化")
        print(f"  会话 ID: {sid}")
        print(f"  日志文件: {log_file}")
    except Exception as e:
        print(f"  ❌ 初始化失败: {e}")


def cmd_claude_context(args, vault_dir: Path) -> None:
    """为查询生成链图+知识笔记上下文。"""
    query = args.query
    top_k = args.top_k or 5
    fmt = args.format or "brief"

    # 链召回
    try:
        from cortexia_chain import ChainGraph, format_recall_result
        from cortexia_note_search import query_tokens, content_tokens
        cg = ChainGraph()
        results = cg.recall(
            query_tokens(query), top_k=top_k,
            dimensions=[args.dimension] if getattr(args, "dimension", None) else None,
            include_explicit_only=getattr(args, "include_explicit_only", False),
            content_keywords=content_tokens(query),
            query_text=query,
        )
        if fmt == "json":
            import json
            data = [
                {"tail_id": r["tail_id"], "title": r["tail"].title,
                 "summary": r["tail"].summary[:200],
                 "score": r["score"],
                 "matched_keywords": r["matched_keywords"],
                 "matched_dimensions": r["matched_dimensions"]}
                for r in results
            ]
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif fmt == "prompt":
            if results:
                print(f"【链图上下文】匹配到 {len(results)} 条相关记录:\n")
                for r in results:
                    print(format_recall_result(r, verbose=True))
                    print()
            else:
                print("【链图上下文】无相关记录。")
        else:
            # brief
            from cortexia_chain import format_recall_result
            if results:
                for r in results:
                    print(format_recall_result(r, verbose=True))
            else:
                print("无相关链图记录。")
    except Exception as e:
        if fmt == "json":
            import json
            print(json.dumps({"error": str(e)}))
        else:
            print(f"  [链图检索失败] {e}")

    # 知识笔记检索（可选增强）
    if args.cloud:
        try:
            from cortexia_note_search import NoteSearcher
            engine = NoteSearcher(vault_dir)
            notes = engine.search(query, max_results=5)
            if notes:
                print(f"\n【知识笔记检索】{len(notes)} 条相关笔记:")
                for n in notes[:3]:
                    title = n.get("title", "")
                    path = n.get("path", "")
                    print(f"  - {title}  ({n.get('type', '?')}, 评分 {n.get('score', 0):.2f})  {path}")
        except Exception as e:
            pass


def cmd_claude_finish(args, vault_dir: Path) -> None:
    """完成当前会话：运行三层提取 + 链图更新。"""
    session_id = args.session_id or None
    tier = args.tier or "capable"

    from cortexia_session_extract import process_pending_sessions
    from pathlib import Path
    import shutil

    session_dir = vault_dir / "project" / "_sessions"
    pending_dir = vault_dir / "project" / "_pending"
    pending_dir.mkdir(parents=True, exist_ok=True)

    # 确定会话 ID
    if not session_id:
        lock_file = session_dir / ".session_lock"
        if lock_file.exists():
            session_id = lock_file.read_text(encoding="utf-8").strip()
        else:
            # 自动检测最新的 .log
            logs = sorted(session_dir.glob("cc_*.log"))
            if logs:
                session_id = logs[-1].stem
            else:
                print("  没有活跃的会话。")
                return

    log_file = session_dir / f"{session_id}.log"
    if not log_file.exists():
        print(f"  会话日志不存在: {log_file}")
        return

    print(f"\n  🏁 完结会话: {session_id}")
    print(f"  {'=' * 40}")

    # 复制到 pending
    pending_file = pending_dir / log_file.name
    try:
        shutil.copy2(log_file, pending_file)
        print(f"  📋 已移至待处理: {pending_file.name}")
    except Exception as e:
        print(f"  ❌ 复制失败: {e}")
        return

    # 运行三层提取
    print(f"  🔄 开始三层提取...")
    try:
        results = process_pending_sessions(vault_dir, tier=tier, delete_after=False)
        if results:
            print(f"\n  ✅ 提取完成！共处理 {len(results)} 个项目:")
            for r in results:
                name = r.get("project", "?")
                print(f"     - {name}")
                if r.get("session_file"):
                    print(f"       Layer 3: {Path(r['session_file']).name}")
                if r.get("tail_file"):
                    print(f"       Layer 2: {Path(r['tail_file']).name}")
        else:
            print(f"\n  提取完毕，未识别到项目。")
    except Exception as e:
        print(f"  ❌ 提取失败: {e}")

    # 事实抽取：三层提取管项目粒度，这一步管一行条事实，失败不影响主流程
    try:
        from cortexia_session_extract import (
            extract_facts, write_facts, extract_commitments, add_commitments,
            reconcile_commitments,
        )
        text = log_file.read_text(encoding="utf-8")
        facts = extract_facts(text, "fast")
        if facts:
            stats = write_facts(facts, source_ref=f"chat:{session_id}")
            print(f"  🧠 事实: 新增 {stats['written']}，合并 {stats['merged']}，"
                  f"取代 {stats['superseded']}，丢弃 turn {stats['dropped_turn']}")
        commits = extract_commitments(text, "fast")
        if commits:
            cstats = add_commitments(commits, source_ref=f"chat:{session_id}")
            print(f"  📌 承诺: 新增 {cstats['added']}，合并 {cstats['merged']}")
        rec = reconcile_commitments(text, "fast")
        if rec.get("done") or rec.get("dropped"):
            print(f"  ✅ 承诺对账: 完成 {rec['done']}，放弃 {rec['dropped']}")
    except Exception as e:
        print(f"  [facts] 跳过: {e}")

    # 清理 session_lock
    try:
        if lock_file.exists():
            lock_file.unlink()
    except Exception:
        pass

    print(f"  ✅ 会话 {session_id} 已完结\n")


def cmd_claude_status(args, vault_dir: Path) -> None:
    """显示当前会话状态。"""
    from cortexia_session_extract import _ensure_dir
    session_dir = vault_dir / "project" / "_sessions"
    pending_dir = vault_dir / "project" / "_pending"
    _ensure_dir(session_dir)

    lock_file = session_dir / ".session_lock"
    hook_marker = session_dir / ".claude_hook_active"

    session_id = ""
    if lock_file.exists():
        session_id = lock_file.read_text(encoding="utf-8").strip()

    print(f"\n  📊 Cortexia 会话状态")
    print(f"  {'=' * 40}")
    if session_id:
        log_file = session_dir / f"{session_id}.log"
        print(f"  会话 ID:   {session_id}")
        print(f"  来源:      Claude Code")
        if log_file.exists():
            size = log_file.stat().st_size
            try:
                lines = len(log_file.read_text(encoding="utf-8").splitlines())
            except Exception:
                lines = 0
            print(f"  日志大小:  {size} bytes ({lines} 行)")
        else:
            print(f"  日志大小:  (空)")

        if hook_marker.exists():
            import json
            try:
                hb = json.loads(hook_marker.read_text(encoding="utf-8"))
                print(f"  上次活跃:  {hb.get('last_active', '?')}")
            except Exception:
                pass
            print(f"  状态:      活跃中 🟢")
        else:
            print(f"  状态:      未活跃 ⚪")
    else:
        print(f"  会话:      (无活跃会话)")

    # pending 统计
    if pending_dir.exists():
        pending_logs = list(pending_dir.glob("*.log"))
        if pending_logs:
            print(f"  待提取:    {len(pending_logs)} 个会话")

    # 链图统计
    try:
        from cortexia_chain import ChainGraph
        cg = ChainGraph()
        stats = cg.stats()
        print(f"  链图:      {stats['heads_count']} 链首, {stats['tails_count']} 链尾, "
              f"{stats['gravity_edges']} 引力边")
    except Exception:
        pass

    # 事实层统计
    try:
        from cortexia_session_extract import FACTS_DIR, _read_facts
        if FACTS_DIR.exists():
            files = [p for p in FACTS_DIR.rglob("*.md") if "history" not in p.parts]
            all_facts = [f for p in files for f in _read_facts(p)]
            n = sum(1 for f in all_facts if not f.get("candidate"))
            cand = sum(1 for f in all_facts if f.get("candidate"))
            extra = f"，候选 {cand} 条" if cand else ""
            print(f"  事实:      {n} 条, {len(files)} 个主题{extra}")
    except Exception:
        pass

    print()


def cmd_claude_prefs(args, vault_dir: Path) -> None:
    """读取或更新用户偏好。"""
    prefs_file = vault_dir / ".cortexia" / "user_preferences.yml"

    if args.read:
        if prefs_file.exists():
            content = prefs_file.read_text(encoding="utf-8")
            print(f"\n  📋 当前用户偏好 ({prefs_file}):\n")
            print(content)
        else:
            print("  偏好文件不存在。")
        return

    if args.update:
        updates = {}
        for pair in args.update:
            if "=" in pair:
                k, v = pair.split("=", 1)
                updates[k.strip()] = v.strip()
        if updates:
            try:
                import yaml
                prefs_file.parent.mkdir(parents=True, exist_ok=True)
                # 读取现有
                existing = {}
                if prefs_file.exists():
                    existing = yaml.safe_load(prefs_file.read_text(encoding="utf-8")) or {}
                existing.update(updates)
                with open(prefs_file, "w", encoding="utf-8") as f:
                    yaml.dump(existing, f, allow_unicode=True,
                              default_flow_style=False, sort_keys=False, width=120)
                print(f"  ✅ 偏好已更新 ({len(updates)} 项)")
            except Exception as e:
                print(f"  ❌ 更新失败: {e}")
        else:
            print("  请提供 key=value 格式的更新项。")
        return

    # 无参数
    print("  用法:")
    print("    python cortexia-ai.py claude prefs --read")
    print("    python cortexia-ai.py claude prefs --update key=value key2=value2")


# ---------------------------------------------------------------------------
# 主动式智能（日程 / 天气 / 信息聚合）
# ---------------------------------------------------------------------------

def _fmt_event_row(event: dict) -> str:
    start = str(event.get("start") or "")
    day = start[:10] or "?"
    when = "全天" if event.get("all_day") else (start[11:16] or "?")
    place = f" @{event['place']}" if event.get("place") else ""
    status = {"tentative": "待确认", "active": "生效"}.get(
        event.get("status", ""), event.get("status", ""))
    return (f"{day} {when} {event.get('title', '')}{place} "
            f"[{status}] {event.get('id', '')}")


def cmd_proactive(args, vault_dir: Path) -> None:
    import cortexia_outbox as outbox
    import cortexia_schedule as schedule

    action = getattr(args, "proactive_command", None) or "status"
    outbox.ensure_config(vault_dir)

    if action == "daemon":
        import cortexia_proactive_daemon as daemon
        daemon.run_forever(interval=args.interval, root=vault_dir,
                           dry_run=args.dry_run)
        return

    if action == "tick":
        import cortexia_proactive_daemon as daemon
        now = outbox.now_cst()
        if args.at:
            now = outbox.parse_iso(args.at) or now
        stats = daemon.run_once(now, root=vault_dir, dry_run=args.dry_run)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return

    if action == "status":
        st = outbox.status(root=vault_dir)
        print(f"  启用: {st['enabled']}  演练: {st['dry_run']}  "
              f"静默中: {st['quiet_now']}")
        print(f"  队列: {st['pending']} 条 {st['pending_by_kind']}")
        print(f"  今日已发: {st['today']}")
        print(f"  静音: {st['muted']}  稍后: {st['snoozed']}")
        print(f"  日程: {len(schedule.upcoming(days=30, root=vault_dir))} 条（30 天内）")
        return

    if action == "interest":
        import cortexia_interest as interest

        prof = interest.build(vault_dir, outbox.load_config(vault_dir),
                              force=getattr(args, "rebuild", False))
        if getattr(args, "json", False):
            print(json.dumps(prof, ensure_ascii=False, indent=2))
        else:
            print(f"  更新时间: {prof.get('updated_at')}")
            print(f"  关注方向: {'、'.join(prof.get('topics') or []) or '（空）'}")
            if prof.get("avoid"):
                print(f"  不想看到: {'、'.join(prof.get('avoid') or [])}")
            if prof.get("summary"):
                print(f"  摘要: {prof.get('summary')}")
        return

    if action == "events":
        rows = schedule.upcoming(days=args.days, root=vault_dir)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for event in rows:
                print("  " + _fmt_event_row(event))
            print(f"\n  共 {len(rows)} 条")
        return

    if action == "closeout":
        import cortexia_session_closeout as closeout
        now = outbox.now_cst()
        if getattr(args, "at", None):
            now = outbox.parse_iso(args.at) or now
        stats = closeout.run(
            now=now, root=vault_dir,
            cfg=outbox.load_config(vault_dir),
            dry_run=args.dry_run,
            spawn=not args.no_spawn,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return

    if action == "weather":
        import cortexia_weather as weather
        cfg = outbox.load_config(vault_dir)
        if args.dry_run:
            cfg = outbox._deep_merge(cfg, {"dry_run": True})
        stats = weather.run(now=outbox.now_cst(), root=vault_dir, cfg=cfg)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return

    if action == "watch":
        import cortexia_watch as watch
        cfg = outbox.load_config(vault_dir)
        if args.dry_run:
            cfg = outbox._deep_merge(cfg, {"dry_run": True})
        if args.source:
            sources = [s for s in watch.load_sources(vault_dir)
                       if s.get("id") == args.source]
            if not sources:
                print(f"  没有这个信息源: {args.source}")
                return
            state = watch.load_state(vault_dir)
            stats = watch.scan_sources(sources, state, root=vault_dir, cfg=cfg)
            if not args.dry_run:
                watch.save_state(state, vault_dir)
        else:
            stats = watch.run(root=vault_dir, cfg=cfg, dry_run=args.dry_run)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return

    if action == "outbox":
        items = outbox.list_items(vault_dir,
                                  include_shadow=args.include_shadow)
        for item in items:
            channels = ",".join(item.get("channels") or [])
            print(f"{item.get('id')} [{item.get('kind')}/"
                  f"{item.get('priority')}] {item.get('title')}")
            print(f"  not_before={item.get('not_before')} "
                  f"expires={item.get('expires_at')} channels={channels}")
            for line in str(item.get("body") or "").splitlines():
                print("  " + line)
            print()
        print(f"共 {len(items)} 条")
        return

    if action == "ack":
        ok = outbox.ack(args.id, args.channel, root=vault_dir)
        print(f"  {'已回执' if ok else '消息不存在'}: {args.id}")
        return

    if action == "mute":
        outbox.mute(args.key, hours=args.hours, root=vault_dir)
        print(f"  已静音 {args.key}，{args.hours} 小时")
        return

    if action == "add":
        event, result = schedule.add_event(
            {"title": args.title, "date": args.date, "start": args.time,
             "place": args.place, "city": args.city,
             "confidence": args.confidence},
            source={"cli": True}, root=vault_dir,
        )
        if event:
            print(f"  {result}: {_fmt_event_row(event)}")
        else:
            print("  未写入：日期或标题无法识别")
        return

    if action == "parse":
        operations = schedule.extract_operations(args.message, root=vault_dir)
        print(json.dumps(operations, ensure_ascii=False, indent=2))
        return

    print("  未知 proactive 子命令")


def cmd_drive(args, vault_dir: Path) -> None:
    """内驱力：记忆投影成权重、节拍驱动自主行为（设计见 docs/drive-beat-plan.md）。"""
    import cortexia_drive as drive
    import cortexia_drive_beat as beat

    action = getattr(args, "drive_command", None) or "snapshot"
    drive.ensure_config(vault_dir)
    cfg = drive.load_config(vault_dir)

    if action == "snapshot":
        snap = drive.build_snapshot(vault_dir, cfg=cfg)
        if getattr(args, "json", False):
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        else:
            print(drive.render_snapshot_text(snap))
        return

    if action == "show":
        snap = drive.load_snapshot(vault_dir) or drive.build_snapshot(vault_dir, cfg=cfg)
        target = drive._norm(getattr(args, "target", ""))
        matches = [
            item for item in snap.get("items") or []
            if item["id"] == getattr(args, "target", None)
            or drive._norm(item["object"]) == target
            or target in drive._norm(item["object"])
        ]
        if not matches:
            print("  没找到匹配的内驱力项")
            return
        for item in matches:
            print(json.dumps(item, ensure_ascii=False, indent=2))
        return

    if action in ("boost", "suppress", "pin", "mute"):
        days = getattr(args, "days", None)
        rec = drive.set_override(
            args.target, action, value=getattr(args, "value", None),
            hours=(days * 24 if days else None), note=getattr(args, "note", ""),
            root=vault_dir)
        print(f"  override 已写入：{args.target} -> {json.dumps(rec, ensure_ascii=False)}")
        return

    if action == "overrides":
        ov = drive.load_overrides(vault_dir)
        if not ov:
            print("  （无手动 override）")
            return
        for key, value in ov.items():
            print(f"  {key}: {json.dumps(value, ensure_ascii=False)}")
        return

    if action == "clear":
        ok = drive.clear_override(args.target, root=vault_dir)
        print("  已清除" if ok else "  没有这个 override")
        return

    if action == "propose":
        snap = drive.build_snapshot(vault_dir, cfg=cfg)
        props = drive.propose_actions(snap.get("items") or [], cfg=cfg)
        if not props:
            print("  这一拍没有候选动作")
            return
        for prop in props:
            print(f"  [{prop['tier']}] {prop['title']}  ({prop['strength']:.2f})  {prop['dedupe_key']}")
        return

    if action == "beats":
        rows = beat.read_beats(vault_dir, limit=getattr(args, "limit", 20))
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        for row in rows:
            acts = ",".join(a.get("type", "") for a in row.get("actions") or []) or "空"
            print(f"  #{row['seq']} {row['at']} {row['mode']} {row.get('reason', '')} "
                  f"items={row['items']} props={row['proposals']} acts={acts}")
        return

    if action == "tick":
        mode = "observe" if getattr(args, "dry_run", False) else None
        log = beat.run_once(root=vault_dir, cfg=cfg, mode=mode, reason="cli")
        print(json.dumps(log, ensure_ascii=False, indent=2))
        return

    if action == "daemon":
        beat.run_forever(interval=getattr(args, "interval", 30), root=vault_dir,
                         dry_run=getattr(args, "dry_run", False))
        return

    if action == "status":
        snap = drive.load_snapshot(vault_dir) or drive.build_snapshot(vault_dir, cfg=cfg)
        cursors = beat.load_cursors(vault_dir)
        print(f"  启用={cfg.get('enabled')} 模式={cfg.get('mode')} "
              f"推进={cfg.get('advance_enabled')}")
        print(f"  上次节拍={cursors.get('last_beat_at') or '无'} "
              f"空拍连击={cursors.get('empty_streak', 0)}")
        print(f"  {snap.get('summary', '')}")
        print(f"  项数={len(snap.get('items') or [])}")
        return

    print("  未知 drive 子命令")


def cmd_tool(args, vault_dir) -> None:
    """机器可读工具接口：stdout 只有一个 JSON，日志走 stderr。"""
    import contextlib

    import cortexia_tool_api as tool_api

    # stderr 也要固定 UTF-8，否则 Windows 中文错误 JSON 会是 GBK，消费方解不开
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    action = getattr(args, "tool_command", None) or "list"
    try:
        if action in ("describe", "invoke") and not getattr(args, "name", None):
            raise tool_api.ToolError(
                "MISSING_ARG", "缺少工具名",
                "先调 tool list 看可用工具。", exit_code=2)
        if action == "list":
            payload = tool_api.list_tools()
        elif action == "describe":
            payload = tool_api.describe_tool(args.name)
        elif action == "runs":
            payload = tool_api.recent_runs(
                limit=int(getattr(args, "limit", 20) or 20),
                status=str(getattr(args, "status", "") or ""),
                since=str(getattr(args, "since", "") or ""),
            )
        elif action == "check":
            payload = tool_api.run_check(
                strict=bool(getattr(args, "strict", False)))
        elif action == "invoke":
            raw = ""
            if getattr(args, "file", None):
                try:
                    raw = Path(args.file).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    raise tool_api.ToolError(
                        "FILE_ERROR", f"读取参数文件失败: {exc}",
                        "检查 --file 路径和文件编码（UTF-8）。", exit_code=2)
            elif getattr(args, "input", None) is not None:
                raw = args.input
            if raw.strip() == "-":
                raw = sys.stdin.read()
            try:
                data = json.loads(raw or "{}")
            except json.JSONDecodeError as exc:
                raise tool_api.ToolError(
                    "INVALID_JSON", f"输入不是合法 JSON: {exc}",
                    "用 --input '{\"query\":\"...\"}' 或 --file params.json",
                    exit_code=2,
                )
            with contextlib.redirect_stdout(sys.stderr):
                payload = tool_api.invoke(
                    args.name, data,
                    getattr(args, "session", "") or "",
                    vault_dir,
                )
        else:
            raise tool_api.ToolError(
                "UNKNOWN_ACTION", f"未知 tool 子命令: {action}",
                "可用: list / describe / invoke / runs / check", exit_code=2)
    except tool_api.ToolError as exc:
        sys.stderr.write(
            json.dumps(exc.to_dict(), ensure_ascii=False) + "\n")
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        sys.stderr.write(json.dumps({
            "ok": False,
            "error": {"code": "CANCELLED", "message": "用户中断"},
        }, ensure_ascii=False) + "\n")
        sys.exit(130)

    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    if action == "check" and not payload.get("ok"):
        sys.exit(1)


def cmd_privacy(args, vault_dir) -> None:
    """隐私遮罩的 CLI 入口：status / preview / set / test。"""
    import cortexia_privacy

    action = getattr(args, "privacy_command", None) or "status"

    if action == "status":
        status = cortexia_privacy.privacy_status()
        state = "开启" if status["enabled"] else "关闭（默认，零开销）"
        print(f"隐私遮罩: {state}")
        print(f"  内置种类动作: " + ", ".join(
            f"{k}={v}" for k, v in sorted(status["actions"].items())))
        print(f"  自定义规则: {status['custom_rules']} 条，"
              f"永不遮罩: {status['never_mask']} 条")
        print(f"  本进程已记忆占位符: {status['placeholders']} 个")
        print(f"  统计: 遮罩 {status['stats']['masked']}，"
              f"警告 {status['stats']['warned']}，"
              f"拦截 {status['stats']['blocked']}")
        return

    if action == "preview":
        text = getattr(args, "text", "") or ""
        if not text:
            text = sys.stdin.read()
        res = cortexia_privacy.privacy_preview(text)
        if not res["enabled"]:
            print("遮罩当前是关闭状态。用 `privacy set on` 开启后，以下为预览。")
        print(res["masked"])
        if res["unchanged"]:
            print("（没有命中任何规则）")
        else:
            print(f"命中: 遮罩 {res['masked_count']} 处，"
                  f"警告 {res['warned_count']} 处，"
                  f"拦截 {res['blocked']} 处")
            for hit in res["hits"][:20]:
                if hit.get("placeholder"):
                    print(f"  [{hit['kind']}] {hit['placeholder']}")
                else:
                    print(f"  [{hit['kind']}] {hit['action']}")
        return

    if action == "set":
        if getattr(args, "action", "") not in ("on", "off"):
            print("用法: privacy set on|off [--kind <种类> --value mask|warn|block]")
            sys.exit(2)
        cfg = cortexia_privacy.load_privacy_config_full()
        pcfg = cfg.setdefault("privacy", {})
        if getattr(args, "kind", ""):
            kind = args.kind
            value = getattr(args, "value", "") or "mask"
            if value not in ("mask", "warn", "block"):
                print(f"动作只支持 mask/warn/block，收到: {value}")
                sys.exit(2)
            actions = pcfg.setdefault("actions", {})
            actions[kind] = value
        else:
            pcfg["enabled"] = args.action == "on"
        cortexia_privacy.save_privacy_config(cfg)
        cortexia_privacy.get_engine(cfg)  # 立即生效
        state = "开启" if pcfg.get("enabled") else "关闭"
        extra = f"，{args.kind}={args.value}" if getattr(args, "kind", "") else ""
        print(f"隐私遮罩已{state}{extra}，已写入 .cortexia/config.json")
        return

    if action == "test":
        import re
        eng = cortexia_privacy.PrivacyEngine({"privacy": {"enabled": True}})
        cases = [
            ("sk-ant-api03-abcdefghijklmnopqrstuvwx", "api_key", True),
            ("AKIAIOSFODNN7EXAMPLE", "api_key", True),
            ("user@example.com", "email", True),
            ("13812345678", "phone", True),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "private_key", True),
            ("内部账号@example.com", "email", False),
            ("普通文本没有敏感值", "-", False),
        ]
        ok = True
        for text, expect_kind, should_mask in cases:
            masked, stats = eng.mask_text(text)
            hit = stats["hits"][0]["kind"] if stats["hits"] else "-"
            passed = (hit == expect_kind) if should_mask else (masked == text)
            ok = ok and passed
            mark = "OK " if passed else "FAIL"
            print(f"  [{mark}] {text[:28]}… → 命中 {hit}，遮罩 {stats['masked']} 处")
        restored = eng.unmask_text(eng.mask_text("sk-ant-api03-abcdefghijklmnopqrstuvwx")[0])
        if restored != "sk-ant-api03-abcdefghijklmnopqrstuvwx":
            ok = False
            print("  [FAIL] 占位符还原失败")
        else:
            print("  [OK ] 占位符还原")
        print("隐私遮罩自检:", "通过" if ok else "有失败项")
        sys.exit(0 if ok else 1)


def cmd_worker(args, vault_dir: Path) -> None:
    """空闲后台工作者 CLI（实现放在 cortexia_worker.py）。"""
    import cortexia_worker

    cortexia_worker.cmd_worker(args, vault_dir)


def main() -> None:
    # Force UTF-8 output for piped/redirected stdout (fixes GBK UnicodeEncodeError on Windows)
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass  # older Python or non-TTY: not critical
    parser = argparse.ArgumentParser(
        prog="cortexia-ai",
        description="Cortexia AI — 副脑命令行工具，自动调用 AI 分析经验笔记。",
    )
    subparsers = parser.add_subparsers(dest="command", help="可用命令")

    # pattern-extract
    pe = subparsers.add_parser(
        "pattern-extract",
        help="从经验笔记中提取跨领域模式",
    )
    pe.add_argument(
        "--domain", "-d",
        help="过滤经验领域（如 技术、决策）",
        default=None,
    )
    pe.add_argument(
        "--limit", "-n",
        type=int,
        default=5,
        help="分析的经验笔记数量（默认5）",
    )
    pe.set_defaults(func=cmd_pattern_extract)

    pe.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # adversarial
    ad = subparsers.add_parser(
        "adversarial",
        help="对经验建议进行对抗性质疑",
    )
    ad.add_argument(
        "--suggestion", "-s",
        required=True,
        help="要质疑的经验建议",
    )
    ad.add_argument(
        "--context", "-c",
        required=True,
        help="当前情境描述",
    )
    ad.set_defaults(func=cmd_adversarial)

    ad.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # weekly-review
    wr = subparsers.add_parser(
        "weekly-review",
        help="基于本周经验生成复盘报告",
    )
    wr.add_argument(
        "--week", "-w",
        type=int,
        default=None,
        help="复盘的ISO周次（不指定则为本周）",
    )
    wr.set_defaults(func=cmd_weekly_review)

    wr.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # ingest
    ing = subparsers.add_parser(
        "ingest",
        help="从 待处理/ 目录读取原始文本，自动提取经验笔记",
    )
    ing.add_argument(
        "--file", "-f",
        help="处理单个指定文件（跳过 待处理/ 目录扫描）",
        default=None,
    )
    ing.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="只显示将要执行的操作，不实际写入文件",
    )
    ing.add_argument(
        "--all", "-a",
        action="store_true",
        help="处理 待处理/ + 已处理/ 中所有文件",
    )
    ing.add_argument(
        "--domain", "-d",
        help="按内容领域过滤（如 电子、技术），只处理相关文件",
        default=None,
    )
    ing.add_argument(
        "--limit", "-l",
        type=int,
        default=0,
        help="最大处理文件数（0=不限）",
    )
    ing.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="并行模式（后端≥2个文件≥2个时自动启用，无需手动加--parallel）",
    )
    ing.add_argument(
        "--max-workers",
        type=int,
        default=0,
        help="并行线程数（默认=后端数，自动缩放；手动指定可覆盖）",
    )
    ing.set_defaults(func=cmd_ingest)

    ing.add_argument(
        "--backend",
        default="",
        help="指定使用的后端名（llm_backends 里的 name）；指定后单线程跑，不走本地 fast 分块",
    )

    ing.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    ing.add_argument("--writing-rules", action="store_true", help="启用 writing_rules.md 反 AI 腔写作规则")
    # fuse: adversarial fusion
    fu = subparsers.add_parser("fuse", help="对新笔记/问题运行对抗融合分析（经验派 vs 质疑派）")
    fu.add_argument("--file", "-f", default=None, help="目标笔记路径")
    fu.add_argument("--query", "-q", default=None, help="对当前问题做实时对抗融合（无需指向已有笔记）")
    fu.add_argument("--domain", "-d", default=None, help="领域过滤")
    fu.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="并行模式：经验派与质疑派同时运行",
    )
    fu.set_defaults(func=cmd_fuse)

    fu.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # activate: record experience activation
    ac = subparsers.add_parser("activate", help="记录经验激活：追踪复用、更新置信度、追加激活日志")
    ac.add_argument("--file", "-f", required=True, help="目标经验笔记路径")
    ac.set_defaults(func=cmd_activate)

    ac.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # promote: upgrade experience to quasi-knowledge
    pr = subparsers.add_parser("promote", help="将经验升级为准知识")
    pr.add_argument("--list", action="store_true", help="列出待升级的经验候选")
    pr.add_argument("--file", "-f", default=None, help="要升级的经验笔记路径")
    pr.set_defaults(func=cmd_promote)

    pr.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # chat: conversational input
    ch = subparsers.add_parser("chat", help="对话式输入：直接输入文本，自动提取并写入")
    ch.add_argument("--text", "-t", default=None, help="要处理的文本（不指定则从stdin读取）")
    ch.add_argument("--file", "-f", default=None, help="从指定文件读取")
    ch.add_argument("--interactive", "-i", action="store_true", help="交互式追问模式：针对笔记类型追问手感信息")
    ch.add_argument("--quick", action="store_true", help="快速模式：跳过追问，标记为 raw 待补全")
    ch.set_defaults(func=cmd_chat)

    ch.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    ch.add_argument("--writing-rules", action="store_true", help="启用 writing_rules.md 反 AI 腔写作规则")
    # watch: daemon mode
    wa = subparsers.add_parser("watch", help="守护模式：持续监控 待处理/，新文件自动提取")
    wa.add_argument("--interval", "-i", type=int, default=60, help="扫描间隔（秒），默认60")
    wa.add_argument(
        "--batch-size", "-b", type=int, default=0,
        help="积累 N 个文件后批量并行处理（0=立即处理单个文件）",
    )
    wa.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="并行模式：批量并行处理文件",
    )
    wa.set_defaults(func=cmd_watch)

    wa.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # auto-review: automated weekly review
    ar = subparsers.add_parser("auto-review", help="自动复盘：批量运行 weekly-review + pattern-extract")
    ar.add_argument("--week", "-w", type=int, default=None, help="ISO周次")
    ar.add_argument("--full", action="store_true", help="运行完整复盘含活力值衰减")
    ar.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="并行模式：模式提取与周报同时生成",
    )
    ar.set_defaults(func=cmd_auto_review)

    ar.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # wander: random walk through notes
    wa2 = subparsers.add_parser("wander", help="漫游模式：随机游走笔记，发现跨领域模式")
    wa2.add_argument("--depth", type=int, default=3, help="漫游深度（默认3）")
    wa2.add_argument("--from-dir", default=None, help="起点目录（如 知识/技术/）")
    wa2.add_argument("--to-dir", default=None, help="终点目录（如 知识/方法论/）")
    wa2.add_argument("--extract", action="store_true", help="漫游后自动生成模式提取报告")
    wa2.set_defaults(func=cmd_wander)

    wa2.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # project commands
    proj = subparsers.add_parser("project", help="项目协作：创建、对话、完成等生命周期命令")
    proj_sub = proj.add_subparsers(dest="project_command", help="项目子命令")

    pi = proj_sub.add_parser("init", help="创建新项目")
    pi.add_argument("--name", "-n", required=True, help="项目名称")
    pi.set_defaults(project_func=cmd_project_init)

    pc = proj_sub.add_parser("chat", help="项目对话（实时感知+提取+追问）")
    pc.add_argument("--name", "-n", required=True, help="项目名称")
    pc.add_argument("--text", "-t", default=None, help="输入文本（不指定则从stdin读取）")
    pc.set_defaults(project_func=cmd_project_chat)

    pc.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    ps = proj_sub.add_parser("status", help="查看项目状态和统计")
    ps.add_argument("--name", "-n", required=True, help="项目名称")
    ps.set_defaults(project_func=cmd_project_status)

    pp = proj_sub.add_parser("pause", help="暂停项目")
    pp.add_argument("--name", "-n", required=True, help="项目名称")
    pp.set_defaults(project_func=cmd_project_pause)

    prr = proj_sub.add_parser("resume", help="唤醒项目")
    prr.add_argument("--name", "-n", required=True, help="项目名称")
    prr.set_defaults(project_func=cmd_project_resume)

    pco = proj_sub.add_parser("complete", help="完成项目，启动能力内化仪式")
    pco.add_argument("--name", "-n", required=True, help="项目名称")
    pco.set_defaults(project_func=cmd_project_complete)

    pco.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    # academic: academic paper search
    aca = subparsers.add_parser("academic", help="学术搜索：搜索论文、获取详情、每日 arXiv")
    aca_sub = aca.add_subparsers(dest="academic_command", help="学术搜索子命令")

    aca_sea = aca_sub.add_parser("search", help="搜索学术论文")
    aca_sea.add_argument("query", help="搜索关键词")
    aca_sea.add_argument("--limit", type=int, default=10, help="返回数量")
    aca_sea.add_argument("--source", default="all", choices=["all", "arxiv", "s2"], help="搜索来源")
    aca_sea.set_defaults(academic_func=cmd_academic_search)

    aca_fetch = aca_sub.add_parser("fetch", help="获取论文详细信息")
    aca_fetch.add_argument("arxiv_id", help="arXiv ID (如 2106.09685)")
    aca_fetch.set_defaults(academic_func=cmd_academic_fetch)

    aca_daily = aca_sub.add_parser("daily", help="每日 arXiv 最新论文")
    aca_daily.add_argument("--hours", type=int, default=24, help="时间窗口（小时）")
    aca_daily.add_argument("--categories", nargs="+", default=None, help="arXiv 分类")
    aca_daily.add_argument("--limit", type=int, default=20, help="最大返回数")
    aca_daily.set_defaults(academic_func=cmd_academic_daily)
    # graph: knowledge graph commands
    gp = subparsers.add_parser("graph", help="知识图谱：管理实体关系、查看图谱、编译上下文")
    gp_sub = gp.add_subparsers(dest="graph_command", help="图谱子命令")

    gp_ae = gp_sub.add_parser("add-edge", help="添加实体关系边")
    gp_ae.add_argument("from_id", help="源实体 ID")
    gp_ae.add_argument("to_id", help="目标实体 ID")
    gp_ae.add_argument("--type", "-t", required=True, help="关系类型")
    gp_ae.add_argument("--confidence", choices=["high", "medium", "low"], default="medium")
    gp_ae.set_defaults(graph_func=cmd_graph_add_edge)

    gp_nb = gp_sub.add_parser("neighbors", help="查看实体邻居")
    gp_nb.add_argument("node_id", help="实体 ID")
    gp_nb.add_argument("--depth", type=int, default=1)
    gp_nb.add_argument("--direction", choices=["outgoing", "incoming", "both"], default="both")
    gp_nb.set_defaults(graph_func=cmd_graph_neighbors)

    gp_path = gp_sub.add_parser("path", help="查找路径")
    gp_path.add_argument("from_id")
    gp_path.add_argument("to_id")
    gp_path.add_argument("--max-depth", type=int, default=4)
    gp_path.set_defaults(graph_func=cmd_graph_path)

    gp_ctx = gp_sub.add_parser("context", help="编译实体上下文")
    gp_ctx.add_argument("entity_id")
    gp_ctx.add_argument("--max-chars", type=int, default=4000)
    gp_ctx.set_defaults(graph_func=cmd_graph_context)

    gp_st = gp_sub.add_parser("stats", help="图谱统计")
    gp_st.set_defaults(graph_func=cmd_graph_stats)

    gp_en = gp_sub.add_parser("entities", help="列出实体")
    gp_en.add_argument("--type")
    gp_en.set_defaults(graph_func=cmd_graph_entities)

    gp_ex = gp_sub.add_parser("export", help="导出 GraphML")
    gp_ex.set_defaults(graph_func=cmd_graph_export)

    # ingest commands
    ingest = subparsers.add_parser("ingest-paper", help="摄入论文：arXiv URL/ID/PDF → 提取元数据+文本+生成笔记+图谱关联")
    ingest.add_argument("source", help="arXiv URL / arXiv ID / PDF 路径")
    ingest.add_argument("--vault", default=None, help="Vault 根目录（默认 CORTEXIA_HOME 或代码目录）")
    ingest.add_argument("--no-pdf", action="store_true", help="不下载 PDF")
    ingest.add_argument("--no-extract", action="store_true", help="不提取文本")
    ingest.set_defaults(func=cmd_ingest_paper)

    # novelty commands
    novelty = subparsers.add_parser("novelty", help="新颖性检测：多源检索 + 第二 LLM 评估研究想法的新颖性")
    novelty.add_argument("idea", help="研究想法描述")
    novelty.add_argument("--domain", "-d", default="", help="研究领域")
    novelty.add_argument("--vault", default=None, help="Vault 根目录（默认 CORTEXIA_HOME 或代码目录）")
    novelty.set_defaults(func=cmd_novelty)

    # health-check: 7-stage knowledge base health audit
    hc = subparsers.add_parser("health-check", help="知识库体检：7 阶段审计知识库健康状态（矛盾/断链/缺来源/覆盖/过期/未处理 raw/建议新主题）")
    hc.add_argument("--tier", default=None, help="模型层级 (如 fast, capable, cheap)")
    hc.set_defaults(func=cmd_health_check)

    # skill: 技能静态校验
    sk = subparsers.add_parser("skill", help="技能管理：静态校验 SKILL.md 与代码是否对得上")
    sk_sub = sk.add_subparsers(dest="skill_command", help="技能子命令")
    sk_ck = sk_sub.add_parser("check", help="校验所有技能的 frontmatter、CLI 子命令、工具名、正文长度与校验日期")
    sk_ck.add_argument("--strict", action="store_true", help="警告也视为失败（退出码 1）")
    sk_ck.set_defaults(func=cmd_skill_check)

    # llm-ops: LLM 操作登记与按操作选模型
    lo = subparsers.add_parser("llm-ops", help="LLM 操作登记：列出语义操作并为每个操作指定模型")
    lo_sub = lo.add_subparsers(dest="llm_ops_command", help="llm-ops 子命令")
    lo_ls = lo_sub.add_parser("list", help="列出所有 LLM 操作及其当前模型")
    lo_ls.add_argument("--json", action="store_true", help="以 JSON 输出（供设置页解析）")
    lo_ls.set_defaults(func=cmd_llm_ops)
    lo_set = lo_sub.add_parser("set", help="为某个操作指定后端/模型")
    lo_set.add_argument("key", help="操作 key，如 router.route")
    lo_set.add_argument("--backend", "-b", default="", help="后端名（llm_backends[].name），留空=按层级")
    lo_set.add_argument("--model", "-m", default="", help="模型名，留空=后端默认模型")
    lo_set.add_argument("--fallback-backend", default="", help="副模型后端名，留空=不启用")
    lo_set.add_argument("--fallback-model", default="", help="副模型名，留空=副后端默认模型")
    lo_set.add_argument("--model-variable", default="", help="引用的模型变量名（改变量指向时操作一起跟着变）")
    lo_set.add_argument("--fallback-model-variable", default="", help="引用的副模型变量名")
    lo_set.add_argument("--backstop-backend", default="", help="兜底模型后端名（主、副都失败时）")
    lo_set.add_argument("--backstop-model", default="", help="兜底模型名")
    lo_set.add_argument("--backstop-model-variable", default="", help="引用的兜底模型变量名")
    lo_set.set_defaults(func=cmd_llm_ops)
    lo_en = lo_sub.add_parser("enable", help="启用 LLM 操作")
    lo_en.set_defaults(func=cmd_llm_ops)
    lo_dis = lo_sub.add_parser("disable", help="关闭 LLM 操作（退回确定性实现）")
    lo_dis.set_defaults(func=cmd_llm_ops)
    lo.set_defaults(func=cmd_llm_ops)

    # llm-drift: 供应商漂移巡检（验真接进主动式防线）
    ld = subparsers.add_parser("llm-drift", help="LLM 供应商漂移巡检：状态 / 轻量巡检 / 完整验真")
    ld_sub = ld.add_subparsers(dest="llm_drift_command")
    ld_st = ld_sub.add_parser("status", help="查看各供应商最近巡检与验真状态")
    ld_st.add_argument("--json", action="store_true", help="以 JSON 输出（供设置页解析）")
    ld_st.set_defaults(func=cmd_llm_drift)
    ld_pb = ld_sub.add_parser("probe", help="对某个供应商做一次轻量巡检（快）")
    ld_pb.add_argument("name", nargs="?", default="", help="供应商名；配合 --all 可省略")
    ld_pb.add_argument("--all", action="store_true", help="巡检全部到期的供应商")
    ld_pb.set_defaults(func=cmd_llm_drift)
    ld_vf = ld_sub.add_parser("verify", help="对某个供应商跑完整验真（慢，点名到底变成了谁）")
    ld_vf.add_argument("name", help="供应商名")
    ld_vf.add_argument("--model", default="", help="指定该供应商下的某个模型 id")
    ld_vf.add_argument("--enroll", default="", help="验真通过后以其指纹建档到参考库（写库名）")
    ld_vf.set_defaults(func=cmd_llm_drift)
    ld.set_defaults(func=cmd_llm_drift, llm_drift_command="status")

    # embedding: 链尾向量索引
    emb = subparsers.add_parser("embedding", help="链尾向量索引：构建、查看、试检索")
    emb_sub = emb.add_subparsers(dest="embed_command")
    emb_st = emb_sub.add_parser("status", help="查看索引状态（覆盖多少链尾、模型、维度）")
    emb_st.set_defaults(func=cmd_embedding)
    emb_bd = emb_sub.add_parser("build", help="构建或增量更新索引")
    emb_bd.add_argument("--force", action="store_true", help="忽略已有索引，全量重建")
    emb_bd.set_defaults(func=cmd_embedding)
    emb_q = emb_sub.add_parser("query", help="用一句话试检索 top-K 链尾")
    emb_q.add_argument("text", help="查询文本")
    emb_q.add_argument("--top-k", type=int, default=8)
    emb_q.set_defaults(func=cmd_embedding)
    emb.set_defaults(func=cmd_embedding, embed_command="status")

    # spark: 火花（创意引擎 + 火花专区）
    sp = subparsers.add_parser("spark", help="火花：跑一轮 / 列表 / 收藏进火花专区")
    sp_sub = sp.add_subparsers(dest="spark_command")
    sp_li = sp_sub.add_parser("list", help="列出火花库最近创意（JSON）")
    sp_li.add_argument("--limit", type=int, default=20)
    sp_li.set_defaults(func=cmd_spark)
    sp_pd = sp_sub.add_parser("pending", help="列出待展示的桌面火花推送（JSON）")
    sp_pd.set_defaults(func=cmd_spark)
    sp_sv = sp_sub.add_parser("saved", help="列出火花专区已收藏（JSON）")
    sp_sv.add_argument("--limit", type=int, default=100)
    sp_sv.set_defaults(func=cmd_spark)
    sp_sa = sp_sub.add_parser("save", help="收藏一条火花进火花专区")
    sp_sa.add_argument("ref", nargs="?", default=None, help="标题关键词/序号/idea_id，留空=最近一条")
    sp_sa.add_argument("--note", default="", help="收藏备注")
    sp_sa.set_defaults(func=cmd_spark)
    sp_us = sp_sub.add_parser("unsave", help="从火花专区移除")
    sp_us.add_argument("ref", help="save_id 或 idea_id")
    sp_us.set_defaults(func=cmd_spark)
    sp_ak = sp_sub.add_parser("ack", help="标记某条桌面火花推送已处理")
    sp_ak.add_argument("item_id", help="推送 item_id")
    sp_ak.set_defaults(func=cmd_spark)
    sp_rn = sp_sub.add_parser("run", help="跑一轮火花（JSON 输出胜出构想）")
    sp_rn.add_argument("--direction", default="")
    sp_rn.add_argument("--rounds", type=int, default=0)
    sp_rn.add_argument("--aim", default="")
    sp_rn.set_defaults(func=cmd_spark)
    sp.set_defaults(func=cmd_spark, spark_command="list")

    # plugin: 插件管理
    pl = subparsers.add_parser("plugin", help="插件管理：列出已装插件、静态校验、启用/禁用")
    pl_sub = pl.add_subparsers(dest="plugin_command", help="插件子命令")
    pl_ls = pl_sub.add_parser("list", help="列出所有插件及其工具")
    pl_ls.add_argument("--json", action="store_true", help="以 JSON 输出（供 Web 后端解析）")
    pl_ls.set_defaults(func=cmd_plugin)
    pl_ck = pl_sub.add_parser("check", help="校验 plugin.json 与入口模块")
    pl_ck.set_defaults(func=cmd_plugin)
    pl_en = pl_sub.add_parser("enable", help="启用插件")
    pl_en.add_argument("name", help="插件名")
    pl_en.set_defaults(func=cmd_plugin)
    pl_dis = pl_sub.add_parser("disable", help="禁用插件")
    pl_dis.add_argument("name", help="插件名")
    pl_dis.set_defaults(func=cmd_plugin)
    pl.set_defaults(func=cmd_plugin)

    # external-agent: 外部智能体平台设置（设置页调用）
    ea = subparsers.add_parser("external-agent", help="外部智能体平台：查看/保存配置、测试连接、管理多 agent")
    ea_sub = ea.add_subparsers(dest="external_command", help="子命令")
    ea_show = ea_sub.add_parser("show", help="读取当前配置与探测结果（JSON）")
    ea_show.set_defaults(func=cmd_external_agent)
    ea_save = ea_sub.add_parser("save", help="保存主 agent（codebuddy）配置（--json 传入字段）")
    ea_save.add_argument("--json", default="{}", help="要保存的字段 JSON")
    ea_save.set_defaults(func=cmd_external_agent)
    ea_test = ea_sub.add_parser("test", help="测试 CLI 是否可用、是否已登录")
    ea_test.add_argument("--json", default=None, help="未保存时先测的字段 JSON")
    ea_test.set_defaults(func=cmd_external_agent)
    ea_spec = ea_sub.add_parser("spec", help="输出配置规范（schema + adapter 元数据，JSON）")
    ea_spec.set_defaults(func=cmd_external_agent)
    ea_list = ea_sub.add_parser("list", help="列出配置里的全部 agent（JSON）")
    ea_list.set_defaults(func=cmd_external_agent)
    ea_add = ea_sub.add_parser("agent-add", help="按规范新增一条 agent")
    ea_add.add_argument("--json", default="{}", help="agent 定义 JSON（含 id + adapter）")
    ea_add.set_defaults(func=cmd_external_agent)
    ea_upd = ea_sub.add_parser("agent-update", help="修改一条 agent（按 id）")
    ea_upd.add_argument("id", nargs="?", default="", help="agent id")
    ea_upd.add_argument("--json", default="{}", help="要更新的字段 JSON")
    ea_upd.set_defaults(func=cmd_external_agent)
    ea_rm = ea_sub.add_parser("agent-remove", help="删除一条 agent")
    ea_rm.add_argument("id", help="agent id")
    ea_rm.set_defaults(func=cmd_external_agent)
    ea_runs = ea_sub.add_parser("runs", help="列出外部智能体运行记录（JSON）")
    ea_runs.add_argument("--session", default=None, help="只列该会话派发的运行")
    ea_runs.add_argument("--active", action="store_true", help="只列进行中的运行")
    ea_runs.set_defaults(func=cmd_external_agent)
    ea_cancel = ea_sub.add_parser("cancel", help="取消一个正在运行的外部智能体任务")
    ea_cancel.add_argument("run_id", help="运行 id")
    ea_cancel.set_defaults(func=cmd_external_agent)
    ea.set_defaults(func=cmd_external_agent)

    # tool: 机器可读工具接口（stdout 只输出 JSON）
    tl = subparsers.add_parser(
        "tool",
        help="机器可读工具接口：list / describe / invoke（stdout 只输出 JSON）",
    )
    tl_sub = tl.add_subparsers(dest="tool_command", help="工具接口子命令")
    tl_sub.add_parser("list", help="列出可调用工具")
    tl_de = tl_sub.add_parser("describe", help="查看工具定义")
    tl_de.add_argument("name", nargs="?", default="", help="工具名")
    tl_iv = tl_sub.add_parser("invoke", help="调用工具")
    tl_iv.add_argument("name", nargs="?", default="", help="工具名")
    tl_iv.add_argument("--input", "-i", default="{}",
                       help="JSON 对象参数；传 - 从 stdin 读取")
    tl_iv.add_argument("--file", "-f", default=None,
                       help="从文件读取 JSON 参数")
    tl_iv.add_argument("--session", "-s", default="",
                       help="会话 ID（memory_open 需要）")
    tl_runs = tl_sub.add_parser("runs", help="查看最近工具调用账本（.cortexia/tool_runs.jsonl）")
    tl_runs.add_argument("--limit", type=int, default=20, help="返回条数，默认 20")
    tl_runs.add_argument("--status", default="", help="只看某个 status，如 partial / failed")
    tl_runs.add_argument("--since", default="", help="起始时间（ISO 前缀比较）")
    tl_ck = tl_sub.add_parser("check", help="校验工具 manifest、legacy 统计与写工具 verify")
    tl_ck.add_argument("--strict", action="store_true",
                       help="警告也算失败（legacy 工具始终算失败）")
    tl.set_defaults(func=cmd_tool, tool_command="list")

    # privacy: 出网隐私遮罩（本地脱敏，值不落盘）
    pv = subparsers.add_parser(
        "privacy",
        help="出网隐私遮罩：status / preview / set / test",
    )
    pv_sub = pv.add_subparsers(dest="privacy_command", help="隐私遮罩子命令")
    pv_st = pv_sub.add_parser("status", help="查看遮罩开关、动作表与统计")
    pv_st.set_defaults(func=cmd_privacy)
    pv_pr = pv_sub.add_parser("preview", help="预览一段文本会被怎样遮罩（不改配置）")
    pv_pr.add_argument("text", nargs="?", default="", help="要预览的文本；不传读 stdin")
    pv_pr.set_defaults(func=cmd_privacy)
    pv_se = pv_sub.add_parser("set", help="开关遮罩或设置种类动作")
    pv_se.add_argument("action", choices=["on", "off"], help="on 开启 / off 关闭")
    pv_se.add_argument("--kind", default="", help="只设置某个种类的动作：mask/warn/block")
    pv_se.add_argument("--value", default="", help="与 --kind 搭配的动作值")
    pv_se.set_defaults(func=cmd_privacy)
    pv_te = pv_sub.add_parser("test", help="跑一遍内置规则自检")
    pv_te.set_defaults(func=cmd_privacy)
    pv.set_defaults(func=cmd_privacy, privacy_command="status")

    # fix-links: auto-repair broken wikilinks
    fl = subparsers.add_parser("fix-links", help="断链修复：自动修正 [[wikilink]] 指向（模糊匹配 + 创建存根笔记）")
    fl.add_argument("--dry-run", action="store_true", help="仅预览，不实际修改文件")
    fl.set_defaults(func=cmd_fix_links)

    # changelog commands
    chl = subparsers.add_parser("changelog", help="变更日志：查看 AI 操作记录、统计")
    chl_sub = chl.add_subparsers(dest="changelog_command", help="变更日志子命令")
    chl_sh = chl_sub.add_parser("show", help="显示最近 N 条操作")
    chl_sh.add_argument("--limit", "-n", type=int, default=20, help="显示条数（默认20）")
    chl_sh.set_defaults(changelog_func=cmd_changelog)
    chl_si = chl_sub.add_parser("since", help="显示某日期以来的操作")
    chl_si.add_argument("date", nargs="?", default=None, help="起始日期 (YYYY-MM-DD)")
    chl_si.set_defaults(changelog_func=cmd_changelog)
    chl_st = chl_sub.add_parser("stats", help="按操作类型统计")
    chl_st.set_defaults(changelog_func=cmd_changelog)

    # chain commands (取代旧云团)
    ch = subparsers.add_parser("chain", help="链图管理：查看链图状态、添加项目、召回等")
    ch_sub = ch.add_subparsers(dest="chain_command", help="链图子命令")
    ch_st = ch_sub.add_parser("stats", help="链图统计与 Top 链首/链尾")
    ch_st.set_defaults(chain_func=cmd_chain_stats)
    ch_sh = ch_sub.add_parser("show", help="显示链尾详情")
    ch_sh.add_argument("tail_id", help="链尾 ID")
    ch_sh.set_defaults(chain_func=cmd_chain_show)
    ch_ad = ch_sub.add_parser("add", help="手动添加链尾（项目）")
    ch_ad.add_argument("--keywords", "-k", nargs="+", required=True, help="专业术语关键词")
    ch_ad.add_argument("--session", "-s", default="cli", help="会话 ID")
    ch_ad.add_argument("--title", "-t", default="", help="项目标题")
    ch_ad.add_argument("--summary", "-m", default="", help="项目摘要")
    ch_ad.add_argument("--dimension", "-d", default=None,
                       choices=["values", "social", "profile", "knowledge", "expert", "timeline",
                                "emotion", "decision", "body", "project"],
                       help="链首维度（默认 knowledge）")
    ch_ad.add_argument("--recall-policy", default=None, choices=["auto", "explicit_only"],
                       help="召回策略（默认按维度）")
    ch_ad.set_defaults(chain_func=cmd_chain_add)
    ch_re = ch_sub.add_parser("recall", help="根据关键词召回相关链尾")
    ch_re.add_argument("keywords", nargs="+", help="关键词（链首）")
    ch_re.add_argument("--min-confidence", "-c", type=float, default=0.3, help="最低置信度")
    ch_re.add_argument("--top-k", "-k", type=int, default=5, help="返回条数")
    ch_re.add_argument("--dimension", "-d", default=None,
                       choices=["values", "social", "profile", "knowledge", "expert", "timeline",
                                "emotion", "decision", "body", "project"],
                       help="只在该维度内召回")
    ch_re.add_argument("--include-explicit-only", action="store_true",
                       help="包含 explicit_only 链首")
    ch_re.set_defaults(chain_func=cmd_chain_recall)
    ch_rb = ch_sub.add_parser("rebuild", help="重建引力/相关度缓存")
    ch_rb.set_defaults(chain_func=cmd_chain_rebuild)
    ch_pl = ch_sub.add_parser("pulse", help="手动添加脉线")
    ch_pl.add_argument("tail_a", help="链尾 A ID")
    ch_pl.add_argument("tail_b", help="链尾 B ID")
    ch_pl.set_defaults(chain_func=cmd_chain_pulse)
    ch_tl = ch_sub.add_parser("tails", help="列出所有链尾")
    ch_tl.add_argument("--notes", action="store_true", help="列出笔记链尾")
    ch_tl.add_argument("--limit", "-n", type=int, default=0, help="最多显示条数")
    ch_tl.set_defaults(chain_func=cmd_chain_tails)
    ch_rm = ch_sub.add_parser("remove", help="删除链尾（及关联边/引力/脉线），可顺带清理空链首")
    ch_rm.add_argument("tail_ids", nargs="+", help="要删除的链尾 ID")
    ch_rm.add_argument("--prune-heads", action="store_true",
                       help="删除后清理没有任何链尾的会话链首（带 领域:xx 别名的笔记链首保留）")
    ch_rm.set_defaults(chain_func=cmd_chain_remove)
    ch_im = ch_sub.add_parser("import-notes", help="知识笔记批量导入链图")
    ch_im.add_argument("--apply", action="store_true", help="执行导入（默认只预览）")
    ch_im.add_argument("--min-head-freq", type=int, default=0,
                       help="tag/domain 至少出现在 N 篇笔记才成为链首（默认 2）")
    ch_im.add_argument("--rebuild-only", action="store_true", help="只重建引力/相关度缓存")
    ch_im.add_argument("--json", action="store_true", help="输出 JSON 统计")
    ch_im.set_defaults(chain_func=cmd_chain_import_notes)

    # auto: autonomous agent (Claude Code mode)
    auto_p = subparsers.add_parser(
        "auto",
        help="自主代理模式：用自然语言对话，AI 自主读取/编写/修改文件、执行命令（类 Claude Code）",
    )
    auto_p.add_argument(
        "task",
        nargs="?",
        default=None,
        help="任务描述（不指定则进入交互式开发会话，可连续对话）",
    )
    auto_p.add_argument(
        "--yes", "-y",
        action="store_true",
        help="自动确认文件操作（跳过非 shell 操作的确认提示）",
    )
    auto_p.set_defaults(func=cmd_auto)

    # ------------------------------------------------------------------
    # session-extract — 会话三层提取
    # ------------------------------------------------------------------
    se = subparsers.add_parser(
        "session-extract",
        help="会话三层提取：会话记录层→尾链摘要层→云团节点层，调用 LLM 分析会话并生成结构化项目文档",
    )
    se.add_argument("--session-id", "-s", default=None, help="会话 ID（默认自动生成）")
    se.add_argument("--file", "-f", default=None, help="会话文本文件路径")
    se.add_argument("--text", "-t", default=None, help="直接传入原始会话文本")
    se.add_argument("--tier", default=None, help="模型层级 (fast/capable)")
    se.set_defaults(func=cmd_session_extract)

    # scaffold — 项目脚手架
    sc = subparsers.add_parser(
        "scaffold",
        help="项目脚手架：讨论项目并生成可运行的项目骨架代码",
    )
    sc.add_argument("--name", "-n", default="", help="项目名称")
    sc.add_argument("--desc", "-d", default="", help="项目描述")
    sc.add_argument("--tier", default=None, help="模型层级 (fast/capable)")
    sc.add_argument("--create", action="store_true", help="直接生成骨架（不询问）")
    sc.set_defaults(func=cmd_scaffold)

    # session-append — 追加一轮对话到会话日志
    sa = subparsers.add_parser(
        "session-append",
        help="追加一轮对话到当前会话日志（逐轮保存，供后续自动提取）",
    )
    sa.add_argument("--role", "-r", default="user", help="角色 (user/assistant)")
    sa.add_argument("--content", "-c", default=None, help="对话内容")
    sa.add_argument("--session-id", "-s", default=None, help="会话 ID（默认自动）")
    sa.set_defaults(func=cmd_session_append)

    # session-finish — 完结当前会话
    sf = subparsers.add_parser(
        "session-finish",
        help="完结当前会话：标记为待处理，等待 session-auto 批量提取",
    )
    sf.add_argument("--session-id", "-s", default=None, help="会话 ID（默认当前）")
    sf.set_defaults(func=cmd_session_finish)

    # session-handoff — 生成会话交接简报
    sh = subparsers.add_parser(
        "session-handoff",
        help="把指定会话压缩成交接简报，供下一个会话继承（称谓、风格要求、未完成事项）",
    )
    sh.add_argument("--session-id", "-s", default=None, help="会话 ID（默认当前）")
    sh.set_defaults(func=cmd_session_handoff)

    # session-export — 把会话日志导出成 Markdown
    sx = subparsers.add_parser(
        "session-export",
        help="把会话日志导出成 Markdown（默认写到桌面）",
    )
    sx.add_argument("--session-id", "-s", default=None,
                    help="会话 ID（默认最近修改的会话）")
    sx.add_argument("--output", "-o", default=None, help="输出文件路径（默认桌面）")
    sx.add_argument("--from", dest="from_time", default=None,
                    help="起始时间 HH:MM（按日志里的时间）")
    sx.add_argument("--to", dest="to_time", default=None,
                    help="结束时间 HH:MM")
    sx.add_argument("--grep", "-g", default=None,
                    help="只导出匹配该关键词的问答")
    sx.add_argument("--title", default=None, help="导出文件的标题")
    sx.set_defaults(func=cmd_session_export)

    # session-list — 列出最近的会话日志
    sl = subparsers.add_parser(
        "session-list",
        help="列出最近的会话日志（导出前挑会话用）",
    )
    sl.add_argument("--limit", "-n", type=int, default=20, help="最多显示多少条")
    sl.set_defaults(func=cmd_session_list)

    # experience — 工具失败经验层
    ex = subparsers.add_parser(
        "experience",
        help="工具失败经验层：按签名查看同类失败记录",
    )
    ex_sub = ex.add_subparsers(dest="experience_command")
    ex_list = ex_sub.add_parser("list", help="按签名列出失败记录")
    ex_list.add_argument("--limit", "-n", type=int, default=20, help="最多显示多少组")
    ex_sub.add_parser("stats", help="统计记录规模")
    ex_sub.add_parser("rules", help="列出已学到的规则")
    ex_eval = ex_sub.add_parser("eval", help="离线回放旧/新升降级判据")
    ex_eval.add_argument("--json", action="store_true", help="输出 JSON")
    ex_eval.add_argument("--apply", action="store_true",
                         help="把回放结果应用到规则状态（退役不复活）")
    ex_sub.add_parser("gaps", help="列出能力缺口（外部依赖缺失 / 无对应工具）")
    ex_sub.add_parser("migrate", help="重算历史签名（加入 error_code/路径族）并同步规则")
    ex_signals = ex_sub.add_parser("signals", help="列出低效信号（停摆/质量停滞/重复探测）")
    ex_signals.add_argument("--limit", "-n", type=int, default=20, help="最多显示多少条")
    ex_audit = ex_sub.add_parser("audit", help="经验库体检：发现垃圾/低质规则并给处理建议")
    ex_audit.add_argument("--json", action="store_true", help="输出 JSON")
    ex_audit.add_argument("--prune", action="store_true",
                          help="顺带清掉非真实来源事件和过期的已解决缺口")
    ex_repair = ex_sub.add_parser("repair", help="把反复复发的规则导出成待修复清单")
    ex_repair.add_argument("--threshold", type=int, default=3,
                           help="复发次数阈值，默认 3")
    ex_review = ex_sub.add_parser("review", help="立即跑一次经验抽象（默认只处理新失败）")
    ex_review.add_argument("--force", "-f", action="store_true", help="忽略时间窗和重试等待")
    ex_review.add_argument("--dry-run", action="store_true", help="只调用 LLM 预览，不落盘")
    ex_clear = ex_sub.add_parser("clear", help="清空记录")
    ex_clear.add_argument("--yes", "-y", action="store_true", help="确认清空")
    ex.set_defaults(func=cmd_experience)

    # memory-facts — 从会话抽取一行条事实写入 memory/
    mf = subparsers.add_parser(
        "memory-facts",
        help="从会话抽取长期事实，去重/取代后写入 memory/<主题>.md",
    )
    mf.add_argument("--session-id", "-s", default=None, help="会话 ID（默认当前）")
    mf.add_argument("--text", "-t", default=None, help="直接传入会话文本（优先于会话 ID）")
    mf.add_argument("--tier", default="fast", help="LLM 层级 (fast/capable)")
    mf.set_defaults(func=cmd_memory_facts)

    # memory-candidates — 列出 / 确认候选事实
    mcd = subparsers.add_parser(
        "memory-candidates",
        help="列出候选事实（不参与召回）；--confirm ID 或 --all 转正",
    )
    mcd.add_argument("--confirm", default=None, help="要转正的候选 ID（逗号分隔）")
    mcd.add_argument("--all", action="store_true", help="确认全部候选")
    mcd.set_defaults(func=cmd_memory_candidates)

    # memory-maintain — 每日维护：压缩、清理超期 task、统计 overdue
    mm = subparsers.add_parser(
        "memory-maintain",
        help="每日维护：压缩同主题条目、清理超期 task、统计逾期承诺",
    )
    mm.set_defaults(func=cmd_memory_maintain)

    # memory-commitments — 列出 / 关闭承诺
    mc = subparsers.add_parser(
        "memory-commitments",
        help="列出承诺；--done / --drop 关闭指定承诺",
    )
    mc.add_argument("--done", default=None, help="标记完成的承诺 ID")
    mc.add_argument("--drop", default=None, help="作废的承诺 ID")
    mc.add_argument("--prune", action="store_true",
                    help="作废 junk 承诺与逾期过久的陈旧承诺")
    mc.add_argument("--prune-days", type=int, default=None,
                    help="--prune 时逾期超过多少天算 stale（默认 21）")
    mc.set_defaults(func=cmd_memory_commitments)

    # session-auto — 自动处理待处理会话
    sau = subparsers.add_parser(
        "session-auto",
        help="自动处理所有待处理的会话日志（用于 schtasks 定时任务）",
    )
    sau.add_argument("--tier", default=None, help="模型层级 (fast/capable)")
    sau.add_argument("--keep", action="store_true", help="处理后保留原始日志（默认删除）")
    sau.set_defaults(func=cmd_session_auto)

    # session-import — 导入外部会话记录（第三方会话记录/ 等）
    si = subparsers.add_parser(
        "session-import",
        help="把外部会话记录转成待处理会话日志（之后用 session-auto 提取）",
    )
    si.add_argument("path", help="会话记录文件或目录（如 第三方会话记录/）")
    si.add_argument("--session-id", "-s", default=None,
                    help="会话 ID（只导入单个文件时生效，默认 import_<文件名>）")
    si.add_argument("--extract", action="store_true",
                    help="导入后立刻三层提取（等价于再跑一次 session-auto）")
    si.add_argument("--tier", default=None, help="提取用模型层级 (fast/capable)")
    si.add_argument("--keep", action="store_true",
                    help="提取后保留原始日志（默认删除）")
    si.set_defaults(func=cmd_session_import)

    # session-discover — 自动扫描本机 agent 会话（Claude Code / CodeBuddy / Codex）
    sdisc = subparsers.add_parser(
        "session-discover",
        help="扫描本机 agent 会话文件，自动收进待处理队列并记录 token/cache 用量",
    )
    sdisc.add_argument("--dry-run", action="store_true",
                       help="只列出可导入的会话，不写待处理日志/状态/用量")
    sdisc.add_argument("--no-spawn", action="store_true",
                       help="只导入待处理日志，不后台启动 session-auto 提取")
    sdisc.add_argument("--tier", default=None, help="提取用模型层级 (fast/capable)")
    sdisc.add_argument("--days", type=int, default=None,
                       help="回看天数（按文件最后修改时间，默认取配置 3 天）")
    sdisc.add_argument("--all", action="store_true",
                       help="忽略回看天数限制，扫描全部历史会话")
    sdisc.add_argument("--idle-minutes", type=int, default=None,
                       help="文件安静多久才算会话已结束（默认取配置 10 分钟）")
    sdisc.add_argument("--agent", action="append", default=None,
                       help="只扫描指定 agent（claude-code/codebuddy/workbuddy/codex，可重复）")
    sdisc.add_argument("--home", default=None,
                       help="覆盖用户主目录（调试用）")
    sdisc.set_defaults(func=cmd_session_discover)

    # ------------------------------------------------------------------
    # authorize / permission / claw — 脑-手闭环命令 (Phase 3)
    # ------------------------------------------------------------------
    ac = subparsers.add_parser("authorize", help="授权 LocalClaw 设备控制")
    ac.add_argument("scope", nargs="?", default="claw", help="授权范围（claw）")
    ac.set_defaults(func=cmd_authorize)

    perm_p = subparsers.add_parser("permission", help="设置 LocalClaw 权限级别")
    perm_p.add_argument("level", nargs="?", choices=["readonly", "confirmed", "autonomous"],
                        default=None, help="权限级别")
    perm_p.set_defaults(func=cmd_permission)

    ws_p = subparsers.add_parser("workspace", help="查看或设置 AI 工具的工作区根目录")
    ws_sub = ws_p.add_subparsers(dest="workspace_command", help="workspace 子命令")
    ws_show = ws_sub.add_parser("show", help="显示当前工作区")
    ws_show.set_defaults(workspace_func=cmd_workspace)
    ws_set = ws_sub.add_parser("set", help="设置工作区（传 default 恢复默认）")
    ws_set.add_argument("path", help="目录路径，或 default 恢复默认 workspace/")
    ws_set.set_defaults(workspace_func=cmd_workspace)

    claw_p = subparsers.add_parser("claw", help="LocalClaw 设备控制管理")
    claw_sub = claw_p.add_subparsers(dest="claw_command", help="claw 子命令")
    claw_st = claw_sub.add_parser("status", help="查看 LocalClaw 状态")
    claw_st.set_defaults(claw_func=cmd_claw_status)
    claw_lg = claw_sub.add_parser("log", help="查看最近操作日志")
    claw_lg.add_argument("--limit", "-n", type=int, default=10, help="显示条数")
    claw_lg.set_defaults(claw_func=cmd_claw_log)

    # ------------------------------------------------------------------
    # claude — Claude Code 集成命令
    # ------------------------------------------------------------------
    claude_p = subparsers.add_parser(
        "claude",
        help="Claude Code 集成：初始化/完成会话、生成上下文、管理偏好",
    )
    claude_sub = claude_p.add_subparsers(dest="claude_command", help="claude 子命令")

    ci = claude_sub.add_parser("init", help="初始化新会话（创建会话 ID 和日志文件）")
    ci.add_argument("--name", "-n", default=None, help="可选会话名称/主题")
    ci.add_argument("--project", "-p", default=None, help="关联项目名")
    ci.set_defaults(claude_func=cmd_claude_init)

    cc = claude_sub.add_parser("context", help="为查询生成链图+知识笔记上下文")
    cc.add_argument("query", help="要检索上下文的查询文本")
    cc.add_argument("--top-k", "-k", type=int, default=5, help="链尾返回条数")
    cc.add_argument("--format", "-f", choices=["prompt", "json", "brief"], default="brief", help="输出格式")
    cc.add_argument("--cloud", action="store_true", help="同时检索知识笔记")
    cc.add_argument("--dimension", "-d", default=None,
                    choices=["values", "social", "profile", "knowledge", "expert", "timeline",
                             "emotion", "decision", "body", "project"],
                    help="只在该维度内召回")
    cc.add_argument("--include-explicit-only", action="store_true",
                    help="包含 explicit_only 链首")
    cc.set_defaults(claude_func=cmd_claude_context)

    cf = claude_sub.add_parser("finish", help="完成当前会话：三层提取 + 链图更新")
    cf.add_argument("--session-id", "-s", default=None, help="会话 ID（默认自动检测）")
    cf.add_argument("--tier", default=None, help="LLM 层级 (fast/capable)")
    cf.set_defaults(claude_func=cmd_claude_finish)

    cs = claude_sub.add_parser("status", help="显示当前会话状态")
    cs.set_defaults(claude_func=cmd_claude_status)

    cp = claude_sub.add_parser("prefs", help="读取或更新用户偏好")
    cp.add_argument("--read", action="store_true", help="读取当前偏好")
    cp.add_argument("--update", nargs="*", help="更新 key=value 对（可多个）")
    cp.set_defaults(claude_func=cmd_claude_prefs)

    # ------------------------------------------------------------------
    # proactive — 主动式智能（日程 / 天气 / 信息聚合）
    # ------------------------------------------------------------------
    pro = subparsers.add_parser(
        "proactive",
        help="主动式智能：日程提醒、行程天气预警、关注信息聚合",
    )
    pro_sub = pro.add_subparsers(dest="proactive_command", help="proactive 子命令")

    pro_d = pro_sub.add_parser("daemon", help="常驻运行（每 60 秒一轮）")
    pro_d.add_argument("--interval", type=int, default=60, help="循环间隔秒")
    pro_d.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    pro_d.set_defaults(func=cmd_proactive)

    pro_t = pro_sub.add_parser("tick", help="跑一轮")
    pro_t.add_argument("--at", default=None, help="指定时刻 ISO（调试）")
    pro_t.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    pro_t.set_defaults(func=cmd_proactive)

    pro_s = pro_sub.add_parser("status", help="查看队列、配额与静默状态")
    pro_s.set_defaults(func=cmd_proactive)

    pro_e = pro_sub.add_parser("events", help="列出未来日程")
    pro_e.add_argument("--days", type=int, default=14, help="向后看几天")
    pro_e.add_argument("--json", action="store_true", help="JSON 输出")
    pro_e.set_defaults(func=cmd_proactive)

    pro_c = pro_sub.add_parser("closeout", help="结束前一天的会话并自动提取")
    pro_c.add_argument("--dry-run", action="store_true", help="只列出要结束的会话")
    pro_c.add_argument("--no-spawn", action="store_true",
                       help="只移到 pending，不启动提取")
    pro_c.add_argument("--at", default=None, help="指定时刻 ISO（调试）")
    pro_c.set_defaults(func=cmd_proactive)

    pro_w = pro_sub.add_parser("weather", help="跑一轮天气巡检")
    pro_w.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    pro_w.set_defaults(func=cmd_proactive)

    pro_f = pro_sub.add_parser("watch", help="跑一轮信息源扫描")
    pro_f.add_argument("--source", default=None, help="只扫指定信息源")
    pro_f.add_argument("--dry-run", action="store_true", help="不写状态、不投递")
    pro_f.set_defaults(func=cmd_proactive)

    pro_i = pro_sub.add_parser("interest", help="查看/重建推送兴趣画像")
    pro_i.add_argument("--rebuild", action="store_true", help="强制重建")
    pro_i.add_argument("--json", action="store_true", help="JSON 输出")
    pro_i.set_defaults(func=cmd_proactive)

    pro_o = pro_sub.add_parser("outbox", help="查看待发消息")
    pro_o.add_argument("--include-shadow", action="store_true",
                       help="包含演练模式的消息")
    pro_o.set_defaults(func=cmd_proactive)

    pro_a = pro_sub.add_parser("ack", help="标记某通道已投递")
    pro_a.add_argument("id", help="消息 ID")
    pro_a.add_argument("--channel", default="wecom",
                       choices=["wecom", "desktop"], help="通道")
    pro_a.set_defaults(func=cmd_proactive)

    pro_m = pro_sub.add_parser("mute", help="静音某个去重 key 前缀")
    pro_m.add_argument("key", help="key 或前缀，如 evt: / weather:")
    pro_m.add_argument("--hours", type=float, default=24, help="静音小时数")
    pro_m.set_defaults(func=cmd_proactive)

    pro_add = pro_sub.add_parser("add", help="手动添加一条日程")
    pro_add.add_argument("--title", "-t", required=True, help="事件名")
    pro_add.add_argument("--date", "-d", required=True, help="YYYY-MM-DD")
    pro_add.add_argument("--time", default=None, help="HH:MM，不填为全天")
    pro_add.add_argument("--place", default="", help="地点")
    pro_add.add_argument("--city", default="", help="城市")
    pro_add.add_argument("--confidence", type=float, default=0.99, help="置信度")
    pro_add.set_defaults(func=cmd_proactive)

    pro_p = pro_sub.add_parser("parse", help="只解析不落库（调试）")
    pro_p.add_argument("message", help="要解析的一句话")
    pro_p.set_defaults(func=cmd_proactive)

    # ------------------------------------------------------------------
    # drive — 内驱力与节拍（docs/drive-beat-plan.md）
    # ------------------------------------------------------------------
    drv = subparsers.add_parser(
        "drive", help="内驱力：记忆投影出权重，节拍驱动自主行为")
    drv_sub = drv.add_subparsers(dest="drive_command", help="drive 子命令")

    d_snap = drv_sub.add_parser("snapshot", help="查看当前内驱力快照")
    d_snap.add_argument("--json", action="store_true", help="JSON 输出")
    d_snap.set_defaults(func=cmd_drive)

    d_show = drv_sub.add_parser("show", help="查看单项详情（对象文本或 id）")
    d_show.add_argument("target")
    d_show.set_defaults(func=cmd_drive)

    for _name, _help in (("boost", "手动加权"), ("suppress", "手动降档"),
                         ("pin", "冻结不衰减"), ("mute", "静默回避")):
        _p = drv_sub.add_parser(_name, help=_help)
        _p.add_argument("target", help="对象文本")
        _p.add_argument("--value", type=float, default=None, help="强度（0~1）")
        _p.add_argument("--days", type=float, default=None, help="持续天数")
        _p.add_argument("--note", default="", help="备注")
        _p.set_defaults(func=cmd_drive)

    d_ov = drv_sub.add_parser("overrides", help="列出手动 override")
    d_ov.set_defaults(func=cmd_drive)

    d_cl = drv_sub.add_parser("clear", help="清除某个 override")
    d_cl.add_argument("target")
    d_cl.set_defaults(func=cmd_drive)

    d_pr = drv_sub.add_parser("propose", help="查看这一拍的候选动作")
    d_pr.set_defaults(func=cmd_drive)

    d_bt = drv_sub.add_parser("beats", help="读节拍日志")
    d_bt.add_argument("--limit", type=int, default=20)
    d_bt.add_argument("--json", action="store_true")
    d_bt.set_defaults(func=cmd_drive)

    d_tk = drv_sub.add_parser("tick", help="跑一拍")
    d_tk.add_argument("--dry-run", action="store_true", help="强制 observe 模式")
    d_tk.set_defaults(func=cmd_drive)

    d_dm = drv_sub.add_parser("daemon", help="常驻节拍")
    d_dm.add_argument("--interval", type=float, default=30, help="轮询间隔秒")
    d_dm.add_argument("--dry-run", action="store_true", help="只 observe 不投递")
    d_dm.set_defaults(func=cmd_drive)

    d_st = drv_sub.add_parser("status", help="内驱力与节拍状态")
    d_st.set_defaults(func=cmd_drive)

    # ------------------------------------------------------------------
    # worker — 空闲后台工作者（自主调研 / 整理）
    # ------------------------------------------------------------------
    wk = subparsers.add_parser(
        "worker",
        help="空闲后台工作者：自主搜索、阅读并写研究笔记",
    )
    wk_sub = wk.add_subparsers(dest="worker_command", help="worker 子命令")

    wk_s = wk_sub.add_parser("status", help="查看任务池、预算与最近结果")
    wk_s.add_argument("--json", action="store_true", help="JSON 输出")
    wk_s.set_defaults(func=cmd_worker)

    wk_l = wk_sub.add_parser("list", help="列出任务")
    wk_l.add_argument("--status", default=None,
                      choices=["queued", "running", "done", "needs_review",
                               "failed", "cancelled"], help="按状态筛选")
    wk_l.add_argument("--json", action="store_true", help="JSON 输出")
    wk_l.set_defaults(func=cmd_worker)

    wk_a = wk_sub.add_parser("add", help="手工添加一个调研/整理任务")
    wk_a.add_argument("title", nargs="+", help="任务标题")
    wk_a.add_argument("--goal", default="", help="更具体的目标说明")
    wk_a.add_argument("--kind", default="research",
                      choices=["research", "organize", "maintain"])
    wk_a.add_argument("--priority", type=int, default=50)
    wk_a.add_argument("--json", action="store_true", help="JSON 输出")
    wk_a.set_defaults(func=cmd_worker)

    wk_scan = wk_sub.add_parser("scan", help="只扫描信号生成任务，不执行")
    wk_scan.add_argument("--dry-run", action="store_true", help="只列出候选，不写任务")
    wk_scan.set_defaults(func=cmd_worker)

    wk_r = wk_sub.add_parser("run", help="立即跑一轮（默认受空闲门控限制）")
    wk_r.add_argument("task_id", nargs="?", default=None, help="只跑指定任务")
    wk_r.add_argument("--dry-run", action="store_true", help="只检查门控不执行")
    wk_r.add_argument("--force", action="store_true", help="忽略门控立即执行")
    wk_r.add_argument("--no-generate", action="store_true", help="本轮不扫描新任务")
    wk_r.add_argument("--json", action="store_true", help="JSON 输出")
    wk_r.set_defaults(func=cmd_worker)

    wk_acc = wk_sub.add_parser("accept", help="确认待审草稿：移入 知识/研究/ 并挂链图")
    wk_acc.add_argument("task_id")
    wk_acc.set_defaults(func=cmd_worker)

    wk_dis = wk_sub.add_parser("dismiss", help="丢弃待审结果并降低来源权重")
    wk_dis.add_argument("task_id")
    wk_dis.add_argument("--note", default="")
    wk_dis.set_defaults(func=cmd_worker)

    wk_fb = wk_sub.add_parser("feedback", help="反馈结果好坏（调整来源优先级）")
    wk_fb.add_argument("task_id")
    wk_fb.add_argument("vote", choices=["up", "down"])
    wk_fb.add_argument("--note", default="")
    wk_fb.set_defaults(func=cmd_worker)

    wk_pause = wk_sub.add_parser("pause", help="暂停后台工作者")
    wk_pause.set_defaults(func=cmd_worker)

    wk_resume = wk_sub.add_parser("resume", help="恢复后台工作者")
    wk_resume.set_defaults(func=cmd_worker)

    wk_cfg = wk_sub.add_parser("config", help="查看或保存工作者配置（JSON）")
    wk_cfg.add_argument("--json", default=None, help='要保存的配置 JSON，如 \'{"enabled":true}\'')
    wk_cfg.set_defaults(func=cmd_worker)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Determine vault directory: CORTEXIA_HOME (installed) or script location (source)
    vault_dir = VAULT_DIR

    # Project sub-command dispatch
    if args.command == "project":
        if hasattr(args, "project_func"):
            args.project_func(args, vault_dir)
        else:
            proj.print_help()
        return

    # Chain sub-command dispatch (取代旧云团)
    if args.command == "chain":
        if hasattr(args, "chain_func"):
            args.chain_func(args, vault_dir)
        else:
            ch.print_help()
        return

    # Academic sub-command dispatch
    if args.command == "academic":
        if hasattr(args, "academic_func"):
            args.academic_func(args, vault_dir)
        else:
            aca.print_help()
        return

    # Graph sub-command dispatch
    if args.command == "graph":
        if hasattr(args, "graph_func"):
            args.graph_func(args, vault_dir)
        else:
            gp.print_help()
        return

    # Changelog sub-command dispatch
    if args.command == "changelog":
        if hasattr(args, "changelog_func"):
            args.changelog_func(args, vault_dir)
        else:
            chl.print_help()
        return

    # Claw sub-command dispatch
    if args.command == "claw":
        if hasattr(args, "claw_func"):
            args.claw_func(args, vault_dir)
        else:
            claw_p.print_help()
        return

    # Workspace sub-command dispatch
    if args.command == "workspace":
        if hasattr(args, "workspace_func"):
            args.workspace_func(args, vault_dir)
        else:
            ws_p.print_help()
        return

    # Skill sub-command dispatch
    if args.command == "skill":
        if hasattr(args, "func"):
            args.func(args, vault_dir)
        else:
            sk.print_help()
        return

    # Claude Code sub-command dispatch
    if args.command == "claude":
        if hasattr(args, "claude_func"):
            args.claude_func(args, vault_dir)
        else:
            claude_p.print_help()
        return

    args.func(args, vault_dir)


if __name__ == "__main__":
    main()
