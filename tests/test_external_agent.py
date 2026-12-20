#!/usr/bin/env python3
"""test_external_agent.py — 外部 agent 调度测试

覆盖：
- 平台清单结构
- 派发→后台跑→状态轮询→结果解析（用假的 CLI 可执行文件，不联网）
- 客观验收：期望文件存在 / 缺失
- LLM 验收：通过后写回链图
- 取消运行、进程丢失后状态改成 interrupted
- 插件 execute 分发

运行:
    python tests/test_external_agent.py
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_external_agent as ext


FAKE_CLI = r'''
import json, sys, os, time
args = sys.argv[1:]
if "--version" in args:
    print("2.191.3-fake", flush=True)
    sys.exit(0)
prompt = ""
if "-p" in args:
    prompt = args[args.index("-p") + 1]
if "auth" in prompt:
    print("Authentication required. Please use /login command to sign in to your account", flush=True)
    sys.exit(1)
print(json.dumps({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": "Write", "input": {"file_path": "out.txt"}}]}}), flush=True)
if "sleep" in prompt:
    time.sleep(30)
if "write" in prompt:
    with open(os.path.join(os.getcwd(), "out.txt"), "w", encoding="utf-8") as f:
        f.write("written")
if "maxturns" in prompt:
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True,
                      "result": "", "session_id": "sess-err", "duration_ms": 500,
                      "num_turns": 3, "errors": ["Reached max turns"],
                      "errors_info": [{"category": "internal", "status": 500}]}), flush=True)
else:
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "完成: " + prompt[:60], "session_id": "sess-1",
                      "duration_ms": 1200, "num_turns": 2,
                      "total_cost_usd": 0.01}), flush=True)
'''


def _make_fake_cli(root: Path) -> Path:
    script = root / "fake_codebuddy.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    cmd = root / "fake_codebuddy.cmd"
    cmd.write_text(
        f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
        encoding="utf-8",
    )
    cfg_dir = root / ".cortexia"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "external_agents.json").write_text(
        json.dumps({"codebuddy_path": str(cmd)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return cmd


def _wait(run_id: str, root: Path, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = ext.status(run_id, root=root)
        if data.get("ok") and data["run"].get("status") != "running":
            return data["run"]
        time.sleep(0.2)
    raise AssertionError(f"运行 {run_id} 超时未结束")


def test_platforms_shape():
    platforms = ext.list_platforms()
    names = {p["name"] for p in platforms}
    assert {"codebuddy", "trae"} <= names
    for item in platforms:
        assert "available" in item and "note" in item and "headless" in item


def test_dispatch_and_result():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("write hello", root=tmp)
    assert out.get("ok"), out
    run = _wait(out["run_id"], tmp)
    assert run["status"] == "succeeded", run
    assert "完成" in run["result"]
    assert run["session_id"] == "sess-1"
    assert run["num_turns"] == 2
    assert run["steps"] and run["steps"][0]["tool"] == "Write"
    assert (Path(run["cwd"]) / "out.txt").exists()
    assert Path(run["log_path"]).exists()


def test_accept_objective_and_writeback():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("write hello", root=tmp)
    run = _wait(out["run_id"], tmp)
    acc = ext.accept(run["id"], mode="objective",
                     expect_files=["out.txt"], root=tmp)
    assert acc["acceptance"]["status"] == "passed", acc
    assert acc["acceptance"]["method"] == "objective"
    assert acc["write_back"].get("done"), acc

    # 缺文件 → 不通过
    out2 = ext.dispatch("write hello2", root=tmp)
    run2 = _wait(out2["run_id"], tmp)
    acc2 = ext.accept(run2["id"], mode="objective",
                      expect_files=["missing.txt"], root=tmp)
    assert acc2["acceptance"]["status"] == "failed", acc2
    assert "missing.txt" in acc2["acceptance"]["reason"]


def test_accept_llm():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("write hello", root=tmp)
    run = _wait(out["run_id"], tmp)

    def fake_llm(system, user):
        return json.dumps({"passed": True, "reason": "结果与任务一致",
                           "keywords": ["外部代理", "测试"]}, ensure_ascii=False)

    acc = ext.accept(run["id"], mode="llm", call_llm=fake_llm,
                     write_back=False, root=tmp)
    assert acc["acceptance"]["status"] == "passed", acc
    assert acc["acceptance"]["method"] == "llm"
    assert acc["acceptance"]["keywords"] == ["外部代理", "测试"]
    assert acc["write_back"].get("done") is False


def test_accept_manual_needs_review():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("write hello", root=tmp)
    run = _wait(out["run_id"], tmp)
    acc = ext.accept(run["id"], mode="manual", root=tmp)
    assert acc["acceptance"]["status"] == "needs_review"


def test_cancel_running():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("sleep", root=tmp)
    time.sleep(0.6)
    cancel = ext.cancel(out["run_id"], root=tmp)
    assert cancel.get("ok"), cancel
    run = _wait(out["run_id"], tmp, timeout=15)
    assert run["status"] == "cancelled", run


def test_reconcile_marks_interrupted():
    tmp = Path(tempfile.mkdtemp())
    run_id = "ext_test_dead"
    state = {
        "id": run_id, "platform": "codebuddy", "task": "t", "status": "running",
        "pid": 999999, "created_at": ext._now_iso(), "steps": [],
    }
    ext._write_state(state, tmp)
    data = ext.status(run_id, root=tmp)
    assert data["ok"] and data["run"]["status"] == "interrupted"


def test_plugin_execute():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)

    class Ctx:
        vault_dir = tmp

    sys.path.insert(0, str(VAULT_DIR / "plugins" / "external-agent"))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ext_agent_plugin_tools",
        str(VAULT_DIR / "plugins" / "external-agent" / "tools.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    listed = mod.execute("ext_platforms", {}, Ctx())
    assert listed["ok"] and listed["platforms"]
    dispatched = mod.execute("ext_dispatch", {"task": "write hi"}, Ctx())
    assert dispatched["ok"], dispatched
    run = _wait(dispatched["run_id"], tmp)
    assert run["status"] == "succeeded"
    seen = mod.execute("ext_status", {"run_id": run["id"]}, Ctx())
    assert seen["ok"] and seen["run"]["status"] == "succeeded"
    accepted = mod.execute(
        "ext_accept", {"run_id": run["id"], "mode": "objective",
                       "expect_files": ["out.txt"]}, Ctx())
    assert accepted["acceptance"]["status"] == "passed", accepted


def test_failure_subtype_and_auth_hint():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)

    out = ext.dispatch("maxturns please", root=tmp)
    run = _wait(out["run_id"], tmp)
    assert run["status"] == "failed", run
    assert "最大轮次" in run["error"], run["error"]
    assert run["result_subtype"] == "error_max_turns"

    out2 = ext.dispatch("auth now", root=tmp)
    run2 = _wait(out2["run_id"], tmp)
    assert run2["status"] == "failed", run2
    assert "未登录" in run2["error"], run2["error"]

    # 成功的运行记录费用
    out3 = ext.dispatch("write cost", root=tmp)
    run3 = _wait(out3["run_id"], tmp)
    assert run3["status"] == "succeeded"
    assert abs(float(run3.get("total_cost_usd", 0)) - 0.01) < 1e-9


def test_command_flags_from_config():
    tmp = Path(tempfile.mkdtemp())
    cfg = tmp / ".cortexia" / "external_agents.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({
        "model": "deepseek-v4.1-flash", "max_turns": 7,
    }), encoding="utf-8")
    cmd = ext._codebuddy_command("codebuddy", "hi", None, root=tmp)
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "deepseek-v4.1-flash"
    assert "--max-turns" in cmd and cmd[cmd.index("--max-turns") + 1] == "7"
    cmd2 = ext._codebuddy_command("codebuddy", "hi", None, root=tmp,
                                  model="hy3", max_turns=3)
    assert cmd2[cmd2.index("--model") + 1] == "hy3"
    assert cmd2[cmd2.index("--max-turns") + 1] == "3"


def test_settings_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    data = ext.get_settings(tmp)
    assert data["resolved"]["available"] is True
    assert data["resolved"]["version"] == "2.191.3-fake"
    assert data["config"]["permission_mode"] == "auto"
    saved = ext.save_settings({"model": "hy3", "max_turns": 9,
                               "permission_mode": "plan"}, tmp)
    assert saved["config"]["model"] == "hy3"
    assert saved["config"]["max_turns"] == 9
    assert saved["config"]["permission_mode"] == "plan"
    # 非法值规整回默认
    bad = ext.save_settings({"permission_mode": "nonsense", "max_turns": 999}, tmp)
    assert bad["config"]["permission_mode"] == "auto"
    assert bad["config"]["max_turns"] == 200
    # 不存在的路径直接拒绝
    try:
        ext.save_settings({"codebuddy_path": str(tmp / "nope.exe")}, tmp)
        raise AssertionError("应当拒绝不存在的路径")
    except ValueError as exc:
        assert "不存在" in str(exc)


def test_connection_probe():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    ok = ext.test_connection(None, tmp)
    assert ok["ok"] is True, ok
    assert ok["available"] is True and ok["loggedIn"] is True
    assert ok["version"] == "2.191.3-fake"

    missing = ext.test_connection(
        {"codebuddy_path": str(tmp / "not-exist.exe")}, tmp)
    assert missing["ok"] is False and missing["available"] is False


def test_spec_normalize_legacy_and_v2():
    import cortexia_external_agent_spec as spec

    # 旧版平铺配置自动升级
    cfg = spec.normalize_config({
        "codebuddy_path": "C:/x/codebuddy.exe", "model": "hy3",
        "max_turns": 99, "permission_mode": "plan",
    })
    assert cfg["version"] == spec.AGENT_SPEC_VERSION
    by_id = {a["id"]: a for a in cfg["agents"]}
    assert by_id["codebuddy"]["adapter"] == "codebuddy_cli"
    assert by_id["codebuddy"]["command"] == "C:/x/codebuddy.exe"
    assert by_id["codebuddy"]["model"] == "hy3"
    assert by_id["codebuddy"]["max_turns"] == 99
    assert by_id["trae"]["adapter"] == "trae_cli"
    assert by_id["trae"]["enabled"] is False

    # v2 agents 数组，越界值夹紧，未知权限模式回退
    cfg2 = spec.normalize_config({"version": 1, "agents": [
        {"id": "codebuddy", "adapter": "codebuddy_cli",
         "max_turns": 999, "timeout_seconds": 5, "permission_mode": "bogus"},
        {"id": "buddy2", "adapter": "codebuddy_cli", "enabled": True},
    ]})
    by_id2 = {a["id"]: a for a in cfg2["agents"]}
    assert by_id2["codebuddy"]["max_turns"] == spec.MAX_TURNS_LIMIT
    assert by_id2["codebuddy"]["timeout_seconds"] == spec.MIN_TIMEOUT_SECONDS
    assert by_id2["codebuddy"]["permission_mode"] == "auto"
    assert by_id2["buddy2"]["id"] == "buddy2"
    # 重复 id 自动加后缀
    cfg3 = spec.normalize_config({"agents": [
        {"id": "codebuddy", "adapter": "codebuddy_cli"},
        {"id": "codebuddy", "adapter": "codebuddy_cli"},
    ]})
    ids = [a["id"] for a in cfg3["agents"]]
    assert ids.count("codebuddy") == 1 and "codebuddy-2" in ids


def test_spec_add_update_remove_agent():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    added = ext.add_agent({"id": "buddy2", "adapter": "codebuddy_cli",
                           "command": ""}, tmp)
    assert added["ok"] and added["agent"]["id"] == "buddy2"
    assert added["agent"]["adapter"] == "codebuddy_cli"

    updated = ext.update_agent("buddy2", {"model": "hy3", "max_turns": 4}, tmp)
    assert updated["ok"] and updated["agent"]["model"] == "hy3"
    assert updated["agent"]["max_turns"] == 4

    listed = ext.list_agents(tmp)
    assert any(a["id"] == "buddy2" for a in listed["agents"])

    removed = ext.remove_agent("buddy2", tmp)
    assert removed["ok"] and not any(a["id"] == "buddy2" for a in removed["agents"])

    # 未知 adapter 拒绝
    try:
        ext.add_agent({"id": "x", "adapter": "nope"}, tmp)
        raise AssertionError("应当拒绝未知 adapter")
    except ValueError as exc:
        assert "adapter" in str(exc)


def test_spec_view_and_cli_command():
    import cortexia_external_agent_spec as spec

    view = spec.spec_view()
    assert view["version"] == spec.AGENT_SPEC_VERSION
    assert view["configFile"] == ".cortexia/external_agents.json"
    ids = {a["id"] for a in view["adapters"]}
    assert {"codebuddy_cli", "trae_cli"} <= ids

    agent = spec.normalize_agent({
        "id": "codebuddy", "adapter": "codebuddy_cli",
        "model": "hy3", "max_turns": 5, "permission_mode": "plan",
        "extra_args": ["--effort", "low"],
    })
    cmd = ext.build_cli_command(agent, "hello", exe="codebuddy.exe")
    assert cmd[0] == "codebuddy.exe"
    assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "hello"
    assert cmd[cmd.index("--model") + 1] == "hy3"
    assert cmd[cmd.index("--max-turns") + 1] == "5"
    assert cmd[cmd.index("--permission-mode") + 1] == "plan"
    assert "--effort" in cmd and "low" in cmd

    probe = ext.build_cli_command(agent, "ok", exe="codebuddy.exe", for_probe=True,
                                  output_format="json", permission_mode="plan")
    assert probe[probe.index("--output-format") + 1] == "json"
    assert "--model" not in probe and "--max-turns" not in probe


def test_dispatch_rejects_disabled_and_unknown():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    ext.update_agent("codebuddy", {"enabled": False}, tmp)
    out = ext.dispatch("write hi", root=tmp)
    assert not out["ok"] and "禁用" in out.get("error", "")

    out2 = ext.dispatch("write hi", platform="does-not-exist", root=tmp)
    assert not out2["ok"] and "未配置" in out2.get("error", "")

    out3 = ext.dispatch("write hi", platform="trae", root=tmp)
    assert not out3["ok"] and "无头" in out3.get("error", "")


def test_sdk_adapter_dispatch_with_fake_module():
    import importlib.machinery
    import types

    tmp = Path(tempfile.mkdtemp())
    (tmp / ".cortexia").mkdir(parents=True, exist_ok=True)
    (tmp / ".cortexia" / "external_agents.json").write_text(json.dumps({
        "version": 1,
        "agents": [
            {"id": "codebuddy", "adapter": "codebuddy_cli", "enabled": False},
            {"id": "codebuddy-sdk", "adapter": "codebuddy_sdk", "enabled": True},
        ],
    }), encoding="utf-8")

    class ToolUseBlock:
        def __init__(self, name, input):
            self.name = name
            self.input = input

    class AssistantMessage:
        def __init__(self, content):
            self.content = content

    class ResultMessage:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    async def fake_query(prompt, options=None):
        yield AssistantMessage([ToolUseBlock("Write", {"file_path": "out.txt"})])
        yield ResultMessage(subtype="success", is_error=False, result="done",
                            session_id="s1", duration_ms=100, num_turns=1,
                            total_cost_usd=0.0, usage=None, errors=None)

    fake = types.ModuleType("codebuddy_agent_sdk")
    fake.__spec__ = importlib.machinery.ModuleSpec("codebuddy_agent_sdk", None)

    class CodeBuddyAgentOptions:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake.CodeBuddyAgentOptions = CodeBuddyAgentOptions
    fake.query = fake_query

    prev = sys.modules.get("codebuddy_agent_sdk")
    sys.modules["codebuddy_agent_sdk"] = fake
    try:
        platforms = {p["name"]: p for p in ext.list_platforms(tmp)}
        assert platforms["codebuddy-sdk"]["available"] is True
        assert platforms["codebuddy-sdk"]["kind"] == "sdk"
        out = ext.dispatch("write hi", platform="codebuddy-sdk", root=tmp)
        assert out.get("ok"), out
        run = _wait(out["run_id"], tmp)
        assert run["status"] == "succeeded", run
        assert run["result"] == "done"
        assert run["steps"] and run["steps"][0]["tool"] == "Write"
        assert run["adapter"] == "codebuddy_sdk"
    finally:
        if prev is None:
            sys.modules.pop("codebuddy_agent_sdk", None)
        else:
            sys.modules["codebuddy_agent_sdk"] = prev


def test_active_runs_and_session_filter():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("sleep", root=tmp, session_id="web_a")
    assert out.get("ok"), out
    time.sleep(0.6)
    active = ext.active_runs(root=tmp)
    assert any(r["id"] == out["run_id"] for r in active), active
    row = next(r for r in active if r["id"] == out["run_id"])
    assert row["session_id"] == "web_a"
    assert row["status"] == "running"
    assert row["last_step"] and row["last_step"]["tool"] == "Write"
    assert ext.active_runs("web_a", root=tmp)
    assert not ext.active_runs("web_b", root=tmp)
    ext.cancel(out["run_id"], root=tmp)
    _wait(out["run_id"], tmp, timeout=15)
    assert not ext.active_runs(root=tmp)
    # 已结束的 run 不再出现在 active_runs 里
    done = ext.dispatch("write hi", root=tmp, session_id="web_a")
    _wait(done["run_id"], tmp)
    assert not ext.active_runs("web_a", root=tmp)


def test_cli_runs_subcommand():
    import subprocess
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("sleep", root=tmp, session_id="web_cli")
    time.sleep(0.5)
    try:
        env = dict(os.environ, CORTEXIA_HOME=str(tmp))
        proc = subprocess.run(
            [sys.executable, str(VAULT_DIR / "cortexia-ai.py"),
             "external-agent", "runs", "--active", "--session", "web_cli"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["ok"] and any(r["id"] == out["run_id"] for r in data["runs"]), data
    finally:
        ext.cancel(out["run_id"], root=tmp)
        _wait(out["run_id"], tmp, timeout=15)


def test_auto_accept_on_finish():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    cfg = tmp / ".cortexia" / "external_agents.json"
    raw = json.loads(cfg.read_text(encoding="utf-8"))
    raw["auto_accept"] = True
    cfg.write_text(json.dumps(raw), encoding="utf-8")

    out = ext.dispatch("write hello", root=tmp)
    run = _wait(out["run_id"], tmp)
    # 自动验收在运行线程里做，等它落盘
    deadline = time.time() + 20
    while time.time() < deadline:
        cur = ext.status(out["run_id"], root=tmp)["run"]
        if (cur.get("acceptance") or {}).get("status") not in ("", "pending"):
            break
        time.sleep(0.2)
    acc = cur.get("acceptance") or {}
    assert acc.get("status") in ("passed", "failed", "needs_review"), acc
    assert acc.get("method") in ("objective", "llm", "manual"), acc

    # 默认关闭：不写 auto_accept 时不自动验收
    tmp2 = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp2)
    out2 = ext.dispatch("write hello", root=tmp2)
    run2 = _wait(out2["run_id"], tmp2)
    time.sleep(0.5)
    cur2 = ext.status(out2["run_id"], root=tmp2)["run"]
    assert (cur2.get("acceptance") or {}).get("status") == "pending", cur2.get("acceptance")


def test_auto_accept_setting_roundtrip():
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    assert ext.get_settings(tmp).get("autoAccept") is False
    saved = ext.save_settings({"auto_accept": True}, tmp)
    assert saved.get("autoAccept") is True
    assert ext.get_settings(tmp).get("autoAccept") is True
    saved2 = ext.save_settings({"auto_accept": False}, tmp)
    assert saved2.get("autoAccept") is False


def test_abort_task_is_per_task():
    import cortexia_abort as abort

    abort.reset()
    abort.reset_task("task_a")
    abort.reset_task("task_b")
    abort.abort_task("task_a")
    assert abort.is_aborted("task_a") is True
    assert abort.is_aborted("task_b") is False
    assert abort.is_aborted() is False
    abort.clear_task("task_a")
    assert abort.is_aborted("task_a") is False


def test_cli_cancel_subcommand():
    import subprocess
    tmp = Path(tempfile.mkdtemp())
    _make_fake_cli(tmp)
    out = ext.dispatch("sleep", root=tmp, session_id="web_cancel")
    time.sleep(0.5)
    env = dict(os.environ, CORTEXIA_HOME=str(tmp))
    proc = subprocess.run(
        [sys.executable, str(VAULT_DIR / "cortexia-ai.py"),
         "external-agent", "cancel", out["run_id"]],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("ok"), data
    # 子进程里的 cancel 会杀进程树；监督线程可能把被杀当成 failed，但进程确实没了
    run = _wait(out["run_id"], tmp, timeout=15)
    assert run["status"] in ("cancelled", "failed"), run
    assert run["status"] == "cancelled" or run.get("exit_code") not in (0, None), run


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  [OK] {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [FAIL] {fn.__name__}  {exc}")
    print("=" * 50)
    if failed:
        print(f"  {failed} 个测试失败")
        sys.exit(1)
    print("  全部测试通过 [OK]")
