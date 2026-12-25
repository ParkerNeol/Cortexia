#!/usr/bin/env python3
"""test_tool_runtime_eval.py — 工具运行时 Phase 4 测试

覆盖：eval/tool_cases.py 固定离线用例、eval/tool_report.json 指标与基线对比、
health-check 接入 tool check。

运行:
    python -I tests/test_tool_runtime_eval.py
"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_health as health
import cortexia_tool_runtime as rt

EVAL_SCRIPT = VAULT_DIR / "eval" / "tool_cases.py"
META_KEYS = {
    "case_pass_rate", "success_rate", "partial_rate", "status_counts",
    "duration_ms", "longest_no_progress_ms", "abort_latency_ms",
    "job_cancel_latency_ms", "verify_coverage", "auto_retries",
    "auto_retry_enabled", "ledger_completeness", "registry",
}


def _run_eval(report: Path, extra=()):
    return subprocess.run(
        [sys.executable, str(EVAL_SCRIPT), "--report", str(report), *extra],
        cwd=str(VAULT_DIR), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=90,
    )


def test_eval_cases_and_report():
    with tempfile.TemporaryDirectory() as td:
        report_path = Path(td) / "tool_report.json"
        proc = _run_eval(report_path, ["--no-baseline"])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["phase"] == "Phase 4" and report["spec_version"] == 2
        assert report["cases_total"] == 8 and report["cases_passed"] == 8, report["cases"]
        m = report["metrics"]
        assert META_KEYS <= set(m), set(m)
        assert m["case_pass_rate"] == 1.0
        assert m["success_rate"] == 0.25 and m["partial_rate"] == 0.125, m["status_counts"]
        assert m["verify_coverage"]["ratio"] == 1.0
        assert m["verify_coverage"]["with_verify"] == m["verify_coverage"]["write_external_tools"]
        assert m["ledger_completeness"]["completeness"] == 1.0, m["ledger_completeness"]
        assert m["ledger_completeness"]["rows"] >= 5
        assert m["auto_retry_enabled"] is True and m["auto_retries"] == 1, m
        assert m["abort_latency_ms"] is not None and m["abort_latency_ms"] < 5000
        assert m["duration_ms"]["p50"] <= m["duration_ms"]["p95"] <= m["duration_ms"]["max"]
        assert m["registry"]["v2"] == m["registry"]["v2"] and m["registry"]["legacy"] == 0
        assert report["baseline"] is None
        ids = {c["id"] for c in report["cases"]}
        assert {"pcb_route_fixture", "pcb_route_partial_budget", "write_and_verify",
                "command_timeout_kill_tree", "abort_esc", "job_cancel",
                "external_unreachable", "lock_conflict"} <= ids
        assert all(c["passed"] for c in report["cases"])
        print("  [OK] 8 个离线用例通过，指标齐全，账本完整率 100%") 


def test_eval_baseline_compare():
    with tempfile.TemporaryDirectory() as td:
        report_path = Path(td) / "tool_report.json"
        first = _run_eval(report_path, ["--no-baseline"])
        assert first.returncode == 0, first.stdout + first.stderr
        second = _run_eval(report_path)
        assert second.returncode == 0, second.stdout + second.stderr
        report = json.loads(report_path.read_text(encoding="utf-8"))
        base = report["baseline"]
        assert base is not None and base["generated_at"], report
        delta = base["delta"]
        assert delta["case_pass_rate"] == 0
        assert delta["verify_coverage.ratio"] == 0
        assert delta["ledger_completeness.completeness"] == 0
        assert delta["auto_retries"] == 0
        assert "duration_ms.p50" in delta
        print("  [OK] 二次运行与旧报告对比生成 baseline delta")


def test_health_check_includes_tool_check():
    report = rt.check_tool_runtime(strict=True)
    text = health.format_tool_check(report)
    expect = f"v2={report['total']}/{report['total']}"
    assert "[工具校验]" in text and expect in text and "通过" in text, text
    legacy = health.format_tool_check({
        "ok": False, "v2": 1, "total": 3, "legacy": 2,
        "legacy_tools": ["old_a", "old_b"], "problems": ["missing verify: foo"],
        "warnings": ["warn: bar"],
    })
    assert "legacy=2" in legacy and "missing verify" in legacy
    assert "old_a" in legacy and "warn: bar" in legacy

    class FakeHealth:
        def __init__(self, *a, **k):
            pass

        def run_all(self):
            return "# fake report"

    orig = health.HealthCheck
    health.HealthCheck = FakeHealth
    buf = io.StringIO()
    try:
        with tempfile.TemporaryDirectory() as td:
            with contextlib.redirect_stdout(buf):
                health.cmd_health_check(SimpleNamespace(), Path(td))
    finally:
        health.HealthCheck = orig
    out = buf.getvalue()
    assert "[工具校验]" in out and expect in out, out[-500:]
    print("  [OK] health-check 输出包含 tool check 摘要")


if __name__ == "__main__":
    test_eval_cases_and_report()
    test_eval_baseline_compare()
    test_health_check_includes_tool_check()
    print("=== test_tool_runtime_eval.py: all passed ===")
