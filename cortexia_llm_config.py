#!/usr/bin/env python3
"""cortexia_llm_config — 供应商多 API 格式的统一解析。

一个供应商（一个 key）可以同时有多个 API 格式：同一个 xunfei key 下既有
anthropic 对话端点，又有 OpenAI 兼容的 /v1 端点（embeddings 只能走后者）。
配置结构：

    {"name": "xunfei", "api_key": "...",
     "apis": [{"id": "chat", "type": "anthropic", "endpoint": "...",
               "auth_header": "x-api-key", "auth_prefix": ""},
              {"id": "openai", "type": "openai_compat", "endpoint": ".../v1",
               "auth_header": "Authorization", "auth_prefix": "Bearer "}],
     "models": [{"id": "spark-x2.5-4b", "api": "chat", "tier": "fast"},
                {"id": "xop3qwen8bembedding", "api": "openai",
                 "tier": "embedding", "kind": "embedding"}]}

旧配置没有 apis 字段时，按 endpoint/type/auth 合成一条默认 api，
模型没写 api 就用第一条，保证升级不破坏现有后端。
"""

from __future__ import annotations

SUPPORTED_TYPES = ("openai", "openai_compat", "anthropic")

# 模型模态：设置页下拉的 7 个选项，存进模型的 modality 字段。
# 旧配置没有 modality 时由 supports_image / multimodal / kind 推导。
MODALITIES = (
    "multimodal",      # 多模态
    "text",            # 纯文本
    "image_understand",  # 图像（理解）
    "image_generate",    # 图像（生成）
    "image_both",        # 图像（理解+生成）
    "decision",        # 决策
    "embedding",       # 向量
)

MODALITY_LABELS = {
    "multimodal": "多模态",
    "text": "纯文本",
    "image_understand": "图像（理解）",
    "image_generate": "图像（生成）",
    "image_both": "图像（理解+生成）",
    "decision": "决策",
    "embedding": "向量",
}

# 每种模态能胜任的操作要求：vision=需要看图，chat=对话/推理，embedding=向量
MODALITY_CAPABILITIES = {
    "multimodal": {"chat", "vision"},
    "text": {"chat"},
    "image_understand": {"chat", "vision"},
    "image_generate": {"chat", "image_generate"},
    "image_both": {"chat", "vision", "image_generate"},
    "decision": {"chat"},
    "embedding": {"embedding"},
}


def norm_modality(value) -> str:
    kind = str(value or "").strip().lower()
    return kind if kind in MODALITIES else ""


def model_modality(model: dict) -> str:
    """模型的模态。显式 modality 优先；旧配置按 kind / supports_image / multimodal 推导。"""
    if not isinstance(model, dict):
        return "text"
    explicit = norm_modality(model.get("modality"))
    if explicit:
        return explicit
    if model_kind(model) == "embedding":
        return "embedding"
    if model.get("supports_image") is True or model.get("supports_vision") is True:
        return "multimodal"
    if model.get("multimodal") is True:
        return "multimodal"
    return "text"


def modality_supports(modality: str, requirement: str) -> bool:
    """模态是否满足操作要求。requirement 空 / chat 时任何对话模型都行。"""
    req = str(requirement or "").strip().lower()
    if not req:
        return True
    caps = MODALITY_CAPABILITIES.get(norm_modality(modality) or "text", {"chat"})
    if req == "chat":
        return "chat" in caps
    return req in caps


def norm_type(value) -> str:
    kind = str(value or "").strip().lower()
    return kind if kind in SUPPORTED_TYPES else "openai_compat"


def _auth_defaults(api_type: str) -> tuple[str, str]:
    if api_type == "anthropic":
        return "x-api-key", ""
    return "Authorization", "Bearer "


def _auth_for(item: dict, api_type: str) -> tuple[str, str]:
    header = str(item.get("auth_header") or "").strip()
    default_header, default_prefix = _auth_defaults(api_type)
    header = header or default_header
    if "auth_prefix" in item:
        prefix = item.get("auth_prefix")
        prefix = "" if prefix is None else str(prefix)
    else:
        prefix = ("Bearer " if header.lower() == "authorization" else "")
    return header, prefix


def normalize_apis(provider: dict) -> list[dict]:
    """返回规范化的 API 格式列表。永远返回列表，可能为空（没有 endpoint）。"""
    if not isinstance(provider, dict):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    raw = provider.get("apis")
    if isinstance(raw, list):
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                continue
            endpoint = str(item.get("endpoint") or item.get("url") or "").strip()
            if not endpoint:
                continue
            api_type = norm_type(item.get("type") or provider.get("type"))
            api_id = str(item.get("id") or item.get("name")
                         or f"api{index + 1}").strip() or f"api{index + 1}"
            if api_id in seen:
                api_id = f"{api_id}-{index + 1}"
            seen.add(api_id)
            header, prefix = _auth_for(item, api_type)
            out.append({
                "id": api_id,
                "label": str(item.get("label") or item.get("note") or ""),
                "type": api_type,
                "endpoint": endpoint,
                "auth_header": header,
                "auth_prefix": prefix,
            })
    if out:
        return out

    endpoint = str(provider.get("endpoint") or "").strip()
    if not endpoint:
        return []
    api_type = norm_type(provider.get("type"))
    header, prefix = _auth_for(provider, api_type)
    return [{
        "id": "default",
        "label": "默认",
        "type": api_type,
        "endpoint": endpoint,
        "auth_header": header,
        "auth_prefix": prefix,
    }]


def resolve_api(provider: dict, model: dict | None = None) -> dict:
    """按模型的 api 字段找 API 格式；找不到就退回第一条，找不到任何返回 {}。"""
    apis = normalize_apis(provider)
    if not apis:
        return {}
    wanted = ""
    if isinstance(model, dict):
        wanted = str(model.get("api") or model.get("api_id") or "").strip()
    if wanted:
        for api in apis:
            if api["id"] == wanted:
                return api
    return apis[0]


def model_kind(model: dict) -> str:
    """chat / embedding。tier=embedding 也认，兼容旧配置。"""
    if not isinstance(model, dict):
        return "chat"
    kind = str(model.get("kind") or "").strip().lower()
    if kind in ("embedding", "embed"):
        return "embedding"
    if str(model.get("tier") or "").strip().lower() == "embedding":
        return "embedding"
    return "chat"


def migrate_provider(provider: dict) -> dict:
    """把单个供应商写成显式 apis + 每个模型的 api 字段（设置页保存时用）。

    已有 apis 的只补 id；没有的从 endpoint/type/auth 合成一条，模型原来
    写的 type 覆盖合并进去（同协议才能合并，否则各建一条）。
    """
    if not isinstance(provider, dict):
        return provider
    copy = dict(provider)
    apis = normalize_apis(copy)
    legacy_type = norm_type(copy.get("type"))
    models = copy.get("models")
    model_list = [m for m in models if isinstance(m, dict)] if isinstance(models, list) else []
    by_api_id = {api["id"]: api for api in apis}

    for model in model_list:
        api_id = str(model.get("api") or "").strip()
        if api_id and api_id in by_api_id:
            continue
        override = norm_type(model.get("type")) if model.get("type") else legacy_type
        if len(apis) == 1 and override == apis[0]["type"]:
            model["api"] = apis[0]["id"]
            continue
        match = next((api for api in apis if api["type"] == override), None)
        if match is not None:
            model["api"] = match["id"]
            continue
        # 模型声明的协议在供应商 apis 里没有：以它为准新建一条
        new_id = f"{override}"
        suffix = 1
        while new_id in by_api_id:
            suffix += 1
            new_id = f"{override}-{suffix}"
        api = dict(apis[0])
        api.update({"id": new_id, "type": override})
        header, prefix = _auth_defaults(override)
        api["auth_header"], api["auth_prefix"] = header, prefix
        apis.append(api)
        by_api_id[new_id] = api
        model["api"] = new_id

    copy["apis"] = apis
    if model_list:
        copy["models"] = model_list
    return copy
