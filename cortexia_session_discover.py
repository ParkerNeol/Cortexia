#!/usr/bin/env python3
"""cortexia_session_discover — 自动发现本机 agent 会话文件

扫描本机各 agent 的会话记录（Claude Code 的 ~/.claude/projects/*/*.jsonl、
CodeBuddy/WorkBuddy 的 ~/.codebuddy|.workbuddy/projects/*/*.jsonl、Codex 的
~/.codex/sessions/**/*.jsonl），把已经安静下来的会话转成 Cortexia 的标准
会话日志写入 project/_pending/，交给现有的 session-auto 做三层提取。

同时把会话文件里真实的 token / cache 字段写进 .cortexia/llm_usage.jsonl，
并带上 cache_read_tokens / cache_creation_tokens / agent / session_id，
供后续做上下文压缩与缓存命中调优。

去重策略：
- 状态存在 .cortexia/session_discovery.json，按路径记录 size/mtime_ns；
  没变化的文件直接跳过，不重复解析、不重复导入。
- mtime 太新的文件（默认 10 分钟内还在写）先跳过，等它安静下来。
- 同一会话文件后续被追加（用户 resume 了旧会话）时：如果上次的 pending
  日志还没被提取，就原地覆盖成最新全文；如果已经被提取过，则按 _r2、
  _r3 递增导入修订版。
- 用量按消息 ID 去重，只把新出现的 assistant 调用追加进 llm_usage.jsonl。

用法:
    python cortexia-ai.py session-discover
    python cortexia-ai.py session-discover --dry-run
    python cortexia-ai.py session-discover --days 7 --no-spawn
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import cortexia_outbox as outbox
from cortexia_journal import atomic_write_json, atomic_write_text

try:
    import cortexia_llm_meter as meter
except ImportError:  # pragma: no cover - 极端情况下的自保护
    meter = None

VAULT_DIR = outbox.VAULT_DIR
CST = timezone(timedelta(hours=8))

STATE_FILENAME = "session_discovery.json"
LOCK_FILENAME = "session_discovery.lock"
USAGE_FILENAME = "llm_usage.jsonl"

DEFAULT_AGENTS = ("claude-code", "codebuddy", "workbuddy", "codex")
DEFAULT_MAX_TURN_CHARS = 20000

# 这些用户消息是 CLI 注入的本地命令/系统提示，不是真正的对话内容
_USER_NOISE_PREFIXES = (
    "<local-command-caveat",
    "<local-command-stdout",
    "<command-name",
    "<command-message",
    "<command-args",
    "<bash-stdout",
    "<bash-stderr",
    "<system-reminder",
    "<task-notification",
    "<environment_context",
    "<user_instructions",
    "<turn_aborted",
    "<user-prompt-submit-hook",
)
_COMPACT_CONTINUATION_PREFIX = (
    "This session is being continued from a previous conversation"
)

_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder\b[^>]*>.*?</system-reminder>", re.DOTALL | re.IGNORECASE
)
_SAFE_NAME_RE = re.compile(r"[^\w.-]+", re.UNICODE)


# ---------------------------------------------------------------------------
# 路径与状态
# ---------------------------------------------------------------------------

def state_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / STATE_FILENAME


def lock_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / LOCK_FILENAME


def pending_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / "project" / "_pending"


def _load_state(root: str | Path | None = None) -> dict:
    path = state_path(root)
    if not path.exists():
        return {"version": 1, "files": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "files": {}}
    if not isinstance(data, dict):
        return {"version": 1, "files": {}}
    if not isinstance(data.get("files"), dict):
        data["files"] = {}
    data.setdefault("version", 1)
    return data


# ---------------------------------------------------------------------------
# 时间与文本工具
# ---------------------------------------------------------------------------

def _parse_dt(raw) -> Optional[datetime]:
    """把 ISO 字符串或秒/毫秒时间戳解析成 CST 时间。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        if value <= 0:
            return None
        if value > 1e11:  # 毫秒时间戳
            value /= 1000.0
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(CST)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_dt(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def _clean_text(text: str, role: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = _SYSTEM_REMINDER_RE.sub("", text).strip()
    if not cleaned:
        return ""
    if role == "user":
        low = cleaned.lower()
        if low.startswith(_USER_NOISE_PREFIXES):
            return ""
        if cleaned.startswith(_COMPACT_CONTINUATION_PREFIX):
            return ""
    return cleaned


def _content_text(content, role: str, allowed_types: set[str]) -> str:
    """从 message.content（字符串或 block 列表）里取纯文本。"""
    if isinstance(content, str):
        return _clean_text(content, role)
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            cleaned = _clean_text(block, role)
            if cleaned:
                parts.append(cleaned)
            continue
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")
        if allowed_types and btype not in allowed_types:
            continue
        raw = block.get("text")
        if not isinstance(raw, str):
            raw = block.get("content") if isinstance(block.get("content"), str) else ""
        cleaned = _clean_text(raw, role)
        if cleaned:
            parts.append(cleaned)
    return "\n\n".join(parts)


def _append_turn(turns: list[dict], role: str, dt: Optional[datetime],
                 content: str, max_turn_chars: int) -> None:
    if not content:
        return
    if max_turn_chars and len(content) > max_turn_chars:
        content = content[:max_turn_chars] + "\n...[已截断]"
    hms = dt.strftime("%H:%M:%S") if dt else ""
    if turns and turns[-1]["role"] == role:
        merged = turns[-1]["content"] + "\n\n" + content
        cap = max_turn_chars * 2 if max_turn_chars else 0
        if cap and len(merged) > cap:
            merged = merged[:cap] + "\n...[已截断]"
        turns[-1]["content"] = merged
        if not turns[-1]["time"] and hms:
            turns[-1]["time"] = hms
        return
    turns.append({"role": role, "time": hms, "content": content})


def _make_usage(dt: Optional[datetime], model, prompt: int, completion: int,
                cache_read: int = 0, cache_creation: int = 0,
                message_id: str = "") -> Optional[dict]:
    prompt = int(prompt or 0)
    completion = int(completion or 0)
    cache_read = int(cache_read or 0)
    cache_creation = int(cache_creation or 0)
    if prompt + completion + cache_read + cache_creation <= 0:
        return None
    ts = (dt or datetime.now(CST)).isoformat(timespec="seconds")
    return {
        "ts": ts,
        "model": str(model or ""),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
        "message_id": str(message_id or ""),
    }


def _iter_jsonl(path: Path):
    """逐行产出 (行号, dict)，坏行直接跳过。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield lineno, obj
    except OSError:
        return


# ---------------------------------------------------------------------------
# 各 agent 的会话解析器
# ---------------------------------------------------------------------------

def parse_claude_jsonl(path: Path, agent: str = "claude-code",
                       max_turn_chars: int = DEFAULT_MAX_TURN_CHARS) -> dict:
    """解析 Claude Code 的 ~/.claude/projects/<编码路径>/<uuid>.jsonl。"""
    turns: list[dict] = []
    usage: list[dict] = []
    usage_seen: set[str] = set()
    text_seen: set[str] = set()
    title = ""
    cwd = ""
    session_id = path.stem
    started: Optional[datetime] = None
    last_dt: Optional[datetime] = None
    mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=CST)

    for lineno, obj in _iter_jsonl(path):
        otype = obj.get("type")
        if otype == "ai-title":
            text = str(obj.get("aiTitle") or "").strip()
            if text:
                title = text
            continue
        if not cwd and isinstance(obj.get("cwd"), str) and obj.get("cwd"):
            cwd = obj["cwd"]
        if session_id == path.stem and isinstance(obj.get("sessionId"), str) and obj.get("sessionId"):
            session_id = obj["sessionId"]
        if obj.get("isSidechain") or obj.get("isMeta"):
            continue
        if otype not in ("user", "assistant"):
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        dt = _parse_dt(obj.get("timestamp"))
        if dt:
            last_dt = dt
            if started is None:
                started = dt
        role = "user" if otype == "user" else "assistant"
        if role == "user":
            content = _content_text(msg.get("content"), "user", {"text"})
            if content:
                _append_turn(turns, "user", dt or last_dt, content, max_turn_chars)
            continue

        mid = str(msg.get("id") or obj.get("uuid") or f"line:{lineno}")
        content = _content_text(msg.get("content"), "assistant", {"text"})
        if content and mid not in text_seen:
            text_seen.add(mid)
            _append_turn(turns, "assistant", dt or last_dt, content, max_turn_chars)
        raw_usage = msg.get("usage")
        if isinstance(raw_usage, dict):
            if mid in usage_seen:
                continue
            input_tokens = int(raw_usage.get("input_tokens") or 0)
            cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
            cache_creation = int(raw_usage.get("cache_creation_input_tokens") or 0)
            output_tokens = int(raw_usage.get("output_tokens") or 0)
            # Anthropic 的 input_tokens 不含缓存部分，这里归一化成完整输入规模
            prompt_tokens = input_tokens + cache_read + cache_creation
            item = _make_usage(
                dt or mtime_dt, msg.get("model"), prompt_tokens, output_tokens,
                cache_read, cache_creation, mid,
            )
            if item:
                usage_seen.add(mid)
                usage.append(item)

    return {
        "agent": agent, "session_id": session_id, "cwd": cwd, "title": title,
        "started": started, "turns": turns, "usage": usage,
    }


def parse_codebuddy_jsonl(path: Path, agent: str = "codebuddy",
                          max_turn_chars: int = DEFAULT_MAX_TURN_CHARS) -> dict:
    """解析 CodeBuddy / WorkBuddy 的 projects/<编码路径>/<uuid>.jsonl。"""
    turns: list[dict] = []
    usage: list[dict] = []
    usage_seen: set[str] = set()
    text_seen: set[str] = set()
    cwd = ""
    session_id = path.stem
    started: Optional[datetime] = None
    mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=CST)

    for lineno, obj in _iter_jsonl(path):
        if not cwd and isinstance(obj.get("cwd"), str) and obj.get("cwd"):
            cwd = obj["cwd"]
        if session_id == path.stem and isinstance(obj.get("sessionId"), str) and obj.get("sessionId"):
            session_id = obj["sessionId"]
        otype = obj.get("type")
        provider = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}

        if otype == "message":
            role = obj.get("role")
            if role not in ("user", "assistant"):
                continue
            dt = _parse_dt(obj.get("timestamp"))
            if dt and started is None:
                started = dt
            allowed = {"text", "input_text"} if role == "user" else {"text", "output_text"}
            content = _content_text(obj.get("content"), role, allowed)
            mid = str(provider.get("messageId") or obj.get("id") or f"line:{lineno}")
            if content and not (role == "assistant" and mid in text_seen):
                if role == "assistant":
                    text_seen.add(mid)
                _append_turn(turns, role, dt, content, max_turn_chars)
            if role == "assistant":
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                raw = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                if not raw:
                    raw = provider.get("rawUsage") if isinstance(provider.get("rawUsage"), dict) else {}
                if raw and mid not in usage_seen:
                    inp = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
                    out = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
                    cr = int(raw.get("cache_read_input_tokens") or 0)
                    if not cr:
                        details = raw.get("prompt_tokens_details")
                        if isinstance(details, dict):
                            cr = int(details.get("cached_tokens") or 0)
                        if not cr:
                            cr = int(raw.get("prompt_cache_hit_tokens") or 0)
                    cc = int(raw.get("cache_creation_input_tokens") or 0)
                    model = provider.get("model") or msg.get("model") or provider.get("requestModelName") or ""
                    item = _make_usage(dt or mtime_dt, model, inp, out, cr, cc, mid)
                    if item:
                        usage_seen.add(mid)
                        usage.append(item)
            continue

        if otype == "function_call":
            raw = provider.get("rawUsage") if isinstance(provider.get("rawUsage"), dict) else {}
            if not raw:
                continue
            mid = str(provider.get("messageId") or obj.get("id") or f"line:{lineno}")
            if mid in usage_seen:
                continue
            dt = _parse_dt(obj.get("timestamp")) or mtime_dt
            inp = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
            out = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
            cr = 0
            details = raw.get("prompt_tokens_details")
            if isinstance(details, dict):
                cr = int(details.get("cached_tokens") or 0)
            if not cr:
                cr = int(raw.get("prompt_cache_hit_tokens") or raw.get("cached_tokens") or 0)
            cc = int(raw.get("cache_creation_input_tokens") or 0)
            model = provider.get("model") or provider.get("requestModelName") or ""
            item = _make_usage(dt, model, inp, out, cr, cc, mid)
            if item:
                usage_seen.add(mid)
                usage.append(item)

    return {
        "agent": agent, "session_id": session_id, "cwd": cwd, "title": "",
        "started": started, "turns": turns, "usage": usage,
    }


def parse_codex_jsonl(path: Path, agent: str = "codex",
                      max_turn_chars: int = DEFAULT_MAX_TURN_CHARS) -> dict:
    """解析 Codex CLI 的 ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl。"""
    turns: list[dict] = []
    usage: list[dict] = []
    usage_seen: set[str] = set()
    cwd = ""
    model = ""
    session_id = path.stem
    started: Optional[datetime] = None
    token_seq = 0
    mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=CST)

    for _lineno, obj in _iter_jsonl(path):
        otype = obj.get("type")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        dt = _parse_dt(obj.get("timestamp")) or _parse_dt(payload.get("timestamp"))

        if otype == "session_meta":
            session_id = str(payload.get("id") or session_id)
            if isinstance(payload.get("cwd"), str) and payload["cwd"]:
                cwd = payload["cwd"]
            if started is None and dt:
                started = dt
            continue

        if otype == "turn_context":
            if payload.get("model"):
                model = str(payload["model"])
            if not cwd and isinstance(payload.get("cwd"), str):
                cwd = str(payload["cwd"])
            continue

        if otype == "response_item":
            if payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in ("user", "assistant"):
                continue
            if dt and started is None:
                started = dt
            allowed = {"text", "input_text"} if role == "user" else {"text", "output_text"}
            content = _content_text(payload.get("content"), role, allowed)
            if content:
                _append_turn(turns, role, dt, content, max_turn_chars)
            continue

        if otype == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
            last = info.get("last_token_usage")
            if not isinstance(last, dict):
                last = payload.get("last_token_usage")
            if not isinstance(last, dict):
                continue
            token_seq += 1
            inp = int(last.get("input_tokens") or 0)
            out = int(last.get("output_tokens") or 0)
            cr = int(last.get("cached_input_tokens") or 0)
            cc = int(last.get("cache_creation_input_tokens") or 0)
            effective_dt = dt or mtime_dt
            uid = f"codex:{session_id}:{token_seq}"
            dedup = (effective_dt.isoformat(), inp, out, cr, cc)
            if uid in usage_seen or dedup in usage_seen:
                continue
            item = _make_usage(effective_dt, model, inp, out, cr, cc, uid)
            if item:
                usage_seen.add(uid)
                usage_seen.add(dedup)
                usage.append(item)

    return {
        "agent": agent, "session_id": session_id, "cwd": cwd, "title": "",
        "started": started, "turns": turns, "usage": usage,
    }


PARSERS = {
    "claude-code": parse_claude_jsonl,
    "codebuddy": parse_codebuddy_jsonl,
    "codex": parse_codex_jsonl,
}


def parse_session_file(path: Path, agent: str, kind: Optional[str] = None,
                       max_turn_chars: int = DEFAULT_MAX_TURN_CHARS) -> dict:
    parser = PARSERS.get(kind or agent)
    if parser is None:
        raise ValueError(f"不支持的会话来源: {agent}")
    parsed = parser(Path(path), agent=agent, max_turn_chars=max_turn_chars)
    parsed.setdefault("agent", agent)
    return parsed


# ---------------------------------------------------------------------------
# 源文件枚举
# ---------------------------------------------------------------------------

def default_source_files(home: str | Path | None = None,
                         agents: Optional[list[str]] = None,
                         extra_paths: Optional[list[str]] = None) -> list[tuple[str, str, Path]]:
    """返回 [(agent, kind, path)]，只包含实际存在的文件。"""
    home_dir = Path(home) if home else Path.home()
    wanted = set(agents or DEFAULT_AGENTS)
    specs = (
        ("claude-code", "claude-code", home_dir / ".claude" / "projects", "*/*.jsonl"),
        ("codebuddy", "codebuddy", home_dir / ".codebuddy" / "projects", "*/*.jsonl"),
        ("workbuddy", "codebuddy", home_dir / ".workbuddy" / "projects", "*/*.jsonl"),
        ("codex", "codex", home_dir / ".codex" / "sessions", "**/*.jsonl"),
    )

    found: dict[str, tuple[str, str, Path]] = {}
    for agent, kind, base, pattern in specs:
        if agent not in wanted:
            continue
        if not base.is_dir():
            continue
        try:
            files = base.glob(pattern)
        except OSError:
            continue
        for path in files:
            try:
                if not path.is_file() or path.suffix.lower() != ".jsonl":
                    continue
                resolved = str(path.resolve())
            except OSError:
                continue
            found.setdefault(resolved, (agent, kind, path))

    for pattern in extra_paths or []:
        try:
            matched = Path(pattern).expanduser()
            candidates = list(matched.parent.glob(matched.name)) if any(
                ch in matched.name for ch in "*?[") else [matched]
        except OSError:
            continue
        for path in candidates:
            try:
                if not path.is_file() or path.suffix.lower() != ".jsonl":
                    continue
                resolved = str(path.resolve())
            except OSError:
                continue
            if resolved in found:
                continue
            # 按目录猜来源；猜不出就按 Claude Code 格式兜底
            agent = "claude-code"
            low = resolved.lower()
            if ".codex" in low:
                agent = "codex"
            elif ".workbuddy" in low:
                agent = "workbuddy"
            elif ".codebuddy" in low:
                agent = "codebuddy"
            kind = "codebuddy" if agent in ("codebuddy", "workbuddy") else agent
            found[resolved] = (agent, kind, path)

    return sorted(found.values(), key=lambda item: str(item[2]))


# ---------------------------------------------------------------------------
# 转换成 Cortexia 会话日志
# ---------------------------------------------------------------------------

def _safe_sid(text: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "")).strip("._")
    return cleaned[:80] or "session"


def render_session_log(parsed: dict, source_path: Path) -> str:
    """把解析结果渲染成 project/_pending/*.log 的标准格式。"""
    agent = parsed.get("agent") or "agent"
    session_id = parsed.get("session_id") or source_path.stem
    cwd = parsed.get("cwd") or ""
    title = parsed.get("title") or (Path(cwd).name if cwd else "") or session_id[:16]
    title = " ".join(str(title).split())
    started = parsed.get("started")
    started_text = started.strftime("%Y-%m-%d %H:%M:%S") if started else ""
    lines = [
        f"# 会话 {agent}:{session_id}",
        f"# 名称: {title}",
        f"# 来源: {source_path}",
    ]
    if started_text:
        lines.append(f"# 开始时间: {started_text}")
    if cwd:
        lines.append(f"# 项目: {cwd}")
    lines.append(f"# {'=' * 40}")
    lines.append("")
    for turn in parsed.get("turns") or []:
        stamp = f" [{turn['time']}]" if turn.get("time") else ""
        lines.append(f"### {turn['role']}{stamp}")
        lines.append(str(turn.get("content") or "").strip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _usage_to_entry(item: dict, agent: str, session_id: str) -> dict:
    return {
        "ts": item.get("ts") or outbox.to_iso(outbox.now_cst()),
        "backend": f"agent:{agent}",
        "model": item.get("model") or "",
        "tier": "agent",
        "stage": "agent-session",
        "ok": True,
        "prompt_tokens": int(item.get("prompt_tokens") or 0),
        "completion_tokens": int(item.get("completion_tokens") or 0),
        "total_tokens": int(item.get("total_tokens") or 0),
        "cache_read_tokens": int(item.get("cache_read_tokens") or 0),
        "cache_creation_tokens": int(item.get("cache_creation_tokens") or 0),
        "ms": 0,
        "estimated": False,
        "source": "session_discovery",
        "agent": agent,
        "session_id": session_id,
        "message_id": item.get("message_id") or "",
    }


def _append_usage(entries: list[dict], root: Path) -> int:
    if not entries:
        return 0
    if meter is not None and hasattr(meter, "append_external"):
        return meter.append_external(entries, root=root)
    # 兜底：直接写 JSONL，保持字段完整
    path = Path(root) / ".cortexia" / USAGE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return len(entries)


def _next_pending_name(agent: str, session_id: str, rec: dict,
                       pdir: Path) -> tuple[str, int, bool]:
    """返回 (pending 文件名, 修订序号, 是否覆盖尚未提取的旧 pending)。"""
    base = f"discovered_{_safe_sid(agent)}_{_safe_sid(session_id)}"
    prev_name = str(rec.get("pending") or "")
    if prev_name and (pdir / prev_name).exists():
        return prev_name, int(rec.get("rev") or 1), True
    rev = 1
    if rec.get("imported"):
        rev = int(rec.get("rev") or 1) + 1
    name = f"{base}.log" if rev == 1 else f"{base}_r{rev}.log"
    while (pdir / name).exists():
        rev += 1
        name = f"{base}_r{rev}.log"
    return name, rev, False


def _qualifies(parsed: dict, min_turns: int, min_chars: int) -> bool:
    turns = parsed.get("turns") or []
    if len(turns) < max(2, min_turns):
        return False
    roles = {turn.get("role") for turn in turns}
    if "user" not in roles or "assistant" not in roles:
        return False
    total_chars = sum(len(str(turn.get("content") or "")) for turn in turns)
    return total_chars >= min_chars


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _conf_value(conf: dict, key: str, override, default):
    if override is not None:
        return override
    value = conf.get(key)
    return default if value is None else value


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, dry_run: bool = False, spawn: bool = True,
        force: bool = False, home: str | Path | None = None,
        agents: Optional[list[str]] = None,
        lookback_days: Optional[float] = None, all_time: bool = False,
        idle_minutes: Optional[float] = None,
        min_turns: Optional[int] = None, min_chars: Optional[int] = None,
        max_file_mb: Optional[float] = None,
        max_turn_chars: Optional[int] = None,
        tier: Optional[str] = None,
        extra_files: Optional[list[tuple[str, str, Path]]] = None) -> dict:
    """扫描并导入本机 agent 会话。返回统计信息。"""
    root_path = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root_path)
    conf = dict(cfg.get("session_discovery") or {})
    result: dict = {
        "at": outbox.to_iso(now),
        "dry_run": bool(dry_run),
        "files": 0,
        "imported": [],
        "updated": [],
        "unchanged": 0,
        "active": 0,
        "old": 0,
        "short": 0,
        "too_large": 0,
        "usage_written": 0,
        "usage_candidates": 0,
        "spawned": False,
        "errors": [],
    }
    if not conf.get("enabled", True) and not force:
        result["skipped"] = "disabled"
        return result

    interval = float(conf.get("interval_minutes") or 0)
    if not dry_run and not force and interval > 0:
        prev = _load_state(root_path)
        last = outbox.parse_iso(prev.get("last_scan_at"))
        if last and (now - last).total_seconds() < interval * 60:
            result["skipped"] = "interval"
            return result

    if dry_run:
        return _run_body(now, root_path, conf, result, dry_run=True, spawn=False,
                         home=home, agents=agents, lookback_days=lookback_days,
                         all_time=all_time, idle_minutes=idle_minutes,
                         min_turns=min_turns, min_chars=min_chars,
                         max_file_mb=max_file_mb, max_turn_chars=max_turn_chars,
                         tier=tier, extra_files=extra_files, state=None)

    try:
        with outbox.file_lock(lock_path(root_path), timeout=5.0):
            state = _load_state(root_path)
            outcome = _run_body(
                now, root_path, conf, result, dry_run=False, spawn=spawn,
                home=home, agents=agents, lookback_days=lookback_days,
                all_time=all_time, idle_minutes=idle_minutes,
                min_turns=min_turns, min_chars=min_chars,
                max_file_mb=max_file_mb, max_turn_chars=max_turn_chars,
                tier=tier, extra_files=extra_files, state=state,
            )
            state["version"] = 1
            state["last_scan_at"] = outbox.to_iso(now)
            atomic_write_json(state_path(root_path), state)
            return outcome
    except TimeoutError:
        result["skipped"] = "locked"
        return result


def _run_body(now: datetime, root: Path, conf: dict, result: dict, *,
              dry_run: bool, spawn: bool, home, agents, lookback_days,
              all_time, idle_minutes, min_turns, min_chars, max_file_mb,
              max_turn_chars, tier, extra_files, state: Optional[dict]) -> dict:
    if state is None:
        state = {"version": 1, "files": {}}
    state_files = state.setdefault("files", {})

    lookback_days = float(_conf_value(conf, "lookback_days", lookback_days, 3))
    idle_minutes = float(_conf_value(conf, "idle_minutes", idle_minutes, 10))
    min_turns = int(_conf_value(conf, "min_turns", min_turns, 2))
    min_chars = int(_conf_value(conf, "min_chars", min_chars, 60))
    max_file_mb = float(_conf_value(conf, "max_file_mb", max_file_mb, 50))
    max_turn_chars = int(_conf_value(conf, "max_turn_chars", max_turn_chars,
                                     DEFAULT_MAX_TURN_CHARS))
    if agents is None:
        configured = conf.get("agents")
        agents = list(configured) if isinstance(configured, list) and configured else None
    if home is None:
        home = conf.get("home") or None
    extra_paths = conf.get("extra_paths") if isinstance(conf.get("extra_paths"), list) else None

    sources = default_source_files(home, agents=agents, extra_paths=extra_paths)
    if extra_files:
        known = {str(path.resolve()) for _a, _k, path in sources}
        for agent, kind, path in extra_files:
            try:
                resolved = str(Path(path).resolve())
            except OSError:
                continue
            if resolved not in known and Path(path).is_file():
                known.add(resolved)
                sources.append((agent, kind, Path(path)))
                state_files.pop(resolved, None)
    result["files"] = len(sources)
    if dry_run:
        result["candidates"] = []

    # 清理已删除文件的旧状态，避免状态无限增长
    if not dry_run:
        for old_path in list(state_files.keys()):
            if not Path(old_path).exists():
                state_files.pop(old_path, None)

    pdir = pending_dir(root)
    changed_pending = False
    max_bytes = int(max_file_mb * 1024 * 1024)
    lookback_cutoff = now - timedelta(days=lookback_days)
    active_cutoff = now - timedelta(minutes=idle_minutes)

    for agent, kind, path in sources:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size <= 0:
            continue
        mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=CST)
        if mtime_dt > active_cutoff:
            result["active"] += 1
            continue
        if not all_time and mtime_dt < lookback_cutoff:
            result["old"] += 1
            continue
        if max_bytes and stat.st_size > max_bytes:
            result["too_large"] += 1
            continue

        key = str(path)
        try:
            key = str(path.resolve())
        except OSError:
            pass
        rec = state_files.get(key) if isinstance(state_files.get(key), dict) else {}
        if (rec.get("size") == stat.st_size
                and rec.get("mtime_ns") == stat.st_mtime_ns
                and rec.get("checked")):
            result["unchanged"] += 1
            continue

        try:
            parsed = parse_session_file(path, agent, kind=kind,
                                        max_turn_chars=max_turn_chars)
        except Exception as exc:  # noqa: BLE001 - 单个文件坏了不影响其它
            result["errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue

        session_id = parsed.get("session_id") or path.stem
        seen_usage = set(rec.get("usage_ids") or [])
        new_usage = [item for item in parsed.get("usage") or []
                     if item.get("message_id") not in seen_usage]
        qualified = _qualifies(parsed, min_turns, min_chars)

        new_rec = dict(rec)
        new_rec.update({
            "agent": agent,
            "session_id": session_id,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "checked": True,
            "checked_at": outbox.to_iso(now),
        })

        pending_path: Optional[Path] = None
        if qualified:
            name, rev, overwrite = _next_pending_name(agent, session_id, rec, pdir)
            pending_path = pdir / name
            text = render_session_log(parsed, path)
            if dry_run:
                result["candidates"].append({
                    "agent": agent,
                    "path": key,
                    "session_id": session_id,
                    "turns": len(parsed.get("turns") or []),
                    "pending": name,
                    "overwrite": overwrite,
                    "new_usage": len(new_usage),
                })
            else:
                atomic_write_text(pending_path, text)
                changed_pending = True
                if overwrite:
                    result["updated"].append(str(pending_path))
                else:
                    result["imported"].append(str(pending_path))
                new_rec.update({
                    "imported": True,
                    "pending": name,
                    "rev": rev,
                    "imported_at": outbox.to_iso(now),
                })
        else:
            result["short"] += 1

        if new_usage:
            if dry_run:
                result["usage_candidates"] += len(new_usage)
            else:
                entries = [_usage_to_entry(item, agent, session_id)
                           for item in new_usage]
                written = _append_usage(entries, root)
                result["usage_written"] += written
                new_rec["usage_ids"] = list(seen_usage) + [
                    item.get("message_id") for item in new_usage
                ]
                new_rec["usage_written"] = int(rec.get("usage_written") or 0) + written
                new_rec["usage_at"] = outbox.to_iso(now)

        if not dry_run:
            state_files[key] = new_rec

    if not dry_run:
        target_tier = tier or conf.get("tier") or "fast"
        if changed_pending and spawn:
            try:
                from cortexia_session_closeout import spawn_extraction
                spawn_extraction(root, target_tier)
                result["spawned"] = True
            except Exception as exc:  # noqa: BLE001
                result["spawn_error"] = f"{type(exc).__name__}: {exc}"
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_session_discover(args, vault_dir: Path) -> None:
    """扫描本机 agent 会话文件，导入待处理队列并记录 token 用量。"""
    cfg = outbox.load_config(vault_dir)
    lookback = None if getattr(args, "all", False) else getattr(args, "days", None)
    agents = getattr(args, "agent", None) or None
    stats = run(
        root=vault_dir,
        cfg=cfg,
        dry_run=bool(getattr(args, "dry_run", False)),
        spawn=not bool(getattr(args, "no_spawn", False)),
        force=True,
        home=getattr(args, "home", None),
        agents=agents,
        lookback_days=lookback,
        all_time=bool(getattr(args, "all", False)),
        idle_minutes=getattr(args, "idle_minutes", None),
        tier=getattr(args, "tier", None),
    )
    if stats.get("skipped") == "disabled":
        print("  会话自动发现已在配置里关闭（session_discovery.enabled=false）")
        return
    if stats.get("skipped"):
        print(f"  跳过: {stats['skipped']}")
        return

    print(f"  扫描本机 agent 会话: {stats['files']} 个文件")
    print(f"  导入 {len(stats['imported'])}，更新 {len(stats['updated'])}，"
          f"未变化 {stats['unchanged']}，仍在写入 {stats['active']}，"
          f"超出回看窗口 {stats['old']}，过短/无对话 {stats['short']}")
    if stats.get("dry_run"):
        print(f"  [dry-run] 可导入 {len(stats.get('candidates') or [])} 个，"
              f"新增用量 {stats.get('usage_candidates', 0)} 条（未写盘）")
        for item in stats.get("candidates") or []:
            flag = "覆盖" if item["overwrite"] else "新导入"
            print(f"    - [{flag}] {item['agent']} {item['session_id']} "
                  f"{item['turns']} 轮，用例 {item['new_usage']} 条 -> {item['pending']}")
    else:
        for path in stats["imported"]:
            print(f"    [新导入] {Path(path).name}")
        for path in stats["updated"]:
            print(f"    [覆盖更新] {Path(path).name}")
        if stats.get("usage_written"):
            print(f"  token 用量: 写入 {stats['usage_written']} 条 -> "
                  f".cortexia/{USAGE_FILENAME}")
        if stats.get("spawned"):
            print("  已在后台启动 session-auto 提取")
        elif stats.get("spawn_error"):
            print(f"  启动提取失败: {stats['spawn_error']}")
    for err in (stats.get("errors") or [])[:5]:
        print(f"  [WARN] {err}")
