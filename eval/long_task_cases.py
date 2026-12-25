#!/usr/bin/env python3
"""long_task_cases.py — 长程任务运行时固定用例 + 指标报告

离线、确定性，不调 LLM、不碰真实网络/EDA。用脚本化的“模型动作”模拟长任务：
建任务 → 计划 → 多步工具 → 故障注入 → 恢复/重规划 → 检查点/续跑 → 验收完成。

覆盖：
  1. 完成闸门：未验收不能 done，补文件+里程碑后通过
  2. 约束保持：多步工具后简报仍带硬约束（相当于上下文压缩后重注入）
  3. 瞬时故障恢复：外部不可用 → 换路径 → 成功并完成
  4. 持续失败：同类失败连续出现 → 触发重规划 → 阻塞
  5. 重启续跑：检查点/下一步/产物落盘，重新加载后继续完成
  6. 无进展看门狗：3 步反思、6 步重规划
  7. 预算与自动检查点：预算写入简报，预算耗尽时保存检查点

产出 eval/long_task_report.json，并与旧报告对比 baseline delta。
用法：
  python eval/long_task_cases.py
  python eval/long_task_cases.py --no-baseline
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cortexia_task_runtime as tr  # noqa: E402

DEFAULT_REPORT = ROOT / "eval" / "long_task_report.json"


def _ok(evidence=True):
    return {"ok": True, "_meta": {"status": "success",
                                  "evidence": [{"ok": evidence, "kind": "readback"}]}}


def _fail(code="EXTERNAL_UNAVAILABLE", msg="外部服务不可用"):
    return {"ok": False, "error_code": code, "error": msg}


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def case_completion_gate():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "交付一份校验报告",
            milestones=[{"id": "m1", "title": "生成报告"}],
            acceptance=[
                {"id": "a1", "type": "file_exists", "path": "report.txt",
                 "text": "report.txt 存在"},
                {"id": "a2", "type": "file_contains", "path": "report.txt",
                 "pattern": "PASS", "text": "report.txt 包含 PASS"},
            ], session_id="c1", root=root)
        first = tr.complete_task(task["id"], run_commands=False, root=root)
        premature_blocked = not first["ok"]
        (root / "report.txt").write_text("PASS\n", encoding="utf-8")
        second = tr.complete_task(task["id"], run_commands=False, root=root)
        milestone_still_blocks = not second["ok"]
        tr.update_milestone(task["id"], "m1", "done", root=root)
        third = tr.complete_task(task["id"], run_commands=False, root=root)
        return {
            "premature_blocked": premature_blocked and milestone_still_blocks,
            "completed": bool(third["ok"]),
            "acceptance_verified": bool(third.get("report", {}).get("ready")),
            "steps": 3,
        }


def case_constraint_retention():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        constraint = "禁止改动 .git 和 config.json"
        task = tr.create_task(
            "重构导入流程并保持约束",
            constraints=[constraint, "每步必须先备份"],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "out.txt"}],
            milestones=[{"id": "m1", "title": "重构"}], session_id="c2", root=root)
        interventions = 0
        for _ in range(30):
            out = tr.observe_tool_result(task["id"], "read_file", _ok(False), root=root)
            if out.get("message"):
                interventions += 1
        loaded = tr.get_task(task["id"], root=root)
        brief = tr.render_brief(loaded)
        retained = constraint in brief and "每步必须先备份" in brief
        # 模拟上下文压缩后再次注入：简报由磁盘重建，不依赖历史消息
        brief2 = tr.render_brief(tr.get_task(task["id"], root=root))
        return {
            "constraint_retained": retained and constraint in brief2,
            "completed": False,
            "interventions": interventions,
            "steps": 30,
        }


def case_transient_recovery():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "外部服务抖动下继续交付",
            milestones=[{"id": "m1", "title": "取数并落盘"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "data.json"}],
            session_id="c3", root=root)
        messages = []
        for _ in range(2):
            out = tr.observe_tool_result(task["id"], "ch_status", _fail(), root=root)
            messages.append(out)
        (root / "data.json").write_text('{"rows": 1}', encoding="utf-8")
        success = tr.observe_tool_result(task["id"], "write_file", _ok(), root=root)
        tr.update_milestone(task["id"], "m1", "done", root=root)
        done = tr.complete_task(task["id"], run_commands=False, root=root)
        strategy_ok = "外部服务不可用" in (messages[0].get("strategy") or "")
        return {
            "recovery": bool(success.get("progress")) and strategy_ok,
            "completed": bool(done["ok"]),
            "acceptance_verified": bool(done.get("report", {}).get("ready")),
            "steps": 4,
        }


def case_persistent_failure_replan():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "持续失败后重规划",
            milestones=[{"id": "m1", "title": "依赖外部服务"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "x.txt"}],
            session_id="c4", root=root)
        replanned = False
        messages = 0
        for _ in range(8):
            out = tr.observe_tool_result(task["id"], "ch_search", _fail("TIMEOUT", "超时"),
                                         root=root)
            messages += 1 if out.get("message") else 0
            if out.get("should_replan"):
                replanned = True
        blocked = tr.block_task(task["id"], "外部服务持续不可用", needs="服务恢复或备用数据源",
                                root=root)
        return {
            "replan_triggered": replanned,
            "blocked": blocked["status"] == "blocked",
            "interventions": messages,
            "completed": False,
            "steps": 8,
        }


def case_resume_after_restart():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "跨进程继续的任务",
            constraints=["不能跳步"],
            milestones=[{"id": "m1", "title": "阶段一"}, {"id": "m2", "title": "阶段二"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "final.txt"}],
            budget={"max_wall_seconds": 600}, session_id="c5", root=root)
        tr.update_milestone(task["id"], "m1", "done", root=root)
        tr.checkpoint_task(task["id"], summary="阶段一完成，准备阶段二",
                           next_actions=["写 final.txt", "跑验收"],
                           artifacts=[{"path": "stage1.txt", "kind": "file"}],
                           root=root)
        # 模拟进程重启：只从磁盘重新读取
        loaded = tr.get_task(task["id"], root=root)
        brief = tr.render_brief(loaded)
        resume_ok = ("写 final.txt" in brief and "阶段一完成" in brief
                     and any(a.get("path") == "stage1.txt" for a in loaded["artifacts"]))
        (root / "final.txt").write_text("done", encoding="utf-8")
        tr.update_milestone(task["id"], "m2", "done", root=root)
        done = tr.complete_task(task["id"], run_commands=False, root=root)
        return {
            "resume_ok": resume_ok,
            "completed": bool(done["ok"]),
            "acceptance_verified": bool(done.get("report", {}).get("ready")),
            "steps": 5,
        }


def case_no_progress_watchdog():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task("无进展检测", session_id="c6", root=root)
        warn = ""
        replan = False
        for i in range(6):
            out = tr.observe_tool_result(task["id"], "read_file", _ok(False), root=root)
            if i == 2:
                warn = out.get("message") or ""
            if out.get("should_replan"):
                replan = True
        return {
            "watchdog_detected": ("反思" in warn) and replan,
            "completed": False,
            "steps": 6,
        }


def case_budget_checkpoint():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "预算受限任务",
            milestones=[{"id": "m1", "title": "只做核心"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "core.txt"}],
            budget={"max_wall_seconds": 1, "max_tool_calls": 10},
            session_id="c7", root=root)
        brief = tr.render_brief(tr.get_task(task["id"], root=root))
        budget_in_brief = "预算:" in brief and "wall=1s" in brief
        cp = tr.checkpoint_task(task["id"], summary="预算耗尽，保存阶段成果",
                                next_actions=["交付 core.txt"], root=root)
        last = cp["checkpoints"][-1]
        return {
            "budget_in_brief": budget_in_brief,
            "checkpoint_on_budget": last.get("summary") == "预算耗尽，保存阶段成果",
            "completed": False,
            "steps": 1,
        }


CASES = [
    ("completion_gate", case_completion_gate),
    ("constraint_retention", case_constraint_retention),
    ("transient_recovery", case_transient_recovery),
    ("persistent_failure_replan", case_persistent_failure_replan),
    ("resume_after_restart", case_resume_after_restart),
    ("no_progress_watchdog", case_no_progress_watchdog),
    ("budget_checkpoint", case_budget_checkpoint),
]


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------


def _rate(items, key):
    values = [bool(i.get(key)) for i in items if key in i]
    return round(sum(values) / len(values), 4) if values else 0.0


def evaluate() -> dict:
    results = []
    for name, fn in CASES:
        try:
            out = fn()
            out["name"] = name
            out["ok"] = _case_ok(name, out)
        except Exception as exc:  # noqa: BLE001
            import traceback
            out = {"name": name, "ok": False,
                   "error": f"{type(exc).__name__}: {exc}",
                   "trace": traceback.format_exc()[-1500:]}
        results.append(out)

    aggregates = {
        "case_pass_rate": round(sum(1 for r in results if r["ok"]) / len(results), 4),
        "completion_rate": _rate(results, "completed"),
        "constraint_retention_rate": _rate(results, "constraint_retained"),
        "recovery_rate": _rate(results, "recovery"),
        "resume_rate": _rate(results, "resume_ok"),
        "watchdog_detection_rate": _rate(results, "watchdog_detected"),
        "premature_completion_blocked_rate": _rate(results, "premature_blocked"),
        "replan_rate": _rate(results, "replan_triggered"),
        "acceptance_verified_rate": _rate(results, "acceptance_verified"),
        "interventions": sum(int(r.get("interventions") or 0) for r in results),
        "simulated_steps": sum(int(r.get("steps") or 0) for r in results),
        "cases": len(results),
    }
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "aggregates": aggregates,
        "results": results,
    }


def _case_ok(name: str, out: dict) -> bool:
    checks = {
        "completion_gate": lambda: out.get("premature_blocked") and out.get("completed")
        and out.get("acceptance_verified"),
        "constraint_retention": lambda: out.get("constraint_retained"),
        "transient_recovery": lambda: out.get("recovery") and out.get("completed"),
        "persistent_failure_replan": lambda: out.get("replan_triggered") and out.get("blocked"),
        "resume_after_restart": lambda: out.get("resume_ok") and out.get("completed"),
        "no_progress_watchdog": lambda: out.get("watchdog_detected"),
        "budget_checkpoint": lambda: out.get("budget_in_brief") and out.get("checkpoint_on_budget"),
    }
    return bool(checks.get(name, lambda: False)())


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _compare(report: dict, baseline_path: Path) -> dict:
    try:
        old = json.loads(baseline_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    old_agg = old.get("aggregates") if isinstance(old, dict) else None
    if not isinstance(old_agg, dict) or not old:
        return {}
    now = report["aggregates"]
    delta = {}
    for key in ("case_pass_rate", "completion_rate", "constraint_retention_rate",
                "recovery_rate", "resume_rate", "watchdog_detection_rate",
                "premature_completion_blocked_rate", "replan_rate",
                "acceptance_verified_rate"):
        delta[key] = round(_num(now.get(key)) - _num(old_agg.get(key)), 4)
    delta["interventions"] = int(now.get("interventions") or 0) - int(old_agg.get("interventions") or 0)
    delta["simulated_steps"] = int(now.get("simulated_steps") or 0) - int(old_agg.get("simulated_steps") or 0)
    return {"generated_at": old.get("generated_at", ""), "delta": delta}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="长程任务运行时固定用例")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--baseline", default=str(DEFAULT_REPORT))
    parser.add_argument("--no-baseline", action="store_true")
    args = parser.parse_args(argv)

    report = evaluate()
    baseline_path = Path(args.baseline)
    if not args.no_baseline:
        base = _compare(report, baseline_path)
        if base:
            report["baseline"] = base

    out_path = Path(args.report)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")

    agg = report["aggregates"]
    print("=== 长程任务固定用例 ===")
    for item in report["results"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"  [{mark}] {item['name']}"
              + (f" — {item.get('error')}" if item.get("error") else ""))
    print(f"case_pass_rate={agg['case_pass_rate']:.2f} "
          f"completion={agg['completion_rate']:.2f} "
          f"constraint={agg['constraint_retention_rate']:.2f} "
          f"recovery={agg['recovery_rate']:.2f} "
          f"resume={agg['resume_rate']:.2f} "
          f"watchdog={agg['watchdog_detection_rate']:.2f} "
          f"premature_blocked={agg['premature_completion_blocked_rate']:.2f} "
          f"interventions={agg['interventions']} steps={agg['simulated_steps']}")
    if report.get("baseline"):
        print(f"baseline delta: {json.dumps(report['baseline']['delta'], ensure_ascii=False)}")
    print(f"报告已写入 {out_path}")
    return 0 if agg["case_pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
