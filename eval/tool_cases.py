#!/usr/bin/env python3
"""tool_cases.py — Phase 4 工具闭环固定用例 + 指标报告

离线可跑，不依赖真实 EDA / 桌面 / 网络：
  pcb 路由 fixture（位图布线器）、write_file + 回读验证、execute_command 超时杀树、
  Esc / task 中止、job 取消、外部服务不可达、并发锁冲突。

产出 eval/tool_report.json：
  case_pass_rate / 成功率 / partial 率 / 耗时 P50/P95 / 最长无进度时间 / 中止延迟 /
  verify 覆盖率 / 自动重试次数 / 账本完整率，以及与上一次报告的 baseline 对比。

用法：
  python eval/tool_cases.py
  python eval/tool_cases.py --report eval/tool_report.json --baseline eval/tool_report.json
  python eval/tool_cases.py --no-baseline
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cortexia_abort as abort_mod  # noqa: E402
import cortexia_jobs as jobs_mod  # noqa: E402
import cortexia_tool_runtime as rt  # noqa: E402
from cortexia_permissions import ToolPermission  # noqa: E402
from cortexia_workspace import Workspace  # noqa: E402
from cortexia_workspace_tools import WorkspaceToolContext  # noqa: E402

DEFAULT_REPORT = ROOT / "eval" / "tool_report.json"
BOX = {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 500}

LEDGER_REQUIRED = (
    "ts", "run_id", "session", "task_id", "tool", "plugin", "risk", "effect",
    "args_digest", "args_keys", "args", "status", "error_code", "duration_ms",
    "progress_events", "retries", "evidence_ok", "undo_token", "restore_tool",
    "undo_kind", "resource", "aborted", "timeout_ms",
)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


def _longest_gap_ms(start: float, end: float, events: list[float]) -> float:
    pts = [start] + sorted(t for t in events if start <= t <= end) + [end]
    if len(pts) < 2:
        return max(0.0, (end - start) * 1000.0)
    return max(0.0, max(pts[i + 1] - pts[i] for i in range(len(pts) - 1)) * 1000.0)


def _pad(net, x, y, number="1", layer=1):
    return {"number": number, "net": net, "x": x, "y": y, "layer": layer,
            "pad": ["RECT", 20, 20]}


def _comp(designator, x, y, pad):
    return {"id": "c-" + designator, "designator": designator, "x": x, "y": y,
            "rotation": 0, "layer": 1,
            "bbox": {"minX": x - 30, "minY": y - 30, "maxX": x + 30, "maxY": y + 30},
            "pads": [pad]}


def _line(net, a, b, layer=1, w=8.0):
    return {"id": f"l-{net}-{a[0]}-{a[1]}-{b[0]}-{b[1]}", "net": net,
            "layer": layer, "a": list(a), "b": list(b), "w": w}


def _router_opts(**extra):
    opts = {"box": BOX, "grid": 5, "clearance": 4, "track": 8,
            "skip_nets": [], "keep_existing": True,
            "keepouts": [], "silk_boxes": []}
    opts.update(extra)
    return opts


def _ring_data():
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


# ---------------------------------------------------------------------------
# 固定用例
# ---------------------------------------------------------------------------

def case_pcb_route_fixture(_env):
    router = _load(ROOT / "cortexia_pcb_router.py", "cx_eval_pcb_router")
    events: list[float] = []

    def progress(_ev):
        events.append(time.monotonic())

    data = {
        "components": [
            _comp("U1", 150, 200, _pad("SIG", 150, 200)),
            _comp("U2", 650, 200, _pad("SIG", 650, 200)),
        ],
        "lines": [], "vias": [], "silk": [],
    }
    opts = _router_opts(nets=["SIG"], net_order=["SIG"], progress=progress)
    segs, vias, stats, _pads, _box = router._build_router(data, opts)
    ok = bool(stats.get("SIG", {}).get("ok")) and bool(segs)
    return {
        "status": "success" if ok else "failed",
        "expected": ["success"],
        "ok": ok,
        "detail": f"SIG edges={len(segs)} expanded={stats.get('SIG', {}).get('expanded')}",
        "verify_evidence": bool(segs),
        "event_times": events,
    }


def case_pcb_route_partial_budget(_env):
    router = _load(ROOT / "cortexia_pcb_router.py", "cx_eval_pcb_router_partial")
    events: list[float] = []

    def progress(_ev):
        events.append(time.monotonic())

    data = _ring_data()
    opts = _router_opts(nets=["SIG", "EASY"], net_order=["SIG", "EASY"],
                        node_budget=800, net_budget=100_000, progress=progress)
    _segs, _vias, stats, _pads, _box = router._build_router(data, opts)
    sig = stats.get("SIG") or {}
    easy = stats.get("EASY") or {}
    partial = (not sig.get("ok")) and sig.get("reason") == "budget" and bool(easy.get("ok"))
    return {
        "status": "partial" if partial else "failed",
        "expected": ["partial"],
        "ok": partial,
        "detail": f"SIG reason={sig.get('reason')} expanded={sig.get('expanded')}; EASY ok={easy.get('ok')}",
        "verify_evidence": bool(easy.get("ok")),
        "event_times": events,
    }


def case_write_and_verify(env):
    tmp = env["root"] / "write_case"
    tmp.mkdir(parents=True, exist_ok=True)
    events: list[float] = []
    ctx = WorkspaceToolContext(
        tmp, ToolPermission("trust"), workspace=Workspace(tmp),
        session_id="eval-write", registry=rt.RunRegistry(),
        locks=rt.ResourceLocks(), ledger=env["ledger"],
        on_progress=lambda _ev: events.append(time.monotonic()))

    def progress_wrapped(ev):
        events.append(time.monotonic())
    # on_progress 回调是在建 ctx 时传入的，上面已记录时间
    res = ctx.execute_one("write_file", {"path": "notes/eval.txt", "content": "phase4\nok"})
    read = ctx.execute_one("read_file", {"path": "notes/eval.txt"})
    meta = res.get(rt.META_KEY) or {}
    ev = (meta.get("evidence") or [{}])[0]
    ok = (meta.get("status") == "success" and ev.get("ok") is True
          and ev.get("kind") == "readback" and read.get("content") == "phase4\nok")
    return {
        "status": meta.get("status") or "failed",
        "expected": ["success"],
        "ok": ok,
        "detail": f"evidence kind={ev.get('kind')} sha256={str(ev.get('sha256') or '')[:12]} bytes={ev.get('bytes')}",
        "verify_evidence": bool(ev.get("ok")),
        "event_times": events,
    }


def case_command_timeout_kill_tree(env):
    tmp = env["root"] / "timeout_case"
    tmp.mkdir(parents=True, exist_ok=True)
    events: list[float] = []
    ctx = WorkspaceToolContext(
        tmp, ToolPermission("trust"), workspace=Workspace(tmp),
        session_id="eval-timeout", registry=rt.RunRegistry(),
        locks=rt.ResourceLocks(), ledger=env["ledger"],
        on_progress=lambda _ev: events.append(time.monotonic()))
    res = ctx.execute_one("execute_command", {"command": "sleep 5", "timeout_seconds": 1})
    meta = res.get(rt.META_KEY) or {}
    ev = (meta.get("evidence") or [{}])[0]
    ok = (meta.get("status") == "timeout" and res.get("error_code") == "TIMEOUT"
          and ev.get("killed") is True and ev.get("kind") == "process")
    return {
        "status": meta.get("status") or "failed",
        "expected": ["timeout"],
        "ok": ok,
        "detail": f"killed={ev.get('killed')} killed_tree={ev.get('killed_tree')} timeout_s=1",
        "verify_evidence": bool(ev.get("kind") == "process"),
        "event_times": events,
    }


def case_abort_escape(env):
    tmp = env["root"] / "abort_case"
    tmp.mkdir(parents=True, exist_ok=True)
    events: list[float] = []
    task_id = "eval-abort-task"
    abort_mod.reset_task(task_id)
    ctx = WorkspaceToolContext(
        tmp, ToolPermission("trust"), workspace=Workspace(tmp),
        session_id="eval-abort", task_id=task_id, registry=rt.RunRegistry(),
        locks=rt.ResourceLocks(), ledger=env["ledger"],
        on_progress=lambda _ev: events.append(time.monotonic()))
    box: dict = {}

    def worker():
        box["result"] = ctx.execute_one(
            "execute_command", {"command": "sleep 10", "timeout_seconds": 20})
        box["returned"] = time.monotonic()

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    time.sleep(0.8)  # 等 bash 启动并进入轮询
    t_abort = time.monotonic()
    abort_mod.abort_task(task_id, "eval Esc")
    th.join(5.0)
    latency_ms = max(0.0, (box.get("returned", time.monotonic()) - t_abort) * 1000.0)
    abort_mod.reset_task(task_id)
    res = box.get("result") or {}
    meta = res.get(rt.META_KEY) or {}
    ok = (not th.is_alive() and meta.get("status") == "aborted"
          and res.get("error_code") == "ABORTED")
    return {
        "status": meta.get("status") or ("failed" if th.is_alive() else "failed"),
        "expected": ["aborted"],
        "ok": ok,
        "detail": f"abort_latency_ms={latency_ms:.1f}",
        "verify_evidence": False,
        "abort_latency_ms": round(latency_ms, 1),
        "event_times": events,
    }


def case_job_cancel(env):
    root = env["root"] / "job_case"
    root.mkdir(parents=True, exist_ok=True)

    def work(progress, cancel_event):
        for i in range(200):
            if cancel_event.is_set():
                return {"ok": False, "error": "cancelled", "error_code": "ABORTED"}
            progress("run", f"step {i}", i, 200)
            time.sleep(0.02)
        return {"ok": True}

    job = jobs_mod.submit("eval_job", work, root=root,
                          task_id="eval-job-task", session_id="eval-job")
    job_id = job["id"]
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        snap = jobs_mod.get(job_id, root)
        if snap and int(snap.get("progress_events") or 0) >= 1:
            break
        time.sleep(0.02)
    t_cancel = time.monotonic()
    canc = jobs_mod.cancel(job_id, root=root, source="eval cancel")
    final = jobs_mod.wait(job_id, timeout_s=2.0, root=root)
    latency_ms = max(0.0, (time.monotonic() - t_cancel) * 1000.0)
    status = (final or {}).get("status") or "missing"
    ok = bool(canc.get("ok")) and status == "cancelled"
    return {
        "status": "cancelled" if status == "cancelled" else status,
        "expected": ["cancelled"],
        "ok": ok,
        "detail": f"job_id={job_id} cancel_latency_ms={latency_ms:.1f} status={status}",
        "verify_evidence": False,
        "job_cancel_latency_ms": round(latency_ms, 1),
        "event_times": [],
    }


def case_external_service_unreachable(env):
    import cortexia_plugins as cp
    orig_load = cp.load_plugin_module

    def load_with_refused(plugin):
        module = orig_load(plugin)
        if plugin.name == "component-hub":
            def refused(*_a, **_k):
                raise module._ServiceError("connection refused")
            module._call = refused
        return module

    tmp = env["root"] / "external_case"
    tmp.mkdir(parents=True, exist_ok=True)
    events: list[float] = []
    ctx = WorkspaceToolContext(
        tmp, ToolPermission("trust"), workspace=Workspace(tmp),
        session_id="eval-external", registry=rt.RunRegistry(),
        locks=rt.ResourceLocks(), ledger=env["ledger"],
        on_progress=lambda _ev: events.append(time.monotonic()))
    cp.load_plugin_module = load_with_refused
    try:
        res = ctx.execute_one("ch_status", {})
    finally:
        cp.load_plugin_module = orig_load
    meta = res.get(rt.META_KEY) or {}
    ok = (res.get("error_code") == "EXTERNAL_UNAVAILABLE"
          and meta.get("status") == "failed" and len(events) >= 1)
    return {
        "status": meta.get("status") or "failed",
        "expected": ["failed"],
        "ok": ok,
        "detail": (f"error_code={res.get('error_code')} "
                   f"category={(meta.get('error') or {}).get('category')} "
                   f"auto_retry=1"),
        "verify_evidence": False,
        "event_times": events,
    }


def case_lock_conflict(env):
    tmp = env["root"] / "lock_case"
    tmp.mkdir(parents=True, exist_ok=True)
    locks = rt.ResourceLocks()
    ready = threading.Event()
    release = threading.Event()

    def holder():
        tok = locks.acquire("workspace:write", mode="exclusive", timeout_s=1.0,
                            run_id="eval-holder", tool="holder")
        try:
            ready.set()
            release.wait(3.0)
        finally:
            tok.release()

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    try:
        assert ready.wait(1.0), "holder 未拿到锁"
        ctx = WorkspaceToolContext(
            tmp, ToolPermission("trust"), workspace=Workspace(tmp),
            session_id="eval-lock", registry=rt.RunRegistry(), locks=locks,
            ledger=env["ledger"])
        res = ctx.execute_one("write_file", {
            "path": "locked.txt", "content": "x", "timeout_ms": 600})
    finally:
        release.set()
        th.join(2.0)
    meta = res.get(rt.META_KEY) or {}
    ok = res.get("error_code") == "BUSY" and meta.get("status") == "failed"
    return {
        "status": meta.get("status") or "failed",
        "expected": ["failed"],
        "ok": ok,
        "detail": f"error_code={res.get('error_code')} holder={res.get('holder_run_id')}",
        "verify_evidence": False,
        "event_times": [],
    }


CASES = [
    ("pcb_route_fixture", "PCB 布线 fixture（离线位图路由器）", case_pcb_route_fixture),
    ("pcb_route_partial_budget", "PCB 布线预算耗尽 → partial", case_pcb_route_partial_budget),
    ("write_and_verify", "write_file + 回读证据验证", case_write_and_verify),
    ("command_timeout_kill_tree", "execute_command 超时杀进程树", case_command_timeout_kill_tree),
    ("abort_esc", "Esc / task 中止延迟", case_abort_escape),
    ("job_cancel", "job 提交、进度、取消", case_job_cancel),
    ("external_unreachable", "外部服务不可达 → EXTERNAL_UNAVAILABLE", case_external_service_unreachable),
    ("lock_conflict", "并发锁冲突 → BUSY", case_lock_conflict),
]


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------

def _verify_coverage() -> dict:
    from cortexia_plugins import discover_plugins, plugin_tools
    from cortexia_workspace_tools import WORKSPACE_TOOL_FUNCTIONS

    total = 0
    covered = 0
    tools_total = 0
    for name, (plugin, tool) in plugin_tools(discover_plugins()).items():
        spec = rt.resolve_tool_spec(name, tool, plugin.name)
        tools_total += 1
        if spec["effect"] in ("write", "external"):
            total += 1
            v = spec.get("verify")
            if isinstance(v, dict) and str(v.get("kind") or "") not in ("", "none"):
                covered += 1
    for name in WORKSPACE_TOOL_FUNCTIONS:
        spec = rt.resolve_tool_spec(name)
        tools_total += 1
        if spec["effect"] in ("write", "external"):
            total += 1
            v = spec.get("verify")
            if isinstance(v, dict) and str(v.get("kind") or "") not in ("", "none"):
                covered += 1
    return {
        "write_external_tools": total,
        "with_verify": covered,
        "ratio": round(covered / total, 4) if total else 1.0,
        "tools_total": tools_total,
    }


def _ledger_stats(path: Path) -> dict:
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    complete = [r for r in rows if all(k in r for k in LEDGER_REQUIRED)]
    return {
        "rows": len(rows),
        "complete_rows": len(complete),
        "missing_rows": len(rows) - len(complete),
        "completeness": round(len(complete) / len(rows), 4) if rows else 1.0,
        "retries": sum(int(r.get("retries") or 0) for r in rows),
    }


def _flatten(obj: dict, prefix: str = "") -> dict:
    out: dict = {}
    for k, v in (obj or {}).items():
        key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[key] = v
    return out


def run_eval(report_path: Path, baseline_path: Path | None) -> dict:
    tmp_root = Path(tempfile.mkdtemp(prefix="cx_tool_eval_"))
    env = {"root": tmp_root, "ledger": rt.RunLedger(tmp_root / "tool_runs.jsonl")}
    case_results = []
    try:
        for cid, desc, fn in CASES:
            t0 = time.monotonic()
            try:
                raw = fn(env)
                raw = dict(raw or {})
            except Exception as exc:  # noqa: BLE001
                raw = {
                    "status": "error",
                    "expected": [],
                    "ok": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc()[-1000:],
                    "event_times": [],
                }
            t1 = time.monotonic()
            events = [t for t in raw.pop("event_times", []) if t0 <= t <= t1]
            duration_ms = max(0.0, (t1 - t0) * 1000.0)
            longest = _longest_gap_ms(t0, t1, events)
            case = {
                "id": cid,
                "description": desc,
                "status": raw.get("status") or "failed",
                "expected": raw.get("expected") or [],
                "passed": bool(raw.get("ok")) and (raw.get("status") in (raw.get("expected") or [])),
                "duration_ms": round(duration_ms, 1),
                "progress_events": len(events),
                "longest_no_progress_ms": round(longest, 1),
                "verify_evidence": bool(raw.get("verify_evidence")),
                "detail": raw.get("detail") or "",
            }
            for key in ("abort_latency_ms", "job_cancel_latency_ms"):
                if raw.get(key) is not None:
                    case[key] = raw[key]
            if raw.get("traceback"):
                case["traceback"] = raw["traceback"]
            case_results.append(case)
        ledger = _ledger_stats(tmp_root / "tool_runs.jsonl")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    n = len(case_results)
    passed = sum(1 for c in case_results if c["passed"])
    counts: dict[str, int] = {}
    for c in case_results:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    durations = [c["duration_ms"] for c in case_results]
    abort_lat = next((c.get("abort_latency_ms") for c in case_results
                      if c["id"] == "abort_esc"), None)
    job_lat = next((c.get("job_cancel_latency_ms") for c in case_results
                    if c["id"] == "job_cancel"), None)
    coverage = _verify_coverage()
    try:
        from cortexia_tool_runtime import check_tool_runtime
        check = check_tool_runtime(strict=False)
        registry = {"v2": check.get("v2", 0), "legacy": check.get("legacy", 0),
                    "problems": len(check.get("problems") or []),
                    "warnings": len(check.get("warnings") or [])}
    except Exception as exc:  # noqa: BLE001
        registry = {"error": str(exc)}
    metrics = {
        "case_pass_rate": round(passed / n, 4) if n else 0.0,
        "success_rate": round(counts.get("success", 0) / n, 4) if n else 0.0,
        "partial_rate": round(counts.get("partial", 0) / n, 4) if n else 0.0,
        "status_counts": counts,
        "duration_ms": {
            "p50": round(_percentile(durations, 0.50), 1),
            "p95": round(_percentile(durations, 0.95), 1),
            "max": round(max(durations) if durations else 0.0, 1),
        },
        "longest_no_progress_ms": round(max(
            (c["longest_no_progress_ms"] for c in case_results), default=0.0), 1),
        "abort_latency_ms": abort_lat,
        "job_cancel_latency_ms": job_lat,
        "verify_coverage": coverage,
        "auto_retries": ledger.get("retries", 0),
        "auto_retry_enabled": True,
        "ledger_completeness": ledger,
        "registry": registry,
    }

    baseline = None
    if baseline_path is not None and baseline_path.is_file():
        try:
            old = json.loads(baseline_path.read_text(encoding="utf-8"))
            old_metrics = old.get("metrics")
            if isinstance(old_metrics, dict):
                old_flat = _flatten(old_metrics)
                new_flat = _flatten(metrics)
                delta = {}
                for k, v in new_flat.items():
                    if k in old_flat:
                        delta[k] = round(v - old_flat[k], 4)
                baseline = {
                    "source": str(baseline_path),
                    "generated_at": old.get("generated_at"),
                    "metrics": old_metrics,
                    "delta": delta,
                }
        except Exception:
            baseline = None

    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "phase": "Phase 4",
        "spec_version": 2,
        "cases_total": n,
        "cases_passed": passed,
        "metrics": metrics,
        "baseline": baseline,
        "cases": case_results,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 4 工具闭环固定用例与指标报告")
    parser.add_argument("--report", default=str(DEFAULT_REPORT),
                        help="报告输出路径，默认 eval/tool_report.json")
    parser.add_argument("--baseline", default=None,
                        help="基线报告路径；默认读 --report 已有的内容")
    parser.add_argument("--no-baseline", action="store_true", help="不与旧报告对比")
    args = parser.parse_args(argv)

    report_path = Path(args.report)
    if args.no_baseline:
        baseline_path = None
    elif args.baseline:
        baseline_path = Path(args.baseline)
    else:
        baseline_path = report_path if report_path.is_file() else None

    report = run_eval(report_path, baseline_path)
    m = report["metrics"]
    print(f"tool_cases: {report['cases_passed']}/{report['cases_total']} passed "
          f"(pass_rate={m['case_pass_rate']})")
    print(f"  outcomes: {m['status_counts']}")
    print(f"  duration_ms: p50={m['duration_ms']['p50']} p95={m['duration_ms']['p95']} "
          f"max={m['duration_ms']['max']}")
    print(f"  longest_no_progress_ms={m['longest_no_progress_ms']} "
          f"abort_latency_ms={m['abort_latency_ms']}")
    print(f"  verify_coverage={m['verify_coverage']['with_verify']}/"
          f"{m['verify_coverage']['write_external_tools']} "
          f"ledger_completeness={m['ledger_completeness']['completeness']}")
    if report.get("baseline"):
        print(f"  baseline: {report['baseline']['source']} delta={len(report['baseline']['delta'])} keys")
    print(f"report: {report_path}")
    for c in report["cases"]:
        if not c["passed"]:
            print(f"  FAIL {c['id']}: status={c['status']} expected={c['expected']} {c['detail']}")
    return 0 if report["cases_passed"] == report["cases_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
