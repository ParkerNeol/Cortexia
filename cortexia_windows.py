"""cortexia_windows — Windows 窗口枚举

用 ctypes 调 user32 枚举可见窗口，拿标题和矩形。
不依赖 pywin32，纯标准库。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
from dataclasses import dataclass


def _enable_dpi_awareness() -> None:
    """把当前进程设成 per-monitor DPI aware。

    不设置时 user32 返回逻辑坐标，而 UI Automation 返回物理坐标，
    两者在 125% / 150% 缩放下会差一个系数，点击会系统性偏移。
    """
    if sys.platform != "win32":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


if _user32 is not None:
    # ctypes 默认按 c_int 解析返回值，64 位句柄会被截断，这里显式声明
    _user32.WindowFromPoint.restype = wt.HWND
    _user32.WindowFromPoint.argtypes = [_POINT]
    _user32.GetAncestor.restype = wt.HWND
    _user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    _user32.GetForegroundWindow.restype = wt.HWND
    if _kernel32 is not None:
        _kernel32.OpenProcess.restype = wt.HANDLE
        _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
        _kernel32.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)
        ]
        _kernel32.CloseHandle.argtypes = [wt.HANDLE]


@dataclass
class WindowInfo:
    handle: int
    title: str
    x: int
    y: int
    width: int
    height: int
    pid: int
    process: str = ""

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "process": self.process,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "pid": self.pid,
        }


def _is_visible(hwnd: int) -> bool:
    return bool(_user32.IsWindowVisible(hwnd))


def _title(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _pid(hwnd: int) -> int:
    pid = wt.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def process_name(pid: int) -> str:
    """按 pid 取进程可执行文件名（如 chrome.exe）。失败返回空串。"""
    if not pid or _kernel32 is None:
        return ""
    try:
        handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wt.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            ok = _kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            )
            if not ok:
                return ""
            return buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _window_info(hwnd: int) -> WindowInfo | None:
    title = _title(hwnd)
    x, y, w, h = _rect(hwnd)
    pid = _pid(hwnd)
    return WindowInfo(int(hwnd), title, x, y, w, h, pid, process_name(pid))


def window_info(hwnd: int, root: bool = True) -> WindowInfo | None:
    """按句柄取窗口信息。root=True 时上溯到顶层窗口。"""
    if _user32 is None:
        return None
    try:
        if root:
            parent = _user32.GetAncestor(hwnd, 2)  # GA_ROOT
            if parent:
                hwnd = parent
        return _window_info(hwnd)
    except Exception:
        return None


def child_windows(hwnd: int) -> list[WindowInfo]:
    """枚举子窗口（浏览器渲染控件、WebView 等）。"""
    if _user32 is None:
        return []
    results: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _callback(child, _lparam):
        try:
            info = _window_info(int(child))
            if info is not None:
                results.append(info)
        except Exception:
            pass
        return True

    try:
        _user32.EnumChildWindows(hwnd, _callback, 0)
    except Exception:
        return []
    return results


def class_name(hwnd: int) -> str:
    """取窗口类名，用于识别 Chrome_RenderWidgetHostHWND 这类控件。"""
    if _user32 is None:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, buf, 256)
        return buf.value
    except Exception:
        return ""


def list_windows(min_width: int = 80, min_height: int = 40) -> list[WindowInfo]:
    """列出所有可见、有标题、尺寸够大的顶层窗口。"""
    if _user32 is None:
        return []

    results: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _callback(hwnd, _lparam):
        if not _is_visible(hwnd):
            return True
        title = _title(hwnd)
        if not title.strip():
            return True
        x, y, w, h = _rect(hwnd)
        if w < min_width or h < min_height:
            return True
        pid = _pid(hwnd)
        results.append(
            WindowInfo(int(hwnd), title, x, y, w, h, pid, process_name(pid))
        )
        return True

    _user32.EnumWindows(_callback, 0)
    return results


def active_window() -> WindowInfo | None:
    """当前焦点窗口。"""
    if _user32 is None:
        return None
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None
    return _window_info(hwnd)


def window_at_point(x: int, y: int) -> WindowInfo | None:
    """屏幕坐标下最顶层的窗口（含子窗口时上溯到顶层）。"""
    if _user32 is None:
        return None
    hwnd = _user32.WindowFromPoint(_POINT(int(x), int(y)))
    if not hwnd:
        return None
    root = _user32.GetAncestor(hwnd, 2)  # GA_ROOT
    if not root:
        root = hwnd
    return _window_info(root)


def find_window(title_contains) -> WindowInfo | None:
    """按标题子串或窗口句柄找窗口。

    句柄比标题稳定：输入文字后标题会变，用句柄能继续定位同一个窗口。
    """
    if isinstance(title_contains, int):
        for win in list_windows():
            if win.handle == title_contains:
                return win
        return None
    needle = str(title_contains).strip().lower()
    if not needle:
        return None
    if needle.isdigit():
        handle = int(needle)
        for win in list_windows():
            if win.handle == handle:
                return win
    for win in list_windows():
        if needle in win.title.lower():
            return win
    return None


def activate_window(title_contains) -> WindowInfo | None:
    """按标题或句柄找窗口并提到前台。找不到返回 None。

    SetForegroundWindow 有前台锁限制：后台进程直接调可能被系统拒绝。
    这里用 AttachThreadInput 绕过——先把自己接到前台线程的输入队列，
    再调 SetForegroundWindow，成功率明显更高。
    """
    if _user32 is None:
        return None
    win = find_window(title_contains)
    if win is None:
        return None

    hwnd = win.handle
    try:
        # 最小化状态先还原，否则 SetForegroundWindow 只闪任务栏
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, 9)  # SW_RESTORE

        fg = _user32.GetForegroundWindow()
        fg_thread = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_thread = ctypes.windll.kernel32.GetCurrentThreadId()

        attached = False
        if fg_thread and fg_thread != cur_thread:
            attached = bool(_user32.AttachThreadInput(cur_thread, fg_thread, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(cur_thread, fg_thread, False)
    except Exception:
        return None
    return win


def launch_program(command: str) -> bool:
    """启动一个程序或打开文件/URL。用 os.startfile 走系统默认关联。"""
    import os

    target = command.strip()
    if not target:
        return False
    try:
        os.startfile(target)  # type: ignore[attr-defined]
        return True
    except OSError:
        pass
    # startfile 失败时退回 subprocess（处理带参数的命令）
    try:
        import subprocess

        subprocess.Popen(target, shell=True)
        return True
    except Exception:
        return False


def capture_window(title_contains: str):
    """截取指定窗口的内容（即使被遮挡）。返回 (PIL.Image, WindowInfo) 或 (None, None)。

    用 PrintWindow + PW_RENDERFULLCONTENT，能抓到被遮挡窗口和部分 GPU 渲染内容。
    坐标是窗口相对坐标，调用方需要加上 win.x / win.y 才是屏幕坐标。
    """
    if _user32 is None:
        return None, None
    win = find_window(title_contains)
    if win is None:
        return None, None

    try:
        import ctypes.wintypes as wt
        from PIL import Image

        gdi32 = ctypes.windll.gdi32
        hwnd = win.handle
        hdc = _user32.GetWindowDC(hwnd)
        if not hdc:
            return None, None
        mfc = gdi32.CreateCompatibleDC(hdc)
        bmp = gdi32.CreateCompatibleBitmap(hdc, win.width, win.height)
        gdi32.SelectObject(mfc, bmp)

        # PW_RENDERFULLCONTENT = 2，能抓 DirectComposition 内容
        ok = _user32.PrintWindow(hwnd, mfc, 2)

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD), ("biWidth", wt.LONG),
                ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            ]

        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = win.width
        bi.biHeight = -win.height  # 负数 = 自上而下
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(win.width * win.height * 4)
        lines = gdi32.GetDIBits(mfc, bmp, 0, win.height, buf, ctypes.byref(bi), 0)

        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mfc)
        _user32.ReleaseDC(hwnd, hdc)

        if not ok or not lines:
            return _grab_window_region(win)
        img = Image.frombuffer(
            "RGBA", (win.width, win.height), buf, "raw", "BGRA", 0, 1
        ).convert("RGB")
        return img, win
    except Exception:
        return _grab_window_region(win)


def _grab_window_region(win: WindowInfo):
    """PrintWindow 失败时退回屏幕截图裁剪。

    UWP / 部分 GPU 渲染窗口不支持 PrintWindow，直接截全屏再按窗口矩形裁。
    窗口被遮挡时裁到的会是上层窗口，所以调用方应先激活目标窗口。
    """
    try:
        from PIL import ImageGrab

        if win.width <= 0 or win.height <= 0:
            return None, None
        img = ImageGrab.grab(bbox=(
            win.x, win.y, win.x + win.width, win.y + win.height
        ))
        return img, win
    except Exception:
        return None, None
