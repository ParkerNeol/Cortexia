#!/usr/bin/env python3
"""cortexia_llm_content — LLM 消息内容格式转换

内部统一用 OpenAI 风格的 content parts：
    [{"type": "text", "text": "..."},
     {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}]

发给 Anthropic 协议时转成 image block；发给 OpenAI 兼容后端时原样使用。
字符串 content 保持兼容，所有旧调用不受影响。
"""

from __future__ import annotations

import json

# 粗略估算一张图在上下文里占的等价字符数，用于压缩预算，不用于计费
IMAGE_TOKEN_ESTIMATE = 300


def backend_supports_vision(backend: dict) -> bool:
    """后端是否声明了视觉能力。认 supports_vision=true 或 capabilities 含 vision。"""
    if not isinstance(backend, dict):
        return False
    if backend.get("supports_vision") is True:
        return True
    caps = backend.get("capabilities")
    if isinstance(caps, (list, tuple, set)):
        return "vision" in caps
    return False


def content_to_text(content) -> str:
    """把 content 压成纯文本，用于计量、日志和摘要。图片只留标记，不带 base64。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                kind = part.get("type")
                if kind == "text":
                    parts.append(str(part.get("text") or ""))
                elif kind == "image_url":
                    parts.append("[图片]")
                else:
                    parts.append(json.dumps(part, ensure_ascii=False))
            else:
                parts.append(str(part))
        return "\n".join(item for item in parts if item)
    return "" if content is None else str(content)


def content_chars(content) -> int:
    """估算 content 的上下文占用。图片按固定值计，避免 base64 撑爆预算。"""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                kind = part.get("type")
                if kind == "text":
                    total += len(str(part.get("text") or ""))
                elif kind == "image_url":
                    total += IMAGE_TOKEN_ESTIMATE
                else:
                    total += len(json.dumps(part, ensure_ascii=False))
            else:
                total += len(str(part))
        return total
    return len(str(content)) if content is not None else 0


def to_anthropic_content(content):
    """OpenAI 风格 content parts → Anthropic content blocks。字符串原样返回。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return content_to_text(content)

    blocks: list[dict] = []
    for part in content:
        if not isinstance(part, dict):
            blocks.append({"type": "text", "text": str(part)})
            continue
        kind = part.get("type")
        if kind == "text":
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else ""
            if isinstance(url, str) and url.startswith("data:"):
                header, _, data = url.partition(",")
                media = header[5:].split(";")[0] or "image/jpeg"
                if data:
                    blocks.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media,
                            "data": data,
                        },
                    })
        else:
            blocks.append({"type": "text", "text": json.dumps(part, ensure_ascii=False)})
    return blocks


def has_image(content) -> bool:
    """content 里是否带图像输入。"""
    if not isinstance(content, list):
        return False
    return any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for part in content
    )
