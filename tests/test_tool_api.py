#!/usr/bin/env python3
"""test_tool_api.py — 机器可读工具接口测试

覆盖工具发现、描述、只读调用、错误码，以及 CLI 的 stdout/stderr 契约。
不依赖正在运行的 API。

运行:
    python tests/test_tool_api.py
"""

import json
import subprocess
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_tool_api as tool_api


def test_list_and_describe():
    listed = tool_api.list_tools()
    names = [t["name"] for t in listed["tools"]]
    assert listed["ok"] is True
    assert names == sorted(names)
    assert "chain_recall" in names and "memory_open" in names
    assert all(t["risk"] == "readonly" for t in listed["tools"])

    described = tool_api.describe_tool("memory_open")
    assert described["tool"]["requires_session"] is True
    assert "ref" in described["tool"]["input_schema"]["required"]

    try:
        tool_api.describe_tool("nope")
    except tool_api.ToolError as exc:
        assert exc.code == "UNKNOWN_TOOL"
    else:
        raise AssertionError("未知工具应该报错")
    print("  [OK] 工具发现与描述\n")


def test_chain_tools():
    stats = tool_api.invoke("chain_stats")
    assert stats["ok"] is True
    data = stats["data"]
    assert data["heads_count"] > 0 and data["tails_count"] > 0

    recalled = tool_api.invoke(
        "chain_recall", {"query": "链图 召回", "top_k": 3})
    assert recalled["ok"] is True
    assert isinstance(recalled["data"]["results"], list)
    assert recalled["data"]["keywords"]
    for item in recalled["data"]["results"]:
        assert {"tail_id", "title", "score", "summary"} <= set(item)
    print("  [OK] 链图统计与召回\n")


def test_memory_search_and_errors():
    searched = tool_api.invoke(
        "memory_search", {"query": "链图", "scope": "chain", "limit": 2})
    assert searched["ok"] is True
    assert isinstance(searched["data"]["chain"], list)

    try:
        tool_api.invoke("memory_open", {"ref": "m1"})
    except tool_api.ToolError as exc:
        assert exc.code == "SESSION_REQUIRED"
    else:
        raise AssertionError("没有 session 时应该拒绝 memory_open")

    try:
        tool_api.invoke("memory_search", {})
    except tool_api.ToolError as exc:
        assert exc.code == "MISSING_ARG"
    else:
        raise AssertionError("缺少 query 应该报错")
    print("  [OK] 记忆检索与错误码\n")


def test_plugin_and_session_list():
    plugins = tool_api.invoke("plugin_list")
    assert plugins["ok"] is True
    assert any(p["name"] == "memory-search" for p in plugins["data"]["plugins"])

    sessions = tool_api.invoke("session_list", {"limit": 3})
    assert sessions["ok"] is True
    assert isinstance(sessions["data"]["sessions"], list)
    print("  [OK] 插件与会话列表\n")


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VAULT_DIR / "cortexia-ai.py"), *args],
        cwd=str(VAULT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def test_cli_contract():
    listed = _run_cli("tool", "list")
    assert listed.returncode == 0, listed.stderr
    payload = json.loads(listed.stdout)
    assert payload["ok"] is True
    assert payload["tools"]

    invoked = _run_cli("tool", "invoke", "chain_stats")
    assert invoked.returncode == 0, invoked.stderr
    body = json.loads(invoked.stdout)
    assert body["ok"] is True and body["data"]["heads_count"] > 0

    failed = _run_cli("tool", "invoke", "nope")
    assert failed.returncode == 2
    assert failed.stdout == ""
    error = json.loads(failed.stderr)
    assert error["ok"] is False
    assert error["error"]["code"] == "UNKNOWN_TOOL"

    missing = _run_cli("tool", "invoke")
    assert missing.returncode == 2
    assert missing.stdout == ""
    assert json.loads(missing.stderr)["error"]["code"] == "MISSING_ARG"
    print("  [OK] CLI stdout/stderr 契约\n")


def test_api_autostart_on_required():
    orig = (tool_api._api_post, tool_api._start_api, tool_api._api_healthy)
    calls = {"post": 0, "start": 0}

    def fake_post(path, payload, timeout=1.0):
        calls["post"] += 1
        if calls["post"] == 1:
            raise tool_api.ToolError("API_REQUIRED", "API 未起")
        return {"ok": True, "path": path}

    tool_api._api_post = fake_post
    tool_api._start_api = lambda url, vault: (calls.__setitem__("start", calls["start"] + 1) or True)
    tool_api._api_healthy = lambda url, timeout=1.5: False
    try:
        r = tool_api._api_post_or_start("/memory/open", {"ref": "m1"}, VAULT_DIR)
        assert r["ok"] is True and calls["start"] == 1 and calls["post"] == 2, (r, calls)

        # 拉起失败时保留原始 API_REQUIRED
        def fail_post(path, payload, timeout=1.0):
            raise tool_api.ToolError("API_REQUIRED", "API 未起")
        tool_api._api_post = fail_post
        tool_api._start_api = lambda url, vault: False
        try:
            tool_api._api_post_or_start("/memory/open", {"ref": "m1"}, VAULT_DIR)
        except tool_api.ToolError as exc:
            assert exc.code == "API_REQUIRED"
        else:
            raise AssertionError("拉起失败应抛 API_REQUIRED")
    finally:
        tool_api._api_post, tool_api._start_api, tool_api._api_healthy = orig
    print("  [OK] memory_open 依赖 API 时自动拉起并重试\n")


if __name__ == "__main__":
    print("=" * 50)
    print("  机器可读工具接口 — 单元测试")
    print("=" * 50)
    print()
    test_list_and_describe()
    test_chain_tools()
    test_memory_search_and_errors()
    test_plugin_and_session_list()
    test_api_autostart_on_required()
    test_cli_contract()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
