#!/usr/bin/env python3
"""cortexia_workspace — 工作区白名单与路径守卫

所有 AI 文件操作都必须经过这里解析。默认工作区：
    D:\\Desktop\\Cortexia\\workspace

规则：
- 相对路径基于工作区根目录解析
- 绝对路径、~ 展开、.. 穿越、符号链接解析后都必须仍在工作区内
- 读取只允许普通文件，写入不允许覆盖目录
- 拒绝空路径、空字符、UNC 路径和 Windows 备用数据流
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

# 安装版把数据放在 CORTEXIA_HOME（Electron 传 userData），源码运行回落到代码旁。
# 所有需要"用户数据根"的模块都从这里取，不要各自写 __file__。
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or Path(__file__).resolve().parent).resolve()
DEFAULT_WORKSPACE = VAULT_DIR / "workspace"
CONFIG_FILE = VAULT_DIR / ".cortexia" / "config.json"
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_PATH_LENGTH = 4096

# 项目根模式下禁止写入的路径（相对项目根的前缀）
PROTECTED_PREFIXES = (
    ".git",
    ".cortexia/config.json",
    ".cortexia/user_preferences.yml",
    ".env",
    "node_modules",
    "desktop/node_modules",
    "desktop/.next",
    "desktop/.next-desktop",
    "__pycache__",
)

# 项目根模式下只读、不可写也不可执行命令的目录（相对项目根的前缀）。
# 这些是"内核"：权限层、工作区守卫、路径校验本身。允许改它们等于允许绕过所有限制。
READONLY_PREFIXES = (
    "cortexia_workspace.py",
    "cortexia_workspace_tools.py",
    "cortexia_permissions.py",
    "cortexia_spill.py",
    "tests/",
)


class WorkspaceViolation(ValueError):
    """请求的路径不满足工作区约束。"""


def _configured_root() -> Path | None:
    """从 .cortexia/config.json 读取 workspace_root。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            value = json.load(f).get("workspace_root")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        path = VAULT_DIR / path
    return path.resolve()


class Workspace:
    def __init__(self, root: str | Path | None = None):
        raw = (
            root
            or os.environ.get("CORTEXIA_WORKSPACE")
            or _configured_root()
            or DEFAULT_WORKSPACE
        )
        self.root = Path(raw).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.is_project_root = self.root == VAULT_DIR.resolve()

    def _relative_posix(self, resolved: Path) -> str | None:
        try:
            return resolved.relative_to(self.root).as_posix()
        except ValueError:
            return None

    def _is_protected(self, resolved: Path) -> bool:
        """项目根模式下，判断路径是否落在受保护区域。"""
        if not self.is_project_root:
            return False
        relative = self._relative_posix(resolved)
        if relative is None:
            return False
        for prefix in PROTECTED_PREFIXES:
            if relative == prefix or relative.startswith(prefix + "/"):
                return True
        return False

    def is_readonly(self, resolved: Path) -> bool:
        """项目根模式下的只读区：可读，不可写，不可作为命令工作目录。"""
        if not self.is_project_root:
            return False
        relative = self._relative_posix(resolved)
        if relative is None:
            return False
        for prefix in READONLY_PREFIXES:
            if relative == prefix or relative.startswith(prefix.rstrip("/") + "/"):
                return True
        return False

    # ------------------------------------------------------------------
    # 路径校验
    # ------------------------------------------------------------------

    def _validate_text(self, user_path: object) -> str:
        if not isinstance(user_path, (str, os.PathLike)):
            raise WorkspaceViolation("路径必须是字符串")
        text = os.fspath(user_path).strip()
        if not text:
            raise WorkspaceViolation("路径为空")
        if len(text) > MAX_PATH_LENGTH:
            raise WorkspaceViolation("路径过长")
        if "\x00" in text:
            raise WorkspaceViolation("路径包含空字符")
        if any(ord(char) < 32 for char in text):
            raise WorkspaceViolation("路径包含控制字符")
        if text.startswith("\\\\") or text.startswith("//"):
            raise WorkspaceViolation("不允许 UNC 路径")

        # Windows 备用数据流 / 盘符之外的冒号
        if re.match(r"^[A-Za-z]:", text):
            if ":" in text[2:]:
                raise WorkspaceViolation("不允许 Windows 备用数据流路径")
        elif ":" in text:
            raise WorkspaceViolation("路径中包含非法冒号")

        return text

    def resolve(
        self,
        user_path: object,
        *,
        must_exist: bool = False,
        for_write: bool = False,
        must_be_dir: bool = False,
    ) -> Path:
        text = self._validate_text(user_path)
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate

        resolved = candidate.resolve(strict=False)

        if resolved != self.root and self.root not in resolved.parents:
            raise WorkspaceViolation(
                f"访问被拒绝：'{text}' 不在工作区 {self.root} 内"
            )

        if must_be_dir:
            if not resolved.exists():
                raise WorkspaceViolation(f"目录不存在：{text}")
            if not resolved.is_dir():
                raise WorkspaceViolation(f"不是目录：{text}")
            return resolved

        if must_exist:
            if not resolved.exists():
                raise FileNotFoundError(f"文件不存在：{text}")
            if not resolved.is_file():
                raise WorkspaceViolation(f"不是文件：{text}")

        if for_write:
            if resolved == self.root:
                raise WorkspaceViolation("不能把工作区根目录当作写入目标")
            if resolved.exists() and resolved.is_dir():
                raise WorkspaceViolation(f"目标是目录，不能写入：{text}")
            if self._is_protected(resolved):
                raise WorkspaceViolation(
                    f"受保护路径，不允许写入：{text}"
                    "（.git、.env、config.json、node_modules 等）"
                )
            if self.is_readonly(resolved):
                raise WorkspaceViolation(
                    f"只读路径，不允许写入：{text}"
                    "（权限层、工作区守卫、路径校验属于内核，改了会绕过所有限制）"
                )

        return resolved

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix() or "."
        except ValueError:
            return str(path)

    def contains(self, path: str | Path) -> bool:
        try:
            resolved = Path(path).expanduser().resolve(strict=False)
            return resolved == self.root or self.root in resolved.parents
        except Exception:
            return False
