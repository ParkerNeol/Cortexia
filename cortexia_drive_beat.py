#!/usr/bin/env python3
"""cortexia_drive_beat — 节拍（Beat）

内驱力的执行时机层：按事件 + 自适应间隔把 cortexia_drive 算出的快照变成行为。
- observe 模式：只算、只记 beats 日志，不投递（默认）
- live 模式：把候选动作交给 outbox（覆盖式的唯一投递方）
推进（advance）档默认关闭，开启后走 cortexia_drive.execute_intent 的红线 guard + 预算。

设计文档：docs/drive-beat-plan.md 第 6、13、14、16 节。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_drive as drive
import cortexia_outbox as outbox

VAULT_DIR = drive.VAULT_DIR
BEATS_KEEP_LINES = 2000


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

def cursors_path(root: str | Path | None = None) -> Path:
    return drive.drive_dir(root) / "cursors.json"


def beats_path(root: str | Path | None = None) -> Path:
    return drive.drive_dir(root) / "beats.jsonl"


# ---------------------------------------------------------------------------
# 游标
# ---------------------------------------------------------------------------

def load_cursors(root: str | Path | None = None) -> dict:
    path = cursors_path(root)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {"beat_seq": 0, "last_beat_at": "", "empty_streak": 0, "fingerprint": {}}


def save_cursors(cursors: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(cursors_path(root), cursors)


# ---------------------------------------------------------------------------
# 唤醒信号：源文件指纹
# ---------------------------------------------------------------------------

def _mtime(path: Path) -> int:
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return 0


def source_fingerprint(root: str | Path | None = None) -> dict:
    root = Path(root or VAULT_DIR)
    fp = {
        "push_profile": _mtime(root / ".cortexia" / "push_profile.json"),
        "prefs": _mtime(root / ".cortexia" / "user_preferences.yml"),
        "schedule": _mtime(root / "memory" / "schedule" / "events.json"),
        "triggers": _mtime(root / ".cortexia" / "proactive" / "triggers.json"),
        "overrides": _mtime(drive.overrides_path(root)),
        "outbox_count": len(list((outbox.outbox_dir(root)).glob("*.json")))
        if outbox.outbox_dir(root).exists() else 0,
    }
    sessions = root / "project" / "_sessions"
    if sessions.exists():
        fp["sessions"] = max((_mtime(p) for p in sessions.glob("*.log")), default=0)
    return fp


def _dirty(fp: dict, prev: dict) -> bool:
    return any(fp.get(k) != (prev or {}).get(k) for k in fp)


# ---------------------------------------------------------------------------
# 间隔
# ---------------------------------------------------------------------------

def _recently_active(now: datetime, root: str | Path | None) -> bool:
    last = outbox.last_chat_at(root)
    return bool(last and (outbox.as_cst(now) - last) < timedelta(minutes=30))


def current_interval(cursors: dict, now: datetime, root: str | Path | None,
                     cfg: dict) -> timedelta:
    beat_cfg = cfg.get("beat") or drive.DEFAULT_CONFIG["beat"]
    last = outbox.parse_iso(cursors.get("last_beat_at", ""))
    if _recently_active(now, root):
        return timedelta(minutes=float(beat_cfg.get("active_interval_minutes", 5)))
    backoff = beat_cfg.get("idle_backoff_minutes") or [15, 30, 60, 120, 240]
    streak = int(cursors.get("empty_streak", 0))
    idx = min(streak, len(backoff) - 1) if backoff else 0
    minutes = float(backoff[idx]) if backoff else 15.0
    return timedelta(minutes=minutes)


def should_run(now: datetime, root: str | Path | None = None,
               cfg: dict | None = None, force: bool = False) -> tuple[bool, str]:
    cfg = cfg or drive.load_config(root)
    now = outbox.as_cst(now)
    cursors = load_cursors(root)
    if force:
        return True, "force"
    beat_cfg = cfg.get("beat") or {}
    last = outbox.parse_iso(cursors.get("last_beat_at", ""))
    if not last:
        return True, "first"
    fp = source_fingerprint(root)
    if _dirty(fp, cursors.get("fingerprint") or {}):
        return True, "event"
    silent_cap = timedelta(hours=float(beat_cfg.get("silence_cap_hours", 6)))
    if (now - last) >= silent_cap:
        return True, "silence_cap"
    if (now - last) >= current_interval(cursors, now, root, cfg):
        return True, "interval"
    return False, "not_yet"


# ---------------------------------------------------------------------------
# 一次节拍
# ---------------------------------------------------------------------------

def _append_beat(log: dict, root: str | Path | None) -> None:
    path = beats_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(log, ensure_ascii=False) + "\n")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) > BEATS_KEEP_LINES:
        path.write_text("\n".join(lines[-BEATS_KEEP_LINES:]) + "\n", encoding="utf-8")


def run_once(now: datetime | None = None, root: str | Path | None = None,
             cfg: dict | None = None, mode: str | None = None,
             reason: str = "manual") -> dict:
    root = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    drive.ensure_config(root)
    cfg = cfg or drive.load_config(root)
    mode = mode or cfg.get("mode", "observe")

    cursors = load_cursors(root)
    seq = int(cursors.get("beat_seq", 0)) + 1

    try:
        drive.collect_feedback(root, now)
    except Exception:
        pass
    snap = drive.build_snapshot(root, now, cfg)
    proposals = drive.propose_actions(snap.get("items") or [], now, cfg)

    actions: list[dict] = []
    if mode == "live":
        for prop in proposals:
            if prop["tier"] in ("ask", "remind"):
                priority = "high" if prop["kind"] == "deadline" else "normal"
                item = outbox.enqueue(
                    prop["kind"], prop["dedupe_key"], prop["title"], prop["body"],
                    priority=priority, data={
                        "drive_id": prop["item_id"],
                        "drive_object": prop["object"],
                        "beat_seq": seq,
                        "tier": prop["tier"],
                    }, root=root, now=now, cfg=outbox.load_config(root))
                if item:
                    actions.append({"type": "notify", "object": prop["object"],
                                    "tier": prop["tier"], "outbox_id": item["id"]})
            elif prop["tier"] == "advance" and cfg.get("advance_enabled"):
                intent = prop.get("intent")
                if intent:
                    res = drive.execute_intent(intent, root, now, cfg)
                    actions.append({"type": "advance", "object": prop["object"],
                                    "status": res.get("status"), "reason": res.get("reason", "")})
                else:
                    actions.append({"type": "would_advance", "object": prop["object"]})

    # 火花：节拍到期时跑一轮创新。observe 只记 would_spark（不烧钱）；
    # live 下在后台线程跑一轮并把胜出构想投递到 outbox。
    # 火花单独记在 log["spark"]，不进 actions——观测到 would_spark 不算真实动作。
    spark_action = None
    try:
        import cortexia_spark as spark
        scfg = spark.load_config(root)
        if spark.should_run(now, root, scfg):
            if mode == "live":
                import threading
                threading.Thread(target=spark.run_and_push,
                                 kwargs={"root": root, "now": now}, daemon=True).start()
                spark_action = {"type": "spark", "status": "scheduled"}
            else:
                spark_action = {"type": "would_spark"}
    except Exception:
        pass

    log = {
        "seq": seq,
        "at": outbox.to_iso(now),
        "mode": mode,
        "reason": reason,
        "summary": snap.get("summary", ""),
        "items": len(snap.get("items") or []),
        "proposals": len(proposals),
        "actions": actions,
        "spark": spark_action,
        "note": "" if (actions or spark_action) else "空拍",
    }
    _append_beat(log, root)

    cursors["beat_seq"] = seq
    cursors["last_beat_at"] = outbox.to_iso(now)
    cursors["fingerprint"] = source_fingerprint(root)
    cursors["empty_streak"] = 0 if (actions or spark_action) else int(cursors.get("empty_streak", 0)) + 1
    save_cursors(cursors, root)
    return log


def run_forever(interval: float | None = None, root: str | Path | None = None,
                dry_run: bool = False, max_ticks: int | None = None) -> None:
    root = Path(root or VAULT_DIR)
    cfg = drive.load_config(root)
    mode = "observe" if dry_run else cfg.get("mode", "observe")
    ticks = 0
    while True:
        now = outbox.now_cst()
        run, reason = should_run(now, root, cfg)
        if run:
            log = run_once(now, root, cfg, mode=mode, reason=reason)
            print(f"[beat {log['seq']}] {log['at']} {reason} "
                  f"items={log['items']} proposals={log['proposals']} "
                  f"actions={len(log['actions'])}")
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                return
        time.sleep(float(interval if interval is not None else 30))


def read_beats(root: str | Path | None = None, limit: int = 20) -> list[dict]:
    path = beats_path(root)
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
