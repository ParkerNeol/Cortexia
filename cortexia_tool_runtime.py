#!/usr/bin/env python3
"""cortexia_tool_runtime — 工具运行时：封套、错误码、预算、进度、资源锁、账本。

规范见 docs/tool-library-spec.md（Tool Runtime Spec v2）。

这一层被 WorkspaceToolContext.execute_one 调用，负责一次工具调用的横切关注点：
  - 生命周期：run_id / deadline / active_runs / 账本
  - 结果封套：统一 _meta（status / evidence / error / undo / artifacts）
  - 错误分类：错误码表 + 是否可重试
  - 资源锁：读写互斥、BUSY 带持有者
  - 进度：节流后的 tool_progress 事件
  - 预算：ctx.budget(name).tick()，超限抛 ToolBudgetExceeded

旧工具不改一行也能用：normalize_result 在出口把旧格式补成 spec_version=1 的封套。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SPEC_VERSION = 2
LEGACY_SPEC_VERSION = 1
META_KEY = "_meta"

# 单次调用墙钟上限：同步工具 10 分钟封顶，更长的必须走 job 模式（Phase 2）。
MAX_SYNC_TIMEOUT_MS = 600_000
DEFAULT_TIMEOUT_MS = {
    "readonly": 15_000,
    "normal": 120_000,
    "high": 300_000,
}
VALID_EFFECTS = ("read", "write", "external")
VALID_COST_HINTS = ("fast", "normal", "slow", "minutes")
VALID_ISOLATION = ("thread", "process")

PROGRESS_THROTTLE_MS = 500
WATCHDOG_INTERVAL_S = 0.1

LEDGER_MAX_BYTES = 2 * 1024 * 1024
LEDGER_KEEP_LINES = 2000
LEDGER_ARGS_MAX_CHARS = 2048
LEDGER_VALUE_MAX_CHARS = 300

_SECRET_KEY_RE = re.compile(
    r"(key|token|secret|password|passwd|cookie|auth|credential)", re.IGNORECASE)

# ---------------------------------------------------------------------------
# 错误码表
# ---------------------------------------------------------------------------

# category: input | permission | control | concurrency | external | quality | internal
# retryable: True 表示原样稍后重试有意义（框架对幂等工具会自动重试 1 次）
ERROR_CODES: dict[str, dict] = {
    "INVALID_ARG": {"category": "input", "retryable": False},
    "NOT_FOUND": {"category": "input", "retryable": False},
    "EXISTS": {"category": "input", "retryable": False},
    "AMBIGUOUS": {"category": "input", "retryable": False},
    "TOO_LARGE": {"category": "input", "retryable": False},
    "BINARY": {"category": "input", "retryable": False},
    "OUT_OF_RANGE": {"category": "input", "retryable": False},
    "BAD_PATTERN": {"category": "input", "retryable": False},
    "ENCODING": {"category": "input", "retryable": False},
    "PATH_ESCAPE": {"category": "input", "retryable": False},
    "PRECONDITION_FAILED": {"category": "input", "retryable": False},
    "DENIED": {"category": "permission", "retryable": False},
    "ABORTED": {"category": "control", "retryable": False},
    "TIMEOUT": {"category": "control", "retryable": True},
    "BUDGET_EXCEEDED": {"category": "control", "retryable": False},
    "BUSY": {"category": "concurrency", "retryable": True},
    "CONFLICT": {"category": "concurrency", "retryable": False},
    "EXTERNAL_UNAVAILABLE": {"category": "external", "retryable": True},
    "EXTERNAL_ERROR": {"category": "external", "retryable": True},
    "NOT_READY": {"category": "external", "retryable": True},
    "SHELL_MISSING": {"category": "external", "retryable": False},
    "PARTIAL": {"category": "quality", "retryable": False},
    "VERIFY_FAILED": {"category": "quality", "retryable": False},
    "INTERNAL": {"category": "internal", "retryable": False},
}


def infer_error_code(message) -> str:
    """按错误文本给出保守的错误码，供声明了 v2 元数据但只返回 error 文本的旧插件使用。"""
    text = str(message or "").strip()
    if not text:
        return ""
    # 框架自身的返回格式错误保持 INTERNAL，不按业务提示语猜测
    if any(k in text for k in ("返回值", "返回格式", "返回了空结果", "返回了非 dict")):
        return ""
    low = text.lower()
    if ("timed out" in low or "timeout" in low
            or "超时" in text or ("超过" in text and "秒" in text)):
        return "TIMEOUT"
    if any(k in low for k in ("busy", "locked", "in use", "resource busy")) or any(
            k in text for k in ("被占用", "正被占用", "正在执行", "资源忙", "忙碌")):
        return "BUSY"
    if any(k in text for k in (
            "不可用", "连不上", "连接失败", "无法连接", "未启动", "未安装",
            "缺少 paho", "找不到 node", "找不到 bash", "找不到 node",
            "模组不可用", "模块不可用", "未授权", "缺少 paho-mqtt")) or any(
            k in low for k in (
                "service unavailable", "cannot connect", "failed to connect",
                "connection refused", "unreachable", "no module named",
                "not installed", "timed out connecting")):
        return "EXTERNAL_UNAVAILABLE"
    if any(k in text for k in ("黑名单", "已拦截", "危险命令", "拒绝", "禁止", "不允许")) or "denied" in low:
        return "DENIED"
    if any(k in text for k in ("已存在",)):
        return "EXISTS"
    if any(k in text for k in ("过大", "太长", "超过上限")):
        return "TOO_LARGE"
    if any(k in text for k in ("匹配到多", "匹配到多个", "不唯一")) or "ambiguous" in low:
        return "AMBIGUOUS"
    if any(k in text for k in ("未找到", "找不到", "不存在", "没有找到", "没有这个")) or any(
            k in low for k in ("not found", "no such file", "does not exist")):
        return "NOT_FOUND"
    if any(k in text for k in (
            "不能为空", "缺少", "必须", "只支持", "不支持", "不合法", "无效",
            "非法", "格式", "无法解析", "超出", "需要提供", "都要提供")) or any(
            k in low for k in ("invalid", "required", "missing", "unsupported")):
        return "INVALID_ARG"
    if any(k in low for k in ("http 5", "internal server error", "bad gateway", "service error")):
        return "EXTERNAL_ERROR"
    return ""


def error_info(code: str, retryable: bool | None = None) -> dict:
    info = ERROR_CODES.get(str(code or "").upper())
    if info is None:
        return {
            "category": "internal",
            "retryable": bool(retryable) if retryable is not None else False,
        }
    retry = info["retryable"] if retryable is None else bool(retryable)
    return {"category": info["category"], "retryable": retry}


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


def _tool_aborted_base():
    try:
        import cortexia_abort
        return cortexia_abort.Aborted
    except Exception:  # pragma: no cover - cortexia_abort 总是存在
        return Exception


class ToolAborted(_tool_aborted_base()):
    """用户 / 任务 / run 取消了操作。继承 cortexia_abort.Aborted 兼容旧 except。"""


class ToolTimeout(Exception):
    """工具到了 deadline。"""


class ToolBudgetExceeded(Exception):
    """工具声明的预算耗尽。"""

    def __init__(self, name: str = "", used: int | None = None,
                 limit: int | None = None, message: str = ""):
        self.name = name
        self.used = used
        self.limit = limit
        msg = message or (
            f"预算 {name} 耗尽（已用 {used}，上限 {limit}）"
            if name else "预算耗尽"
        )
        super().__init__(msg)


class ResourceBusy(Exception):
    """资源锁被占用或等待超时。"""

    def __init__(self, resource: str, holder_run_id: str = "",
                 holder_tool: str = "", message: str = ""):
        self.resource = resource
        self.holder_run_id = holder_run_id
        self.holder_tool = holder_tool
        msg = message or (
            f"资源 {resource} 正被占用"
            + (f"（{holder_tool or '另一个工具'} run={holder_run_id}）" if holder_run_id else "")
            + "，稍后重试"
        )
        super().__init__(msg)


# ---------------------------------------------------------------------------
# 时间 / id 工具
# ---------------------------------------------------------------------------


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_run_id() -> str:
    return "tr_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]


# ---------------------------------------------------------------------------
# 预算
# ---------------------------------------------------------------------------


class Budgets:
    def __init__(self, limits: dict | None = None):
        self.limits: dict = {}
        for k, v in (limits or {}).items():
            try:
                self.limits[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
        self.used: dict[str, int] = {}

    def use(self, name: str, n: int = 1) -> int:
        name = str(name)
        self.used[name] = self.used.get(name, 0) + int(n)
        return self.used[name]

    def limit(self, name: str) -> int | None:
        return self.limits.get(str(name))

    def snapshot(self) -> dict:
        out: dict = {"used": dict(self.used)}
        if self.limits:
            out["limit"] = dict(self.limits)
        return out


class BudgetCounter:
    """ctx.budget(name) 返回的计数器：.tick() 超限抛 ToolBudgetExceeded。"""

    def __init__(self, budgets: Budgets, name: str,
                 limit: int | None = None, run=None):
        self._budgets = budgets
        self.name = str(name)
        if limit is not None:
            try:
                budgets.limits[self.name] = int(limit)
            except (TypeError, ValueError):
                pass
        self._run = run

    @property
    def limit(self) -> int | None:
        return self._budgets.limit(self.name)

    def tick(self, n: int = 1) -> int:
        n = int(n)
        if n < 0:
            n = 0
        used = self._budgets.use(self.name, n)
        limit = self._budgets.limit(self.name)
        if limit is not None and used > limit:
            if self._run is not None and not self._run.budget_exceeded:
                self._run.budget_exceeded = self.name
            raise ToolBudgetExceeded(self.name, used=used, limit=limit)
        return used

    def used(self) -> int:
        return int(self._budgets.used.get(self.name, 0))

    def remaining(self) -> int | None:
        limit = self._budgets.limit(self.name)
        if limit is None:
            return None
        return max(0, limit - self.used())


# ---------------------------------------------------------------------------
# config.tool_runtime 读取（超时覆盖 / 全局预算）
# ---------------------------------------------------------------------------

_runtime_config_cache: dict = {"key": None, "data": {}}
_runtime_config_lock = threading.Lock()


def runtime_config(vault_dir: Path | str | None = None) -> dict:
    """读 .cortexia/config.json 的 tool_runtime 段；读不到返回 {}。"""
    try:
        if vault_dir is None:
            from cortexia_workspace import VAULT_DIR
            vault_dir = VAULT_DIR
        path = Path(vault_dir) / ".cortexia" / "config.json"
    except Exception:
        return {}
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    with _runtime_config_lock:
        if _runtime_config_cache["key"] == key:
            return dict(_runtime_config_cache["data"])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        data = raw.get("tool_runtime") if isinstance(raw, dict) else None
        data = data if isinstance(data, dict) else {}
    except Exception:
        data = {}
    with _runtime_config_lock:
        _runtime_config_cache["key"] = key
        _runtime_config_cache["data"] = dict(data)
    return dict(data)


# ---------------------------------------------------------------------------
# active run 注册表
# ---------------------------------------------------------------------------

AUTO_RETRY_DELAY_MS = 1000
AUTO_RETRY_ERROR_CODES = frozenset({"BUSY", "EXTERNAL_UNAVAILABLE", "NOT_READY"})


@dataclass
class ActiveRun:
    run_id: str
    tool: str
    session_id: str = ""
    task_id: str = ""
    risk: str = "normal"
    effect: str = "write"
    started_at: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    timeout_ms: int = 120_000
    deadline_mono: float = 0.0
    phase: str = ""
    message: str = ""
    current: int | None = None
    total: int | None = None
    progress_events: int = 0
    last_progress_mono: float = 0.0
    retries: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancel_kind: str = ""          # abort | timeout
    cancel_source: str = ""
    budget_exceeded: str = ""
    resources: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    budgets: Budgets = field(default_factory=Budgets)
    paused_at: float = 0.0
    pause_count: int = 0

    def pause_deadline(self) -> None:
        """暂停 deadline 计时（等人审批期间不算工具耗时）。"""
        if self.pause_count <= 0:
            self.paused_at = time.monotonic()
        self.pause_count += 1

    def resume_deadline(self) -> None:
        if self.pause_count <= 0:
            return
        self.pause_count -= 1
        if self.pause_count == 0 and self.paused_at:
            delta = time.monotonic() - self.paused_at
            if self.deadline_mono:
                self.deadline_mono += delta
            self.paused_at = 0.0

    def remaining_ms(self) -> int:
        if not self.deadline_mono:
            return int(self.timeout_ms)
        now = self.paused_at if self.pause_count > 0 and self.paused_at else time.monotonic()
        return max(0, int((self.deadline_mono - now) * 1000))

    def expired(self) -> bool:
        if self.pause_count > 0:
            return False
        return bool(self.deadline_mono) and time.monotonic() >= self.deadline_mono

    def mark_cancel(self, kind: str, source: str = "") -> None:
        if not self.cancel_event.is_set():
            self.cancel_kind = kind
            self.cancel_source = source or kind
            self.cancel_event.set()
        elif kind == "timeout" and self.cancel_kind == "":
            self.cancel_kind = "timeout"
            self.cancel_source = source or "deadline"

    def to_activity(self) -> dict:
        pct = None
        if self.current is not None and self.total:
            try:
                pct = round(float(self.current) / float(self.total), 3)
            except (TypeError, ValueError, ZeroDivisionError):
                pct = None
        return {
            "run_id": self.run_id,
            "tool": self.tool,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "started_at": _epoch_to_iso(self.started_at),
            "elapsed_ms": max(0, int((time.monotonic() - self.started_mono) * 1000)),
            "timeout_ms": self.timeout_ms,
            "phase": self.phase,
            "message": self.message,
            "current": self.current,
            "total": self.total,
            "pct": pct,
            "progress_events": self.progress_events,
        }


def _epoch_to_iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except (OSError, ValueError, OverflowError):
        return ""


class RunRegistry:
    """进程内 active_runs：/activity、watchdog 超时、run 级取消。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._runs: dict[str, ActiveRun] = {}
        self._watchdog: threading.Thread | None = None

    def start(self, run: ActiveRun) -> None:
        with self._lock:
            self._runs[run.run_id] = run
            if self._watchdog is None or not self._watchdog.is_alive():
                t = threading.Thread(target=self._watch, name="cortexia-run-watchdog",
                                     daemon=True)
                self._watchdog = t
                t.start()

    def finish(self, run_id: str) -> None:
        with self._lock:
            self._runs.pop(run_id, None)

    def get(self, run_id: str) -> ActiveRun | None:
        with self._lock:
            return self._runs.get(run_id)

    def active_count(self) -> int:
        with self._lock:
            return len(self._runs)

    def snapshot(self) -> list[dict]:
        with self._lock:
            runs = list(self._runs.values())
        runs.sort(key=lambda r: r.started_at)
        return [r.to_activity() for r in runs]

    def cancel(self, run_id: str, source: str = "任务取消", kind: str = "abort") -> bool:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            return False
        run.mark_cancel(kind, source)
        return True

    def cancel_task(self, task_id: str, source: str = "任务取消") -> int:
        if not task_id:
            return 0
        n = 0
        with self._lock:
            runs = [r for r in self._runs.values() if r.task_id == task_id]
        for run in runs:
            run.mark_cancel("abort", source)
            n += 1
        return n

    def _watch(self) -> None:
        while True:
            try:
                with self._lock:
                    runs = list(self._runs.values())
                    if not runs:
                        self._watchdog = None
                        return
                for run in runs:
                    if run.expired():
                        run.mark_cancel("timeout", "deadline")
            except Exception:
                pass
            time.sleep(WATCHDOG_INTERVAL_S)


# ---------------------------------------------------------------------------
# 资源锁
# ---------------------------------------------------------------------------


class LockToken:
    def __init__(self, locks: "ResourceLocks", resource: str, mode: str,
                 tid: int, restore_reader: dict | None = None):
        self._locks = locks
        self.resource = resource
        self.mode = mode
        self._tid = tid
        self._restore_reader = restore_reader
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._locks._release(self)

    def __enter__(self) -> "LockToken":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class ResourceLocks:
    """进程内读写锁表。

    - exclusive：写互斥、与所有读者互斥
    - shared：读读共享，写时互斥
    - 同一线程可重入；读锁持有者升级写锁时，仅在无其它读者时允许
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._states: dict[str, dict] = {}

    def acquire(self, resource: str, mode: str = "exclusive",
                timeout_s: float = 5.0, run_id: str = "", tool: str = "") -> LockToken:
        resource = str(resource)
        mode = "shared" if str(mode or "").lower() in ("shared", "read", "r") else "exclusive"
        tid = threading.get_ident()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            st = self._states.setdefault(resource, {"writer": None, "readers": {}})
            while True:
                writer = st["writer"]
                readers = st["readers"]
                if writer is not None and writer["thread"] == tid:
                    writer["count"] += 1
                    return LockToken(self, resource, mode, tid)
                if mode == "shared" and tid in readers:
                    readers[tid]["count"] += 1
                    return LockToken(self, resource, mode, tid)
                if mode == "exclusive" and tid in readers and writer is None and len(readers) == 1:
                    prev = readers.pop(tid)
                    st["writer"] = {"thread": tid, "run_id": run_id,
                                    "tool": tool, "count": 1}
                    return LockToken(self, resource, mode, tid, restore_reader=prev)
                can_grant = (
                    (writer is None and not readers)
                    if mode == "exclusive"
                    else (writer is None)
                )
                if can_grant:
                    if mode == "exclusive":
                        st["writer"] = {"thread": tid, "run_id": run_id,
                                        "tool": tool, "count": 1}
                    else:
                        readers[tid] = {"run_id": run_id, "tool": tool, "count": 1}
                    return LockToken(self, resource, mode, tid)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    holder = writer
                    if holder is None and readers:
                        holder = next(iter(readers.values()))
                    raise ResourceBusy(
                        resource,
                        holder_run_id=str((holder or {}).get("run_id") or ""),
                        holder_tool=str((holder or {}).get("tool") or ""),
                    )
                self._cond.wait(min(remaining, 0.25))

    def _release(self, token: LockToken) -> None:
        with self._cond:
            st = self._states.get(token.resource)
            if not st:
                return
            tid = token._tid
            if token.mode == "exclusive":
                writer = st["writer"]
                if writer is not None and writer["thread"] == tid:
                    writer["count"] -= 1
                    if writer["count"] <= 0:
                        st["writer"] = None
                        if token._restore_reader:
                            st["readers"][tid] = token._restore_reader
            else:
                entry = st["readers"].get(tid)
                if entry is not None:
                    entry["count"] -= 1
                    if entry["count"] <= 0:
                        st["readers"].pop(tid, None)
            if st["writer"] is None and not st["readers"]:
                self._states.pop(token.resource, None)
            self._cond.notify_all()

    def holder(self, resource: str) -> dict:
        with self._cond:
            st = self._states.get(str(resource))
            if not st:
                return {}
            if st["writer"] is not None:
                return dict(st["writer"])
            if st["readers"]:
                return dict(next(iter(st["readers"].values())))
            return {}

    @contextmanager
    def hold(self, resource: str, mode: str = "exclusive",
             timeout_s: float = 5.0, run_id: str = "", tool: str = ""):
        token = self.acquire(resource, mode=mode, timeout_s=timeout_s,
                             run_id=run_id, tool=tool)
        try:
            yield token
        finally:
            token.release()


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


def args_digest(args) -> str:
    try:
        text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        text = str(args)
    return "sha1:" + hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def args_keys(args) -> list[str]:
    if isinstance(args, dict):
        return sorted(str(k) for k in args.keys())
    return []


def redact_args(value, _depth: int = 0):
    """递归脱敏：敏感键值替换成 ***，长字符串截断，深嵌套/长列表裁剪。"""
    if _depth > 4:
        return "..."
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:40]:
            key = str(k)
            if _SECRET_KEY_RE.search(key):
                out[key] = "***"
            else:
                out[key] = redact_args(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [redact_args(v, _depth + 1) for v in list(value)[:20]]
        if len(value) > 20:
            items.append(f"...(共 {len(value)} 项)")
        return items
    if isinstance(value, str):
        if len(value) > LEDGER_VALUE_MAX_CHARS:
            return value[:LEDGER_VALUE_MAX_CHARS] + f"...[截断，原长 {len(value)}]"
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:LEDGER_VALUE_MAX_CHARS]


def redact_args_preview(args) -> dict:
    """账本里记录的参数：脱敏后的对象，整体序列化超长时只留摘要。"""
    redacted = redact_args(args)
    try:
        text = json.dumps(redacted, ensure_ascii=False, default=str)
    except Exception:
        text = str(redacted)
    if len(text) <= LEDGER_ARGS_MAX_CHARS:
        return redacted
    return {
        "_truncated": True,
        "_keys": args_keys(args),
        "_digest": args_digest(args),
        "_preview": text[:LEDGER_ARGS_MAX_CHARS],
    }


class RunLedger:
    """每次工具调用一行，写到 .cortexia/tool_runs.jsonl。"""

    def __init__(self, path: Path | str | None = None,
                 max_bytes: int = LEDGER_MAX_BYTES,
                 keep_lines: int = LEDGER_KEEP_LINES):
        self._explicit = Path(path) if path is not None else None
        self.max_bytes = int(max_bytes)
        self.keep_lines = int(keep_lines)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        if self._explicit is not None:
            return self._explicit
        try:
            from cortexia_workspace import VAULT_DIR
            root = Path(VAULT_DIR)
        except Exception:
            root = Path.cwd()
        return root / ".cortexia" / "tool_runs.jsonl"

    def append(self, entry: dict) -> bool:
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str)
        except Exception:
            return False
        with self._lock:
            try:
                path = self.path
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                self._rotate_locked(path)
                return True
            except Exception:
                return False

    def _rotate_locked(self, path: Path) -> None:
        try:
            if path.stat().st_size <= self.max_bytes:
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = lines[-self.keep_lines:] if self.keep_lines > 0 else []
            path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        except Exception:
            pass

    def read(self, limit: int = 20, status: str = "",
             since: str = "") -> list[dict]:
        path = self.path
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        rows: list[dict] = []
        status = str(status or "").strip().lower()
        since = str(since or "").strip()
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if status and str(row.get("status") or "").lower() != status:
                continue
            if since and str(row.get("ts") or "") < since:
                continue
            rows.append(row)
            if limit and len(rows) >= int(limit):
                break
        return rows


# ---------------------------------------------------------------------------
# 结果封套
# ---------------------------------------------------------------------------

_STATUS_TO_CODE = {
    "failed": "INTERNAL",
    "aborted": "ABORTED",
    "timeout": "TIMEOUT",
    "budget_exceeded": "BUDGET_EXCEEDED",
    "partial": "PARTIAL",
}


def make_meta(*, status: str = "success", summary: str = "",
              evidence: list | None = None, undo: dict | None = None,
              artifacts: list | None = None, warnings: list | None = None,
              next_actions: list | None = None, error: dict | None = None,
              spec_version: int = SPEC_VERSION, run_id: str = "",
              duration_ms: int | None = None, budget: dict | None = None) -> dict:
    meta: dict = {"spec_version": int(spec_version), "status": str(status)}
    if run_id:
        meta["run_id"] = run_id
    if duration_ms is not None:
        meta["duration_ms"] = int(duration_ms)
    meta["summary"] = summary or ""
    meta["error"] = error
    meta["evidence"] = list(evidence or [])
    meta["undo"] = undo
    meta["artifacts"] = list(artifacts or [])
    meta["warnings"] = list(warnings or [])
    if next_actions:
        meta["next_actions"] = list(next_actions)
    if budget:
        meta["budget"] = budget
    return meta


def _error_dict(code: str, reason: str = "", retryable: bool | None = None) -> dict:
    info = error_info(code, retryable=retryable)
    return {"category": info["category"], "retryable": info["retryable"],
            "reason": str(reason or "")[:500]}


def ok_result(data: dict | None = None, *, summary: str = "",
              evidence: list | None = None, undo: dict | None = None,
              artifacts: list | None = None, warnings: list | None = None,
              next_actions: list | None = None, **extra) -> dict:
    result = dict(data or {})
    result.update(extra)
    result["ok"] = True
    result.pop("error_code", None)
    result[META_KEY] = make_meta(
        status="success", summary=summary, evidence=evidence, undo=undo,
        artifacts=artifacts, warnings=warnings, next_actions=next_actions)
    return result


def fail_result(code: str, message: str, *, hint: str = "",
                status: str = "failed", retryable: bool | None = None,
                summary: str = "", detail: str = "",
                data: dict | None = None, evidence: list | None = None,
                undo: dict | None = None, artifacts: list | None = None,
                warnings: list | None = None,
                next_actions: list | None = None) -> dict:
    text = str(message or "").strip() or f"操作失败（{code}）"
    if hint:
        text = f"{text} {hint}"
    info = error_info(code, retryable=retryable)
    result = {"ok": False, "error": text, "error_code": str(code)}
    if data:
        result.update(data)
    result[META_KEY] = make_meta(
        status=status, summary=summary or text[:200],
        error={"category": info["category"], "retryable": info["retryable"],
               "reason": str(detail or message or "")[:500]},
        evidence=evidence, undo=undo, artifacts=artifacts, warnings=warnings,
        next_actions=next_actions)
    return result


def partial_result(message: str = "", *, code: str = "PARTIAL",
                   summary: str = "", data: dict | None = None,
                   evidence: list | None = None, undo: dict | None = None,
                   artifacts: list | None = None, warnings: list | None = None,
                   next_actions: list | None = None) -> dict:
    return fail_result(
        code, message or "只完成了一部分", status="partial", summary=summary,
        data=data, evidence=evidence, undo=undo, artifacts=artifacts,
        warnings=warnings, next_actions=next_actions)


def _default_summary(status: str, tool: str, error_text: str) -> str:
    tool = tool or "工具"
    if status == "success":
        return f"{tool} 完成"
    if status == "aborted":
        return "操作已中止"
    if status == "timeout":
        return f"{tool} 超时中止"
    if status == "budget_exceeded":
        return f"{tool} 预算耗尽"
    if status == "partial":
        return error_text[:200] if error_text else f"{tool} 只完成了一部分"
    return error_text[:200] if error_text else f"{tool} 失败"


def normalize_result(result, *, tool: str = "", risk: str = "normal",
                     spec: dict | None = None, run_id: str = "",
                     duration_ms: int = 0,
                     ctx_artifacts: list | None = None,
                     budget: dict | None = None) -> dict:
    """把任意工具返回值归一成统一封套。

    - 旧工具没有 _meta：补 spec_version=1，status 按 error / ok / aborted 推导；
      顶层业务字段原样保留，只在失败时补 error_code（已有就不动）。
    - v2 工具返回 _meta.spec_version>=2：尊重它的 status / evidence / undo，
      只补 run_id / duration_ms 等缺失字段，并强制 ok 与 status 一致。
    """
    spec = spec or {}
    if not isinstance(result, dict):
        if result is None:
            result = {"ok": False, "error": f"{tool} 返回了空结果", "error_code": "INTERNAL"}
        else:
            result = {"ok": False,
                      "error": f"{tool} 返回了非 dict 结果（{type(result).__name__}）",
                      "error_code": "INTERNAL"}
    out = result
    meta = out.get(META_KEY)
    declared_v2 = (isinstance(meta, dict) and int(meta.get("spec_version") or 0) >= 2)
    if not isinstance(meta, dict):
        meta = {}
    else:
        meta = dict(meta)
    # 声明了 v2 元数据的工具：即使它只返回旧式 error/ok 字段，出口也按 v2 封套交付
    spec_v2 = bool(spec.get("v2_declared"))
    if spec_v2 and not declared_v2:
        declared_v2 = True
    spec_version = SPEC_VERSION if declared_v2 else LEGACY_SPEC_VERSION

    error_text = out.get("error")
    if error_text is not None and not isinstance(error_text, str):
        error_text = str(error_text)
    error_text = (error_text or "").strip()
    aborted = bool(out.get("aborted"))
    code = str(out.get("error_code") or "").strip().upper()
    status = str(meta.get("status") or "").strip().lower()
    has_error = bool(error_text) or out.get("ok") is False
    if declared_v2 and not code and error_text and not aborted:
        inferred = infer_error_code(error_text)
        if inferred:
            code = inferred
            if not status:
                status = "timeout" if code == "TIMEOUT" else "failed"

    if not status:
        if aborted:
            status = "aborted"
        elif code == "TIMEOUT":
            status = "timeout"
        elif code == "ABORTED":
            status = "aborted"
        elif code == "BUDGET_EXCEEDED":
            status = "budget_exceeded"
        elif has_error:
            status = "failed"
        else:
            status = "success"

    if status == "success":
        if has_error:
            # 声明成功却带着 error / ok=False → 以失败为准
            status = "failed"
    elif status == "running":
        out["ok"] = True
    else:
        if status in ("partial", "failed"):
            if not error_text:
                error_text = f"{tool} 部分完成" if status == "partial" else f"{tool} 执行失败"
                out["error"] = error_text
        out["ok"] = False
        if status == "aborted" and not out.get("aborted"):
            out["aborted"] = True
        if not code:
            code = _STATUS_TO_CODE.get(status, "INTERNAL")
        if not out.get("error_code"):
            out["error_code"] = code
    if status == "success":
        code = code or ""

    # 旧工具里 error_code 可能是小写/自定义；只大写标准表里的
    if code and code in ERROR_CODES:
        out["error_code"] = code
    elif code and not out.get("error_code"):
        out["error_code"] = code

    existing_err = meta.get("error")
    err_reason = error_text
    if not err_reason and isinstance(existing_err, dict):
        err_reason = str(existing_err.get("reason") or "")
    if status in ("success", "running"):
        err_meta = None
    else:
        existing_err = meta.get("error")
        if isinstance(existing_err, dict) and existing_err.get("category"):
            info = error_info(code or "INTERNAL", retryable=existing_err.get("retryable"))
            err_meta = {
                "category": existing_err.get("category") or info["category"],
                "retryable": bool(existing_err.get("retryable", info["retryable"])),
                "reason": str(existing_err.get("reason") or err_reason or "")[:500],
            }
        else:
            retry = existing_err.get("retryable") if isinstance(existing_err, dict) else None
            err_meta = _error_dict(code or _STATUS_TO_CODE.get(status, "INTERNAL"),
                                   err_reason, retryable=retry)

    # 汇总 meta
    meta["spec_version"] = spec_version
    if run_id:
        meta["run_id"] = run_id
    elif not meta.get("run_id"):
        meta["run_id"] = ""
    meta["status"] = status
    if meta.get("duration_ms") is None:
        meta["duration_ms"] = int(duration_ms)
    if not meta.get("summary"):
        meta["summary"] = _default_summary(status, tool, error_text)
    meta["error"] = err_meta
    if not isinstance(meta.get("evidence"), list):
        meta["evidence"] = []
    meta.setdefault("undo", None)
    artifacts = meta.get("artifacts")
    if not isinstance(artifacts, list):
        artifacts = []
    else:
        artifacts = list(artifacts)
    for item in (ctx_artifacts or []):
        if isinstance(item, dict) and item not in artifacts:
            artifacts.append(item)
    meta["artifacts"] = artifacts
    if not isinstance(meta.get("warnings"), list):
        top_warn = out.get("warnings")
        meta["warnings"] = list(top_warn) if isinstance(top_warn, list) else []
    if budget and not meta.get("budget"):
        meta["budget"] = budget
    out[META_KEY] = meta
    return out


# ---------------------------------------------------------------------------
# 工具描述符（manifest v2）解析
# ---------------------------------------------------------------------------

# 工作区 7 个工具的描述符（没有 plugin.json）。Phase 0 先把耗时和效果标对，
# verify / undo 在 Phase 3 补。
WORKSPACE_TOOL_SPECS: dict[str, dict] = {
    "read_file": {"effect": "read", "idempotent": True, "timeout_ms": 15_000,
                  "cancelable": True, "cost_hint": "fast", "v2_declared": True},
    "list_dir": {"effect": "read", "idempotent": True, "timeout_ms": 15_000,
                 "cancelable": True, "cost_hint": "fast", "v2_declared": True},
    "glob_files": {"effect": "read", "idempotent": True, "timeout_ms": 30_000,
                   "cancelable": True, "cost_hint": "fast", "v2_declared": True},
    "grep_search": {"effect": "read", "idempotent": True, "timeout_ms": 120_000,
                    "cancelable": True, "cost_hint": "slow", "v2_declared": True},
    "write_file": {"effect": "write", "idempotent": True, "timeout_ms": 30_000,
                   "cancelable": True, "cost_hint": "fast", "v2_declared": True,
                   "verify": {"kind": "self", "require": ["readback"]},
                   "resource": "workspace:write"},
    "apply_patch": {"effect": "write", "idempotent": False, "timeout_ms": 30_000,
                    "cancelable": True, "cost_hint": "fast", "v2_declared": True,
                    "verify": {"kind": "self", "require": ["readback"]},
                    "resource": "workspace:write"},
    "execute_command": {"effect": "write", "idempotent": False, "timeout_ms": 305_000,
                        "cancelable": True, "cost_hint": "slow", "v2_declared": True,
                        "verify": {"kind": "self", "require": ["process"]},
                        "resource": "workspace:write"},
}


def effective_spec(raw: dict | None, *, tool: str = "", risk: str = "normal",
                   plugin: str = "") -> dict:
    """合并 manifest 声明与默认值，输出统一描述符。"""
    raw = dict(raw or {})
    risk = str(raw.get("risk") or risk or "normal")
    effect = str(raw.get("effect") or "").strip()
    if not effect:
        effect = "read" if risk == "readonly" else "write"
    timeout_raw = raw.get("timeout_ms")
    try:
        timeout_ms = int(timeout_raw) if timeout_raw is not None else DEFAULT_TIMEOUT_MS.get(risk, 120_000)
    except (TypeError, ValueError):
        timeout_ms = DEFAULT_TIMEOUT_MS.get(risk, 120_000)
    idempotent = raw.get("idempotent")
    if idempotent is None:
        idempotent = (effect == "read")
    cost_hint = str(raw.get("cost_hint") or "").strip()
    if cost_hint not in VALID_COST_HINTS:
        cost_hint = "normal" if timeout_ms >= 60_000 else "fast"
    return {
        "tool": tool,
        "plugin": plugin,
        "risk": risk,
        "effect": effect,
        "idempotent": bool(idempotent),
        "timeout_ms": max(1, timeout_ms),
        "cancelable": raw.get("cancelable") is not False,
        "progress": bool(raw.get("progress")),
        "long_running": bool(raw.get("long_running")),
        "resource": raw.get("resource"),
        "limits": dict(raw.get("limits") or {}) if isinstance(raw.get("limits"), dict) else {},
        "verify": raw.get("verify") if isinstance(raw.get("verify"), dict) else None,
        "undo": raw.get("undo") if isinstance(raw.get("undo"), dict) else None,
        "cost_hint": cost_hint,
        "isolation": raw.get("isolation") if raw.get("isolation") in VALID_ISOLATION else "thread",
        "v2_declared": bool(raw.get("v2_declared")),
    }


def resolve_tool_spec(tool_name: str, plugin_tool=None,
                      plugin_name: str = "") -> dict:
    """按名字解析工具描述符：插件元数据优先，工作区工具走内置表，其余按 default 推。"""
    raw: dict = {}
    risk = "normal"
    if plugin_tool is not None:
        risk = getattr(plugin_tool, "risk", "normal") or "normal"
        raw = _plugin_tool_raw_meta(plugin_tool)
    else:
        ws = WORKSPACE_TOOL_SPECS.get(tool_name)
        if ws:
            raw = dict(ws)
            risk = "readonly" if ws.get("effect") == "read" else "high"
        elif tool_name in ("skill", "tool_search", "subagent", "exit_plan_mode",
                           "vision_assist", "mqtt_publish", "mqtt_subscribe",
                           "mqtt_messages"):
            risk = "readonly" if tool_name in ("skill", "tool_search") else "normal"
    return effective_spec(raw, tool=tool_name, risk=risk, plugin=plugin_name)


def _plugin_tool_raw_meta(tool) -> dict:
    """从 PluginTool 上取显式声明的元数据（未声明的字段不出现）。"""
    keys = ("risk", "effect", "idempotent", "timeout_ms", "cancelable",
            "progress", "long_running", "resource", "limits", "verify",
            "undo", "cost_hint", "isolation")
    raw: dict = {}
    for key in keys:
        val = getattr(tool, key, None)
        if val is not None:
            raw[key] = val
    if any(getattr(tool, k, None) is not None for k in (
            "effect", "idempotent", "timeout_ms", "cancelable", "progress",
            "long_running", "resource", "limits", "verify", "undo",
            "cost_hint", "isolation")):
        raw["v2_declared"] = True
    return raw


# ---------------------------------------------------------------------------
# 静态检查（tool check）
# ---------------------------------------------------------------------------


def check_tool_runtime(plugins=None, *, strict: bool = False) -> dict:
    """校验全部工具的 manifest 与元数据一致性。返回结构化报告。"""
    from cortexia_plugins import discover_plugins, plugin_tools
    from cortexia_workspace_tools import WORKSPACE_TOOL_FUNCTIONS

    plugins = plugins if plugins is not None else discover_plugins()
    problems: list[str] = []
    warnings: list[str] = []
    v2_tools: list[str] = []
    legacy_tools: list[str] = []

    known_tools = set(WORKSPACE_TOOL_FUNCTIONS)
    pt = plugin_tools(plugins)
    known_tools |= set(pt)
    for name, (plugin, tool) in sorted(pt.items()):
        spec = resolve_tool_spec(name, tool, plugin.name)
        if spec.get("v2_declared"):
            v2_tools.append(name)
            if spec["effect"] in ("write", "external"):
                verify = spec.get("verify")
                kind = str((verify or {}).get("kind") or "").strip() if isinstance(verify, dict) else ""
                if not kind:
                    problems.append(f"{plugin.name}.{name}: effect={spec['effect']} 必须声明 verify")
                elif kind == "none":
                    reason = str((verify or {}).get("reason") or "").strip()
                    if spec["risk"] == "high" and not reason:
                        problems.append(f"{plugin.name}.{name}: high 风险 verify=none 必须写 reason")
                    else:
                        warnings.append(f"{plugin.name}.{name}: verify=none（{reason or '无原因'}）")
                elif kind == "tools":
                    tools = (verify or {}).get("tools") or []
                    if not isinstance(tools, list) or not tools:
                        problems.append(f"{plugin.name}.{name}: verify.tools 必须是非空列表")
                    else:
                        for vt in tools:
                            if vt not in known_tools:
                                problems.append(f"{plugin.name}.{name}: verify 引用了不存在的工具 {vt}")
                elif kind not in ("self", "none"):
                    problems.append(f"{plugin.name}.{name}: verify.kind 不支持 {kind!r}")
            if spec["timeout_ms"] > MAX_SYNC_TIMEOUT_MS and not spec["long_running"]:
                problems.append(
                    f"{plugin.name}.{name}: timeout_ms={spec['timeout_ms']} 超过同步上限 "
                    f"{MAX_SYNC_TIMEOUT_MS}，需要 long_running=true 或调小")
        else:
            legacy_tools.append(name)
    for name in sorted(WORKSPACE_TOOL_FUNCTIONS):
        spec = WORKSPACE_TOOL_SPECS.get(name) or {}
        if spec.get("v2_declared"):
            v2_tools.append(name)
            if spec.get("effect") in ("write", "external"):
                verify = spec.get("verify")
                kind = str((verify or {}).get("kind") or "").strip() if isinstance(verify, dict) else ""
                if not kind:
                    problems.append(f"workspace.{name}: effect={spec['effect']} 必须声明 verify")
                elif kind == "tools":
                    tools = (verify or {}).get("tools") or []
                    if not isinstance(tools, list) or not tools:
                        problems.append(f"workspace.{name}: verify.tools 必须是非空列表")
                    else:
                        for vt in tools:
                            if vt not in known_tools:
                                problems.append(f"workspace.{name}: verify 引用了不存在的工具 {vt}")
                elif kind not in ("self", "none"):
                    problems.append(f"workspace.{name}: verify.kind 不支持 {kind!r}")
        else:
            legacy_tools.append(name)

    # Phase 3 起 legacy 清零是硬要求：任何 legacy 工具都算失败，strict 额外把 warning 判失败
    ok = (not problems) and (not legacy_tools) and (not strict or not warnings)
    return {
        "ok": ok,
        "problems": problems,
        "warnings": warnings,
        "v2": len(v2_tools),
        "legacy": len(legacy_tools),
        "total": len(v2_tools) + len(legacy_tools),
        "legacy_tools": legacy_tools[:50],
        "strict": bool(strict),
    }


# ---------------------------------------------------------------------------
# 默认单例
# ---------------------------------------------------------------------------

_default_registry: RunRegistry | None = None
_default_locks: ResourceLocks | None = None
_default_ledger: RunLedger | None = None
_singleton_lock = threading.Lock()


def get_registry() -> RunRegistry:
    global _default_registry
    with _singleton_lock:
        if _default_registry is None:
            _default_registry = RunRegistry()
        return _default_registry


def get_locks() -> ResourceLocks:
    global _default_locks
    with _singleton_lock:
        if _default_locks is None:
            _default_locks = ResourceLocks()
        return _default_locks


def get_ledger() -> RunLedger:
    global _default_ledger
    with _singleton_lock:
        if _default_ledger is None:
            _default_ledger = RunLedger()
        return _default_ledger


def reset_runtime() -> None:
    """测试用：清掉默认单例。"""
    global _default_registry, _default_locks, _default_ledger
    with _singleton_lock:
        _default_registry = None
        _default_locks = None
        _default_ledger = None
