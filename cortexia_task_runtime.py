#!/usr/bin/env python3
"""Cortexia 长程任务运行时（Long-Horizon Task Runtime）

把“一个目标跨多轮、多工具、几十分钟”的任务从聊天上下文里提出来，落成可持久化、
可检查、可验收的状态对象。设计目标：

- 目标不漂移：goal / constraints / acceptance 和里程碑始终写回任务简报，每步注入。
- 工作可续跑：检查点落盘，后端重启、上下文压缩、换会话后都能 resume。
- 完成可验证：验收项由文件 / 命令 / 证据 / 人工确认检查，未过不能标记 done。
- 卡住能发现：记录最近工具、证据、失败；连续无进展触发反思 / 重规划 / 阻塞。

所有函数接受 root 参数，默认使用 cortexia_workspace.VAULT_DIR；测试和 eval 用临时目录。
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

TASK_VERSION = 1
TERMINAL_STATUSES = {"done", "cancelled", "failed"}
ACTIVE_STATUSES = {"planning", "executing", "verifying", "blocked", "replanning"}
VALID_STATUSES = ACTIVE_STATUSES | TERMINAL_STATUSES

_STORE_LOCK = threading.RLock()

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")

DEFAULT_BUDGET = {
    "max_steps": 0,
    "max_tool_calls": 0,
    "max_wall_seconds": 0,
    "max_tokens": 0,
}

DEFAULT_CONFIG = {
    "auto_create": True,
    "auto_create_min_chars": 80,
    "no_progress_warn": 3,
    "no_progress_escalate": 6,
    "max_checkpoints": 30,
    "max_recent_tools": 40,
    "max_failures": 30,
    "active_ttl_days": 14,
    "stage_reports": True,
    "max_stage_reports": 50,
}

FAILURE_PLAYBOOK = {
    "BUSY": "资源被占用：等待或换资源，不要同参数反复撞锁",
    "EXTERNAL_UNAVAILABLE": "外部服务不可用：先做不依赖它的部分，或换备用路径",
    "NOT_READY": "服务/文档未就绪：稍后重试，先推进其它里程碑",
    "TIMEOUT": "超时：缩小范围、拆步骤或换更快的方法",
    "BUDGET_EXCEEDED": "预算耗尽：停止扩范围，保存检查点并交付已完成部分",
    "DENIED": "权限/审批未通过：先说明需要什么授权，或改只读路径",
    "INVALID_ARG": "参数不合法：修参数后重试，不要原样重提",
    "VERIFY_FAILED": "验收未通过：按未过项返工，不要整体重跑",
    "PARTIAL": "部分完成：按 evidence 的未完成项补齐，不要从头再来",
    "EXTERNAL_ERROR": "外部进程报错：读原始输出定位，换等价操作",
    "INTERNAL": "未归类失败：记录后换工具或方法",
}

STATEFUL_TOOLS = {
    "write_file", "apply_patch", "patch_text", "execute_command",
    "pcb_route", "pcb_clear_routing", "sch_layout", "sch_place_components",
    "sch_add_net_labels", "sch_add_wires", "pcb_add_tracks", "pcb_add_vias",
    "pcb_export", "ch_add", "ch_checkout", "ch_inbound", "ch_export",
    "hw_command", "claw_mission", "ext_dispatch",
}

_LONG_HINTS = re.compile(
    r"(端到端|全流程|完整.{0,8}(项目|任务|方案|实现)|从零|分步骤|逐步|多步|"
    r"长期|持续|迭代|反复|改造|重构|迁移|批量|自动化|"
    r"先.{0,20}(再|然后).{0,20}(最后|再)|做完|完成.{0,8}(任务|项目|这个)|"
    r"设计.{0,8}(方案|系统)|实现.{0,8}(一个|一套|系统|工具)|"
    r"帮我把.{0,20}(做完|完成|搞定)|每一步|按计划)"
)
_HARDWARE_ACTIONS = re.compile(r"(设计|做|画|绘制|布线|布局|走线|打样|生成|导出|选型|搭|改|布)")

# 续接判定：只有明确继续任务的消息才把活动任务挂到新一轮问题上。
# 会话里同时跑多个问题时，无关的闲聊（例如「什么是野心家」）不能被任务闸门
# 拽去执行任务工作，否则回答会变成别的任务的进度汇报。
_CONTINUE_HINTS = re.compile(
    r"(继续|接着|往下|下一步|接下来|做完|做掉|收尾|搞定|完工|完成它|完成这个|"
    r"别停|进度|做到哪|做到哪儿|进展|还差|还剩|卡在哪|卡住|"
    r"恢复任务|继续任务|继续做|接着做|赶紧做|快点做|"
    r"go\s+on|continue|resume|keep\s+going|carry\s+on)", re.I)
_TASK_ID_RE = re.compile(r"task_\d{8}_\d{6}_[0-9a-z]{6,}")
_STOP_BIGRAMS = frozenset(
    "我们 你们 他们 这个 那个 一个 一些 可以 需要 应该 然后 现在 已经 就是 "
    "不是 没有 什么 怎么 因为 所以 如果 但是 而且 或者 以及 进行 完成 项目".split()
)


def _cjk_bigrams(text: str) -> set[str]:
    out: set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", str(text or "")):
        for i in range(len(run) - 1):
            pair = run[i:i + 2]
            if pair not in _STOP_BIGRAMS:
                out.add(pair)
    return out


def task_continuation(message: str, task: dict | None) -> bool:
    """这条消息是否在继续这个任务。

    明确续接词、任务 id、任务标题整段出现，或与任务标题/目标有足够的
    词汇重叠，才算续接。宁可少挂一次，也不要把无关问题并进任务。
    """
    if not task:
        return False
    text = str(message or "").strip()
    if not text:
        return False
    if _CONTINUE_HINTS.search(text):
        return True
    if str(task.get("id") or "") and str(task["id"]) in text:
        return True
    if _TASK_ID_RE.search(text):
        return True
    title = str(task.get("title") or "")
    goal = str(task.get("goal") or "")
    compact_text = re.sub(r"[\s\W_]+", "", text)
    compact_title = re.sub(r"[\s\W_]+", "", title)
    if len(compact_title) >= 3 and compact_title in compact_text:
        return True
    latin = {w.lower() for w in
             re.findall(r"[A-Za-z][A-Za-z0-9_.-]{1,}", f"{title} {goal}")
             if len(w) >= 3}
    if any(word in text.lower() for word in latin):
        return True
    shared = _cjk_bigrams(text) & (_cjk_bigrams(title) | _cjk_bigrams(goal))
    return len(shared) >= 2


class TaskError(ValueError):
    """任务层的可读错误，带稳定 code。"""

    def __init__(self, message: str, code: str = "INVALID_ARG"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 基础存取
# ---------------------------------------------------------------------------


def _default_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root).resolve()
    from cortexia_workspace import VAULT_DIR

    return Path(VAULT_DIR).resolve()


def _tasks_dir(root: str | Path | None = None) -> Path:
    return _default_root(root) / ".cortexia" / "tasks"


def _task_path(task_id: str, root: str | Path | None = None) -> Path:
    tid = str(task_id or "").strip()
    if not TASK_ID_RE.match(tid):
        raise TaskError(f"任务 id 不合法: {task_id!r}", "INVALID_ARG")
    return _tasks_dir(root) / f"{tid}.json"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _now_ts() -> float:
    return time.time()


def _new_id(prefix: str = "task") -> str:
    return f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 多进程（桌面 + 企微网关）同时写时，临时名带 pid/线程，避免互相覆盖临时文件。
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _config(root: str | Path | None = None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads((_default_root(root) / ".cortexia" / "config.json")
                         .read_text(encoding="utf-8"))
        section = raw.get("task_runtime") if isinstance(raw, dict) else None
        if isinstance(section, dict):
            cfg.update(section)
    except Exception:
        pass
    return cfg


def _normalize_loaded(task: dict) -> dict:
    """读取旧任务时补齐字段，不改变已有内容。"""
    task.setdefault("version", TASK_VERSION)
    task.setdefault("title", "")
    task.setdefault("goal", "")
    task.setdefault("constraints", [])
    task.setdefault("status", "planning")
    if task["status"] not in VALID_STATUSES:
        task["status"] = "planning"
    task.setdefault("milestones", [])
    task.setdefault("acceptance", [])
    task.setdefault("budget", {})
    for key, val in DEFAULT_BUDGET.items():
        task["budget"].setdefault(key, val)
    for key in ("checkpoints", "artifacts", "decisions", "facts", "failures",
                "blockers", "recent_tools", "reports"):
        task.setdefault(key, [])
    task.setdefault("no_progress_steps", 0)
    task.setdefault("last_progress_at", task.get("updated_at") or _now_iso())
    task.setdefault("session_id", "")
    task.setdefault("chat_task_id", "")
    task.setdefault("created_at", _now_iso())
    task.setdefault("updated_at", task.get("created_at") or _now_iso())
    task.setdefault("revision", 0)
    return task


def _load_unlocked(task_id: str, root: str | Path | None = None) -> dict | None:
    path = _task_path(task_id, root)
    task = _read_json(path)
    if task is None:
        return None
    return _normalize_loaded(task)


def get_task(task_id: str, root: str | Path | None = None) -> dict:
    with _STORE_LOCK:
        task = _load_unlocked(task_id, root)
    if task is None:
        raise TaskError(f"任务不存在: {task_id}", "NOT_FOUND")
    return task


def find_task(task_id: str, root: str | Path | None = None) -> dict | None:
    try:
        with _STORE_LOCK:
            return _load_unlocked(task_id, root)
    except TaskError:
        return None


def save_task(task: dict, root: str | Path | None = None) -> dict:
    if not isinstance(task, dict) or not task.get("id"):
        raise TaskError("任务对象缺少 id", "INVALID_ARG")
    task = _normalize_loaded(copy.deepcopy(task))
    task["updated_at"] = _now_iso()
    task["revision"] = int(task.get("revision") or 0) + 1
    path = _task_path(task["id"], root)
    with _STORE_LOCK:
        _atomic_write(path, json.dumps(task, ensure_ascii=False, indent=2) + "\n")
    return task


def list_tasks(root: str | Path | None = None, status: str = "",
               limit: int = 50, session_id: str = "") -> list[dict]:
    folder = _tasks_dir(root)
    if not folder.is_dir():
        return []
    items: list[dict] = []
    for path in folder.glob("task_*.json"):
        task = _read_json(path)
        if not task:
            continue
        task = _normalize_loaded(task)
        if status and task.get("status") != status:
            continue
        if session_id and task.get("session_id") != session_id:
            continue
        items.append(task)
    items.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)
    try:
        limit = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        limit = 50
    return items[:limit]


def active_task(session_id: str = "", root: str | Path | None = None,
                task_id: str = "") -> dict | None:
    """找会话当前活动任务；task_id 给了就优先按 id。"""
    if task_id:
        task = find_task(task_id, root)
        if task and task.get("status") not in TERMINAL_STATUSES:
            return task
    candidates = [t for t in list_tasks(root=root, limit=200)
                  if t.get("status") not in TERMINAL_STATUSES]
    ttl_days = float(_config(root).get("active_ttl_days") or 0)
    if ttl_days > 0:
        cutoff = time.time() - ttl_days * 86400
        candidates = [t for t in candidates
                      if _parse_ts(t.get("updated_at")) >= cutoff]
    if session_id:
        matched = [t for t in candidates if t.get("session_id") == session_id]
        if matched:
            return matched[0]
    return None


def task_for_turn(session_id: str = "", chat_task_id: str = "",
                  root: str | Path | None = None) -> dict | None:
    """找本轮问题自己 task_create 建的任务（精确匹配 chat_task_id）。

    模型可以在工具循环里自己建任务；这里只认本轮问题创建的那一个，
    不会顺手接管同会话里别的并发问题留下的任务。
    """
    turn_id = str(chat_task_id or "").strip()
    if not turn_id:
        return None
    try:
        items = list_tasks(root=root, limit=100, session_id=session_id)
    except Exception:
        return None
    for item in items:
        if str(item.get("chat_task_id") or "") == turn_id:
            return item
    return None


def task_engaged(task: dict | None) -> bool:
    """任务是否已进入可执行流程（决定聊天轮次要不要注入简报/跑闸门）。

    终态任务（done/cancelled/failed）一律不参与，哪怕它由并发的另一轮完成；
    自动建但还没拆计划的任务也不算，避免普通长问题被当成任务。
    """
    if not task:
        return False
    if (task.get("status") or "") in TERMINAL_STATUSES:
        return False
    if (task.get("auto_created") and task.get("status") == "planning"
            and not task.get("milestones")
            and not task.get("acceptance")
            and not task.get("checkpoints")):
        return False
    return True


def _parse_ts(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _normalize_acceptance(items, prefix: str = "a",
                          existing: list[dict] | None = None) -> list[dict]:
    old_by_id = {str(x.get("id")): x for x in (existing or []) if isinstance(x, dict)}
    out: list[dict] = []
    for index, raw in enumerate(_as_list(items), 1):
        if isinstance(raw, str):
            raw = {"text": raw, "type": "manual"}
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        aid = str(item.get("id") or f"{prefix}{index}").strip()
        if not aid:
            aid = f"{prefix}{index}"
        text = str(item.get("text") or item.get("description") or "").strip()
        ctype = str(item.get("type") or "").strip().lower()
        if not ctype:
            if item.get("command"):
                ctype = "command"
            elif item.get("pattern") or item.get("contains") is not None:
                ctype = "file_contains"
            elif item.get("path"):
                ctype = "file_exists"
            else:
                ctype = "manual"
        if ctype not in ("file_exists", "file_nonempty", "file_contains",
                         "command", "manual", "json_field"):
            ctype = "manual"
        if not text:
            text = str(item.get("path") or item.get("command") or ctype)
        old = old_by_id.get(aid) or {}
        out.append({
            "id": aid,
            "text": text[:300],
            "type": ctype,
            "required": bool(item.get("required", True)),
            "path": str(item.get("path") or "").strip(),
            "pattern": str(item.get("pattern") or item.get("contains") or ""),
            "regex": bool(item.get("regex", False)),
            "command": str(item.get("command") or "").strip(),
            "cwd": str(item.get("cwd") or "").strip(),
            "expect_exit": int(item.get("expect_exit", 0) or 0),
            "timeout_seconds": max(1, min(int(item.get("timeout_seconds", 60) or 60), 600)),
            "json_path": str(item.get("json_path") or "").strip(),
            "passed": bool(old.get("passed", item.get("passed", False))),
            "last_checked": old.get("last_checked") or item.get("last_checked") or "",
            "detail": old.get("detail") or item.get("detail") or "",
            "last_evidence": old.get("last_evidence") or item.get("last_evidence") or {},
        })
    return out


def _normalize_milestones(items, existing: list[dict] | None = None) -> list[dict]:
    old_by_id = {str(x.get("id")): x for x in (existing or []) if isinstance(x, dict)}
    out: list[dict] = []
    for index, raw in enumerate(_as_list(items), 1):
        if isinstance(raw, str):
            raw = {"title": raw}
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        mid = str(item.get("id") or f"m{index}").strip() or f"m{index}"
        old = old_by_id.get(mid) or {}
        status = str(item.get("status") or old.get("status") or "pending").strip()
        if status not in ("pending", "active", "done", "blocked"):
            status = "pending"
        out.append({
            "id": mid,
            "title": str(item.get("title") or item.get("text") or mid)[:300],
            "status": status,
            "depends_on": [str(x) for x in _as_list(item.get("depends_on")) if str(x).strip()],
            "acceptance": _normalize_acceptance(
                item.get("acceptance"), prefix=f"{mid}_a",
                existing=old.get("acceptance") if isinstance(old.get("acceptance"), list) else []),
            "evidence": list(item.get("evidence") or old.get("evidence") or []),
            "note": str(item.get("note") or old.get("note") or ""),
            "started_at": old.get("started_at") or item.get("started_at") or "",
            "finished_at": old.get("finished_at") or item.get("finished_at") or "",
        })
    return out


def _normalize_budget(value) -> dict:
    budget = dict(DEFAULT_BUDGET)
    if isinstance(value, dict):
        for key in DEFAULT_BUDGET:
            try:
                budget[key] = max(0, int(value.get(key) or 0))
            except (TypeError, ValueError):
                budget[key] = 0
    return budget


# ---------------------------------------------------------------------------
# 创建 / 计划 / 更新
# ---------------------------------------------------------------------------


def create_task(goal: str, title: str = "", constraints=None, acceptance=None,
                milestones=None, budget=None, session_id: str = "",
                chat_task_id: str = "", root: str | Path | None = None,
                status: str = "planning", task_id: str = "",
                auto_created: bool = False) -> dict:
    goal = str(goal or "").strip()
    if not goal:
        raise TaskError("goal 不能为空", "INVALID_ARG")
    tid = str(task_id or "").strip() or _new_id("task")
    if not TASK_ID_RE.match(tid):
        raise TaskError(f"任务 id 不合法: {tid}", "INVALID_ARG")
    if find_task(tid, root):
        raise TaskError(f"任务已存在: {tid}", "EXISTS")
    now = _now_iso()
    task = {
        "version": TASK_VERSION,
        "id": tid,
        "title": str(title or goal.splitlines()[0])[:120],
        "goal": goal[:4000],
        "constraints": [str(x).strip() for x in _as_list(constraints) if str(x).strip()][:30],
        "status": status if status in VALID_STATUSES else "planning",
        "milestones": _normalize_milestones(milestones),
        "acceptance": _normalize_acceptance(acceptance),
        "budget": _normalize_budget(budget),
        "checkpoints": [],
        "artifacts": [],
        "decisions": [],
        "facts": [],
        "failures": [],
        "blockers": [],
        "recent_tools": [],
        "no_progress_steps": 0,
        "last_progress_at": now,
        "session_id": str(session_id or ""),
        "chat_task_id": str(chat_task_id or ""),
        "auto_created": bool(auto_created),
        "created_at": now,
        "updated_at": now,
        "revision": 0,
    }
    if task["milestones"]:
        task["status"] = "executing" if task["status"] == "planning" else task["status"]
    return save_task(task, root)


def plan_task(task_id: str, milestones=None, acceptance=None, constraints=None,
              goal: str = "", title: str = "", budget=None,
              root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    if task.get("status") in TERMINAL_STATUSES:
        raise TaskError(f"任务已结束（{task['status']}），不能再改计划", "PRECONDITION_FAILED")
    if goal.strip():
        task["goal"] = goal.strip()[:4000]
    if title.strip():
        task["title"] = title.strip()[:120]
    if constraints is not None:
        task["constraints"] = [str(x).strip() for x in _as_list(constraints)
                               if str(x).strip()][:30]
    if milestones is not None:
        task["milestones"] = _normalize_milestones(
            milestones, existing=task.get("milestones") or [])
    if acceptance is not None:
        task["acceptance"] = _normalize_acceptance(
            acceptance, existing=task.get("acceptance") or [])
    if budget is not None:
        task["budget"].update(_normalize_budget(budget))
    if task["status"] in ("planning", "blocked", "replanning"):
        task["status"] = "executing"
    task["decisions"].append({"text": "更新任务计划", "at": _now_iso()})
    task["decisions"] = task["decisions"][-30:]
    return save_task(task, root)


def update_milestone(task_id: str, milestone_id: str, status: str,
                     note: str = "", evidence=None,
                     root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    mid = str(milestone_id or "").strip()
    milestone = next((m for m in task.get("milestones") or []
                      if str(m.get("id")) == mid), None)
    if milestone is None:
        raise TaskError(f"里程碑不存在: {mid}", "NOT_FOUND")
    status = str(status or "").strip()
    if status not in ("pending", "active", "done", "blocked"):
        raise TaskError("里程碑状态必须是 pending/active/done/blocked", "INVALID_ARG")
    prev_status = str(milestone.get("status") or "")
    milestone["status"] = status
    milestone["note"] = str(note or milestone.get("note") or "")[:1000]
    if evidence:
        milestone.setdefault("evidence", []).extend(_as_list(evidence))
    if status == "active" and not milestone.get("started_at"):
        milestone["started_at"] = _now_iso()
    if status == "done":
        milestone["finished_at"] = milestone.get("finished_at") or _now_iso()
        task["last_progress_at"] = _now_iso()
        task["no_progress_steps"] = 0
        # 阶段成果：从非 done 变成 done 时排一条中间汇报（不中断任务）
        if prev_status != "done":
            _queue_stage_report(task, milestone, source="milestone", root=root)
    return save_task(task, root)


def _new_report_id() -> str:
    return "rep_" + secrets.token_hex(4)


def _queue_stage_report(task: dict, milestone: dict | None, source: str = "milestone",
                        text: str = "", root: str | Path | None = None) -> dict | None:
    """往任务里排一条待投递的阶段汇报。不直接推送，由工具循环/API 层负责发出去。"""
    cfg = _config(root)
    if not cfg.get("stage_reports", True):
        return None
    mid = str((milestone or {}).get("id") or "")
    reports = task.setdefault("reports", [])
    if source == "milestone":
        if not mid:
            return None
        # 同一里程碑只报一次（pending 或已投递都跳过）
        if any(r.get("milestone_id") == mid and r.get("source") == "milestone"
               for r in reports):
            return None
    else:
        text = str(text or "").strip()
        if not text:
            return None
        if any(r.get("source") == "model" and r.get("text") == text
               and r.get("status") == "pending" for r in reports):
            return None
    milestones = task.get("milestones") or []
    done = sum(1 for m in milestones if m.get("status") == "done")
    note = str((milestone or {}).get("note") or "")
    if not note and milestone:
        ev = milestone.get("evidence") or []
        if ev:
            last = ev[-1]
            note = str(last.get("summary") or last.get("path") or last) if isinstance(last, dict) else str(last)
    report = {
        "id": _new_report_id(),
        "task_id": task["id"],
        "source": source,
        "milestone_id": mid,
        "title": str((milestone or {}).get("title") or task.get("title") or ""),
        "text": str(text or "")[:1200],
        "note": note[:500],
        "done": done,
        "total": len(milestones),
        "status": "pending",
        "created_at": _now_iso(),
    }
    reports.append(report)
    reports[:] = reports[-int(cfg.get("max_stage_reports") or 50):]
    return report


def add_report(task_id: str, text: str, title: str = "",
               root: str | Path | None = None) -> dict:
    """模型主动补报一条阶段成果（不依赖里程碑）。"""
    task = get_task(task_id, root)
    text = str(text or "").strip()
    if not text:
        raise TaskError("汇报内容不能为空", "INVALID_ARG")
    fake = {"id": "", "title": title or task.get("title") or "", "note": ""}
    _queue_stage_report(task, fake, source="model", text=text, root=root)
    return save_task(task, root)


def pending_reports(task: dict) -> list[dict]:
    return [r for r in (task.get("reports") or []) if r.get("status") == "pending"]


def mark_reports_sent(task_id: str, report_ids, channel: str = "",
                      root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    idset = {str(x) for x in _as_list(report_ids)}
    now = _now_iso()
    for r in task.get("reports") or []:
        if str(r.get("id")) in idset and r.get("status") == "pending":
            r["status"] = "delivered"
            r["delivered_at"] = now
            if channel:
                r["channel"] = channel
    return save_task(task, root)


def set_status(task_id: str, status: str, reason: str = "",
               root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    status = str(status or "").strip()
    if status not in VALID_STATUSES:
        raise TaskError(f"未知任务状态: {status}", "INVALID_ARG")
    task["status"] = status
    if status in ("done", "cancelled", "failed"):
        task["finished_at"] = task.get("finished_at") or _now_iso()
    if reason:
        task["decisions"].append({"text": f"{status}: {reason}"[:500], "at": _now_iso()})
        task["decisions"] = task["decisions"][-30:]
    return save_task(task, root)


def block_task(task_id: str, reason: str, needs: str = "",
               root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    if not str(reason or "").strip():
        raise TaskError("block 需要 reason", "INVALID_ARG")
    task["status"] = "blocked"
    task["blockers"].append({"reason": str(reason)[:1000],
                             "needs": str(needs or "")[:500], "at": _now_iso()})
    task["blockers"] = task["blockers"][-20:]
    return save_task(task, root)


def cancel_task(task_id: str, reason: str = "",
                root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    task["status"] = "cancelled"
    task["finished_at"] = task.get("finished_at") or _now_iso()
    if reason:
        task["decisions"].append({"text": f"取消: {reason}"[:500], "at": _now_iso()})
        task["decisions"] = task["decisions"][-30:]
    return save_task(task, root)


def checkpoint_task(task_id: str, summary: str = "", next_actions=None,
                    status: str = "", artifacts=None, decisions=None,
                    milestone_id: str = "", milestone_status: str = "",
                    root: str | Path | None = None) -> dict:
    if milestone_id:
        # 里程碑更新会单独读盘保存，必须先做，否则会把下面刚写的 cp/产物/决策冲掉。
        update_milestone(task_id, milestone_id, milestone_status or "done",
                         note=summary, root=root)
    task = get_task(task_id, root)
    now = _now_iso()
    cp = {
        "id": _new_id("cp"),
        "at": now,
        "status": status or task.get("status") or "",
        "summary": str(summary or "")[:2000],
        "next_actions": [str(x).strip() for x in _as_list(next_actions)
                         if str(x).strip()][:20],
        "artifacts": list(task.get("artifacts") or [])[-20:],
    }
    task["checkpoints"].append(cp)
    max_cp = int(_config(root).get("max_checkpoints") or 30)
    task["checkpoints"] = task["checkpoints"][-max(1, max_cp):]
    if artifacts:
        for item in _as_list(artifacts):
            if isinstance(item, str):
                item = {"path": item}
            if isinstance(item, dict):
                entry = {"path": str(item.get("path") or "")[:500],
                         "kind": str(item.get("kind") or "file")[:40],
                         "note": str(item.get("note") or "")[:300],
                         "at": now}
                if entry["path"]:
                    task["artifacts"].append(entry)
        task["artifacts"] = task["artifacts"][-100:]
        cp["artifacts"] = list(task["artifacts"])[-20:]
    if decisions:
        for item in _as_list(decisions):
            if isinstance(item, dict):
                text = str(item.get("text") or "")
            else:
                text = str(item or "")
            if text:
                task["decisions"].append({"text": text[:500], "at": now})
        task["decisions"] = task["decisions"][-50:]
    if status and status in VALID_STATUSES:
        task["status"] = status
        if status in TERMINAL_STATUSES:
            task["finished_at"] = task.get("finished_at") or now
    elif task.get("status") == "planning":
        task["status"] = "executing"
    task["last_progress_at"] = now
    task["no_progress_steps"] = 0
    return save_task(task, root)


# ---------------------------------------------------------------------------
# 验收
# ---------------------------------------------------------------------------


def _resolve_check_path(root: Path, value: str) -> Path:
    raw = str(value or "").strip()
    if not raw:
        raise TaskError("验收缺少 path", "INVALID_ARG")
    p = Path(raw)
    target = (root / p) if not p.is_absolute() else p
    target = target.resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise TaskError(f"验收路径越界: {raw}", "PATH_ESCAPE") from exc
    return target


def _check_one(root: Path, item: dict, run_commands: bool) -> dict:
    ctype = item.get("type")
    result = {"id": item.get("id"), "type": ctype, "text": item.get("text"),
              "passed": False, "detail": "", "evidence": {}}
    try:
        if ctype == "file_exists":
            path = _resolve_check_path(root, item.get("path"))
            result["passed"] = path.is_file()
            result["detail"] = f"{path} {'存在' if result['passed'] else '不存在'}"
            result["evidence"] = {"path": str(path), "exists": result["passed"]}
        elif ctype == "file_nonempty":
            path = _resolve_check_path(root, item.get("path"))
            size = path.stat().st_size if path.is_file() else 0
            result["passed"] = size > 0
            result["detail"] = f"{path} 大小 {size} 字节"
            result["evidence"] = {"path": str(path), "bytes": size}
        elif ctype == "file_contains":
            path = _resolve_check_path(root, item.get("path"))
            pattern = str(item.get("pattern") or "")
            if not path.is_file():
                result["detail"] = f"文件不存在: {path}"
            elif not pattern:
                result["detail"] = "缺少 pattern"
            else:
                text = path.read_text(encoding="utf-8", errors="replace")[:4_000_000]
                if item.get("regex"):
                    result["passed"] = re.search(pattern, text) is not None
                else:
                    result["passed"] = pattern in text
                result["detail"] = f"{path} {'命中' if result['passed'] else '未命中'} {pattern!r}"
                result["evidence"] = {"path": str(path), "pattern": pattern,
                                      "regex": bool(item.get("regex"))}
        elif ctype == "json_field":
            path = _resolve_check_path(root, item.get("path"))
            data = json.loads(path.read_text(encoding="utf-8"))
            for part in str(item.get("json_path") or "").split("."):
                if not part:
                    continue
                data = data[int(part)] if isinstance(data, list) else data.get(part)
            expected = item.get("pattern")
            result["passed"] = data is not None and (not expected or str(data) == str(expected))
            result["detail"] = f"{path} 字段值={data!r}"
            result["evidence"] = {"path": str(path), "value": data}
        elif ctype == "command":
            command = str(item.get("command") or "")
            if not command:
                result["detail"] = "缺少 command"
            elif not run_commands:
                result["detail"] = "未执行命令（只检查已存证据）"
            else:
                cwd = root
                if item.get("cwd"):
                    cwd = _resolve_check_path(root, item.get("cwd"))
                try:
                    proc = subprocess.run(
                        command, shell=True, cwd=str(cwd),
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=item.get("timeout_seconds") or 60)
                    expect = int(item.get("expect_exit", 0) or 0)
                    result["passed"] = proc.returncode == expect
                    result["detail"] = f"exit={proc.returncode} expect={expect}"
                    result["evidence"] = {
                        "command": command, "exit_code": proc.returncode,
                        "stdout": (proc.stdout or "")[-2000:],
                        "stderr": (proc.stderr or "")[-2000:],
                    }
                except subprocess.TimeoutExpired:
                    result["detail"] = f"命令超时（{item.get('timeout_seconds')}s）"
                    result["evidence"] = {"command": command, "timeout": True}
        else:  # manual
            result["passed"] = bool(item.get("passed"))
            result["detail"] = ("人工/证据已确认" if result["passed"]
                                else "待人工确认或 task_evidence 标记通过")
    except TaskError as exc:
        result["detail"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        result["detail"] = f"检查失败: {type(exc).__name__}: {exc}"
    return result


def verify_task(task_id: str, run_commands: bool = True,
                root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    base = _default_root(root)
    results: list[dict] = []

    def _apply(owner: dict, item: dict, owner_id: str) -> None:
        res = _check_one(base, item, run_commands)
        item["passed"] = bool(res["passed"])
        item["last_checked"] = _now_iso()
        item["detail"] = res["detail"]
        item["last_evidence"] = res["evidence"]
        results.append({**res, "owner": owner_id, "required": bool(item.get("required", True))})

    for item in task.get("acceptance") or []:
        _apply(task, item, "task")
    for milestone in task.get("milestones") or []:
        for item in milestone.get("acceptance") or []:
            _apply(milestone, item, milestone.get("id") or "")

    task["last_verify_at"] = _now_iso()
    has_plan = bool(task.get("milestones") or task.get("acceptance"))
    if task.get("status") not in TERMINAL_STATUSES and has_plan:
        task["status"] = "verifying" if task.get("status") != "blocked" else task["status"]
    save_task(task, root)
    report = completion_report(task, root=root, run_commands=False)
    required = [r for r in results if r.get("required")]
    report.update({
        "results": results,
        "passed": sum(1 for r in required if r.get("passed")),
        "total": len(required),
        "ok": report.get("ready", False),
    })
    return report


def _walk_acceptance(task: dict):
    for item in task.get("acceptance") or []:
        yield task, item, "task"
    for milestone in task.get("milestones") or []:
        for item in milestone.get("acceptance") or []:
            yield milestone, item, milestone.get("id") or ""


def completion_report(task: dict | str, root: str | Path | None = None,
                      run_commands: bool = False) -> dict:
    if isinstance(task, str):
        task = get_task(task, root)
    task = _normalize_loaded(copy.deepcopy(task))
    status = task.get("status") or "planning"
    remaining: list[str] = []
    if status in ("cancelled", "failed"):
        return {"task_id": task.get("id"), "status": status, "ready": False,
                "should_continue": False, "remaining": [f"任务状态 {status}"],
                "summary": f"任务已 {status}"}
    if status == "done":
        return {"task_id": task.get("id"), "status": status, "ready": True,
                "should_continue": False, "remaining": [],
                "summary": "任务已完成"}
    for milestone in task.get("milestones") or []:
        if milestone.get("status") != "done":
            remaining.append(f"里程碑 {milestone.get('id')} "
                             f"{milestone.get('title')} 未完成")
    for _owner, item, owner_id in _walk_acceptance(task):
        if item.get("required", True) and not item.get("passed"):
            prefix = "验收" if owner_id == "task" else f"验收 {owner_id}"
            remaining.append(f"{prefix}未过: {item.get('text')}")
    if not task.get("milestones") and not any(
            True for _o, _i, _x in _walk_acceptance(task)):
        # 只有目标、还没有计划：不要把“没计划”当成完成，也不要逼模型空转。
        return {"task_id": task.get("id"), "status": status, "ready": False,
                "should_continue": False, "remaining": ["尚未拆解里程碑和验收标准"],
                "summary": "任务尚未拆解，先 task_plan"}
    ready = not remaining
    return {
        "task_id": task.get("id"),
        "status": status,
        "ready": ready,
        "should_continue": (not ready) and status not in ("blocked",),
        "remaining": remaining[:20],
        "remaining_count": len(remaining),
        "summary": ("全部验收通过" if ready
                    else f"还有 {len(remaining)} 项未完成"),
    }


def complete_task(task_id: str, run_commands: bool = True,
                  root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    if task.get("status") in ("cancelled", "failed"):
        raise TaskError(f"任务已 {task['status']}，不能完成", "PRECONDITION_FAILED")
    report = verify_task(task_id, run_commands=run_commands, root=root)
    task = get_task(task_id, root)
    if report.get("ready"):
        task["status"] = "done"
        task["finished_at"] = _now_iso()
        task["decisions"].append({"text": "验收通过，任务完成", "at": _now_iso()})
        task["decisions"] = task["decisions"][-50:]
        task = save_task(task, root)
        return {"ok": True, "completed": True, "task": public_task(task),
                "report": report}
    if (task.get("status") not in ("blocked", "cancelled")
            and (task.get("milestones") or task.get("acceptance"))):
        task["status"] = "verifying"
        task = save_task(task, root)
    return {
        "ok": False,
        "completed": False,
        "error": f"任务验收未通过：还有 {len(report.get('remaining') or [])} 项未完成",
        "error_code": "VERIFY_FAILED",
        "task": public_task(task),
        "report": report,
        "remaining": report.get("remaining") or [],
    }


# ---------------------------------------------------------------------------
# 黑板 / 观察 / 自适应
# ---------------------------------------------------------------------------


def add_note(task_id: str, kind: str, text: str, root: str | Path | None = None) -> dict:
    task = get_task(task_id, root)
    kind = str(kind or "fact").strip().lower()
    text = str(text or "").strip()
    if not text:
        raise TaskError("text 不能为空", "INVALID_ARG")
    now = _now_iso()
    if kind in ("decision", "decisions"):
        task["decisions"].append({"text": text[:1000], "at": now})
        task["decisions"] = task["decisions"][-50:]
    elif kind in ("fact", "facts"):
        task["facts"].append({"text": text[:1000], "at": now})
        task["facts"] = task["facts"][-80:]
    elif kind in ("failure", "failures"):
        task["failures"].append({"tool": "", "error_code": "", "summary": text[:1000],
                                 "strategy": "", "at": now})
        task["failures"] = task["failures"][-30:]
    elif kind in ("blocker", "blockers"):
        task["blockers"].append({"reason": text[:1000], "needs": "", "at": now})
        task["blockers"] = task["blockers"][-20:]
    elif kind in ("artifact", "artifacts"):
        task["artifacts"].append({"path": text[:500], "kind": "file", "note": "", "at": now})
        task["artifacts"] = task["artifacts"][-100:]
    else:
        raise TaskError("kind 必须是 fact/decision/failure/blocker/artifact", "INVALID_ARG")
    return save_task(task, root)


def _result_status(result: dict) -> str:
    if not isinstance(result, dict):
        return "failed"
    meta = result.get("_meta") or {}
    return str(meta.get("status") or ("success" if result.get("ok") else "failed"))


def _result_evidence_ok(result: dict) -> bool | None:
    meta = result.get("_meta") or {}
    evidence = meta.get("evidence")
    if isinstance(evidence, list) and evidence:
        return all(bool(e.get("ok")) for e in evidence if isinstance(e, dict))
    return None


def _result_artifact_count(result: dict) -> int:
    meta = result.get("_meta") or {}
    return len(meta.get("artifacts") or []) if isinstance(meta, dict) else 0


def _same_failure_streak(task: dict, tool: str, code: str) -> int:
    count = 0
    for item in reversed(task.get("failures") or []):
        if item.get("tool") == tool and item.get("error_code") == code:
            count += 1
        else:
            break
    return count


def observe_tool_result(task_id: str, tool: str, result: dict,
                        root: str | Path | None = None) -> dict:
    """工具返回后由框架调用：记录进展/失败，达到阈值时返回反思或换策略提示。"""
    task = find_task(task_id, root)
    if not task:
        return {}
    if task.get("status") in TERMINAL_STATUSES:
        return {}
    tool = str(tool or "")
    status = _result_status(result)
    evidence_ok = _result_evidence_ok(result)
    artifacts = _result_artifact_count(result)
    meaningful = (status in ("success", "partial")
                  and (evidence_ok is True or artifacts > 0
                       or tool in STATEFUL_TOOLS or tool.startswith("task_")))
    now = _now_iso()
    recent = {
        "tool": tool, "status": status,
        "progress": bool(meaningful), "at": now,
    }
    task["recent_tools"].append(recent)
    task["recent_tools"] = task["recent_tools"][-int(_config(root).get("max_recent_tools") or 40):]
    if meaningful:
        task["last_progress_at"] = now
        task["no_progress_steps"] = 0
    else:
        task["no_progress_steps"] = int(task.get("no_progress_steps") or 0) + 1

    message = ""
    strategy = ""
    failed = status in ("failed", "timeout", "budget_exceeded", "aborted")
    if failed:
        code = str((result or {}).get("error_code") or "")
        strategy = FAILURE_PLAYBOOK.get(code, FAILURE_PLAYBOOK["INTERNAL"])
        task["failures"].append({
            "tool": tool, "error_code": code,
            "summary": str((result or {}).get("error") or "")[:1000],
            "strategy": strategy, "at": now,
        })
        task["failures"] = task["failures"][-int(_config(root).get("max_failures") or 30):]
        streak = _same_failure_streak(task, tool, code)
        if streak == 1:
            message = f"{tool} 失败（{code or '未分类'}）：{strategy}。"
        elif streak >= 2:
            message = (f"{tool} 已连续 {streak} 次同类失败（{code or '未分类'}）："
                       f"{strategy}。不要继续原样重试，必要时 task_block 或换路线。")

    warn_at = int(_config(root).get("no_progress_warn") or 3)
    esc_at = int(_config(root).get("no_progress_escalate") or 6)
    no_prog = int(task.get("no_progress_steps") or 0)
    if no_prog == warn_at:
        message = (message + " " if message else "") + (
            f"已连续 {no_prog} 次没有新增证据或产物，先停下来反思："
            "当前目标是什么、做到哪一步、是否偏离约束、下一步为什么这么选。"
        )
    elif no_prog >= esc_at:
        message = (message + " " if message else "") + (
            f"已连续 {no_prog} 次没有实质进展，必须重规划或说明阻塞；"
            "不要继续做同样的探索。"
        )
    try:
        save_task(task, root)
    except Exception:
        pass
    directive = {
        "progress": meaningful,
        "no_progress_steps": no_progress_steps(task),
        "message": message,
        "strategy": strategy,
        "should_replan": no_prog >= esc_at,
        "should_block": no_prog >= esc_at * 2,
    }
    stage_reports = pending_reports(task)
    if stage_reports:
        directive["reports"] = stage_reports
    return directive


def no_progress_steps(task: dict) -> int:
    return int(task.get("no_progress_steps") or 0)


def budget_for_loop(task: dict) -> dict:
    budget = task.get("budget") if isinstance(task.get("budget"), dict) else {}
    return {
        "max_steps": int(budget.get("max_steps") or 0),
        "max_tool_calls": int(budget.get("max_tool_calls") or 0),
        "max_wall_seconds": int(budget.get("max_wall_seconds") or 0),
        "max_tokens": int(budget.get("max_tokens") or 0),
    }


def mark_budget_used(task_id: str, steps: int = 0, tool_calls: int = 0,
                     root: str | Path | None = None) -> dict:
    task = find_task(task_id, root)
    if not task:
        return {}
    task["budget"]["used_steps"] = int(task["budget"].get("used_steps") or 0) + steps
    task["budget"]["used_tool_calls"] = int(task["budget"].get("used_tool_calls") or 0) + tool_calls
    return save_task(task, root)


# ---------------------------------------------------------------------------
# 渲染任务简报（每步注入 system prompt）
# ---------------------------------------------------------------------------


def render_brief(task: dict | None) -> str:
    if not task:
        return ""
    task = _normalize_loaded(copy.deepcopy(task))
    lines = [
        "[长程任务简报]",
        f"任务: {task.get('id')} | {task.get('title') or ''}",
        f"状态: {task.get('status')} | 无进展步数: {task.get('no_progress_steps', 0)}",
        f"目标: {str(task.get('goal') or '')[:1200]}",
    ]
    if task.get("constraints"):
        lines.append("硬约束:")
        lines.extend(f"- {c}" for c in task["constraints"][:12])
    milestones = task.get("milestones") or []
    if milestones:
        marks = {"done": "x", "active": "-", "blocked": "!", "pending": " "}
        lines.append("里程碑:")
        for m in milestones[:20]:
            lines.append(f"  [{marks.get(m.get('status'), ' ')}] {m.get('id')} {m.get('title')}")
    acceptance = list(task.get("acceptance") or [])
    for m in milestones:
        for a in m.get("acceptance") or []:
            acceptance.append({**a, "text": f"{m.get('id')}: {a.get('text')}"})
    if acceptance:
        lines.append("验收:")
        for a in acceptance[:20]:
            lines.append(f"  [{'x' if a.get('passed') else ' '}] {a.get('text')}")
    budget = budget_for_loop(task)
    if any(budget.values()):
        lines.append(f"预算: steps={budget['max_steps']} calls={budget['max_tool_calls']} "
                     f"wall={budget['max_wall_seconds']}s")
    cps = task.get("checkpoints") or []
    if cps:
        last = cps[-1]
        if last.get("summary"):
            lines.append(f"最近检查点: {last.get('summary')[:800]}")
        if last.get("next_actions"):
            lines.append("下一步: " + "；".join(last["next_actions"][:8]))
    if task.get("failures"):
        lines.append("最近失败:")
        for f in task["failures"][-3:]:
            lines.append(f"- {f.get('tool')} {f.get('error_code')}: "
                         f"{str(f.get('summary') or '')[:200]}")
    if task.get("decisions"):
        lines.append("最近决策:")
        for d in task["decisions"][-3:]:
            lines.append(f"- {str(d.get('text') or '')[:200]}")
    lines.append(
        "执行规则: 每步以本简报为准；完成里程碑后调用 task_checkpoint；"
        "全部验收通过后调用 task_complete；受阻调用 task_block 说明原因；"
        "不要重复已失败的同参数尝试，先反思再换路线。"
    )
    return "\n".join(lines)


def user_brief(task: dict | None) -> str:
    """给用户/前端看的短摘要。"""
    if not task:
        return ""
    report = completion_report(task, run_commands=False)
    lines = [f"任务 {task.get('id')} · {task.get('title') or ''}",
             f"状态 {task.get('status')} · {report.get('summary')}"]
    if task.get("milestones"):
        done = sum(1 for m in task["milestones"] if m.get("status") == "done")
        lines.append(f"里程碑 {done}/{len(task['milestones'])}")
    if report.get("remaining"):
        lines.append("未完成: " + "；".join(report["remaining"][:5]))
    return "\n".join(lines)


def public_task(task: dict) -> dict:
    """给工具返回和 SSE 的紧凑任务快照。"""
    if not isinstance(task, dict):
        return {}
    out = copy.deepcopy(task)
    out["checkpoints"] = out.get("checkpoints", [])[-10:]
    out["recent_tools"] = out.get("recent_tools", [])[-20:]
    out["failures"] = out.get("failures", [])[-10:]
    out["facts"] = out.get("facts", [])[-20:]
    out["decisions"] = out.get("decisions", [])[-20:]
    out["artifacts"] = out.get("artifacts", [])[-30:]
    out["reports"] = out.get("reports", [])[-10:]
    out["gate"] = completion_report(out, run_commands=False)
    return out


# ---------------------------------------------------------------------------
# 自动挂任务
# ---------------------------------------------------------------------------


def looks_long_horizon(text: str) -> bool:
    raw = str(text or "")
    if not raw.strip():
        return False
    try:
        import cortexia_task_intent
        if cortexia_task_intent.fallback_hardware_design_task(raw):
            return True
    except Exception:
        pass
    if _LONG_HINTS.search(raw):
        return True
    # 很长的操作型请求，大概率不是一两句能答完
    return len(raw) >= 180 and bool(
        re.search(r"(帮|请|需要|实现|改|做|设计|排查|优化|迁移|生成|写)", raw))


def attach_for_chat(message: str, session_id: str = "", mode: str = "auto",
                    root: str | Path | None = None,
                    auto_create: bool | None = None) -> tuple[dict | None, bool]:
    """返回 (当前活动任务, 是否本回合自动创建)。"""
    existing = active_task(session_id=session_id, root=root)
    if existing:
        # 只有明确续接才挂。会话里已有活动任务时也不另开新任务：
        # 两个活动任务会互相抢 active_task 的槽位，先让用户处理完当前任务。
        if task_continuation(message, existing):
            return existing, False
        return None, False
    if mode == "off":
        return None, False
    cfg = _config(root)
    allowed = bool(cfg.get("auto_create", True)) if auto_create is None else bool(auto_create)
    if not allowed:
        return None, False
    min_chars = int(cfg.get("auto_create_min_chars") or 80)
    if len(str(message or "")) < min_chars and not looks_long_horizon(message):
        return None, False
    if not looks_long_horizon(message):
        return None, False
    task = create_task(
        goal=str(message or "")[:4000],
        title=str(message or "").strip().splitlines()[0][:80],
        session_id=session_id,
        root=root,
        status="planning",
        auto_created=True,
    )
    return task, True


def attach_task_tools_prompt() -> str:
    return (
        "长程任务：当任务预计超过 5 个工具步骤、跨多轮，或需要交付多个文件/里程碑时，"
        "先 task_create 建任务，再用 task_plan 写里程碑和可执行验收标准；"
        "每完成一个里程碑调用 task_checkpoint；全部验收通过后调用 task_complete。"
        "系统会把任务简报注入每一步，目标、约束、里程碑和验收以简报为准，"
        "不要把中途汇报当成最终完成；受阻时调用 task_block，不要无声停住。"
    )
