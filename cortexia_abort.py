"""cortexia_abort — 全局中断信号

按 Esc 立刻中止正在进行的工具操作。用于替代逐次审批弹窗：
高风险操作直接执行，用户觉得不对就按 Esc。

实现：后台线程轮询 GetAsyncKeyState(VK_ESCAPE)，按下时置中断标志。
工具执行前调 check() 检查，已中断就抛 Aborted。

Esc 的作用域（避免在别的窗口里按 Esc 误伤 Cortexia）：
- 前台窗口是 Cortexia 桌面壳（打包版 Cortexia.exe，或标题带 Cortexia 的 electron 窗口）
- 或者正在做桌面自动化（localclaw 动作工具 / desktop mission 运行期间），
  此时前台可能是被操作的目标窗口，Esc 仍然有效

注意：
- 只在 Windows 生效，其他平台 check() 永远返回 False
- 中断标志是"一次性"的：触发后需要 reset() 才能继续
- 轮询间隔 50ms，足够快，CPU 占用可忽略
"""

from __future__ import annotations

import contextlib
import sys
import threading
import time

VK_ESCAPE = 0x1B
POLL_INTERVAL = 0.05

_aborted = False
_abort_source = ""
_lock = threading.Lock()
_monitor: threading.Thread | None = None
_monitor_running = False
# 按任务取消：question_id → 取消标志。全局标志之外支持只中止某一个任务，
# 同一会话里其它任务不受影响（工作台卡片上的「取消」按钮用这个）。
_task_aborted: dict[str, bool] = {}
_task_sources: dict[str, str] = {}
# 桌面自动化嵌套计数：>0 时 Esc 不受前台窗口限制
_automation_depth = 0


class Aborted(Exception):
    """用户按 Esc 中止了操作。"""


def _foreground_is_cortexia() -> bool:
    """前台窗口是否属于 Cortexia 桌面壳。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False
        buf = ctypes.create_unicode_buffer(512)
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        name = ""
        if handle:
            try:
                size = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    name = buf.value.rsplit("\\", 1)[-1].lower()
            finally:
                kernel32.CloseHandle(handle)
        if name == "cortexia.exe":
            return True
        if name != "electron.exe":
            return False
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, 512)
        return "cortexia" in title.value.lower()
    except Exception:
        return False


def _poll_loop() -> None:
    """后台轮询 Esc 键。只在 Cortexia 前台或桌面自动化中生效。"""
    global _aborted, _abort_source, _monitor_running
    try:
        import ctypes

        user32 = ctypes.windll.user32
    except Exception:
        _monitor_running = False
        return

    esc_down = False
    while _monitor_running:
        try:
            state = user32.GetAsyncKeyState(VK_ESCAPE)
            down = bool(state & 0x8000)
            # 只在按下的边沿触发一次，长按不重复置位
            if down and not esc_down:
                with _lock:
                    depth = _automation_depth
                if depth > 0:
                    source = "Esc，桌面自动化中"
                elif _foreground_is_cortexia():
                    source = "Esc，Cortexia 窗口"
                else:
                    source = ""
                if source:
                    with _lock:
                        _aborted = True
                        _abort_source = source
            esc_down = down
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
    global _aborted, _abort_source
    with _lock:
        _aborted = False
        _abort_source = ""


def is_aborted(task_id: str | None = None) -> bool:
    with _lock:
        if task_id and _task_aborted.get(task_id):
            return True
        return _aborted


def abort_source(task_id: str | None = None) -> str:
    """中止来源（Esc / 远程急停 / 任务取消 等），没有则为空串。"""
    with _lock:
        if task_id and _task_aborted.get(task_id):
            return _task_sources.get(task_id, "")
        return _abort_source if _aborted else ""


def abort_message(task_id: str | None = None) -> str:
    """给模型/用户看的中止说明，带上来源。"""
    source = abort_source(task_id)
    return f"操作已中止（{source}）。" if source else "操作已中止。"


def check(task_id: str | None = None) -> None:
    """已中断则抛 Aborted。工具执行前调用。"""
    if is_aborted(task_id):
        source = abort_source(task_id)
        raise Aborted(f"用户中止了操作（{source}）" if source else "用户中止了操作")


def abort(source: str = "") -> None:
    """手动置中断标志（供测试、远程急停或其他中断源调用）。"""
    global _aborted, _abort_source
    with _lock:
        _aborted = True
        _abort_source = source or "手动中止"


def abort_task(task_id: str, source: str = "") -> None:
    """只中止某个任务（question_id），不影响同进程里的其它任务。"""
    if not task_id:
        return
    with _lock:
        _task_aborted[task_id] = True
        _task_sources[task_id] = source or "任务取消"


def reset_task(task_id: str) -> None:
    """任务开始时清掉它自己的取消标志（全局标志不动）。"""
    if not task_id:
        return
    with _lock:
        _task_aborted.pop(task_id, None)
        _task_sources.pop(task_id, None)


def clear_task(task_id: str) -> None:
    """任务结束后清掉它的取消标志，避免字典无限增长。"""
    if not task_id:
        return
    with _lock:
        _task_aborted.pop(task_id, None)
        _task_sources.pop(task_id, None)


def automation_active() -> bool:
    """当前是否有桌面自动化在执行（决定 Esc 是否放宽前台限制）。"""
    with _lock:
        return _automation_depth > 0


@contextlib.contextmanager
def automation():
    """标记一段桌面自动化操作：期间按 Esc 无论前台是谁都生效。"""
    global _automation_depth
    with _lock:
        _automation_depth += 1
    try:
        yield
    finally:
        with _lock:
            _automation_depth = max(0, _automation_depth - 1)
