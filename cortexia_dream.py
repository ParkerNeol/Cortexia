#!/usr/bin/env python3
"""cortexia_dream — 夜间记忆整合

把记忆事实做一次反思式整理：合并重复、找出互相矛盾的条目、给出一句话综述。

门控从便宜到贵：
  1. 距上次整合 >= min_hours（默认 24）
  2. 自上次以来新增/修改的会话日志 >= min_sessions（默认 3）
  3. 抢到锁

自动应用的范围很窄：
  - 只删 LLM 判定为同一事实的重复条目，移入 memory/history/ 并注明被谁取代；
  - 矛盾只写报告，不自动删（记忆是私人的，改错代价比多留一条高）；
  - pinned、task 条目不碰。

产物：
  - .cortexia/dream/journal.jsonl
  - 待处理/dream-YYYY-MM-DD.md（有矛盾或摘要时）
  - .cortexia/dream/state.json（上次运行时间）

用法:
    python cortexia_dream.py --dry-run
    python cortexia_dream.py --force
    python cortexia_dream.py --report
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox
from cortexia_workspace import VAULT_DIR

STATE_NAME = "state.json"
LOCK_NAME = "dream.lock"
JOURNAL_NAME = "journal.jsonl"
REPORT_DIR = "待处理"

DEFAULT_MIN_HOURS = 24
DEFAULT_MIN_SESSIONS = 3
MAX_FACTS = 160
MAX_AUTO_DROPS = 20
MAX_DUPLICATE_GROUPS = 10

SYSTEM_PROMPT = (
    "你是记忆整合器。只做保守判断，拿不准就不动。"
    "只引用清单里出现过的 id，不要编造。"
)

PLAN_INSTRUCTION = """下面是记忆事实清单，每行格式：引用 | 日期 | 类型 | 文本
{facts}

引用格式是 topic#id，因为不同主题文件的 id 会重号。输出时必须原样引用整串，
不要只写 id。

请输出一个 JSON 对象，不要输出别的：
{{"duplicates":[{{"keep":"topic#mem_...","drop":["topic#mem_..."],"reason":"..."}}],
  "contradictions":[{{"old":"topic#mem_...","new":"topic#mem_...","reason":"..."}}],
  "summary":"一句话说明这次整理发现了什么"}}

规则：
- duplicates 只在两条表达同一事实时给；keep 选更完整、更新的一条。
  不要把"相似但不同"的条目合并，例如鱼油和维生素、两个不同项目。
- 最多列 {max_groups} 组 duplicates，超出时只列最确定的。
- contradictions 只在后一条明确推翻前一条时给；不改，只报告。
- 没有可整合的就输出空数组。
- 不引用清单外的引用。
- 不要输出思考过程、解释或 markdown，第一个字符必须是 {{。"""


def _dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "dream"


def state_path(root: str | Path | None = None) -> Path:
    return _dir(root) / STATE_NAME


def lock_path(root: str | Path | None = None) -> Path:
    return _dir(root) / LOCK_NAME


def journal_path(root: str | Path | None = None) -> Path:
    return _dir(root) / JOURNAL_NAME


def report_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / REPORT_DIR


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_state(root: str | Path | None = None) -> dict:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_state(data: dict, root: str | Path | None = None) -> None:
    _write_atomic(state_path(root), json.dumps(data, ensure_ascii=False, indent=2))


def _dream_cfg(cfg: dict | None) -> dict:
    section = (cfg or {}).get("dream")
    return section if isinstance(section, dict) else {}


def _sessions_since(last_iso: str, root: str | Path | None = None) -> int:
    base = Path(root or VAULT_DIR)
    cutoff = 0.0
    if last_iso:
        try:
            cutoff = datetime.fromisoformat(last_iso).timestamp()
        except (TypeError, ValueError):
            cutoff = 0.0
    count = 0
    for sub in ("project/_sessions", "project/_pending"):
        folder = base / sub
        if not folder.exists():
            continue
        for path in folder.glob("*.log"):
            try:
                if path.stat().st_mtime > cutoff:
                    count += 1
            except OSError:
                continue
    return count


def collect_facts(root: str | Path | None = None) -> list[dict]:
    """读取可整合的事实条目，跳过 history、随笔、pinned、task。"""
    from cortexia_session_extract import (
        FACTS_DIR, _is_essay_path, _read_facts,
    )

    if not FACTS_DIR.exists():
        return []
    rows: list[dict] = []
    for path in FACTS_DIR.rglob("*.md"):
        if "history" in path.parts or _is_essay_path(path):
            continue
        topic = path.relative_to(FACTS_DIR).with_suffix("").as_posix()
        for fact in _read_facts(path):
            if fact.get("pinned"):
                continue
            if fact.get("lifecycle") == "task":
                continue
            if fact.get("candidate"):
                continue
            rows.append({
                "ref": f"{topic}#{fact['id']}",
                "id": fact["id"],
                "text": fact["text"],
                "date": fact.get("date", ""),
                "confidence": fact.get("confidence", ""),
                "lifecycle": fact.get("lifecycle", ""),
                "topic": topic,
                "path": path,
            })
    rows.sort(key=lambda row: (row["date"], row["id"]))
    return rows[:MAX_FACTS]


def build_prompt(facts: list[dict]) -> str:
    lines = []
    for row in facts:
        lines.append(
            f"{row['ref']} | {row['date']} | "
            f"{row['lifecycle'] or 'long'} | {row['text']}")
    return PLAN_INSTRUCTION.format(
        facts="\n".join(lines), max_groups=MAX_DUPLICATE_GROUPS)


def _extract_json_object(text: str) -> dict | None:
    """从可能带前后文的输出里找第一个完整的 JSON 对象。"""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escape = False
        for index in range(start, len(text)):
            ch = text[index]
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
                        data = json.loads(text[start:index + 1])
                    except (json.JSONDecodeError, ValueError):
                        break
                    return data if isinstance(data, dict) else None
        start = text.find("{", start + 1)
    return None


def _parse_plan(raw: str) -> dict:
    text = (raw or "").strip()
    if not text or text.startswith("ERROR:"):
        return {}
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        pass
    found = _extract_json_object(text)
    return found or {}


def _append_history(topic: str, line: str) -> None:
    from cortexia_session_extract import _ensure_dir, _history_path

    path = _history_path(topic)
    _ensure_dir(path.parent)
    header = f"# {topic}（历史）\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else header
    if not existing.endswith("\n"):
        existing += "\n"
    _write_atomic(path, existing + line + "\n")


def apply_plan(plan: dict, facts: list[dict],
               root: str | Path | None = None,
               today: str | None = None) -> dict:
    """只应用 duplicates：删重复、移入 history。返回统计。"""
    by_ref = {row["ref"]: row for row in facts}
    by_id: dict[str, list[dict]] = {}
    for row in facts:
        by_id.setdefault(row["id"], []).append(row)

    def resolve(value) -> dict | None:
        ref = str(value or "").strip()
        if ref in by_ref:
            return by_ref[ref]
        candidates = by_id.get(ref) or []
        return candidates[0] if len(candidates) == 1 else None

    today = today or datetime.now().strftime("%Y-%m-%d")
    applied: list[dict] = []
    skipped: list[str] = []
    try:
        from cortexia_session_extract import _facts_guard
        guard = _facts_guard()
    except Exception:
        guard = None

    groups = plan.get("duplicates")
    if not isinstance(groups, list):
        return {"applied": applied, "skipped": skipped}

    for group in groups[:MAX_DUPLICATE_GROUPS]:
        if not isinstance(group, dict):
            continue
        keep_ref = str(group.get("keep") or "")
        drops = group.get("drop")
        reason = str(group.get("reason") or "")
        keep = resolve(keep_ref)
        if not keep or not isinstance(drops, list):
            skipped.append(keep_ref or "?")
            continue
        for drop_value in drops:
            if len(applied) >= MAX_AUTO_DROPS:
                break
            drop = resolve(drop_value)
            if not drop or drop["ref"] == keep["ref"]:
                skipped.append(str(drop_value))
                continue
            path = drop["path"]
            if guard is not None and guard.is_user_modified(path):
                # 用户手改过的事实文件不自动删行
                skipped.append(str(drop_value))
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                skipped.append(str(drop_value))
                continue
            kept_lines = [ln for ln in lines if drop["id"] not in ln]
            if len(kept_lines) == len(lines):
                skipped.append(str(drop_value))
                continue
            new_text = "\n".join(kept_lines) + "\n"
            _write_atomic(path, new_text)
            if guard is not None:
                guard.record_write(path, new_text)
            _append_history(
                drop["topic"],
                f"- {drop['text']}（{drop['id']}，{drop['date']}，{drop['confidence']}）"
                f" → 被 {keep['ref']} 合并（{today}，dream）")
            applied.append({
                "drop": drop["ref"],
                "keep": keep["ref"],
                "text": drop["text"],
                "reason": reason,
            })
    return {"applied": applied, "skipped": skipped}


def _render_report(plan: dict, facts: list[dict], applied: list[dict],
                   today: str) -> str:
    by_ref = {row["ref"]: row for row in facts}
    lines = [f"# 记忆整合 {today}", ""]
    lines.append(f"- 扫描事实：{len(facts)} 条")
    lines.append(f"- 自动合并：{len(applied)} 条")
    contradictions = plan.get("contradictions")
    contradictions = contradictions if isinstance(contradictions, list) else []
    lines.append(f"- 待确认矛盾：{len(contradictions)} 条")
    summary = str(plan.get("summary") or "").strip()
    if summary:
        lines.extend(["", "## 摘要", "", summary])

    if applied:
        lines.extend(["", "## 自动合并"])
        for item in applied:
            lines.append(
                f"- 删除 `{item['drop']}`（{item['text']}）→ 保留 `{item['keep']}`"
                + (f"：{item['reason']}" if item["reason"] else ""))
    else:
        groups = plan.get("duplicates")
        groups = groups if isinstance(groups, list) else []
        lines.extend(["", "## 建议合并（未应用）"])
        shown = 0
        for group in groups[:MAX_DUPLICATE_GROUPS]:
            if not isinstance(group, dict):
                continue
            keep_ref = str(group.get("keep") or "")
            for drop_value in group.get("drop") or []:
                drop = by_ref.get(str(drop_value))
                if not drop:
                    continue
                lines.append(
                    f"- 删除 `{drop['ref']}`（{drop['text']}）→ 保留 `{keep_ref}`"
                    + (f"：{group.get('reason')}" if group.get("reason") else ""))
                shown += 1
        if not shown:
            lines.append("(none)")

    lines.extend(["", "## 待确认矛盾"])
    if contradictions:
        for item in contradictions:
            if not isinstance(item, dict):
                continue
            old_ref = str(item.get("old") or "")
            new_ref = str(item.get("new") or "")
            old = by_ref.get(old_ref)
            new = by_ref.get(new_ref)
            lines.append(f"- `{old_ref}` → `{new_ref}`：{item.get('reason') or ''}")
            if old:
                lines.append(f"  - 旧：{old['text']}（{old['date']}）")
            if new:
                lines.append(f"  - 新：{new['text']}（{new['date']}）")
    else:
        lines.append("(none)")
    return "\n".join(lines).rstrip() + "\n"


def _default_call(system: str, user: str) -> str:
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("dream.consolidate", system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user)
    except Exception:
        return ""


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, call_llm=None, dry_run: bool = False,
        force: bool = False, report_only: bool = False) -> dict:
    now = now or outbox.now_cst()
    section = _dream_cfg(cfg)
    if section.get("enabled") is False:
        return {"skipped": "disabled"}
    min_hours = float(section.get("min_hours") or DEFAULT_MIN_HOURS)
    min_sessions = int(section.get("min_sessions") or DEFAULT_MIN_SESSIONS)

    state = load_state(root)
    last_iso = str(state.get("last_run") or "")
    hours_since = None
    if last_iso:
        try:
            hours_since = (now - datetime.fromisoformat(last_iso)).total_seconds() / 3600
        except (TypeError, ValueError):
            hours_since = None
        if not force and hours_since is not None and hours_since < min_hours:
            return {"skipped": "time", "hours": round(hours_since, 1)}

    sessions = _sessions_since(last_iso, root)
    if not force and sessions < min_sessions:
        return {"skipped": "sessions", "sessions": sessions}

    try:
        with outbox.file_lock(lock_path(root), timeout=0.2):
            facts = collect_facts(root)
            if len(facts) < 4:
                return {"skipped": "few_facts", "facts": len(facts)}
            call = call_llm or _default_call
            raw = call(SYSTEM_PROMPT, build_prompt(facts))
            plan = _parse_plan(raw)
            if not plan:
                return {"error": "llm_plan"}

            applied = []
            proposed_groups = plan.get("duplicates")
            proposed_groups = proposed_groups if isinstance(proposed_groups, list) else []
            proposed = sum(
                len(group.get("drop") or [])
                for group in proposed_groups[:MAX_DUPLICATE_GROUPS]
                if isinstance(group, dict)
            )
            if not dry_run and not report_only:
                result = apply_plan(plan, facts, root=root)
                applied = result["applied"]
                save_state({
                    "last_run": now.isoformat(timespec="seconds"),
                    "last_facts": len(facts),
                    "last_sessions": sessions,
                }, root)

            report_path = ""
            contradictions = plan.get("contradictions")
            has_report = bool(
                applied
                or (isinstance(contradictions, list) and contradictions)
                or str(plan.get("summary") or "").strip()
            )
            if has_report and not dry_run:
                report = _render_report(
                    plan, facts, applied,
                    now.strftime("%Y-%m-%d"))
                target = report_dir(root) / f"dream-{now.strftime('%Y-%m-%d')}.md"
                _write_atomic(target, report)
                report_path = str(target)

            entry = {
                "at": now.isoformat(timespec="seconds"),
                "hours_since": round(hours_since, 1) if hours_since else None,
                "sessions_since": sessions,
                "facts": len(facts),
                "proposed": proposed,
                "applied": [item["drop"] for item in applied],
                "contradictions": len(contradictions) if isinstance(contradictions, list) else 0,
                "summary": str(plan.get("summary") or "").strip(),
                "dry_run": dry_run,
                "report_only": report_only,
            }
            if not dry_run:
                path = journal_path(root)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return {
                "facts": len(facts),
                "proposed": proposed,
                "applied": len(applied),
                "contradictions": entry["contradictions"],
                "report": report_path,
                "summary": entry["summary"],
                "report_only": report_only,
            }
    except TimeoutError:
        return {"skipped": "locked"}


def read_report(root: str | Path | None = None) -> str:
    folder = report_dir(root)
    if not folder.exists():
        return ""
    reports = sorted(folder.glob("dream-*.md"))
    if not reports:
        return ""
    return reports[-1].read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="夜间记忆整合")
    parser.add_argument("--dry-run", action="store_true", help="只生成计划不落盘")
    parser.add_argument("--report-only", action="store_true",
                        help="生成报告但不应用合并，也不推进状态")
    parser.add_argument("--force", action="store_true", help="忽略时间/会话数门控")
    parser.add_argument("--report", action="store_true", help="打印最近一次报告")
    args = parser.parse_args(argv)

    if args.report:
        print(read_report() or "(没有报告)")
        return 0
    stats = run(cfg=outbox.load_config(None), dry_run=args.dry_run,
                force=args.force, report_only=args.report_only)
    print(json.dumps(stats, ensure_ascii=False))
    return 0 if not stats.get("error") else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
