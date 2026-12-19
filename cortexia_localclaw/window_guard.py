"""cortexia_localclaw/window_guard — 窗口黑名单守卫

动作原语入口的第一道闸：
- 鼠标：按坐标查窗口（WindowFromPoint 上溯顶层）
- 键盘 / 滚轮：查前台窗口
- 截图：把黑名单窗口的区域涂黑，OCR 也就读不到内容

只读操作传 for_read=True，命中 allow_read=true 的规则时放行。
"""

from __future__ import annotations

from typing import Iterable


class WindowBlocked(Exception):
    """目标窗口在黑名单中，操作已阻止。"""


def _windows():
    import cortexia_windows

    return cortexia_windows


def blocked_reason(title: str, process: str = "", for_read: bool = False) -> str:
    from .blacklist import is_window_blacklisted

    blocked, reason = is_window_blacklisted(title, process, for_read=for_read)
    return reason if blocked else ""


def guard_point(x: int, y: int) -> None:
    """点击前检查坐标落点窗口。"""
    info = _windows().window_at_point(x, y)
    if info is None:
        return
    reason = blocked_reason(info.title, info.process)
    if reason:
        raise WindowBlocked(
            f"窗口「{info.title}」在黑名单中（{reason}），已阻止操作"
        )


def guard_foreground() -> None:
    """键盘 / 滚轮前检查前台窗口。"""
    info = _windows().active_window()
    if info is None:
        return
    reason = blocked_reason(info.title, info.process)
    if reason:
        raise WindowBlocked(
            f"前台窗口「{info.title}」在黑名单中（{reason}），已阻止操作"
        )


def guard_cursor() -> None:
    """滚轮作用于光标下的窗口，按光标位置再查一次。"""
    try:
        import ctypes
        import ctypes.wintypes as wt

        point = wt.POINT()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
            return
        x, y = int(point.x), int(point.y)
    except Exception:
        return
    guard_point(x, y)


def filter_windows(windows: Iterable) -> tuple[list, int]:
    """过滤掉黑名单窗口，返回 (可见窗口, 隐藏数量)。"""
    kept = []
    hidden = 0
    for win in windows:
        if blocked_reason(win.title, win.process, for_read=True):
            hidden += 1
            continue
        kept.append(win)
    return kept, hidden


def mask_screenshot(img, region=None):
    """把黑名单窗口在截图里涂黑。region 为 (x, y, w, h) 时按偏移换算。"""
    if img is None:
        return img
    try:
        wins = _windows().list_windows()
    except Exception:
        return img

    offset_x = int(region[0]) if region else 0
    offset_y = int(region[1]) if region else 0
    draw = None
    for win in wins:
        if not blocked_reason(win.title, win.process, for_read=True):
            continue
        left = max(0, win.x - offset_x)
        top = max(0, win.y - offset_y)
        right = min(img.width, win.x + win.width - offset_x)
        bottom = min(img.height, win.y + win.height - offset_y)
        if right <= left or bottom <= top:
            continue
        if draw is None:
            from PIL import ImageDraw

            draw = ImageDraw.Draw(img)
        draw.rectangle([left, top, right, bottom], fill=(0, 0, 0))
    return img
