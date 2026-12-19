#!/usr/bin/env python3
"""cortexia-localclaw/core — LocalClaw 核心控制器 (脑-手闭环的手)

LocalClawCore 提供设备控制原语：截图、鼠标、键盘、命令执行、图像识别。
所有操作前自动截图记录到日志目录，支持 pyautogui 优先 + ctypes SendInput 降级。

用法:
    from cortexia_localclaw.core import LocalClawCore
    claw = LocalClawCore(vault_dir=Path("."))
    img = claw.screenshot()
    claw.click(100, 200)
"""

import logging
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageGrab

# ---------------------------------------------------------------------------
# 模块级日志目录 (由 executor 在初始化时设置)
# ---------------------------------------------------------------------------
_LOG_DIR: Optional[Path] = None


def _get_log_dir() -> Path:
    """返回日志目录，如果未设置则使用默认路径。"""
    if _LOG_DIR is not None:
        return _LOG_DIR
    return Path.home() / ".cortexia" / "logs" / "claw"


def _ensure_log_dir(log_dir: Path) -> Path:
    """确保日志目录存在。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


# ---------------------------------------------------------------------------
# 鼠标 / 键盘后端选择
# ---------------------------------------------------------------------------

_HAS_PYAUTOGUI = False
try:
    import pyautogui

    # FAILSAFE 会让鼠标移到屏幕角落时抛异常。模型按坐标点击可能正好落在角落，
    # 那样整个工具调用会崩，所以关掉。真需要紧急停止时直接杀进程。
    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0.05     # 操作间短暂停顿防过快
    _HAS_PYAUTOGUI = True
except ImportError:
    _HAS_PYAUTOGUI = False

# 无论 pyautogui 是否可用，都尝试加载 ctypes（Windows 降级备用）
_HAS_CTYPES = False
try:
    import ctypes
    from ctypes import wintypes

    _HAS_CTYPES = True
except ImportError:
    _HAS_CTYPES = False

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_KEY_MAP = {
    # 特殊键名映射（pyautogui -> ctypes 虚拟键码）
    "return": 0x0D,
    "enter": 0x0D,
    "escape": 0x1B,
    "esc": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "space": 0x20,
    "delete": 0x2E,
    "del": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "pgup": 0x21,
    "pgdn": 0x22,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "capslock": 0x14,
    "cap": 0x14,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
}


# ---------------------------------------------------------------------------
# ctypes SendInput 辅助（Windows 降级）
# ---------------------------------------------------------------------------


def _ctypes_send_key(vk_code: int, press: bool) -> None:
    """通过 SendInput 发送单个按键事件（Windows）。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return

    try:
        # INPUT 结构定义
        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [
                ("type", wintypes.DWORD),
                ("ki", KEYBDINPUT),
            ]

        flags = 0
        if not press:
            flags |= 0x0002  # KEYEVENTF_KEYUP

        ki = KEYBDINPUT(vk_code, 0, flags, 0, None)
        inp = INPUT(1, ki)  # type=1 表示键盘输入

        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
    except Exception:
        pass  # 静默失败


def _ctypes_move_to(x: int, y: int) -> None:
    """通过 SetCursorPos 移动鼠标（Windows）。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetCursorPos(x, y)
    except Exception:
        pass


def _ctypes_click(button: str = "left") -> None:
    """通过 SendInput 执行鼠标点击（Windows）。

    不用 mouse_event：旧 API 在部分环境（Chromium/Electron 窗口、UIPI 场景）
    会被吞掉，SendInput 才是当前推荐路径。
    """
    if not _HAS_CTYPES or sys.platform != "win32":
        return
    try:
        MOUSEEVENTF_LEFTDOWN = 0x0002
        MOUSEEVENTF_LEFTUP = 0x0004
        MOUSEEVENTF_RIGHTDOWN = 0x0008
        MOUSEEVENTF_RIGHTUP = 0x0010
        MOUSEEVENTF_MIDDLEDOWN = 0x0020
        MOUSEEVENTF_MIDDLEUP = 0x0040

        if button == "right":
            down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        else:
            down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

        down_inp = INPUT(0, MOUSEINPUT(0, 0, 0, down, 0, None))
        up_inp = INPUT(0, MOUSEINPUT(0, 0, 0, up, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(down_inp), ctypes.sizeof(down_inp))
        ctypes.windll.user32.SendInput(1, ctypes.byref(up_inp), ctypes.sizeof(up_inp))
    except Exception:
        pass


def _ctypes_scroll(amount: int) -> None:
    """通过 SendInput 执行滚轮（Windows）。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return
    try:
        MOUSEEVENTF_WHEEL = 0x0800

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

        inp = INPUT(0, MOUSEINPUT(0, 0, amount, MOUSEEVENTF_WHEEL, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
    except Exception:
        pass


def _ctypes_mouse_down(button: str = "left") -> None:
    """按下鼠标键，拖拽用。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return
    try:
        flags = {
            "left": 0x0002,
            "right": 0x0008,
            "middle": 0x0020,
        }.get(button, 0x0002)

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

        inp = INPUT(0, MOUSEINPUT(0, 0, 0, flags, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
    except Exception:
        pass


def _ctypes_mouse_up(button: str = "left") -> None:
    """松开鼠标键，拖拽用。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return
    try:
        flags = {
            "left": 0x0004,
            "right": 0x0010,
            "middle": 0x0040,
        }.get(button, 0x0004)

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

        inp = INPUT(0, MOUSEINPUT(0, 0, 0, flags, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 剪贴板（ctypes，无第三方依赖）
# ---------------------------------------------------------------------------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _clipboard_open(retries: int = 6) -> bool:
    """打开剪贴板。别的进程可能短暂占用，重试几次。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return False
    for _ in range(retries):
        try:
            if ctypes.windll.user32.OpenClipboard(None):
                return True
        except Exception:
            return False
        time.sleep(0.02)
    return False


def clipboard_get() -> str:
    """读取剪贴板文本，失败返回空串。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return ""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    if not _clipboard_open():
        return ""
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def clipboard_set(text: str) -> bool:
    """写入剪贴板文本，成功返回 True。"""
    if not _HAS_CTYPES or sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]

    payload = (text + "\0").encode("utf-16-le")
    if not _clipboard_open():
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)
            return False
        try:
            ctypes.memmove(ptr, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            return False
        # SetClipboardData 成功后内存归系统所有，不能再 GlobalFree
        return True
    except Exception:
        return False
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 截图日志辅助
# ---------------------------------------------------------------------------


def _log_screenshot(img: Image.Image, prefix: str = "state") -> Optional[Path]:
    """将截图保存到日志目录，返回路径。"""
    try:
        log_dir = _ensure_log_dir(_get_log_dir())
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        path = log_dir / f"{prefix}_{ts}.png"
        img.save(path, "PNG")
        return path
    except Exception:
        return None


# ===========================================================================
# LocalClawCore
# ===========================================================================


class LocalClawCore:
    """LocalClaw 核心控制器：提供所有设备控制原语。

    支持两种后端：
      1. pyautogui（首选，功能完整）
      2. ctypes / SendInput（Windows 降级，无需额外安装）

    所有公共方法都会自动记录截图到日志目录。
    """

    def __init__(self, vault_dir: Optional[Path] = None):
        """初始化核心控制器。

        Args:
            vault_dir: 仓库根目录，用于定位 .cortexia/logs/claw。为 None 时使用默认路径。
        """
        global _LOG_DIR

        if vault_dir is not None:
            _LOG_DIR = vault_dir / ".cortexia" / "logs" / "claw"

        self._log_dir = _get_log_dir()
        _ensure_log_dir(self._log_dir)
        self.last_screenshot_path: Optional[Path] = None

        self._backend_info = "pyautogui" if _HAS_PYAUTOGUI else ("ctypes" if _HAS_CTYPES else "fallback")
        logging.info(f"LocalClawCore 初始化完成，后端: {self._backend_info}")

    # ----- 截图 ------------------------------------------------------------

    def screenshot(self, region: Optional[Tuple[int, int, int, int]] = None) -> Optional[Image.Image]:
        """截取屏幕（或指定区域）。

        Args:
            region: (x, y, w, h) 区域元组，为 None 时截取全屏。

        Returns:
            PIL Image 对象，失败时返回 None。
        """
        try:
            img = ImageGrab.grab(bbox=region)
            try:
                from .window_guard import mask_screenshot

                img = mask_screenshot(img, region)
            except Exception:
                pass
            self.last_screenshot_path = _log_screenshot(img, "screenshot")
            return img
        except Exception as e:
            logging.error(f"screenshot 失败: {e}")
            return None

    # ----- 鼠标操作 --------------------------------------------------------

    def click(self, x: int, y: int, button: str = "left") -> bool:
        """鼠标点击。

        Args:
            x: 屏幕 x 坐标。
            y: 屏幕 y 坐标。
            button: left / right / middle。

        Returns:
            是否成功。
        """
        from .window_guard import guard_point, mask_screenshot

        guard_point(x, y)
        try:
            _log_screenshot(mask_screenshot(ImageGrab.grab()), f"click_{button}_{x}_{y}")
            # 优先用 ctypes SendInput：pyautogui 的 click 在部分窗口（Chromium/
            # Electron、UIPI 场景）会被吞，实测点了没反应。SendInput 可靠。
            if sys.platform == "win32" and _HAS_CTYPES:
                _ctypes_move_to(x, y)
                time.sleep(0.02)
                _ctypes_click(button)
            elif _HAS_PYAUTOGUI:
                pyautogui.click(x, y, button=button)
            else:
                logging.warning("click: 无可用的输入后端")
                return False
            return True
        except Exception as e:
            logging.error(f"click({x}, {y}, {button}) 失败: {e}")
            return False

    def double_click(self, x: int, y: int) -> bool:
        """鼠标双击。

        Args:
            x: 屏幕 x 坐标。
            y: 屏幕 y 坐标。

        Returns:
            是否成功。
        """
        from .window_guard import guard_point, mask_screenshot

        guard_point(x, y)
        try:
            _log_screenshot(mask_screenshot(ImageGrab.grab()), f"dblclick_{x}_{y}")
            if sys.platform == "win32" and _HAS_CTYPES:
                _ctypes_move_to(x, y)
                time.sleep(0.02)
                _ctypes_click("left")
                time.sleep(0.05)
                _ctypes_click("left")
            elif _HAS_PYAUTOGUI:
                pyautogui.doubleClick(x, y)
            else:
                logging.warning("double_click: 无可用的输入后端")
                return False
            return True
        except Exception as e:
            logging.error(f"double_click({x}, {y}) 失败: {e}")
            return False

    def right_click(self, x: int, y: int) -> bool:
        """鼠标右键点击。

        Args:
            x: 屏幕 x 坐标。
            y: 屏幕 y 坐标。

        Returns:
            是否成功。
        """
        return self.click(x, y, button="right")

    # ----- 键盘操作 --------------------------------------------------------

    def type(self, text: str, interval: float = 0.01) -> bool:
        """键盘输入文本。

        统一走剪贴板粘贴：SendInput / pyautogui 逐字符输入在中文输入法
        激活时会被当成拼音组合，ASCII 也会被吞成候选词。粘贴不经过 IME。
        剪贴板不可用时才退回逐字符输入。

        Args:
            text: 要输入的文本。
            interval: 粘贴后的等待时间（秒）。

        Returns:
            是否成功。
        """
        from .window_guard import guard_foreground

        guard_foreground()
        if text and self.paste_text(text, interval=max(interval, 0.05)):
            return True
        try:
            if _HAS_PYAUTOGUI:
                for ch in text:
                    if ch == "\n":
                        pyautogui.press("enter")
                    elif ch == "\t":
                        pyautogui.press("tab")
                    else:
                        pyautogui.write(ch)
                    time.sleep(interval)
            elif sys.platform == "win32":
                for ch in text:
                    if ch == "\n":
                        _ctypes_send_key(_KEY_MAP["enter"], True)
                        _ctypes_send_key(_KEY_MAP["enter"], False)
                    elif ch.isalnum():
                        vk = ord(ch.upper())
                        _ctypes_send_key(vk, True)
                        time.sleep(interval)
                        _ctypes_send_key(vk, False)
                    else:
                        logging.warning(f"type: ctypes 后端不支持字符 {ch!r}")
                        return False
                    time.sleep(interval)
            else:
                logging.warning("type: 无可用的输入后端")
                return False
            return True
        except Exception as e:
            logging.error(f"type 失败: {e}")
            return False

    def paste_text(self, text: str, interval: float = 0.1,
                   restore: bool = True) -> bool:
        """把文本写进剪贴板并粘贴到当前焦点。用于中文和长文本。"""
        from .window_guard import guard_foreground

        guard_foreground()
        old = clipboard_get() if restore else ""
        if not clipboard_set(text):
            return False
        try:
            time.sleep(0.08)
            ok = self.hotkey(["ctrl", "v"])
            # 等目标进程真正读完剪贴板再恢复，太早会粘出旧内容或空内容
            time.sleep(max(interval, 0.15))
            return ok
        finally:
            if restore and old:
                try:
                    clipboard_set(old)
                except Exception:
                    pass

    def hotkey(self, keys: list[str]) -> bool:
        """按组合键，如 ["ctrl", "shift", "s"] / ["alt", "tab"]。

        优先 pyautogui：ctypes SendInput 发的组合键在部分窗口（记事本 UWP、
        Chromium）不生效。pyautogui 不可用时才退回 SendInput。
        """
        from .window_guard import guard_foreground

        guard_foreground()
        if not isinstance(keys, list) or not keys:
            return False
        normalized = [str(raw).strip().lower() for raw in keys]
        normalized = [key for key in normalized if key]

        if _HAS_PYAUTOGUI:
            alias = {"control": "ctrl", "esc": "escape", "return": "enter"}
            pressed = []
            try:
                for key in normalized:
                    name = alias.get(key, key)
                    pyautogui.keyDown(name)
                    pressed.append(name)
                    time.sleep(0.02)
                time.sleep(0.03)
                for name in reversed(pressed):
                    pyautogui.keyUp(name)
                    time.sleep(0.02)
                return True
            except Exception as e:
                logging.warning(f"pyautogui hotkey 失败，退回 SendInput: {e}")
                for name in reversed(pressed):
                    try:
                        pyautogui.keyUp(name)
                    except Exception:
                        pass

        vks: list[int] = []
        for key in normalized:
            if key in ("ctrl", "control"):
                vks.append(_KEY_MAP["ctrl"])
            elif key in ("shift", "alt", "win", "lwin", "rwin"):
                vks.append(_KEY_MAP[key])
            elif key in _KEY_MAP:
                vks.append(_KEY_MAP[key])
            elif len(key) == 1 and key.isalnum():
                vks.append(ord(key.upper()))
            else:
                logging.warning(f"hotkey: 不支持的键 {key!r}")
                return False
        if not vks:
            return False
        try:
            for vk in vks:
                _ctypes_send_key(vk, True)
                time.sleep(0.01)
            time.sleep(0.02)
            for vk in reversed(vks):
                _ctypes_send_key(vk, False)
                time.sleep(0.01)
            return True
        except Exception as e:
            logging.error(f"hotkey({keys}) 失败: {e}")
            return False

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             duration: float = 0.3, button: str = "left") -> bool:
        """从 (x1, y1) 拖拽到 (x2, y2)。"""
        from .window_guard import guard_point

        guard_point(x1, y1)
        guard_point(x2, y2)
        if button not in ("left", "right", "middle"):
            return False
        try:
            _ctypes_move_to(x1, y1)
            time.sleep(0.05)
            _ctypes_mouse_down(button)
            steps = max(4, int(duration / 0.02))
            for i in range(1, steps + 1):
                x = x1 + (x2 - x1) * i // steps
                y = y1 + (y2 - y1) * i // steps
                _ctypes_move_to(x, y)
                time.sleep(duration / steps)
            _ctypes_mouse_up(button)
            return True
        except Exception as e:
            logging.error(f"drag({x1},{y1} -> {x2},{y2}) 失败: {e}")
            try:
                _ctypes_mouse_up(button)
            except Exception:
                pass
            return False

    def press(self, key: str) -> bool:
        """按键（特殊键：Return, Escape, Tab, F1-F12 等）。

        Args:
            key: 键名，大小写不敏感。

        Returns:
            是否成功。
        """
        from .window_guard import guard_foreground

        guard_foreground()
        try:
            normalized = key.lower().strip()
            alias = {"esc": "escape", "return": "enter", "del": "delete",
                     "pgup": "pageup", "pgdn": "pagedown", "cap": "capslock"}
            if _HAS_PYAUTOGUI:
                pyautogui.press(alias.get(normalized, normalized))
            elif sys.platform == "win32" and _HAS_CTYPES and normalized in _KEY_MAP:
                vk = _KEY_MAP[normalized]
                _ctypes_send_key(vk, True)
                time.sleep(0.02)
                _ctypes_send_key(vk, False)
            else:
                logging.warning(f"press: 不支持按键 '{key}' 或无可用的输入后端")
                return False
            return True
        except Exception as e:
            logging.error(f"press('{key}') 失败: {e}")
            return False

    # ----- 滚轮 ------------------------------------------------------------

    def scroll(self, direction: str = "down", amount: int = 3) -> bool:
        """滚轮滚动。

        Args:
            direction: up / down。
            amount: 滚动单位数。

        Returns:
            是否成功。
        """
        from .window_guard import guard_cursor, guard_foreground

        guard_foreground()
        guard_cursor()
        try:
            if sys.platform == "win32" and _HAS_CTYPES:
                wheel_amount = amount * 120  # WHEEL_DELTA = 120
                if direction == "up":
                    wheel_amount = -wheel_amount
                _ctypes_scroll(wheel_amount)
            elif _HAS_PYAUTOGUI:
                clicks = amount if direction == "down" else -amount
                pyautogui.scroll(clicks)
            else:
                logging.warning("scroll: 无可用的输入后端")
                return False
            return True
        except Exception as e:
            logging.error(f"scroll({direction}, {amount}) 失败: {e}")
            return False

    # ----- 命令执行 --------------------------------------------------------

    def run(self, command: str, timeout: int = 30) -> Tuple[str, str, int]:
        """执行系统命令（subprocess 封装）。

        Args:
            command: 要执行的命令字符串。
            timeout: 超时秒数。

        Returns:
            (stdout, stderr, returncode) 三元组。
        """
        try:
            proc = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                timeout=timeout,
                text=True,
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            return (stdout, stderr, proc.returncode)
        except subprocess.TimeoutExpired:
            logging.warning(f"run 超时 ({timeout}s): {command[:80]}")
            return ("", f"命令执行超时（{timeout}秒）", -1)
        except Exception as e:
            logging.error(f"run 失败: {e}")
            return ("", str(e), -1)

    # ----- 图像识别 --------------------------------------------------------

    def find(self, template_path: str, confidence: float = 0.8) -> Optional[Tuple[int, int]]:
        """在屏幕上查找模板图像，返回中心坐标。

        使用 OpenCV 的 cv2.matchTemplate + TM_CCOEFF_NORMED。
        如果 OpenCV 不可用，返回 None。

        Args:
            template_path: 模板图片路径。
            confidence: 匹配阈值 0.0-1.0。

        Returns:
            (x, y) 中心坐标，未找到或出错时返回 None。
        """
        try:
            # 尝试导入 cv2
            import cv2
            import numpy as np
        except ImportError:
            logging.warning("find: OpenCV (cv2) 不可用，无法执行模板匹配")
            return None

        try:
            # 截取屏幕
            screenshot_img = ImageGrab.grab()
            screenshot_arr = np.array(screenshot_img.convert("RGB"))
            screenshot_cv = cv2.cvtColor(screenshot_arr, cv2.COLOR_RGB2BGR)

            # 加载模板
            template = cv2.imread(template_path, cv2.IMREAD_COLOR)
            if template is None:
                logging.error(f"find: 无法加载模板图片 '{template_path}'")
                return None

            # 模板匹配
            result = cv2.matchTemplate(screenshot_cv, template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(result)

            if max_val < confidence:
                logging.info(f"find: 未找到匹配 (最高分 {max_val:.3f} < 阈值 {confidence})")
                return None

            # 计算中心坐标
            h, w = template.shape[:2]
            cx = max_loc[0] + w // 2
            cy = max_loc[1] + h // 2

            logging.info(f"find: 找到模板 '{Path(template_path).name}' @ ({cx}, {cy}), 置信度 {max_val:.3f}")
            return (cx, cy)

        except Exception as e:
            logging.error(f"find('{template_path}') 失败: {e}")
            return None

    # ----- 等待 ------------------------------------------------------------

    def wait(self, seconds: float) -> None:
        """等待指定秒数。

        Args:
            seconds: 等待秒数。
        """
        time.sleep(seconds)

    # ----- 属性 ------------------------------------------------------------

    @property
    def backend(self) -> str:
        """返回当前使用的后端名称。"""
        return self._backend_info

    @property
    def log_dir(self) -> Path:
        """返回日志目录路径。"""
        return self._log_dir
