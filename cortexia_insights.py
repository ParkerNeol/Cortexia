#!/usr/bin/env python3
"""cortexia_insights — 会话切面与使用洞察

把会话日志压成结构化切面（目标类型、结果、摩擦点、沟通风格），再汇总成一份
月度报告。和用户画像的分工：

  - cortexia_portrait：长期稳定的偏好与性格；
  - 这里：最近这些会话具体在做什么、卡在哪、结果如何。

不落链图、不进事实层，只写缓存和待处理/ 报告。会话日志格式是
append_session_turn 写的 `### user` / `### assistant`。

存储：.cortexia/insights/facets/<session>.json
报告：待处理/insights-YYYY-MM.md

用法:
    python cortexia_insights.py --limit 30
    python cortexia_insights.py --rebuild --limit 10
    python cortexia_insights.py --report
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from cortexia_workspace import VAULT_DIR

FACETS_DIR = ".cortexia/insights/facets"
REPORT_DIR = "待处理"
MAX_LOG_CHARS = 12_000
DEFAULT_LIMIT = 30

SYSTEM_PROMPT = (
    "你是会话分析器。只根据给定会话判断，拿不准就用最保守的选项。"
    "只输出 JSON，不要解释。"
)

FACET_PROMPT = """分析下面这段人机对话，输出一个 JSON 对象，第一个字符必须是 {{：
{{"goal_category":"开发|学习|生活|健康|情感|事务|其他",
  "outcome":"完成|部分完成|未完成|仅讨论",
  "friction":["最多三条，用户卡住或反复纠正的地方；没有就空数组"],
  "style":["最多三条用户沟通风格标签，如 简洁/直接/需要细节/边做边改"],
  "notable":"一句话，值得以后记住的"}}

对话：
{text}"""

NARRATIVE_PROMPT = """下面是最近一段时间的会话切面统计。写 2-3 段短分析，用第二人称"你"，
指出真实的使用模式和改进点，不要泛泛而谈，不要复述统计数字表。

统计：
{data}

会话备忘：
{notable}"""

_ROLE_RE = re.compile(r"^#{2,6}\s*(user|assistant)\b.*$", re.I | re.M)


def _dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / FACETS_DIR


def _safe(session_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "")).strip("._")
    return s or "default"


def facets_path(session_id: str, root: str | Path | None = None) -> Path:
    return _dir(root) / f"{_safe(session_id)}.json"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def parse_turns(text: str) -> list[tuple[str, str]]:
    parts = _ROLE_RE.split(text or "")
    turns: list[tuple[str, str]] = []
    for index in range(1, len(parts) - 1, 2):
        role = parts[index].lower()
        content = parts[index + 1].strip()
        if content:
            turns.append((role, content))
    return turns


def _session_text(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    turns = parse_turns(text)
    if not turns:
        return ""
    lines = []
    for role, content in turns:
        if len(content) > 2000:
            content = content[:2000] + "…"
        lines.append(f"{'用户' if role == 'user' else '助手'}：{content}")
    joined = "\n\n".join(lines)
    if len(joined) > MAX_LOG_CHARS:
        joined = joined[:MAX_LOG_CHARS] + "\n…（已截断）"
    return joined


def _extract_json(text: str) -> dict:
    raw = (text or "").strip()
    if not raw or raw.startswith("ERROR:"):
        return {}
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n", "", raw)
        raw = re.sub(r"\n```$", "", raw)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        pass
    start = raw.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escape = False
        for index in range(start, len(raw)):
            ch = raw[index]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(raw[start:index + 1])
                    except (json.JSONDecodeError, ValueError):
                        break
                    return data if isinstance(data, dict) else {}
        start = raw.find("{", start + 1)
    return {}


def _normalize_facets(data: dict) -> dict:
    def tags(value, limit: int) -> list[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        out = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text[:40])
        return out[:limit]

    return {
        "goal_category": str(data.get("goal_category") or "其他").strip()[:20],
        "outcome": str(data.get("outcome") or "仅讨论").strip()[:20],
        "friction": tags(data.get("friction"), 3),
        "style": tags(data.get("style"), 3),
        "notable": str(data.get("notable") or "").strip()[:200],
    }


def _default_call(system: str, user: str, tier: str = "") -> str:
    op_key = "insights.narrative" if tier == "capable" else "insights.facets"
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation(op_key, system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user, tier=tier)
    except Exception:
        return ""


def scan_sessions(root: str | Path | None = None,
                  limit: int = DEFAULT_LIMIT) -> list[dict]:
    base = Path(root or VAULT_DIR) / "project" / "_sessions"
    if not base.exists():
        return []
    paths = [p for p in base.glob("*.log") if p.is_file()]
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out: list[dict] = []
    for path in paths:
        if len(out) >= max(0, limit):
            break
        try:
            mtime = path.stat().st_mtime
            size = path.stat().st_size
        except OSError:
            continue
        if size < 80:
            continue
        text = _session_text(path)
        if text.count("用户：") < 2:
            continue
        out.append({
            "id": path.stem,
            "path": path,
            "mtime": mtime,
            "text": text,
        })
    return out


def run(limit: int = DEFAULT_LIMIT, rebuild: bool = False,
        root: str | Path | None = None, call_llm=None,
        now: datetime | None = None) -> dict:
    call = call_llm or (lambda system, user: _default_call(system, user, "fast"))
    sessions = scan_sessions(root, limit)
    stats = {"scanned": len(sessions), "built": 0, "cached": 0,
             "failed": 0, "skipped": 0}
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    for session in sessions:
        target = facets_path(session["id"], root)
        if not rebuild and target.exists():
            try:
                cached = json.loads(target.read_text(encoding="utf-8"))
                if abs(float(cached.get("mtime") or 0) - session["mtime"]) < 1:
                    stats["cached"] += 1
                    continue
            except Exception:
                pass
        raw = call(SYSTEM_PROMPT, FACET_PROMPT.format(text=session["text"]))
        facets = _normalize_facets(_extract_json(raw))
        if not facets.get("notable") and facets.get("goal_category") == "其他":
            stats["failed"] += 1
            continue
        _write_atomic(target, json.dumps({
            "session_id": session["id"],
            "mtime": session["mtime"],
            "facets": facets,
            "at": stamp,
        }, ensure_ascii=False, indent=2))
        stats["built"] += 1
    return stats


def load_facets(root: str | Path | None = None) -> list[dict]:
    folder = _dir(root)
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        facets = data.get("facets")
        if isinstance(facets, dict):
            out.append({"session_id": data.get("session_id") or path.stem,
                        "facets": facets})
    return out


def build_report(root: str | Path | None = None, call_llm=None,
                 now: datetime | None = None,
                 month: str | None = None) -> dict:
    now = now or datetime.now()
    month = month or now.strftime("%Y-%m")
    rows = load_facets(root)
    if not rows:
        return {"report": "", "sessions": 0}
    category = Counter(r["facets"].get("goal_category") or "其他" for r in rows)
    outcome = Counter(r["facets"].get("outcome") or "仅讨论" for r in rows)
    friction = Counter(
        item for r in rows for item in (r["facets"].get("friction") or []))
    style = Counter(
        item for r in rows for item in (r["facets"].get("style") or []))
    notable = [r["facets"].get("notable") for r in rows
               if r["facets"].get("notable")]

    call = call_llm or (lambda system, user: _default_call(system, user, "capable"))
    data_text = "\n".join([
        f"会话数：{len(rows)}",
        "目标类型：" + "、".join(f"{k} {v}" for k, v in category.most_common()),
        "结果：" + "、".join(f"{k} {v}" for k, v in outcome.most_common()),
        "高频摩擦：" + "、".join(f"{k} {v}" for k, v in friction.most_common(8)),
        "沟通风格：" + "、".join(f"{k} {v}" for k, v in style.most_common(8)),
    ])
    narrative = call(
        "你写使用洞察。只根据统计和备忘，不编造。不要用星号。",
        NARRATIVE_PROMPT.format(data=data_text,
                                notable="\n".join(f"- {n}" for n in notable[:20])))

    lines = [f"# 使用洞察 {month}", "", f"- 分析会话：{len(rows)} 条", ""]
    lines.extend(["## 目标类型", ""])
    lines.extend(f"- {k}：{v}" for k, v in category.most_common())
    lines.extend(["", "## 结果", ""])
    lines.extend(f"- {k}：{v}" for k, v in outcome.most_common())
    lines.extend(["", "## 高频摩擦", ""])
    if friction:
        lines.extend(f"- {k}：{v}" for k, v in friction.most_common(10))
    else:
        lines.append("(none)")
    lines.extend(["", "## 沟通风格", ""])
    if style:
        lines.extend(f"- {k}：{v}" for k, v in style.most_common(10))
    else:
        lines.append("(none)")
    lines.extend(["", "## 分析", "", (narrative or "").strip() or "(none)"])
    lines.extend(["", "## 会话备忘", ""])
    lines.extend(f"- {n}" for n in notable[:20])
    report = "\n".join(lines).rstrip() + "\n"
    target = Path(root or VAULT_DIR) / REPORT_DIR / f"insights-{month}.md"
    _write_atomic(target, report)
    return {"report": str(target), "sessions": len(rows)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="会话切面与使用洞察")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help="最近多少个会话")
    parser.add_argument("--rebuild", action="store_true", help="忽略缓存重新抽取")
    parser.add_argument("--report", action="store_true", help="只生成报告")
    parser.add_argument("--month", help="报告月份，默认当前月，如 2026-12")
    args = parser.parse_args(argv)

    if args.report:
        print(json.dumps(build_report(month=args.month), ensure_ascii=False))
        return 0
    stats = run(limit=args.limit, rebuild=args.rebuild)
    print(json.dumps(stats, ensure_ascii=False))
    report = build_report(month=args.month)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
