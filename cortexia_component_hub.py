#!/usr/bin/env python3
"""cortexia_component_hub — 元器件库低库存提醒。

只读 HTTP 接口（workspace/项目/component-hub 的本地服务），服务不可达时静默跳过，
不阻塞守护进程。配置沿用 .cortexia/component_hub.json（project_dir/port）。

每天 08:10 后把低库存清单汇总成一条消息放进 outbox，同一日期只推一次。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime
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


def _after_time(now: datetime, at: str) -> bool:
    try:
        hour, minute = (int(part) for part in at.split(":", 1))
    except (ValueError, AttributeError):
        hour, minute = 8, 10
    return (now.hour, now.minute) >= (hour, minute)


def _body(items: list[dict], limit: int = 8) -> str:
    lines = []
    for item in items[:limit]:
        name = item.get("name") or item.get("model") or "未命名"
        model = item.get("model") or ""
        label = f"{name}（{model}）" if model else name
        lines.append(f"- {label} 剩 {item.get('stock', 0)}，阈值 {item.get('threshold', 0)}")
    if len(items) > limit:
        lines.append(f"……另有 {len(items) - limit} 项")
    return "低库存 " + str(len(items)) + " 项：\n" + "\n".join(lines)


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

    key = "chlow:" + now.strftime("%Y-%m-%d")
    item = outbox.enqueue(
        "component_low_stock",
        key,
        "元器件低库存",
        _body(items),
        priority="normal",
        root=root,
        now=now,
        cfg=cfg,
        data={"count": len(items)},
    )
    return {"low_stock": len(items), "enqueued": 1 if item else 0}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="元器件库低库存检查")
    parser.add_argument("--list", action="store_true", help="直接打印低库存清单")
    parser.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    args = parser.parse_args()
    if args.list:
        items = low_stock()
        print(_body(items) if items else "没有低库存元器件")
        return
    print(json.dumps(run(dry_run=args.dry_run), ensure_ascii=False))


if __name__ == "__main__":
    main()
