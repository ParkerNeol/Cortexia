"""cortexia_abort — 全局中断信号

按 Esc 立刻中止正在进行的工具操作。用于替代逐次审批弹窗：
高风险操作直接执行，用户觉得不对就按 Esc。

实现：后台线程轮询 GetAsyncKeyState(VK_ESCAPE)，按下时置中断标志。
工具执行前调 check() 检查，已中断就抛 Aborted。

注意：
- 只在 Windows 生效，其他平台 check() 永远返回 False
- 中断标志是"一次性"的：触发后需要 reset() 才能继续
- 轮询间隔 50ms，足够快，CPU 占用可忽略
"""

from __future__ import annotations

import sys
import threading
import time

VK_ESCAPE = 0x1B
POLL_INTERVAL = 0.05

_aborted = False
_lock = threading.Lock()
_monitor: threading.Thread | None = None
_monitor_running = False
# 按任务取消：question_id → 取消标志。全局标志之外支持只中止某一个任务，
# 同一会话里其它任务不受影响（工作台卡片上的「取消」按钮用这个）。
_task_aborted: dict[str, bool] = {}


class Aborted(Exception):
    """用户按 Esc 中止了操作。"""


def _poll_loop() -> None:
    """后台轮询 Esc 键。"""
    global _aborted, _monitor_running
    try:
        import ctypes

        user32 = ctypes.windll.user32
    except Exception:
        _monitor_running = False
        return

    while _monitor_running:
        try:
            state = user32.GetAsyncKeyState(VK_ESCAPE)
            if state & 0x8000:
                with _lock:
                    _aborted = True
        except Exception:
            pass
        time.sleep(POLL_INTERVAL)


def start() -> None:
    """启动 Esc 监听。重复调用无副作用。"""
    global _monitor, _monitor_running
    if sys.platform != "win32":
        return
    if _monitor_running:
        return
    _monitor_running = True
    _monitor = threading.Thread(target=_poll_loop, name="cortexia-abort", daemon=True)
    _monitor.start()


def stop() -> None:
    """停止监听。"""
    global _monitor_running
    _monitor_running = False


def reset() -> None:
    """清除中断标志，允许继续操作。"""
    global _aborted
    with _lock:
        _aborted = False


def is_aborted(task_id: str | None = None) -> bool:
    with _lock:
        if task_id and _task_aborted.get(task_id):
            return True
        return _aborted


def check(task_id: str | None = None) -> None:
    """已中断则抛 Aborted。工具执行前调用。"""
    if is_aborted(task_id):
        raise Aborted("用户中止了操作")


def abort() -> None:
    """手动置中断标志（供测试或其他中断源调用）。"""
    global _aborted
    with _lock:
        _aborted = True


def abort_task(task_id: str) -> None:
    """只中止某个任务（question_id），不影响同进程里的其它任务。"""
    if not task_id:
        return
    with _lock:
        _task_aborted[task_id] = True


def reset_task(task_id: str) -> None:
    """任务开始时清掉它自己的取消标志（全局标志不动）。"""
    if not task_id:
        return
    with _lock:
        _task_aborted.pop(task_id, None)


def clear_task(task_id: str) -> None:
    """任务结束后清掉它的取消标志，避免字典无限增长。"""
    if not task_id:
        return
    with _lock:
        _task_aborted.pop(task_id, None)
