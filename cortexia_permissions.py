#!/usr/bin/env python3
"""cortexia_permissions — 工具权限与人工审批

参考 OpenCode 的规则：工具叶子只负责声明“我要做什么”，
能不能做由权限层统一判断。资源是工作区相对路径或完整命令文本。

模式：
- off       关闭工具
- readonly  只允许 read_file
- ask       读取自动放行，写入/命令需要人工确认
- auto      工作区内自动执行，高风险命令仍需确认

硬性拦截（deny）优先于所有模式，连 auto 也不能绕过。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from cortexia_workspace import VAULT_DIR

ALWAYS_FILE = VAULT_DIR / ".cortexia" / "workspace_permissions.json"
MAX_ALWAYS_RULES = 500

ToolMode = Literal["off", "readonly", "ask", "auto", "trust"]
PermissionDecision = Literal["once", "always", "reject"]
Risk = Literal["normal", "high", "deny"]
VALID_MODES = ("off", "readonly", "ask", "auto", "trust")
VALID_DECISIONS = ("once", "always", "reject")
READ_ONLY_ACTIONS = ("read_file", "list_dir", "glob_files", "grep_search")

EXIT_PLAN_MODE_TOOL = {
    "name": "exit_plan_mode",
    "description": (
        "Present your plan to the user for approval before executing. "
        "While in plan mode you may only read files; call this tool with a "
        "complete plan, then wait for approval before making any changes."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "plan": {
                "type": "string",
                "description": (
                    "Markdown plan: what you will do, which files you will touch, "
                    "and in what order."
                ),
            }
        },
        "required": ["plan"],
    },
}


class PermissionDenied(Exception):
    """工具调用被权限层拒绝。"""


@dataclass
class PermissionRequest:
    id: str
    action: str
    resource: str
    details: dict
    risk: str
    scope: str | None
    created_at: float = field(default_factory=time.time)
    event: threading.Event = field(default_factory=threading.Event)
    decision: PermissionDecision | None = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "action": self.action,
            "resource": self.resource,
            "details": self.details,
            "risk": self.risk,
            "scope": self.scope,
            "created_at": self.created_at,
        }


class PermissionBroker:
    """保存待审批请求，供 Web API 列出和回复。"""

    def __init__(self, ttl_seconds: int = 300):
        self._pending: dict[str, PermissionRequest] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds

    def create(
        self,
        action: str,
        resource: str,
        details: dict,
        risk: str = "normal",
        scope: str | None = None,
    ) -> PermissionRequest:
        request = PermissionRequest(
            id=f"perm_{uuid.uuid4().hex[:12]}",
            action=action,
            resource=resource,
            details=details or {},
            risk=risk,
            scope=scope,
        )
        with self._lock:
            self._pending[request.id] = request
        return request

    def resolve(self, request_id: str, decision: str) -> bool:
        if decision not in VALID_DECISIONS:
            return False
        with self._lock:
            request = self._pending.pop(request_id, None)
        if request is None:
            return False
        request.decision = decision  # type: ignore[assignment]
        request.event.set()
        return True

    def wait(self, request: PermissionRequest, timeout: float = 120) -> PermissionDecision:
        if not request.event.wait(timeout):
            self.resolve(request.id, "reject")
        return request.decision or "reject"

    def pending(self, scope: str | None = None) -> list[dict]:
        now = time.time()
        expired: list[PermissionRequest] = []
        with self._lock:
            for request in list(self._pending.values()):
                if now - request.created_at > self._ttl:
                    self._pending.pop(request.id, None)
                    expired.append(request)
            visible = [
                request
                for request in self._pending.values()
                if scope is None or request.scope == scope
            ]
            result = [request.public() for request in visible]
        for request in expired:
            request.decision = "reject"
            request.event.set()
        return result

    def reject_scope(self, scope: str) -> int:
        with self._lock:
            requests = [
                request
                for request in self._pending.values()
                if request.scope == scope
            ]
            for request in requests:
                self._pending.pop(request.id, None)
        for request in requests:
            request.decision = "reject"
            request.event.set()
        return len(requests)


class BrokerApprover:
    """Web 场景：创建待审批请求并阻塞，直到 UI 回复。"""

    def __init__(
        self,
        broker: PermissionBroker,
        *,
        scope: str | None = None,
        timeout: float = 120,
    ):
        self.broker = broker
        self.scope = scope
        self.timeout = timeout

    def __call__(
        self,
        action: str,
        resource: str,
        details: dict,
        risk: str,
    ) -> PermissionDecision:
        request = self.broker.create(action, resource, details, risk, self.scope)
        return self.broker.wait(request, self.timeout)


class TerminalApprover:
    """CLI 场景：在终端里询问一次。"""

    def __call__(
        self,
        action: str,
        resource: str,
        details: dict,
        risk: str,
    ) -> PermissionDecision:
        print(f"\n  [权限] {action}: {resource}")
        if details:
            print(f"  详情: {json.dumps(details, ensure_ascii=False)[:500]}")
        if risk == "high":
            print("  风险: 高")
        try:
            answer = input("  允许执行? [y=一次 / a=总是 / N=拒绝]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "reject"
        if answer.startswith("a"):
            return "always"
        if answer in ("y", "yes"):
            return "once"
        return "reject"


_ALWAYS_LOCK = threading.Lock()
_ALWAYS_CACHE: set[tuple[str, str]] | None = None


def _load_always() -> set[tuple[str, str]]:
    global _ALWAYS_CACHE
    with _ALWAYS_LOCK:
        if _ALWAYS_CACHE is not None:
            return _ALWAYS_CACHE
        rules: set[tuple[str, str]] = set()
        try:
            data = json.loads(ALWAYS_FILE.read_text(encoding="utf-8"))
            for item in data.get("rules", []):
                if isinstance(item, dict):
                    action = item.get("action")
                    resource = item.get("resource")
                    if isinstance(action, str) and isinstance(resource, str):
                        rules.add((action, resource))
        except Exception:
            pass
        _ALWAYS_CACHE = rules
        return rules


def _save_always(rules: set[tuple[str, str]]) -> None:
    try:
        ALWAYS_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "rules": [
                {"action": action, "resource": resource}
                for action, resource in sorted(rules)
            ]
        }
        ALWAYS_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


class ToolPermission:
    """一次聊天请求内的权限判断器。"""

    def __init__(
        self,
        mode: str,
        approver: Callable[[str, str, dict, str], PermissionDecision] | None = None,
        plan_mode: bool = False,
    ):
        self.mode: ToolMode = mode if mode in VALID_MODES else "off"  # type: ignore[assignment]
        self.approver = approver or TerminalApprover()
        self.plan_mode = plan_mode

    def exit_plan_mode(self) -> None:
        """计划获批后关闭计划模式，允许写操作。"""
        self.plan_mode = False

    def request_plan_approval(self, plan: str) -> tuple[bool, str]:
        """请用户审批计划。返回 (是否批准, 用户反馈)。

        复用 approver 通道：Web 走审批弹窗，CLI 走终端询问。
        批准后自动关闭计划模式。
        """
        decision = self.approver("exit_plan_mode", "计划审批", {"plan": plan}, "normal")
        if decision == "reject":
            return False, "用户拒绝了该计划。请根据反馈调整后重新提交。"
        self.exit_plan_mode()
        return True, "计划已批准，可以开始执行。"

    def check(
        self,
        action: str,
        resource: str,
        details: dict | None = None,
        risk: str = "normal",
    ) -> None:
        details = details or {}

        if self.mode == "off":
            raise PermissionDenied("工具已关闭，无法执行本机操作")

        if risk == "deny":
            raise PermissionDenied("危险操作已被硬性拦截")

        if action in READ_ONLY_ACTIONS:
            return

        # 插件工具的只读声明走 risk 参数，框架层已按 manifest 传入
        if risk == "readonly":
            return

        if self.plan_mode:
            raise PermissionDenied(
                "当前处于计划模式，只能读取。"
                "先调用 exit_plan_mode 提交计划，等用户批准后再执行写操作。"
            )

        if self.mode == "readonly":
            raise PermissionDenied("只读模式只允许读取文件，写入和命令已拒绝")

        # trust 模式：不弹审批，高风险也直接执行，靠 Esc 紧急中止
        if self.mode == "trust":
            import cortexia_abort
            cortexia_abort.check()
            return

        if self.mode == "auto" and risk != "high":
            return

        key = (action, resource)
        if key in _load_always():
            return

        decision = self.approver(action, resource, details, risk)
        if decision == "reject":
            raise PermissionDenied("用户拒绝了这次操作")
        if decision == "always":
            rules = _load_always()
            with _ALWAYS_LOCK:
                if len(rules) < MAX_ALWAYS_RULES:
                    rules.add(key)
                    _save_always(rules)
