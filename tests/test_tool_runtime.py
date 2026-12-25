#!/usr/bin/env python3
"""test_tool_runtime.py — 工具运行时 v2（Phase 0）测试

覆盖：旧结果 normalize、封套 ok/status 一致性、错误码表、资源锁、
超时/预算/取消、进度事件与节流、账本脱敏与轮转、插件 manifest v2 校验、
tool check 静态检查、tool_api 元数据。

运行:
    python tests/test_tool_runtime.py
"""

import importlib.util
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_abort as ab
import cortexia_plugins as cp
import cortexia_tool_api as tool_api
import cortexia_tool_runtime as rt
from cortexia_permissions import ToolPermission
from cortexia_workspace import Workspace
from cortexia_workspace_tools import WorkspaceToolContext

_META = rt.META_KEY


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _tool(name, risk="normal", **meta):
    decl = {
        "name": name,
        "description": f"测试工具 {name}",
        "input_schema": {"type": "object", "properties": {}},
        "risk": risk,
    }
    decl.update(meta)
    return decl


_RT_TOOLS = [
    _tool("t_progress", effect="read", progress=True, idempotent=True, limits={"nodes": 9}),
    _tool("t_slow_coop", effect="write", progress=True, timeout_ms=5000,
          verify={"kind": "self"}),
    _tool("t_slow_block", effect="read", timeout_ms=5000, idempotent=True),
    _tool("t_abort", effect="read", idempotent=True),
    _tool("t_run_cancel", effect="read", idempotent=True),
    _tool("t_budget", effect="read", idempotent=True, limits={"nodes": 5}),
    _tool("t_partial", risk="high", effect="write", progress=True, verify={"kind": "self"}),
    _tool("t_throw", effect="read", idempotent=True),
    _tool("t_v2_ok", effect="write", idempotent=True, verify={"kind": "self"},
          undo={"kind": "snapshot", "provider": "test", "restore_tool": "pcb_rollback"}),
    _tool("t_lock", effect="write", verify={"kind": "self"}, resource="pcb:test"),
    _tool("t_pause", effect="read", idempotent=True, timeout_ms=5000),
    _tool("t_nondict", effect="read", idempotent=True),
    _tool("t_bad_verify", risk="high", effect="write", verify={"kind": "none"}),
    _tool("t_over_limit", effect="write", verify={"kind": "self"}, timeout_ms=700000),
]

_RT_BODY = r'''
import time
import cortexia_tool_runtime as rt


def execute(tool_name, args, ctx):
    args = args or {}
    if tool_name == "t_progress":
        a = ctx.progress("route", "开始", 0, 10)
        b = ctx.progress("route", "同阶段节流", 1, 10)
        snap = ctx.registry.snapshot()
        c = ctx.progress("done", "完成", 10, 10)
        return {
            "ok": True,
            "flags": [a, b, c],
            "snap": snap,
            "run_id": ctx.run_id,
            "timeout_ms": ctx.timeout_ms,
            "remaining": ctx.remaining_ms(),
            "deadline": ctx.deadline_at,
        }
    if tool_name == "t_slow_coop":
        for i in range(400):
            ctx.check_abort()
            ctx.progress("route", "step %d" % i, i, 400, force=True)
            time.sleep(0.01)
        return {"ok": True, "done": True}
    if tool_name == "t_slow_block":
        time.sleep(0.25)
        return {"ok": True, "slept": True}
    if tool_name == "t_abort":
        for _ in range(200):
            ctx.check_abort()
            time.sleep(0.01)
        return {"ok": True, "done": True}
    if tool_name == "t_run_cancel":
        ctx.registry.cancel(ctx.run_id, source="测试取消")
        ctx.check_abort()
        return {"ok": True, "aborted": False}
    if tool_name == "t_budget":
        counter = ctx.budget("nodes")
        used = []
        for _ in range(10):
            used.append(counter.tick())
        return {"ok": True, "used": used}
    if tool_name == "t_partial":
        return rt.partial_result(
            "布通 15/18 个网络",
            data={"failed_nets": ["5V", "3V3"]},
            next_actions=["缩小 5V 线宽或换层"],
            evidence=[{"kind": "audit", "source": "pcb_audit", "ok": False,
                       "summary": "routing_complete=false"}],
        )
    if tool_name == "t_throw":
        raise RuntimeError("boom")
    if tool_name == "t_v2_ok":
        ctx.add_artifact("workspace/out.bin", kind="file", bytes=12)
        ctx.log("t_v2_ok 完成")
        return rt.ok_result(
            {"written": 12},
            summary="写了 12 字节",
            evidence=[{"kind": "readback", "source": "self", "ok": True,
                       "summary": "回读一致"}],
            undo={"available": True, "kind": "snapshot", "token": "s1",
                  "restore_tool": "pcb_rollback"},
        )
    if tool_name == "t_lock":
        key = str(args.get("key") or "res:test")
        timeout = float(args.get("lock_timeout") or 5.0)
        with ctx.lock(key, timeout_s=timeout) as tok:
            return {"ok": True, "locked": key}
    if tool_name == "t_pause":
        time.sleep(0.01)
        return {"ok": True, "paused": True}
    if tool_name == "t_nondict":
        return "not a dict"
    return {"error": "unknown test tool"}
'''


def _make_plugin(root: Path, name: str, tools: list, body: str) -> Path:
    plugin_dir = root / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "description": "运行时测试插件",
        "enabled": True,
        "tools": tools,
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (plugin_dir / "tools.py").write_text(body, encoding="utf-8")
    return plugin_dir


def _setup_rt(body: str = _RT_BODY, tools: list | None = None):
    tmp = Path(tempfile.mkdtemp(prefix="cx_rt_"))
    _make_plugin(tmp, "rt", tools if tools is not None else _RT_TOOLS, body)
    original = cp.PLUGIN_ROOTS
    cp.PLUGIN_ROOTS = (tmp,)
    return tmp, original


def _ctx(tmp: Path, *, permission: ToolPermission | None = None, **kwargs):
    if permission is None:
        permission = ToolPermission("trust", approver=lambda *a: "once")
    return WorkspaceToolContext(
        tmp, permission, workspace=Workspace(tmp), **kwargs)


# ---------------------------------------------------------------------------
# normalize / 封套
# ---------------------------------------------------------------------------


def test_normalize_legacy_shapes():
    r = rt.normalize_result({"error": "找不到文件"}, tool="read_file", duration_ms=12)
    assert r["ok"] is False and r["error_code"] == "INTERNAL", r
    meta = r[_META]
    assert meta["spec_version"] == 1 and meta["status"] == "failed", meta
    assert meta["error"] == {"category": "internal", "retryable": False,
                             "reason": "找不到文件"}, meta
    assert meta["duration_ms"] == 12 and meta["run_id"] == ""

    ok = rt.normalize_result({"ok": True, "tool": "demo_read"}, tool="demo_read")
    assert ok[_META]["status"] == "success" and ok["ok"] is True
    assert "error" not in ok

    biz = rt.normalize_result({"content": "hi", "entries": []}, tool="read_file")
    assert biz[_META]["status"] == "success"
    assert "ok" not in biz  # 旧工具顶层字段不动
    assert biz["content"] == "hi"

    aborted = rt.normalize_result({"error": "用户中止了操作", "aborted": True}, tool="x")
    assert aborted[_META]["status"] == "aborted"
    assert aborted["error_code"] == "ABORTED" and aborted["aborted"] is True
    assert aborted[_META]["error"]["category"] == "control"

    denied = rt.normalize_result({"error": "拒绝", "denied": True, "error_code": "DENIED"}, tool="x")
    assert denied[_META]["status"] == "failed" and denied["error_code"] == "DENIED"
    assert denied[_META]["error"]["category"] == "permission"

    timed = rt.normalize_result({"error": "超时", "error_code": "TIMEOUT"}, tool="x")
    assert timed[_META]["status"] == "timeout" and timed["ok"] is False
    assert timed[_META]["error"]["category"] == "control"
    assert timed[_META]["error"]["retryable"] is True

    partial = rt.normalize_result(
        rt.partial_result("只做了一半", data={"x": 1}), tool="x", run_id="tr_x",
        duration_ms=5, ctx_artifacts=[{"kind": "file", "path": "a"}])
    assert partial["ok"] is False and partial["error_code"] == "PARTIAL"
    assert partial["x"] == 1 and partial["_meta"]["spec_version"] == 2
    assert partial["_meta"]["run_id"] == "tr_x"
    assert partial["_meta"]["artifacts"] == [{"kind": "file", "path": "a"}]
    assert partial["_meta"]["error"]["category"] == "quality"

    bad = rt.normalize_result("oops", tool="x")
    assert bad[_META]["status"] == "failed" and "非 dict" in bad["error"]

    empty = rt.normalize_result(None, tool="x")
    assert empty[_META]["status"] == "failed" and "空结果" in empty["error"]


def test_ok_fail_helpers():
    ok = rt.ok_result({"a": 1}, summary="s", evidence=[{"ok": True}],
                      undo={"available": True, "token": "t1"}, warnings=["w"])
    meta = ok[_META]
    assert ok["ok"] is True and ok["a"] == 1
    assert meta["spec_version"] == 2 and meta["status"] == "success"
    assert meta["summary"] == "s" and meta["warnings"] == ["w"]
    assert meta["undo"]["token"] == "t1" and meta["evidence"] == [{"ok": True}]

    f = rt.fail_result("BUSY", "资源被占用", hint="稍后重试", detail="holder=r1")
    assert f["ok"] is False and f["error_code"] == "BUSY"
    assert "稍后重试" in f["error"]
    assert f[_META]["error"] == {"category": "concurrency", "retryable": True,
                                 "reason": "holder=r1"}
    assert f[_META]["status"] == "failed"


def test_error_table():
    allowed = {"input", "permission", "control", "concurrency", "external",
               "quality", "internal"}
    required = {"INVALID_ARG", "NOT_FOUND", "EXISTS", "AMBIGUOUS", "TOO_LARGE",
                "BINARY", "OUT_OF_RANGE", "BAD_PATTERN", "ENCODING",
                "PRECONDITION_FAILED", "PATH_ESCAPE", "DENIED", "ABORTED",
                "TIMEOUT", "BUDGET_EXCEEDED", "BUSY", "CONFLICT",
                "EXTERNAL_UNAVAILABLE", "EXTERNAL_ERROR", "NOT_READY",
                "SHELL_MISSING", "PARTIAL", "VERIFY_FAILED", "INTERNAL"}
    assert required <= set(rt.ERROR_CODES), required - set(rt.ERROR_CODES)
    for code, info in rt.ERROR_CODES.items():
        assert info["category"] in allowed, (code, info)
        assert isinstance(info["retryable"], bool), (code, info)
    assert rt.error_info("BUSY")["retryable"] is True
    assert rt.error_info("BUDGET_EXCEEDED")["retryable"] is False
    assert rt.error_info("NOPE")["category"] == "internal"
    assert rt.error_info("NOPE")["retryable"] is False
    assert rt.error_info("NOPE", retryable=True)["retryable"] is True


def _load_main():
    spec = importlib.util.spec_from_file_location(
        "_cx_main_rt", VAULT_DIR / "cortexia-ai.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_result_failed_matches_status():
    main = _load_main()
    failed = main._result_failed
    ok = rt.normalize_result(rt.ok_result({"x": 1}), tool="t")
    assert failed(ok) is False
    for res in (
        rt.partial_result("half", data={"failed_nets": ["5V"]}),
        rt.fail_result("BUSY", "忙"),
        rt.normalize_result({"error": "x", "error_code": "TIMEOUT"}, tool="t"),
        rt.normalize_result({"error": "x", "error_code": "BUDGET_EXCEEDED"}, tool="t"),
        rt.normalize_result({"error": "x", "error_code": "VERIFY_FAILED"}, tool="t"),
    ):
        assert failed(res) is True, res
    aborted = rt.normalize_result({"error": "用户中止", "aborted": True}, tool="t")
    assert failed(aborted) is False  # 中止不算失败连击（沿用旧语义）
    assert failed({"ok": True}) is False
    assert failed({"error": "x"}) is True
    assert failed({"content": "hi"}) is False
    ev = main._result_event_fields(ok)
    assert ev["status"] == "success" and ev["run_id"] == ok[_META]["run_id"]


# ---------------------------------------------------------------------------
# 资源锁
# ---------------------------------------------------------------------------


def _try_acquire(locks, key, mode, timeout_s, out, run_id="other", tool="other"):
    try:
        with locks.hold(key, mode, timeout_s=timeout_s, run_id=run_id, tool=tool):
            out.append("ok")
    except Exception as exc:  # noqa: BLE001
        out.append(exc)


def test_locks_write_write_mutex():
    locks = rt.ResourceLocks()
    tok = locks.acquire("pcb:1", "exclusive", timeout_s=1, run_id="r1", tool="toolA")
    out = []
    t = threading.Thread(target=_try_acquire,
                         args=(locks, "pcb:1", "exclusive", 0.05, out, "r2", "toolB"))
    t.start()
    t.join(1)
    assert len(out) == 1 and isinstance(out[0], rt.ResourceBusy), out
    exc = out[0]
    assert exc.resource == "pcb:1"
    assert exc.holder_run_id == "r1" and exc.holder_tool == "toolA", str(exc)
    assert "r1" in str(exc) and "toolA" in str(exc)
    tok.release()
    with locks.hold("pcb:1", "exclusive", timeout_s=0.2, run_id="r2", tool="toolB"):
        assert locks.holder("pcb:1")["run_id"] == "r2"
    assert locks.holder("pcb:1") == {}


def test_locks_shared_and_exclusive():
    locks = rt.ResourceLocks()
    tok = locks.acquire("sch:1", "shared", timeout_s=1, run_id="r1", tool="read1")
    got = []
    err = []

    def reader():
        try:
            with locks.hold("sch:1", "shared", timeout_s=0.5, run_id="r2", tool="read2"):
                got.append(True)
        except Exception as exc:  # noqa: BLE001
            err.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    t.join(1)
    assert got == [True] and not err, (got, err)
    out = []
    t = threading.Thread(target=_try_acquire,
                         args=(locks, "sch:1", "exclusive", 0.05, out, "r3", "writer"))
    t.start()
    t.join(1)
    assert len(out) == 1 and isinstance(out[0], rt.ResourceBusy), out
    assert out[0].holder_run_id in ("r1", "r2"), str(out[0])
    tok.release()
    with locks.hold("sch:1", "exclusive", timeout_s=0.2):
        pass
    assert locks.holder("sch:1") == {}


def test_locks_reentrant_and_upgrade():
    locks = rt.ResourceLocks()
    a = locks.acquire("r", "shared")
    a2 = locks.acquire("r", "shared")
    up = locks.acquire("r", "exclusive", timeout_s=0.5)  # 唯一读者升级
    busy = []

    def other():
        try:
            locks.acquire("r", "exclusive", timeout_s=0.05, run_id="other")
        except rt.ResourceBusy:
            busy.append(True)

    t = threading.Thread(target=other)
    t.start()
    t.join(1)
    assert busy == [True], "升级期间其他线程不该拿到写锁"
    up.release()
    # 释放升级锁后恢复为读者：还能再升级，但不能被别人写
    up2 = locks.acquire("r", "exclusive", timeout_s=0.5)
    up2.release()
    a2.release()
    a.release()
    assert locks.holder("r") == {}

    # 同线程独占可重入
    e1 = locks.acquire("w", "exclusive")
    e2 = locks.acquire("w", "exclusive")
    busy.clear()
    t = threading.Thread(target=other if False else lambda: _try_exclusive(locks, "w", busy))
    t.start()
    t.join(1)
    assert busy == [True]
    e1.release()
    busy.clear()
    t = threading.Thread(target=lambda: _try_exclusive(locks, "w", busy))
    t.start()
    t.join(1)
    assert busy == [True], "还有一层重入时不该释放"
    e2.release()
    assert locks.holder("w") == {}


def _try_exclusive(locks, key, out):
    try:
        locks.acquire(key, "exclusive", timeout_s=0.05, run_id="other")
    except rt.ResourceBusy:
        out.append(True)


def test_locks_upgrade_blocked_by_other_reader():
    locks = rt.ResourceLocks()
    main_tok = locks.acquire("x", "shared")
    held = threading.Event()
    release = threading.Event()

    def holder():
        with locks.hold("x", "shared", timeout_s=1):
            held.set()
            release.wait(1)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(1)
    try:
        locks.acquire("x", "exclusive", timeout_s=0.05)
        assert False, "有其他读者时不能升级"
    except rt.ResourceBusy:
        pass
    finally:
        release.set()
        t.join(1)
        main_tok.release()
    assert locks.holder("x") == {}


# ---------------------------------------------------------------------------
# 运行时：进度 / 超时 / 取消 / 预算 / 插件异常
# ---------------------------------------------------------------------------


def test_progress_events_and_activity_snapshot():
    tmp, original = _setup_rt()
    events = []
    registry = rt.RunRegistry()
    try:
        ctx = _ctx(tmp, on_progress=events.append, registry=registry,
                   task_id="q-prog", session_id="sess-prog",
                   ledger_enabled=False)
        assert ctx.remaining_ms() is None and ctx.run_id == ""
        assert ctx.deadline_at is None and ctx.progress("x") is False
        started = time.time()
        res = ctx.execute_one("t_progress", {"timeout_ms": 4000})
        assert res["ok"] is True, res
        assert res["_meta"]["spec_version"] == 2
        assert res["_meta"]["run_id"].startswith("tr_"), res["_meta"]
        assert res["flags"] == [True, False, True], res["flags"]
        assert len(events) == 2, events
        e1, e2 = events
        assert e1["type"] == "tool_progress" and e1["tool"] == "t_progress"
        assert e1["run_id"] == res["_meta"]["run_id"] == e1["run_id"]
        assert e1["task_id"] == "q-prog" and e1["session_id"] == "sess-prog"
        assert e1["phase"] == "route" and e1["message"] == "开始"
        assert e1["current"] == 0 and e1["total"] == 10 and e1["pct"] == 0.0
        assert e2["phase"] == "done" and e2["pct"] == 1.0
        assert e1["ts"]
        snap = res["snap"]
        assert isinstance(snap, list) and len(snap) == 1, snap
        item = snap[0]
        assert item["tool"] == "t_progress" and item["run_id"] == res["_meta"]["run_id"]
        assert item["phase"] == "route" and item["current"] == 1
        assert item["total"] == 10 and item["message"] == "同阶段节流"
        assert item["pct"] == 0.1 and item["task_id"] == "q-prog"
        assert item["progress_events"] == 1
        assert res["run_id"].startswith("tr_")
        assert res["timeout_ms"] == 4000, res["timeout_ms"]
        assert res["deadline"] > started and 0 < res["remaining"] <= 4000
        assert registry.active_count() == 0
    finally:
        cp.PLUGIN_ROOTS = original


def test_cooperative_timeout_returns_timeout():
    tmp, original = _setup_rt()
    registry = rt.RunRegistry()
    events = []
    try:
        ctx = _ctx(tmp, registry=registry, on_progress=events.append,
                   ledger_enabled=False)
        started = time.monotonic()
        res = ctx.execute_one("t_slow_coop", {"timeout_ms": 150})
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"超时返回太慢: {elapsed:.2f}s"
        assert res["ok"] is False and res["error_code"] == "TIMEOUT", res
        meta = res[_META]
        assert meta["status"] == "timeout", meta
        assert meta["error"]["category"] == "control"
        assert "超时" in res["error"]
        assert registry.active_count() == 0
        assert len(events) >= 1
    finally:
        cp.PLUGIN_ROOTS = original


def test_uncooperative_tool_deadline_marked_timeout():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp, ledger_enabled=False)
        started = time.monotonic()
        res = ctx.execute_one("t_slow_block", {"timeout_ms": 100})
        elapsed = time.monotonic() - started
        assert elapsed >= 0.2, elapsed
        assert res["ok"] is False and res["error_code"] == "TIMEOUT", res
        assert res[_META]["status"] == "timeout"
        assert res["slept"] is True  # 业务字段保留，便于排查
    finally:
        cp.PLUGIN_ROOTS = original


def test_task_abort_returns_aborted_fast():
    tmp, original = _setup_rt()
    ab.reset()
    ab.clear_task("q-abort-task")
    try:
        ctx = _ctx(tmp, task_id="q-abort-task", ledger_enabled=False)
        box = {}

        def runner():
            box["res"] = ctx.execute_one("t_abort", {})

        started = time.monotonic()
        t = threading.Thread(target=runner)
        t.start()
        time.sleep(0.08)
        ab.abort_task("q-abort-task", source="测试取消")
        t.join(2.0)
        elapsed = time.monotonic() - started
        assert not t.is_alive(), "取消后没有及时返回"
        assert elapsed < 1.0, f"取消返回太慢: {elapsed:.2f}s"
        res = box.get("res") or {}
        assert res.get("aborted") is True and res.get("ok") is False, res
        assert res.get("error_code") == "ABORTED"
        assert res[_META]["status"] == "aborted"
    finally:
        ab.clear_task("q-abort-task")
        ab.reset()
        cp.PLUGIN_ROOTS = original


def test_run_cancel_returns_aborted():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp, ledger_enabled=False)
        res = ctx.execute_one("t_run_cancel", {})
        assert res["aborted"] is True and res["ok"] is False, res
        assert res["error_code"] == "ABORTED"
        assert res[_META]["status"] == "aborted"
        assert "测试取消" in res["error"]
    finally:
        cp.PLUGIN_ROOTS = original


def test_registry_cancel_and_cancel_task():
    registry = rt.RunRegistry()
    run = rt.ActiveRun(run_id="tr_1", tool="x", task_id="q1", timeout_ms=1000)
    run.deadline_mono = time.monotonic() + 1
    registry.start(run)
    assert registry.active_count() == 1
    assert registry.cancel_task("q1", source="批量取消") == 1
    assert run.cancel_event.is_set() and run.cancel_kind == "abort"
    run2 = rt.ActiveRun(run_id="tr_2", tool="y", timeout_ms=1000)
    run2.deadline_mono = time.monotonic() + 1
    registry.start(run2)
    assert registry.cancel("tr_2", source="run 取消") is True
    assert registry.cancel("nope") is False
    assert len(registry.snapshot()) == 2
    registry.finish("tr_1")
    registry.finish("tr_2")
    assert registry.active_count() == 0


def test_budget_exceeded():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp, ledger_enabled=False)
        res = ctx.execute_one("t_budget", {})
        assert res["ok"] is False and res["error_code"] == "BUDGET_EXCEEDED", res
        meta = res[_META]
        assert meta["status"] == "budget_exceeded"
        assert meta["error"]["category"] == "control"
        assert meta["error"]["retryable"] is False
        assert meta["budget"] == {"used": {"nodes": 6}, "limit": {"nodes": 5}}
        assert "nodes" in res["error"]
    finally:
        cp.PLUGIN_ROOTS = original


def test_v2_partial_preserves_business_fields():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp, ledger_enabled=False)
        res = ctx.execute_one("t_partial", {})
        assert res["ok"] is False and res["error_code"] == "PARTIAL", res
        assert res["failed_nets"] == ["5V", "3V3"]
        meta = res[_META]
        assert meta["spec_version"] == 2 and meta["status"] == "partial"
        assert meta["next_actions"] == ["缩小 5V 线宽或换层"]
        assert meta["evidence"][0]["ok"] is False
        assert meta["error"]["category"] == "quality"
        assert meta["error"]["retryable"] is False
        assert meta["run_id"].startswith("tr_")
        assert meta["duration_ms"] >= 0
    finally:
        cp.PLUGIN_ROOTS = original


def test_plugin_exceptions_map_to_error_codes():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp, ledger_enabled=False)
        res = ctx.execute_one("t_throw", {})
        assert res["ok"] is False and res["error_code"] == "INTERNAL", res
        assert res[_META]["status"] == "failed"
        assert res[_META]["error"]["category"] == "internal"
        assert "boom" in res["error"]

        res2 = ctx.execute_one("t_nondict", {})
        assert res2["ok"] is False and res2["error_code"] == "INTERNAL", res2
        assert "dict" in res2["error"]
    finally:
        cp.PLUGIN_ROOTS = original


def test_ctx_lock_busy_and_success():
    tmp, original = _setup_rt()
    locks = rt.ResourceLocks()
    ready = threading.Event()
    release = threading.Event()

    def holder():
        with locks.hold("res:busy", timeout_s=1, run_id="holder-run",
                        tool="holder_tool"):
            ready.set()
            release.wait(2)

    try:
        t = threading.Thread(target=holder)
        t.start()
        assert ready.wait(1), "持有线程没起来"
        ctx = _ctx(tmp, locks=locks, ledger_enabled=False)
        res = ctx.execute_one("t_lock", {"key": "res:busy", "lock_timeout": 0.05})
        assert res["ok"] is False and res["error_code"] == "BUSY", res
        assert res["holder_run_id"] == "holder-run"
        assert res["holder_tool"] == "holder_tool"
        assert res[_META]["status"] == "failed"
        assert res[_META]["error"]["category"] == "concurrency"
        assert res[_META]["error"]["retryable"] is True
        release.set()
        t.join(1)

        res2 = ctx.execute_one("t_lock", {"key": "res:ok"})
        assert res2["ok"] is True and res2["locked"] == "res:ok", res2
        assert locks.holder("res:ok") == {}
    finally:
        release.set()
        cp.PLUGIN_ROOTS = original


def test_permission_wait_pauses_deadline():
    tmp, original = _setup_rt()
    waits = []

    def approver(action, resource, details, risk):
        waits.append(action)
        time.sleep(0.25)
        return "once"

    try:
        perm = ToolPermission("ask", approver=approver)
        ctx = _ctx(tmp, permission=perm, ledger_enabled=False)
        res = ctx.execute_one("t_pause", {"timeout_ms": 150})
        assert waits == ["t_pause"], waits
        assert res.get("ok") is True, res
        assert res[_META]["status"] == "success"
    finally:
        cp.PLUGIN_ROOTS = original


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


def test_ledger_fields_and_redaction():
    tmp, original = _setup_rt()
    ledger_path = tmp / "tool_runs.jsonl"
    ledger = rt.RunLedger(ledger_path)
    try:
        ctx = _ctx(tmp, session_id="sess-1", task_id="q-1", ledger=ledger)
        args = {
            "api_key": "sk-secret-123",
            "password": "hunter2",
            "note": "A" * 400,
            "nested": {"token": "tkn", "keep": 1},
            "items": list(range(30)),
            "session_id": "s1",
        }
        res = ctx.execute_one("t_v2_ok", args)
        assert res["ok"] is True and res[_META]["status"] == "success"
        assert res["_meta"]["evidence"][0]["ok"] is True
        assert res["_meta"]["undo"]["token"] == "s1"
        assert res["_meta"]["artifacts"][0]["path"] == "workspace/out.bin"
        rows = ledger.read(limit=5)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["run_id"] == res["_meta"]["run_id"]
        assert row["session"] == "sess-1" and row["task_id"] == "q-1"
        assert row["tool"] == "t_v2_ok" and row["plugin"] == "rt"
        assert row["risk"] == "normal" and row["effect"] == "write"
        assert row["args_digest"].startswith("sha1:")
        assert row["args_keys"] == sorted(args.keys())
        stored = row["args"]
        assert stored["api_key"] == "***" and stored["password"] == "***"
        assert stored["nested"]["token"] == "***" and stored["nested"]["keep"] == 1
        assert "截断" in stored["note"] and len(stored["note"]) < 400
        assert len(stored["items"]) == 21 and "共 30 项" in stored["items"][-1]
        assert row["status"] == "success" and row["error_code"] == ""
        assert row["progress_events"] == 0
        assert row["evidence_ok"] is True
        assert row["undo_token"] == "s1"
        assert row["aborted"] is False
        assert row["timeout_ms"] == 120000
        assert isinstance(row["duration_ms"], int)
        assert "sk-secret-123" not in ledger_path.read_text(encoding="utf-8")
        assert "hunter2" not in ledger_path.read_text(encoding="utf-8")
        assert "tkn" not in ledger_path.read_text(encoding="utf-8")
        # 工具日志写盘
        log_path = tmp / ".cortexia" / "tool_logs" / f"{row['run_id']}.log"
        assert log_path.is_file() and "t_v2_ok 完成" in log_path.read_text(encoding="utf-8")

        # 失败调用也进账本
        ctx.execute_one("t_throw", {})
        rows = ledger.read(limit=5)
        assert len(rows) == 2 and rows[0]["status"] == "failed"
        assert rows[0]["error_code"] == "INTERNAL"
    finally:
        cp.PLUGIN_ROOTS = original


def test_ledger_resource_recorded():
    tmp, original = _setup_rt()
    ledger = rt.RunLedger(tmp / "runs.jsonl")
    locks = rt.ResourceLocks()
    try:
        ctx = _ctx(tmp, ledger=ledger, session_id="s", locks=locks)
        ctx.execute_one("t_lock", {"key": "pcb:abc"})
        row = ledger.read(limit=1)[0]
        assert row["resource"] == "pcb:abc", row
    finally:
        cp.PLUGIN_ROOTS = original


def test_ledger_disabled_without_session():
    tmp, original = _setup_rt()
    try:
        ctx = _ctx(tmp)
        assert ctx.ledger is None
        assert ctx.execute_one("t_v2_ok", {})["ok"] is True
        assert not (tmp / "tool_runs.jsonl").exists()
        ctx2 = _ctx(tmp, session_id="s")
        assert ctx2.ledger is rt.get_ledger()  # 有会话就默认写全局账本（只读属性，不落盘）
        ctx3 = _ctx(tmp, ledger_enabled=True)
        assert ctx3.ledger is rt.get_ledger()
    finally:
        cp.PLUGIN_ROOTS = original


def test_ledger_truncation_and_rotation():
    tmp = Path(tempfile.mkdtemp(prefix="cx_ledger_"))
    path = tmp / "tool_runs.jsonl"
    ledger = rt.RunLedger(path, max_bytes=600, keep_lines=3)
    for i in range(10):
        ledger.append({"run_id": f"r{i}", "ts": f"2026-12-25T00:00:{i:02d}",
                       "status": "success" if i % 2 == 0 else "failed",
                       "pad": "x" * 120})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert 1 <= len(lines) <= 3, len(lines)
    rows = ledger.read(limit=10)
    assert rows[0]["run_id"] == "r9", rows
    assert all(r["run_id"] != "r0" for r in rows)
    # status / since 过滤
    failed = ledger.read(limit=10, status="failed")
    assert failed and all(r["status"] == "failed" for r in failed)
    recent = ledger.read(limit=10, since="2026-12-25T00:00:08")
    assert recent and all(r["ts"] >= "2026-12-25T00:00:08" for r in recent)
    assert all(r["run_id"] in ("r8", "r9") for r in recent)


def test_args_preview_big_object_summarized():
    big = {"blob": "x" * 5000, "list": ["y" * 400 for _ in range(15)],
           "key": "secret"}
    preview = rt.redact_args_preview(big)
    assert preview["_truncated"] is True
    assert preview["_keys"] == ["blob", "key", "list"]
    assert preview["_digest"].startswith("sha1:")
    assert "secret" not in preview["_preview"]


# ---------------------------------------------------------------------------
# manifest v2 / 配置 / 静态检查
# ---------------------------------------------------------------------------


def test_manifest_v2_validation():
    raw = {"name": "t", "description": "d", "input_schema": {"type": "object"},
           "risk": "high", "effect": "write", "idempotent": False,
           "timeout_ms": 1234, "cancelable": True, "progress": True,
           "long_running": False, "resource": "pcb:x", "limits": {"nodes": 10},
           "verify": {"kind": "tools", "tools": ["pcb_audit"], "require": ["routing_complete"]},
           "undo": {"kind": "snapshot", "restore_tool": "pcb_rollback"},
           "cost_hint": "slow", "isolation": "thread"}
    tool = cp._validate_tool(raw, "demo")
    assert tool.effect == "write" and tool.idempotent is False
    assert tool.timeout_ms == 1234 and tool.progress is True
    assert tool.resource == "pcb:x" and tool.limits == {"nodes": 10}
    assert tool.verify["tools"] == ["pcb_audit"]
    assert tool.undo["restore_tool"] == "pcb_rollback"
    assert tool.cost_hint == "slow" and tool.isolation == "thread"

    spec = rt.resolve_tool_spec("t", tool, "demo")
    assert spec["v2_declared"] is True and spec["effect"] == "write"
    assert spec["timeout_ms"] == 1234 and spec["resource"] == "pcb:x"

    legacy = cp._validate_tool(
        {"name": "t2", "description": "d", "input_schema": {"type": "object"}}, "demo")
    lspec = rt.resolve_tool_spec("t2", legacy, "demo")
    assert lspec["v2_declared"] is False
    assert lspec["effect"] == "write" and lspec["idempotent"] is False
    assert lspec["timeout_ms"] == 120000

    bads = [
        {"effect": "side"},
        {"idempotent": "yes"},
        {"timeout_ms": 0},
        {"timeout_ms": True},
        {"timeout_ms": "fast"},
        {"resource": ""},
        {"limits": {"nodes": -1}},
        {"limits": [1]},
        {"verify": {"kind": "magic"}},
        {"verify": {"kind": "tools", "tools": []}},
        {"verify": {"kind": "tools", "tools": [1]}},
        {"undo": "snapshot"},
        {"cost_hint": "huge"},
        {"isolation": "container"},
        {"cancelable": 1},
    ]
    for patch in bads:
        cand = {"name": "b", "description": "d", "input_schema": {"type": "object"},
                "risk": "normal"}
        cand.update(patch)
        try:
            cp._validate_tool(cand, "demo")
            assert False, f"应该拒绝: {patch}"
        except cp.PluginError:
            pass


def test_plugin_tool_schemas_include_meta():
    tmp, original = _setup_rt()
    try:
        for schema in cp.plugin_tool_schemas():
            if schema["name"] == "t_v2_ok":
                meta = schema["meta"]
                assert meta["effect"] == "write" and meta["spec_version"] == 2, meta
                assert meta["idempotent"] is True and meta["risk"] == "normal"
                assert "undo" not in meta
                break
        else:
            assert False, "没找到 t_v2_ok schema"
        listed = tool_api.invoke("plugin_list")
        found = None
        for plugin in listed["data"]["plugins"]:
            if plugin["name"] == "rt":
                for item in plugin["tools"]:
                    if item["name"] == "t_slow_coop":
                        found = item
        assert found is not None and found["timeout_ms"] == 5000
        assert found["effect"] == "write" and found["progress"] is True
        assert found["spec_version"] == 2
    finally:
        cp.PLUGIN_ROOTS = original


def test_timeout_resolution_and_config_override():
    tmp = Path(tempfile.mkdtemp(prefix="cx_cfg_"))
    cfg_dir = tmp / ".cortexia"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps({
        "tool_runtime": {"timeout_ms": {"t_pause": 1234}, "budgets": {"nodes": 7}}
    }), encoding="utf-8")
    ctx = WorkspaceToolContext(tmp, ToolPermission("trust"), workspace=Workspace(tmp))
    tool = cp.PluginTool(name="t_pause", description="d",
                         input_schema={"type": "object"}, risk="normal",
                         effect="read", idempotent=True, timeout_ms=5000)
    spec = rt.resolve_tool_spec("t_pause", tool, "rt")
    assert spec["timeout_ms"] == 5000 and spec["v2_declared"] is True
    assert ctx._resolve_timeout("t_pause", spec, {}) == 1234
    assert ctx._resolve_timeout("t_pause", spec, {"timeout_ms": 500}) == 500
    assert ctx._resolve_timeout("t_pause", spec, {"timeout_ms": 999999}) == 1234

    ws_spec = rt.resolve_tool_spec("read_file")
    assert ws_spec["effect"] == "read" and ws_spec["timeout_ms"] == 15000
    cmd_spec = rt.resolve_tool_spec("execute_command")
    assert cmd_spec["effect"] == "write" and cmd_spec["timeout_ms"] > 300000
    assert cmd_spec["timeout_ms"] <= rt.MAX_SYNC_TIMEOUT_MS
    # 同步工具不得超 600s
    assert ctx._resolve_timeout("execute_command", cmd_spec, {}) <= rt.MAX_SYNC_TIMEOUT_MS
    # 预算配置兜底：没有活动 run 也能计数，不抛
    counter = ctx.budget("nodes")
    assert counter.tick() == 1 and counter.remaining() is None


def test_check_tool_runtime_report():
    tmp = Path(tempfile.mkdtemp(prefix="cx_chk_"))
    tools = [
        _tool("w_missing", risk="high", effect="write", verify=None),
        _tool("w_none", risk="high", effect="write", verify={"kind": "none"}),
        _tool("w_badtool", effect="write",
              verify={"kind": "tools", "tools": ["no_such_verify_tool"]}),
        _tool("w_ok", effect="write", verify={"kind": "tools", "tools": ["read_file"]}),
        _tool("too_long", effect="write", verify={"kind": "self"}, timeout_ms=700000),
        _tool("self_ok", effect="write", verify={"kind": "self"}, timeout_ms=1000),
        _tool("read_legacy", risk="readonly"),
    ]
    for t in tools:
        if t["name"] == "w_missing":
            t.pop("verify", None)
    _make_plugin(tmp, "chk", tools, _RT_BODY)
    original = cp.PLUGIN_ROOTS
    cp.PLUGIN_ROOTS = (tmp,)
    try:
        report = rt.check_tool_runtime(strict=False)
        problems = report["problems"]
        assert report["ok"] is False
        assert any("w_missing" in p and "verify" in p for p in problems), problems
        assert any("w_none" in p and "reason" in p for p in problems), problems
        assert any("w_badtool" in p and "no_such_verify_tool" in p for p in problems), problems
        assert any("too_long" in p and "同步上限" in p for p in problems), problems
        assert not any("w_ok" in p or "self_ok" in p for p in problems), problems
        # 6 个假插件工具 + 7 个工作区工具（Phase 3 全部声明 v2 元数据）
        assert report["v2"] == 13, report
        assert report["legacy"] >= 1
        assert report["total"] == report["v2"] + report["legacy"]
        strict = rt.check_tool_runtime(strict=True)
        assert strict["ok"] is False
    finally:
        cp.PLUGIN_ROOTS = original


def test_check_real_plugins_clean():
    report = rt.check_tool_runtime(strict=False)
    assert report["problems"] == [], report["problems"]
    assert report["ok"] is True
    assert report["total"] >= 200, report["total"]


def test_tool_api_meta():
    listed = tool_api.list_tools()
    assert listed["ok"] is True and listed["spec_version"] == 2
    entry = next(t for t in listed["tools"] if t["name"] == "chain_stats")
    assert entry["effect"] == "read" and entry["idempotent"] is True
    assert entry["spec_version"] == 2
    described = tool_api.describe_tool("chain_stats")
    assert described["tool"]["effect"] == "read"
    invoked = tool_api.invoke("chain_stats")
    assert invoked["ok"] is True
    assert invoked["_meta"]["status"] == "success"
    assert invoked["_meta"]["spec_version"] == 2
    try:
        tool_api.invoke("nope")
        assert False
    except tool_api.ToolError as exc:
        err = exc.to_dict()
        assert err["ok"] is False and err["_meta"]["status"] == "failed"
        assert err["_meta"]["error"]["category"] == "internal"


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
