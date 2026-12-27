#!/usr/bin/env python3
"""test_task_runtime.py — 长程任务运行时测试

覆盖：持久化任务、简报、里程碑/验收、检查点续跑、完成闸门、
无进展看门狗、失败策略、自动挂任务、插件工具接入。
"""

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_task_runtime as tr
from cortexia_permissions import ToolPermission
from cortexia_workspace import Workspace
from cortexia_workspace_tools import WorkspaceToolContext


def _ctx(root: Path, **kwargs):
    return WorkspaceToolContext(
        root, ToolPermission("trust"), workspace=Workspace(root),
        session_id="task-test", **kwargs)


def test_create_brief_and_persistence():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "把 workspace/项目/demo 的完整流程做完",
            constraints=["不能改动 .git", "必须先备份"],
            acceptance=[
                {"id": "a1", "type": "file_exists", "path": "out.txt",
                 "text": "out.txt 存在"},
                {"id": "a2", "type": "manual", "text": "用户确认方案"},
            ],
            milestones=[{"id": "m1", "title": "生成方案"},
                        {"id": "m2", "title": "实现并验证", "depends_on": ["m1"]}],
            session_id="s1", root=root,
        )
        assert task["status"] == "executing" and task["milestones"]
        loaded = tr.get_task(task["id"], root=root)
        assert loaded["goal"].startswith("把 workspace")
        brief = tr.render_brief(loaded)
        for needle in ("不能改动 .git", "out.txt 存在", "m1", "m2", "执行规则"):
            assert needle in brief, brief
        assert tr.active_task(session_id="s1", root=root)["id"] == task["id"]
        assert not tr.list_tasks(root=root, status="done")
        print("  [OK] 创建 / 落盘 / 简报 / 活动任务")


def test_milestone_and_completion_gate():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "交付一个文件并验收",
            acceptance=[
                {"id": "a1", "type": "file_exists", "path": "out.txt",
                 "text": "out.txt 存在"},
                {"id": "a2", "type": "file_contains", "path": "out.txt",
                 "pattern": "hello", "text": "out.txt 包含 hello"},
            ],
            milestones=[{"id": "m1", "title": "写文件"}],
            session_id="s1", root=root,
        )
        bad = tr.complete_task(task["id"], run_commands=False, root=root)
        assert bad["ok"] is False and bad["error_code"] == "VERIFY_FAILED", bad
        assert bad["remaining"] and any("out.txt" in r for r in bad["remaining"]), bad
        tr.update_milestone(task["id"], "m1", "done", root=root)
        (root / "out.txt").write_text("hello task\n", encoding="utf-8")
        good = tr.complete_task(task["id"], run_commands=False, root=root)
        assert good["ok"] is True and good["completed"] is True, good
        assert tr.get_task(task["id"], root=root)["status"] == "done"
        print("  [OK] 验收闸门：未过不能完成，文件补齐后通过")


def test_checkpoint_resume_and_evidence():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task("跨重启继续的任务", session_id="s1", root=root)
        tr.plan_task(task["id"],
                     milestones=[{"id": "m1", "title": "阶段一"}],
                     acceptance=[{"id": "a1", "type": "manual",
                                  "text": "人工确认"}],
                     root=root)
        tr.checkpoint_task(task["id"], summary="阶段一做了一半",
                           next_actions=["继续做阶段二"],
                           artifacts=[{"path": "a.txt", "kind": "file"}],
                           decisions=["先做 A 再做 B"], root=root)
        loaded = tr.get_task(task["id"], root=root)
        assert loaded["checkpoints"][-1]["summary"] == "阶段一做了一半"
        assert loaded["checkpoints"][-1]["next_actions"] == ["继续做阶段二"]
        assert loaded["artifacts"][-1]["path"] == "a.txt"
        tr.add_note(task["id"], "fact", "确认 API 返回 200", root=root)
        tr.add_note(task["id"], "decision", "采用方案 B", root=root)
        assert tr.get_task(task["id"], root=root)["facts"][-1]["text"].startswith("确认")
        manual = tr.verify_task(task["id"], run_commands=False, root=root)
        assert manual["ok"] is False
        tr.plan_task(task["id"],
                     acceptance=[{"id": "a1", "type": "manual", "text": "人工确认"}],
                     root=root)
        # 里程碑必须先完成，再给人工验收补证据
        tr.update_milestone(task["id"], "m1", "done", root=root)
        task2 = tr.get_task(task["id"], root=root)
        task2["acceptance"][0]["passed"] = True
        task2["acceptance"][0]["detail"] = "用户确认"
        tr.save_task(task2, root=root)
        done = tr.complete_task(task["id"], run_commands=False, root=root)
        assert done["ok"] is True, done
        print("  [OK] 检查点 / 恢复字段 / 黑板 / 人工证据")


def test_checkpoint_with_milestone_preserves_extras():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task("带里程碑的检查点", session_id="s1", root=root,
                              milestones=[{"id": "m1", "title": "阶段一"}])
        tr.checkpoint_task(task["id"], summary="阶段一收尾", milestone_id="m1",
                           milestone_status="done", artifacts=[{"path": "b.txt"}],
                           decisions=["先做 B"], next_actions=["做阶段二"], root=root)
        loaded = tr.get_task(task["id"], root=root)
        assert loaded["milestones"][0]["status"] == "done", loaded
        assert any(a.get("path") == "b.txt" for a in loaded["artifacts"]), loaded
        assert any("先做 B" in d.get("text", "") for d in loaded["decisions"]), loaded
        assert loaded["checkpoints"][-1]["next_actions"] == ["做阶段二"]
        print("  [OK] 检查点 + 里程碑同时更新不丢产物/决策")


def test_watchdog_and_failure_strategy():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task("观察任务", session_id="s1", root=root)
        # 只读成功不算实质进展
        for _ in range(2):
            out = tr.observe_tool_result(task["id"], "read_file", {"ok": True}, root=root)
            assert out["progress"] is False
        out = tr.observe_tool_result(task["id"], "read_file", {"ok": True}, root=root)
        assert out["no_progress_steps"] == 3 and "反思" in out["message"], out
        # 失败策略
        fail = tr.observe_tool_result(task["id"], "ch_status",
                                      {"ok": False, "error_code": "EXTERNAL_UNAVAILABLE",
                                       "error": "服务不可用"}, root=root)
        assert "外部服务不可用" in fail["strategy"], fail
        assert tr.get_task(task["id"], root=root)["failures"], "失败没有落盘"
        # 写操作成功算进展并清零
        ok = tr.observe_tool_result(task["id"], "write_file",
                                    {"ok": True, "_meta": {"status": "success",
                                     "evidence": [{"ok": True, "kind": "readback"}]}},
                                    root=root)
        assert ok["progress"] is True and ok["no_progress_steps"] == 0, ok
        print("  [OK] 无进展看门狗 + 失败策略 + 成功清零")


def test_command_acceptance_and_auto_attach():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "命令验收任务",
            acceptance=[{"id": "c1", "type": "command",
                         "command": f'"{sys.executable}" -c "print(42)"',
                         "text": "python 正常"}],
            session_id="s1", root=root)
        report = tr.verify_task(task["id"], run_commands=True, root=root)
        assert report["ok"] is True, report
        # 自动挂任务
        short_task, created = tr.attach_for_chat("你好", session_id="s2", root=root)
        assert short_task is None and created is False
        long_msg = ("帮我完整实现一个端到端的数据导入流程：先读文件，再做清洗，"
                    "然后写入数据库，最后生成校验报告，并逐步验证每一步。")
        auto, created = tr.attach_for_chat(long_msg, session_id="s3", root=root)
        assert created is True and auto["auto_created"] is True
        again, created2 = tr.attach_for_chat("继续", session_id="s3", root=root)
        assert created2 is False and again["id"] == auto["id"]
        print("  [OK] 命令验收 / 长任务自动挂载")


def test_unplanned_verify_keeps_planning():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task("还没拆计划", session_id="s1", root=root)
        report = tr.verify_task(task["id"], run_commands=False, root=root)
        assert report["ready"] is False
        assert tr.get_task(task["id"], root=root)["status"] == "planning"
        done = tr.complete_task(task["id"], run_commands=False, root=root)
        assert done["ok"] is False
        assert tr.get_task(task["id"], root=root)["status"] == "planning"
        print("  [OK] 未拆计划 verify/complete 不把任务推进到 verifying")


def test_plugin_tools_roundtrip():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ctx = _ctx(root)
        created = ctx.execute_one("task_create", {
            "goal": "插件任务", "acceptance": [
                {"id": "a1", "type": "file_exists", "path": "p.txt"}],
        })
        assert created.get("ok") is True, created
        task_id = created["task"]["id"]
        status = ctx.execute_one("task_status", {"task_id": task_id})
        assert status.get("ok") is True and status["task"]["id"] == task_id
        (root / "p.txt").write_text("x", encoding="utf-8")
        done = ctx.execute_one("task_complete", {"task_id": task_id,
                                                 "run_commands": False})
        assert done.get("ok") is True and done.get("completed") is True, done
        print("  [OK] 插件 task_create/status/complete 往返")


def test_run_tool_loop_task_hooks():
    """工具循环集成：简报每步注入、看门狗消息顺序、闸门拉回、检查点回调。"""
    spec = importlib.util.spec_from_file_location(
        "cx_task_loop_test", str(VAULT_DIR / "cortexia-ai.py"))
    cx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cx)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "集成测试任务", constraints=["不能跳过验收"],
            milestones=[{"id": "m1", "title": "做一个东西"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "x.txt"}],
            session_id="loop", root=root)
        system_prompts = []
        message_snapshots = []
        responses = [
            ("先看看现状", [
                {"id": "c1", "name": "read_file", "input": {"path": "a"}},
                {"id": "c2", "name": "read_file", "input": {"path": "b"}},
                {"id": "c3", "name": "read_file", "input": {"path": "c"}},
            ], ""),
            ("做完了", [], ""),
            ("真的做完了", [], ""),
            ("确实做完了", [], ""),
            ("最后再说一次", [], ""),
        ]
        queue = list(responses)

        def fake_llm(cfg_, system_prompt, messages, tools, **kwargs):
            system_prompts.append(system_prompt)
            message_snapshots.append([dict(m) for m in messages])
            return queue.pop(0) if queue else ("没有更多脚本", [], "")

        def fake_execute(name, tool_input):
            return {"ok": True, "tool": name}

        checkpoints = []

        def brief_fn():
            return tr.render_brief(tr.get_task(task["id"], root=root))

        def observe_fn(name, result):
            return tr.observe_tool_result(task["id"], name, result, root=root)

        def gate_fn():
            return tr.completion_report(tr.get_task(task["id"], root=root))

        def checkpoint_fn(reason):
            checkpoints.append(reason)

        original = cx.call_llm_with_tools
        cx.call_llm_with_tools = fake_llm
        try:
            text, trace = cx.run_tool_loop(
                {}, "system", "做一个东西", [{"name": "dummy"}], fake_execute,
                max_steps=8, task_brief_fn=brief_fn, task_observe_fn=observe_fn,
                task_gate_fn=gate_fn, task_checkpoint_fn=checkpoint_fn)
        finally:
            cx.call_llm_with_tools = original
        assert len(trace) == 3, trace
        assert all("不能跳过验收" in sp for sp in system_prompts), system_prompts
        # 第二次调用时，3 条 tool 消息之后才允许出现看门狗 user 消息
        second = message_snapshots[1]
        roles = [m.get("role") for m in second]
        tool_indices = [i for i, r in enumerate(roles) if r == "tool"]
        watchdog_indices = [i for i, m in enumerate(second)
                            if str(m.get("content") or "").startswith("[任务看门狗]")]
        assert len(tool_indices) == 3, roles
        assert watchdog_indices and watchdog_indices[0] > tool_indices[-1], roles
        # 闸门拉回两次后，最终回答带未完成提示，且检查点被触发
        third = message_snapshots[2]
        assert "任务闸门拦截" in "\n".join(str(m.get("content") or "") for m in third), third
        assert "[任务未完成" in text, text
        assert checkpoints, checkpoints
        print("  [OK] 工具循环任务钩子：简报/看门狗顺序/闸门/检查点")


def test_stage_reports():
    """阶段汇报：里程碑置 done 排一条 pending，去重、投递标记、模型补报、观察回传。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "分阶段交付", milestones=[{"id": "m1", "title": "阶段一"},
                                       {"id": "m2", "title": "阶段二"}],
            session_id="rep", root=root)
        # 里程碑置 done 自动排一条 pending
        tr.update_milestone(task["id"], "m1", "done", note="接口跑通", root=root)
        loaded = tr.get_task(task["id"], root=root)
        pend = tr.pending_reports(loaded)
        assert len(pend) == 1 and pend[0]["milestone_id"] == "m1", pend
        assert pend[0]["done"] == 1 and pend[0]["total"] == 2, pend
        # 重复置 done 不再新增
        tr.update_milestone(task["id"], "m1", "done", root=root)
        assert len(tr.pending_reports(tr.get_task(task["id"], root=root))) == 1
        # 观察回传里带上待投递汇报
        directive = tr.observe_tool_result(
            task["id"], "task_milestone", {"ok": True}, root=root)
        assert directive.get("reports"), directive
        # 标记投递后不再 pending
        rid = pend[0]["id"]
        tr.mark_reports_sent(task["id"], [rid], channel="desktop+wecom", root=root)
        assert tr.pending_reports(tr.get_task(task["id"], root=root)) == []
        delivered = [r for r in tr.get_task(task["id"], root=root)["reports"]
                     if r["id"] == rid][0]
        assert delivered["status"] == "delivered"
        # 模型主动补报
        tr.add_report(task["id"], "顺手把文档也补了", root=root)
        assert len(tr.pending_reports(tr.get_task(task["id"], root=root))) == 1
        # 插件工具：task_report 走同一路径
        ctx = _ctx(root)
        res = ctx.execute_one("task_report", {
            "task_id": task["id"], "text": "插件补报一条"})
        assert res.get("ok") is True, res
        print("  [OK] 阶段汇报：自动排队/去重/投递标记/补报/观察回传")


def test_run_tool_loop_stage_report_hook():
    """工具循环：observe 带回阶段汇报时调 task_report_fn，循环继续不中断。"""
    spec = importlib.util.spec_from_file_location(
        "cx_report_loop_test", str(VAULT_DIR / "cortexia-ai.py"))
    cx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cx)
    responses = [
        ("做一步", [{"id": "c1", "name": "read_file", "input": {"path": "a"}}], ""),
        ("收尾", [], ""),
    ]
    queue = list(responses)

    def fake_llm(cfg_, system_prompt, messages, tools, **kwargs):
        return queue.pop(0) if queue else ("没有更多脚本", [], "")

    def fake_execute(name, tool_input):
        return {"ok": True, "tool": name}

    sent = []

    def observe_fn(name, result):
        return {"reports": [{"id": "r1", "title": "阶段一", "note": "跑通"}]}

    def report_fn(reports):
        sent.extend(reports)

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        text, trace = cx.run_tool_loop(
            {}, "system", "做一个东西", [{"name": "dummy"}], fake_execute,
            max_steps=4, task_observe_fn=observe_fn, task_report_fn=report_fn)
    finally:
        cx.call_llm_with_tools = original
    assert len(trace) == 1, trace
    assert [r["id"] for r in sent] == ["r1"], sent
    assert "收尾" in text, text
    print("  [OK] 工具循环阶段汇报钩子：触发汇报且不中断")


def test_task_attach_requires_continuation():
    """活动任务只能被明确的续接消息挂上，无关闲聊不能被任务闸门拽走。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        task = tr.create_task(
            "整理 STM32 最小系统板 PCB 布线，导出 Gerber",
            session_id="s1", root=root,
            milestones=[{"id": "m1", "title": "布线"}],
            acceptance=[{"id": "a1", "type": "file_exists", "path": "g.zip"}])
        got, created = tr.attach_for_chat(
            "什么是野心家", session_id="s1", root=root)
        assert got is None and created is False, got
        got, created = tr.attach_for_chat("继续", session_id="s1", root=root)
        assert got and got["id"] == task["id"] and created is False, got
        got, _ = tr.attach_for_chat("PCB 布线弄完了吗", session_id="s1", root=root)
        assert got and got["id"] == task["id"], got
        assert tr.task_engaged(tr.get_task(task["id"], root=root)) is True
        auto = tr.create_task("自动建但还没拆计划", session_id="s2", root=root,
                              auto_created=True)
        assert tr.task_engaged(auto) is False
        turn_task = tr.create_task("本轮自己建的任务", session_id="s3", root=root,
                                   chat_task_id="q_turn_1")
        assert (tr.task_for_turn("s3", "q_turn_1", root=root) or {}).get("id") \
            == turn_task["id"]
        assert tr.task_for_turn("s3", "q_other", root=root) is None
        tr.cancel_task(task["id"], "测试结束", root=root)
        assert tr.task_engaged(tr.get_task(task["id"], root=root)) is False
        got, created = tr.attach_for_chat("继续", session_id="s1", root=root)
        assert got is None and created is False, got
        print("  [OK] 活动任务只挂续接消息，闲聊不挂，终态任务不挂")


if __name__ == "__main__":
    tests = [
        test_create_brief_and_persistence,
        test_milestone_and_completion_gate,
        test_checkpoint_resume_and_evidence,
        test_checkpoint_with_milestone_preserves_extras,
        test_watchdog_and_failure_strategy,
        test_command_acceptance_and_auto_attach,
        test_unplanned_verify_keeps_planning,
        test_task_attach_requires_continuation,
        test_plugin_tools_roundtrip,
        test_stage_reports,
        test_run_tool_loop_stage_report_hook,
        test_run_tool_loop_task_hooks,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"  [FAIL] {fn.__name__}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    print(f"{'全部测试通过 [OK]' if failed == 0 else f'{failed} 个测试失败'}")
    raise SystemExit(0 if failed == 0 else 1)
