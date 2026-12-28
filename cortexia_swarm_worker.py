#!/usr/bin/env python3
"""cortexia_swarm_worker — 常驻 worker 循环（in-process swarm 的执行侧）

学习 Claude Code inProcessRunner 的骨架，但大幅简化：worker 不是一次性子代理，
而是一个常驻线程，跑完一轮变 idle，等下一条消息或退出；空闲时顺手去任务板抢活。

一轮对话由调用方注入的 turn_fn(prompt) -> str 执行（cortexia_api 用 run_subagent
包一层只读子代理）。这样这个模块不依赖带连字符的 cortexia-ai.py。

与 Claude Code 的差异（MVP）：
  - 只做只读 worker（turn_fn 是只读子代理），写能力留二期
  - worker 每轮结束后把结果自动写回 lead 的邮箱（type=result），不要求 worker 自己调
    SendMessage —— 减少模型负担，先跑通骨架
  - shutdown_request：默认自动同意退出（auto_approve_shutdown=True），"让模型决定"
    留二期
"""

from __future__ import annotations

import threading

import cortexia_swarm as swarm

POLL_INTERVAL_S = 2.0

_workers: dict[tuple, dict] = {}
_lock = threading.Lock()


def _turn_token(board: str, name: str) -> str:
    """worker 每轮的中止 token（与 cortexia_api 里传给 run_subagent 的一致）。"""
    return f"swarm:{swarm._safe(board)}:{swarm._safe(name)}"


def _state(board: str, name: str, root=None, **kw) -> None:
    try:
        swarm.set_worker(board, name, root=root, **kw)
    except Exception:
        pass


def spawn_worker(name: str, board: str, turn_fn, initial_prompt: str = "",
                 lead: str = "team-lead", root=None,
                 auto_approve_shutdown: bool = True) -> dict:
    """起一个常驻 worker 线程。turn_fn(prompt)->str。"""
    name = swarm._safe(name)
    board = swarm._safe(board)
    if not name:
        return {"ok": False, "error": "worker 名字不能为空"}
    if swarm.get_board(board, root) is None:
        return {"ok": False, "error": f"任务板不存在: {board}"}
    key = (board, name)
    with _lock:
        cur = _workers.get(key)
        if cur and cur["thread"].is_alive():
            return {"ok": False, "error": f"worker 已在运行: {name}"}
        ev = threading.Event()
        info = {"abort": ev, "state": "starting"}
        _workers[key] = info
    swarm.add_member(board, name, root)
    _state(board, name, root, state="starting", thread_alive=True)
    t = threading.Thread(
        target=_worker_loop,
        args=(name, board, turn_fn, initial_prompt, lead, root,
              auto_approve_shutdown, ev),
        name=f"swarm-{board}-{name}",
        daemon=True,
    )
    info["thread"] = t
    t.start()
    return {"ok": True, "name": name, "board": board}


def stop_worker(name: str, board: str, root=None) -> dict:
    key = (swarm._safe(board), swarm._safe(name))
    with _lock:
        info = _workers.get(key)
    if not info:
        return {"ok": False, "error": f"没有在运行的 worker: {name}"}
    info["abort"].set()
    # 真正打断正在执行的 turn：run_tool_loop 每步会检查 is_aborted(task_id)
    try:
        import cortexia_abort as _ab
        _ab.abort_task(_turn_token(board, name), source="swarm stop")
    except Exception:
        pass
    _state(board, name, root, state="stopping")
    return {"ok": True, "name": name}


def worker_status(board: str, root=None) -> dict:
    board = swarm._safe(board)
    reg = swarm.get_workers(board, root)
    with _lock:
        for key, info in list(_workers.items()):
            if key[0] != board:
                continue
            alive = info["thread"].is_alive()
            reg.setdefault(key[1], {})["thread_alive"] = alive
            if not alive and reg[key[1]].get("state") not in ("stopped",):
                reg[key[1]]["state"] = "stopped"
    return reg


# ------------------------------------------------------------------ 循环

def _format_task(task: dict) -> str:
    p = f"领取任务 #{task['id']}：{task.get('subject') or ''}"
    if task.get("description"):
        p += f"\n\n{task['description']}"
    return p


def _report(board: str, name: str, lead: str, about: str, text: str, root=None) -> None:
    body = f"[{name}] {about}\n{(text or '').strip()}"
    try:
        swarm.send(board, name, lead, body, type="result", root=root)
    except Exception:
        pass


def _wait_next(name: str, board: str, ev: threading.Event, root=None):
    """轮询：优先自己 inbox 的消息，其次任务板可抢的活。返回 (kind, payload)。"""
    while not ev.is_set():
        # 1) 自己的收件箱
        for m in swarm.read_unread(board, name, root):
            swarm.mark_read(board, name, [m.get("id")], root)
            if m.get("type") == "shutdown_request":
                return ("shutdown", m)
            return ("message", m)
        # 2) 任务板抢活
        task = swarm.claim_next(board, name, root)
        if task:
            return ("task", task)
        ev.wait(POLL_INTERVAL_S)
    return ("stop", None)


def _worker_loop(name, board, turn_fn, initial_prompt, lead, root,
                 auto_approve_shutdown, ev) -> None:
    token = _turn_token(board, name)

    def _run_turn(prompt: str) -> str:
        # 每轮开始清掉自己的中止标志（全局 Esc 标志不动）
        try:
            import cortexia_abort as _ab
            _ab.reset_task(token)
        except Exception:
            pass
        return turn_fn(prompt)

    try:
        _state(board, name, root, state="running", thread_alive=True)
        if initial_prompt:
            res = _run_turn(initial_prompt)
            _report(board, name, lead, "初始任务", res, root)
        while not ev.is_set():
            _state(board, name, root, state="idle", thread_alive=True)
            _report_idle(board, name, lead, root)
            kind, payload = _wait_next(name, board, ev, root)
            if kind in ("stop", "shutdown"):
                if kind == "shutdown":
                    _state(board, name, root, state="stopped", thread_alive=True)
                    try:
                        swarm.send(board, name, lead,
                                   f"[{name}] 收到 shutdown，已退出",
                                   type="shutdown_response", root=root)
                    except Exception:
                        pass
                break
            _state(board, name, root, state="running", thread_alive=True)
            if kind == "task":
                task = payload
                res = _run_turn(_format_task(task))
                swarm.complete(board, task["id"], result=(res or "").strip(), root=root)
                _report(board, name, lead, f"完成 task #{task['id']}", res, root)
            else:  # message
                res = _run_turn(str(payload.get("text") or ""))
                _report(board, name, lead, f"回复 {payload.get('from')}", res, root)
    except Exception as exc:  # noqa: BLE001
        _state(board, name, root, state="error", thread_alive=True, error=str(exc))
    finally:
        try:
            import cortexia_abort as _ab
            _ab.clear_task(token)
        except Exception:
            pass
        with _lock:
            info = _workers.get((board, name))
            if info and info.get("abort") is ev:
                _workers.pop((board, name), None)
        try:
            swarm.set_worker(board, name, root=root, state="stopped", thread_alive=False)
        except Exception:
            pass


def _report_idle(board: str, name: str, lead: str, root=None) -> None:
    try:
        swarm.send(board, name, lead, f"[{name}] 空闲，等待任务或消息",
                   type="idle", root=root)
    except Exception:
        pass
