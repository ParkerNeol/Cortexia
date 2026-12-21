#!/usr/bin/env python3
"""cortexia_journal — 多文件写入 journal 与原子写

借鉴 magpie 的 memory/journal 设计：批量改多个文件时先写 journal（含完整
目标内容），再逐个原子替换，全部完成后删除 journal。进程中途崩溃时，
下一次读（或显式 recover）按 journal 把未完成的写入补完，避免半写状态。

用法：
    from cortexia_journal import atomic_write_text, atomic_write_json, journal_write, recover

    # 单文件原子写（同目录临时文件 + os.replace）
    atomic_write_text(path, "内容")

    # 多文件事务（base_dir 下相对路径，内容为 UTF-8 文本）
    journal_write(base_dir, {Path("a.md"): "...", Path("b.json"): "..."})

    # 崩溃恢复（在加载数据前调用）
    recovered = recover(base_dir)
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

JOURNAL_DIR_NAME = ".journal"


def _journal_dir(base_dir: Path) -> Path:
    return Path(base_dir) / JOURNAL_DIR_NAME


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """原子写文本：同目录临时文件 + os.replace，保留原文件权限位。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding=encoding, newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data, compact: bool = True) -> None:
    """原子写 JSON。compact=True 用紧凑格式（链图数据文件用）。"""
    if compact:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    atomic_write_text(path, text)


def _safe_rel(base_dir: Path, rel: str) -> Path | None:
    """把相对路径解析到 base_dir 内；越界返回 None。"""
    base = Path(base_dir).resolve()
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def journal_write(base_dir: Path, changes: dict) -> None:
    """把多个文件作为一个事务写入。

    changes: {Path: str}，Path 可以是绝对路径（必须落在 base_dir 内）或相对路径。
    先原子写 journal，再逐个原子替换目标文件，最后删除 journal。
    """
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    targets: list[tuple[Path, str]] = []
    for key, content in changes.items():
        p = Path(key)
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(base.resolve()).as_posix()
            except ValueError as exc:
                raise ValueError(f"journal 路径越界: {key}") from exc
        else:
            rel = p.as_posix()
        target = _safe_rel(base, rel)
        if target is None:
            raise ValueError(f"journal 路径越界: {key}")
        entries.append({"path": rel, "content": str(content)})
        targets.append((target, str(content)))

    if not entries:
        return

    jdir = _journal_dir(base)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / f"{uuid.uuid4().hex}.json"
    journal = {
        "version": 1,
        "created": datetime.now().isoformat(timespec="seconds"),
        "files": entries,
    }
    # journal 本身必须原子落盘：写坏 journal 比不写更危险
    atomic_write_json(jpath, journal, compact=True)

    try:
        for target, content in targets:
            atomic_write_text(target, content)
    except Exception:
        # 中途失败保留 journal，下次 recover 补完
        raise
    else:
        try:
            if jpath.exists():
                jpath.unlink()
        except OSError:
            pass


def recover(base_dir: Path) -> list[str]:
    """补完未完成的 journal 写入。

    返回被恢复的文件相对路径列表。journal 损坏/越界时跳过该条并删除，
    不影响其它 journal 与正常读取。
    """
    base = Path(base_dir)
    jdir = _journal_dir(base)
    if not jdir.exists():
        return []
    recovered: list[str] = []
    for jpath in sorted(jdir.glob("*.json")):
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
            files = data.get("files") if isinstance(data, dict) else None
            if not isinstance(files, list):
                jpath.unlink(missing_ok=True)
                continue
            applied_any = False
            for item in files:
                if not isinstance(item, dict):
                    continue
                rel = str(item.get("path") or "")
                content = item.get("content")
                if not rel or not isinstance(content, str):
                    continue
                target = _safe_rel(base, rel)
                if target is None:
                    continue
                atomic_write_text(target, content)
                recovered.append(rel)
                applied_any = True
            if applied_any or files == []:
                jpath.unlink(missing_ok=True)
        except Exception:
            # 损坏的 journal 不阻塞读取，删掉避免反复失败
            try:
                jpath.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        if jdir.exists() and not any(jdir.iterdir()):
            jdir.rmdir()
    except OSError:
        pass
    return recovered


def pending_count(base_dir: Path) -> int:
    """还有几个未完成的 journal。"""
    jdir = _journal_dir(base_dir)
    if not jdir.exists():
        return 0
    return len(list(jdir.glob("*.json")))
