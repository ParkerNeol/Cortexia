#!/usr/bin/env python3
"""cortexia-application / execution_tracker — 执行追踪器

Spec A.4: 追踪操作型/诊断型的执行过程,处理失败和偏差.

状态机:
    PENDING -> EXECUTING -> SUCCESS -> DONE
                        -> FAILURE -> RETRY (最多2次)
                                  -> FALLBACK -> EXECUTING
                                  -> ESCALATE (人工介入)

失败处理:
1. 截图保存到 .cortexia/logs/claw_failures/
2. 递增 retry_count, ≤ 2 时回 RETRY
3. retry 耗尽且有 fallback -> FALLBACK
4. 无 fallback 或 fallback 也失败 -> ESCALATE
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_VALID_STATES = frozenset({
    "PENDING", "EXECUTING", "SUCCESS", "DONE",
    "FAILURE", "RETRY", "FALLBACK", "ESCALATE",
})

_MAX_RETRIES_DEFAULT = 2


class ExecutionTracker:
    """追踪操作型/诊断型计划的执行状态与失败重试.

    线程安全: 不保证 — 调用方需自行加锁.
    """

    def __init__(self, vault_dir: Path | None = None):
        self.vault_dir = vault_dir or Path(".")

        # --- 追踪状态 ---
        self._plan_id: str = ""
        self._plan_type: str = ""         # "operation" | "diagnosis"
        self._state: str = "PENDING"
        self._step_states: dict[str, str] = {}   # step_id -> state
        self._retry_count: int = 0
        self._max_retries: int = _MAX_RETRIES_DEFAULT
        self._start_time: Optional[datetime] = None
        self._end_time: Optional[datetime] = None
        self._failures: list[dict] = []
        self._escalation_reason: str = ""

        # --- 当前计划副本 (用于 fallback 判断) ---
        self._current_plan: dict = {}

    # ---- Public API ----

    def track(self, plan_type: str, plan_id: str) -> None:
        """开始追踪一个计划的执行.

        Args:
            plan_type: "operation" | "diagnosis"
            plan_id:   计划唯一标识
        """
        if plan_type not in ("operation", "diagnosis"):
            raise ValueError(f"不支持的 plan_type: {plan_type}")
        self._plan_type = plan_type
        self._plan_id = plan_id
        self._state = "PENDING"
        self._step_states.clear()
        self._retry_count = 0
        self._start_time = datetime.now()
        self._end_time = None
        self._failures.clear()
        self._escalation_reason = ""

    def record_step(self, step_id: str, success: bool, error: str = "",
                    before_screenshot: str = "", after_screenshot: str = "") -> str:
        """记录单步执行结果,返回当前状态.

        Args:
            step_id:           步骤 ID
            success:           是否成功
            error:             错误描述 (失败时)
            before_screenshot: 执行前截图路径
            after_screenshot:  执行后截图路径

        Returns:
            当前状态字符串: PENDING / EXECUTING / SUCCESS / FAILURE / RETRY / FALLBACK / ESCALATE / DONE
        """
        # 状态推进: PENDING -> EXECUTING (首次记录)
        if self._state == "PENDING":
            self._state = "EXECUTING"

        self._step_states[step_id] = "SUCCESS" if success else "FAILURE"

        if success:
            return self._state

        # --- 失败处理 ---
        failure_record = {
            "step_id": step_id,
            "error": error,
            "timestamp": datetime.now().isoformat(),
            "before_screenshot": before_screenshot,
            "after_screenshot": after_screenshot,
        }
        self._failures.append(failure_record)

        # 保存截图相关信息到日志
        self._save_failure_screenshot_info(step_id, before_screenshot, after_screenshot)

        self._state = "FAILURE"
        self._retry_count += 1

        # 判断下一步状态
        if self._retry_count <= self._max_retries:
            self._state = "RETRY"
        elif self.should_fallback():
            self._state = "FALLBACK"
        else:
            self._state = "ESCALATE"
            self._escalation_reason = f"步骤 {step_id} 失败且无 fallback: {error}"

        return self._state

    def record_chain_result(self, success: bool, total_steps: int, failed_step: str = "") -> None:
        """记录整条链的最终结果.

        Args:
            success:     是否全部成功
            total_steps: 总步骤数
            failed_step: 失败的步骤 ID (仅失败时)
        """
        if success:
            self._state = "SUCCESS"
            # 若所有步骤均已确认成功,进入 DONE
            if self._step_states and all(v == "SUCCESS" for v in self._step_states.values()):
                self._state = "DONE"
        else:
            # 链级别失败 — 仅在未触发 ESCALATE 时记录
            if self._state not in ("ESCALATE", "FALLBACK"):
                self._state = "FAILURE"
                self._failures.append({
                    "chain_failure": True,
                    "failed_step": failed_step,
                    "timestamp": datetime.now().isoformat(),
                })
                self._retry_count += 1

        self._end_time = datetime.now()

    def get_status(self) -> dict:
        """返回当前执行状态报告.

        Returns:
            dict 包含 state, plan_type, plan_id, step_states, retry_count, failures, ...
        """
        return {
            "state": self._state,
            "plan_type": self._plan_type,
            "plan_id": self._plan_id,
            "step_states": dict(self._step_states),
            "retry_count": self._retry_count,
            "max_retries": self._max_retries,
            "failures": list(self._failures),
            "start_time": self._start_time.isoformat() if self._start_time else "",
            "end_time": self._end_time.isoformat() if self._end_time else "",
            "escalation_reason": self._escalation_reason,
        }

    def should_retry(self) -> bool:
        """检查是否允许重试."""
        return self._retry_count <= self._max_retries

    def should_fallback(self) -> bool:
        """检查是否应尝试回退方案.

        判断条件: plan 中包含 fallback_plan 字段且非空.
        """
        fallback = self._current_plan.get("fallback_plan")
        return fallback is not None and bool(fallback)

    def should_escalate(self) -> bool:
        """检查是否需要人工介入."""
        return self._state == "ESCALATE"

    def mark_escalated(self, reason: str) -> None:
        """标记为 ESCALATED 并记录原因."""
        self._state = "ESCALATE"
        self._escalation_reason = reason
        self._end_time = datetime.now()

    def attach_plan(self, plan: dict) -> None:
        """附加当前执行计划副本,用于 fallback 判断.

        Args:
            plan: step_chain_to_dict() 输出的 plan dict
        """
        self._current_plan = plan

    def reset_for_retry(self) -> None:
        """重置重试状态,回到 EXECUTING 准备重试.

        当外部决定重试时调用,将状态从 RETRY 拉回 EXECUTING.
        """
        if self._state == "RETRY":
            self._state = "EXECUTING"

    def reset_for_fallback(self) -> None:
        """重置为使用 fallback 计划执行.

        将状态从 FALLBACK 拉回 EXECUTING,并重置 retry_count.
        """
        if self._state == "FALLBACK":
            self._state = "EXECUTING"
            self._retry_count = 0

    # ---- Internal Helpers ----

    def _save_failure_screenshot_info(self, step_id: str,
                                      before_screenshot: str,
                                      after_screenshot: str) -> None:
        """保存失败时的截图信息到日志文件.

        仅在提供了截图路径时写入.
        """
        if not before_screenshot and not after_screenshot:
            return

        log_dir = self.vault_dir / ".cortexia" / "logs" / "claw_failures"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_entry = {
                "timestamp": datetime.now().isoformat(),
                "plan_id": self._plan_id,
                "step_id": step_id,
                "before_screenshot": before_screenshot,
                "after_screenshot": after_screenshot,
            }
            # 每次失败追加一条独立日志
            log_file = log_dir / f"failure_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
            log_file.write_text(json.dumps(log_entry, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except OSError:
            # 日志写入失败不应中断主流程
            pass

    # ---- Properties ----

    @property
    def state(self) -> str:
        return self._state

    @property
    def plan_id(self) -> str:
        return self._plan_id

    @property
    def plan_type(self) -> str:
        return self._plan_type

    @property
    def retry_count(self) -> int:
        return self._retry_count

    @property
    def failures(self) -> list[dict]:
        return list(self._failures)

    @property
    def escalation_reason(self) -> str:
        return self._escalation_reason
