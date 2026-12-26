#!/usr/bin/env python3
"""test_tool_runtime_workspace_plugins.py — 工具运行时 Phase 3 测试

覆盖：工作区工具 v2 封套 / 回读与进程证据 / 写锁 / 超时杀树 / spill artifacts、
legacy 清零与 tool check --strict、localclaw self verify、component-hub 外部错误码、
hardware 回读证据、轻量插件错误码推断。

运行:
    python -I tests/test_tool_runtime_workspace_plugins.py
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_plugins as cp
import cortexia_tool_runtime as rt
from cortexia_permissions import ToolPermission
from cortexia_workspace import Workspace
from cortexia_workspace_tools import (
    WorkspaceToolContext, tool_apply_patch, tool_execute_command, tool_write_file,
)

_META = rt.META_KEY


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ctx(tmp: Path, **kwargs):
    return WorkspaceToolContext(
        tmp, ToolPermission("auto"), workspace=Workspace(tmp), **kwargs)


# ---------------------------------------------------------------------------


def test_workspace_specs_and_legacy_zero():
    report = rt.check_tool_runtime(strict=True)
    assert report["ok"] is True, report
    assert report["problems"] == [] and report["warnings"] == [], report
    assert report["legacy"] == 0, report
    assert report["v2"] == report["total"] >= 247, report
    for name in WORKSACE_NAMES:
        spec = rt.resolve_tool_spec(name)
        assert spec["v2_declared"] is True, (name, spec)
    assert rt.resolve_tool_spec("write_file")["verify"]["require"] == ["readback"]
    assert rt.resolve_tool_spec("execute_command")["verify"]["require"] == ["process"]
    print(f"  [OK] {report['total']} 工具全部 v2，legacy=0，strict 通过")


WORKSACE_NAMES = ("read_file", "list_dir", "glob_files", "grep_search",
                  "write_file", "apply_patch", "execute_command")


def test_workspace_write_readback_evidence():
    tmp = Path(tempfile.mkdtemp(prefix="cx_p3_ws_"))
    ctx = _ctx(tmp)
    r = tool_write_file({"path": "a/b.txt", "content": "hello\nworld\n"}, ctx)
    assert r["success"] is True and r["path"] == "a/b.txt", r
    meta = r[_META]
    assert meta["spec_version"] == 2 and meta["status"] == "success", meta
    ev = meta["evidence"][0]
    assert ev["kind"] == "readback" and ev["ok"] is True, ev
    expected = "hello\nworld\n".replace("\n", os.linesep).encode("utf-8")
    assert ev["bytes"] == len(expected) and ev["expected_bytes"] == len("hello\nworld\n"), ev
    assert ev["lines"] == 2 and len(ev["sha256"]) == 64, ev
    import hashlib
    assert ev["sha256"] == hashlib.sha256(expected).hexdigest()
    # execute_one 出口仍是 v2 且顶层字段不变
    res = ctx.execute_one("write_file", {"path": "c.txt", "content": "x", "overwrite": True})
    assert res["success"] is True and res["_meta"]["spec_version"] == 2, res
    print("  [OK] write_file 回读证据（hash / bytes / lines）")


def test_workspace_apply_patch_readback_evidence():
    tmp = Path(tempfile.mkdtemp(prefix="cx_p3_patch_"))
    ctx = _ctx(tmp)
    (tmp / "code.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    legacy = tool_apply_patch({"path": "code.py", "old_text": "two", "new_text": "TWO\n2"}, ctx)
    assert legacy["ok"] is True, legacy
    ev = legacy[_META]["evidence"][0]
    assert ev["kind"] == "readback" and ev["ok"] is True and ev["op"] == "update", ev
    assert ev["changes"]["lines_added"] == 1 and ev["changes"]["lines_removed"] == 0, ev
    assert legacy[_META]["status"] == "success"

    # 多 hunk 修改同一文件：按最终状态校验，不应误报
    patch = (
        "*** Begin Patch\n"
        "*** Update File: code.py\n@@\n-one\n+ONE\n*** Update File: code.py\n@@\n-TWO\n+TWO2\n"
        "*** End Patch"
    )
    res = tool_apply_patch({"patchText": patch}, ctx)
    assert res["ok"] is True, res
    assert res["_meta"]["status"] == "success", res["_meta"]
    assert len(res["_meta"]["evidence"]) == 1 and res["_meta"]["evidence"][0]["ok"] is True
    assert (tmp / "code.py").read_text(encoding="utf-8") == "ONE\nTWO2\n2\nthree\n"
    print("  [OK] apply_patch 回读证据（含同文件多 hunk）")


def test_execute_command_process_evidence_and_timeout():
    tmp = Path(tempfile.mkdtemp(prefix="cx_p3_cmd_"))
    ctx = _ctx(tmp)
    r = tool_execute_command({"command": "echo p3-ok", "timeout_seconds": 10}, ctx)
    assert r["exit_code"] == 0 and "p3-ok" in r["stdout"], r
    meta = r[_META]
    assert meta["spec_version"] == 2 and meta["status"] == "success", meta
    ev = meta["evidence"][0]
    assert ev["kind"] == "process" and ev["ok"] is True, ev
    assert ev["exit_code"] == 0 and ev["killed"] is False and ev["killed_tree"] is False
    assert ev["duration_ms"] >= 0 and ev["cwd"] == ".", ev

    bad = tool_execute_command({"command": "exit 7", "timeout_seconds": 10}, ctx)
    assert bad["exit_code"] == 7, bad
    assert bad[_META]["evidence"][0]["ok"] is False
    assert bad[_META]["evidence"][0]["exit_code"] == 7

    started = time.monotonic()
    timed = tool_execute_command({"command": "sleep 5", "timeout_seconds": 1}, ctx)
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, elapsed
    assert timed["ok"] is False and timed["error_code"] == "TIMEOUT", timed
    assert timed[_META]["status"] == "timeout", timed[_META]
    tev = timed[_META]["evidence"][0]
    assert tev["killed"] is True and tev["ok"] is False, tev
    if os.name == "nt":
        assert tev["killed_tree"] is True, tev
    print("  [OK] execute_command 进程证据 + 超时杀树")


def test_execute_command_write_lock():
    tmp = Path(tempfile.mkdtemp(prefix="cx_p3_lock_"))
    ctx = _ctx(tmp)

    def _busy(*a, **k):
        raise rt.ResourceBusy("workspace:write", "holder-run", "other")

    ctx.lock = _busy
    r = tool_execute_command({"command": "touch x.txt", "timeout_seconds": 5}, ctx)
    assert r["ok"] is False and r["error_code"] == "BUSY", r
    assert r["holder_run_id"] == "holder-run" and r["holder_tool"] == "other", r
    # 只读命令不拿锁（echo 不会触发 ctx.lock）
    r2 = tool_execute_command({"command": "echo hi", "timeout_seconds": 5}, ctx)
    assert r2["exit_code"] == 0, r2
    print("  [OK] execute_command 写命令拿 workspace:write 锁")


def test_spill_path_into_artifacts():
    import cortexia_workspace
    tmp = Path(tempfile.mkdtemp(prefix="cx_p3_spill_"))
    old = cortexia_workspace.DEFAULT_WORKSPACE
    cortexia_workspace.DEFAULT_WORKSPACE = tmp
    try:
        mod = _load(VAULT_DIR / "cortexia-ai.py", "cx_ai_phase3_spill")
        result = {"ok": True, "content": "x" * 50000,
                  "_meta": {"spec_version": 2, "status": "success", "artifacts": []}}
        text = mod._tool_result_text(result, session_id="sess1", tool_name="read_file")
        assert "全文已保存到工作区" in text, text[:200]
        arts = result["_meta"]["artifacts"]
        assert any(a.get("kind") == "spill" for a in arts), arts
        item = [a for a in arts if a.get("kind") == "spill"][0]
        assert item["path"].startswith(".spill/sess1/"), item
        assert (tmp / item["path"]).is_file(), item
    finally:
        cortexia_workspace.DEFAULT_WORKSPACE = old
    print("  [OK] spill 路径写入 _meta.artifacts")


def test_localclaw_self_verify_and_error_codes():
    mod = _load(VAULT_DIR / "plugins" / "localclaw" / "tools.py", "cx_claw_p3")
    orig_exec, orig_verify = mod._execute, mod._verify_after
    try:
        mod._execute = lambda tool, args, ctx: {
            "ok": True, "x": 1, "y": 2, "screenshot": "C:/tmp/shot.png"}
        r = mod.execute("claw_click", {"x": 1, "y": 2}, object())
        meta = r[_META]
        assert r["ok"] is True and meta["spec_version"] == 2 and meta["status"] == "success"
        assert meta["evidence"][0]["kind"] == "self" and meta["evidence"][0]["ok"] is True
        assert meta["artifacts"] == [{"kind": "image", "path": "C:/tmp/shot.png"}]

        mod._verify_after = lambda args, window="": {
            "expect": args["expect"], "verified": True, "verify_method": "ocr"}
        r2 = mod.execute("claw_click", {"x": 1, "y": 2, "expect": "设置"}, object())
        assert r2["ok"] is True and r2[_META]["status"] == "success", r2
        ev = r2[_META]["evidence"][0]
        assert ev["kind"] == "verify" and ev["ok"] is True and ev["method"] == "ocr", ev

        mod._verify_after = lambda args, window="": {
            "expect": args["expect"], "verified": False, "verify_method": "ocr"}
        r3 = mod.execute("claw_click", {"x": 1, "y": 2, "expect": "设置"}, object())
        assert r3["ok"] is False and r3["error_code"] == "VERIFY_FAILED", r3
        assert r3[_META]["status"] == "partial", r3[_META]
        assert r3[_META]["evidence"][0]["ok"] is False

        mod._execute = lambda tool, args, ctx: {
            "ok": False, "error": "找不到窗口: 记事本"}
        r4 = mod.execute("claw_activate_window", {"window": "记事本"}, object())
        assert r4["ok"] is False and r4["error_code"] == "NOT_FOUND", r4
        assert r4[_META]["status"] == "failed", r4[_META]
    finally:
        mod._execute, mod._verify_after = orig_exec, orig_verify
    print("  [OK] localclaw self verify 证据 + 错误码")


def test_component_hub_external_errors_and_busy():
    mod = _load(VAULT_DIR / "plugins" / "component-hub" / "tools.py", "cx_ch_p3")
    orig_call = mod._call
    try:
        def boom(*a, **k):
            raise mod._ServiceError("timed out")
        mod._call = boom
        r = mod.execute("ch_status", {}, object())
        assert r["ok"] is False and r["error_code"] == "TIMEOUT", r
        assert r[_META]["status"] == "timeout", r[_META]

        def refused(*a, **k):
            raise mod._ServiceError("connection refused")
        mod._call = refused
        r2 = mod.execute("ch_status", {}, object())
        assert r2["ok"] is False and r2["error_code"] == "EXTERNAL_UNAVAILABLE", r2

        mod._call = lambda *a, **k: (409, {"message": "busy"})
        r3 = mod.execute("ch_add", {"name": "10k"}, object())
        assert r3["ok"] is False and r3["error_code"] == "BUSY", r3

        mod._call = lambda *a, **k: (200, {"success": True, "components": [], "total": 0})
        r4 = mod.execute("ch_search", {}, object())
        assert r4["ok"] is True and r4[_META]["spec_version"] == 2, r4
    finally:
        mod._call = orig_call

    class BusyCtx:
        def lock(self, *a, **k):
            raise rt.ResourceBusy("component-hub:write", "holder-run", "ch_add")

    r5 = mod.execute("ch_add", {"name": "x"}, BusyCtx())
    assert r5["ok"] is False and r5["error_code"] == "BUSY", r5
    assert "holder-run" in r5["error"], r5

    class ExportCtx:
        vault_dir = Path(tempfile.mkdtemp(prefix="cx_p3_ch_"))
    mod._call = lambda *a, **k: (200, {"raw": "a,b\n"})
    try:
        r6 = mod.execute("ch_export", {"format": "csv"}, ExportCtx())
        assert r6["ok"] is True and r6[_META]["status"] == "success", r6
        ev = r6[_META]["evidence"][0]
        assert ev["kind"] == "file" and ev["ok"] is True and ev["bytes"] > 0, ev
        assert r6[_META]["artifacts"][0]["path"].endswith(".csv")
    finally:
        mod._call = orig_call
    print("  [OK] component-hub EXTERNAL_UNAVAILABLE / BUSY / TIMEOUT + 导出证据")


def test_hardware_readback_and_lightweight_error_codes():
    mod = _load(VAULT_DIR / "plugins" / "hardware" / "tools.py", "cx_hw_p3")
    ok = mod._with_meta("hw_command", {
        "ok": True, "device": "desk_lamp", "changed": True, "online": "online",
        "state_before": {"on": 0}, "state_after": {"on": 1}, "note": "状态已变化，指令生效"})
    assert ok[_META]["status"] == "success", ok
    ev = ok[_META]["evidence"][0]
    assert ev["kind"] == "readback" and ev["ok"] is True and ev["changed"] is True, ev

    bad = mod._with_meta("hw_status", {"ok": False, "error": "缺少 paho-mqtt，先 pip install paho-mqtt"})
    assert bad["error_code"] == "EXTERNAL_UNAVAILABLE", bad
    assert bad[_META]["status"] == "failed" and bad[_META]["error"]["category"] == "external"

    # 轻量插件只返回 error 文本时，框架按 v2 推断错误码
    spec = {"v2_declared": True}
    r = rt.normalize_result({"ok": False, "error": "缺少 title（要做的事）"}, tool="schedule_add", spec=spec)
    assert r["error_code"] == "INVALID_ARG" and r[_META]["spec_version"] == 2, r
    r2 = rt.normalize_result({"ok": False, "error": "command timed out"}, tool="watch_scan", spec=spec)
    assert r2["error_code"] == "TIMEOUT" and r2[_META]["status"] == "timeout", r2
    assert rt.infer_error_code("component-hub 服务不可用: ...") == "EXTERNAL_UNAVAILABLE"
    assert rt.infer_error_code("HTTP 409: busy") == "BUSY"
    print("  [OK] hardware 回读证据 + 轻量插件错误码推断")


def test_hardware_verified_semantics():
    """hw_command 不能把 uptime 心跳当成"已生效"，未确认时必须标 partial。"""
    mod = _load(VAULT_DIR / "plugins" / "hardware" / "tools.py", "cx_hw_sem")

    # uptime 变了但亮度没变：去掉易变字段后应判定"无实质变化"，且指令未达成
    before = {"on": 1, "bri": 140, "pct": 55, "uptime": 1000}
    after_heartbeat = {"on": 1, "bri": 140, "pct": 55, "uptime": 2000}
    assert mod._strip_volatile(before) == mod._strip_volatile(after_heartbeat)
    assert mod._expect_met("dim", 10, before, after_heartbeat) is False

    # 真正 dim 下来才算生效
    after_dim = {"on": 1, "bri": 102, "pct": 40, "uptime": 2000}
    assert mod._expect_met("dim", 10, before, after_dim) is True
    # 绝对亮度按目标值判定，已在目标值也算成功
    assert mod._expect_met("brightness", 55, before, before) is True
    assert mod._expect_met("brightness", 30, before, before) is False

    # verified=False + 在线 -> partial / VERIFY_FAILED
    r = mod._with_meta("hw_command", {
        "ok": True, "device": "desk_lamp", "changed": False, "verified": False,
        "online": "online", "state_before": before,
        "state_after": before, "note": "回读未确认生效"})
    assert r[_META]["status"] == "partial", r
    assert r.get("error_code") == "VERIFY_FAILED", r
    assert r[_META]["evidence"][0]["ok"] is False, r

    # 中文别名"台灯"能按 label 匹配到 desk_lamp
    cfg = mod.load_config()
    assert mod._find_device(cfg, "台灯") is not None
    assert mod._find_device(cfg, "台灯")["name"] == "desk_lamp"
    print("  [OK] hardware 生效判定（忽略 uptime / 预期匹配 / 中文别名）")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"  FAIL {fn.__name__}: {exc}")
            traceback.print_exc()
    total = len(tests)
    print(f"\n{total - failed}/{total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
