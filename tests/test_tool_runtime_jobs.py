#!/usr/bin/env python3
"""test_tool_runtime_jobs.py — Phase 2：job 框架 / job 插件 / 外部 agent 迁移 / tool_undo / EDA v2 包装。"""

import importlib.util
import json
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_abort as abort
import cortexia_jobs as jobs
import cortexia_tool_runtime as runtime


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, str(VAULT_DIR / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Ctx:
    def __init__(self, root, task_id="", session_id="S1"):
        self.vault_dir = str(root)
        self.task_id = task_id
        self.session_id = session_id
        self.events = []
        self.locks = []
        self._lock_cms = []

    def check_abort(self):
        return None

    def progress(self, phase, message="", current=None, total=None, **detail):
        self.events.append((phase, message, current, total, detail))
        return True

    def lock(self, resource, mode="exclusive", timeout_s=5.0):
        ctx = self
        class _CM:
            token = types.SimpleNamespace(resource=resource, mode=mode)
            def __enter__(self):
                ctx.locks.append((resource, "acquire"))
                return self
            def __exit__(self, *exc):
                ctx.locks.append((resource, "release"))
                return False
        return _CM()


# ---------------------------------------------------------------- job 框架

def test_local_job_submit_progress_wait():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        def run(progress, cancel_event):
            progress("work", "step 1", 1, 2)
            time.sleep(0.05)
            progress("work", "step 2", 2, 2)
            return runtime.ok_result({"answer": 42}, summary="算完了")
        job = jobs.submit("demo_tool", run, args={"x": 1, "secret": "abc"},
                          root=root, session_id="S1", task_id="T-demo")
        assert job["status"] == "running" and job["id"].startswith("job_")
        assert (root / ".cortexia" / "jobs" / f"{job['id']}.json").exists()
        final = jobs.wait(job["id"], 5, root)
        assert final and final["status"] == "completed", final
        assert final["result"]["answer"] == 42, final
        assert final["result"]["_meta"]["status"] == "success", final
        assert final["progress"]["message"] == "step 2" and final["progress_events"] == 2, final
        assert final["result_summary"] == "算完了", final
        assert sorted(final["args_keys"]) == ["secret", "x"], final
        assert final["args"].get("secret") == "***", final
    print("  [OK] 本地 job：提交 / 进度 / 等待 / 脱敏参数")


def test_job_timeout_and_failure():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        def slow(progress, cancel_event):
            cancel_event.wait(5)
            return {"ok": True}
        j1 = jobs.submit("slow_tool", slow, root=root, timeout_s=0.3)
        final = jobs.wait(j1["id"], 4, root)
        assert final["status"] == "timeout", final
        assert final["error_code"] == "TIMEOUT", final

        def boom(progress, cancel_event):
            return {"ok": False, "error": "炸了", "error_code": "INTERNAL"}
        j2 = jobs.submit("boom_tool", boom, root=root)
        f2 = jobs.wait(j2["id"], 4, root)
        assert f2["status"] == "failed" and "炸了" in f2["error"], f2
    print("  [OK] job 超时 / 失败终态")


def test_job_cancel_and_task_propagation():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        called = {"cancel_fn": 0}
        def wait_cancel(progress, cancel_event):
            for i in range(30):
                if cancel_event.is_set():
                    return {"ok": False, "error": "cancelled"}
                time.sleep(0.05)
            return {"ok": True}
        def cancel_fn():
            called["cancel_fn"] += 1
        j = jobs.submit("wait_tool", wait_cancel, root=root, task_id="T-propagate",
                        cancel_fn=cancel_fn)
        time.sleep(0.1)
        n = jobs.cancel_for_task("T-propagate", root)
        assert n == 1, n
        job = jobs.get(j["id"], root)
        assert job["status"] == "cancelled" and job["error_code"] == "ABORTED", job
        time.sleep(0.1)
        assert called["cancel_fn"] >= 1, called
        res = jobs.cancel(j["id"], root)
        assert res["ok"] is False and res.get("error_code") == "PRECONDITION_FAILED", res
    print("  [OK] job 取消 / 按 task 传播")


def test_job_restart_marks_interrupted():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        path = root / ".cortexia" / "jobs"
        path.mkdir(parents=True)
        (path / "job_dead.json").write_text(json.dumps({
            "id": "job_dead", "kind": "local", "tool": "x", "status": "running",
            "created_at": "2026-12-25T00:00:00+08:00"}), encoding="utf-8")
        job = jobs.get("job_dead", root)
        assert job["status"] == "interrupted" and job["error_code"] == "INTERNAL", job
        on_disk = json.loads((path / "job_dead.json").read_text(encoding="utf-8"))
        assert on_disk["status"] == "interrupted", on_disk
    print("  [OK] 重启后丢失线程的 running job 标 interrupted")


def test_job_plugin_status_wait_cancel_and_external():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        plugin = _load("jobs_plugin_test", "plugins/jobs/tools.py")
        ctx = _Ctx(root)

        gate = threading.Event()
        def run(progress, cancel_event):
            progress("work", "前半段", 1, 2)
            gate.wait(5)
            progress("work", "后半段", 2, 2)
            return {"ok": True, "value": 7}
        job = jobs.submit("demo", run, root=root)
        time.sleep(0.1)

        r = plugin.execute("job_wait", {"job_id": job["id"], "timeout_s": 0.3}, ctx)
        assert r["ok"] is True and r["_meta"]["status"] == "running", r
        assert r["job_id"] == job["id"] and r["_meta"]["job_id"] == job["id"], r

        st = plugin.execute("job_status", {"job_id": job["id"]}, ctx)
        assert st["ok"] is True and st["_meta"]["status"] == "success", st
        assert st["job_status"] == "running", st
        assert any(e[0] == "wait" for e in ctx.events), ctx.events

        gate.set()
        r2 = plugin.execute("job_wait", {"job_id": job["id"], "timeout_s": 3}, ctx)
        assert r2["ok"] is True and r2["_meta"]["status"] == "success", r2
        assert r2["result"]["value"] == 7, r2

        fr = plugin.execute("job_cancel", {"job_id": job["id"]}, ctx)
        assert fr["ok"] is False and fr["error_code"] == "PRECONDITION_FAILED", fr

        missing = plugin.execute("job_status", {"job_id": "job_nope"}, ctx)
        assert missing["ok"] is False and missing["error_code"] == "NOT_FOUND", missing
        bad = plugin.execute("job_wait", {}, ctx)
        assert bad["ok"] is False and bad["error_code"] == "INVALID_ARG", bad

        # 外部 run 同步：job_id = run_id，状态映射
        ext_dir = root / ".cortexia" / "external_runs"
        ext_dir.mkdir(parents=True)
        run_state = {
            "id": "ext_sync1", "platform": "codebuddy", "task": "写个文件",
            "status": "succeeded", "result": "done", "error": "",
            "created_at": "2026-12-25T00:00:00+08:00",
            "finished_at": "2026-12-25T00:00:05+08:00",
            "steps": [{"tool": "Write", "input": "a.txt"}],
            "acceptance": {"status": "pending"}, "write_back": {},
            "origin_session_id": "S1",
        }
        (ext_dir / "ext_sync1.json").write_text(json.dumps(run_state), encoding="utf-8")
        job_ext = jobs.get("ext_sync1", root)
        assert job_ext and job_ext["kind"] == "external" and job_ext["status"] == "completed", job_ext
        assert job_ext["result"]["ok"] is True and job_ext["result"]["result"] == "done", job_ext
        st_ext = plugin.execute("job_status", {"job_id": "ext_sync1"}, ctx)
        assert st_ext["ok"] and st_ext["job_status"] == "completed", st_ext

        # 外部取消委托 ext.cancel
        import cortexia_external_agent as ext
        orig_status, orig_cancel = ext.status, ext.cancel
        calls = []
        ext.status = lambda rid=None, root=None: ({"ok": True, "run": {
            "id": "ext_run2", "status": "running", "task": "t", "steps": []}}
            if rid == "ext_run2" else orig_status(rid, root=root))
        ext.cancel = lambda rid, root=None: calls.append(rid) or {
            "ok": True, "run_id": rid, "status": "cancelling"}
        try:
            job2 = jobs.register_external("ext_run2", root, session_id="S1", task_id="T-ext")
            assert job2["status"] == "running", job2
            cr = plugin.execute("job_cancel", {"job_id": "ext_run2"}, ctx)
            assert cr["ok"] is True and calls == ["ext_run2"], (cr, calls)
        finally:
            ext.status, ext.cancel = orig_status, orig_cancel
    print("  [OK] job 插件：status/wait/cancel + 外部 run 同步/取消")


def test_job_plugin_manifest_v2():
    from cortexia_plugins import discover_plugins, plugin_tools
    pt = plugin_tools(discover_plugins())
    for name in ("job_wait", "job_status", "job_cancel", "tool_undo", "ext_dispatch"):
        assert name in pt, name
        spec = runtime.resolve_tool_spec(name, pt[name][1], pt[name][0].name)
        assert spec["v2_declared"], (name, spec)
    assert runtime.resolve_tool_spec("ext_dispatch", pt["ext_dispatch"][1], "external-agent")["long_running"] is True
    assert runtime.resolve_tool_spec("job_wait", pt["job_wait"][1], "jobs")["timeout_ms"] <= 600000
    print("  [OK] job / undo / external 工具 manifest v2 元数据")


# ---------------------------------------------------------------- tool_undo

def _write_ledger(root: Path, rows: list[dict]) -> None:
    path = root / ".cortexia" / "tool_runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def test_tool_undo_from_ledger_and_alias():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        undo = _load("tool_undo_test", "plugins/tool-undo/tools.py")
        ctx = _Ctx(root)
        _write_ledger(root, [
            {"run_id": "tr_old", "tool": "pcb_route", "undo_token": "snap_old",
             "restore_tool": "pcb_rollback", "resource": "pcb:U1", "status": "success"},
            {"run_id": "tr_new", "tool": "pcb_move", "undo_token": "snap_new",
             "restore_tool": "pcb_rollback", "resource": "pcb:U1", "status": "success"},
        ])
        import cortexia_plugins as cp
        orig = cp.execute_plugin_tool
        calls = []
        def fake(tool, args, ctx2):
            calls.append((tool, dict(args)))
            if tool == "eda_sessions":
                return {"ok": True, "sessions": [{"sessionId": "SID", "status": "alive",
                                                  "headless": False}]}
            if tool == "pcb_rollback":
                return {"ok": True, "restored": True,
                        "_meta": {"spec_version": 2, "status": "success",
                                  "summary": "rolled back", "evidence": []}}
            return {"ok": False, "error": "unexpected"}
        cp.execute_plugin_tool = fake
        try:
            r = undo.execute("tool_undo", {"run_id": "tr_new"}, ctx)
            assert r["ok"] is True and r["_meta"]["status"] == "success", r
            assert r["token"] == "snap_new" and r["restore_tool"] == "pcb_rollback", r
            # 不给 session_id 时不再自己挑会话，透传空串让 pcb_rollback 的 _prefer_visible 解析
            assert calls[-1] == ("pcb_rollback", {"session_id": "", "to": "snap_new"}), calls
            assert not any(c[0] == "eda_sessions" for c in calls), calls

            dry = undo.execute("tool_undo", {"token": "snap_new", "dry_run": True}, ctx)
            assert dry["ok"] is True and dry["would_call"]["args"]["to"] == "snap_new", dry
            before = len(calls)
            r_alias = undo.execute("tool_undo", {"token": "last", "session_id": "SID"}, ctx)
            assert r_alias["ok"] is True and r_alias["_meta"]["status"] == "success", r_alias
            assert len(calls) == before + 1 and calls[-1][1] == {"session_id": "SID", "to": "last"}

            miss = undo.execute("tool_undo", {"run_id": "tr_nope"}, ctx)
            assert miss["ok"] is False and miss["error_code"] == "NOT_FOUND", miss
            noarg = undo.execute("tool_undo", {}, ctx)
            assert noarg["ok"] is False and noarg["error_code"] == "INVALID_ARG", noarg
        finally:
            cp.execute_plugin_tool = orig
    print("  [OK] tool_undo 按账本 run_id / token 分发 pcb_rollback，token=last 别名")


# ---------------------------------------------------------------- EDA v2 包装

def _eda():
    return _load("eda_tools_p2", "plugins/eda/tools.py")


def test_eda_run_error_mapping():
    ed = _eda()
    real_exe, real_grace = ed._exe, ed.CLI_GRACE_S
    orig_abort = abort.is_aborted
    try:
        abort.reset()
        ed._exe = lambda root: str(VAULT_DIR / "no_such_lceda_pro.exe")
        r = ed._run(VAULT_DIR, ["status"])
        assert r["ok"] is False and r["error_code"] == "EXTERNAL_UNAVAILABLE", r

        ed._exe = lambda root: sys.executable
        r = ed._run(VAULT_DIR, ["-c", "print('not json')"], timeout_ms=2000)
        assert r["ok"] is False and r["error_code"] == "EXTERNAL_ERROR", r

        code_ready = ("import json;print(json.dumps({'ok': False, 'error': "
                      "{'code': 'E', 'message': '文档未就绪 waitForDocumentReady'}}))")
        r = ed._run(VAULT_DIR, ["-c", code_ready], timeout_ms=2000)
        assert r["ok"] is False and r["error_code"] == "NOT_READY", r

        code_down = ("import json;print(json.dumps({'ok': False, 'error': "
                     "{'code': 'E', 'message': '无法连接 EDA bridge'}}))")
        r = ed._run(VAULT_DIR, ["-c", code_down], timeout_ms=2000)
        assert r["ok"] is False and r["error_code"] == "EXTERNAL_UNAVAILABLE", r

        ed.CLI_GRACE_S = 0.0
        t0 = time.monotonic()
        r = ed._run(VAULT_DIR, ["-c", "import time; time.sleep(10)"], timeout_ms=1000)
        assert r["ok"] is False and r["error_code"] == "TIMEOUT", r
        assert time.monotonic() - t0 < 4, time.monotonic() - t0
    finally:
        ed._exe, ed.CLI_GRACE_S = real_exe, real_grace
        abort.is_aborted = orig_abort
        abort.reset()
    print("  [OK] _run 错误码映射：EXTERNAL_UNAVAILABLE / TIMEOUT / EXTERNAL_ERROR / NOT_READY")


def test_eda_run_waiting_progress_and_abort():
    ed = _eda()
    real_exe = ed._exe
    try:
        ed._exe = lambda root: sys.executable
        ctx = _Ctx(VAULT_DIR)
        tok_ctx = ed._CTX.set(ctx)
        tok_tool = ed._TOOL.set("eda_status")
        tok_held = ed._HELD_LOCKS.set([])
        try:
            started = time.monotonic()
            r = ed._run(VAULT_DIR, ["-c", "import time,json; time.sleep(2.4); "
                                              "print(json.dumps({'ok': True, 'value': 1}))"],
                        timeout_ms=6000)
            elapsed = time.monotonic() - started
            assert r["ok"] is True and r["value"] == 1, r
            assert elapsed >= 2.2
            waiting = [e for e in ctx.events if e[0] == "waiting"]
            assert waiting and all(e[4].get("tool") == "eda_status" for e in waiting), ctx.events

            # ctx.check_abort 触发时杀子进程并抛出控制异常
            abort.abort_task("T-abort-run", source="任务取消")
            ctx2 = _Ctx(VAULT_DIR, task_id="T-abort-run")
            ctx2.check_abort = lambda: abort.check("T-abort-run")
            tok_ctx2 = ed._CTX.set(ctx2)
            raised = None
            t0 = time.monotonic()
            try:
                ed._run(VAULT_DIR, ["-c", "import time; time.sleep(10)"], timeout_ms=9000)
            except Exception as exc:  # noqa: BLE001
                raised = exc
            finally:
                ed._CTX.reset(tok_ctx2)
            assert raised is not None and isinstance(raised, abort.Aborted), raised
            assert time.monotonic() - t0 < 3
            abort.reset_task("T-abort-run")
            abort.reset()
        finally:
            ed._HELD_LOCKS.reset(tok_held)
            ed._TOOL.reset(tok_tool)
            ed._CTX.reset(tok_ctx)
    finally:
        ed._exe = real_exe
        abort.reset()
    print("  [OK] 等待期间每 2 秒 waiting 进度，check_abort 杀进程并中止")


def test_eda_wrapper_invoke_business():
    ed = _eda()
    real_run = ed._invoke_code
    orig_run = ed._run
    ctx = _Ctx(VAULT_DIR)
    try:
        ed._run = lambda *a, **k: {"ok": True, "value": {"ok": True, "n": 1}}
        r = ed.execute("eda_invoke", {"session_id": "SID", "code": "return 1"}, ctx)
        assert r["ok"] is True and r["_meta"]["status"] == "success", r
        assert r["_meta"]["evidence"] and r["_meta"]["evidence"][0]["ok"] is True, r

        ed._run = lambda *a, **k: {"ok": True, "value": {"ok": False, "error": "业务炸了"}}
        r = ed.execute("eda_invoke", {"session_id": "SID", "code": "return 1"}, ctx)
        assert r["ok"] is False and r["_meta"]["status"] == "failed", r
        assert r["error_code"] == "EXTERNAL_ERROR" and "业务炸了" in r["error"], r

        ed._run = lambda *a, **k: {"ok": True, "value": {"count": 3}}
        r = ed.execute("eda_invoke", {"session_id": "SID", "code": "return 1"}, ctx)
        assert r["ok"] is False and r["_meta"]["status"] == "partial", r
        assert r["error_code"] == "PARTIAL" and r["_meta"]["warnings"], r
    finally:
        ed._invoke_code = real_run
        ed._run = orig_run
    print("  [OK] eda_invoke：value.ok true/false/未知 三态")


def test_eda_wrapper_locks_and_export_verify():
    ed = _eda()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        good = root / "board-gerber.zip"
        good.write_bytes(b"PK\x03\x04data")
        missing = str(root / "board-bom.csv")
        ctx = _Ctx(root)
        orig_ic, orig_prefer, orig_sch = ed._invoke_code, ed._prefer_visible, ed._pcb_router
        orig_inc = ed._pcb_incremental
        export_payload = {"ok": True, "value": {
            "dir": str(root), "baseName": "board", "failed": [],
            "exported": [{"format": "gerber", "path": str(good), "bytes": 10}],
            "ok": True}}
        calls = []
        def fake_ic(root2, sid, code, invoke_args=None, timeout_ms=60000):
            calls.append((sid, code))
            if "activateDocument" in code:
                return {"ok": True, "value": {"uuid": "U9", "pcb": "P1"}}
            return json.loads(json.dumps(export_payload))
        class FakePcb:
            def move_components(self, sid, moves, **kw):
                return {"moved": [], "failed": [], "count": 0}
            def auto_snapshot(self, *a, **k):
                return {"id": "snap_u1", "role": "history", "skipped": False}
        ed._invoke_code = fake_ic
        ed._prefer_visible = lambda root2, a: ("SID", None)
        ed._pcb_router = lambda root2: FakePcb()
        ed._pcb_incremental = lambda root2: types.SimpleNamespace(
            auto_snapshot=lambda *a, **k: {"id": "snap_u1", "role": "history",
                                           "skipped": False})
        try:
            r = ed.execute("pcb_move", {"session_id": "SID", "moves": []}, ctx)
            assert r["ok"] is True and r["_meta"]["status"] == "success", r
            locked = [x[0] for x in ctx.locks if x[1] == "acquire"]
            assert "pcb:session:SID" in locked and "pcb:U9" in locked, ctx.locks
            assert all(x[1] == "release" for x in ctx.locks[-2:]), ctx.locks
            assert r["_meta"]["undo"]["token"] == "snap_u1", r["_meta"]

            ctx2 = _Ctx(root)
            r = ed.execute("pcb_export", {"session_id": "SID", "dir": str(root),
                                          "formats": ["gerber"]}, ctx2)
            assert r["ok"] is True and r["_meta"]["status"] == "success", r
            ev = r["_meta"]["evidence"][0]
            assert ev["kind"] == "artifact" and ev["ok"] is True, ev
            assert r["_meta"]["artifacts"][0]["path"] == str(good), r["_meta"]["artifacts"]

            export_payload["value"]["exported"] = [
                {"format": "gerber", "path": str(good), "bytes": 10},
                {"format": "bom", "path": missing, "bytes": 0}]
            r = ed.execute("pcb_export", {"session_id": "SID", "dir": str(root),
                                          "formats": ["gerber", "bom"]}, _Ctx(root))
            assert r["ok"] is False and r["_meta"]["status"] == "partial", r
            assert r["error_code"] == "VERIFY_FAILED", r

            export_payload["value"]["exported"] = [
                {"format": "bom", "path": missing, "bytes": 0}]
            r = ed.execute("pcb_export", {"session_id": "SID", "dir": str(root),
                                          "formats": ["bom"]}, _Ctx(root))
            assert r["ok"] is False and r["_meta"]["status"] == "failed", r
            assert r["error_code"] == "VERIFY_FAILED", r
        finally:
            ed._invoke_code, ed._prefer_visible, ed._pcb_router = orig_ic, orig_prefer, orig_sch
            ed._pcb_incremental = orig_inc
    print("  [OK] 写工具资源锁（session + pcb:uuid）/ 导出产物存在非空验证 / undo")


def test_eda_wrapper_sch_layout_and_drc_evidence():
    ed = _eda()
    import cortexia_sch_layout as sch_layout
    orig_layout = sch_layout.layout_schematic
    orig_router = ed._pcb_router
    orig_act = ed._ensure_pcb_active
    orig_prefer = ed._prefer_visible
    ctx = _Ctx(VAULT_DIR)
    try:
        ed._prefer_visible = lambda root, a: ("SID", None)
        sch_layout.layout_schematic = lambda sid, **kw: {
            "ok": True, "components": 5, "wires": 8,
            "check": {"ok": False, "counts": {"label_overlap": 2}, "problems": []}}
        r = ed.execute("sch_layout", {"session_id": "SID"}, ctx)
        assert r["ok"] is False and r["_meta"]["status"] == "partial", r
        assert r["error_code"] == "VERIFY_FAILED", r
        assert r["_meta"]["evidence"][0]["kind"] == "audit" and not r["_meta"]["evidence"][0]["ok"]
        assert any("sch:session:SID" == x[0] for x in ctx.locks), ctx.locks

        sch_layout.layout_schematic = lambda sid, **kw: {
            "ok": True, "components": 5, "wires": 8,
            "check": {"ok": True, "counts": {"label_overlap": 0}, "problems": []}}
        r = ed.execute("sch_layout", {"session_id": "SID"}, ctx)
        assert r["ok"] is True and r["_meta"]["status"] == "success", r
        assert r["_meta"]["evidence"][0]["ok"] is True, r["_meta"]

        ed._ensure_pcb_active = lambda root, sid: {"ok": True, "value": {"uuid": "U1"}}
        ed._pcb_router = lambda root: types.SimpleNamespace(
            _drc_summary=lambda sid, limit=30: {"passed": False, "count": 3,
                                                 "items": [{"rule": "clearance"}]})
        r = ed.execute("pcb_check_drc", {"session_id": "SID", "limit": 10}, _Ctx(VAULT_DIR))
        assert r["ok"] is True and r["_meta"]["status"] == "success", r
        ev = r["_meta"]["evidence"][0]
        assert ev["kind"] == "drc" and ev["ok"] is False and ev["data"]["count"] == 3, ev
    finally:
        sch_layout.layout_schematic = orig_layout
        ed._pcb_router, ed._ensure_pcb_active, ed._prefer_visible = orig_router, orig_act, orig_prefer
    print("  [OK] sch_layout 验收证据 / pcb_check_drc DRC 证据")


def test_eda_manifest_all_v2_and_high_verify():
    from cortexia_plugins import discover_plugins
    from cortexia_tool_runtime import check_tool_runtime, resolve_tool_spec
    plugins = discover_plugins()
    eda = plugins["eda"]
    assert len(eda.tools) == 113, len(eda.tools)
    high = [t for t in eda.tools if t.risk == "high"]
    assert len(high) == 37, len(high)
    for t in eda.tools:
        spec = resolve_tool_spec(t.name, t, "eda")
        assert spec["v2_declared"], t.name
        assert spec["timeout_ms"] <= 600000, t.name
        if spec["risk"] == "high":
            assert isinstance(t.verify, dict) and t.verify.get("kind") in ("self", "tools", "none"), t.name
            if t.verify.get("kind") == "none":
                assert t.verify.get("reason"), t.name
        if spec["effect"] in ("write", "external"):
            assert isinstance(t.verify, dict) and t.verify.get("kind"), t.name
    report = check_tool_runtime(plugins)
    assert report["problems"] == [], report["problems"]
    assert report["warnings"] == [], report["warnings"]
    eda_names = {t.name for t in eda.tools}
    assert not (set(report["legacy_tools"]) & eda_names)
    print("  [OK] EDA 113 工具全部 v2，37 个 high 工具逐个有 verify，tool check 无问题")


def _run_all():
    tests = [
        test_local_job_submit_progress_wait,
        test_job_timeout_and_failure,
        test_job_cancel_and_task_propagation,
        test_job_restart_marks_interrupted,
        test_job_plugin_status_wait_cancel_and_external,
        test_job_plugin_manifest_v2,
        test_tool_undo_from_ledger_and_alias,
        test_eda_run_error_mapping,
        test_eda_run_waiting_progress_and_abort,
        test_eda_wrapper_invoke_business,
        test_eda_wrapper_locks_and_export_verify,
        test_eda_wrapper_sch_layout_and_drc_evidence,
        test_eda_manifest_all_v2_and_high_verify,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run_all())
