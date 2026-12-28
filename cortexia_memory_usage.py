#!/usr/bin/env python3
"""cortexia_memory_usage — 记忆应用追踪（Phase 0 观测底座）

现有的召回只负责"发现"记忆；这个模块记录"用没用"：
每轮把注入过的记忆和被回答真正用到的记忆对比，写一份账本，并维护每条记忆的
utility（Beta 后验）。utility 后续供召回加权（Phase 3）和健康检查使用。

设计要点：
- 归因默认走确定性规则（关键 token 是否出现在回答/工具参数里），可选注入
  judge 回调做 LLM 复核；不依赖模型主动 cite，避免"模型不自觉"就测不到。
- 低样本不做破坏性动作：surfaced < MIN_SAMPLE 时 recall_weight 恒为 1.0。
- 文件放 .cortexia/，可用 CORTEXIA_MEMORY_USAGE_DIR 覆盖（测试用）。
- 任何异常都吞掉，绝不拖垮聊天。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from pathlib import Path

_lock = threading.RLock()

USAGE_FILE = "memory_usage.jsonl"
UTILITY_FILE = "memory_utility.json"

# 少于这个 surfaced 次数，utility 不参与召回加权（防小样本误伤）
MIN_SAMPLE = 3
# 单文件 2MB 上限，超出只保留最近 2000 行（与经验层一致）
MAX_BYTES = 2 * 1024 * 1024
KEEP_LINES = 2000

# 归因时忽略的高频停用词，避免"用户/我们"这种泛词造成假命中
_STOP = {
    "用户", "我们", "这个", "那个", "一个", "可以", "需要", "就是", "没有",
    "什么", "现在", "然后", "因为", "所以", "已经", "还是", "但是", "的话",
    "自己", "他们", "东西", "问题", "时候", "如果", "一些", "这样", "那样",
}


def _root() -> Path:
    override = os.environ.get("CORTEXIA_MEMORY_USAGE_DIR")
    if override:
        p = Path(override)
    else:
        try:
            from cortexia_workspace import VAULT_DIR

            p = Path(VAULT_DIR) / ".cortexia"
        except Exception:
            p = Path(__file__).resolve().parent / ".cortexia"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _usage_path() -> Path:
    return _root() / USAGE_FILE


def _utility_path() -> Path:
    return _root() / UTILITY_FILE


def _key_tokens(text: str) -> list[str]:
    """提取用于归因的关键 token：ASCII 词(len>=3) + 中文二元组，过滤停用词。"""
    text = (text or "").lower()
    out: list[str] = []
    seen: set[str] = set()

    def add(tok: str):
        if len(tok) >= 2 and tok not in _STOP and tok not in seen:
            seen.add(tok)
            out.append(tok)

    for w in re.findall(r"[a-z][a-z0-9_\-]{2,}", text):
        add(w)
    for run in re.findall(r"[一-鿿]{2,}", text):
        if len(run) <= 4:
            add(run)
        for i in range(len(run) - 1):
            add(run[i:i + 2])
    return out


def attribute(surfaced: list[dict], answer: str, tool_text: str = "") -> tuple[list[str], list[str]]:
    """规则归因：返回 (used_ids, ignored_ids)。

    surfaced: [{memory_id, usable, title, status, ...}]。
    status=stale 的直接算 ignored（过期记忆不该被当事实用）。
    """
    doc = ((answer or "") + "\n" + (tool_text or "")).lower()
    used: list[str] = []
    ignored: list[str] = []
    for it in surfaced:
        mid = str(it.get("memory_id") or "").strip()
        if not mid:
            continue
        if str(it.get("status") or "") == "stale":
            ignored.append(mid)
            continue
        text = " ".join(str(x) for x in (it.get("usable"), it.get("title")) if x)
        toks = _key_tokens(text)
        if not toks:
            ignored.append(mid)
            continue
        hit = sum(1 for t in toks if t in doc)
        threshold = max(1, math.ceil(len(toks) * 0.3))
        if hit >= threshold:
            used.append(mid)
        else:
            ignored.append(mid)
    return _dedupe(used), _dedupe(ignored)


def _dedupe(seq: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


_util_cache: dict = {"mtime": None, "data": {}}


def _load_utility() -> dict:
    path = _utility_path()
    if not path.exists():
        return {}
    try:
        mtime = path.stat().st_mtime
    except Exception:
        return {}
    with _lock:
        if _util_cache["mtime"] == mtime:
            return dict(_util_cache["data"])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except Exception:
        return {}
    with _lock:
        _util_cache["mtime"] = mtime
        _util_cache["data"] = data
    return dict(data)


def _save_utility(data: dict) -> None:
    path = _utility_path()
    try:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        try:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def _posterior(rec: dict) -> float:
    """Beta(1+helpful, 1+miss) 后验均值。miss = surfaced - helpful + 2*contradicted。"""
    surfaced = int(rec.get("surfaced") or 0)
    helpful = int(rec.get("helpful") or 0)
    contradicted = int(rec.get("contradicted") or 0)
    miss = max(0, surfaced - helpful) + 2 * contradicted
    return (1.0 + helpful) / (2.0 + helpful + miss)


def _update_utility(surfaced_ids: list[str], used_ids: list[str],
                    contradicted_ids: list[str]) -> dict:
    data = _load_utility()
    used_set = set(used_ids)
    contra_set = set(contradicted_ids)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for mid in surfaced_ids:
        rec = data.setdefault(mid, {"surfaced": 0, "helpful": 0,
                                    "contradicted": 0, "last": ""})
        rec["surfaced"] = int(rec.get("surfaced") or 0) + 1
        if mid in used_set:
            rec["helpful"] = int(rec.get("helpful") or 0) + 1
            rec["last"] = now
        if mid in contra_set:
            rec["contradicted"] = int(rec.get("contradicted") or 0) + 1
            rec["last"] = now
        rec["posterior"] = round(_posterior(rec), 4)
    _save_utility(data)
    return data


def _append_usage(record: dict) -> None:
    path = _usage_path()
    try:
        if path.exists() and path.stat().st_size > MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[-KEEP_LINES:]) + "\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def record_turn(session_id: str, question: str, answer: str,
                surfaced: list[dict], tool_text: str = "",
                contradicted: list[str] | None = None,
                missed: list[str] | None = None,
                judge=None) -> dict:
    """记录一轮记忆使用。返回 {surfaced, used, ignored, contradicted, missed}。

    contradicted: 确认真的被违背的记忆（会拉低 utility）。
    missed: 硬约束疑似没体现的记忆（只记进明细，不算违背，不污染 utility）。
    judge: 可选回调 (question, answer, surfaced) -> (used_ids, ignored_ids)。
    """
    with _lock:
        # 去重 surfaced（同一记忆可能被多路注入）
        items: dict[str, dict] = {}
        for it in surfaced or []:
            mid = str(it.get("memory_id") or "").strip()
            if mid and mid not in items:
                items[mid] = it
        used: list[str] = []
        ignored: list[str] = []
        if judge is not None:
            try:
                judged = judge(question, answer, list(items.values()))
                if judged:
                    used = _dedupe(list(judged[0] or []))
                    ignored = _dedupe(list(judged[1] or []))
            except Exception:
                used, ignored = [], []
        if not used and not ignored:
            used, ignored = attribute(list(items.values()), answer, tool_text)
        contradicted = _dedupe([str(x) for x in (contradicted or []) if x])
        missed = _dedupe([str(x) for x in (missed or []) if x])
        surfaced_ids = list(items.keys())
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "session": session_id,
            "question": (question or "")[:200],
            "surfaced": surfaced_ids,
            "used": used,
            "ignored": ignored,
            "contradicted": contradicted,
            "constraint_missed": missed,
        }
        _append_usage(record)
        _update_utility(surfaced_ids, used, contradicted)
        return {"surfaced": len(surfaced_ids), "used": used,
                "ignored": ignored, "contradicted": contradicted,
                "missed": missed}


def recall_weight(memory_id: str) -> float:
    """给召回打分用的乘子。样本不足恒为 1.0；否则 [0.7, 1.25]。"""
    rec = _load_utility().get(str(memory_id or ""))
    if not rec or int(rec.get("surfaced") or 0) < MIN_SAMPLE:
        return 1.0
    p = _posterior(rec)
    w = 0.8 + 0.4 * p
    if int(rec.get("contradicted") or 0) > 0:
        w *= 0.85
    return round(max(0.7, min(1.25, w)), 4)


def stats() -> dict:
    """健康检查用：总量、利用率、被矛盾次数。"""
    util = _load_utility()
    turns = 0
    total_surfaced = 0
    total_used = 0
    try:
        path = _usage_path()
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                turns += 1
                total_surfaced += len(rec.get("surfaced") or [])
                total_used += len(rec.get("used") or [])
    except Exception:
        pass
    threshold_hit = sum(1 for r in util.values()
                        if int(r.get("surfaced") or 0) >= MIN_SAMPLE)
    contradicted = sum(int(r.get("contradicted") or 0) for r in util.values())
    utilization = (total_used / total_surfaced) if total_surfaced else 0.0
    return {
        "turns": turns,
        "memories_tracked": len(util),
        "memories_with_sample": threshold_hit,
        "total_surfaced": total_surfaced,
        "total_used": total_used,
        "utilization": round(utilization, 3),
        "contradicted_total": contradicted,
    }


def reset() -> None:
    """清空账本与 utility（测试/维护用）。"""
    with _lock:
        _util_cache["mtime"] = None
        _util_cache["data"] = {}
        for p in (_usage_path(), _utility_path()):
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass
