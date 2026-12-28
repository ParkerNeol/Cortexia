#!/usr/bin/env python3
"""cortexia_proactive_daemon — 主动式智能守护进程。

每 60 秒一轮：
  1. 日程提醒：算到点的 slot，放 outbox
  2. 晨报兜底：07:30 后若还没发过，生成一次（和计划任务共用去重键）
  3. 天气巡检：未来几天行程地点的雨雪/大风/降温
  4. 信息聚合：按源间隔抓取，18:30 后发一条摘要（watch.digest_enabled，默认关）
  5. 想法回顾：20:30 后把久未推进的 status: 待验证 想法推一条（idea_review.enabled，默认关）
  6. 记忆整合：距上次 24 小时且新增会话够数时，合并重复事实并写报告
  7. 清理过期消息与账本

单实例锁 .cortexia/proactive/daemon.lock，重复启动会直接退出。
任何一步失败只记日志，不中断循环。

用法:
    python cortexia_proactive_daemon.py
    python cortexia_proactive_daemon.py --once --dry-run
    python cortexia_proactive_daemon.py --at 2026-12-08T20:00
"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox
import cortexia_idea_review as idea_review
import cortexia_schedule as schedule
import cortexia_session_closeout as session_closeout
import cortexia_triggers as triggers
import cortexia_weather as weather
import cortexia_watch as watch
import cortexia_dream as dream
import cortexia_component_hub as component_hub
import cortexia_llm_drift as llm_drift

VAULT_DIR = outbox.VAULT_DIR


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

def log_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "proactive_daemon.log"


def _log(message: str, root: str | Path | None = None) -> None:
    line = f"{outbox.to_iso(outbox.now_cst())} {message}"
    print(line, flush=True)
    path = log_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            path.replace(path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 单轮
# ---------------------------------------------------------------------------

def _reminder_items(now: datetime, root, cfg) -> dict:
    reminders = schedule.due_reminders(now, root=root, cfg=cfg)
    enqueued = 0
    for reminder in reminders:
        event = reminder["event"]
        if event.get("all_day"):
            day = schedule.event_date(event)
            if day:
                expires = datetime(day.year, day.month, day.day,
                                   tzinfo=outbox.CST) + timedelta(days=1)
            else:
                expires = now + timedelta(hours=12)
        else:
            start = schedule.start_datetime(event)
            expires = start + timedelta(hours=2) if start else now + timedelta(hours=2)
        slot_tag = str(reminder["key"]).rsplit(":", 1)[-1]
        item = outbox.enqueue(
            "reminder", reminder["key"], "日程提醒",
            schedule.render_reminder(event, reminder["label"]),
            priority="high" if slot_tag in ("t30", "t60") else "normal",
            expires_at=expires, root=root, now=now, cfg=cfg,
            data={"event_id": event.get("id"), "slot": slot_tag},
        )
        if item:
            enqueued += 1
    return {"due": len(reminders), "enqueued": enqueued}


def _brief_item(now: datetime, root, cfg) -> dict:
    if root and Path(root).resolve() != VAULT_DIR.resolve():
        # 晨报模块读的是全局数据目录；调试用临时根目录时跳过
        return {"skipped": "custom_root"}
    if not (7 <= now.hour < 12) or now.hour * 60 + now.minute < 7 * 60 + 30:
        return {"skipped": "not_morning"}
    key = f"brief:{now.strftime('%Y-%m-%d')}"
    if key in (outbox.load_ledger(root).get("keys") or {}):
        return {"skipped": "already"}
    try:
        import cortexia_brief as brief_mod
        brief = brief_mod.collect(now)
        if brief.get("empty"):
            return {"skipped": "empty"}
        body = brief_mod.render_markdown(brief)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    item = outbox.enqueue("brief", key, "晨报", body, priority="normal",
                          root=root, now=now, cfg=cfg)
    return {"enqueued": 1 if item else 0}


def _experience_item(now: datetime, root, cfg) -> dict:
    """每天 07:30 之后跑一次经验抽象；有新失败才真正调 LLM。

    抽象完顺带体检一次经验库：发现垃圾/低质规则就入队提醒，避免库长期膨胀。
    """
    if root and Path(root).resolve() != VAULT_DIR.resolve():
        return {"skipped": "custom_root"}
    if now.hour < 7 or (now.hour == 7 and now.minute < 30):
        return {"skipped": "not_morning"}
    try:
        import cortexia_experience as experience
        result = experience.review(root=root, now=now)
        try:
            au = experience.audit(root=root, now=now)
            result = {**result, "audit_verdict": au.get("verdict"),
                      "audit_findings": len(au.get("findings") or [])}
            # 只在「脏」（有空话规则/无效规则/误报缺口/日志超限）时主动提醒，
            # 一次性噪声占比这类 attention 不打扰用户，只在 health-check 里展示。
            if au.get("verdict") == "dirty":
                lines = [f"- [{f['level']}] {f['kind']} x{f['count']}：{f['action']}"
                         for f in (au.get("findings") or [])[:6]]
                body = "经验库体检：" + au.get("verdict") + "\n" + "\n".join(lines)
                key = f"expaudit:{now.date()}"
                outbox.enqueue("experience_audit", key, "经验库需要清理", body,
                               priority="normal", root=root, now=now, cfg=cfg)
        except Exception:  # noqa: BLE001 - 体检失败不影响 review 结果
            pass
        return result
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _agent_sessions_step(now: datetime, root, cfg, dry_run: bool = False) -> dict:
    """自动发现本机 agent 会话文件（Claude Code / CodeBuddy / Codex）。

    与 dream 一样只在真实数据目录运行；间隔由模块内的 interval_minutes 控制。
    """
    if root and Path(root).resolve() != VAULT_DIR.resolve():
        return {"skipped": "custom_root"}
    try:
        import cortexia_session_discover as discovery
        return discovery.run(now=now, root=root, cfg=cfg, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _dream_step(now: datetime, root, cfg) -> dict:
    """记忆整合。门控在模块内：默认 24 小时 + 新增 3 个会话才真正调 LLM。"""
    if root and Path(root).resolve() != VAULT_DIR.resolve():
        # 整合读的是全局 memory/，调试用临时根目录时跳过
        return {"skipped": "custom_root"}
    return dream.run(now=now, root=root, cfg=cfg)


def _drive_step(now: datetime, root, cfg, dry_run: bool = False) -> dict:
    """内驱力节拍：按事件 + 自适应间隔跑一拍。默认 observe，只记日志不投递。"""
    try:
        import cortexia_drive as drive
        import cortexia_drive_beat as beat
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    dcfg = drive.load_config(root)
    if not dcfg.get("enabled", True):
        return {"skipped": "disabled"}
    run, reason = beat.should_run(now, root=root, cfg=dcfg)
    if not run:
        return {"skipped": reason}
    log = beat.run_once(now=now, root=root, cfg=dcfg,
                        mode=("observe" if dry_run else None), reason=reason)
    return {"seq": log["seq"], "reason": reason,
            "items": log["items"], "proposals": log["proposals"],
            "actions": len(log["actions"])}


def _integrated_sources(now: datetime, root, cfg, dry_run: bool,
                        fetch, call_llm, drive_cfg: dict) -> dict:
    """来源模块（日程/天气/订阅/想法/库存/触发器）降级为信号源。

    在 outbox.capture 下跑它们各自的检测与文案，收集本该推送的信号，
    再交给 drive.dispatch_signals 统一入队（去重/静默/配额仍由 outbox 把关）。
    """
    try:
        import cortexia_drive as drive
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    sink: list = []
    reports: dict = {}
    runners = (
        ("reminders", lambda: _reminder_items(now, root, cfg)),
        ("weather", lambda: weather.run(now=now, root=root, cfg=cfg, fetch=fetch)),
        ("watch", lambda: watch.run(now=now, root=root, cfg=cfg,
                                    fetch=fetch, call_llm=call_llm, dry_run=dry_run)),
        ("component_hub", lambda: component_hub.run(
            now=now, root=root, cfg=cfg, dry_run=dry_run)),
        ("ideas", lambda: idea_review.review(
            now=now, root=root, cfg=cfg, dry_run=dry_run)),
        ("triggers", lambda: triggers.run(
            now=now, root=root, cfg=cfg, dry_run=dry_run)),
    )
    with outbox.capture(sink):
        for name, fn in runners:
            try:
                reports[name] = fn()
            except Exception as exc:  # noqa: BLE001
                reports[name] = {"error": f"{type(exc).__name__}: {exc}"}
                _log(f"[sources:{name}] 失败: {exc}", root)
    dispatched = drive.dispatch_signals(sink, root=root, now=now,
                                        cfg=drive_cfg, dry_run=dry_run)
    reports["captured"] = len(sink)
    reports["dispatched"] = len(dispatched)
    return reports


def run_once(now: datetime | None = None, root: str | Path | None = None,
             cfg: dict | None = None, dry_run: bool = False,
             fetch=None, call_llm=None) -> dict:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    if dry_run:
        cfg = outbox._deep_merge(cfg, {"dry_run": True})

    stats: dict = {"at": outbox.to_iso(now)}

    pre_steps = (
        # 晨报必须先读会话日志，再让 session closeout 清空它们
        ("brief", lambda: _brief_item(now, root, cfg)),
        ("experience", lambda: _experience_item(now, root, cfg)),
        ("sessions", lambda: session_closeout.run(
            now=now, root=root, cfg=cfg, dry_run=dry_run)),
        ("agent_sessions", lambda: _agent_sessions_step(
            now, root, cfg, dry_run=dry_run)),
        ("dream", lambda: _dream_step(now, root, cfg)),
    )

    integrated = False
    drive_cfg: dict = {}
    try:
        import cortexia_drive as _drive
        drive_cfg = _drive.load_config(root)
        integrated = bool(drive_cfg.get("enabled") and drive_cfg.get("integrate_sources"))
    except Exception:
        integrated = False

    if integrated:
        # 来源模块降级为信号源：在 capture 下跑检测，由 drive 统一投递
        source_steps = (
            ("sources", lambda: _integrated_sources(
                now, root, cfg, dry_run, fetch, call_llm, drive_cfg)),
        )
    else:
        source_steps = (
            ("reminders", lambda: _reminder_items(now, root, cfg)),
            ("weather", lambda: weather.run(now=now, root=root, cfg=cfg,
                                            fetch=fetch)),
            ("watch", lambda: watch.run(now=now, root=root, cfg=cfg,
                                        fetch=fetch, call_llm=call_llm,
                                        dry_run=dry_run)),
            ("component_hub", lambda: component_hub.run(
                now=now, root=root, cfg=cfg, dry_run=dry_run)),
            ("ideas", lambda: idea_review.review(
                now=now, root=root, cfg=cfg, dry_run=dry_run)),
            ("triggers", lambda: triggers.run(
                now=now, root=root, cfg=cfg, dry_run=dry_run)),
        )

    tail_steps = (
        ("llm_drift", lambda: llm_drift.run(now=now, root=root, cfg=cfg, dry_run=dry_run)),
        ("drive", lambda: _drive_step(now, root, cfg, dry_run=dry_run)),
        ("cleanup", lambda: outbox.cleanup(now=now, root=root)),
    )

    for name, step in pre_steps + source_steps + tail_steps:
        try:
            stats[name] = step()
        except Exception as exc:  # noqa: BLE001 - 单步失败不能拖垮守护进程
            stats[name] = {"error": f"{type(exc).__name__}: {exc}"}
            _log(f"[{name}] 失败: {exc}\n{traceback.format_exc()}", root)
    return stats


# ---------------------------------------------------------------------------
# 循环
# ---------------------------------------------------------------------------

def run_forever(interval: int = 60, root: str | Path | None = None,
                dry_run: bool = False) -> None:
    outbox.ensure_config(root)
    try:
        watch.ensure_sources_file(root)
    except Exception as exc:  # noqa: BLE001
        _log(f"生成默认信息源失败: {exc}", root)

    lock = outbox.proactive_dir(root) / "daemon.lock"
    try:
        with outbox.file_lock(lock, timeout=0.2):
            _log("守护进程已启动", root)
            # 空闲后台工作者：独立线程按空闲门控跑研究/整理任务
            try:
                import cortexia_worker

                cortexia_worker.start_worker_thread(root, dry_run=dry_run)
                _log("后台工作者线程已启动", root)
            except Exception as exc:  # noqa: BLE001
                _log(f"后台工作者启动失败: {exc}", root)
            while True:
                now = outbox.now_cst()
                try:
                    stats = run_once(now, root=root, dry_run=dry_run)
                    _log(f"tick {stats}", root)
                except Exception as exc:  # noqa: BLE001
                    _log(f"tick 失败: {exc}\n{traceback.format_exc()}", root)
                sleep = max(5, interval - (outbox.now_cst().second % interval))
                time.sleep(sleep)
    except TimeoutError:
        _log("已有守护进程在运行，退出", root)
    except KeyboardInterrupt:
        _log("守护进程已停止", root)


# ---------------------------------------------------------------------------
# 查询辅助（CLI 复用）
# ---------------------------------------------------------------------------

def event_rows(days: int = 14, root: str | Path | None = None,
               now: datetime | None = None,
               include_tentative: bool = True) -> list[dict]:
    return schedule.upcoming(days=days, include_tentative=include_tentative,
                             root=root, now=now)


def status(root: str | Path | None = None, now: datetime | None = None) -> dict:
    now = now or outbox.now_cst()
    base = outbox.status(now=now, root=root)
    base["events"] = len(schedule.upcoming(days=30, root=root, now=now))
    base["watch"] = {
        "sources": len(watch.load_sources(root)),
    }
    base["component_hub"] = {
        "low_stock": len(component_hub.low_stock(root)),
    }
    try:
        import cortexia_worker

        wstate = cortexia_worker.load_state(root)
        base["worker"] = {
            "enabled": bool(cortexia_worker.load_worker_config(root).get("enabled", True)),
            "paused": bool(wstate.get("paused")),
            "tasks": cortexia_worker.task_counts(root),
            "last_tick": wstate.get("last_tick") or "",
        }
    except Exception:
        pass
    return base


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Cortexia 主动式智能守护进程")
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("--at", default=None, help="指定时刻 ISO（调试）")
    parser.add_argument("--dry-run", action="store_true", help="只写队列不投递")
    parser.add_argument("--interval", type=int, default=60, help="循环间隔秒，默认 60")
    args = parser.parse_args()

    if args.once or args.at:
        now = outbox.now_cst()
        if args.at:
            try:
                now = outbox.parse_iso(args.at) or now
            except ValueError:
                print(f"时刻格式错误: {args.at}")
                return
        outbox.ensure_config()
        watch.ensure_sources_file()
        stats = run_once(now, dry_run=args.dry_run)
        print(json_dump(stats))
        return

    run_forever(interval=args.interval, dry_run=args.dry_run)


def json_dump(data) -> str:
    import json
    return json.dumps(data, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
