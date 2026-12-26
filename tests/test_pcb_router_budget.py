#!/usr/bin/env python3
"""test_pcb_router_budget.py — 布线器位图/预算/进度/取消与插件 v2 封套测试

覆盖：
1) node_budget 耗尽 → reason=budget，继续布下一个网络；
2) deadline 到期 → reason=deadline，快速返回；
3) 任务取消 → 布线循环内很快抛 Aborted；
4) 进度回调：每网络开始/结束必发，长搜索按 5000 pop 发带 net/expanded/budget 的事件；
5) 位图 A* 与旧逻辑（HEAD 版本）抽样等价：路径长度一致；
6) 既有异网走线/过孔间距回放：新走线/过孔不贴近既有铜皮；
7) 插件层 pcb_route：资源锁、deadline/progress 透传、evidence、undo、partial/VERIFY_FAILED。
"""

import contextlib
import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "pcb_budget_router_test", str(VAULT_DIR / "cortexia_pcb_router.py"))
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

spec_ed = importlib.util.spec_from_file_location(
    "eda_tools_budget_test", str(VAULT_DIR / "plugins" / "eda" / "tools.py"))
ed = importlib.util.module_from_spec(spec_ed)
spec_ed.loader.exec_module(ed)

BOX = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}


def _pad(net, x, y, number="1", layer=1):
    return {"number": number, "net": net, "x": x, "y": y, "layer": layer,
            "pad": ["RECT", 20, 20]}


def _comp(designator, x, y, pad):
    return {"id": "c-" + designator, "designator": designator, "x": x, "y": y,
            "rotation": 0, "layer": 1,
            "bbox": {"minX": x - 30, "minY": y - 30, "maxX": x + 30, "maxY": y + 30},
            "pads": [pad]}


def _line(net, a, b, layer=1, w=8.0, lid=None):
    return {"id": lid or f"l-{net}-{a[0]}-{a[1]}-{b[0]}-{b[1]}", "net": net,
            "layer": layer, "a": list(a), "b": list(b), "w": w}


def _ring_data():
    """SIG 的目标焊盘被异网铜皮围死（只能耗尽预算），EASY 是普通可布通网络。"""
    return {
        "components": [
            _comp("U1", 120, 250, _pad("SIG", 120, 250)),
            _comp("U2", 860, 250, _pad("SIG", 860, 250)),
            _comp("U3", 150, 80, _pad("EASY", 150, 80)),
            _comp("U4", 350, 80, _pad("EASY", 350, 80)),
        ],
        "lines": [
            _line("WALL", (780, 170), (940, 170)),
            _line("WALL", (940, 170), (940, 330)),
            _line("WALL", (940, 330), (780, 330)),
            _line("WALL", (780, 330), (780, 170)),
        ],
        "vias": [], "silk": [],
    }


def _opts(**extra):
    opts = {"box": BOX, "grid": 5, "clearance": 4, "track": 8,
            "skip_nets": [], "keep_existing": True, "keepouts": [], "silk_boxes": []}
    opts.update(extra)
    return opts


def test_node_budget_exhausted_continues_next_net():
    data = _ring_data()
    opts = _opts(net_order=["SIG", "EASY"], node_budget=500, net_budget=100000)
    segs, vias, stats, pads, box = router._build_router(data, opts)
    assert stats["SIG"]["ok"] is False, stats
    assert stats["SIG"]["reason"] == "budget", stats["SIG"]
    assert stats["SIG"]["expanded"] <= 500, stats["SIG"]
    assert stats["EASY"]["ok"] is True and stats["EASY"]["edges"] >= 1, stats
    assert segs and all(s["net"] == "EASY" for s in segs), segs
    fails = router._failures_from_stats(stats)
    assert len(fails) == 1 and fails[0]["net"] == "SIG", fails
    assert fails[0]["reason"] == "budget" and fails[0]["expanded"] <= 500, fails
    assert set(fails[0]) == {"net", "reason", "expanded", "edges_remaining", "diagnosis"}, fails
    assert fails[0]["diagnosis"]["kind"] == "budget", fails
    print("  [OK] 节点预算耗尽判负并继续下一个网络")


def test_net_budget_exhausted():
    data = _ring_data()
    opts = _opts(nets=["SIG"], net_order=["SIG"], node_budget=5000, net_budget=300)
    _, _, stats, _, _ = router._build_router(data, opts)
    assert stats["SIG"]["reason"] == "budget", stats
    assert stats["SIG"]["expanded"] <= 300, stats
    print("  [OK] 单网络总预算耗尽")


def test_deadline_stops_search():
    data = _ring_data()
    opts = _opts(nets=["SIG"], net_order=["SIG"], node_budget=10_000_000,
                 allow_vias=False, deadline_at=time.time() + 0.12)
    t0 = time.time()
    _, _, stats, _, _ = router._build_router(data, opts)
    dt = time.time() - t0
    assert stats["SIG"]["ok"] is False and stats["SIG"]["reason"] == "deadline", stats
    assert dt < 2.0, dt
    # 已经过期的 deadline 立即判负
    opts2 = _opts(nets=["SIG", "EASY"], net_order=["SIG", "EASY"],
                  deadline_at=time.time() - 1.0)
    _, _, stats2, _, _ = router._build_router(data, opts2)
    assert all(s["reason"] == "deadline" for s in stats2.values()), stats2
    print("  [OK] deadline 到期快速返回")


def test_task_cancel_aborts_fast():
    import cortexia_abort as ab
    data = _ring_data()
    tid = "pcb-budget-cancel"
    ab.reset()
    ab.clear_task(tid)
    out = {}
    started = {"t": None}

    def on_progress(ev):
        if started["t"] is None:
            started["t"] = time.time()
            ab.abort_task(tid, source="任务取消")

    def worker():
        try:
            with router._task_scope(tid):
                router._build_router(data, _opts(nets=["SIG"], net_order=["SIG"],
                                                 node_budget=10_000_000,
                                                 progress=on_progress))
        except Exception as exc:  # noqa: BLE001
            out["exc"] = exc
            out["t"] = time.time()

    t0 = time.time()
    th = threading.Thread(target=worker)
    th.start()
    th.join(timeout=10)
    try:
        assert not th.is_alive(), "取消后布线线程未退出"
        assert isinstance(out.get("exc"), ab.Aborted), out
        assert "任务取消" in str(out["exc"])
        assert out["t"] - t0 < 1.5, out["t"] - t0
    finally:
        ab.clear_task(tid)
        ab.reset()
    print("  [OK] 任务取消在循环内快速中止")


def test_progress_events():
    events = []
    data = _ring_data()
    opts = _opts(net_order=["SIG", "EASY"], node_budget=8000, progress=events.append)
    _, _, stats, _, _ = router._build_router(data, opts)
    assert stats["SIG"]["reason"] == "budget", stats
    starts = [e for e in events if "开始布线 SIG" in e.get("message", "")]
    ends = [e for e in events if "完成 SIG" in e.get("message", "")]
    assert starts and starts[0].get("force") is True, events[:3]
    assert ends and ends[0].get("force") is True, events[-3:]
    searching = [e for e in events if e.get("detail", {}).get("net") == "SIG"
                 and int(e.get("detail", {}).get("expanded") or 0) >= 5000]
    assert searching, [e.get("detail") for e in events][:20]
    detail = max(searching, key=lambda e: e["detail"]["expanded"])["detail"]
    for k in ("net", "net_index", "net_total", "expanded", "budget"):
        assert k in detail, detail
    assert detail["budget"] == 8000, detail
    # 索引信息：SIG 第 1 个、共 2 个
    assert starts[0].get("current") == 1 and starts[0].get("total") == 2, starts[0]
    print("  [OK] 进度事件（开始/结束/长搜索）字段完整")


def test_bitmap_matches_old_logic_samples():
    """与旧版（HEAD）布线器同夹具抽样对比：连通性、边数、走线总长一致。"""
    fixtures = []

    barrier = {
        "components": [_comp("U1", 100, 200, _pad("SIG", 100, 200)),
                       _comp("U2", 700, 200, _pad("SIG", 700, 200))],
        "lines": [_line("WALL", (400, 0), (400, 160)),
                  _line("WALL", (400, 240), (400, 400))],
        "vias": [], "silk": [],
    }
    fixtures.append(("detour", barrier, {"minX": 0, "minY": 0, "maxX": 800, "maxY": 400},
                     600.0))
    via_detour = {
        "components": [_comp("U1", 150, 200, _pad("SIG", 150, 200)),
                       _comp("U2", 650, 200, _pad("SIG", 650, 200))],
        "lines": [],
        "vias": [{"id": "v1", "net": "OTHER", "x": 400, "y": 200, "dia": 24, "hole": 12}],
        "silk": [],
    }
    fixtures.append(("via_detour", via_detour, {"minX": 0, "minY": 0, "maxX": 800, "maxY": 400},
                     520.71))
    cross = {
        "components": [_comp("U1", 150, 150, _pad("NETA", 150, 150)),
                       _comp("U2", 650, 150, _pad("NETA", 650, 150)),
                       _comp("U3", 400, 80, _pad("NETB", 400, 80)),
                       _comp("U4", 400, 320, _pad("NETB", 400, 320))],
        "lines": [], "vias": [], "silk": [],
    }
    fixtures.append(("cross", cross, {"minX": 0, "minY": 0, "maxX": 800, "maxY": 400},
                     818.7))
    for name, data, box, expect_len in fixtures:
        opts = _opts(box=box, skip_nets=[])
        segs, vias, stats, _, _ = router._build_router(data, opts)
        assert all(s["ok"] for s in stats.values()), (name, stats)
        total = sum(router._dist(s["a"], s["b"]) for s in segs)
        assert abs(total - expect_len) < 0.5, (name, total, expect_len)
    print("  [OK] 位图 A* 与旧逻辑抽样结果一致")


def test_existing_copper_via_spacing_replay():
    # 顶面被整列既有异网走线封死，只能换层；既有异网过孔脏点必须避开
    data = {
        "components": [_comp("U1", 100, 200, _pad("SIG", 100, 200)),
                       _comp("U2", 500, 200, _pad("SIG", 500, 200))],
        "lines": [_line("WALL", (400, 25), (400, 375), layer=1)],
        "vias": [{"id": "v1", "net": "OTHER", "x": 370, "y": 200, "dia": 24, "hole": 12}],
        "silk": [],
    }
    box = {"minX": 0, "minY": 0, "maxX": 800, "maxY": 400}
    segs, vias, stats, _, _ = router._build_router(data, _opts(box=box, skip_nets=[]))
    assert stats["SIG"]["ok"] is True, stats
    assert vias, "封死顶面后应打过孔换层"
    min_via = 12.0 + 24.0 / 2.0 + 4.0  # 过孔半径 + 异网过孔半径 + 间距
    for v in vias:
        d = ((v["x"] - 370.0) ** 2 + (v["y"] - 200.0) ** 2) ** 0.5
        assert d >= min_via - 0.01, (v, d, min_via)
        # 异网走线间距：过孔半径 + 线半宽 + 间距
        assert router._seg_dist(v["x"], v["y"], (400, 25), (400, 375)) >= 12.0 + 4.0 + 4.0 - 0.01
    print("  [OK] 既有异网走线/过孔间距回放")


class _FakePcb:
    def __init__(self, route_result=None, audit=None, drc=None,
                 audit_raises=False):
        self.route_result = route_result or {
            "failed_nets": [], "failures": [], "segments": 3, "vias": 1,
            "routed_nets": ["SIG"]}
        self.audit = audit
        self.drc = drc
        self.audit_raises = audit_raises
        self.seen = {}
        self.audit_calls = 0
        self.drc_calls = 0

    def route_board(self, sid, **opts):
        self.seen = dict(opts)
        return dict(self.route_result)

    def audit_board(self, sid):
        self.audit_calls += 1
        if self.audit_raises:
            raise RuntimeError("audit boom")
        return self.audit if self.audit is not None else {
            "passed": True, "total": 2,
            "rules": [{"rule": "routing_complete", "ok": True},
                      {"rule": "pad_short", "ok": True}]}

    def _drc_summary(self, sid, limit=30):
        self.drc_calls += 1
        return self.drc if self.drc is not None else {
            "passed": True, "count": 0, "items": []}


class _Ctx:
    def __init__(self):
        self.vault_dir = "."
        self.task_id = ""
        self.deadline_at = time.time() + 60
        self.locked = None
        self.events = []

    def remaining_ms(self):
        return 60000

    @contextlib.contextmanager
    def lock(self, resource, mode="exclusive", timeout_s=5.0):
        self.locked = (resource, mode)
        yield "token"

    def progress(self, *args, **kwargs):
        self.events.append((args, kwargs))
        return True


def _run_plugin(fake, args=None, ctx=None):
    seen = {"backup": None}
    orig = (ed._ensure_pcb_active, ed._pcb_router, ed._pcb_autobackup)
    ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": {"uuid": "abc123"}}
    ed._pcb_router = lambda root: fake
    ed._pcb_autobackup = lambda root, pcb, act, sid, reason: (
        seen.__setitem__("backup", reason)
        or {"id": "s0042", "role": "history", "skipped": False, "baseline_id": "s0014"})
    try:
        r = ed.execute("pcb_route", dict({"session_id": "S1"}, **(args or {})),
                       ctx or _Ctx())
    finally:
        ed._ensure_pcb_active, ed._pcb_router, ed._pcb_autobackup = orig
    return r, seen


def test_plugin_success_evidence_undo_and_lock():
    fake = _FakePcb()
    ctx = _Ctx()
    r, seen = _run_plugin(fake, {}, ctx)
    assert r["ok"] is True, r
    meta = r["_meta"]
    assert meta["spec_version"] == 2 and meta["status"] == "success", meta
    assert ctx.locked and ctx.locked[0] == "pcb:abc123" and ctx.locked[1] == "exclusive", ctx.locked
    assert "deadline_at" in fake.seen and callable(fake.seen.get("progress")), fake.seen
    assert seen["backup"] == "pcb_route"
    assert meta["undo"]["token"] == "s0042" and meta["undo"]["restore_tool"] == "pcb_rollback", meta
    assert len(meta["evidence"]) == 2, meta["evidence"]
    assert all(e["ok"] for e in meta["evidence"]), meta["evidence"]
    # 进度回调取 router 事件里的 detail 字段转发给 ctx.progress
    fake.seen["progress"]({"phase": "route", "message": "布线 5V", "current": 1,
                           "total": 2, "force": True,
                           "detail": {"net": "SIG", "expanded": 10, "budget": 100}})
    assert ctx.events and ctx.events[-1][1].get("force") is True, ctx.events
    assert ctx.events[-1][1].get("net") == "SIG", ctx.events[-1]
    print("  [OK] 插件成功路径：锁/进度/deadline/证据/undo")


def test_plugin_partial_when_failed_nets():
    fake = _FakePcb(route_result={
        "failed_nets": ["5V"], "routed_nets": ["3V3"], "segments": 2, "vias": 0,
        "failures": [{"net": "5V", "reason": "budget", "expanded": 40000,
                      "edges_remaining": 1}],
    })
    ctx = _Ctx()
    r, _ = _run_plugin(fake, {}, ctx)
    assert r["ok"] is False, r
    assert r["error_code"] == "PARTIAL", r
    meta = r["_meta"]
    assert meta["status"] == "partial", meta
    assert "5V" in r["error"] and "budget" in r["error"], r["error"]
    assert meta["undo"]["token"] == "s0042", meta
    assert meta["evidence"] and all(e["ok"] for e in meta["evidence"]), meta["evidence"]
    assert meta["next_actions"], meta
    print("  [OK] 插件 failed_nets → partial + undo + next_actions")


def test_plugin_verify_failure_and_skip():
    bad_audit = {"passed": False, "total": 2,
                 "rules": [{"rule": "routing_complete", "ok": False,
                            "detail": "5V 未布通"},
                           {"rule": "pad_short", "ok": True}]}
    fake = _FakePcb(audit=bad_audit)
    r, _ = _run_plugin(fake, {}, _Ctx())
    assert r["ok"] is False and r["_meta"]["status"] == "partial", r
    assert r["error_code"] == "VERIFY_FAILED", r
    audit_ev = [e for e in r["_meta"]["evidence"] if e["source"] == "pcb_audit"][0]
    assert audit_ev["ok"] is False and "routing_complete" in audit_ev["summary"], audit_ev
    # verify=false 跳过审计/DRC
    fake2 = _FakePcb()
    r2, _ = _run_plugin(fake2, {"verify": False}, _Ctx())
    assert r2["ok"] is True and fake2.audit_calls == 0 and fake2.drc_calls == 0, r2
    assert any("verify=false" in w for w in r2["_meta"]["warnings"]), r2["_meta"]
    # 审计抛异常 → 验证不可用，不假装 success
    fake3 = _FakePcb(audit_raises=True)
    r3, _ = _run_plugin(fake3, {}, _Ctx())
    assert r3["ok"] is False and r3["_meta"]["status"] == "partial", r3
    assert r3["error_code"] == "PARTIAL", r3
    print("  [OK] 验证失败降级 partial / verify=false 跳过 / 审计不可用")


def test_route_failure_diagnosis():
    """失败分型：budget / 局部堵死 / 整板拥堵，别把局部堵死当预算问题。"""
    f = router._diagnose_route_failure
    assert f("budget", 120000, 1)["kind"] == "budget", f("budget", 120000, 1)
    assert f("unroutable", 14, 1)["kind"] == "local_blocked", f("unroutable", 14, 1)
    assert f("unroutable", 507906, 1)["kind"] == "congestion", f("unroutable", 507906, 1)
    assert f("unroutable", 1000, 1)["kind"] == "unroutable", f("unroutable", 1000, 1)
    assert "预算无效" in f("unroutable", 14, 1)["advice"] or "堵" in f("unroutable", 14, 1)["advice"]
    # _failures_from_stats 带上 diagnosis
    stats = {"X": {"ok": False, "pads": 2, "edges": 0, "reason": "unroutable",
                   "expanded": 20, "edges_remaining": 1}}
    fails = router._failures_from_stats(stats)
    assert fails[0]["diagnosis"]["kind"] == "local_blocked", fails
    print("  [OK] 布线失败分型（budget/局部堵死/整板拥堵）")


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
