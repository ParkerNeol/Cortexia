#!/usr/bin/env python3
"""cortexia_interest — 推送兴趣画像

从多个信号汇总"用户关心什么"，用 LLM 合成一份干净的推送兴趣画像，
缓存到 `.cortexia/push_profile.json`，给信息源筛选和摘要用。

信号来源：
  - 显式偏好：user_preferences.yml 的 focus_areas / push_interests / avoid_topics
  - memory 兴趣相关目录：兴趣、学习、项目、学业、健身、健康（文件名 + 首段）
  - about-user/profile.md
  - 链图热门链首（top heads）与最近的会话链尾标题

画像结构：
  {"topics": [...], "avoid": [...], "summary": "...",
   "updated_at": "...", "signals": {...}}

LLM 不可用时退回确定性归纳（显式 + memory 目录名 + 热门链首）。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()

INTEREST_DIRS = ("兴趣", "学习", "项目", "学业", "健身", "健康")
CACHE_TTL_HOURS = 24.0

_SYSTEM = """你是推送兴趣画像生成器。根据下面这些关于用户的信号，归纳出"这个人想收到什么样的信息推送"。只输出 JSON：

{"topics": ["具体内容领域", ...], "avoid": ["不想看到的主题", ...], "summary": "一句话描述关注方向"}

要求：
- topics 是能用来判断新闻/论文/帖子是否值得推送的**具体内容领域**，
  例如：人工智能、大模型、具身智能、嵌入式、芯片、机器人、3D打印、光学、电子DIY、知识管理。
- 从信号里归纳，不要臆造用户没体现的兴趣；拿不准的不写。
- 不要把沟通风格、称呼、回答格式当成兴趣。
- avoid 只放用户明确不想看到的主题。
- topics 6~15 个；summary 不超过 60 字。
- 只输出 JSON，不要解释。"""


# ---------------------------------------------------------------------------
# 信号采集
# ---------------------------------------------------------------------------

def _dedupe(values) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def _prefs(root: Path) -> dict:
    path = root / ".cortexia" / "user_preferences.yml"
    try:
        import yaml
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _memory_signals(root: Path) -> tuple[list[str], list[str]]:
    base = root / "memory"
    topics: list[str] = []
    snippets: list[str] = []
    for folder in INTEREST_DIRS:
        directory = base / folder
        if not directory.exists():
            continue
        for path in sorted(directory.rglob("*.md"))[:20]:
            topics.append(path.stem)
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:160]
            except OSError:
                continue
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                snippets.append(f"{path.stem}: {text}")
    profile = base / "about-user" / "profile.md"
    if profile.exists():
        try:
            text = profile.read_text(encoding="utf-8", errors="replace")[:600]
            snippets.insert(0, "用户画像: " + re.sub(r"\s+", " ", text).strip())
        except OSError:
            pass
    return _dedupe(topics), snippets[:24]


def _chain_signals(root: Path) -> tuple[list[str], list[str]]:
    """只对真实 vault 读链图，避免测试临时目录拉进真实数据。"""
    try:
        if root.resolve() != VAULT_DIR.resolve():
            return [], []
        from cortexia_chain import ChainGraph
        cg = ChainGraph()
        heads = [h["keyword"] for h in cg.get_top_heads(20)]
        tails = sorted(
            (t for t in cg.tails.values() if not t.is_note),
            key=lambda t: t.created_at or "",
            reverse=True,
        )[:10]
        return _dedupe(heads), [t.title for t in tails]
    except Exception:
        return [], []


def collect_signals(root: str | Path | None = None) -> dict:
    root = Path(root or VAULT_DIR)
    prefs = _prefs(root)
    explicit = _dedupe(
        list(prefs.get("focus_areas") or [])
        + list(prefs.get("push_interests") or [])
    )
    avoid = _dedupe(prefs.get("avoid_topics") or [])
    memory_topics, snippets = _memory_signals(root)
    top_keywords, recent_topics = _chain_signals(root)
    return {
        "explicit_focus": explicit,
        "avoid": avoid,
        "memory_topics": memory_topics,
        "memory_snippets": snippets,
        "top_keywords": top_keywords,
        "recent_topics": recent_topics,
    }


# ---------------------------------------------------------------------------
# 合成
# ---------------------------------------------------------------------------

def _normalize(data: dict, signals: dict) -> dict | None:
    topics = _dedupe(data.get("topics") or [])
    avoid = _dedupe(data.get("avoid") or signals.get("avoid") or [])
    summary = re.sub(r"\s+", " ", str(data.get("summary") or "")).strip()[:120]
    if not topics and not summary:
        return None
    return {"topics": topics[:15], "avoid": avoid, "summary": summary}


def _synth_llm(signals: dict) -> dict | None:
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
        data = llm_ops.call_operation_json(
            "push.interest", _SYSTEM, json.dumps(signals, ensure_ascii=False)
        )
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return _normalize(data, signals)


def _fallback(signals: dict) -> dict:
    topics = _dedupe(
        list(signals.get("explicit_focus") or [])
        + list(signals.get("memory_topics") or [])
        + list(signals.get("top_keywords") or [])
    )[:15]
    avoid = _dedupe(signals.get("avoid") or [])
    summary = ("关注：" + "、".join(topics[:8])) if topics else ""
    return {"topics": topics, "avoid": avoid, "summary": summary}


# ---------------------------------------------------------------------------
# 缓存与主入口
# ---------------------------------------------------------------------------

def _cache_path(root: Path) -> Path:
    return root / ".cortexia" / "push_profile.json"


def _fresh(updated_at: str, ttl_hours: float) -> bool:
    try:
        built = datetime.fromisoformat(updated_at)
    except (TypeError, ValueError):
        return False
    return (datetime.now() - built).total_seconds() < ttl_hours * 3600


def _read_cache(root: Path) -> dict | None:
    try:
        data = json.loads(_cache_path(root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_cache(root: Path, profile: dict) -> None:
    try:
        path = _cache_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def build(root: str | Path | None = None, cfg: dict | None = None,
          force: bool = False) -> dict:
    """构建（或读取缓存的）推送兴趣画像。"""
    root = Path(root or VAULT_DIR)
    watch_cfg = ((cfg or {}).get("watch") or {})
    ttl = float(watch_cfg.get("interest_ttl_hours", CACHE_TTL_HOURS))

    if not force:
        cached = _read_cache(root)
        if cached and _fresh(str(cached.get("updated_at") or ""), ttl):
            return cached

    signals = collect_signals(root)
    profile = _synth_llm(signals) or _fallback(signals)
    profile["updated_at"] = datetime.now().isoformat(timespec="seconds")
    profile["signals"] = {
        "explicit": len(signals.get("explicit_focus") or []),
        "memory": len(signals.get("memory_topics") or []),
        "keywords": len(signals.get("top_keywords") or []),
        "recent": len(signals.get("recent_topics") or []),
    }
    _write_cache(root, profile)
    return profile


def profile_text(profile: dict) -> str:
    """给 LLM 筛选/摘要用的画像文本。"""
    parts: list[str] = []
    summary = str(profile.get("summary") or "").strip()
    if summary:
        parts.append(summary)
    topics = profile.get("topics") or []
    if topics:
        parts.append("关注方向：" + "、".join(str(t) for t in topics))
    avoid = profile.get("avoid") or []
    if avoid:
        parts.append("不想看到：" + "、".join(str(t) for t in avoid))
    return "\n".join(parts)


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    prof = build(force="--rebuild" in sys.argv)
    print(json.dumps(prof, ensure_ascii=False, indent=2))
