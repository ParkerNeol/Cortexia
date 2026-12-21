#!/usr/bin/env python3
"""cortexia_memory_search — 记忆检索与句柄详情

memory_search 插件和机器可读 CLI 共用的实现：事实层/链尾检索、按会话句柄
取全文。放在这里避免插件和 CLI 各写一份。
"""

from __future__ import annotations

import re


def fail(code: str, message: str, hint: str = "") -> dict:
    out = {"ok": False, "error": message, "code": code}
    if hint:
        out["hint"] = hint
    return out


def _tokens(text: str) -> list[str]:
    """轻量分词：ASCII 词 + 中文整段 + 中文二元组。不调 LLM，要快。"""
    text = text or ""
    out: list[str] = []
    seen: set[str] = set()

    def add(tok: str):
        tok = tok.strip().lower()
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            out.append(tok)

    for w in re.findall(r"[a-zA-Z0-9][a-zA-Z0-9_\-]{1,}", text):
        add(w)
    for run in re.findall(r"[一-鿿]{2,}", text):
        add(run)
        for i in range(len(run) - 1):
            add(run[i:i + 2])
    return out


def search_facts(query: str, limit: int) -> list[dict]:
    try:
        import cortexia_session_extract as se
        from cortexia_session_extract import _read_facts
    except Exception as exc:  # noqa: BLE001
        return [{"error": f"事实层不可用: {exc}"}]

    root = se.FACTS_DIR
    if not root or not root.exists():
        return []
    toks = _tokens(query)
    if not toks:
        return []

    scored: list[tuple[float, str, dict]] = []
    for path in root.rglob("*.md"):
        if "history" in path.parts or "随笔" in path.parts:
            continue
        topic = path.relative_to(root).with_suffix("").as_posix()
        topic_l = topic.lower()
        for fact in _read_facts(path):
            if fact.get("candidate"):
                continue
            text = fact["text"]
            low = text.lower()
            hits = sum(1 for t in toks if t in low)
            if not hits:
                continue
            # 路径命中加权：主题本身就是线索时排前面
            score = hits + sum(1 for t in toks if t in topic_l)
            scored.append((score, topic, fact))

    scored.sort(key=lambda x: x[0], reverse=True)
    out: list[dict] = []
    seen_text: set[str] = set()
    for score, topic, fact in scored:
        if fact["text"] in seen_text:
            continue
        seen_text.add(fact["text"])
        out.append({
            "topic": topic,
            "text": fact["text"],
            "date": fact.get("date"),
            "confidence": fact.get("confidence"),
            "score": round(float(score), 1),
        })
        if len(out) >= limit:
            break
    return out


def search_chain(query: str, limit: int, session_id: str = "") -> list[dict]:
    try:
        from cortexia_chain import ChainGraph
    except Exception as exc:  # noqa: BLE001
        return [{"error": f"链图不可用: {exc}"}]
    try:
        from cortexia_memory_refs import register
    except Exception:
        register = None
    try:
        results = ChainGraph().recall(
            _tokens(query), top_k=limit, min_confidence=0.2,
            include_explicit_only=True, query_text=query,
        )
    except Exception as exc:  # noqa: BLE001
        return [{"error": f"链图召回失败: {exc}"}]
    out: list[dict] = []
    for r in results:
        tail = r["tail"]
        item = {
            "title": tail.title,
            "score": round(float(r.get("score") or 0), 2),
            "summary": (tail.summary or "")[:160],
            "tail_id": r.get("tail_id"),
        }
        ref = ""
        if register is not None:
            try:
                ref = register(
                    session_id, "tail", getattr(tail, "id", ""), tail.title,
                    {
                        "summary": getattr(tail, "summary", ""),
                        "source_path": getattr(tail, "source_path", ""),
                        "source_session": getattr(tail, "session_id", ""),
                        "created_at": getattr(tail, "created_at", ""),
                    },
                )
            except Exception:
                ref = ""
        if ref:
            item["ref"] = ref
        out.append(item)
    return out


def search(query: str, scope: str = "all", limit: int = 8,
           session_id: str = "") -> dict:
    payload: dict = {"ok": True, "query": query}
    if scope in ("all", "facts"):
        payload["facts"] = search_facts(query, limit)
    if scope in ("all", "chain"):
        payload["chain"] = search_chain(query, limit, session_id)

    empty = not payload.get("facts") and not payload.get("chain")
    if empty:
        payload["note"] = "没有命中任何记忆，可以如实告诉用户记忆里没有。"
    elif payload.get("chain"):
        payload["hint"] = "需要某条链尾的全文时，把它的 ref 传给 memory_open。"
    return payload


def _heads_for(tail_id: str) -> list[dict]:
    """返回指向该链尾的链首，帮模型判断这条记忆属于哪些主题。"""
    try:
        from cortexia_chain import ChainGraph

        graph = ChainGraph()
        ids = list(graph.tail_heads.get(tail_id, ()))
        heads = [
            {
                "keyword": graph.heads[hid].keyword,
                "kind": graph.heads[hid].kind,
                "dimension": graph.heads[hid].dimension,
            }
            for hid in ids
            if hid in graph.heads
        ]
        heads.sort(key=lambda h: (h["kind"] != "keyword", h["keyword"]))
        return heads[:12]
    except Exception:
        return []


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n…（已截断，原文 {len(text)} 字符）", True


def open_detail(ref: str, session_id: str, max_chars: int = 6000) -> dict:
    """按会话句柄取链尾或笔记详情。失败返回 {ok: False, code, error}。"""
    try:
        from cortexia_memory_refs import normalize_ref, resolve
    except Exception as exc:  # noqa: BLE001
        return fail("REFS_UNAVAILABLE", f"记忆句柄不可用: {exc}")
    normalized = normalize_ref(ref)
    if not normalized:
        return fail("INVALID_REF", "ref 格式不对，应该是 m1、m2 这样的句柄")
    desc = resolve(session_id, normalized)
    if not desc:
        return fail(
            "UNKNOWN_REF",
            f"句柄 {normalized} 不存在或已过期",
            "句柄只在分配它的会话内有效，先调 memory_search 重新查。",
        )

    kind = str(desc.get("kind") or "tail")
    target = str(desc.get("target_id") or "")
    title = str(desc.get("title") or "")
    try:
        limit = int(max_chars or 6000)
    except (TypeError, ValueError):
        limit = 6000
    limit = max(500, min(limit, 20000))
    payload: dict = {
        "ok": True,
        "ref": normalized,
        "kind": kind,
        "title": title,
    }

    if kind == "note":
        rel = target or str(desc.get("source_path") or "")
        try:
            from cortexia_workspace import VAULT_DIR

            root = VAULT_DIR.resolve()
            path = (root / rel).resolve()
            if not path.is_relative_to(root):
                return fail("PATH_ESCAPE", f"笔记路径越界: {rel}")
            if not path.exists():
                return fail("NOTE_NOT_FOUND", f"笔记文件不存在: {rel}")
            text, truncated = _truncate(
                path.read_text(encoding="utf-8", errors="replace"), limit)
            payload.update({
                "source_path": rel,
                "content": text,
                "truncated": truncated,
                "summary": desc.get("summary", ""),
                "note_type": desc.get("note_type", ""),
            })
            return payload
        except Exception as exc:  # noqa: BLE001
            return fail("NOTE_READ_FAILED", f"读取笔记失败: {exc}")

    try:
        from cortexia_chain import ChainGraph

        graph = ChainGraph()
        tail = graph.tails.get(target)
    except Exception as exc:  # noqa: BLE001
        return fail("CHAIN_UNAVAILABLE", f"链图不可用: {exc}")
    if tail is None:
        return fail(
            "TAIL_NOT_FOUND",
            f"链尾 {target} 已不存在（可能被合并或重建）",
            "先调 memory_search 重新查。",
        )

    content = tail.content or ""
    source_path = tail.source_path or str(desc.get("source_path") or "")
    if tail.is_note and source_path:
        try:
            from cortexia_workspace import VAULT_DIR

            root = VAULT_DIR.resolve()
            path = (root / source_path).resolve()
            if path.is_relative_to(root) and path.exists():
                content = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
    text, truncated = _truncate(content, limit)
    payload.update({
        "summary": tail.summary or desc.get("summary", ""),
        "content": text,
        "truncated": truncated,
        "created_at": tail.created_at,
        "age": tail.age_label,
        "source_session": tail.session_id,
        "source_path": source_path,
        "heads": _heads_for(target),
    })
    return payload
