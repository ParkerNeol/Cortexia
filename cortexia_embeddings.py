#!/usr/bin/env python3
"""cortexia_embeddings — 链尾向量索引与检索。

用途：语义召回不再把整份链尾目录发给 LLM，而是先用向量检索缩到 top-K
候选，再让 LLM 在候选里挑。链尾从 129 涨到几千条时，提示词大小不变。

索引是数据，存在 .cortexia/embedding_index.json：
    {"version":1,"provider":..,"model":..,"dim":..,
     "rows": {tail_id: {"h": 文本哈希, "v": base64(float32 向量)}}}

失败语义：任何一步失败都返回 None，调用方退回整份目录的旧路径，
不会因为向量服务挂了而答不了话。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import struct
import threading
import time
import urllib.request
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CONFIG_PATH = VAULT_DIR / ".cortexia" / "config.json"
INDEX_PATH = VAULT_DIR / ".cortexia" / "embedding_index.json"

INDEX_VERSION = 1
DEFAULT_TOPN = 24
MIN_COVERAGE = 0.8
INLINE_BATCH = 8

_build_lock = threading.Lock()
_building = False
_query_cache: dict[tuple, list[float]] = {}
_QUERY_CACHE_MAX = 64

# 解码后的向量缓存：按索引文件时间戳失效，避免每轮把 base64 重新解开
_rows_lock = threading.Lock()
_rows_cache: dict = {"stamp": None, "rows": {}}


# ---------------------------------------------------------------- 配置

def load_settings() -> dict:
    """把 embeddings 选择器（provider + model）解析成可直接调用的端点。

    provider 指 llm_backends 里的供应商名；模型选中后按它声明的 API 格式
    取端点/协议/认证。供应商或模型找不到时退回本机 Ollama 的 OpenAI 兼容口。
    """
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    raw = cfg.get("embeddings") if isinstance(cfg, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    wanted_provider = str(raw.get("provider") or "Ollama")
    wanted_model = str(raw.get("model") or "")
    resolved = _resolve_endpoint(cfg, wanted_provider, wanted_model)
    return {
        "enabled": raw.get("enabled", True) is not False,
        "provider": resolved.get("provider") or wanted_provider,
        "model": resolved.get("model") or wanted_model or "qwen3-embedding:0.6b",
        "type": resolved.get("type") or "openai_compat",
        "endpoint": resolved.get("endpoint") or "http://127.0.0.1:11434/v1",
        "auth_header": resolved.get("auth_header") or "Authorization",
        "auth_prefix": resolved.get("auth_prefix") or "",
        "api_key": resolved.get("api_key") or "",
        "top_k": int(raw.get("top_k") or DEFAULT_TOPN),
        # 默认纯 CPU：2GB 显卡优先留给聊天模型，避免两模型来回换出
        "cpu_only": raw.get("cpu_only", True) is not False,
    }


def _resolve_endpoint(cfg: dict, provider_name: str,
                      model_id: str) -> dict:
    """在 llm_backends 里找供应商和模型，解析出 API 格式。"""
    providers = cfg.get("llm_backends") if isinstance(cfg, dict) else None
    if not isinstance(providers, list):
        return {}
    provider = next((p for p in providers
                     if isinstance(p, dict)
                     and str(p.get("name") or "").lower() == provider_name.lower()),
                    None)
    if provider is None:
        return {}
    try:
        import cortexia_llm_config as llm_cfg

        apis = llm_cfg.normalize_apis(provider)
        models = [m for m in (provider.get("models") or [])
                  if isinstance(m, dict)]
        chosen = next((m for m in models if str(m.get("id")) == model_id), None)
        if chosen is None:
            chosen = next((m for m in models
                           if llm_cfg.model_kind(m) == "embedding"), None)
        if chosen is None:
            chosen = models[0] if models else {"id": model_id}
        api = llm_cfg.resolve_api(provider, chosen)
    except Exception:
        apis, chosen, api = [], {"id": model_id}, {}
    if not api and apis:
        api = apis[0]
    return {
        "provider": provider.get("name") or provider_name,
        "model": str(chosen.get("id") or model_id),
        "type": api.get("type") or "openai_compat",
        "endpoint": api.get("endpoint") or "",
        "auth_header": api.get("auth_header") or "Authorization",
        "auth_prefix": api.get("auth_prefix") or "",
        "api_key": str(provider.get("api_key") or ""),
    }


# ---------------------------------------------------------------- 向量编解码

def _encode(vec: list[float]) -> str:
    packed = struct.pack(f"<{len(vec)}f", *vec)
    return base64.b64encode(packed).decode("ascii")


def _decode(text: str) -> list[float]:
    raw = base64.b64decode(text.encode("ascii"))
    count = len(raw) // 4
    return list(struct.unpack(f"<{count}f", raw))


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def tail_text(tail) -> str:
    """链尾进索引的文本：标题 + 摘要，和评测口径一致。"""
    summary = (tail.summary or "").strip().replace("\n", " ")
    return f"{tail.title}。{summary}"[:400]


# ---------------------------------------------------------------- 提供方

def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return json.load(resp)


def _embeddings_url(endpoint: str) -> str:
    base = (endpoint or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/embeddings"):
        return base
    if base.endswith("/v1"):
        return base + "/embeddings"
    return base + "/v1/embeddings"


def _is_ollama(endpoint: str) -> bool:
    base = (endpoint or "").lower()
    return "11434" in base or base.rstrip("/").endswith("/api")


def _ollama_root(endpoint: str) -> str:
    base = (endpoint or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if base.endswith("/api"):
        base = base[:-4]
    return base.rstrip("/")


def _log_failure(message: str) -> None:
    try:
        path = VAULT_DIR / ".cortexia" / "embedding.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass


def _embed_batch(settings: dict, texts: list[str]) -> list[list[float]] | None:
    endpoint = settings.get("endpoint", "")
    if _is_ollama(endpoint):
        # 本机 Ollama：走原生接口，指定 keep_alive 和纯 CPU 推理。
        # 2GB 显卡留给聊天模型，避免两个模型来回换出（换一次要十几秒）。
        body = {
            "model": settings["model"],
            "input": texts,
            "keep_alive": "12h",
            "options": {"num_gpu": 0} if settings.get("cpu_only", True) else {},
        }
        try:
            data = _post_json(_ollama_root(endpoint) + "/api/embed", body,
                              {"Content-Type": "application/json"}, timeout=120)
            vectors = data.get("embeddings") or []
            return vectors if len(vectors) == len(texts) else None
        except Exception as exc:
            _log_failure(f"ollama embed 失败: {type(exc).__name__}: {exc}")
            return None

    url = _embeddings_url(endpoint)
    if not url:
        return None
    headers = {"Content-Type": "application/json"}
    key = settings.get("api_key") or ""
    if key:
        headers[settings.get("auth_header") or "Authorization"] = (
            f"{settings.get('auth_prefix') or ''}{key}")
    try:
        data = _post_json(url, {"model": settings["model"], "input": texts},
                          headers, timeout=120)
        rows = sorted(data.get("data", []), key=lambda r: r.get("index", 0))
        vectors = [row.get("embedding") or [] for row in rows]
        return vectors if len(vectors) == len(texts) else None
    except Exception as exc:
        _log_failure(f"{settings.get('provider')} embed 失败: "
                     f"{type(exc).__name__}: {exc}")
        return None


def embed_texts(texts: list[str], settings: dict | None = None) -> list[list[float]] | None:
    settings = settings or load_settings()
    if not texts:
        return []
    out: list[list[float]] = []
    for start in range(0, len(texts), 32):
        chunk_texts = texts[start:start + 32]
        chunk = None
        for attempt in range(2):
            chunk = _embed_batch(settings, chunk_texts)
            if chunk is not None and len(chunk) == len(chunk_texts):
                break
            if attempt == 0:
                time.sleep(0.4)
        if not chunk or len(chunk) != len(chunk_texts):
            return None
        out.extend(chunk)
    return out


# ---------------------------------------------------------------- 索引

def load_index() -> dict:
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
        return {}
    return data


def save_index(data: dict) -> None:
    try:
        INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = INDEX_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(INDEX_PATH)
    except Exception:
        pass


def _decoded_rows(index: dict) -> dict[str, list[float]]:
    """解码索引向量，按文件时间戳缓存。"""
    try:
        stat = INDEX_PATH.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    with _rows_lock:
        if _rows_cache.get("stamp") == stamp:
            return _rows_cache.get("rows") or {}
    rows: dict[str, list[float]] = {}
    for tail_id, row in (index.get("rows") or {}).items():
        if not isinstance(row, dict):
            continue
        try:
            rows[tail_id] = _decode(row.get("v") or "")
        except Exception:
            continue
    with _rows_lock:
        _rows_cache["stamp"] = stamp
        _rows_cache["rows"] = rows
    return rows


def _index_matches(index: dict, settings: dict) -> bool:
    return (str(index.get("provider") or "").lower()
            == str(settings["provider"] or "").lower()
            and index.get("model") == settings["model"])


def _missing_entries(index: dict, tails: list) -> tuple[list, dict]:
    rows = index.get("rows") if isinstance(index.get("rows"), dict) else {}
    missing = []
    wanted = {}
    for tail in tails:
        text = tail_text(tail)
        digest = _text_hash(text)
        wanted[tail.id] = digest
        row = rows.get(tail.id)
        if not isinstance(row, dict) or row.get("h") != digest:
            missing.append(tail)
    return missing, wanted


def _embed_into(index: dict, settings: dict, tails: list) -> bool:
    if not tails:
        return True
    texts = [tail_text(t) for t in tails]
    vectors = embed_texts(texts, settings)
    if not vectors or len(vectors) != len(tails):
        return False
    dim = len(vectors[0])
    rows = index.setdefault("rows", {})
    for tail, vector in zip(tails, vectors):
        rows[tail.id] = {"h": _text_hash(tail_text(tail)),
                         "v": _encode(_normalize(vector))}
    index.update({"version": INDEX_VERSION, "provider": settings["provider"],
                  "model": settings["model"], "dim": dim,
                  "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    return True


def build_index(tails: list, force: bool = False) -> dict:
    """全量/增量重建索引，返回统计。"""
    settings = load_settings()
    if not settings["enabled"]:
        return {"ok": False, "error": "embeddings 已关闭"}
    index = load_index()
    if force or not _index_matches(index, settings):
        index = {"version": INDEX_VERSION, "provider": settings["provider"],
                 "model": settings["model"], "rows": {}}
    missing, wanted = _missing_entries(index, tails)
    started = time.time()
    if not _embed_into(index, settings, missing):
        return {"ok": False, "error": "embedding 服务不可用"}
    rows = index.get("rows") or {}
    for tail_id in list(rows):
        if tail_id not in wanted:
            rows.pop(tail_id, None)
    save_index(index)
    return {"ok": True, "embedded": len(missing), "total": len(tails),
            "dim": index.get("dim"), "seconds": round(time.time() - started, 1)}


def _background_build(tails: list) -> None:
    global _building
    with _build_lock:
        if _building:
            return
        _building = True
    try:
        build_index(tails)
    finally:
        with _build_lock:
            _building = False


def index_status(tails: list | None = None) -> dict:
    settings = load_settings()
    index = load_index()
    rows = index.get("rows") or {}
    info = {"enabled": settings["enabled"], "provider": settings["provider"],
            "model": settings["model"], "indexed": len(rows),
            "dim": index.get("dim"), "updated_at": index.get("updated_at"),
            "path": str(INDEX_PATH)}
    if tails is not None:
        missing, _ = _missing_entries(index, tails)
        info["tails"] = len(tails)
        info["missing"] = len(missing)
        info["matched"] = _index_matches(index, settings)
    return info


# ---------------------------------------------------------------- 检索

def _query_vector(message: str, settings: dict) -> list[float] | None:
    key = (settings["provider"], settings["model"], message)
    cached = _query_cache.get(key)
    if cached is not None:
        return cached
    vectors = embed_texts([message], settings)
    if not vectors or not vectors[0]:
        return None
    vector = _normalize(vectors[0])
    if len(_query_cache) >= _QUERY_CACHE_MAX:
        _query_cache.clear()
    _query_cache[key] = vector
    return vector


def retrieve_tails(message: str, tails: list, top_k: int | None = None):
    """返回 top-K 相关链尾；不可用/索引没建好时返回 None（调用方退回旧路径）。"""
    settings = load_settings()
    if not settings["enabled"] or not tails:
        return None
    index = load_index()
    if not index or not _index_matches(index, settings):
        _background_build(tails)
        return None
    missing, _ = _missing_entries(index, tails)
    if missing and len(missing) <= INLINE_BATCH:
        if not _embed_into(index, settings, missing):
            return None
        save_index(index)
    elif missing:
        if len(missing) > len(tails) * (1 - MIN_COVERAGE):
            _background_build(tails)
            return None
        _background_build(tails)
    vector = _query_vector(message, settings)
    if vector is None:
        return None
    rows = _decoded_rows(index)
    scored = []
    for tail in tails:
        stored = rows.get(tail.id)
        if not stored or len(stored) != len(vector):
            continue
        scored.append((sum(a * b for a, b in zip(vector, stored)), tail))
    if not scored:
        return None
    scored.sort(key=lambda item: -item[0])
    limit = top_k or settings["top_k"]
    return [tail for _, tail in scored[:limit]]
