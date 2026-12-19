# cortexia_localclaw/permission.py — 三级权限管理 (Spec B.2)
#
# 三级权限: readonly (截图/查找) / confirmed (弹窗确认) / autonomous (全部自动)

import json
import tkinter as tk
from tkinter import messagebox
from pathlib import Path
from enum import Enum

from cortexia_workspace import VAULT_DIR as _DATA_DIR


def _config_file() -> Path:
    return _DATA_DIR / ".cortexia" / "config" / "permission.json"


class PermissionLevel(Enum):
    READONLY = "readonly"
    CONFIRMED = "confirmed"
    AUTONOMOUS = "autonomous"


def confirm_action(step_description: str, tool: str, parameters: dict) -> bool:
    """显示 tkinter 确认弹窗。返回 True 表示用户同意。"""
    try:
        root = tk.Tk()
        root.withdraw()
        param_str = "\n".join([f"  {k}: {v}" for k, v in parameters.items()])
        message = (
            f"Cortexia 请求执行操作:\n\n{step_description}\n\n"
            f"工具: {tool}\n参数:\n{param_str}\n\n是否允许?"
        )
        result = messagebox.askyesno("Cortexia LocalClaw 权限确认", message)
        root.destroy()
        return result
    except Exception:
        # 无 GUI 环境不能弹窗，也就不该假装用户同意了。
        # 静默放行会让远程/无人值守场景绕过所有人工审批。
        return False


class PermissionManager:
    """三级权限管理器，状态持久化到 config/permission.json。"""

    def __init__(self):
        self._level = PermissionLevel.CONFIRMED  # 默认 confirmed
        self._load()

    @property
    def level(self) -> PermissionLevel:
        return self._level

    def set_level(self, level: str) -> None:
        """设置权限级别并持久化。level: 'readonly', 'confirmed', 'autonomous'"""
        self._level = PermissionLevel(level)
        self._save()

    def check(self, tool: str, parameters: dict) -> tuple[bool, str]:
        """权限检查。返回 (是否允许, 拒绝原因)。"""
        tool_short = tool.replace("localclaw.", "")
        if self._level == PermissionLevel.READONLY:
            if tool_short not in ("screenshot", "find"):
                return (False, f"只读模式下不允许 {tool_short} 操作")
        return (True, "")

    def requires_confirmation(self, tool: str, step_requires_confirmation: bool) -> bool:
        """是否需要弹窗确认。"""
        if self._level == PermissionLevel.AUTONOMOUS:
            return False
        if self._level == PermissionLevel.READONLY:
            return False  # check() 已拦截
        return step_requires_confirmation

    def _load(self):
        try:
            cfg = _config_file()
            if cfg.exists():
                data = json.loads(cfg.read_text(encoding="utf-8"))
                self._level = PermissionLevel(data.get("level", "confirmed"))
        except Exception:
            pass

    def _save(self):
        try:
            cfg = _config_file()
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps({"level": self._level.value}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
