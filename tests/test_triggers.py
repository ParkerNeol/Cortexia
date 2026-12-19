#!/usr/bin/env python3
"""test_triggers.py — 条件触发器测试

覆盖：脚本静态校验、受限执行、待批准门控、一次性触发、重复触发、
失败退避、路径逃逸拦截。

运行:
    python tests/test_triggers.py
"""

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_triggers as trig

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=CST)
CFG = {
    "enabled": True,
    "quiet_hours": ["00:00", "00:00"],
    "channels": {"desktop": True},
    "triggers": {"enabled": True, "timeout_seconds": 5, "max_per_tick": 5},
}


def _root(tails_n=2):
    root = Path(tempfile.mkdtemp())
    base = root / ".cortexia" / "chain_graph"
    base.mkdir(parents=True)
    heads = {f"h{i}": {} for i in range(tails_n)}
    tails = {f"t{i}": {} for i in range(tails_n)}
    (base / "heads.json").write_text(json.dumps(heads), encoding="utf-8")
    (base / "tails.json").write_text(json.dumps(tails), encoding="utf-8")
    (base / "head_to_tail.json").write_text(
        json.dumps({"h0": [f"t{i}" for i in range(tails_n)]}), encoding="utf-8")
    return root


def _outbox_items(root):
    directory = root / ".cortexia" / "proactive" / "outbox"
    return list(directory.glob("*.json")) if directory.exists() else []


def test_validation():
    good = 'def check(ctx):\n    return {"fire": False}\n'
    assert trig.validate_script(good)[0]
    bad_cases = [
        "import os\ndef check(ctx):\n    return {}\n",
        "import subprocess\ndef check(ctx):\n    return {}\n",
        "from socket import socket\ndef check(ctx):\n    return {}\n",
        'def check(ctx):\n    open("x")\n    return {}\n',
        'def check(ctx):\n    eval("1")\n    return {}\n',
        'def check(ctx):\n    return {"x": (1).__class__}\n',
        "def other(ctx):\n    return {}\n",
        "def check(ctx):\n    return {\n",
        "import json\n",
    ]
    for code in bad_cases:
        ok, _ = trig.validate_script(code)
        assert not ok, f"应拒绝: {code!r}"
    print("  [OK] 脚本校验\n")


def test_run_script():
    root = _root(2)
    trigger = {"code": 'def check(ctx):\n'
                       '    n = ctx.chain_stats()["tails_count"]\n'
                       '    return {"fire": n >= 2, "value": n}\n'}
    result = trig.run_script(trigger, root=root)
    assert result["ok"] and result["fire"] and result["value"] == 2, result

    trigger2 = {"code": 'def check(ctx):\n'
                        '    return {"fire": False, "value": 0}\n'}
    result2 = trig.run_script(trigger2, root=root)
    assert result2["ok"] and not result2["fire"], result2

    trigger3 = {"code": 'def check(ctx):\n    return 1 / 0\n'}
    result3 = trig.run_script(trigger3, root=root)
    assert not result3["ok"] and "ZeroDivisionError" in result3["error"], result3

    trigger4 = {"code": 'def check(ctx):\n'
                        '    return {"fire": True, "value": ctx.read_text("../x")}\n'}
    result4 = trig.run_script(trigger4, root=root)
    assert not result4["ok"], result4
    print("  [OK] 受限执行与路径拦截\n")


def test_timeout():
    root = _root(2)
    trigger = {"code": "def check(ctx):\n    while True:\n        pass\n"}
    result = trig.run_script(trigger, root=root, timeout=1)
    assert not result["ok"] and "超时" in result["error"], result
    print("  [OK] 超时中止\n")


def test_approval_and_once():
    root = _root(2)
    trigger = trig.add_trigger(
        "链尾到 2", 'def check(ctx):\n'
                    '    n = ctx.chain_stats()["tails_count"]\n'
                    '    return {"fire": n >= 2, "value": n}\n',
        "链尾已有 {value} 条", root=root)
    assert trigger["status"] == "pending"

    stats = trig.run(now=NOW, root=root, cfg=CFG)
    assert stats["active"] == 0 and stats["fired"] == 0, stats

    assert trig.approve_trigger(trigger["id"], root=root)
    stats = trig.run(now=NOW, root=root, cfg=CFG)
    assert stats["fired"] == 1, stats
    items = _outbox_items(root)
    assert len(items) == 1
    body = json.loads(items[0].read_text(encoding="utf-8"))["body"]
    assert "2" in body, body
    saved = trig.get_trigger(trigger["id"], root=root)
    assert saved["status"] == "done", saved

    stats = trig.run(now=NOW + timedelta(minutes=10), root=root, cfg=CFG)
    assert stats["fired"] == 0, stats
    print("  [OK] 待批准 / 一次性触发\n")


def test_recurring():
    root = _root(2)
    trigger = trig.add_trigger(
        "每天检查", 'def check(ctx):\n    return {"fire": True, "value": 1}\n',
        "命中 {value}", fire_once=False, interval_seconds=30,
        cooldown_seconds=0, root=root, status="active")
    stats = trig.run(now=NOW, root=root, cfg=CFG)
    assert stats["fired"] == 1, stats
    saved = trig.get_trigger(trigger["id"], root=root)
    assert saved["status"] == "active"

    stats = trig.run(now=NOW + timedelta(minutes=10), root=root, cfg=CFG)
    assert stats["fired"] == 0, "当天同一 dedupe key 不应重复入队"
    print("  [OK] 重复触发与当日去重\n")


def test_error_backoff():
    root = _root(2)
    trigger = trig.add_trigger(
        "坏脚本", "def check(ctx):\n    return 1 / 0\n", "",
        interval_seconds=30, root=root, status="active")
    for i in range(3):
        trig.run(now=NOW + timedelta(minutes=i), root=root, cfg=CFG)
    saved = trig.get_trigger(trigger["id"], root=root)
    assert saved["status"] == "disabled", saved
    assert saved["consecutive_errors"] >= 3, saved
    print("  [OK] 连续失败自动禁用\n")


def test_extract():
    root = _root(2)
    reply = json.dumps({
        "trigger": {
            "name": "链尾到 2",
            "message": "链尾已有 {value} 条",
            "code": 'def check(ctx):\n'
                    '    n = ctx.chain_stats()["tails_count"]\n'
                    '    return {"fire": n >= 2, "value": n}\n',
            "fire_once": True,
            "interval_seconds": 300,
        }
    }, ensure_ascii=False)
    made = trig.extract_and_create(
        "帮我盯着链尾数量，到 2 的时候提醒我", root=root,
        call_llm=lambda system, user: reply)
    assert made.get("created"), made
    assert made["created"]["status"] == "pending"

    bad = json.dumps({"trigger": {
        "name": "坏", "message": "x",
        "code": "import os\ndef check(ctx):\n    return {}\n",
    }}, ensure_ascii=False)
    made2 = trig.extract_and_create(
        "盯着文件变化提醒我", root=root,
        call_llm=lambda system, user: bad)
    assert not made2.get("created"), made2

    made3 = trig.extract_and_create(
        "今天下午三点开会", root=root,
        call_llm=lambda system, user: '{"trigger": null}')
    assert not made3.get("created"), made3
    print("  [OK] 聊天抽取与代码校验\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  条件触发器测试")
    print("=" * 50)
    test_validation()
    test_run_script()
    test_timeout()
    test_approval_and_once()
    test_recurring()
    test_error_backoff()
    test_extract()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
