#!/usr/bin/env python3
"""cortexia_swarm — 多代理协调骨架（in-process swarm 的存储与协调原语）

只做进程内多 worker 协调的四块骨架，砍掉了 Claude Code 蜂群里我们不需要的部分
（tmux/iTerm2 pane 后端、跨机 bridge、UDS、跨进程文件锁）：

  1. 共享任务板：文件落盘，owner / status / blocked_by，claim 原子抢占
  2. 文件邮箱：每个代理一个 inbox JSON，轮询收发
  3. worker 注册表：记录常驻 worker 的存活/状态（线程存活由 worker 模块维护）
  4. 代理间消息：点名 / 广播

因为只在同一进程里跑，claim 的原子性用进程内 threading.Lock 就够。
真实执行循环在 cortexia_swarm_worker.py；对模型暴露的工具在 cortexia_api.py。

存储根：<VAULT_DIR>/.cortexia/swarm/<board_id>/
    board.json
    tasks/<task_id>.json
    inboxes/<agent_name>.json
    workers.json
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

# ------------------------------------------------------------------ 基础

_LOCKS: dict[str, threading.RLock] = {}
_MASTER = threading.Lock()


def _root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root) / ".cortexia" / "swarm"
    from cortexia_workspace import VAULT_DIR

    return Path(VAULT_DIR) / ".cortexia" / "swarm"


def _lock(board: str) -> threading.RLock:
    with _MASTER:
        lk = _LOCKS.get(board)
        if lk is None:
            lk = threading.RLock()
            _LOCKS[board] = lk
        return lk


def _safe(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "")).strip("._")
    return s or "default"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


def _board_dir(board: str, root=None) -> Path:
    return _root(root) / _safe(board)


def _task_path(board: str, task_id: str, root=None) -> Path:
    return _board_dir(board, root) / "tasks" / f"{_safe(task_id)}.json"


def _inbox_path(board: str, agent: str, root=None) -> Path:
    return _board_dir(board, root) / "inboxes" / f"{_safe(agent)}.json"


def _workers_path(board: str, root=None) -> Path:
    return _board_dir(board, root) / "workers.json"


# ------------------------------------------------------------------ 任务板

def _uid(prefix: str) -> str:
    """时间戳 + 纳秒 + 随机段，保证同一毫秒内连续创建也不撞。"""
    return (
        f"{prefix}_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        + f"_{time.time_ns() % 1_000_000:06d}_{os.urandom(2).hex()}"
    )


def _new_task_id() -> str:
    return _uid("t")


def create_board(name: str, lead: str = "team-lead",
                 members: list | None = None, root=None) -> dict:
    board = _safe(name or "swarm")
    with _lock(board):
        path = _board_dir(board, root) / "board.json"
        data = _read_json(path, None)
        if data:
            return data
        data = {
            "name": board,
            "lead": lead,
            "members": list(dict.fromkeys([lead, *(members or [])])),
            "created_at": _now(),
        }
        _write_json(path, data)
        return data


def get_board(board: str, root=None) -> dict | None:
    return _read_json(_board_dir(board, root) / "board.json", None)


def list_boards(root=None) -> list[dict]:
    base = _root(root)
    out = []
    if base.exists():
        for d in base.iterdir():
            if d.is_dir():
                b = _read_json(d / "board.json", None)
                if b:
                    out.append(b)
    return out


def add_member(board: str, name: str, root=None) -> dict | None:
    with _lock(board):
        path = _board_dir(board, root) / "board.json"
        data = _read_json(path, None)
        if not data:
            return None
        if name not in data["members"]:
            data["members"].append(name)
            _write_json(path, data)
        return data


def add_task(board: str, subject: str, description: str = "",
             blocked_by: list | None = None, root=None) -> dict:
    task = {
        "id": _new_task_id(),
        "subject": str(subject or "").strip(),
        "description": str(description or "").strip(),
        "owner": "",
        "status": "pending",
        "blocked_by": [str(b) for b in (blocked_by or [])],
        "result": "",
        "created_at": _now(),
        "updated_at": _now(),
    }
    with _lock(board):
        _write_json(_task_path(board, task["id"], root), task)
    return task


def get_task(board: str, task_id: str, root=None) -> dict | None:
    return _read_json(_task_path(board, task_id, root), None)


def list_tasks(board: str, status: str = "", owner: str = "", root=None) -> list[dict]:
    d = _board_dir(board, root) / "tasks"
    out = []
    if d.exists():
        for p in sorted(d.glob("*.json")):
            t = _read_json(p, None)
            if not t:
                continue
            if status and t.get("status") != status:
                continue
            if owner and t.get("owner") != owner:
                continue
            out.append(t)
    out.sort(key=lambda t: t.get("created_at") or "")
    return out


def update_task(board: str, task_id: str, root=None, **fields) -> dict | None:
    with _lock(board):
        path = _task_path(board, task_id, root)
        task = _read_json(path, None)
        if not task:
            return None
        for k, v in fields.items():
            if k in ("id", "created_at"):
                continue
            task[k] = v
        task["updated_at"] = _now()
        _write_json(path, task)
        return task


def _is_done(board: str, task_id: str, root=None) -> bool:
    t = get_task(board, task_id, root)
    return bool(t and t.get("status") == "completed")


def claim(board: str, task_id: str, agent: str, root=None) -> dict:
    """原子抢占：owner 已属他人或依赖未完成则失败。"""
    with _lock(board):
        path = _task_path(board, task_id, root)
        task = _read_json(path, None)
        if not task:
            return {"ok": False, "reason": "not_found"}
        if task.get("owner") and task["owner"] != agent:
            return {"ok": False, "reason": "owned", "owner": task["owner"]}
        if task.get("status") == "completed":
            return {"ok": False, "reason": "completed"}
        blocked = [b for b in task.get("blocked_by") or [] if not _is_done(board, b, root)]
        if blocked:
            return {"ok": False, "reason": "blocked", "blocked_by": blocked}
        task["owner"] = agent
        task["status"] = "in_progress"
        task["updated_at"] = _now()
        _write_json(path, task)
        return {"ok": True, "task": task}


def complete(board: str, task_id: str, result: str = "", root=None) -> dict | None:
    """完成任务并解锁依赖它的下游任务。"""
    with _lock(board):
        path = _task_path(board, task_id, root)
        task = _read_json(path, None)
        if not task:
            return None
        task["status"] = "completed"
        if result:
            task["result"] = str(result)
        task["updated_at"] = _now()
        _write_json(path, task)
        # 解锁下游
        d = _board_dir(board, root) / "tasks"
        if d.exists():
            for p in d.glob("*.json"):
                t = _read_json(p, None)
                if not t:
                    continue
                if task_id in (t.get("blocked_by") or []):
                    t["blocked_by"] = [b for b in t["blocked_by"] if b != task_id]
                    t["updated_at"] = _now()
                    _write_json(p, t)
        return task


def available(board: str, root=None) -> list[dict]:
    """可领取：pending、无 owner、依赖全已完成。"""
    out = []
    for t in list_tasks(board, status="pending", root=root):
        if t.get("owner"):
            continue
        if all(_is_done(board, b, root) for b in t.get("blocked_by") or []):
            out.append(t)
    return out


def claim_next(board: str, agent: str, root=None) -> dict | None:
    """抢第一张可领的任务，返回任务或 None。"""
    for t in available(board, root):
        res = claim(board, t["id"], agent, root)
        if res.get("ok"):
            return res["task"]
    return None


# ------------------------------------------------------------------ 邮箱

def send(board: str, frm: str, to: str, text: str,
         type: str = "text", root=None) -> dict:
    msg = {
        "id": _uid("m"),
        "from": str(frm or ""),
        "to": str(to or ""),
        "text": str(text or ""),
        "type": type or "text",
        "ts": _now(),
        "read": False,
    }
    with _lock(board):
        path = _inbox_path(board, to, root)
        msgs = _read_json(path, [])
        if not isinstance(msgs, list):
            msgs = []
        msgs.append(msg)
        _write_json(path, msgs)
    return msg


def broadcast(board: str, frm: str, text: str, type: str = "text", root=None) -> list[str]:
    b = get_board(board, root) or {"members": []}
    sent = []
    for m in b.get("members", []):
        if m == frm:
            continue
        send(board, frm, m, text, type, root)
        sent.append(m)
    return sent


def read_all(board: str, agent: str, root=None) -> list[dict]:
    msgs = _read_json(_inbox_path(board, agent, root), [])
    return msgs if isinstance(msgs, list) else []


def read_unread(board: str, agent: str, root=None) -> list[dict]:
    return [m for m in read_all(board, agent, root) if not m.get("read")]


def mark_read(board: str, agent: str, ids: list | None = None, root=None) -> int:
    with _lock(board):
        path = _inbox_path(board, agent, root)
        msgs = _read_json(path, [])
        if not isinstance(msgs, list):
            return 0
        n = 0
        for m in msgs:
            if m.get("read"):
                continue
            if ids is None or m.get("id") in ids:
                m["read"] = True
                n += 1
        if n:
            _write_json(path, msgs)
        return n


def drain(board: str, agent: str, root=None) -> list[dict]:
    """取走全部未读并标记已读。"""
    with _lock(board):
        path = _inbox_path(board, agent, root)
        msgs = _read_json(path, [])
        if not isinstance(msgs, list):
            return []
        unread = [m for m in msgs if not m.get("read")]
        for m in unread:
            m["read"] = True
        if unread:
            _write_json(path, msgs)
        return unread


# ------------------------------------------------------------------ worker 注册表

def set_worker(board: str, name: str, root=None, **state) -> dict:
    with _lock(board):
        path = _workers_path(board, root)
        data = _read_json(path, {})
        if not isinstance(data, dict):
            data = {}
        entry = data.get(name) or {"name": name, "started_at": _now()}
        entry.update(state)
        entry["last_update"] = _now()
        data[name] = entry
        _write_json(path, data)
        return entry


def remove_worker(board: str, name: str, root=None) -> None:
    with _lock(board):
        path = _workers_path(board, root)
        data = _read_json(path, {})
        if isinstance(data, dict) and name in data:
            data.pop(name, None)
            _write_json(path, data)


def get_workers(board: str, root=None) -> dict:
    data = _read_json(_workers_path(board, root), {})
    return data if isinstance(data, dict) else {}
