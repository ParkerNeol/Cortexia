"""cortexia_host — 本机运行状态采集

给远程场景提供「电脑现在怎么样」的事实数据：CPU / 内存 / 磁盘 / 开机时长 /
电池 / 前台窗口。不依赖界面，psutil 缺失时返回可用的部分。
"""

from __future__ import annotations

import time
from datetime import datetime


def _data_dir() -> str:
    from cortexia_workspace import VAULT_DIR

    return str(VAULT_DIR)


def _foreground() -> dict | None:
    try:
        import cortexia_windows
        from cortexia_localclaw.window_guard import blocked_reason

        win = cortexia_windows.active_window()
    except Exception:
        return None
    if win is None:
        return None
    title = win.title
    process = win.process
    if blocked_reason(title, process, for_read=True):
        title = "[已隐藏]"
        process = ""
    return {
        "title": title,
        "process": process,
        "x": win.x,
        "y": win.y,
        "width": win.width,
        "height": win.height,
    }


def snapshot() -> dict:
    """采集一次本机状态。CPU 采样约 0.2 秒。"""
    data: dict = {
        "sampled_at": datetime.now().isoformat(timespec="seconds"),
    }

    try:
        import psutil

        data["cpu_percent"] = round(psutil.cpu_percent(interval=0.2), 1)
        data["cpu_count"] = psutil.cpu_count(logical=True)

        mem = psutil.virtual_memory()
        data["memory"] = {
            "total_gb": round(mem.total / 1024 ** 3, 1),
            "used_percent": round(mem.percent, 1),
        }

        disk = psutil.disk_usage(_data_dir())
        data["disk"] = {
            "total_gb": round(disk.total / 1024 ** 3, 1),
            "free_gb": round(disk.free / 1024 ** 3, 1),
            "used_percent": round(disk.percent, 1),
        }

        data["uptime_hours"] = round(
            (time.time() - psutil.boot_time()) / 3600, 1
        )

        try:
            battery = psutil.sensors_battery()
            if battery is not None:
                data["battery"] = {
                    "percent": round(battery.percent, 1),
                    "plugged": bool(battery.power_plugged),
                }
        except Exception:
            pass
    except Exception as exc:
        data["error"] = f"psutil 不可用: {type(exc).__name__}: {exc}"

    foreground = _foreground()
    if foreground is not None:
        data["foreground_window"] = foreground

    return data
