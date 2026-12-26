#!/usr/bin/env python3
"""test_experience.py — 工具失败经验层测试

覆盖：错误归一化、签名稳定性、参数键区分、历史失败附回、
成功事件对“已解决”的判定、文件损坏行容错。

运行:
    python tests/test_experience.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_experience as ce


def test_normalize():
    a = ce.normalize_error(
        "找不到文件 C:\\Users\\alice\\Desktop\\导出测试.md，编号 12345")
    b = ce.normalize_error(
        "找不到文件 D:\\data\\x.md，编号 98765")
    assert a == b, (a, b)
    assert "<path>" in a and "<n>" in a
    assert ce.normalize_error("") == "unknown"
    print("  [OK] 错误归一化")


def test_signature():
    args = {"session_id": "web_x", "from": "00:11"}
    e1 = "模块没有 export_session（会话 web_20261211）"
    e2 = "模块没有 export_session（会话 web_20261212）"
    assert ce.failure_signature("session_export", e1, args) == \
        ce.failure_signature("session_export", e2, args)
    # 工具名或参数键变了就不算同类
    assert ce.failure_signature("session_export", e1, args) != \
        ce.failure_signature("session_list", e1, args)
    assert ce.failure_signature("session_export", e1, args) != \
        ce.failure_signature("session_export", e1, {"other": 1})
    print("  [OK] 签名稳定性")


def test_attach_flow(tmp: Path):
    args = {"session_id": "web_1", "title": "测试"}
    first = ce.attach(
        "web_1", "session_export", args,
        {"error": "模块没有 export_session", "error_code": "INTERNAL"},
        root=tmp)
    assert "similar_failures" not in first
    assert first["error"] == "模块没有 export_session"

    second = ce.attach(
        "web_2", "session_export", args,
        {"error": "模块没有 export_session!", "error_code": "INTERNAL"},
        root=tmp)
    assert "similar_failures" in second, second
    assert len(second["similar_failures"]) == 1
    prior = second["similar_failures"][0]
    assert prior["tool"] == "session_export"
    assert prior["session"] == "web_1"
    assert prior["resolved_after"] is False
    assert "experience_hint" in second

    # 同工具成功一次，旧失败标记为之后已成功
    ce.attach("web_1", "session_export", args, {"ok": True}, root=tmp)
    third = ce.attach(
        "web_3", "session_export", args,
        {"error": "模块没有 export_session", "error_code": "INTERNAL"},
        root=tmp)
    assert any(item["resolved_after"] for item in third["similar_failures"])
    print("  [OK] 失败附回与解决判定")


def test_denied_not_recorded(tmp: Path):
    ce.attach("s", "write_file", {"path": "x"},
              {"error": "拒绝", "denied": True}, root=tmp)
    events = ce._load_events(ce._store_path(tmp))
    assert events == [], events
    print("  [OK] 拒绝/中止不记录")


def test_path_escape_recorded(tmp: Path):
    """越权路径（denied + error_code）是 agent 真实错误，要进经验库。"""
    ce.attach("s", "write_file", {"path": "../x"},
              {"error": "路径越界", "denied": True,
               "error_code": "PATH_ESCAPE"}, root=tmp)
    events = ce._load_events(ce._store_path(tmp))
    assert len(events) == 1, events
    assert events[0]["kind"] == "fail", events
    print("  [OK] 越权路径记入经验库")


def test_corrupt_line(tmp: Path):
    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{bad json\n" +
                    '{"kind":"fail","ts":"2026-12-11T01:00:00","tool":"x",'
                    '"signature":"abc","error":"boom","session":"s","args":{}}\n',
                    encoding="utf-8")
    events = ce._load_events(path)
    assert len(events) == 1
    print("  [OK] 损坏行容错")


def test_summary(tmp: Path):
    import json
    from datetime import datetime, timedelta
    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = (datetime.now() - timedelta(days=8)).isoformat(timespec="seconds")
    now_ts = datetime.now().isoformat(timespec="seconds")
    events = []
    for index in range(12):
        events.append({
            "kind": "fail", "ts": old if index < 2 else now_ts,
            "tool": "demo", "session": f"s{index}",
            "signature": f"sig{index % 3}", "error": "boom", "args": {},
        })
    path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8")
    stats = ce.summary(tmp, days=7)
    assert stats["fails"] == 10
    assert stats["signatures"] == 3
    assert stats["repeated"] == 3
    assert stats["span_days"] >= 7
    assert stats["ready"] is True

    # 数据不够时不该触发复盘
    thin_root = tmp / "thin"
    thin_path = ce._store_path(thin_root)
    thin_path.parent.mkdir(parents=True, exist_ok=True)
    thin_path.write_text(
        "\n".join(json.dumps({
            "kind": "fail", "ts": now_ts, "tool": "demo", "session": "x",
            "signature": "s", "error": "boom", "args": {},
        }, ensure_ascii=False) for _ in range(2)) + "\n",
        encoding="utf-8")
    thin = ce.summary(thin_root, days=7)
    assert thin["fails"] == 2 and thin["ready"] is False
    print("  [OK] 复盘阈值判定")


def test_rule_lifecycle(tmp: Path):
    """规则按会话级证据升级/降级，不再由单次调用决定。"""
    args = {"x": 1}
    signature = ce.failure_signature("demo", "boom", args)
    rule = {
        "id": "rule_test_1", "status": "candidate",
        "signatures": [signature], "tools": ["demo"],
        "trigger": "demo 工具报 boom",
        "check": "先确认参数结构",
        "action": "换一种参数调用",
        "verify": "调用返回 ok",
        "hits": 0, "successes": 0, "relapses": 0,
        "last_hit": "", "last_verified": "",
        "created": ce._now(), "updated": ce._now(),
    }
    ce.save_rules([rule], tmp)

    def success_session(session: str):
        ce.attach(session, "demo", args, {"error": "boom"}, root=tmp)
        ce.attach(session, "demo", args, {"ok": True}, root=tmp)

    def fail_session(session: str):
        ce.attach(session, "demo", args, {"error": "boom"}, root=tmp)
        ce.attach(session, "demo", args, {"error": "boom"}, root=tmp)

    first = ce.attach("s1", "demo", args, {"error": "boom"}, root=tmp)
    assert first["rule_hints"][0]["id"] == "rule_test_1"

    # 一个会话成功不足以升级
    success_session("s1")
    live = ce.load_rules(tmp)[0]
    assert live["status"] == "candidate", live
    assert live["successes"] == 1

    # 四个会话全成功仍不够：留一会话后证据不足
    for session in ("s2", "s3", "s4"):
        success_session(session)
    assert ce.load_rules(tmp)[0]["status"] == "candidate"

    # 第五个会话全成功，留一会话仍保持 active，才升级
    success_session("s5")
    live = ce.load_rules(tmp)[0]
    assert live["status"] == "active", live
    metrics = ce.rule_metrics(live)
    assert metrics["sessions"] == 5 and metrics["success_sessions"] == 5
    assert metrics["loso_flips"] == 0

    # 一个失败会话不会立刻打掉生效规则
    fail_session("s6")
    assert ce.load_rules(tmp)[0]["status"] == "active"

    # 三个失败会话后成功率降到 0.6，降回候选
    fail_session("s7")
    fail_session("s8")
    live = ce.load_rules(tmp)[0]
    assert live["status"] == "candidate", live
    assert ce.rule_metrics(live)["fail_sessions"] == 3

    # 失败占绝对多数时退役
    rule = ce.load_rules(tmp)[0]
    rule["status"] = "candidate"
    rule["session_outcomes"] = [
        {"session": f"r{index}", "outcome": "fail",
         "ts": f"2026-01-0{index + 1}T00:00:00"}
        for index in range(3)
    ]
    ce._apply_rule_status(rule)
    assert rule["status"] == "retired", rule
    print("  [OK] 会话级规则生命周期")


def test_rule_metrics_thresholds():
    def metrics(ok: int, fail: int) -> dict:
        items = [
            {"session": f"ok{i}", "outcome": "ok", "ts": f"2026-01-{i + 1:02d}"}
            for i in range(ok)
        ] + [
            {"session": f"fail{i}", "outcome": "fail",
             "ts": f"2026-02-{i + 1:02d}"}
            for i in range(fail)
        ]
        return ce.rule_metrics({"session_outcomes": items})

    four_ok = metrics(4, 0)
    assert four_ok["suggested"] == "active"
    assert four_ok["promotion_stable"] is False  # 去掉一个会话就不够 4 个

    five_ok = metrics(5, 0)
    assert five_ok["suggested"] == "active" and five_ok["promotion_stable"] is True

    assert metrics(3, 2)["suggested"] == "candidate"
    assert metrics(0, 3)["suggested"] == "retired"
    assert metrics(0, 0)["suggested"] == "candidate"
    print("  [OK] 会话级判据阈值")


def test_backfill_session_outcomes():
    events = [
        {"kind": "inject", "id": "i1", "rule": "r1", "session": "s1",
         "signature": "sig", "tool": "demo", "ts": "2026-01-01T00:00:00"},
        {"kind": "outcome", "inject": "i1", "rule": "r1", "outcome": "ok",
         "ts": "2026-01-01T00:01:00"},
        {"kind": "inject", "id": "i2", "rule": "r1", "session": "s2",
         "signature": "sig", "tool": "demo", "ts": "2026-01-02T00:00:00"},
        {"kind": "outcome", "inject": "i2", "rule": "r1", "outcome": "fail",
         "ts": "2026-01-02T00:01:00"},
    ]
    rule = {"id": "r1"}
    ce._backfill_session_outcomes(rule, events)
    assert len(rule["session_outcomes"]) == 2, rule
    assert {item["outcome"] for item in rule["session_outcomes"]} == {"ok", "fail"}
    print("  [OK] 旧规则会话历史回填")


def test_replay(tmp: Path):
    import json

    signature = "sig_replay"
    rules = [
        {"id": "rule_stable", "status": "active", "signatures": [signature],
         "tools": ["demo"]},
        {"id": "rule_single", "status": "active", "signatures": [signature],
         "tools": ["demo"]},
    ]
    ce.save_rules(rules, tmp)

    events = []
    for index in range(5):
        inject = f"inj_a{index}"
        events.append({
            "kind": "inject", "id": inject, "rule": "rule_stable",
            "signature": signature, "tool": "demo",
            "session": f"a{index}", "ts": f"2026-01-0{index + 1}T00:00:00",
        })
        events.append({
            "kind": "outcome", "inject": inject, "rule": "rule_stable",
            "outcome": "ok", "ts": f"2026-01-0{index + 1}T00:01:00",
        })
    events.append({
        "kind": "inject", "id": "inj_b0", "rule": "rule_single",
        "signature": signature, "tool": "demo",
        "session": "b0", "ts": "2026-01-01T00:00:00",
    })
    events.append({
        "kind": "outcome", "inject": "inj_b0", "rule": "rule_single",
        "outcome": "ok", "ts": "2026-01-01T00:01:00",
    })
    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8")

    result = ce.replay(tmp)
    by_id = {item["id"]: item for item in result["rules"]}
    assert by_id["rule_stable"]["new_simulated"] == "active", by_id["rule_stable"]
    assert by_id["rule_single"]["new_simulated"] == "candidate", by_id["rule_single"]
    assert "rule_single" in result["summary"]["would_demote"]
    print("  [OK] 旧/新判据离线回放")


def test_review(tmp: Path):
    import json
    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    signature = ce.failure_signature("demo", "boom", {"x": 1})
    events = [
        {"kind": "fail", "ts": ce._now(), "tool": "demo", "session": "s1",
         "signature": signature, "error": "boom", "args": {"x": "1"}},
        {"kind": "fail", "ts": ce._now(), "tool": "demo", "session": "s2",
         "signature": signature, "error": "boom", "args": {"x": "1"}},
    ]
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
                    encoding="utf-8")

    good = json.dumps({"rules": [{
        "signatures": [signature], "tools": ["demo"],
        "trigger": "demo 报 boom 且参数含 x",
        "check": "先确认 x 的类型",
        "action": "把 x 转成数字再调",
        "verify": "返回结果不含 error",
    }], "retire": []}, ensure_ascii=False)
    result = ce.review(tmp, force=True, call_llm=lambda system, user: good)
    assert result["new"] == 1, result
    rules = ce.load_rules(tmp)
    assert rules[0]["status"] == "candidate"
    assert rules[0]["signatures"] == [signature]

    # 没新失败时默认跳过
    skipped = ce.review(tmp, call_llm=lambda s, u: good)
    assert skipped.get("skipped") == "no_new_failures"

    # 格式不全的规则直接丢弃
    bad = json.dumps({"rules": [{
        "signatures": [signature], "tools": [],
        "trigger": "短", "check": "", "action": "x", "verify": "y",
    }]}, ensure_ascii=False)
    bad_result = ce.review(tmp, force=True,
                           call_llm=lambda system, user: bad)
    assert bad_result["new"] == 0 and bad_result["rules"]["candidate"] == 1

    # 编造的签名不算
    invented = json.dumps({"rules": [{
        "signatures": ["deadbeefdead"], "tools": ["demo"],
        "trigger": "编造签名", "check": "检查", "action": "执行", "verify": "验证",
    }]}, ensure_ascii=False)
    invented_result = ce.review(tmp, force=True,
                                call_llm=lambda system, user: invented)
    assert invented_result["new"] == 0

    # 淘汰已有规则
    rule_id = rules[0]["id"]
    retire = json.dumps({"rules": [], "retire": [rule_id]}, ensure_ascii=False)
    retired = ce.review(tmp, force=True, call_llm=lambda system, user: retire)
    assert retired["retired"] >= 1
    assert ce.load_rules(tmp)[0]["status"] == "retired"
    print("  [OK] 每日归纳与验证")


def test_experiment_sessions_filtered():
    """探测/评测会话（含连字符写法）不算真实使用，不能进经验库。"""
    for sid in ("eval-timeout", "eval-lock", "eval-external", "sess-1",
                "sess-prog", "probe_watch_1", "test_abort", "eval_write"):
        assert ce._is_experiment_session(sid), sid
    for sid in ("web_my3v4ref_eb7s", "wecom_ShiYe_20261218", "cli_10"):
        assert not ce._is_experiment_session(sid), sid
    print("  [OK] 实验会话过滤（含连字符前缀）")


def test_source_classification():
    cases = {"web_x": "real", "wecom_a": "real", "external:run1": "external",
             "eval-timeout": "eval", "sess-1": "test", "probe_watch_1": "probe",
             "subagent_3": "subagent", "": "unknown"}
    for sid, exp in cases.items():
        assert ce.classify_source(sid) == exp, (sid, ce.classify_source(sid))
    assert ce.event_source({"session": "eval-x"}) == "eval"
    assert ce.event_source({"source": "real", "session": "eval-x"}) == "real"
    assert ce._event_is_real({"session": "web_1"})
    assert not ce._event_is_real({"session": "eval_1"})
    print("  [OK] 来源归类")


def test_signature_finer():
    assert ce.failure_signature("t", "err x", {"a": 1}, "E1") != \
        ce.failure_signature("t", "err x", {"a": 1}, "E2")
    c = ce.failure_signature("read_file",
                             "文件不存在：.spill/s/pcb_query-deadbeef.txt", {"path": 1})
    d = ce.failure_signature("read_file",
                             "文件不存在：.spill/s/read_file-deadbeef.txt", {"path": 1})
    assert c != d, (c, d)
    assert ce.error_feature("x pcb_query-abcdef12.txt") == "pcb_query"
    print("  [OK] 签名细分（error_code / 路径族）")


def test_gap_auto_resolve(tmp: Path):
    ce.record_missing_capability(
        "当前会话未加载 EDA 插件，缺少 eda_status / eda_invoke 工具", "web_1", root=tmp)
    gaps = ce.load_gaps(tmp)
    assert len(gaps) == 1 and "eda_status" in gaps[0]["tools"], gaps
    assert gaps[0]["status"] == "open"
    ce._resolve_gaps_for_tool("eda_status", root=tmp)
    assert ce.load_gaps(tmp)[0]["status"] == "resolved"
    # 换种措辞但工具集有交集，仍并到同一条
    ce.record_missing_capability("缺少 eda_invoke 等工具", "web_2", root=tmp)
    assert len(ce.load_gaps(tmp)) == 1
    print("  [OK] 能力缺口按工具归一并可自动恢复")


def test_repair_closure(tmp: Path):
    ce.save_rules([{
        "id": "rule_x", "status": "candidate", "signatures": ["sig1"],
        "tools": ["read_file"], "trigger": "文件不存在时", "check": "看目录",
        "action": "换实际文件名", "verify": "读取成功",
        "hits": 5, "successes": 0, "relapses": 3,
    }], tmp)
    written = ce.export_repair_tickets(tmp, threshold=3)
    assert written, "应生成修复清单"
    text = Path(written[0]).read_text(encoding="utf-8")
    assert "cortexia_workspace_tools.py" in text and "回归测试桩" in text
    stubs = list((ce._repair_dir(tmp) / "stubs").glob("*.py"))
    assert stubs, "应生成测试桩"
    print("  [OK] 修复候选与回归测试桩")


def test_low_efficiency(tmp: Path):
    ce.record_low_efficiency("stall", "连续14步无进展", "web_1",
                             tool="pcb_route", root=tmp)
    ce.record_low_efficiency("stall", "eval 噪声", "eval-1", root=tmp)
    sigs = [e for e in ce._load_events(ce._store_path(tmp))
            if e.get("kind") == "signal"]
    assert len(sigs) == 1 and sigs[0]["category"] == "stall", sigs
    summ = ce.summary(tmp, days=7)
    assert summ["signals"] == 1 and summ["signal_categories"].get("stall") == 1, summ
    print("  [OK] 低效信号记录与统计")


def test_migrate(tmp: Path):
    import json as _j
    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = ce.failure_signature("t", "boom", {"a": 1})  # 无 error_code 的旧签名
    path.write_text(_j.dumps({
        "kind": "fail", "ts": ce._now(), "tool": "t", "session": "web_1",
        "source": "real", "signature": old, "error_code": "INTERNAL",
        "error": "boom", "args_keys": ["a"], "args": {"a": 1},
    }) + "\n", encoding="utf-8")
    ce.save_rules([{"id": "r", "status": "candidate", "signatures": [old],
                    "tools": ["t"], "trigger": "x", "check": "x",
                    "action": "x", "verify": "x"}], tmp)
    res = ce.migrate_signatures(tmp)
    assert res["events"] == 1 and res["rules"] == 1, res
    new = ce._load_events(ce._store_path(tmp))[0]["signature"]
    assert new != old
    assert ce.load_rules(tmp)[0]["signatures"] == [new]
    print("  [OK] 签名迁移与规则同步")


def test_audit_and_prune(tmp: Path):
    import json as _j

    def ev(**kw):
        return _j.dumps(kw, ensure_ascii=False)

    path = ce._store_path(tmp)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        ev(kind="fail", ts="2026-01-01T00:00:00", tool="t", session="web_1",
           source="real", signature="sigA", error="boom", args_keys=["a"], args={"a": 1}),
        ev(kind="fail", ts="2026-01-01T00:01:00", tool="t", session="web_1",
           source="real", signature="sigA", error="boom", args_keys=["a"], args={"a": 1}),
        ev(kind="fail", ts="2026-01-01T00:02:00", tool="t", session="web_1",
           source="real", signature="sigB", error="x", args_keys=[], args={}),
        ev(kind="fail", ts="2026-01-01T00:03:00", tool="t", session="web_1",
           source="real", signature="sigC", error="y", args_keys=[], args={}),
        ev(kind="fail", ts="2026-01-01T00:04:00", tool="t", session="eval-x",
           source="eval", signature="sigD", error="z", args_keys=[], args={}),
        ev(kind="ok", ts="2026-01-01T00:05:00", tool="eda_status",
           session="web_1", source="real"),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ce.save_rules([{"id": "r_bad", "status": "candidate", "signatures": ["sigA"],
                    "tools": ["t"], "trigger": "注意", "check": "注意",
                    "action": "注意", "verify": "注意"}], tmp)
    ce.save_gaps([
        {"id": "gap_x", "type": "tool_missing", "capability": "缺 eda_status",
         "detail": "x", "error_kind": "no_tool", "tools": ["eda_status"],
         "status": "open", "blocked_calls": 1, "first_seen": ce._now(),
         "last_seen": ce._now(), "workaround": "", "evidence": []},
        {"id": "gap_old", "type": "tool_missing", "capability": "old",
         "detail": "old", "error_kind": "no_tool", "tools": [],
         "status": "resolved", "resolved_at": "2020-01-01T00:00:00",
         "blocked_calls": 1, "first_seen": "2020-01-01T00:00:00",
         "last_seen": "2020-01-01T00:00:00", "workaround": "", "evidence": []},
    ], tmp)

    rep = ce.audit(tmp)
    kinds = {f["kind"] for f in rep["findings"]}
    assert "empty_rule_text" in kinds, kinds
    assert "false_positive_gap" in kinds, kinds
    assert "non_real_residue" in kinds, kinds
    assert rep["verdict"] == "dirty", rep["verdict"]

    pruned = ce.prune(tmp)
    assert pruned["events"] == 1, pruned
    assert pruned["gaps"] == 1, pruned
    assert ce.audit(tmp)["scale"]["events"] == 5
    # health-check 摘要格式
    import cortexia_health as health
    assert "[经验库]" in health.format_experience_audit(rep)
    print("  [OK] 经验库体检与清理")


if __name__ == "__main__":
    print("=" * 50)
    print()
    test_normalize()
    test_signature()
    with tempfile.TemporaryDirectory() as tmp:
        test_attach_flow(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_summary(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_rule_lifecycle(Path(tmp))
    test_rule_metrics_thresholds()
    test_backfill_session_outcomes()
    test_experiment_sessions_filtered()
    test_source_classification()
    test_signature_finer()
    with tempfile.TemporaryDirectory() as tmp:
        test_gap_auto_resolve(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_repair_closure(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_low_efficiency(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_migrate(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_audit_and_prune(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_replay(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_review(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_denied_not_recorded(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_path_escape_recorded(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_corrupt_line(Path(tmp))
    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
