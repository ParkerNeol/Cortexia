#!/usr/bin/env python3
"""cortexia_session_closeout — 每天 07:30 结束前一天的会话并提取。

桌面端和企业微信共用 project/_sessions/ 下的日志。到点后：

1. 找出至少有一轮对话、最后写入时间早于今天 07:30 的日志
2. 复制到 project/_pending/<id>_<YYYYMMDD>.log，追加结束标记
3. 清空活跃日志，同一 session id 下一条消息会重新开一份，避免旧内容重复提取
4. 以子进程跑 session-auto --tier fast，不拖住守护进程的提醒循环

幂等：处理完后活跃日志是空的，下一轮不会再选中。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import cortexia_outbox as outbox

VAULT_DIR = outbox.VAULT_DIR
DEFAULT_TIER = "fast"


# ---------------------------------------------------------------------------
# 路径与时间
# ---------------------------------------------------------------------------

def sessions_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / "project" / "_sessions"


def pending_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / "project" / "_pending"


def _parse_hm(text: str) -> int:
    try:
        hour, minute = str(text).split(":")[:2]
        return int(hour) * 60 + int(minute)
    except (ValueError, IndexError, TypeError):
        return 7 * 60 + 30


def _cutoff(now: datetime, at: str) -> datetime:
    minutes = _parse_hm(at)
    return now.replace(hour=minutes // 60, minute=minutes % 60,
                       second=0, microsecond=0)


def _has_turns(text: str, min_turns: int = 1) -> bool:
    return text.count("### ") >= max(1, min_turns)


_TITLE_LINE_RE = re.compile(r"^#\s*名称\s*[:：]\s*(.*)$")
_START_LINE_RE = re.compile(r"^#\s*开始时间\s*[:：]\s*(\d{4}-\d{2}-\d{2})")


def _session_date(text: str, path: Path) -> str:
    match = _START_LINE_RE.search(text)
    if match:
        return match.group(1)
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=outbox.CST)
    return mtime.strftime("%Y-%m-%d")


def _has_title(text: str) -> bool:
    for line in text.splitlines()[:12]:
        match = _TITLE_LINE_RE.match(line.strip())
        if match and match.group(1).strip():
            return True
    return False


def _ensure_title(text: str, day: str) -> str:
    """用户没命名时补一个日期标题；自动日期标题和实际会话日不符时纠正。"""
    lines = text.splitlines()
    for index, line in enumerate(lines[:12]):
        match = _TITLE_LINE_RE.match(line.strip())
        if not match:
            continue
        current = match.group(1).strip()
        if not current:
            break
        # 只纠正纯日期标题；用户自己起的名字不动
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", current) and current != day:
            indent = line[: len(line) - len(line.lstrip())]
            lines[index] = f"{indent}# 名称: {day}"
            return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        return text
    title = f"# 名称: {day}"
    index = next((i for i, line in enumerate(lines)
                  if line.strip().startswith("# 会话")), -1)
    if index >= 0:
        lines.insert(index + 1, title)
    else:
        lines.insert(0, title)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


# ---------------------------------------------------------------------------
# 选择与完结
# ---------------------------------------------------------------------------

def plan(now: datetime | None = None, root: str | Path | None = None,
         cfg: dict | None = None) -> list[Path]:
    """返回今天 07:30 之前就该结束的会话日志。"""
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    conf = cfg.get("session_closeout") or {}
    if not conf.get("enabled", True):
        return []
    cutoff = _cutoff(now, conf.get("at") or "07:30")
    if now < cutoff:
        return []
    min_turns = int(conf.get("min_turns") or 1)
    max_age = timedelta(hours=float(conf.get("max_age_hours") or 48))
    oldest = cutoff - max_age

    out: list[Path] = []
    directory = sessions_dir(root)
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.log")):
        if path.name.startswith("."):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size == 0:
            continue
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=outbox.CST)
        if not (oldest <= mtime < cutoff):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not _has_turns(text, min_turns):
            continue
        out.append(path)
    return out


def finalize_log(path: Path, now: datetime,
                 root: str | Path | None = None) -> Path | None:
    """复制到 pending、加结束标记、清空活跃日志。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not _has_turns(text):
        return None

    # 用户没命名就用会话开始日期补一个标题
    text = _ensure_title(text, _session_date(text, path))

    target_dir = pending_dir(root)
    target_dir.mkdir(parents=True, exist_ok=True)
    base = f"{path.stem}_{now.strftime('%Y%m%d')}"
    target = target_dir / f"{base}.log"
    if target.exists():
        target = target_dir / f"{base}_{now.strftime('%H%M%S')}.log"

    body = text.rstrip() + f"\n\n# 结束时间: {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
    target.write_text(body, encoding="utf-8")

    # 复制成功后才清空；清空失败也不会丢原始内容
    try:
        path.write_text("", encoding="utf-8")
    except OSError:
        pass
    return target


# ---------------------------------------------------------------------------
# 提取
# ---------------------------------------------------------------------------

def spawn_extraction(root: str | Path | None = None,
                     tier: str = DEFAULT_TIER) -> None:
    """独立进程跑 session-auto，避免三层提取阻塞守护进程。"""
    code_dir = Path(__file__).resolve().parent
    script = code_dir / "cortexia-ai.py"
    if not script.exists():
        raise RuntimeError(f"找不到 CLI: {script}")

    log_path = Path(root or VAULT_DIR) / ".cortexia" / "session_closeout.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("a", encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
           "CORTEXIA_EXPERIENCE_PUSH": "1"}
    if root:
        env["CORTEXIA_HOME"] = str(Path(root).resolve())
    args = [sys.executable, "-u", str(script), "session-auto",
            "--tier", tier or DEFAULT_TIER]
    try:
        subprocess.Popen(
            args,
            cwd=str(code_dir),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    finally:
        log.close()


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, dry_run: bool = False,
        spawn: bool = True) -> dict:
    now = outbox.as_cst(now)
    cfg = cfg or outbox.load_config(root)
    conf = cfg.get("session_closeout") or {}
    candidates = plan(now, root, cfg)
    result: dict = {
        "at": outbox.to_iso(now),
        "candidates": len(candidates),
        "finalized": [],
        "spawned": False,
    }
    if dry_run:
        result["paths"] = [str(p) for p in candidates]
        return result

    for path in candidates:
        try:
            target = finalize_log(path, now, root)
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响其它
            result.setdefault("errors", []).append(
                f"{path.name}: {type(exc).__name__}: {exc}")
            continue
        if target:
            result["finalized"].append(str(target))

    if result["finalized"] and spawn:
        try:
            spawn_extraction(root, conf.get("tier") or DEFAULT_TIER)
            result["spawned"] = True
        except Exception as exc:  # noqa: BLE001
            result["spawn_error"] = f"{type(exc).__name__}: {exc}"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="会话自动结束与提取")
    parser.add_argument("--dry-run", action="store_true", help="只列出要结束的会话")
    parser.add_argument("--no-spawn", action="store_true",
                        help="只移到 pending，不启动提取")
    parser.add_argument("--at", default=None, help="指定时刻 ISO（调试）")
    args = parser.parse_args()

    now = outbox.now_cst()
    if args.at:
        now = outbox.parse_iso(args.at) or now
    stats = run(now=now, dry_run=args.dry_run, spawn=not args.no_spawn)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
