#!/usr/bin/env python3
"""test_worker.py — 空闲后台工作者单元测试

覆盖：任务池/去重/领取/回收、空闲门控、信号生成、受限工具循环（mock LLM）、
草稿审阅/确认入链图、自动确认、会话注入、对话抽取、纯 HTTP 搜索解析。

运行:
    python tests/test_worker.py
"""

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_worker as w
import cortexia_websearch as ws
from cortexia_chain import ChainGraph, NOTE_SESSION_PREFIX


def _tmp() -> Path:
    root = Path(tempfile.mkdtemp())
    (root / ".cortexia").mkdir(parents=True, exist_ok=True)
    return root


def _now() -> datetime:
    return datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)


def _quiet_cfg(root: Path, **overrides) -> dict:
    cfg = w.load_worker_config(root)
    cfg.update({
        "enabled": True,
        "idle_minutes": 10,
        "desktop_idle_minutes": 5,
        "respect_quiet_hours": False,
        "max_battery_percent": 25,
        "max_cpu_percent": 85,
        "push_results": False,
    })
    cfg.update(overrides)
    return cfg


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def test_config_merge_and_save():
    root = _tmp()
    cfg = w.load_worker_config(root)
    assert cfg["enabled"] is True
    assert cfg["idle_minutes"] == 10
    assert cfg["auto_confirm"] is False

    saved = w.save_worker_config(
        {"enabled": False, "idle_minutes": "3", "auto_confirm": "true",
         "unknown_key": 123, "daily_token_budget": -5},
        root)
    assert saved["enabled"] is False
    assert saved["idle_minutes"] == 3
    assert saved["auto_confirm"] is True
    assert saved["daily_token_budget"] == 0
    assert "unknown_key" not in saved
    raw = json.loads((root / ".cortexia" / "proactive.json").read_text(encoding="utf-8"))
    assert raw["background_worker"]["enabled"] is False
    print("  [OK] 配置合并/保存/类型收敛\n")


# ---------------------------------------------------------------------------
# 任务池
# ---------------------------------------------------------------------------

def test_task_store_dedupe_and_claim():
    root = _tmp()
    now = _now()
    t_low, created1 = w.create_task(root, "整理笔记 A", "目标 A", source="manual",
                                    priority=40, now=now)
    assert created1 is True
    t_high, created2 = w.create_task(root, "调研主题 B", "目标 B", source="watch",
                                     priority=90, dedupe_key="watch:https://e.com/1",
                                     now=now)
    assert created2 is True
    # 同 dedupe_key 复用
    dup, created3 = w.create_task(root, "换个标题", "目标 B2", source="watch",
                                  dedupe_key="watch:https://e.com/1", now=now)
    assert created3 is False and dup["id"] == t_high["id"]
    # 空标题拒绝
    try:
        w.create_task(root, "   ", "x", now=now)
        raise AssertionError("空标题应报错")
    except ValueError:
        pass

    claimed = w.claim_next(root, now=now)
    assert claimed["id"] == t_high["id"]
    assert claimed["status"] == "running" and claimed["attempts"] == 1
    second = w.claim_next(root, now=now)
    assert second["id"] == t_low["id"]
    assert w.claim_next(root, now=now) is None

    # 卡死的 running 超时后退回 queued
    stale = w.load_task(root, t_high["id"])
    stale["claimed_at"] = ob.to_iso(now - timedelta(hours=2))
    w.save_task(stale, root)
    changed = w.requeue_stale(root, now=now, timeout_seconds=60)
    assert changed == 1
    back = w.load_task(root, t_high["id"])
    assert back["status"] == "queued" and back["attempts"] == 1
    print("  [OK] 任务创建/去重/优先级领取/超时回收\n")


def test_task_priority_bonus():
    root = _tmp()
    now = _now()
    state = w.load_state(root)
    state["source_scores"] = {"watch": 3, "idea": -2}
    w.save_state(state, root)
    (root / ".cortexia" / "proactive").mkdir(parents=True, exist_ok=True)
    (root / ".cortexia" / "proactive" / "watch_state.json").write_text(json.dumps({
        "sources": {"s1": {"pending": [{
            "title": "芯片进展", "url": "https://example.com/a",
            "summary": "摘要", "source_name": "某来源",
        }]}}
    }, ensure_ascii=False), encoding="utf-8")
    result = w.generate_tasks(root, now=now)
    assert result["generated"] == 1
    task = w.load_task(root, result["created"][0])
    assert task["source"] == "watch"
    assert task["priority"] == 55 + 9  # 基础 55 + 3*3
    print("  [OK] 来源反馈影响任务优先级\n")


# ---------------------------------------------------------------------------
# 空闲门控
# ---------------------------------------------------------------------------

def test_idle_gate():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root)
    state = w.load_state(root)
    outbox_cfg = {"quiet_hours": ["11:00", "13:00"], "enabled": True}

    # 最近聊过天 → recent_chat
    ob.mark_chat(now=now - timedelta(minutes=2), root=root)
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: {"active_jobs": 0},
        desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: {"cpu_percent": 5, "battery": {"percent": 90, "plugged": True}},
    )
    assert not gate["idle"] and "recent_chat" in gate["reasons"]

    # 超过阈值且其他条件都满足 → idle
    ob.mark_chat(now=now - timedelta(minutes=30), root=root)
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: {"active_jobs": 0},
        desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: {"cpu_percent": 5, "battery": {"percent": 90, "plugged": True}},
    )
    assert gate["idle"], gate

    # API 有活跃任务
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: {"active_jobs": 2},
        desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: None,
    )
    assert "api_busy" in gate["reasons"]

    # 桌面刚有输入
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: None,
        desktop_idle_probe=lambda: 20,
        resource_probe=lambda: None,
    )
    assert "desktop_active" in gate["reasons"]

    # 电量低且未插电 + CPU 忙
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: None,
        desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: {"cpu_percent": 99, "battery": {"percent": 10, "plugged": False}},
    )
    assert "low_battery" in gate["reasons"] and "cpu_busy" in gate["reasons"]

    # 静默时段
    cfg_quiet = dict(cfg, respect_quiet_hours=True)
    gate = w.check_idle(
        root, cfg=cfg_quiet, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: None, desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: None,
    )
    assert "quiet_hours" in gate["reasons"]

    # 窗口任务数 / 每日 token 预算
    budget_state = dict(state)
    budget_state["window"] = {
        "started_at": ob.to_iso(now - timedelta(minutes=5)),
        "tasks": cfg["max_tasks_per_window"], "minutes": 0.0,
    }
    budget_state["daily_usage"] = {now.strftime("%Y-%m-%d"): 999999}
    cfg_budget = dict(cfg, daily_token_budget=1000)
    gate = w.check_idle(
        root, cfg=cfg_budget, now=now, state=budget_state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: None, desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: None,
    )
    assert "window_tasks" in gate["reasons"]
    assert "daily_token_budget" in gate["reasons"]

    # 暂停
    state["paused"] = True
    gate = w.check_idle(
        root, cfg=cfg, now=now, state=state, outbox_cfg=outbox_cfg,
        activity_probe=lambda: None, desktop_idle_probe=lambda: 3600,
        resource_probe=lambda: None,
    )
    assert "paused" in gate["reasons"]
    print("  [OK] 空闲门控各分支\n")


# ---------------------------------------------------------------------------
# 信号生成
# ---------------------------------------------------------------------------

def test_generate_tasks_from_signals():
    root = _tmp()
    now = _now()
    (root / "待处理").mkdir(parents=True, exist_ok=True)
    (root / "待处理" / "资料.md").write_text("# 待整理\n\n内容", encoding="utf-8")
    (root / "知识").mkdir(parents=True, exist_ok=True)
    (root / "知识" / "缺元数据.md").write_text(
        "---\ntitle: 缺元数据\n---\n\n正文没有摘要和标签。\n", encoding="utf-8")
    (root / ".cortexia" / "proactive").mkdir(parents=True, exist_ok=True)
    (root / ".cortexia" / "proactive" / "watch_state.json").write_text(json.dumps({
        "sources": {"s1": {"pending": [{
            "title": "一条资讯", "url": "https://example.com/news",
            "summary": "摘要", "source_name": "测试源",
        }]}}
    }, ensure_ascii=False), encoding="utf-8")

    result = w.generate_tasks(root, now=now)
    assert result["generated"] >= 3, result
    titles = [w.load_task(root, tid)["title"] for tid in result["created"]]
    assert any("深挖资讯" in t for t in titles), titles
    assert any("整理待处理资料" in t for t in titles), titles
    assert any("补全笔记元数据" in t for t in titles), titles
    # 再扫一次不重复
    again = w.generate_tasks(root, now=now)
    assert again["generated"] == 0, again
    print("  [OK] 关注条目/待处理资料/笔记元数据信号生成与去重\n")


# ---------------------------------------------------------------------------
# 对话未决问题抽取
# ---------------------------------------------------------------------------

def test_capture_conversation_turn():
    root = _tmp()
    now = _now()
    calls = []

    def fake_llm(system_prompt, user_prompt):
        calls.append(user_prompt)
        return ('```json\n{"tasks": [{"title": "扩散模型架构对比", '
                '"question": "对比主流扩散模型架构的差异", "priority": 60, '
                '"kind": "research"}]}\n```')

    stats = w.capture_conversation_turn(
        "扩散模型现在有哪些架构上的区别？", "我不确定，需要查一下。",
        session_id="s1", call_llm=fake_llm, root=root, now=now)
    assert stats["created_count"] == 1, stats
    task = w.load_task(root, stats["created"][0])
    assert task["source"] == "conversation"
    assert task["source_ref"] == "session:s1"
    assert task["priority"] == 60
    assert "扩散模型" in task["title"]

    # 相同问题复用任务
    again = w.capture_conversation_turn(
        "扩散模型现在有哪些架构上的区别？", "再答一次。",
        session_id="s2", call_llm=fake_llm, root=root, now=now)
    assert again["created_count"] == 0 and again["skipped"]

    # 无任务 / 解析失败不崩
    empty = w.capture_conversation_turn(
        "好的谢谢", "不客气", call_llm=lambda s, u: '{"tasks": []}', root=root, now=now)
    assert empty["created_count"] == 0
    bad = w.capture_conversation_turn(
        "为什么天空是蓝色的？", "因为散射。", call_llm=lambda s, u: "not json", root=root, now=now)
    assert bad["created_count"] == 0
    print("  [OK] 对话未决问题抽取/去重/容错\n")


# ---------------------------------------------------------------------------
# 工具循环、草稿与确认
# ---------------------------------------------------------------------------

def _make_runner(saved_overrides=None, **tool_overrides):
    """模拟模型：先 search_memory / web_search / fetch_page，再 save_research_note。"""
    state = {"searched": False, "fetched": False, "saved": False}

    def loop_fn(agent_cfg, system_prompt, user_prompt, tools, execute_tool, budget):
        names = {t["name"] for t in tools}
        assert {"search_memory", "read_file", "web_search", "fetch_page",
                "save_research_note"} <= names, names
        trace = []

        mem = execute_tool("search_memory", {"query": "主题"})
        assert mem.get("ok") is True
        trace.append({"name": "search_memory", "result": mem})

        search_res = execute_tool("web_search", {"query": "测试主题"})
        assert search_res.get("ok") is True, search_res
        if search_res.get("results"):
            assert search_res["results"][0]["url"] == "https://example.com/a"
        trace.append({"name": "web_search", "result": search_res})

        page = execute_tool("fetch_page", {"url": "https://example.com/a"})
        assert page.get("ok") is True, page
        assert "正文" in page["text"]
        trace.append({"name": "fetch_page", "result": page})

        payload = {
            "title": "测试研究笔记",
            "summary": "这是一条测试结论。",
            "body": "## 结论\n\n测试正文包含依据。\n\n## 不确定\n\n暂无。",
            "tags": ["测试主题", "自动化"],
            "sources": ["https://example.com/a"],
            "confidence": "high",
        }
        payload.update(saved_overrides or {})
        saved = execute_tool("save_research_note", payload)
        assert saved.get("ok") is True, saved
        trace.append({"name": "save_research_note", "result": saved})
        return "已保存研究笔记。", trace

    return loop_fn


def _fake_search(query, max_results=5, root=None):
    return {
        "ok": True, "query": query, "provider": "fake",
        "results": [{"title": "示例页面", "url": "https://example.com/a",
                     "snippet": "摘要"}],
        "errors": [],
    }


def _fake_fetch(url, max_chars=6000, root=None):
    return {
        "ok": True, "url": url, "final_url": url, "status": 200,
        "title": "示例页面", "text": "这是网页正文，包含可用于研究的依据。" * 10,
        "chars": 200, "truncated": False, "content_type": "text/html",
    }


def test_run_task_draft_digest_accept():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root)
    task, _ = w.create_task(root, "测试主题调研", "查清测试主题", source="manual",
                            priority=70, now=now, cfg=cfg)
    claimed = w.claim_next(root, now=now)
    assert claimed["id"] == task["id"]

    outcome = w.run_task(
        root, claimed, cfg=cfg, agent_cfg={}, loop_fn=_make_runner(),
        search_fn=_fake_search, fetch_fn=_fake_fetch, now=now)
    assert outcome["status"] == "needs_review", outcome
    task = w.load_task(root, task["id"])
    result = task["result"]
    assert result["draft_path"].startswith("待处理/研究/"), result
    draft = root / result["draft_path"]
    assert draft.exists()
    text = draft.read_text(encoding="utf-8")
    assert "status: 待审" in text and "https://example.com/a" in text
    assert (root / result["path"]).exists()
    # 结果文件在 .cortexia 下（结果路径相对数据根）
    assert result["path"].startswith(".cortexia/proactive/worker/results/")
    # 默认不自动入链图
    cg = ChainGraph(root / ".cortexia" / "chain_graph")
    assert not cg.get_note_tail(result["draft_path"])

    # 会话注入只出现一次
    digest = w.digest_context(root, session_id="sess-1", now=now)
    assert "空闲时补充" in digest and "测试主题调研" in digest and "待审草稿" in digest
    assert w.digest_context(root, session_id="sess-1", now=now) == ""
    # 别的会话还能看到
    other = w.digest_context(root, session_id="sess-2", now=now)
    assert "测试主题调研" in other

    # 确认：移入 知识/研究/ 并挂链图
    accepted = w.accept_task(root, task["id"], now=now)
    assert accepted["ok"] is True, accepted
    assert accepted["note_path"].startswith("知识/研究/"), accepted
    assert not draft.exists()
    final_note = root / accepted["note_path"]
    assert final_note.exists()
    final_text = final_note.read_text(encoding="utf-8")
    assert "status: 已确认" in final_text
    task = w.load_task(root, task["id"])
    assert task["status"] == "done"
    assert task["result"]["draft_path"] == ""
    cg = ChainGraph(root / ".cortexia" / "chain_graph")
    tail_id = cg.get_note_tail(accepted["note_path"])
    assert tail_id, "确认后应挂入链图"
    tail = cg.tails[tail_id]
    assert tail.session_id == NOTE_SESSION_PREFIX + accepted["note_path"]
    assert "测试主题" in tail.title or tail.title == "测试研究笔记"

    state = w.load_state(root)
    assert state["source_scores"]["manual"] == 1
    print("  [OK] 受限工具循环 → 待审草稿 → 会话注入 → 确认入库挂链图\n")


def test_auto_confirm_rules_and_confidence():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root, auto_confirm=True, auto_confirm_min_sources=2)

    # 只有 1 个来源：不自动确认
    t1, _ = w.create_task(root, "单来源", "目标", source="manual", now=now, cfg=cfg)
    c1 = w.claim_next(root, now=now)
    out1 = w.run_task(root, c1, cfg=cfg, agent_cfg={}, loop_fn=_make_runner(),
                      search_fn=_fake_search, fetch_fn=_fake_fetch, now=now)
    assert out1["status"] == "needs_review", out1

    # 2 个来源 + high：自动确认进入 知识/研究/
    t2, _ = w.create_task(root, "双来源", "目标", source="manual", now=now, cfg=cfg)
    c2 = w.claim_next(root, now=now)
    runner = _make_runner({"sources": ["https://example.com/a", "https://example.com/b"]})
    out2 = w.run_task(root, c2, cfg=cfg, agent_cfg={}, loop_fn=runner,
                      search_fn=_fake_search, fetch_fn=_fake_fetch, now=now)
    assert out2["status"] == "done", out2
    t2 = w.load_task(root, t2["id"])
    assert t2["result"]["note_path"].startswith("知识/研究/"), t2["result"]
    assert t2["result"]["draft_path"] == ""
    cg = ChainGraph(root / ".cortexia" / "chain_graph")
    assert cg.get_note_tail(t2["result"]["note_path"])

    # research 任务没有来源：置信度降为 low，不自动确认
    cfg2 = _quiet_cfg(root, auto_confirm=True, auto_confirm_min_sources=1)
    t3, _ = w.create_task(root, "无来源调研", "目标", source="manual", now=now, cfg=cfg2)
    c3 = w.claim_next(root, now=now)

    def no_source_loop(agent_cfg, system_prompt, user_prompt, tools, execute_tool, budget):
        saved = execute_tool("save_research_note", {
            "title": "无来源笔记", "summary": "没有查到来源的结论。",
            "body": "正文。", "tags": ["测试"], "sources": [],
            "confidence": "high",
        })
        assert saved.get("ok") is True, saved
        return "已保存。", []

    out3 = w.run_task(root, c3, cfg=cfg2, agent_cfg={}, loop_fn=no_source_loop,
                      search_fn=lambda q, **kw: {"ok": True, "results": []},
                      fetch_fn=_fake_fetch, now=now)
    assert out3["status"] == "needs_review", out3
    t3 = w.load_task(root, t3["id"])
    assert t3["result"]["confidence"] == "low"
    print("  [OK] 自动确认门槛与无来源降级\n")


def test_dismiss_and_feedback():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root)
    task, _ = w.create_task(root, "丢弃测试", "目标", source="watch",
                            dedupe_key="watch:x", now=now, cfg=cfg)
    claimed = w.claim_next(root, now=now)
    w.run_task(root, claimed, cfg=cfg, agent_cfg={}, loop_fn=_make_runner(),
               search_fn=_fake_search, fetch_fn=_fake_fetch, now=now)
    task = w.load_task(root, task["id"])
    draft = root / task["result"]["draft_path"]
    assert draft.exists()

    fb = w.feedback_task(root, task["id"], "down", "不太相关")
    assert fb["ok"] is True and fb["source_score"] == -1
    state = w.load_state(root)
    assert state["source_scores"]["watch"] == -1

    dismissed = w.dismiss_task(root, task["id"], "过期", now=now)
    assert dismissed["ok"] is True
    task = w.load_task(root, task["id"])
    assert task["status"] == "cancelled"
    assert draft.exists(), "丢弃保留草稿文件供手动处理"
    assert w.load_state(root)["source_scores"]["watch"] == -2
    print("  [OK] 反馈调整来源权重与丢弃\n")


def test_run_once_preempt_and_budget():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root, push_results=False)
    task, _ = w.create_task(root, "让路测试", "目标", source="manual", now=now, cfg=cfg)

    def yielding_loop(agent_cfg, system_prompt, user_prompt, tools, execute_tool, budget):
        # 模拟用户刚发消息：工具调用返回 aborted
        result = execute_tool("search_memory", {"query": "主题"})
        assert result.get("aborted") is True, result
        return "被中断", []

    # 让 _user_returned 能识别：写入最新聊天时间
    ob.mark_chat(now=now, root=root)

    seen = {}

    def run_task_wrapper(*args, **kwargs):
        calling_task = args[1]
        seen["task_id"] = calling_task["id"]
        return w.run_task(*args, **kwargs)

    # force 跳过空闲门控，但工具循环里检测到用户回来了会让路
    out = w.run_once(
        root, now=now, cfg=cfg, force=True, generate=False,
        activity_probe=lambda: {"active_jobs": 0},
        desktop_idle_probe=lambda: 3600, resource_probe=lambda: None,
        run_task_fn=run_task_wrapper, loop_fn=yielding_loop,
        agent_cfg={}, search_fn=_fake_search, fetch_fn=_fake_fetch,
    )
    assert out.get("task"), out
    assert out["result"]["status"] == "yielded", out
    task = w.load_task(root, seen["task_id"])
    assert task["status"] == "queued"
    assert task["attempts"] == 0, "让路不消耗尝试次数"

    # 正常 run_once：空闲门控 + 执行 + 窗口累加
    ob.mark_chat(now=now - timedelta(hours=2), root=root)
    out2 = w.run_once(
        root, now=now, cfg=cfg, generate=False,
        activity_probe=lambda: {"active_jobs": 0},
        desktop_idle_probe=lambda: 3600, resource_probe=lambda: None,
        loop_fn=_make_runner(), agent_cfg={},
        search_fn=_fake_search, fetch_fn=_fake_fetch,
    )
    assert out2["idle"] is True and out2["result"]["status"] == "needs_review", out2
    state = w.load_state(root)
    assert state["window"]["tasks"] == 1
    assert state["last_task"]["status"] == "needs_review"

    # 门控不满足时不执行
    ob.mark_chat(now=now, root=root)
    out3 = w.run_once(
        root, now=now, cfg=cfg, generate=False,
        activity_probe=lambda: {"active_jobs": 0},
        desktop_idle_probe=lambda: 3600, resource_probe=lambda: None,
        loop_fn=_make_runner(), agent_cfg={},
        search_fn=_fake_search, fetch_fn=_fake_fetch,
    )
    assert out3["idle"] is False and out3["task"] is None, out3
    assert "recent_chat" in out3["reasons"]
    print("  [OK] run_once 空闲门控/用户让路/窗口预算\n")


def test_run_once_generation_timestamp_persists():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root)
    (root / "待处理").mkdir(parents=True, exist_ok=True)
    (root / "待处理" / "资料.md").write_text("# 资料\n\n内容", encoding="utf-8")
    out = w.run_once(
        root, now=now, cfg=cfg, generate=True,
        activity_probe=lambda: {"active_jobs": 1},
        desktop_idle_probe=lambda: 3600, resource_probe=lambda: None,
    )
    assert out["idle"] is False and out["reasons"] == ["api_busy"], out
    assert out["generated"]["generated"] >= 1, out
    state = w.load_state(root)
    assert state["last_generate_at"] == ob.to_iso(now), state
    # 间隔未到，下一次不重复扫描
    out2 = w.run_once(
        root, now=now + timedelta(minutes=1), cfg=cfg, generate=True,
        activity_probe=lambda: {"active_jobs": 1},
        desktop_idle_probe=lambda: 3600, resource_probe=lambda: None,
    )
    assert out2["generated"] is None, out2
    print("  [OK] run_once 保存扫描时间且遵守扫描间隔\n")


def test_outbox_research_push():
    root = _tmp()
    now = _now()
    cfg = _quiet_cfg(root, push_results=True)
    task, _ = w.create_task(root, "推送测试", "目标", source="manual", now=now, cfg=cfg)
    claimed = w.claim_next(root, now=now)
    w.run_task(root, claimed, cfg=cfg, agent_cfg={}, loop_fn=_make_runner(),
               search_fn=_fake_search, fetch_fn=_fake_fetch, now=now)
    ob_cfg = ob.load_config(root)
    assert ob_cfg["daily_caps"]["research"] == 2
    ledger = ob.load_ledger(root)
    assert f"research:{task['id']}" in (ledger.get("keys") or {})
    print("  [OK] 调研结果推送入 outbox（research 配额）\n")


# ---------------------------------------------------------------------------
# 纯 HTTP 搜索/抓页
# ---------------------------------------------------------------------------

BING_HTML = """<html><body>
<ol id="b_results">
<li class="b_algo"><h2><a href="https://example.com/a">示例标题 A</a></h2>
<p>示例摘要 A</p></li>
<li class="b_algo"><h2><a href="https://example.com/b">示例标题 B</a></h2>
<div class="b_caption"><p>示例摘要 B</p></div></li>
</ol></body></html>"""

DDG_HTML = """<html><body>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=x">结果 A</a>
  <a class="result__snippet">摘要 A</a>
</div></body></html>"""

BAIDU_HTML = """<html><body>
<div class="result c-container" mu="https://example.com/a">
  <h3><a href="https://www.baidu.com/link?url=abc">百度结果</a></h3>
  <div class="c-abstract">百度摘要</div>
</div></body></html>"""


def test_websearch_parsers_and_fetch():
    bing = ws._parse_bing(BING_HTML, 5)
    assert len(bing) == 2 and bing[0]["url"] == "https://example.com/a"
    assert bing[0]["title"] == "示例标题 A" and "示例摘要 A" in bing[0]["snippet"]

    ddg = ws._parse_duckduckgo(DDG_HTML, 5)
    assert len(ddg) == 1 and ddg[0]["url"] == "https://example.com/a"
    assert ddg[0]["title"] == "结果 A"

    baidu = ws._parse_baidu(BAIDU_HTML, 5)
    assert len(baidu) == 1 and baidu[0]["title"] == "百度结果"

    ok, _err = ws.validate_url("http://127.0.0.1/admin")
    assert ok is False
    ok, _err = ws.validate_url("http://192.168.1.1/")
    assert ok is False
    ok, err = ws.validate_url("ftp://example.com/a")
    assert ok is False

    page_html = "<html><head><title>页面标题</title></head><body><nav>导航</nav><main><h1>大标题</h1><p>第一段正文。</p><p>第二段正文。</p></main><script>evil()</script></body></html>"

    def fake_fetch(url, timeout=20):
        return {"text": page_html, "url": url, "status": 200,
                "content_type": "text/html; charset=utf-8"}

    page = ws.fetch_page("https://example.com/page", fetch=fake_fetch)
    assert page["ok"] is True
    assert page["title"] == "页面标题"
    assert "第一段正文" in page["text"] and "evil" not in page["text"]

    def fake_search_fetch(url, timeout=15, method="GET", data=None):
        if "bing" in url:
            return {"text": BING_HTML, "url": url, "status": 200}
        if "baidu" in url:
            return {"text": BAIDU_HTML, "url": url, "status": 200}
        return {"text": DDG_HTML, "url": url, "status": 200}

    result = ws.web_search("测试", max_results=5,
                           provider="bing,baidu,duckduckgo",
                           fetch=fake_search_fetch)
    assert result["ok"] is True and result["provider"] == "bing", result
    assert len(result["results"]) == 2
    print("  [OK] 搜索解析/URL 校验/抓页正文提取/多引擎回退\n")


def test_status_and_pause():
    root = _tmp()
    now = _now()
    w.create_task(root, "状态测试", "目标", source="manual", now=now)
    st = w.status(root, now=now)
    assert st["ok"] is True and st["counts"]["queued"] == 1
    assert st["queued"][0]["title"] == "状态测试"
    w.set_paused(True, root)
    assert w.status(root, now=now)["paused"] is True
    w.set_paused(False, root)
    assert w.status(root, now=now)["paused"] is False
    print("  [OK] 状态查询与暂停/恢复\n")


def main():
    test_config_merge_and_save()
    test_task_store_dedupe_and_claim()
    test_task_priority_bonus()
    test_idle_gate()
    test_generate_tasks_from_signals()
    test_capture_conversation_turn()
    test_run_task_draft_digest_accept()
    test_auto_confirm_rules_and_confidence()
    test_dismiss_and_feedback()
    test_run_once_preempt_and_budget()
    test_run_once_generation_timestamp_persists()
    test_outbox_research_push()
    test_websearch_parsers_and_fetch()
    test_status_and_pause()
    print("全部通过")


if __name__ == "__main__":
    main()
