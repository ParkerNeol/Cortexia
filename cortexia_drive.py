#!/usr/bin/env python3
"""cortexia_drive — 内驱力（Drive）

把记忆层投影成一组带权重的内驱力项，落成可审快照。本模块只做“算”和“审”，
不跑节拍、不投递消息；节拍与投递在 cortexia_drive_beat。

设计文档：docs/drive-beat-plan.md

核心约定：
- 内驱力是记忆的投影，数值全确定性、可重放，不抛给 LLM 重算权重。
- 权重不是标量，是一条带方向/置信度/半衰期/证据来源的记录。
- 动作档位由内驱类型封顶，不由权重决定；权重只在档内升降。
- 推进（advance）能力默认关闭，且自带红线 guard、预算与工具白名单。
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(__import__("os").environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()

# 动作档位，数字越大越主动
TIER_LEVEL = {"silent": 0, "apply": 1, "ask": 2, "remind": 3, "advance": 4}
CAP_BY_KIND = {
    "preference": "apply",
    "tone": "apply",
    "interest": "remind",
    "deadline": "remind",
    "commitment": "advance",
    "avoidance": "suppress",
}

# 证据类型优先级：高者覆盖低者的 kind / cap / 半衰期
EVIDENCE_RANK = {"inferred": 1, "aggregated": 2, "system": 3, "explicit": 4}

DEFAULT_CONFIG = {
    "enabled": True,
    "mode": "observe",           # observe | live
    "advance_enabled": False,    # 推进档总开关，默认关
    "advance_allow_shell": False,
    "integrate_sources": False,  # 日程/天气/订阅等来源模块交由 drive 统一投递
    "thresholds": {"ask": 0.35, "remind": 0.55, "advance": 0.75},
    "half_life_days": {
        "preference": 0, "tone": 0, "deadline": 0, "commitment": 0,
        "interest_explicit": 45, "interest_aggregated": 21, "interest_inferred": 7,
        "avoidance": 120,
    },
    "caps": dict(CAP_BY_KIND),
    "beat": {
        "active_interval_minutes": 5,
        "idle_backoff_minutes": [15, 30, 60, 120, 240],
        "silence_cap_hours": 6,
        "debounce_seconds": 60,
    },
    "budget": {
        "per_beat_tool_calls": 3,
        "per_beat_wall_seconds": 120,
        "daily_tool_calls": 200,
    },
    "advance_tool_allow": [
        "read_file", "list_dir", "grep_search", "glob_files",
        "write_file", "apply_patch",
    ],
    "max_interest_proposals": 3,
    "top_n": 200,
}


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

def drive_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "drive"


def config_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "drive.json"


def snapshot_path(root: str | Path | None = None) -> Path:
    return drive_dir(root) / "snapshot.json"


def overrides_path(root: str | Path | None = None) -> Path:
    return drive_dir(root) / "overrides.json"


def feedback_path(root: str | Path | None = None) -> Path:
    return drive_dir(root) / "feedback.json"


def budget_path(root: str | Path | None = None) -> Path:
    return drive_dir(root) / "budget.json"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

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


def save_config(cfg: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(config_path(root), cfg)


def ensure_config(root: str | Path | None = None) -> Path:
    path = config_path(root)
    if not path.exists():
        outbox.atomic_write_json(path, DEFAULT_CONFIG)
    return path


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _norm(text) -> str:
    return str(text or "").strip().lower()


def _key(item: dict) -> str:
    return f"{_norm(item.get('object'))}|{item.get('direction') or 'approach'}"


def item_id(obj: str, direction: str = "approach") -> str:
    digest = hashlib.md5(f"{_norm(obj)}|{direction}".encode("utf-8")).hexdigest()[:10]
    return f"drv_{digest}"


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(x)))


def _noisy_or(values) -> float:
    prod = 1.0
    for v in values:
        prod *= (1.0 - _clamp(v))
    return _clamp(1.0 - prod)


def _freshness(evidence_at_iso: str, half_life_days: float, now: datetime) -> float:
    if not half_life_days or half_life_days <= 0:
        return 1.0
    at = outbox.parse_iso(evidence_at_iso)
    if not at:
        return 1.0
    age_days = max(0.0, (outbox.as_cst(now) - at).total_seconds() / 86400.0)
    return _clamp(math.exp(-math.log(2) * age_days / half_life_days))


# ---------------------------------------------------------------------------
# 手动 override（你拥有的，投影重算不覆盖）
# ---------------------------------------------------------------------------

def load_overrides(root: str | Path | None = None) -> dict:
    path = overrides_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, dict) else {}


def _save_overrides(items: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(overrides_path(root), {"version": 1, "items": items})


def set_override(object_text: str, action: str, *, value: float | None = None,
                 hours: float | None = None, note: str = "",
                 root: str | Path | None = None,
                 now: datetime | None = None) -> dict:
    if action not in ("boost", "suppress", "pin", "mute"):
        raise ValueError("action 必须是 boost/suppress/pin/mute")
    now = outbox.as_cst(now)
    until = outbox.to_iso(now + timedelta(hours=hours)) if hours else ""
    record = {
        "action": action,
        "value": float(value) if value is not None else None,
        "until": until,
        "at": outbox.to_iso(now),
        "note": str(note or ""),
    }
    items = load_overrides(root)
    items[_norm(object_text)] = record
    _save_overrides(items, root)
    return record


def clear_override(object_text: str, root: str | Path | None = None) -> bool:
    items = load_overrides(root)
    existed = items.pop(_norm(object_text), None) is not None
    _save_overrides(items, root)
    return existed


# ---------------------------------------------------------------------------
# 反馈（被回应强化、被忽略弱化）
# ---------------------------------------------------------------------------

def load_feedback(root: str | Path | None = None) -> dict:
    path = feedback_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data.get("objects") if isinstance(data, dict) else {}


def _save_feedback(objects: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(feedback_path(root), {"version": 1, "objects": objects})


def record_feedback(object_text: str, positive: bool,
                    root: str | Path | None = None,
                    now: datetime | None = None) -> dict:
    objects = load_feedback(root)
    key = _norm(object_text)
    rec = objects.setdefault(key, {"pos": 0, "neg": 0})
    rec["pos" if positive else "neg"] = int(rec.get("pos" if positive else "neg", 0)) + 1
    rec["updated_at"] = outbox.to_iso(outbox.as_cst(now))
    _save_feedback(objects, root)
    return rec


def feedback_multiplier(object_text: str, objects: dict) -> float:
    rec = objects.get(_norm(object_text))
    if not rec:
        return 1.0
    pos, neg = int(rec.get("pos", 0)), int(rec.get("neg", 0))
    return _clamp(1.0 + 0.15 * pos - 0.10 * neg, 0.3, 1.6)


def collect_feedback(root: str | Path | None = None,
                     now: datetime | None = None) -> dict:
    """扫 outbox 里带 drive_id 的消息：被回执=正反馈，过期未读=弱负反馈。"""
    now = outbox.as_cst(now)
    objects = load_feedback(root)
    seen = set()
    for item in outbox.list_items(root, include_shadow=True):
        drive_id = (item.get("data") or {}).get("drive_id")
        obj = (item.get("data") or {}).get("drive_object")
        if not drive_id or not obj:
            continue
        acked = any(
            (outbox.ack_dir(root) / f"{item['id']}.{ch}").exists()
            for ch in (item.get("channels") or [])
        )
        tag = f"{drive_id}:{item.get('id')}"
        if tag in seen:
            continue
        seen.add(tag)
        if acked:
            record_feedback(obj, True, root=root, now=now)
        else:
            expires = outbox.parse_iso(item.get("expires_at", ""))
            if expires and now >= expires:
                record_feedback(obj, False, root=root, now=now)
    return objects


# ---------------------------------------------------------------------------
# 投影：各记忆层 -> 原始证据
# ---------------------------------------------------------------------------

def _prefs(root: Path) -> dict:
    try:
        import yaml
        return yaml.safe_load((root / ".cortexia" / "user_preferences.yml")
                              .read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _push_profile(root: Path) -> dict:
    try:
        return json.loads((root / ".cortexia" / "push_profile.json")
                          .read_text(encoding="utf-8"))
    except Exception:
        return {}


def _chain_interest(root: Path) -> list[str]:
    try:
        if root.resolve() != VAULT_DIR.resolve():
            return []
        from cortexia_chain import ChainGraph
        cg = ChainGraph()
        return [h["keyword"] for h in cg.get_top_heads(15)]
    except Exception:
        return []


def _evidence(object, kind, direction, strength, confidence, evidence_type,
              evidence_at, source, detail="") -> dict:
    return {
        "object": str(object).strip(),
        "kind": kind,
        "direction": direction,
        "strength": _clamp(strength),
        "confidence": _clamp(confidence),
        "evidence_type": evidence_type,
        "evidence_at": evidence_at,
        "source": source,
        "detail": detail,
    }


def _proj_prefs(root: Path, now: datetime) -> list[dict]:
    prefs = _prefs(root)
    out: list[dict] = []
    at = outbox.to_iso(now)
    for topic in list(prefs.get("focus_areas") or []) + list(prefs.get("push_interests") or []):
        if str(topic).strip():
            out.append(_evidence(topic, "interest", "approach", 0.8, 0.9, "explicit",
                                 at, "user_preferences.yml", detail="显式关注"))
    for topic in prefs.get("avoid_topics") or []:
        if str(topic).strip():
            out.append(_evidence(topic, "avoidance", "avoid", 0.8, 0.9, "explicit",
                                 at, "user_preferences.yml", detail="显式回避"))
    style = str(prefs.get("communication_style") or "").strip()
    if style:
        out.append(_evidence("沟通风格：" + style, "tone", "approach", 0.9, 0.9,
                             "explicit", at, "user_preferences.yml", detail="沟通风格"))
    return out


def _proj_push_profile(root: Path, now: datetime) -> list[dict]:
    prof = _push_profile(root)
    if not prof:
        return []
    at = prof.get("updated_at") or outbox.to_iso(now)
    out = []
    for topic in prof.get("topics") or []:
        if str(topic).strip():
            out.append(_evidence(topic, "interest", "approach", 0.65, 0.6,
                                 "aggregated", at, "push_profile.json", detail="兴趣画像"))
    for topic in prof.get("avoid") or []:
        if str(topic).strip():
            out.append(_evidence(topic, "avoidance", "avoid", 0.6, 0.6,
                                 "aggregated", at, "push_profile.json", detail="兴趣画像回避"))
    return out


def _proj_chain(root: Path, now: datetime) -> list[dict]:
    out = []
    at = outbox.to_iso(now)
    for kw in _chain_interest(root):
        text = str(kw).strip()
        if not text or text.startswith("簇:") or text.startswith("领域:"):
            continue
        out.append(_evidence(text, "interest", "approach", 0.4, 0.35,
                             "inferred", at, "chain_graph", detail="热门链首"))
    return out


def _proj_deadlines(root: Path, now: datetime) -> list[dict]:
    try:
        import cortexia_schedule as schedule
    except Exception:
        return []
    out = []
    for event in schedule.upcoming(days=14, root=root, now=now):
        day = schedule.event_date(event)
        title = str(event.get("title") or "").strip()
        if not day or not title:
            continue
        days_left = (day - now.date()).days
        if days_left < 0:
            continue
        if days_left <= 1:
            strength = 0.95
        elif days_left <= 3:
            strength = 0.75
        elif days_left <= 7:
            strength = 0.6
        else:
            strength = 0.45
        when = "全天" if event.get("all_day") else str(event.get("start") or "")[11:16]
        out.append(_evidence(
            f"{title}（{day.isoformat()} {when}）", "deadline", "approach",
            strength, 1.0, "system", outbox.to_iso(now), "schedule",
            detail=f"{days_left} 天后"))
    return out


def _proj_commitments(root: Path, now: datetime) -> list[dict]:
    try:
        import cortexia_triggers as triggers
    except Exception:
        return []
    out = []
    at = outbox.to_iso(now)
    for trg in triggers.list_triggers(root):
        if trg.get("status") != "active":
            continue
        name = str(trg.get("name") or "").strip()
        if not name:
            continue
        out.append(_evidence(name, "commitment", "approach", 0.85, 1.0,
                             "explicit", at, "triggers", detail=trg.get("id", "")))
    return out


def project(root: str | Path | None, now: datetime | None = None,
            cfg: dict | None = None) -> list[dict]:
    root = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    evidences: list[dict] = []
    for fn in (_proj_prefs, _proj_push_profile, _proj_chain,
               _proj_deadlines, _proj_commitments):
        try:
            evidences.extend(fn(root, now))
        except Exception:
            continue
    return _merge_evidence(evidences, now, cfg or load_config(root))


def _merge_evidence(evidences: list[dict], now: datetime, cfg: dict) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for ev in evidences:
        groups.setdefault(_key(ev), []).append(ev)
    items: list[dict] = []
    hl_cfg = cfg.get("half_life_days") or {}
    caps = cfg.get("caps") or CAP_BY_KIND
    for key, evs in groups.items():
        top = max(evs, key=lambda e: EVIDENCE_RANK.get(e["evidence_type"], 0))
        kind = top["kind"]
        direction = evs[0]["direction"]
        # 半衰期：按 kind 与证据类型取
        if kind == "interest":
            hl_key = {
                "explicit": "interest_explicit",
                "aggregated": "interest_aggregated",
                "inferred": "interest_inferred",
            }.get(top["evidence_type"], "interest_inferred")
        else:
            hl_key = kind
        half_life = float(hl_cfg.get(hl_key, 0) or 0)
        evidence_at = max((e["evidence_at"] for e in evs), default=outbox.to_iso(now))
        raw_strength = _noisy_or([e["strength"] for e in evs])
        confidence = max(e["confidence"] for e in evs)
        fresh = _freshness(evidence_at, half_life, now)
        strength = _clamp(raw_strength * fresh)
        items.append({
            "id": item_id(top["object"], direction),
            "object": top["object"],
            "kind": kind,
            "direction": direction,
            "strength": round(strength, 4),
            "raw_strength": round(raw_strength, 4),
            "confidence": round(confidence, 4),
            "evidence_type": top["evidence_type"],
            "half_life_days": half_life,
            "cap": caps.get(kind, CAP_BY_KIND.get(kind, "remind")),
            "status": "active",
            "last_reinforced_at": evidence_at,
            "evidence_count": len(evs),
            "sources": sorted({e["source"] for e in evs}),
            "detail": next((e["detail"] for e in evs if e.get("detail")), ""),
            "pinned": False,
            "muted": False,
            "override": None,
        })
    return items


# ---------------------------------------------------------------------------
# 档位
# ---------------------------------------------------------------------------

def compute_tier(item: dict, cfg: dict) -> str:
    if item.get("direction") == "avoid" or item.get("muted"):
        return "suppress"
    cap = item.get("cap") or "remind"
    if cap == "suppress":
        return "suppress"
    if cap == "apply":
        return "apply"
    th = cfg.get("thresholds") or DEFAULT_CONFIG["thresholds"]
    strength = float(item.get("strength", 0))
    if strength >= th.get("advance", 0.75):
        level = 4
    elif strength >= th.get("remind", 0.55):
        level = 3
    elif strength >= th.get("ask", 0.35):
        level = 2
    else:
        level = 0
    level = min(level, TIER_LEVEL.get(cap, 3))
    return {0: "silent", 1: "apply", 2: "ask", 3: "remind", 4: "advance"}[level]


def _apply_overrides(items: list[dict], overrides: dict, feedback: dict,
                     now: datetime) -> None:
    for item in items:
        mult = feedback_multiplier(item["object"], feedback)
        item["strength"] = round(_clamp(item["strength"] * mult), 4)
        ov = overrides.get(_norm(item["object"]))
        if not ov:
            continue
        until = outbox.parse_iso(ov.get("until", "")) if ov.get("until") else None
        if until and until <= outbox.as_cst(now):
            continue
        item["override"] = ov
        action = ov.get("action")
        value = ov.get("value")
        if action == "pin":
            item["pinned"] = True
            if value is not None:
                item["strength"] = round(_clamp(value), 4)
        elif action == "boost" and value:
            item["strength"] = round(_clamp(item["strength"] + float(value)), 4)
        elif action == "suppress":
            if value:
                item["strength"] = round(_clamp(item["strength"] * (1 - float(value))), 4)
            item["suppressed"] = True
        elif action == "mute":
            item["muted"] = True


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------

def build_snapshot(root: str | Path | None = None, now: datetime | None = None,
                   cfg: dict | None = None, persist: bool = True) -> dict:
    root = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    cfg = cfg or load_config(root)
    items = project(root, now, cfg)
    _apply_overrides(items, load_overrides(root), load_feedback(root), now)
    for item in items:
        item["current_tier"] = compute_tier(item, cfg)
    items.sort(key=lambda x: (-x["strength"], x["object"]))
    top_n = int(cfg.get("top_n") or 200)
    kept = items[:top_n]
    active_objs = [i["object"] for i in kept
                   if i["current_tier"] in ("remind", "advance", "ask")][:4]
    summary = ("当前最在意：" + "、".join(active_objs)) if active_objs \
        else "当前没有需要主动推进的内驱力"
    snap = {
        "version": 1,
        "generated_at": outbox.to_iso(now),
        "mode": cfg.get("mode", "observe"),
        "summary": summary,
        "items": kept,
        "archived": max(0, len(items) - len(kept)),
        "warning": "",
    }
    if persist:
        try:
            outbox.atomic_write_json(snapshot_path(root), snap)
        except OSError:
            pass
    return snap


def load_snapshot(root: str | Path | None = None) -> dict | None:
    path = snapshot_path(root)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 候选动作
# ---------------------------------------------------------------------------

def propose_actions(items: list[dict], now: datetime | None = None,
                    cfg: dict | None = None) -> list[dict]:
    cfg = cfg or DEFAULT_CONFIG
    proposals = []
    for item in items:
        tier = item.get("current_tier")
        if tier not in ("ask", "remind", "advance"):
            continue
        object_text = item["object"]
        if item["kind"] == "deadline":
            title = f"日程临近：{object_text}"
            body = f"{object_text} 快到了（{item.get('detail') or ''}）。"
        elif item["kind"] == "commitment":
            title = f"委托：{object_text}"
            body = f"你让我盯的事「{object_text}」有进展，要不要看看？"
        else:
            title = f"关注：{object_text}"
            body = f"这段时间你常涉及「{object_text}」，要不要看看相关的新内容？"
        proposals.append({
            "item_id": item["id"],
            "object": object_text,
            "kind": item["kind"],
            "tier": tier,
            "title": title,
            "body": body,
            "strength": item["strength"],
            "dedupe_key": f"drive:{item['kind']}:{_norm(object_text)}:{tier}",
        })
    proposals.sort(key=lambda p: -p["strength"])
    # 兴趣类每拍最多提 N 条，避免刷屏；deadline / commitment 不受限
    limit = int(cfg.get("max_interest_proposals", 3) or 0) if isinstance(cfg, dict) else 3
    capped: list[dict] = []
    interest_count = 0
    for prop in proposals:
        if prop["kind"] == "interest":
            if limit and interest_count >= limit:
                continue
            interest_count += 1
        capped.append(prop)
    return capped


def dispatch_signals(signals: list, root: str | Path | None = None,
                     now: datetime | None = None, cfg: dict | None = None,
                     dry_run: bool = False) -> list[dict]:
    """把来源模块（日程/天气/订阅等）产出的信号统一真正入队。

    信号在 outbox.capture 上下文里被收集，这里再逐条走 outbox.enqueue，
    去重 / 静默 / 配额 / 合并仍由 outbox 把关；data 打上 via=drive 溯源。
    """
    root = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    ocfg = outbox.load_config(root)
    if dry_run:
        ocfg = outbox._deep_merge(ocfg, {"dry_run": True})
    dispatched: list[dict] = []
    for sig in signals or []:
        if not isinstance(sig, dict):
            continue
        item = outbox.enqueue(
            sig.get("kind") or "remind",
            sig.get("dedupe_key") or "",
            sig.get("title") or "Cortexia",
            sig.get("body") or "",
            priority=sig.get("priority") or "normal",
            channels=sig.get("channels"),
            not_before=(outbox.parse_iso(sig["not_before"])
                        if sig.get("not_before") else None),
            expires_at=(outbox.parse_iso(sig["expires_at"])
                        if sig.get("expires_at") else None),
            data={**(sig.get("data") or {}), "via": "drive"},
            root=root, now=now, cfg=ocfg)
        if item:
            dispatched.append(item)
    return dispatched


# ---------------------------------------------------------------------------
# 推进档：红线 guard + 预算 + 执行
# ---------------------------------------------------------------------------

def _protected_hit(rel_text: str) -> str:
    try:
        import cortexia_workspace as ws
        norm = str(rel_text).replace("\\", "/")
        for prefix in tuple(ws.PROTECTED_PREFIXES) + tuple(ws.READONLY_PREFIXES):
            if norm == prefix or norm.startswith(prefix.rstrip("/") + "/"):
                return prefix
    except Exception:
        return ""
    return ""


def red_line_check(tool: str, args: dict, root: str | Path,
                   cfg: dict) -> tuple[bool, str]:
    """返回 (allowed, reason)。allowed=False 表示撞红线，自主动作直接取消。"""
    allow = cfg.get("advance_tool_allow") or DEFAULT_CONFIG["advance_tool_allow"]
    if tool not in allow and not (tool == "execute_command" and cfg.get("advance_allow_shell")):
        return False, f"工具 {tool} 不在自主动作白名单（默认禁 shell / 外部 / 网络）"
    for key in (args or {}):
        low = str(key).lower()
        if any(s in low for s in ("password", "passwd", "secret", "token",
                                  "api_key", "apikey", "credential", "private_key")):
            return False, f"参数含凭据类字段 {key}"
    if tool in ("write_file", "apply_patch"):
        if tool == "write_file":
            rel = args.get("path") or args.get("file") or ""
            hit = _protected_hit(rel)
            if hit:
                return False, f"目标路径落在受保护/只读区：{hit}"
            try:
                from cortexia_workspace import Workspace
                Workspace(root).resolve(rel, for_write=True)
            except Exception as exc:
                return False, f"写入路径被工作区拒绝：{exc}"
        else:
            patch = str(args.get("patch") or args.get("text") or args.get("input") or "")
            for line in patch.splitlines():
                if line.startswith(("*** Add File:", "*** Update File:", "*** Delete File:")):
                    rel = line.split(":", 1)[1].strip()
                    hit = _protected_hit(rel)
                    if hit:
                        return False, f"补丁触及受保护/只读区：{hit}"
    return True, ""


def _load_budget(root: str | Path, now: datetime) -> dict:
    today = outbox.as_cst(now).strftime("%Y-%m-%d")
    try:
        data = json.loads(budget_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if data.get("date") != today:
        return {"date": today, "tool_calls": 0}
    return {"date": today, "tool_calls": int(data.get("tool_calls", 0))}


def _save_budget(root: str | Path, budget: dict) -> None:
    outbox.atomic_write_json(budget_path(root), budget)


def _reject_approver(action, resource, details, risk):
    return "reject"


def execute_intent(intent: dict, root: str | Path | None = None,
                   now: datetime | None = None, cfg: dict | None = None) -> dict:
    """执行一个委托动作。intent 形如 {"steps":[{"tool":..,"args":{..}}]}。"""
    root = Path(root or VAULT_DIR)
    now = outbox.as_cst(now)
    cfg = cfg or load_config(root)
    if not cfg.get("advance_enabled"):
        return {"status": "disabled", "reason": "推进档未开启（advance_enabled=false）"}

    steps = intent.get("steps") or ([intent] if intent.get("tool") else [])
    steps = [s for s in steps if isinstance(s, dict) and s.get("tool")]
    if not steps:
        return {"status": "invalid", "reason": "没有可执行的步骤"}

    budget_cfg = cfg.get("budget") or DEFAULT_CONFIG["budget"]
    per_beat = int(budget_cfg.get("per_beat_tool_calls", 3))
    if len(steps) > per_beat:
        return {"status": "budget_exceeded",
                "reason": f"单拍调用 {len(steps)} 超过上限 {per_beat}"}

    for step in steps:
        ok, reason = red_line_check(step["tool"], step.get("args") or {}, root, cfg)
        if not ok:
            return {"status": "blocked", "reason": reason, "tool": step["tool"]}

    budget = _load_budget(root, now)
    daily_cap = int(budget_cfg.get("daily_tool_calls", 200))
    if budget["tool_calls"] + len(steps) > daily_cap:
        return {"status": "budget_exceeded",
                "reason": f"当日自主调用已达上限 {daily_cap}"}

    from cortexia_permissions import ToolPermission
    from cortexia_workspace import Workspace
    from cortexia_workspace_tools import WorkspaceToolContext

    allow = tuple(dict.fromkeys(
        list(cfg.get("advance_tool_allow") or [])
        + (["execute_command"] if cfg.get("advance_allow_shell") else [])))
    ctx = WorkspaceToolContext(
        root, ToolPermission("auto", approver=_reject_approver),
        workspace=Workspace(root), allowed_tools=allow, session_id="drive")

    results = []
    for step in steps:
        res = ctx.execute_one(step["tool"], step.get("args") or {})
        results.append({"tool": step["tool"], "result": res})
        if res.get("error") or res.get("ok") is False:
            break

    budget["tool_calls"] += len(results)
    _save_budget(root, budget)
    status = "ok" if all(not (r["result"].get("error") or r["result"].get("ok") is False)
                         for r in results) else "failed"
    return {"status": status, "results": results,
            "tool_calls_used": budget["tool_calls"]}


# ---------------------------------------------------------------------------
# 文本渲染
# ---------------------------------------------------------------------------

def render_snapshot_text(snap: dict) -> str:
    lines = [f"内驱力快照  {snap.get('generated_at', '')}  模式={snap.get('mode')}",
             f"  {snap.get('summary', '')}"]
    if snap.get("warning"):
        lines.append(f"  ⚠ {snap['warning']}")
    lines.append("")
    lines.append(f"  {'对象':<28}{'类型':<10}{'方向':<6}{'强度':<7}{'置信':<6}{'档位':<8}来源")
    for item in snap.get("items") or []:
        obj = item["object"][:26]
        lines.append(
            f"  {obj:<28}{item['kind']:<10}{item['direction']:<6}"
            f"{item['strength']:<7.2f}{item['confidence']:<6.2f}"
            f"{item['current_tier']:<8}{item['evidence_count']}项")
    lines.append("")
    lines.append(f"  共 {len(snap.get('items') or [])} 项，归档 {snap.get('archived', 0)} 项")
    return "\n".join(lines)
