#!/usr/bin/env python3
"""cortexia_outbox — 主动消息的出站队列与防打扰策略。

所有主动推送（日程提醒、天气预警、晨报、信息摘要、想法回顾、空闲调研）都先经过这里：

- 去重账本：稳定 dedupe_key，发过的不再生成
- 静默时段：默认 23:00–07:30，消息挂起到次日
- 每日配额：按类型限制，避免变成闹钟
- 合并发送：同一轮投递的多条消息由通道合并成一条
- 稍后/静音：用户说“稍后提醒”“别提醒了”后按 key 抑制
- 聊天感知：刚聊过天时非高优先级消息延后
- 演练模式：dry_run 只写队列不投递

存储：.cortexia/proactive/outbox/<id>.json + ledger.json
通道：wecom / desktop，各写自己的 ack 文件，互不覆盖。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
CST = timezone(timedelta(hours=8))

DEFAULT_CONFIG = {
    "enabled": True,
    "quiet_hours": ["23:00", "07:30"],
    "daily_caps": {"reminder": 6, "weather": 8, "digest": 1, "brief": 1, "idea": 1, "research": 2},
    "channels": {"wecom": True, "desktop": True},
    "weather": {
        "provider": "open-meteo",
        "watch_days": 3,
        "cache_hours": 3,
        "wind_level": 6,
        "temp_drop": 8,
        "high_temp": 35,
    },
    "watch": {
        "digest_at": "18:30",
        "digest_enabled": False,
        "default_interval_hours": 4,
        "max_items": 8,
        "max_per_source": 50,
        "use_interest_profile": True,
        "interest_ttl_hours": 24,
    },
    "extraction": {
        "min_confidence": 0.55,
        "tentative_below": 0.75,
        "max_per_message": 3,
    },
    "chat_suppress_minutes": 10,
    "dream": {
        "enabled": True,
        "min_hours": 24,
        "min_sessions": 3,
    },
    "session_closeout": {
        "enabled": True,
        "at": "07:30",
        "tier": "fast",
        "min_turns": 1,
        "max_age_hours": 48,
    },
    "session_discovery": {
        "enabled": True,
        "interval_minutes": 30,
        "idle_minutes": 10,
        "lookback_days": 3,
        "min_turns": 2,
        "min_chars": 60,
        "max_file_mb": 50,
        "max_turn_chars": 20000,
        "tier": "fast",
        "agents": ["claude-code", "codebuddy", "workbuddy", "codex"],
    },
    "component_hub": {
        "enabled": True,
        "low_stock_daily": True,
        "at": "08:10",
        "smart": True,            # 按使用/常用/预测/用完筛选，不再全量每天推
        "usage_recent_days": 30,  # 近多少天领用过算「用到」
        "common_min_checkouts": 3,  # 累计领用多少次算「常用」
        "predict_horizon_days": 14,  # 按节奏预测多久内会再用到算「预测用到」
        "cooldown_days": 7,       # 同料冷却期，期内不重复提醒
    },
    "llm_drift": {
        "enabled": True,
        "interval_hours": 12,
        "providers": [],
        "timeout_s": 8,
        "style": True,
        "style_drop": 0.72,
        "alert": True,
        "max_per_tick": 1,
    },
    "ledger_keep_days": 30,
    "dry_run": False,
}

_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}


# ---------------------------------------------------------------------------
# 路径与配置
# ---------------------------------------------------------------------------

def proactive_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "proactive"


def outbox_dir(root: str | Path | None = None) -> Path:
    return proactive_dir(root) / "outbox"


def ack_dir(root: str | Path | None = None) -> Path:
    return outbox_dir(root) / "acks"


def config_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "proactive.json"


def ledger_path(root: str | Path | None = None) -> Path:
    return proactive_dir(root) / "ledger.json"


def _deep_merge(base: dict, override: dict) -> dict:
    out: dict = {}
    for key, value in (base or {}).items():
        out[key] = _deep_merge(value, {}) if isinstance(value, dict) else value
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(root: str | Path | None = None) -> dict:
    path = config_path(root)
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    return _deep_merge(DEFAULT_CONFIG, data if isinstance(data, dict) else {})


def ensure_config(root: str | Path | None = None) -> Path:
    """首次运行时落一份默认配置，方便用户改。"""
    path = config_path(root)
    if not path.exists():
        atomic_write_json(path, load_config(root))
    return path


# ---------------------------------------------------------------------------
# 时间与文件工具
# ---------------------------------------------------------------------------

def now_cst() -> datetime:
    return datetime.now(CST)


def as_cst(dt: datetime | None) -> datetime:
    """把 naive 时间按 +08:00 解释，aware 时间统一转 +08:00。"""
    if dt is None:
        return now_cst()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST).replace(microsecond=0).isoformat()


def parse_iso(text: str) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# 内驱力统一投递用：在 capture 上下文里，enqueue 只把候选信号收进 sink，
# 不写 outbox、不记账本；由 cortexia_drive.dispatch_signals 统一真正入队。
_CAPTURE = threading.local()


@contextmanager
def capture(sink: list):
    prev = getattr(_CAPTURE, "sink", None)
    _CAPTURE.sink = sink
    try:
        yield sink
    finally:
        _CAPTURE.sink = prev


@contextmanager
def file_lock(path: Path, timeout: float = 10.0):
    """跨进程互斥锁。Windows 用 msvcrt，其他平台用 fcntl。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    deadline = time.monotonic() + timeout
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                raise TimeoutError(f"文件锁超时: {path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def strip_markdown(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 \2", text or "")
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*[-*]\s+", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------

def _empty_ledger() -> dict:
    return {
        "version": 1,
        "keys": {},
        "muted": {},
        "snoozed": {},
        "daily": {},
        "last_cleanup": "",
    }


def _read_ledger(path: Path) -> dict:
    if not path.exists():
        return _empty_ledger()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_ledger()
    base = _empty_ledger()
    if isinstance(data, dict):
        for key in base:
            if key in data and isinstance(data[key], type(base[key])):
                base[key] = data[key]
    return base


def load_ledger(root: str | Path | None = None) -> dict:
    return _read_ledger(ledger_path(root))


def update_ledger(fn, root: str | Path | None = None):
    path = ledger_path(root)
    lock = proactive_dir(root) / ".ledger.lock"
    with file_lock(lock):
        ledger = _read_ledger(path)
        result = fn(ledger)
        atomic_write_json(path, ledger)
        return result


def _blocked_reason(ledger: dict, key: str, now: datetime) -> str:
    for bucket in ("muted", "snoozed"):
        for pattern, expiry in (ledger.get(bucket) or {}).items():
            expires_at = parse_iso(expiry)
            if not expires_at or expires_at <= now:
                continue
            if key == pattern or key.startswith(pattern):
                return bucket
    return ""


def mute(key: str, hours: float = 168, root: str | Path | None = None,
         now: datetime | None = None) -> None:
    until = to_iso(as_cst(now) + timedelta(hours=hours))

    def fn(ledger):
        ledger.setdefault("muted", {})[key] = until

    update_ledger(fn, root)


def snooze(key: str, hours: float = 1, root: str | Path | None = None,
           now: datetime | None = None) -> None:
    until = to_iso(as_cst(now) + timedelta(hours=hours))

    def fn(ledger):
        ledger.setdefault("snoozed", {})[key] = until

    update_ledger(fn, root)


# ---------------------------------------------------------------------------
# 静默时段与聊天心跳
# ---------------------------------------------------------------------------

def _parse_hm(text: str) -> int:
    hour, minute = str(text).split(":")[:2]
    return int(hour) * 60 + int(minute)


def in_quiet_hours(now: datetime, cfg: dict) -> bool:
    quiet = cfg.get("quiet_hours") or DEFAULT_CONFIG["quiet_hours"]
    try:
        start = _parse_hm(quiet[0])
        end = _parse_hm(quiet[1])
    except (ValueError, IndexError, TypeError):
        return False
    minute = now.hour * 60 + now.minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def quiet_end(now: datetime, cfg: dict) -> datetime:
    """返回当前静默时段的结束时刻；不在静默时段就返回 now。"""
    if not in_quiet_hours(now, cfg):
        return now
    quiet = cfg.get("quiet_hours") or DEFAULT_CONFIG["quiet_hours"]
    end = _parse_hm(quiet[1])
    candidate = now.replace(hour=end // 60, minute=end % 60,
                            second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def mark_chat(now: datetime | None = None,
              root: str | Path | None = None) -> None:
    atomic_write_json(proactive_dir(root) / "last_chat.json",
                      {"at": to_iso(as_cst(now))})


def last_chat_at(root: str | Path | None = None) -> datetime | None:
    path = proactive_dir(root) / "last_chat.json"
    if not path.exists():
        return None
    try:
        return parse_iso(json.loads(path.read_text(encoding="utf-8")).get("at", ""))
    except (OSError, ValueError):
        return None


def _recently_chatting(now: datetime, cfg: dict,
                       root: str | Path | None) -> bool:
    last = last_chat_at(root)
    if not last:
        return False
    minutes = float(cfg.get("chat_suppress_minutes") or 0)
    return minutes > 0 and (now - last) < timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# 配额
# ---------------------------------------------------------------------------

def _today_key(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def _delivered_today(ledger: dict, now: datetime, kind: str) -> int:
    today = _today_key(now)
    count = 0
    for record in (ledger.get("keys") or {}).values():
        if record.get("kind") != kind:
            continue
        delivered_at = parse_iso(record.get("delivered_at", ""))
        if delivered_at and delivered_at.strftime("%Y-%m-%d") == today:
            count += 1
    return count


def _pending_today(root: str | Path | None, now: datetime, kind: str) -> int:
    directory = outbox_dir(root)
    if not directory.exists():
        return 0
    today = _today_key(now)
    count = 0
    for path in directory.glob("*.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if item.get("kind") != kind or item.get("shadow"):
            continue
        created = parse_iso(item.get("created_at", ""))
        if created and created.strftime("%Y-%m-%d") == today:
            count += 1
    return count


def _cap_for(cfg: dict, kind: str) -> int | None:
    caps = cfg.get("daily_caps") or {}
    value = caps.get(kind)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _channels_for(cfg: dict, explicit: list[str] | None = None) -> list[str]:
    if explicit is not None:
        return [c for c in explicit if c in ("wecom", "desktop")]
    configured = cfg.get("channels") or {}
    return [name for name in ("wecom", "desktop") if configured.get(name)]


# ---------------------------------------------------------------------------
# 入队
# ---------------------------------------------------------------------------

_DEFAULT_EXPIRY_HOURS = {"reminder": 24, "weather": 24, "digest": 24, "brief": 12, "research": 48}


def _new_item_id(now: datetime) -> str:
    return f"ntf_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def enqueue(kind: str, dedupe_key: str, title: str, body: str, *,
            priority: str = "normal",
            channels: list[str] | None = None,
            not_before: datetime | None = None,
            expires_at: datetime | None = None,
            data: dict | None = None,
            root: str | Path | None = None,
            now: datetime | None = None,
            cfg: dict | None = None,
            force: bool = False) -> dict | None:
    """放一条主动消息进队列。

    Returns: 入队后的 item，被去重/静音/配额拦下时返回 None。
    """
    now = as_cst(now)
    cfg = cfg or load_config(root)
    if not cfg.get("enabled", True) and not force:
        return None
    body = (body or "").strip()
    title = (title or "").strip()
    if not dedupe_key or not body:
        return None

    shadow = bool(cfg.get("dry_run")) or bool(cfg.get("shadow"))
    targets = _channels_for(cfg, channels)
    if not targets and not force:
        return None

    if not_before is None:
        not_before = quiet_end(now, cfg)
    else:
        not_before = max(not_before, quiet_end(now, cfg))
    if priority != "high" and _recently_chatting(now, cfg, root):
        not_before = max(not_before,
                         now + timedelta(minutes=float(cfg.get("chat_suppress_minutes") or 0)))

    if expires_at is None:
        hours = _DEFAULT_EXPIRY_HOURS.get(kind, 24)
        expires_at = now + timedelta(hours=hours)

    item_id = _new_item_id(now)
    item = {
        "id": item_id,
        "kind": kind,
        "priority": priority if priority in _PRIORITY_ORDER else "normal",
        "dedupe_key": dedupe_key,
        "title": title or "Cortexia",
        "body": body,
        "plain": strip_markdown(body),
        "created_at": to_iso(now),
        "not_before": to_iso(not_before),
        "expires_at": to_iso(expires_at),
        "channels": targets,
        "shadow": shadow,
        "data": data or {},
    }

    sink = getattr(_CAPTURE, "sink", None)
    if sink is not None:
        sink.append(dict(item))
        return item

    def decide(ledger: dict) -> str:
        blocked = _blocked_reason(ledger, dedupe_key, now)
        if blocked:
            return blocked
        existing = (ledger.get("keys") or {}).get(dedupe_key)
        if existing is not None and not (existing.get("shadow") and not shadow):
            return "duplicate"
        cap = _cap_for(cfg, kind)
        if cap is not None:
            used = _delivered_today(ledger, now, kind) + _pending_today(root, now, kind)
            if used >= cap:
                return "quota"
        ledger.setdefault("keys", {})[dedupe_key] = {
            "kind": kind,
            "created_at": to_iso(now),
            "delivered": [],
            "delivered_at": "",
            "shadow": shadow,
        }
        atomic_write_json(outbox_dir(root) / f"{item_id}.json", item)
        return "ok"

    reason = update_ledger(decide, root)
    return item if reason == "ok" else None


# ---------------------------------------------------------------------------
# 查询与回执
# ---------------------------------------------------------------------------

def _read_item(path: Path) -> dict | None:
    try:
        item = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return item if isinstance(item, dict) else None


def _acked(item_id: str, channel: str, root: str | Path | None) -> bool:
    return (ack_dir(root) / f"{item_id}.{channel}").exists()


def pending_for(channel: str, now: datetime | None = None,
                root: str | Path | None = None, cfg: dict | None = None,
                include_shadow: bool = False) -> list[dict]:
    """取出当前可以投递给某个通道的消息，按优先级排序。"""
    now = as_cst(now)
    cfg = cfg or load_config(root)
    if not include_shadow:
        if not cfg.get("enabled", True):
            return []
        if in_quiet_hours(now, cfg):
            return []

    directory = outbox_dir(root)
    if not directory.exists():
        return []
    items: list[dict] = []
    for path in directory.glob("*.json"):
        item = _read_item(path)
        if not item:
            continue
        if not include_shadow and item.get("shadow"):
            continue
        if channel not in (item.get("channels") or []):
            continue
        if _acked(item.get("id", ""), channel, root):
            continue
        not_before = parse_iso(item.get("not_before", ""))
        if not_before and now < not_before:
            continue
        expires_at = parse_iso(item.get("expires_at", ""))
        if expires_at and now >= expires_at:
            _remove_item(item.get("id", ""), root)
            continue
        items.append(item)
    items.sort(key=lambda x: (
        _PRIORITY_ORDER.get(x.get("priority", "normal"), 1),
        x.get("created_at", ""),
    ))
    return items


def list_items(root: str | Path | None = None,
               include_shadow: bool = True) -> list[dict]:
    """列出队列里的所有消息（调试/CLI 用），不检查静默与通道。"""
    items = []
    directory = outbox_dir(root)
    if directory.exists():
        for path in directory.glob("*.json"):
            item = _read_item(path)
            if item and (include_shadow or not item.get("shadow")):
                items.append(item)
    items.sort(key=lambda x: x.get("created_at", ""))
    return items


def ack(item_id: str, channel: str, now: datetime | None = None,
        root: str | Path | None = None) -> bool:
    """记录某通道已投递。所有通道都回执后删除消息。"""
    now = as_cst(now)
    item = _read_item(outbox_dir(root) / f"{item_id}.json")
    if not item:
        return False
    ack_path = ack_dir(root) / f"{item_id}.{channel}"
    ack_path.parent.mkdir(parents=True, exist_ok=True)
    ack_path.write_text(to_iso(now), encoding="utf-8")

    def fn(ledger: dict) -> None:
        record = (ledger.get("keys") or {}).get(item.get("dedupe_key", ""))
        if not record:
            return
        delivered = list(record.get("delivered") or [])
        if channel in delivered:
            return
        delivered.append(channel)
        record["delivered"] = delivered
        if not record.get("delivered_at"):
            record["delivered_at"] = to_iso(now)

    update_ledger(fn, root)

    if all(_acked(item_id, name, root) for name in (item.get("channels") or [])):
        _remove_item(item_id, root)
    return True


def _remove_item(item_id: str, root: str | Path | None) -> None:
    if not item_id:
        return
    try:
        (outbox_dir(root) / f"{item_id}.json").unlink(missing_ok=True)
    except OSError:
        pass
    for path in ack_dir(root).glob(f"{item_id}.*"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 清理与状态
# ---------------------------------------------------------------------------

def cleanup(now: datetime | None = None, root: str | Path | None = None) -> dict:
    now = as_cst(now)
    cfg = load_config(root)
    keep_days = int(cfg.get("ledger_keep_days") or 30)
    removed = 0
    directory = outbox_dir(root)
    if directory.exists():
        for path in directory.glob("*.json"):
            item = _read_item(path)
            if not item:
                path.unlink(missing_ok=True)
                continue
            expires_at = parse_iso(item.get("expires_at", ""))
            if expires_at and now >= expires_at:
                _remove_item(item.get("id", ""), root)
                removed += 1
    if (ack_dir(root)).exists():
        for path in ack_dir(root).glob("*"):
            try:
                if now.timestamp() - path.stat().st_mtime > 7 * 86400:
                    path.unlink(missing_ok=True)
            except OSError:
                pass

    def prune(ledger: dict) -> None:
        cutoff = now - timedelta(days=keep_days)
        keys = ledger.get("keys") or {}
        for key in list(keys):
            created = parse_iso(keys[key].get("created_at", ""))
            if created and created < cutoff:
                keys.pop(key, None)
        for bucket in ("muted", "snoozed"):
            for key, expiry in list((ledger.get(bucket) or {}).items()):
                expires_at = parse_iso(expiry)
                if expires_at and expires_at <= now:
                    ledger[bucket].pop(key, None)
        daily = ledger.get("daily") or {}
        for day in list(daily):
            parsed = parse_iso(day + "T00:00:00+08:00")
            if parsed and parsed < now - timedelta(days=7):
                daily.pop(day, None)
        ledger["last_cleanup"] = to_iso(now)

    update_ledger(prune, root)
    return {"removed_items": removed}


def status(now: datetime | None = None, root: str | Path | None = None) -> dict:
    now = as_cst(now)
    cfg = load_config(root)
    ledger = load_ledger(root)
    directory = outbox_dir(root)
    items = []
    if directory.exists():
        for path in directory.glob("*.json"):
            item = _read_item(path)
            if item:
                items.append(item)
    items.sort(key=lambda x: x.get("created_at", ""))
    last = last_chat_at(root)
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "dry_run": bool(cfg.get("dry_run")),
        "quiet_now": in_quiet_hours(now, cfg),
        "pending": len(items),
        "pending_by_kind": {
            kind: sum(1 for i in items if i.get("kind") == kind)
            for kind in sorted({i.get("kind", "") for i in items})
        },
        "today": {
            kind: _delivered_today(ledger, now, kind)
            for kind in (cfg.get("daily_caps") or {})
        },
        "muted": len(ledger.get("muted") or {}),
        "snoozed": len(ledger.get("snoozed") or {}),
        "last_chat": to_iso(last) if last else "",
        "items": items,
    }
