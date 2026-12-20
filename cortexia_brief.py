#!/usr/bin/env python3
"""cortexia_brief — 精简版晨报（M4）

每天扫一遍，有内容才推。内容：
  1. 昨天干了啥：前一天会话的实际内容 + 昨天完成的承诺
  2. 今日日程：今天要做的事
  3. 今天到期 / 逾期承诺

不推待提取会话、停滞项目这类系统状态。

有内容 → 写入统一 outbox，由企业微信网关/桌面通知发出。
没内容 → 不写，不打扰。

用法:
    python cortexia_brief.py                 # 生成今天的晨报
    python cortexia_brief.py --dry-run       # 只打印，不写文件
    python cortexia_brief.py --date 2026-11-28
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

VAULT_DIR = Path(__import__("os").environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
BRIEFS_DIR = VAULT_DIR / ".cortexia" / "briefs"

# 单节最多列几条
MAX_PER_SECTION = 6
# 晨报回顾最多读几个会话
MAX_SESSIONS = 8
# 每个会话喂给 LLM 的字符数
SESSION_SNIPPET_CHARS = 2500
# 所有会话合计上限
TOTAL_SNIPPET_CHARS = 12000


def _load_commitments() -> list[dict]:
    try:
        from cortexia_session_extract import load_commitments
        return load_commitments()
    except Exception:
        return []


def _todays_events(now: datetime) -> list[dict]:
    """今天的日程，供晨报带出。"""
    try:
        from cortexia_schedule import events_on, start_datetime
    except Exception:
        return []
    out = []
    for event in events_on(now.date(), root=VAULT_DIR):
        start = start_datetime(event)
        if event.get("all_day") or not start:
            when = "全天"
        else:
            when = start.strftime("%H:%M")
        text = f"{when} {event.get('title', '')}"
        if event.get("place"):
            text += f"（{event['place']}）"
        out.append({"text": text, "id": event.get("id", "")})
    return out


# ---------------------------------------------------------------------------
# 昨天干了啥
# ---------------------------------------------------------------------------

def _first_user_message(text: str, limit: int = 80) -> str:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^###\s+user", line.strip()):
            chunks = []
            for follow in lines[i + 1:]:
                if follow.strip().startswith("### "):
                    break
                if follow.strip():
                    chunks.append(follow.strip())
            if chunks:
                return " ".join(chunks)[:limit]
    return ""


def _yesterday_sessions(now: datetime) -> list[dict]:
    """读取昨晚（前一天 00:00 到现在）有内容的会话日志。"""
    start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                              microsecond=0)
    end = now
    candidates = []
    seen = set()
    tz = now.tzinfo
    for sub in ("_sessions", "_pending"):
        directory = VAULT_DIR / "project" / sub
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.log")):
            if path.name.startswith("."):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=tz)
            if not (start <= mtime <= end):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if len(text.strip()) < 20 or "### " not in text:
                continue
            digest = hashlib.sha1(text.strip()[:800].encode("utf-8")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            candidates.append({
                "id": path.stem,
                "mtime": mtime.isoformat(),
                "text": text,
                "path": str(path),
            })
    candidates.sort(key=lambda item: item["mtime"])
    return candidates[-MAX_SESSIONS:]


def _completed_yesterday(now: datetime) -> list[str]:
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    out = []
    for commitment in _load_commitments():
        if commitment.get("status") != "done":
            continue
        if (commitment.get("done_at") or "")[:10] == yesterday:
            text = str(commitment.get("text") or "").strip()
            if text:
                out.append(text)
    return out


_SYSTEM = (
    "你在写个人晨报的“昨天干了啥”。根据会话记录和已完成事项，"
    "总结用户昨天实际做了什么、推进了什么。只输出 JSON。"
)


def _default_call_llm(system: str, user: str, tier: str = "") -> str:
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("brief.summary", system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user, tier=tier)
    except Exception:
        return ""


def _parse_items(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    match = re.search(r"\{.*\}", text, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            items = data.get("items") if isinstance(data, dict) else data
            if isinstance(items, list):
                return [str(x).strip() for x in items if str(x).strip()]
        except (ValueError, TypeError):
            pass
    match = re.search(r"\[.*\]", text, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except (ValueError, TypeError):
            pass
    return []


def _fallback_items(sessions: list[dict], completed: list[str]) -> list[str]:
    items = [f"完成：{text}" for text in completed]
    for session in sessions:
        first = _first_user_message(session["text"])
        if first:
            items.append(f"聊到：{first}")
    if not items:
        items = [f"聊过：{session['id']}" for session in sessions]
    return items[:MAX_PER_SECTION]


def _summarize_yesterday(sessions: list[dict], completed: list[str],
                         call_llm=None) -> list[str]:
    if not sessions and not completed:
        return []
    call_llm = call_llm or _default_call_llm

    parts = []
    used = 0
    for session in sessions:
        snippet = session["text"][:SESSION_SNIPPET_CHARS]
        if used + len(snippet) > TOTAL_SNIPPET_CHARS:
            break
        parts.append(f"## 会话 {session['id']}\n{snippet}")
        used += len(snippet)
    if completed:
        parts.append("## 已完成事项\n" + "\n".join(f"- {x}" for x in completed))

    user = (
        "\n\n".join(parts)
        + "\n\n输出格式：{\"items\": [\"一句话\", ...]}\n"
        "规则：\n"
        "- 按项目/主题分条，每条一句话，最多 6 条。\n"
        "- 只写昨天实际做了什么、推进了什么、完成了什么；不写计划、不写寒暄。\n"
        "- 不要提“待提取会话”“停滞项目”这类系统状态。\n"
        "- 没有实质内容就输出 {\"items\": []}。\n"
        "- 不要输出 JSON 以外的文字。"
    )
    items = _parse_items(call_llm(_SYSTEM, user, "fast"))
    return (items or _fallback_items(sessions, completed))[:MAX_PER_SECTION]


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

def collect(now: datetime | None = None, call_llm=None) -> dict:
    """扫一遍数据源，返回分节内容。"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    now_iso = now.isoformat(timespec="seconds")

    commitments = _load_commitments()
    open_c = [c for c in commitments if c.get("status") == "open"]

    due_today = []
    overdue = []
    for c in open_c:
        due = (c.get("due") or "")[:10]
        if not due:
            continue
        if due == today:
            due_today.append(c)
        elif due < today:
            overdue.append(c)

    sessions = _yesterday_sessions(now)
    completed = _completed_yesterday(now)
    recap = _summarize_yesterday(sessions, completed, call_llm=call_llm)
    today_events = _todays_events(now)

    sections = []
    if recap:
        sections.append({
            "key": "yesterday",
            "title": "昨天干了啥",
            "items": [{"text": item} for item in recap[:MAX_PER_SECTION]],
        })
    if today_events:
        sections.append({
            "key": "schedule",
            "title": "今日日程",
            "items": today_events[:MAX_PER_SECTION],
        })
    if overdue:
        sections.append({
            "key": "overdue",
            "title": "逾期承诺",
            "items": [{"text": c["text"], "due": (c.get("due") or "")[:10], "id": c["id"]}
                      for c in overdue[:MAX_PER_SECTION]],
        })
    if due_today:
        sections.append({
            "key": "due_today",
            "title": "今天到期",
            "items": [{"text": c["text"], "due": (c.get("due") or "")[:10], "id": c["id"]}
                      for c in due_today[:MAX_PER_SECTION]],
        })

    try:
        from cortexia_experience import summary as experience_summary
        from cortexia_experience import rule_stats as experience_rules
        stats = experience_summary(days=7)
        rules = experience_rules()
        items = []
        if stats["fails"]:
            items.append({
                "text": (f"近 7 天工具失败 {stats['fails']} 次，"
                         f"{stats['signatures']} 类，"
                         f"其中 {stats['repeated']} 类重复出现"),
            })
        live_rules = rules["counts"]["active"] + rules["counts"]["candidate"]
        if live_rules:
            items.append({
                "text": (f"规则：生效 {rules['counts']['active']} / "
                         f"候选 {rules['counts']['candidate']}"),
            })
        last = rules.get("last") or {}
        if (last.get("at") or "")[:10] == now.strftime("%Y-%m-%d"):
            items.append({
                "text": (f"今日抽象：新增 {last.get('new', 0)} / "
                         f"更新 {last.get('updated', 0)} / "
                         f"淘汰 {last.get('retired', 0)}"),
            })
        if stats["ready"] and not items:
            items.append({"text": "数据已到阈值，每日归纳会自动跑"})
        if items:
            sections.append({
                "key": "experience",
                "title": "经验层",
                "items": items,
            })
    except Exception:
        pass

    return {
        "date": today,
        "generated_at": now_iso,
        "sections": sections,
        "empty": not sections,
    }


def render_markdown(brief: dict) -> str:
    """把晨报渲染成企业微信 markdown。"""
    lines = [f"**晨报 · {brief['date']}**", ""]
    for sec in brief["sections"]:
        lines.append(f"**{sec['title']}**")
        for item in sec["items"]:
            if "due" in item:
                lines.append(f"- {item['text']}（{item['due']}）")
            else:
                lines.append(f"- {item['text']}")
        lines.append("")
    return "\n".join(lines).strip()


def write_pending(brief: dict) -> Path | None:
    """写 pending 文件，给企业微信网关轮询。空晨报不写。"""
    if brief["empty"]:
        return None
    BRIEFS_DIR.mkdir(parents=True, exist_ok=True)
    out = BRIEFS_DIR / f"pending-{brief['date']}.json"
    out.write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def enqueue_brief(brief: dict, now: datetime | None = None) -> dict | None:
    """把晨报放进统一出站队列，和守护进程共用去重键。"""
    if brief["empty"]:
        return None
    try:
        import cortexia_outbox as outbox
    except ImportError:
        return None
    now = now or datetime.now()
    return outbox.enqueue(
        "brief", f"brief:{brief['date']}", "晨报",
        render_markdown(brief), priority="normal",
        root=VAULT_DIR, now=now,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="精简版晨报")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    parser.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（调试用）")
    args = parser.parse_args()

    now = datetime.now()
    if args.date:
        try:
            now = datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            print(f"  日期格式错误: {args.date}")
            return

    brief = collect(now)

    if brief["empty"]:
        print("  今天没有需要你处理的事，不推送。")
        return

    print(render_markdown(brief))

    if not args.dry_run:
        item = enqueue_brief(brief, now=now)
        if item:
            print(f"\n  [OK] 已写入待推送: {item['id']}")
        else:
            print("  未推送：今天已经发过，或达到每日上限。")


if __name__ == "__main__":
    main()
