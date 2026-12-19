#!/usr/bin/env python3
"""cortexia-localclaw/blacklist — 安全黑名单模块 (脑-手闭环安全层)

提供命令黑名单、系统路径保护、密码上下文检测。
拦截危险操作，防止 LocalClaw 执行或误触敏感命令。

用法:
    from cortexia_localclaw.blacklist import is_command_blacklisted, is_path_protected
    blocked, reason = is_command_blacklisted("rm -rf /")
    if blocked:
        print(f"已拦截: {reason}")
"""

import json
import re
from pathlib import Path
from typing import Tuple

# ---------------------------------------------------------------------------
# 命令黑名单
# ---------------------------------------------------------------------------

COMMAND_BLACKLIST = [
    # Linux / macOS 危险命令
    r"rm\s+-rf\s+/",             # 删除根目录
    r"rm\s+-rf\s+\.\.",          # 删除上级目录
    r"mkfs\.",                    # 格式化文件系统
    r"dd\s+if=",                  # 磁盘写操作
    r":\(\)\{\s*:\|:&\s*\};:",   # fork 炸弹
    r"shutdown\s+-[hrt]",         # 关机 / 重启 / 定时
    r"poweroff",                  # 关机
    r"init\s+0",                  # 切换运行级别 0（关机）

    # Windows 危险命令
    r"format\s+",                 # 格式化（Windows）
    r"del\s+/[fqs]",              # 强制删除文件（Windows）
    r"rd\s+/[sq]",                # 强制删除目录（Windows）
]

# ---------------------------------------------------------------------------
# 受保护路径
# ---------------------------------------------------------------------------

PROTECTED_PATHS = [
    r"C:\\Windows",               # Windows 系统目录
    r"/usr/",                     # Linux 用户程序目录
    r"/etc/",                     # Linux 配置文件目录
    r"/bin/",                     # Linux 基础命令目录
    r"/sbin/",                    # Linux 系统管理命令目录
]

# ---------------------------------------------------------------------------
# 密码相关关键词（用于 detect_password_context）
# ---------------------------------------------------------------------------

_PASSWORD_KEYWORDS = [
    "password",
    "passwd",
    "secret",
    "密钥",
    "密码",
    "口令",
    "passwort",
    "mot de passe",
    "contraseña",
]


# ---------------------------------------------------------------------------
# 窗口黑名单
# ---------------------------------------------------------------------------

DEFAULT_WINDOW_RULES = [
    {
        "title": r"(网银|银行|支付|支付宝|微信支付|收付款|钱包|余额宝|理财)",
        "process": "",
        "reason": "金融/支付类窗口",
        "allow_read": False,
    },
    {
        "title": r"(密码|密钥|口令|验证码|凭据|Passwords?|Password|Keychain|Vault)",
        "process": "",
        "reason": "凭据/密码类窗口",
        "allow_read": False,
    },
    {
        "title": "",
        "process": r"(1password|bitwarden|keepass|lastpass|keeper|dashlane|enpass)",
        "reason": "密码管理器",
        "allow_read": False,
    },
]

_WINDOW_RULES: list[dict] | None = None
_WINDOW_RULES_MTIME: float | None = None
_WINDOW_ENABLED: bool = True


def window_config_path() -> Path:
    from cortexia_workspace import VAULT_DIR

    return VAULT_DIR / ".cortexia" / "config" / "window_blacklist.json"


def _write_default_window_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_doc": "窗口黑名单。title / process 都是正则，留空表示不限制；"
                "allow_read=true 表示允许截图和 OCR，但仍禁止操作。"
                "改完保存即生效，无需重启。",
        "enabled": True,
        "windows": DEFAULT_WINDOW_RULES,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _load_window_rules() -> tuple[bool, list[dict]]:
    """读取窗口黑名单，按 mtime 缓存。配置坏了就退回默认规则。"""
    global _WINDOW_RULES, _WINDOW_RULES_MTIME, _WINDOW_ENABLED

    path = window_config_path()
    try:
        mtime = path.stat().st_mtime if path.exists() else None
    except OSError:
        mtime = None

    if _WINDOW_RULES is not None and mtime == _WINDOW_RULES_MTIME:
        return _WINDOW_ENABLED, _WINDOW_RULES

    enabled = True
    rules = DEFAULT_WINDOW_RULES
    if mtime is None:
        try:
            _write_default_window_config(path)
            mtime = path.stat().st_mtime
        except OSError:
            pass
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            enabled = bool(data.get("enabled", True))
            loaded = data.get("windows")
            if isinstance(loaded, list):
                rules = [r for r in loaded if isinstance(r, dict)]
        except (OSError, ValueError):
            rules = DEFAULT_WINDOW_RULES

    _WINDOW_RULES = rules
    _WINDOW_RULES_MTIME = mtime
    _WINDOW_ENABLED = enabled
    return enabled, rules


def is_window_blacklisted(
    title: str, process: str = "", for_read: bool = False
) -> Tuple[bool, str]:
    """检查窗口是否命中黑名单。

    title 和 process 都按正则匹配，两个字段都填时必须同时命中。
    for_read=True 表示只读操作（截图 / OCR），allow_read 的规则此时放行。
    """
    enabled, rules = _load_window_rules()
    if not enabled:
        return (False, "")

    title = title or ""
    process = process or ""
    for rule in rules:
        title_pat = (rule.get("title") or "").strip()
        process_pat = (rule.get("process") or "").strip()
        if not title_pat and not process_pat:
            continue
        try:
            if title_pat and not re.search(title_pat, title, re.IGNORECASE):
                continue
            if process_pat and not re.search(process_pat, process, re.IGNORECASE):
                continue
        except re.error:
            continue
        if for_read and rule.get("allow_read"):
            continue
        return (True, rule.get("reason") or "窗口在黑名单中")
    return (False, "")


# ===========================================================================
# 安全检测函数
# ===========================================================================


def is_command_blacklisted(command: str) -> Tuple[bool, str]:
    """检查命令是否匹配黑名单。

    对 command 执行所有黑名单正则匹配，如果匹配则拦截。

    Args:
        command: 要检查的命令字符串。

    Returns:
        (blocked, reason) 元组：
            blocked — True 表示命令被拦截
            reason  — 拦截原因描述，未拦截时为空字符串
    """
    if not command or not command.strip():
        return (False, "")

    for pattern in COMMAND_BLACKLIST:
        try:
            if re.search(pattern, command, re.IGNORECASE):
                reason = f"命令匹配黑名单模式: {pattern}"
                return (True, reason)
        except re.error as e:
            # 正则编译失败不应导致崩溃，记录后继续检查
            continue

    return (False, "")


def is_path_protected(path: str) -> bool:
    """检查路径是否属于受保护的系统目录。

    Args:
        path: 要检查的路径字符串。

    Returns:
        如果路径在受保护列表中返回 True，否则返回 False。
    """
    if not path or not path.strip():
        return False

    # 规范化路径分隔符
    normalized = path.replace("\\", "/").lower()

    for protected in PROTECTED_PATHS:
        # 将保护模式也规范化（去掉开头的 r"" 影响）
        protected_normalized = protected.replace("\\", "/").lower()

        # 如果路径以受保护目录开头，判断为受保护
        if normalized.startswith(protected_normalized):
            return True

        # 额外检查：C:\Windows\ 和 C:\Windows 都匹配
        if "/" + protected_normalized.lstrip("/") in normalized:
            return True

    return False


def detect_password_context(text: str) -> bool:
    """启发式检测文本是否包含密码上下文。

    检查输入文本中是否包含与密码相关的关键词。
    用于 type() 操作前检测，防止记录敏感信息。

    Args:
        text: 要检查的文本（可能是 UI 标签、输入框名称等）。

    Returns:
        如果检测到密码语境返回 True，否则返回 False。
    """
    if not text or not text.strip():
        return False

    text_lower = text.lower()

    for keyword in _PASSWORD_KEYWORDS:
        if keyword.lower() in text_lower:
            return True

    return False


# ===========================================================================
# 便捷检查（一次性批量检查）
# ===========================================================================


def check_all(command: str, path: str = "", input_text: str = "") -> dict:
    """一次执行所有安全检查，返回详细结果字典。

    Args:
        command: 要检查的命令。
        path: 要检查的文件路径（可选）。
        input_text: 要检查的输入文本（可选）。

    Returns:
        {
            "command_blocked": bool,
            "command_reason": str,
            "path_protected": bool,
            "password_context": bool,
            "safe": bool,  # 全部通过为 True
        }
    """
    cmd_blocked, cmd_reason = is_command_blacklisted(command)
    path_protected = is_path_protected(path) if path else False
    pwd_context = detect_password_context(input_text) if input_text else False

    return {
        "command_blocked": cmd_blocked,
        "command_reason": cmd_reason,
        "path_protected": path_protected,
        "password_context": pwd_context,
        "safe": not cmd_blocked and not path_protected and not pwd_context,
    }
