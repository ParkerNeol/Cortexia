#!/usr/bin/env python3
"""cortexia_idea_review — 想法笔记的定期回顾。

灵光一现记下来的时候是不成形的；过了几天再看，才知道它值不值得做。
这个模块负责把「躺在 知识/ 里 status: 待验证 的想法」重新捞出来，
隔一段时间主动提醒一次，直到它被验证、被放弃，或者被推进。

扫描范围：memory/随笔/ 与 知识/ 下所有 .md，frontmatter type: 想法 且 status: 待验证。
排序依据：last_reviewed 距今天数（缺省用文件 mtime），越久没碰越靠前。

用法:
    python cortexia_idea_review.py --list
    python cortexia_idea_review.py --list --all
    python cortexia_idea_review.py --once --dry-run
    python cortexia_idea_review.py --once --at 2026-12-15T20:30

配置（.cortexia/proactive.json 的 idea_review 段，全部可缺省）:
    enabled       默认 false，要开才推
    at            默认 "20:30"，当天这个点之后才推
    overdue_days  默认 3，last_reviewed 距今不足这么多天的不催
    max_items     默认 2，一条消息里最多列几篇
    every_days    默认 2，同一篇笔记至少隔这么多天才再催一次（读数据文件的 last_push）
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox
from cortexia_frontmatter import parse_frontmatter

VAULT_DIR = outbox.VAULT_DIR
IDEA_ROOTS = ("memory/随笔", "知识")
STATE_NAME = "idea_review.json"

DEFAULT_CFG = {
    "enabled": False,
    "at": "20:30",
    "overdue_days": 3,
    "max_items": 2,
    "every_days": 2,
}


# ---------------------------------------------------------------------------
# 状态文件
# ---------------------------------------------------------------------------

def state_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "proactive" / STATE_NAME


def load_state(root: str | Path | None = None) -> dict:
    path = state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, root: str | Path | None = None) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 扫描与打分
# ---------------------------------------------------------------------------

def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:len(fmt) + 2].strip(), fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _first_heading(body: str) -> str:
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            return line.lstrip("#").strip()
        break
    return ""


def load_ideas(root: str | Path | None = None, include_settled: bool = False) -> list[dict]:
    """扫出所有想法笔记。include_settled=True 时连已验证/已放弃一起返回。"""
    root_dir = Path(root or VAULT_DIR)
    ideas: list[dict] = []
    for name in IDEA_ROOTS:
        base = root_dir / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if not text.startswith("---"):
                continue
            fm, body = parse_frontmatter(text)
            if str(fm.get("type") or "").strip() != "想法":
                continue
            status = str(fm.get("status") or "待验证").strip()
            if not include_settled and status != "待验证":
                continue
            last = _as_date(fm.get("last_reviewed"))
            if last is None:
                try:
                    last = datetime.fromtimestamp(path.stat().st_mtime).date()
                except OSError:
                    last = None
            title = _first_heading(body) or path.stem
            if title.startswith("想法:"):
                title = title.split(":", 1)[1].strip() or path.stem
            ideas.append({
                "path": str(path),
                "rel": path.relative_to(root_dir).as_posix(),
                "title": title,
                "status": status,
                "trigger": str(fm.get("trigger") or "").strip(),
                "domain": fm.get("domain") or [],
                "last_reviewed": last.isoformat() if last else "",
                "activation_count": fm.get("activation_count") or 0,
                "confidence": fm.get("confidence"),
            })
    return ideas


def rank_ideas(ideas: list[dict], now: datetime,
               pushed: dict | None = None, every_days: int = 2) -> list[dict]:
    """按「最久没被看待」排序；最近刚推过的不进候选。"""
    pushed = pushed or {}
    today = now.date()
    ranked = []
    for idea in ideas:
        last = _as_date(idea.get("last_reviewed"))
        idle = (today - last).days if last else 999
        stamp = _as_date(pushed.get(idea["rel"]))
        if stamp and (today - stamp).days < every_days:
            continue
        ranked.append({**idea, "idle_days": idle})
    ranked.sort(key=lambda x: (x["idle_days"], -float(x.get("confidence") or 0)), reverse=True)
    return ranked


# ---------------------------------------------------------------------------
# 推送
# ---------------------------------------------------------------------------

def _cfg_part(cfg: dict) -> dict:
    merged = dict(DEFAULT_CFG)
    merged.update((cfg or {}).get("idea_review") or {})
    return merged


def _past_clock(now: datetime, hhmm: str) -> bool:
    try:
        hour, minute = (int(x) for x in str(hhmm).split(":", 1))
    except (TypeError, ValueError):
        hour, minute = 20, 30
    return now.hour * 60 + now.minute >= hour * 60 + minute


def render_review(items: list[dict]) -> str:
    lines = ["有几条想法还悬着，挑出来给你看一眼："]
    for idea in items:
        tail = f"（{idea['idle_days']} 天没动）" if idea.get("idle_days") is not None else ""
        lines.append(f"\n{idea['title']}{tail}")
        if idea.get("trigger"):
            lines.append(f"当时记的钩子：{idea['trigger']}")
        lines.append(f"位置：{idea['rel']}")
    lines.append("\n想推进就推进，想废就改成 status: 已放弃，别让它一直挂着。")
    return "\n".join(lines)


def review(now: datetime | None = None, root: str | Path | None = None,
           cfg: dict | None = None, dry_run: bool = False,
           force: bool = False) -> dict:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    part = _cfg_part(cfg)
    if not part.get("enabled", False):
        return {"skipped": "disabled"}
    if not force and not _past_clock(now, str(part.get("at") or "20:30")):
        return {"skipped": "not_time"}

    ideas = load_ideas(root)
    if not ideas:
        return {"ideas": 0}

    state = load_state(root)
    pushed = state.get("pushed") or {}
    ranked = rank_ideas(ideas, now, pushed,
                        every_days=int(part.get("every_days") or 2))
    overdue_days = int(part.get("overdue_days") or 3)
    candidates = [x for x in ranked if x["idle_days"] >= overdue_days]
    if not candidates:
        return {"ideas": len(ideas), "skipped": "none_overdue"}

    picked = candidates[: int(part.get("max_items") or 2)]
    if dry_run:
        return {
            "ideas": len(ideas),
            "dry_run": True,
            "would_push": [x["rel"] for x in picked],
        }
    key = f"idea_review:{now.strftime('%Y-%m-%d')}"
    item = outbox.enqueue(
        "idea", key, "想法回顾", render_review(picked),
        priority="low", root=root, now=now, cfg=cfg,
        data={"paths": [x["rel"] for x in picked]},
    )
    if item is None:
        return {"ideas": len(ideas), "skipped": "dedupe_or_quiet"}

    stamp = now.date().isoformat()
    for x in picked:
        pushed[x["rel"]] = stamp
    kept = {k: v for k, v in pushed.items()
            if any(k == x["rel"] for x in load_ideas(root, include_settled=True))}
    state["pushed"] = kept
    if not dry_run:
        save_state(state, root)
    return {"ideas": len(ideas), "enqueued": 1, "paths": [x["rel"] for x in picked]}


# ---------------------------------------------------------------------------
# 话题命中（给对话层用：聊到相关的东西时能不能想起这条想法）
# ---------------------------------------------------------------------------

def match_ideas(text: str, root: str | Path | None = None, limit: int = 3) -> list[dict]:
    """按 trigger 与标题做朴素匹配，返回可能相关的想法。"""
    if not text:
        return []
    hay = text.lower()
    hits = []
    for idea in load_ideas(root):
        score = 0
        for token in str(idea.get("trigger") or "").replace("、", " ").replace("/", " ").split():
            token = token.strip().lower()
            if len(token) >= 2 and token in hay:
                score += 2
        for token in idea["title"].replace("，", " ").replace("、", " ").split():
            token = token.strip().lower()
            if len(token) >= 2 and token in hay:
                score += 1
        if score:
            hits.append({**idea, "score": score})
    hits.sort(key=lambda x: (x["score"], x.get("idle_days") or 0), reverse=True)
    return hits[:limit]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="想法笔记定期回顾")
    parser.add_argument("--list", action="store_true", help="列出待验证的想法")
    parser.add_argument("--all", action="store_true", help="连已验证/已放弃一起列")
    parser.add_argument("--once", action="store_true", help="跑一轮回顾推送")
    parser.add_argument("--dry-run", action="store_true", help="只算不发、不写状态")
    parser.add_argument("--force", action="store_true", help="忽略 at 时间门槛")
    parser.add_argument("--at", help="指定当前时间 ISO，用于调试")
    parser.add_argument("--match", help="按关键词找相关想法")
    args = parser.parse_args(argv)

    now = datetime.fromisoformat(args.at) if args.at else outbox.now_cst()

    if args.match:
        hits = match_ideas(args.match)
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0

    if args.list or not args.once:
        ideas = load_ideas(include_settled=args.all)
        ranked = rank_ideas(ideas, now)
        if not ranked:
            print("没有待验证的想法")
            return 0
        for idea in ranked:
            print(f"[{idea['idle_days']}天] {idea['title']}  {idea['rel']}")
            if idea.get("trigger"):
                print(f"     钩子: {idea['trigger']}")
        return 0

    stats = review(now=now, dry_run=args.dry_run, force=args.force)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())