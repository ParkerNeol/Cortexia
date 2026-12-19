#!/usr/bin/env python3
"""test_watch.py — 信息源聚合单元测试

运行:
    python tests/test_watch.py
"""

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_watch as w


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _now() -> datetime:
    return datetime(2026, 12, 8, 12, 0, tzinfo=ob.CST)


RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>AI 芯片新进展</title><link>https://example.com/a</link>
        <description>摘要 A</description><pubDate>Mon, 08 Dec 2026</pubDate></item>
  <item><title>无关的校园通知</title><link>https://example.com/b</link>
        <description>摘要 B</description></item>
</channel></rss>"""

RSS_WITH_EXTRA = RSS.replace(
    "</channel>",
    '<item><title>嵌入式系统课程</title><link>https://example.com/c</link>'
    '<description>摘要 C</description></item></channel>')

ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><title>Agent 论文</title>
    <link href="https://example.com/d"/>
    <summary>摘要 D</summary>
    <updated>2026-12-08T10:00:00Z</updated></entry>
</feed>"""

HTML = """<html><body>
<a href="/news/1">人工智能学术讲座通知</a>
<a href="https://example.com/x">登录</a>
<a href="/news/2">短</a>
<a href="/news/3">嵌入式竞赛报名</a>
</body></html>"""

STRUCTURED_HTML = """<html><body>
<a href="/2026/0912/c22276a401455/page.htm">
  <div class="date"><div class="year">2026-09</div><div class="day">13</div></div>
  <div class="tit fs20">推免工作办法</div>
  <div class="desc fs14">摘要文字</div>
</a>
<a href="/nav/list.htm"><div class="tit">招生信息</div></a>
</body></html>"""


def test_parse_rss_and_atom():
    items = w.parse_rss(RSS)
    assert len(items) == 2
    assert items[0]["title"] == "AI 芯片新进展"
    assert items[0]["url"] == "https://example.com/a"
    atom = w.parse_rss(ATOM)
    assert atom[0]["title"] == "Agent 论文"
    assert atom[0]["url"] == "https://example.com/d"
    print("  [OK] RSS/Atom 解析\n")


def test_parse_html_filters():
    items = w.parse_html(HTML, base_url="https://example.com/news/",
                         include="讲座|竞赛|智能", exclude="登录",
                         min_title_len=4)
    titles = [it["title"] for it in items]
    assert "人工智能学术讲座通知" in titles
    assert "嵌入式竞赛报名" in titles
    assert "登录" not in titles
    assert all(it["url"].startswith("http") for it in items)
    print("  [OK] HTML 链接过滤\n")


def test_parse_html_structured_fields():
    items = w.parse_html(STRUCTURED_HTML, base_url="https://yzb.example.edu.cn/",
                         min_title_len=4,
                         url_include=r"/c\d+a\d+/page\.htm")
    assert len(items) == 1
    assert items[0]["title"] == "推免工作办法"
    assert items[0]["summary"] == "摘要文字"
    assert items[0]["published"] == "2026-09-13"
    print("  [OK] 结构化字段提取\n")


def test_fair_pick_spreads_sources():
    entries = ([{"source_id": "a", "url": f"a{i}",
                 "collected_at": f"2026-12-08T10:0{i}:00"} for i in range(6)]
               + [{"source_id": "b", "url": "b0",
                   "collected_at": "2026-12-08T11:00:00"}])
    picked = w._fair_pick(entries, 4)
    assert len(picked) == 4
    assert {p["source_id"] for p in picked} == {"a", "b"}
    print("  [OK] 摘要按来源轮转\n")


def test_fingerprint_stable():
    a = w.fingerprint({"title": "AI  芯片", "url": "https://x/a"})
    b = w.fingerprint({"title": "ai 芯片", "url": "https://x/a"})
    assert a == b
    assert a != w.fingerprint({"title": "AI 芯片", "url": "https://x/b"})
    print("  [OK] 指纹去重\n")


def test_scan_and_digest():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["watch"]["digest_at"] = "18:30"
    state = w._empty_state()
    sources = [{
        "id": "demo", "name": "演示源", "type": "rss",
        "url": "https://example.com/feed", "interval_hours": 1,
        "topics": ["AI", "嵌入式"], "enabled": True,
    }]

    def fetch(url):
        return RSS

    def llm(system, user, tier="fast"):
        return json.dumps([{"id": 0, "summary": "一句话摘要"}])

    first = w.scan_sources(sources, state, now=now, root=root, cfg=cfg,
                           fetch=fetch, call_llm=llm)
    assert first["new"] == 2
    assert first["kept"] == 1
    assert len(state["sources"]["demo"]["pending"]) == 1

    second = w.scan_sources(sources, state, now=now, root=root, cfg=cfg,
                            fetch=fetch, call_llm=llm)
    assert second["skipped"] == 1

    later = now + timedelta(hours=2)

    def fetch_more(url):
        return RSS_WITH_EXTRA

    third = w.scan_sources(sources, state, now=later, root=root, cfg=cfg,
                           fetch=fetch_more, call_llm=llm)
    assert third["new"] == 1

    digest_time = datetime(2026, 12, 8, 18, 31, tzinfo=ob.CST)
    item = w.build_digest(state, now=digest_time, root=root, cfg=cfg)
    assert item and "演示源" in item["body"]
    pending = ob.pending_for("wecom", now=digest_time, root=root, cfg=cfg)
    assert len(pending) == 1 and pending[0]["kind"] == "digest"
    assert w.build_digest(state, now=digest_time, root=root, cfg=cfg) is None
    print("  [OK] 扫描、去重与摘要\n")


def test_llm_failure_falls_back_to_keywords():
    items = [
        {"title": "AI 芯片", "url": "https://x/1", "summary": ""},
        {"title": "食堂菜单", "url": "https://x/2", "summary": ""},
    ]

    def broken(system, user, tier="fast"):
        return "抱歉我不能"

    selected = w.score_items(items, ["AI"], "", call_llm=broken, max_items=5)
    assert [s["title"] for s in selected] == ["AI 芯片"]
    print("  [OK] LLM 失败关键词兜底\n")


def test_failed_source_muted_after_three_failures():
    root = _tmp()
    now = _now()
    cfg = ob.load_config(root)
    cfg["watch"]["default_interval_hours"] = 0
    state = w._empty_state()
    sources = [{"id": "bad", "name": "坏源", "type": "rss",
                "url": "https://example.com/bad", "interval_hours": 0,
                "enabled": True}]

    def fail(url):
        raise RuntimeError("网络错误")

    for i in range(3):
        w.scan_sources(sources, state, now=now + timedelta(minutes=i + 1),
                       root=root, cfg=cfg, fetch=fail, call_llm=lambda *a: "[]")
    assert state["sources"]["bad"]["muted_until"]

    blocked = w.scan_sources(sources, state, now=now + timedelta(minutes=10),
                             root=root, cfg=cfg, fetch=fail,
                             call_llm=lambda *a: "[]")
    assert blocked["skipped"] == 1
    print("  [OK] 失败源自动静音\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  信息聚合 — 单元测试")
    print("=" * 50)
    print()

    test_parse_rss_and_atom()
    test_parse_html_filters()
    test_parse_html_structured_fields()
    test_fair_pick_spreads_sources()
    test_fingerprint_stable()
    test_scan_and_digest()
    test_llm_failure_falls_back_to_keywords()
    test_failed_source_muted_after_three_failures()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
