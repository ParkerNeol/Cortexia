#!/usr/bin/env python3
"""test_brief.py — 精简版晨报单元测试

覆盖：空晨报不写、逾期/今日到期、昨天回顾、渲染格式。
不依赖真实数据，用临时目录。

运行:
    python tests/test_brief.py
"""

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_brief as cb


def _setup_vault(commitments: list[dict]) -> Path:
    tmp = Path(tempfile.mkdtemp())
    (tmp / "project" / "_sessions").mkdir(parents=True)
    (tmp / "project" / "_pending").mkdir(parents=True)
    (tmp / ".cortexia").mkdir()
    cb.VAULT_DIR = tmp
    cb.BRIEFS_DIR = tmp / ".cortexia" / "briefs"
    # 打桩 load_commitments，避免依赖真实数据
    cb._load_commitments = lambda: list(commitments)
    return tmp


def _write_session(tmp: Path, name: str, mtime: datetime, text: str) -> Path:
    path = tmp / "project" / "_sessions" / name
    path.write_text(text, encoding="utf-8")
    ts = mtime.timestamp()
    os.utime(path, (ts, ts))
    return path


def test_empty_no_write():
    """没有任何内容时不写 pending 文件。"""
    tmp = _setup_vault([])
    brief = cb.collect(datetime(2026, 11, 28))
    assert brief["empty"] is True
    assert cb.write_pending(brief) is None
    print("  [OK] 空晨报不写\n")


def test_overdue_and_due_today():
    """逾期和今日到期分开归类。"""
    _setup_vault([
        {"id": "c1", "text": "测腰围", "due": "2026-11-20", "status": "open"},
        {"id": "c2", "text": "交报告", "due": "2026-11-28", "status": "open"},
        {"id": "c3", "text": "已完成", "due": "2026-11-28", "status": "done"},
    ])

    brief = cb.collect(datetime(2026, 11, 28))
    keys = [s["key"] for s in brief["sections"]]
    assert "overdue" in keys
    assert "due_today" in keys
    assert "pending" not in keys and "stale" not in keys
    overdue = next(s for s in brief["sections"] if s["key"] == "overdue")
    due_today = next(s for s in brief["sections"] if s["key"] == "due_today")
    assert len(overdue["items"]) == 1 and overdue["items"][0]["text"] == "测腰围"
    assert len(due_today["items"]) == 1 and due_today["items"][0]["text"] == "交报告"
    print("  [OK] 逾期/今日到期分类\n")


def test_yesterday_recap():
    """昨天有会话时生成“昨天干了啥”。"""
    tmp = _setup_vault([
        {"id": "c1", "text": "交周报", "due": "2026-12-08",
         "status": "done", "done_at": "2026-12-08T18:00:00"},
    ])
    _write_session(
        tmp, "web_demo.log", datetime(2026, 12, 8, 22, 0),
        "### user [21:00:00]\n我们在做一个天气推送工具，用 Python 写。\n\n"
        "### assistant [21:00:30]\n可以先定数据源。\n")

    seen = {}

    def stub(system, user, tier="fast"):
        seen["prompt"] = user
        return json.dumps({"items": ["搭了天气推送工具", "和导师讨论了代码"]})

    brief = cb.collect(datetime(2026, 12, 9, 7, 30), call_llm=stub)
    keys = [s["key"] for s in brief["sections"]]
    assert "yesterday" in keys
    assert "pending" not in keys and "stale" not in keys
    section = next(s for s in brief["sections"] if s["key"] == "yesterday")
    assert section["title"] == "昨天干了啥"
    assert section["items"][0]["text"] == "搭了天气推送工具"
    assert "天气推送工具" in seen["prompt"]
    assert "交周报" in seen["prompt"]
    print("  [OK] 昨天回顾\n")


def test_yesterday_fallback():
    """LLM 失败时退回完成事项 + 首条用户消息。"""
    tmp = _setup_vault([
        {"id": "c1", "text": "交周报", "due": "2026-12-08",
         "status": "done", "done_at": "2026-12-08T18:00:00"},
    ])
    _write_session(
        tmp, "web_demo.log", datetime(2026, 12, 8, 22, 0),
        "### user [21:00:00]\n整理天气工具的数据源。\n")

    brief = cb.collect(datetime(2026, 12, 9, 7, 30),
                       call_llm=lambda *a, **k: "抱歉，我不能")
    section = next(s for s in brief["sections"] if s["key"] == "yesterday")
    texts = [item["text"] for item in section["items"]]
    assert "完成：交周报" in texts
    assert any("整理天气工具" in text for text in texts)
    print("  [OK] 回顾兜底\n")


def test_yesterday_window_excludes_old():
    """超过一天前的会话不进入晨报。"""
    tmp = _setup_vault([])
    _write_session(
        tmp, "old.log", datetime(2026, 12, 6, 22, 0),
        "### user [21:00:00]\n这是两天前的会话。\n")

    brief = cb.collect(datetime(2026, 12, 9, 7, 30),
                       call_llm=lambda *a, **k: (_ for _ in ()).throw(
                           AssertionError("不应调用 LLM")))
    assert brief["empty"] is True
    print("  [OK] 只回顾前一天\n")


def test_render_markdown():
    """渲染成企业微信 markdown。"""
    brief = {
        "date": "2026-11-28",
        "sections": [
            {"key": "yesterday", "title": "昨天干了啥",
             "items": [{"text": "搭了天气推送工具"}]},
            {"key": "overdue", "title": "逾期承诺",
             "items": [{"text": "测腰围", "due": "2026-11-20"}]},
        ],
    }
    md = cb.render_markdown(brief)
    assert "晨报 · 2026-11-28" in md
    assert "昨天干了啥" in md
    assert "搭了天气推送工具" in md
    assert "测腰围（2026-11-20）" in md
    print("  [OK] 渲染格式\n")


def test_write_pending():
    """有内容时写 pending 文件。"""
    tmp = _setup_vault([])
    brief = {
        "date": "2026-11-28",
        "sections": [{"key": "yesterday", "title": "昨天干了啥",
                      "items": [{"text": "测腰围"}]}],
        "empty": False,
    }
    out = cb.write_pending(brief)
    assert out is not None and out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["date"] == "2026-11-28"
    print("  [OK] 写 pending\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  精简版晨报 — 单元测试")
    print("=" * 50)
    print()

    test_empty_no_write()
    test_overdue_and_due_today()
    test_yesterday_recap()
    test_yesterday_fallback()
    test_yesterday_window_excludes_old()
    test_render_markdown()
    test_write_pending()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
