#!/usr/bin/env python3
"""cortexia_component_hub — 元器件库存提醒（智能筛选版）。

只读 HTTP 接口（workspace/项目/component-hub 的本地服务），服务不可达时静默跳过，
不阻塞守护进程。配置沿用 .cortexia/component_hub.json（project_dir/port）。

推送原则（不再每天把整份低库存清单怼给用户）：
只推「用户真正在意、且真的快没了」的料——满足下面任一相关性，且库存已耗尽/逼近阈值：

- used      最近有领用（checkout 历史在 usage_recent_days 天内）
- common    领用频次够高（总次数 >= common_min_checkouts）
- predicted 按历史领用节奏预测近期还会用到
- empty     已经彻底用完（库存 0）
- worsened  相比上次提醒，库存又掉了

纯「低于阈值但还有点、又从不领用」的料不推。每项有冷却：
同料 cooldown_days 天内不重复提醒，除非库存又恶化；已经报过「用完」的料
不再反复报，等补货后再次耗尽才重新提醒。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

DEFAULT_PROJECT_DIR = "workspace/项目/component-hub"
DEFAULT_PORT = 5000
DEFAULT_AT = "08:10"


def _config(root: str | Path | None) -> dict:
    base = Path(root) if root else outbox.VAULT_DIR
    path = base / ".cortexia" / "component_hub.json"
    data = {}
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {
        "project_dir": data.get("project_dir") or DEFAULT_PROJECT_DIR,
        "port": int(data.get("port") or DEFAULT_PORT),
    }


def _base_url(root: str | Path | None = None) -> str:
    cfg = _config(root)
    return f"http://127.0.0.1:{cfg['port']}"


def _get_json(path: str, root: str | Path | None = None, timeout: float = 2.0) -> dict | None:
    url = _base_url(root) + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, OSError):
        return None


def low_stock(root: str | Path | None = None) -> list[dict]:
    data = _get_json("/api/low-stock", root)
    if not data or not data.get("success"):
        return []
    return data.get("items") or []


def checkout_history(root: str | Path | None = None) -> list[dict]:
    data = _get_json("/api/history/stock", root)
    if not data or not data.get("success"):
        return []
    hist = data.get("history") or {}
    records = list(hist.get("checkoutHistory") or []) + list(hist.get("checkoutRecords") or [])
    return records


def _after_time(now: datetime, at: str) -> bool:
    try:
        hour, minute = (int(part) for part in at.split(":", 1))
    except (ValueError, AttributeError):
        hour, minute = 8, 10
    return (now.hour, now.minute) >= (hour, minute)


def _norm(name: str) -> str:
    return " ".join(str(name or "").lower().split())


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _usage_by_name(records: list[dict]) -> dict[str, list[datetime]]:
    """checkout 历史按料名聚合为时间点列表（升序）。"""
    by: dict[str, list[datetime]] = {}
    for r in records:
        if not isinstance(r, dict):
            continue
        name = r.get("componentName") or r.get("name") or r.get("component_name")
        ts = _parse_ts(r.get("timestamp") or r.get("at") or r.get("time"))
        if not name or ts is None:
            continue
        by.setdefault(_norm(name), []).append(ts)
    for v in by.values():
        v.sort()
    return by


def _reasons(item: dict, usage: list[datetime], now: datetime, cfg: dict) -> tuple[list[str], str]:
    """返回 (reasons, detail)。reasons 为空代表这条不该推。"""
    if now.tzinfo is not None:  # 与历史时间点（naive）对齐，避免 aware-naive 相减报错
        now = now.replace(tzinfo=None)
    stock = int(item.get("stock") or 0)
    reasons: list[str] = []
    detail_bits: list[str] = []

    recent_days = float(cfg.get("usage_recent_days", 30))
    common_min = int(cfg.get("common_min_checkouts", 3))
    horizon_days = float(cfg.get("predict_horizon_days", 14))

    recent = [t for t in usage if (now - t).days <= recent_days]
    if recent:
        reasons.append("used")
        detail_bits.append(f"近 {int(recent_days)} 天领用 {len(recent)} 次")
    if len(usage) >= common_min:
        if "used" not in reasons:
            reasons.append("common")
        detail_bits.append(f"累计领用 {len(usage)} 次")
    # 节奏预测：至少两次领用，按平均间隔预测下次，落在 horizon 内
    if len(usage) >= 2:
        gaps = [(usage[i + 1] - usage[i]).total_seconds() / 86400.0
                for i in range(len(usage) - 1)]
        gaps = [g for g in gaps if g > 0]
        if gaps:
            avg = sum(gaps) / len(gaps)
            if avg > 0:
                predicted_next = usage[-1] + timedelta(days=avg)
                if predicted_next <= now + timedelta(days=horizon_days):
                    if "predicted" not in reasons and "used" not in reasons:
                        reasons.append("predicted")
                        detail_bits.append(f"约每 {avg:.0f} 天用一次，快该用了")
    if stock <= 0:
        reasons.append("empty")
        detail_bits.append("已用完")
    return reasons, "、".join(detail_bits)


def _state_path(root: str | Path | None) -> Path:
    return outbox.proactive_dir(root) / "component_low_stock_state.json"


def _load_state(root: str | Path | None) -> dict:
    try:
        return json.loads(_state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict, root: str | Path | None) -> None:
    p = _state_path(root)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def select_items(items: list[dict], usage_map: dict[str, list[datetime]],
                 now: datetime, cfg: dict, state: dict) -> tuple[list[dict], list[dict]]:
    """按相关性+耗尽+冷却筛选。返回 (要推的条目, 全部被选中但需更新状态的)。"""
    if now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    cooldown_days = float(cfg.get("cooldown_days", 7))
    picked: list[dict] = []
    for item in items:
        name = item.get("name") or item.get("model") or ""
        usage_key = _norm(name)
        state_key = str(item.get("id") or usage_key)
        stock = int(item.get("stock") or 0)
        reasons, detail = _reasons(item, usage_map.get(usage_key, []), now, cfg)
        if not reasons:
            continue
        prev = state.get(state_key) or {}
        prev_stock = prev.get("stock")
        prev_notified_stock = prev.get("notified_stock")
        last_dt = _parse_ts(prev.get("last_notified"))
        worsened = prev_stock is not None and stock < int(prev_stock)

        # 已经报过「用完」且还没补货，就不再反复报
        if stock <= 0 and prev_notified_stock == 0:
            continue
        # 冷却期内的同一料，库存没继续掉就不重复推
        if last_dt is not None and (now - last_dt).days < cooldown_days and not worsened:
            continue
        picked.append({**item, "_reasons": reasons, "_detail": detail, "_key": state_key})

    # 空的、以及带领用证据的排前面
    def _rank(it):
        r = it["_reasons"]
        pri = 0
        if "empty" in r:
            pri -= 2
        if "used" in r:
            pri -= 1
        return (pri, int(it.get("stock") or 0))
    picked.sort(key=_rank)
    return picked


def _body(picked: list[dict], limit: int = 12) -> str:
    lines = []
    for item in picked[:limit]:
        name = item.get("name") or item.get("model") or "未命名"
        model = item.get("model") or ""
        label = f"{name}（{model}）" if model else name
        detail = item.get("_detail") or ""
        tail = f"，{detail}" if detail else ""
        lines.append(f"- {label} 剩 {item.get('stock', 0)}（阈值 {item.get('threshold', 0)}）{tail}")
    if len(picked) > limit:
        lines.append(f"……另有 {len(picked) - limit} 项")
    return f"库存提醒 {len(picked)} 项：\n" + "\n".join(lines)


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, dry_run: bool = False) -> dict:
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    section = (cfg.get("component_hub") or {}) if isinstance(cfg, dict) else {}
    if not section.get("enabled", True):
        return {"skipped": "disabled"}
    if not section.get("low_stock_daily", True):
        return {"skipped": "low_stock_daily off"}
    if not _after_time(now, str(section.get("at") or DEFAULT_AT)):
        return {"skipped": "before scheduled time"}

    items = low_stock(root)
    if not items:
        return {"low_stock": 0, "enqueued": 0}

    # 智能筛选（默认开）；关掉退回旧的「全量清单每天一次」
    if not section.get("smart", True):
        key = "chlow:" + now.strftime("%Y-%m-%d")
        item = outbox.enqueue(
            "component_low_stock", key, "元器件低库存", _body(items),
            priority="normal", root=root, now=now, cfg=cfg,
            data={"count": len(items)},
        )
        return {"low_stock": len(items), "enqueued": 1 if item else 0}

    usage_map = _usage_by_name(checkout_history(root))
    state = _load_state(root)
    picked = select_items(items, usage_map, now, section, state)
    if not picked:
        return {"low_stock": len(items), "relevant": 0, "enqueued": 0}

    key = "chlow:" + now.strftime("%Y-%m-%d")
    item = outbox.enqueue(
        "component_low_stock", key, "库存提醒", _body(picked),
        priority="normal", root=root, now=now, cfg=cfg,
        data={"count": len(picked), "reasons": sorted({r for p in picked for r in p["_reasons"]})},
    )
    if item and not item.get("shadow"):
        stamp = outbox.to_iso(now)
        for p in picked:
            st = state.get(p["_key"]) or {}
            st["stock"] = int(p.get("stock") or 0)
            st["notified_stock"] = int(p.get("stock") or 0)
            st["last_notified"] = stamp
            state[p["_key"]] = st
        _save_state(state, root)
    return {"low_stock": len(items), "relevant": len(picked), "enqueued": 1 if item else 0}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="元器件库库存提醒（智能筛选）")
    parser.add_argument("--list", action="store_true", help="打印当前会被推送的相关条目")
    parser.add_argument("--all", action="store_true", help="打印全部低库存条目（原始）")
    parser.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    args = parser.parse_args()
    if args.all:
        items = low_stock()
        print(_body(items) if items else "没有低库存元器件")
        return
    if args.list:
        now = outbox.as_cst(None)
        cfg = outbox.load_config(None)
        section = (cfg.get("component_hub") or {})
        usage_map = _usage_by_name(checkout_history(None))
        state = _load_state(None)
        picked = select_items(low_stock(), usage_map, now, section, state)
        print(_body(picked) if picked else "当前没有值得推送的库存项")
        return
    print(json.dumps(run(dry_run=args.dry_run), ensure_ascii=False))


if __name__ == "__main__":
    main()
