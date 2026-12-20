#!/usr/bin/env python3
"""cortexia-claude-hooks — Claude Code 钩子事件处理器

在 Claude Code 的钩子生命周期中调用（通过 .claude/settings.json 配置）。

用法:
    # afterMessage：每轮对话后轻量心跳（记录时间戳，证明 hook 触发）
    python cortexia-claude-hooks.py --after-message

    # finish：完结当前会话并触发提取
    python cortexia-claude-hooks.py --finish --session-id <id>

    # status：查看当前会话状态
    python cortexia-claude-hooks.py --status
"""

import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
SESSION_LOG_DIR = VAULT_DIR / "project" / "_sessions"
HOOK_MARKER = SESSION_LOG_DIR / ".claude_hook_active"
SESSION_ID_FILE = SESSION_LOG_DIR / ".session_lock"


def _ensure_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _get_or_create_session_id() -> str:
    """获取或创建当前 Claude Code 会话 ID。"""
    _ensure_dir(SESSION_LOG_DIR)
    if SESSION_ID_FILE.exists():
        try:
            sid = SESSION_ID_FILE.read_text(encoding="utf-8").strip()
            if sid:
                return sid
        except Exception:
            pass
    # 新会话
    sid = "cc_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    try:
        SESSION_ID_FILE.write_text(sid, encoding="utf-8")
    except Exception:
        pass
    return sid


def after_message():
    """Notification 钩子：轻量心跳，更新会话时间戳。

    不阻塞 Claude Code。失败时静默（不抛异常）。
    主要目的：
      1. 标记 Claude Code 会话处于活跃状态
      2. 维护会话 ID 文件
      3. 记录心跳时间供后续健康检查
    """
    try:
        _ensure_dir(SESSION_LOG_DIR)

        # 获取/创建会话 ID
        sid = _get_or_create_session_id()

        # 写入心跳标记（供 status 和 finish 检测活跃性）
        heartbeat = {
            "session_id": sid,
            "last_active": _now(),
        }
        HOOK_MARKER.write_text(json.dumps(heartbeat, ensure_ascii=False), encoding="utf-8")

        # 如果日志文件不存在，创建 header
        log_file = SESSION_LOG_DIR / f"{sid}.log"
        if not log_file.exists() or log_file.stat().st_size == 0:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"# 会话 {sid}\n")
                f.write(f"# 开始时间: {_now()}\n")
                f.write(f"# 来源: Claude Code\n")
                f.write(f"# {'=' * 40}\n\n")
    except Exception as e:
        # 静默失败 — 不阻塞 Claude Code
        try:
            err_log = _ensure_dir(SESSION_LOG_DIR) / ".hook_errors.log"
            with open(err_log, "a", encoding="utf-8") as f:
                f.write(f"[{_now()}] afterMessage error: {e}\n")
        except Exception:
            pass


def cmd_finish(session_id: str = None, tier: str = "capable"):
    """完结当前会话：运行三层提取 + 清理钩子状态。

    通过 cortexia-ai.py 的 claude finish 命令，或直接导入运行。
    """
    sid = session_id or _get_or_create_session_id()
    print(f"\n  [Claude Hook] 完结会话: {sid}")

    # 标记钩子为非活跃
    try:
        if HOOK_MARKER.exists():
            HOOK_MARKER.unlink()
    except Exception:
        pass

    # 通过 cortexia-ai.py CLI 触发完结
    try:
        import subprocess
        result = subprocess.run(
            [sys.executable, str(CODE_DIR / "cortexia-ai.py"),
             "claude", "finish", "--session-id", sid, "--tier", tier],
            capture_output=True, text=True, timeout=300,
            cwd=str(VAULT_DIR),
        )
        if result.stdout:
            print(result.stdout)
        if result.stderr:
            print(f"  [stderr] {result.stderr[:500]}")
        if result.returncode != 0:
            print(f"  [警告] 完结命令返回码 {result.returncode}")
    except subprocess.TimeoutExpired:
        print("  [错误] 完结超时")
    except Exception as e:
        print(f"  [错误] 完结失败: {e}")


def cmd_status():
    """查看当前会话状态。"""
    _ensure_dir(SESSION_LOG_DIR)
    sid = _get_or_create_session_id()
    log_file = SESSION_LOG_DIR / f"{sid}.log"

    print(f"\n  == 会话状态 ==")
    print(f"  {'=' * 40}")
    print(f"  会话 ID:    {sid}")
    print(f"  日志文件:   {log_file}")
    if log_file.exists():
        size = log_file.stat().st_size
        line_count = 0
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                line_count = sum(1 for _ in f)
        except Exception:
            pass
        print(f"  日志大小:   {size} bytes ({line_count} 行)")
    else:
        print(f"  日志大小:   (空)")
    print(f"  来源:       Claude Code")

    # 检查心跳
    if HOOK_MARKER.exists():
        try:
            hb = json.loads(HOOK_MARKER.read_text(encoding="utf-8"))
            print(f"  上次活跃:   {hb.get('last_active', 'unknown')}")
            print(f"  状态:       活跃中")
        except Exception:
            print(f"  状态:       活跃中")
    else:
        print(f"  状态:       未活跃")

    # 检查是否有待处理的 pending 会话
    pending_dir = VAULT_DIR / "project" / "_pending"
    if pending_dir.exists():
        pending_logs = list(pending_dir.glob("*.log"))
        if pending_logs:
            print(f"  待提取:     {len(pending_logs)} 个会话")

    print()


def guard_repeat_bash():
    """PreToolUse 钩子：拦截短时间内重复的 Bash 命令。

    从 stdin 读 Claude Code 传入的 JSON（含 tool_input.command），
    用命令的哈希做键，记录最近一次执行时间。同一条命令在窗口内
    重复出现就输出 deny 决定，阻止再次执行，并提示换方法。

    窗口默认 120 秒，状态文件 .cortexia/bash_repeat_guard.json。
    失败时放行（不阻塞正常操作）。
    """
    import hashlib

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        return

    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "").strip()
    if not command:
        return

    # 只拦"看起来像探查/读取"的命令；写操作不拦，避免误伤正常流程
    digest = hashlib.sha256(command.encode("utf-8", errors="replace")).hexdigest()[:16]
    state_file = VAULT_DIR / ".cortexia" / "bash_repeat_guard.json"
    now = datetime.now().timestamp()
    window = 120.0

    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}

    last = float(state.get(digest) or 0)
    state[digest] = now
    # 清理过期项，避免文件无限增长
    state = {k: v for k, v in state.items() if now - float(v or 0) < window * 4}
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    if last and now - last < window:
        reason = (
            "重复命令拦截：这条 Bash 命令在 "
            f"{int(now - last)} 秒内刚执行过，输出不会变。"
            "请改变命令本身（换过滤条件/换文件/换参数），"
            "或直接基于已有输出继续，不要原样重跑。"
        )
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }, ensure_ascii=False))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return

    command = sys.argv[1]

    if command == "--after-message":
        after_message()
    elif command == "--guard-repeat-bash":
        guard_repeat_bash()
    elif command == "--finish":
        session_id = None
        tier = "capable"
        for i, arg in enumerate(sys.argv[2:], start=2):
            if arg == "--session-id" and i + 1 < len(sys.argv):
                session_id = sys.argv[i + 1]
            elif arg == "--tier" and i + 1 < len(sys.argv):
                tier = sys.argv[i + 1]
        cmd_finish(session_id, tier)
    elif command == "--status":
        cmd_status()
    else:
        print(f"未知命令: {command}")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
