#!/usr/bin/env python3
"""cortexia_privacy — 出网隐私遮罩层

在真正发出 LLM HTTP 请求之前，把系统提示、用户消息和工具消息里的敏感值
替换成稳定占位符，回复文本和工具调用参数再还原。借鉴 magpie 的
masking/redact 设计，规则如下：

- 稳定占位符：同一敏感值永远映射到同一个占位符 ``{{MASK_<kind>_<8hex>}}``，
  哈希由值和种类决定，进程内记忆化，保证对话里的措辞、提示缓存和思维签名
  都保持一致，不随轮次漂移。
- 三档动作（按种类配置）：
    mask  替换成占位符（默认）
    warn  原样发出，但计入统计（用户知道它被发出去了）
    block 拒绝发送，返回错误（请求被扣留）
- 值只存内存，不落盘；统计只记种类、数量和占位符，不记值本身。
- 永不遮罩白名单（never_mask）：精确值或正则，命中则原样放行。
- 关闭时零开销：所有入口先查开关，关闭时不做任何正则匹配。

配置（.cortexia/config.json 的 "privacy" 键，全部可省）：

    {
      "enabled": false,
      "actions": {"api_key": "mask", "email": "warn", ...},
      "never_mask": ["sk-ant-keep-this", "内部账号@example.com"],
      "custom": [{"name": "订单号", "pattern": "ORD\\d{8}", "action": "mask"}]
    }

环境变量 CORTEXIA_PRIVACY=off/0/false 强制关闭。

用法：
    from cortexia_privacy import mask_text, unmask_text
    masked, stats = mask_text(text)      # 出网前
    text = unmask_text(reply)            # 收到回复后
    python cortexia-ai.py privacy status|preview|set|test
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve() / ".cortexia"
CONFIG_FILE = CONFIG_DIR / "config.json"

PLACEHOLDER_RE = re.compile(r"\{\{MASK_([a-z_]+)_([0-9a-f]{8})\}\}")


# ---------------------------------------------------------------------------
# 内置规则
# ---------------------------------------------------------------------------
# (种类, 正则, 组号或 None)。组号用于把值从匹配里单独取出来（如保留
# "Bearer " 前缀，只遮 token）。正则按顺序匹配，先长后短。

_RULES: list[tuple[str, str, int | None]] = [
    ("private_key",
     r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
     None),
    ("api_key", r"sk-ant-[A-Za-z0-9_\-]{20,}", None),
    ("api_key", r"sk-[A-Za-z0-9_\-]{20,}", None),
    ("api_key", r"AKIA[0-9A-Z]{16}", None),
    ("api_key", r"ghp_[A-Za-z0-9]{36}", None),
    ("api_key", r"glpat-[A-Za-z0-9_\-]{20,}", None),
    ("api_key", r"xox[baprs]-[A-Za-z0-9\-]{10,}", None),
    ("jwt", r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}", None),
    ("bearer", r"(?i)(bearer\s+)([A-Za-z0-9._~\-+/]{16,}=*)", 2),
    ("id_card", r"(?<![0-9Xx])([1-9]\d{16}[\dXx])(?![0-9Xx])", 1),
    ("phone", r"(?<!\d)(?:\+?86[\s\-]?)?1[3-9]\d{9}(?!\d)", None),
    ("email", r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", None),
]

# 默认动作。所有内置种类默认 mask；想放宽某个种类改配置里的 actions。
DEFAULT_ACTIONS: dict[str, str] = {
    "private_key": "mask",
    "api_key": "mask",
    "jwt": "mask",
    "bearer": "mask",
    "id_card": "mask",
    "phone": "mask",
    "email": "mask",
}

MAX_PLACEHOLDER_LEN = 40  # 流式还原时的滚动缓冲上限


def _id_card_ok(value: str) -> bool:
    """18 位身份证校验位验证，避免把普通 18 位数字串误判成身份证。"""
    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    check = "10X98765432"
    total = sum(int(value[i]) * weights[i] for i in range(17))
    return value[17].upper() == check[total % 11]


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class PrivacyEngine:
    """进程内的遮罩引擎：值 → 占位符的记忆化存储 + 规则匹配。"""

    def __init__(self, cfg: dict | None = None):
        self._lock = threading.RLock()
        # 值 → 占位符；占位符 → 值（供还原）
        self._mask_map: dict[str, str] = {}
        self._unmask_map: dict[str, str] = {}
        self._max = 5000  # 上限，超了按插入顺序淘汰最旧的
        self._stats = {"masked": 0, "warned": 0, "blocked": 0}
        pcfg = (cfg or {}).get("privacy") or {}
        if isinstance(pcfg, dict):
            self.enabled = bool(pcfg.get("enabled", False))
            if os.environ.get("CORTEXIA_PRIVACY", "").lower() in ("off", "0", "false"):
                self.enabled = False
            actions = pcfg.get("actions")
            if isinstance(actions, dict):
                self.actions = dict(DEFAULT_ACTIONS)
                self.actions.update({
                    str(k): str(v) for k, v in actions.items()
                    if str(v) in ("mask", "warn", "block")
                })
            else:
                self.actions = dict(DEFAULT_ACTIONS)
            never = pcfg.get("never_mask")
            self.never_mask: list[str] = [str(x) for x in never] if isinstance(never, list) else []
            custom = pcfg.get("custom")
            if isinstance(custom, list):
                self.custom: list[dict] = []
                for item in custom:
                    if isinstance(item, dict) and item.get("pattern"):
                        self.custom.append({
                            "name": str(item.get("name") or item["pattern"]),
                            "pattern": str(item["pattern"]),
                            "action": str(item.get("action") or "mask"),
                            "group": item.get("group"),
                        })
            else:
                self.custom = []
        else:
            self.enabled = False
            self.actions = dict(DEFAULT_ACTIONS)
            self.never_mask = []
            self.custom = []

    # -- 规则装配 -----------------------------------------------------------

    def _rule_list(self) -> list[tuple[str, str, int | None]]:
        rules = list(_RULES)
        for item in self.custom:
            try:
                re.compile(item["pattern"])
            except re.error:
                continue  # 坏规则忽略，不影响其余规则
            rules.append((item["name"], item["pattern"], item.get("group")))
        return rules

    def _never_masked(self, value: str) -> bool:
        if value in self.never_mask:
            return True
        for pattern in self.never_mask:
            try:
                if re.search(pattern, value):
                    return True
            except re.error:
                continue
        return False

    def _placeholder_for(self, kind: str, value: str) -> str:
        digest = hashlib.sha256(f"{kind}:{value}".encode("utf-8")).hexdigest()[:8]
        return f"{{{{MASK_{kind}_{digest}}}}}"

    # -- 遮罩 ---------------------------------------------------------------

    def mask_text(self, text: str) -> tuple[str, dict]:
        """遮罩一段文本。返回 (遮罩后文本, 统计)。命中 block 时返回错误串。"""
        stats = {"masked": 0, "warned": 0, "blocked": 0, "hits": []}
        if not self.enabled or not text:
            return text, stats
        out = text
        for kind, pattern, group in self._rule_list():
            try:
                regex = re.compile(pattern)
            except re.error:
                continue
            pieces: list[str] = []
            last = 0
            for match in regex.finditer(out):
                value = match.group(group) if group else match.group(0)
                if not value:
                    continue
                if self._never_masked(value):
                    continue
                if kind == "id_card" and not _id_card_ok(value):
                    continue
                action = self.actions.get(kind, "mask")
                if action == "block":
                    stats["blocked"] += 1
                    return ("ERROR: 隐私遮罩：检测到需拦截的敏感值（block），请求已扣留", stats)
                if action == "warn":
                    stats["warned"] += 1
                    stats["hits"].append({"kind": kind, "action": "warn"})
                    continue
                with self._lock:
                    placeholder = self._mask_map.get(value)
                    if placeholder is None:
                        placeholder = self._placeholder_for(kind, value)
                        self._mask_map[value] = placeholder
                        self._unmask_map[placeholder] = value
                        if len(self._mask_map) > self._max:
                            old_key, _ = self._mask_map.popitem(last=False)
                            self._unmask_map.pop(self._mask_map.get(old_key, ""), None)
                stats["masked"] += 1
                stats["hits"].append({"kind": kind, "action": "mask",
                                      "placeholder": placeholder})
                pieces.append(out[last:match.start()])
                pieces.append(placeholder)
                last = match.end()
            pieces.append(out[last:])
            out = "".join(pieces)
        return out, stats

    def mask_content(self, content):
        """遮罩 content（字符串或 OpenAI 风格 content parts），返回同形结构。"""
        if not self.enabled:
            return content
        if isinstance(content, str):
            return self.mask_text(content)[0]
        if isinstance(content, list):
            out = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    part = dict(part)
                    part["text"] = self.mask_text(str(part.get("text") or ""))[0]
                out.append(part)
            return out
        return content

    # -- 还原 ---------------------------------------------------------------

    def unmask_text(self, text: str) -> str:
        """把回复文本里的占位符还原成真实值；不认识的占位符原样保留。"""
        if not self.enabled or not text or "{{MASK_" not in text:
            return text
        with self._lock:
            known = dict(self._unmask_map)
        return PLACEHOLDER_RE.sub(
            lambda m: known.get(m.group(0), m.group(0)), text
        )

    def unmask_args(self, args):
        """还原工具调用参数（dict/list 递归，值做文本还原）。"""
        if not self.enabled:
            return args
        if isinstance(args, dict):
            return {k: self.unmask_args(v) for k, v in args.items()}
        if isinstance(args, list):
            return [self.unmask_args(v) for v in args]
        if isinstance(args, str):
            return self.unmask_text(args)
        return args

    def reset(self):
        """清空记忆与统计（测试、新会话用）。"""
        with self._lock:
            self._mask_map.clear()
            self._unmask_map.clear()
            self._stats = {"masked": 0, "warned": 0, "blocked": 0}


# ---------------------------------------------------------------------------
# 模块级单例与便捷函数
# ---------------------------------------------------------------------------

_engine: PrivacyEngine | None = None
_engine_lock = threading.Lock()
_engine_mtime: float | None = None


def _config_mtime() -> float:
    try:
        return CONFIG_FILE.stat().st_mtime
    except Exception:
        return 0.0


def load_privacy_config() -> dict:
    """读取整份 .cortexia/config.json，读不到返回空 dict。"""
    try:
        if CONFIG_FILE.exists():
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                return cfg
    except Exception:
        pass
    return {}


def load_privacy_config_full() -> dict:
    """读取整份 config.json（写回时用），读不到返回空 dict。"""
    try:
        if CONFIG_FILE.exists():
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                return cfg
    except Exception:
        pass
    return {}


def save_privacy_config(cfg: dict) -> bool:
    """把配置写回 .cortexia/config.json，写前备份到 .cortexia/backups/。"""
    try:
        backup_dir = CONFIG_DIR / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        import shutil
        import time
        stamp = time.strftime("%Y%m%d_%H%M%S")
        shutil.copy2(CONFIG_FILE, backup_dir / f"config.json.{stamp}.bak")
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as exc:
        print(f"隐私遮罩配置写入失败: {exc}")
        return False


def get_engine(cfg: dict | None = None) -> PrivacyEngine:
    """取进程级引擎。

    传 cfg 时用其 privacy 配置重建（配置变更后调用，立即生效）。不传时按
    配置文件 mtime 做缓存：改了配置（设置页、CLI 改了）下一次调用自动重建，
    不用重启进程。
    """
    global _engine, _engine_mtime
    with _engine_lock:
        if cfg is not None:
            _engine = PrivacyEngine(cfg)
            _engine_mtime = _config_mtime()
            return _engine
        mtime = _config_mtime()
        if _engine is None or mtime != _engine_mtime:
            _engine = PrivacyEngine(load_privacy_config())
            _engine_mtime = mtime
        return _engine


def mask_text(text: str, cfg: dict | None = None) -> tuple[str, dict]:
    return get_engine(cfg).mask_text(text)


def unmask_text(text: str, cfg: dict | None = None) -> str:
    return get_engine(cfg).unmask_text(text)


def mask_content(content, cfg: dict | None = None):
    return get_engine(cfg).mask_content(content)


def unmask_args(args, cfg: dict | None = None):
    return get_engine(cfg).unmask_args(args)


class StreamUnmasker:
    """流式输出的滚动还原器。

    流式 token 会把占位符拆碎，逐块 unmask 会漏。这里维护一个滚动缓冲，
    每当缓冲里出现完整的占位符就替换并吐出安全前缀，其余留在缓冲里。
    """

    def __init__(self, engine: PrivacyEngine):
        self._engine = engine
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not self._engine.enabled or not chunk:
            return chunk
        self._buf += chunk
        out: list[str] = []
        while True:
            m = PLACEHOLDER_RE.search(self._buf)
            if not m:
                # 没有完整占位符：留到够长再扫，避免把半截占位符吐出去
                keep = self._buf[-MAX_PLACEHOLDER_LEN:]
                flush = self._buf[:-len(keep)] if len(self._buf) > len(keep) else ""
                if flush:
                    out.append(flush)
                self._buf = keep
                break
            out.append(self._buf[:m.start()])
            with self._engine._lock:
                known = self._engine._unmask_map.get(m.group(0))
            out.append(known if known is not None else m.group(0))
            self._buf = self._buf[m.end():]
        return "".join(out)

    def finish(self) -> str:
        """流结束时把剩余缓冲吐出来（已还原）。"""
        rest = self._buf
        self._buf = ""
        return self._engine.unmask_text(rest) if rest else ""


def privacy_status() -> dict:
    eng = get_engine()
    return {
        "enabled": eng.enabled,
        "actions": eng.actions,
        "custom_rules": len(eng.custom),
        "never_mask": len(eng.never_mask),
        "placeholders": len(eng._mask_map),
        "stats": dict(eng._stats),
    }


def privacy_preview(text: str) -> dict:
    """预览一段文本会被怎样遮罩。不改动引擎状态（用一次性引擎）。"""
    eng = PrivacyEngine(load_privacy_config())
    masked, stats = eng.mask_text(text)
    return {
        "enabled": eng.enabled,
        "masked": masked,
        "unchanged": masked == text,
        "masked_count": stats["masked"],
        "warned_count": stats["warned"],
        "blocked": stats["blocked"],
        "hits": stats["hits"],
    }
