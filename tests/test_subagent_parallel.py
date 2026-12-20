#!/usr/bin/env python3
"""test_subagent_parallel.py — 子代理并行测试

覆盖：
- normalize_tasks 兼容 task 字符串、tasks 数组和混合项
- 多个任务并发执行（总耗时明显小于串行），结果按输入顺序返回
- 单个子代理失败不影响其它子代理
- 超过 MAX_PARALLEL_TASKS 截断
"""

import sys
import threading
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_subagent as sub


def test_normalize_tasks():
    assert sub.normalize_tasks({"task": "读 A"}) == [
        {"task": "读 A", "max_steps": 12}
    ]
    items = sub.normalize_tasks({
        "tasks": [
            "任务一",
            {"task": "任务二", "max_steps": 5},
            {"task": "  "},
            {"task": "任务三"},
        ],
        "max_steps": 8,
    })
    assert [i["task"] for i in items] == ["任务一", "任务二", "任务三"]
    assert [i["max_steps"] for i in items] == [8, 5, 8]
    assert sub.normalize_tasks({"tasks": ["a"] * 20}).__len__() == sub.MAX_PARALLEL_TASKS
    assert sub.normalize_tasks({}) == []


def test_parallel_runs_concurrently_and_keeps_order():
    active = []
    peak = 0
    lock = threading.Lock()

    def fake_loop(cfg, system_prompt, user_prompt, tools, execute_tool,
                  max_steps=12, session_id="", on_event=None):
        nonlocal peak
        with lock:
            active.append(user_prompt)
            peak = max(peak, len(active))
        time.sleep(0.15)
        with lock:
            active.remove(user_prompt)
        return f"结论: {user_prompt}", [{}]

    items = [{"task": f"任务{i}", "max_steps": 12} for i in range(4)]
    started = time.monotonic()
    results = sub.run_subagents_parallel(
        items,
        cfg={},
        make_execute_tool=lambda: (lambda name, args: {"ok": True}),
        run_loop=fake_loop,
        max_workers=4,
    )
    elapsed = time.monotonic() - started
    assert peak >= 2, f"应当并发执行，实际峰值 {peak}"
    assert elapsed < 0.5, f"并发应远快于串行 ({elapsed:.2f}s)"
    assert [r["index"] for r in results] == [0, 1, 2, 3]
    assert [r["summary"] for r in results] == [f"结论: 任务{i}" for i in range(4)]
    assert all(r["ok"] for r in results)


def test_one_failure_does_not_block_others():
    def fake_loop(cfg, system_prompt, user_prompt, tools, execute_tool,
                  max_steps=12, session_id="", on_event=None):
        if user_prompt == "坏任务":
            raise RuntimeError("boom")
        return f"结果: {user_prompt}", [{}]

    results = sub.run_subagents_parallel(
        [{"task": "好任务1", "max_steps": 12}, {"task": "坏任务", "max_steps": 12},
         {"task": "好任务2", "max_steps": 12}],
        cfg={},
        make_execute_tool=lambda: (lambda name, args: {"ok": True}),
        run_loop=fake_loop,
    )
    assert results[0]["ok"] and results[2]["ok"]
    assert not results[1]["ok"] and "boom" in results[1]["error"]
    assert results[1]["task"] == "坏任务"


def test_events_carry_index():
    seen = []

    def fake_loop(cfg, system_prompt, user_prompt, tools, execute_tool,
                  max_steps=12, session_id="", on_event=None):
        if on_event:
            on_event({"type": "tool_start", "tool": "read_file",
                      "input": {"path": user_prompt}})
            on_event({"type": "tool_result", "tool": "read_file", "ok": True,
                      "preview": "ok"})
        return "done", [{}]

    def on_event(event, index):
        seen.append((index, event["type"], event.get("tool")))

    sub.run_subagents_parallel(
        [{"task": "任务A", "max_steps": 12}, {"task": "任务B", "max_steps": 12}],
        cfg={},
        make_execute_tool=lambda: (lambda name, args: {"ok": True}),
        run_loop=fake_loop,
        on_event=on_event,
    )
    assert {item[0] for item in seen} == {0, 1}
    assert {item[1] for item in seen} == {"tool_start", "tool_result"}


def test_single_task_path():
    def fake_loop(cfg, system_prompt, user_prompt, tools, execute_tool,
                  max_steps=12, session_id="", on_event=None):
        return "单任务结论", [{}]

    results = sub.run_subagents_parallel(
        [{"task": "单任务", "max_steps": 12}],
        cfg={},
        make_execute_tool=lambda: (lambda name, args: {"ok": True}),
        run_loop=fake_loop,
    )
    assert len(results) == 1 and results[0]["ok"] and results[0]["summary"] == "单任务结论"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  [OK] {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [FAIL] {fn.__name__}  {exc}")
    print("=" * 50)
    if failed:
        print(f"  {failed} 个测试失败")
        sys.exit(1)
    print("  全部测试通过 [OK]")
