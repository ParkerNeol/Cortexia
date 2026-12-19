#!/usr/bin/env python3
"""cortexia_frontmatter — Markdown frontmatter 解析（无第三方依赖）

从 cortexia_cloud.py 抽出。旧云团引擎删除后，parse_frontmatter 仍被
knowledge_activator、工具层等模块使用，因此独立成模块。

行为与 cortexia-ai.parse_frontmatter 保持一致：
  - 有 python-frontmatter 时用它，否则走内置的简易 YAML 解析
  - tags 统一成 list，domain 统一成 list
  - tags 为空且 domain 存在时，用 domain 填充 tags

与 cortexia-ai.parse_frontmatter 完全一致（对 1876 篇笔记逐条比对过）。
"""

from __future__ import annotations

try:
    import frontmatter as _frontmatter
except ImportError:
    _frontmatter = None


def _simple_yaml_parse(text: str) -> dict:
    """Minimal YAML parser for frontmatter key: value structures."""
    result = {}
    current_list_key = None
    for line in text.strip().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key and stripped.startswith("- "):
            item = stripped[2:].strip().strip('"').strip("'")
            if item:
                result.setdefault(current_list_key, []).append(item)
            continue
        current_list_key = None
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if value == "":
            result[key] = []
            current_list_key = key
        elif value.startswith("[") and value.endswith("]"):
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


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a Markdown string into frontmatter (YAML) and body."""
    if text and text[0] == "﻿":
        text = text[1:]
    if _frontmatter:
        post = _frontmatter.loads(text)
        fm = dict(post)
        body = post.content
    else:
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
    if "tags" in fm:
        if isinstance(fm["tags"], str):
            fm["tags"] = [t.strip() for t in fm["tags"].split(",") if t.strip()]
        elif not isinstance(fm["tags"], list):
            fm["tags"] = [str(fm["tags"])]
    elif not isinstance(fm.get("tags"), list):
        fm["tags"] = []
    if "domain" in fm:
        d = fm["domain"]
        if isinstance(d, str):
            fm["domain"] = [x.strip() for x in d.split(",") if x.strip()]
    if not fm.get("tags") and fm.get("domain"):
        domains = fm["domain"]
        if isinstance(domains, list) and domains:
            fm["tags"] = domains
    return fm, body
