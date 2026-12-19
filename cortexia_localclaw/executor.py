# cortexia_localclaw/executor.py — LocalClaw 执行引擎 (Spec B.4)
#
# 职责: 单步执行 → 步骤链执行 → 失败回退 → 日志记录

import json
from pathlib import Path
from datetime import datetime

from .core import LocalClawCore
from .permission import PermissionManager, confirm_action


class StepResult:
    """单步执行结果。"""

    def __init__(self, success=True, output=None, error="",
                 before=None, after=None, verified=False):
        self.success = success
        self.output = output
        self.error = error
        self.before_screenshot = before
        self.after_screenshot = after
        self.verified = verified


class ChainResult:
    """步骤链执行结果。"""

    def __init__(self, success=True, steps=None, failed_at="", fallback=None):
        self.success = success
        self.steps = steps or []
        self.failed_at = failed_at
        self.fallback = fallback


class ClawLogger:
    """操作日志记录器：保存截图和元数据到 .cortexia/logs/claw/YYYY-MM-DD/。"""

    def __init__(self, vault_dir):
        self.log_dir = Path(vault_dir) / ".cortexia" / "logs" / "claw"

    def _today_dir(self) -> Path:
        d = self.log_dir / datetime.now().strftime("%Y-%m-%d")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def log_before(self, step_id: str, screenshot) -> str:
        """保存执行前截图。返回文件路径。"""
        if screenshot:
            p = self._today_dir() / f"{step_id}_before.png"
            screenshot.save(p)
            return str(p)
        return ""

    def log_after(self, step_id: str, screenshot) -> str:
        """保存执行后截图。返回文件路径。"""
        if screenshot:
            p = self._today_dir() / f"{step_id}_after.png"
            screenshot.save(p)
            return str(p)
        return ""

    def log_result(self, step_id: str, result: StepResult):
        """记录执行结果到 JSONL。"""
        entry = {
            "step_id": step_id,
            "time": datetime.now().isoformat(),
            "success": result.success,
            "error": result.error,
            "verified": result.verified,
        }
        log_file = self._today_dir() / "log.jsonl"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def get_recent_logs(self, n: int = 10) -> list[dict]:
        """获取最近 N 条操作日志。"""
        if not self.log_dir.exists():
            return []
        logs = []
        for log_dir in sorted(self.log_dir.iterdir(), reverse=True)[:3]:
            lf = log_dir / "log.jsonl"
            if lf.exists():
                lines = lf.read_text(encoding="utf-8").strip().splitlines()
                for line in lines[-n:]:
                    try:
                        logs.append(json.loads(line))
                    except Exception:
                        pass
        return logs[-n:]


class LocalClawExecutor:
    """LocalClaw 执行器：权限检查 → 弹窗确认 → 执行 → 截图验证。"""

    def __init__(self, vault_dir):
        self.core = LocalClawCore()
        self.permission = PermissionManager()
        self.logger = ClawLogger(vault_dir)

    def _invoke_tool(self, tool: str, params: dict):
        """工具调用分发。"""
        tool_map = {
            "localclaw.screenshot": lambda: self.core.screenshot(**params),
            "localclaw.click": lambda: self.core.click(**params),
            "localclaw.double_click": lambda: self.core.double_click(**params),
            "localclaw.right_click": lambda: self.core.right_click(**params),
            "localclaw.type": lambda: self.core.type(**params),
            "localclaw.press": lambda: self.core.press(**params),
            "localclaw.scroll": lambda: self.core.scroll(**params),
            "localclaw.run": lambda: self.core.run(**params),
            "localclaw.find": lambda: self.core.find(**params),
            "localclaw.wait": lambda: self.core.wait(**params),
        }
        fn = tool_map.get(tool)
        if not fn:
            raise ValueError(f"未知工具: {tool}")
        return fn()

    def execute_step(self, step: dict) -> StepResult:
        """执行单步操作。

        step dict 格式: {id, description, tool, parameters, expected_output, rollback, requires_confirmation}
        """
        step_id = step.get("id", "?")

        # 1. 执行前截图
        before = self.core.screenshot()
        self.logger.log_before(step_id, before)

        # 2. 权限检查
        allowed, reason = self.permission.check(
            step.get("tool", ""), step.get("parameters", {})
        )
        if not allowed:
            r = StepResult(success=False, error=reason, before=before)
            self.logger.log_result(step_id, r)
            return r

        # 3. 弹窗确认
        if step.get("requires_confirmation") and self.permission.requires_confirmation(
            step.get("tool", ""), True
        ):
            if not confirm_action(
                step.get("description", ""),
                step.get("tool", ""),
                step.get("parameters", {}),
            ):
                r = StepResult(success=False, error="用户取消", before=before)
                self.logger.log_result(step_id, r)
                return r

        # 4. 执行
        try:
            output = self._invoke_tool(
                step.get("tool", ""), step.get("parameters", {})
            )
        except Exception as e:
            r = StepResult(success=False, error=str(e), before=before)
            self.logger.log_result(step_id, r)
            return r

        # 5. 执行后截图
        after = self.core.screenshot()
        self.logger.log_after(step_id, after)

        # 6. 简单验证
        expected = step.get("expected_output", "")
        if expected and output:
            verified = expected.lower() in str(output).lower()
        else:
            verified = not expected  # 无预期输出视为通过

        r = StepResult(
            success=True, output=output, before=before, after=after,
            verified=verified,
        )
        self.logger.log_result(step_id, r)
        return r

    def execute_chain(self, chain) -> ChainResult:
        """执行步骤链，支持失败回退。

        chain: dict {steps: [...], fallback_plan: {...}} 或 list of steps
        """
        steps = chain if isinstance(chain, list) else chain.get("steps", [])
        results = []

        for step in steps:
            result = self.execute_step(step)
            results.append(result)

            if not result.success:
                # 尝试回滚
                if step.get("rollback"):
                    try:
                        self.core.run(step["rollback"])
                    except Exception:
                        pass

                # 尝试备用链
                fallback = chain.get("fallback_plan") if isinstance(chain, dict) else None
                if fallback:
                    fb_result = self.execute_chain(fallback)
                    return ChainResult(
                        success=False, steps=results,
                        failed_at=step.get("id", "?"), fallback=fb_result,
                    )

                return ChainResult(
                    success=False, steps=results,
                    failed_at=step.get("id", "?"),
                )

        return ChainResult(success=True, steps=results)
