#!/usr/bin/env python3
"""cortexia_hubs — 记忆分面（簇）的 LLM 分类器

簇是"生活面"：身体、形象、情感、学业、技术、生活这类粗粒度语境节点。
这里不写任何关键词表，分类全部交给 LLM；簇清单本身是数据，存在
.cortexia/hubs.json 里，随记忆增长，可人工审阅和回滚。

失败语义：LLM 不可用/输出不合法时返回空，调用方把记忆记为"未分类"，
由维护脚本暴露出来，不静默硬塞。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
STORE_PATH = VAULT_DIR / ".cortexia" / "hubs.json"
CACHE_PATH = VAULT_DIR / ".cortexia" / "hubs_cache.json"

MAX_HUBS_PER_ITEM = 2
CACHE_TTL_SECONDS = 30 * 24 * 3600
# 改了提示词或分类语义就加一，旧缓存自动失效
CLASSIFIER_VERSION = 3

SYSTEM_ITEMS = """你是记忆归档员。给你一批记忆条目和已有的"生活面"清单，为每条选 1-2 个最贴切的生活面。

规则：
- 生活面是粗粒度的，全库通常只有 6-10 个；不要按单个项目或细分话题造面。
- 优先使用已有生活面；意思相同就用已有名字，不要造近义词。
- 已有面都不合适时，才提出一个新面。名字用 2-4 个字的名词（如 财务、学业、社交）。
- 一条记忆最多 2 个面，选最贴切的不要求覆盖全部细节。
- 只输出 JSON，不要解释。
格式：{"new_hubs":[{"name":"财务","description":"收支、预算、消费"}],"items":[{"id":1,"hubs":["身体"]}]}
没有新面时 new_hubs 是空数组。"""

SYSTEM_QUERY = """你是记忆检索器。给定用户查询和已有生活面清单，选出与查询相关的生活面。
- 最多 2 个，只能从已有生活面里选。
- 查询没有明确生活面时输出空数组，不要凑数。
只输出 JSON：{"hubs":["身体"]}"""

SYSTEM_NORMALIZE = """你是记忆分类管理员。给定生活面清单，把同义或上下位关系的面合并成更通用的规范名。

规则：
- 目标是全库保持在 6-10 个粗粒度生活面，太细的合并到上位面。
- 只合并确实同属一类的（护肤美容/身体护理 → 形象 或 健康），不要硬合并无关的面。
- 规范名优先用清单里已有的、最简洁的名字；必要时起一个更通用的新名字。
- 被合并的旧名要出现在 map 里。
- 只输出 JSON：{"map":{"旧名":"规范名"},"hubs":[{"name":"身体","description":"..."}]}
没有需要合并的项时 map 为空对象，hubs 原样返回。"""


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def load_store() -> dict:
    data = _read_json(STORE_PATH, {})
    if not isinstance(data, dict):
        return {"version": 1, "hubs": []}
    hubs = data.get("hubs")
    if not isinstance(hubs, list):
        hubs = []
    cleaned = []
    seen = set()
    for h in hubs:
        if isinstance(h, dict):
            name = str(h.get("name") or "").strip()
            desc = str(h.get("description") or "").strip()
        elif isinstance(h, str):
            name, desc = h.strip(), ""
        else:
            continue
        if name and name not in seen:
            seen.add(name)
            cleaned.append({"name": name, "description": desc})
    return {"version": 1, "hubs": cleaned, "updated_at": data.get("updated_at", "")}


def save_store(store: dict) -> None:
    store = dict(store or {})
    store["version"] = 1
    store["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_json(STORE_PATH, store)


def hub_names(store: dict | None = None) -> list[str]:
    store = store if store is not None else load_store()
    return [h["name"] for h in store.get("hubs", []) if h.get("name")]


def _add_hub(store: dict, name: str, description: str = "") -> None:
    name = (name or "").strip()
    if not name:
        return
    for h in store.setdefault("hubs", []):
        if h.get("name") == name:
            if description and not h.get("description"):
                h["description"] = description
            return
    store["hubs"].append({"name": name, "description": description})


# ---------------------------------------------------------------------------
# 缓存：同样的文本不重复调 LLM（评测也要可复现）
# ---------------------------------------------------------------------------

def _cache_key(prefix: str, text: str) -> str:
    digest = hashlib.sha1((text or "").encode("utf-8")).hexdigest()
    return f"{prefix}:v{CLASSIFIER_VERSION}:{digest}"


def _cache_get(key: str):
    cache = _read_json(CACHE_PATH, {})
    row = cache.get(key) if isinstance(cache, dict) else None
    if not isinstance(row, dict):
        return None
    if time.time() - float(row.get("at") or 0) > CACHE_TTL_SECONDS:
        return None
    return row.get("value")


def _cache_set(key: str, value) -> None:
    cache = _read_json(CACHE_PATH, {})
    if not isinstance(cache, dict):
        cache = {}
    cache[key] = {"at": time.time(), "value": value}
    _write_json(CACHE_PATH, cache)


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------

def _valid_names(raw, allowed: set[str] | None) -> list[str]:
    out: list[str] = []
    for name in raw if isinstance(raw, list) else []:
        name = str(name or "").strip()
        if not name or name in out:
            continue
        if allowed is not None and name not in allowed:
            continue
        out.append(name)
        if len(out) >= MAX_HUBS_PER_ITEM:
            break
    return out


def _call_json(op: str, system: str, user: str):
    try:
        import cortexia_llm_ops as llm_ops
        if not llm_ops.enabled():
            return None
        return llm_ops.call_operation_json(op, system, user)
    except Exception:  # noqa: BLE001 - 分类失败不影响主流程
        return None


def classify_items(items: list[dict], store: dict | None = None,
                   persist: bool = True,
                   allow_new: bool = True) -> dict[str, list[str]]:
    """给一批记忆条目分面。items: [{"id": str, "text": str}]。

    返回 {id: [面名, ...]}。LLM 不可用或输出不合法时返回空 dict。
    新提出的面会合并进 store 并落盘。
    """
    if not items:
        return {}
    store = store if store is not None else load_store()
    names = hub_names(store)
    existing = set(names)

    # 先吃缓存，只把未缓存的条目交给 LLM
    result: dict[str, list[str]] = {}
    pending: list[dict] = []
    for item in items:
        iid = str(item.get("id"))
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        cached = _cache_get(_cache_key("i", text))
        if isinstance(cached, list):
            picked = _valid_names(cached, existing if not allow_new else None)
            if not picked:
                continue
            for name in picked:
                _add_hub(store, name)
            result[iid] = picked
        else:
            pending.append({"id": iid, "text": text})
    if not pending:
        if persist:
            save_store(store)
        return result

    user = json.dumps({
        "existing_hubs": [{"name": h["name"], "description": h.get("description", "")}
                          for h in store.get("hubs", [])],
        "items": pending,
    }, ensure_ascii=False)
    data = _call_json("memory.hub_classify", SYSTEM_ITEMS, user)
    if not isinstance(data, dict):
        return result

    if allow_new:
        for h in data.get("new_hubs") or []:
            if isinstance(h, dict):
                _add_hub(store, str(h.get("name") or ""),
                         str(h.get("description") or ""))
    allowed = set(hub_names(store)) if allow_new else existing
    rows = data.get("items")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        iid = str(row.get("id"))
        picked = _valid_names(row.get("hubs"), allowed)
        if not picked:
            continue
        result[iid] = picked
        text = next((p["text"] for p in pending if p["id"] == iid), "")
        if text:
            _cache_set(_cache_key("i", text), picked)
    if persist:
        save_store(store)
    return result


# 同一句话的并发查询只让一个线程真去调 LLM，其余等结果。
# 语义召回和链图召回并行时，两边会同时问同一句的分面。
_INFLIGHT: dict[str, threading.Event] = {}
_INFLIGHT_LOCK = threading.Lock()


def classify_query(text: str, store: dict | None = None) -> list[str]:
    """把查询映射到已有生活面。只返回 store 里存在的名字。"""
    text = (text or "").strip()
    if not text:
        return []
    store = store if store is not None else load_store()
    names = hub_names(store)
    if not names:
        return []
    key = _cache_key("q", text)
    cached = _cache_get(key)
    if isinstance(cached, list):
        return _valid_names(cached, set(names))

    with _INFLIGHT_LOCK:
        waiting = _INFLIGHT.get(key)
        owner = waiting is None
        if owner:
            _INFLIGHT[key] = threading.Event()
    if not owner:
        waiting.wait(timeout=30)
        cached = _cache_get(key)
        return _valid_names(cached, set(names)) if isinstance(cached, list) else []

    try:
        user = json.dumps({
            "hubs": [{"name": h["name"], "description": h.get("description", "")}
                     for h in store.get("hubs", [])],
            "query": text,
        }, ensure_ascii=False)
        data = _call_json("memory.hub_query", SYSTEM_QUERY, user)
        if not isinstance(data, dict):
            return []
        picked = _valid_names(data.get("hubs"), set(names))
        _cache_set(key, picked)
        return picked
    finally:
        with _INFLIGHT_LOCK:
            done = _INFLIGHT.pop(key, None)
        if done is not None:
            done.set()


def normalize_store(store: dict | None = None,
                    persist: bool = True) -> dict[str, str]:
    """让 LLM 合并同义面。返回 {旧名: 新名}，并更新 store。"""
    store = store if store is not None else load_store()
    if len(store.get("hubs", [])) < 2:
        return {}
    user = json.dumps({
        "hubs": [{"name": h["name"], "description": h.get("description", "")}
                 for h in store.get("hubs", [])],
    }, ensure_ascii=False)
    data = _call_json("memory.hub_normalize", SYSTEM_NORMALIZE, user)
    if not isinstance(data, dict):
        return {}
    mapping = data.get("map")
    if not isinstance(mapping, dict):
        return {}
    canonical = {}
    for old, new in mapping.items():
        old, new = str(old or "").strip(), str(new or "").strip()
        if old and new and old != new:
            canonical[old] = new
    if not canonical:
        return {}

    # 优先用 LLM 返回的规范清单（带新描述）；缺失时退回按 map 重建
    returned = data.get("hubs")
    hubs: list[dict] = []
    seen: set[str] = set()
    if isinstance(returned, list) and returned:
        for h in returned:
            if isinstance(h, dict):
                name = str(h.get("name") or "").strip()
                desc = str(h.get("description") or "").strip()
            elif isinstance(h, str):
                name, desc = h.strip(), ""
            else:
                continue
            name = canonical.get(name, name)
            if name and name not in seen:
                seen.add(name)
                hubs.append({"name": name, "description": desc})
    if not hubs:
        for h in store.get("hubs", []):
            name = canonical.get(h["name"], h["name"])
            if name in seen:
                continue
            seen.add(name)
            hubs.append({"name": name, "description": h.get("description", "")})
    store["hubs"] = hubs
    if persist:
        save_store(store)
    return canonical


def reset_store() -> None:
    """清空簇清单与缓存，重建前使用。"""
    if STORE_PATH.exists():
        STORE_PATH.unlink()
    if CACHE_PATH.exists():
        CACHE_PATH.unlink()


def summarize(store: dict | None = None) -> str:
    store = store if store is not None else load_store()
    names = hub_names(store)
    if not names:
        return "还没有聚类，先跑 build --apply"
    return "、".join(names)
