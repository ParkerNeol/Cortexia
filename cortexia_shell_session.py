#!/usr/bin/env python3
"""cortexia_shell_session — 持久交互式 shell 会话

跟一次性 execute_command 的区别：
    execute_command 拉起进程 → 等它退出或超时 → 一次性把输出全吐回来 → 杀掉。
    这里拉起进程后进程一直挂着，之后能分多次写 stdin、分多次读增量输出，
    进程状态（cwd、导出的环境变量、REPL 里的变量、开发服务器的运行态）跨调用保留。

两个形态：
    - command 非空：把这个命令跑起来（例如 npm run dev / python -i），stdin 仍可写。
    - command 为空：起一个交互式 shell，后续 shell_write 一条条喂命令，状态自然延续。

实现说明（Windows 友好，零依赖）：
    - 用 subprocess.Popen + 管道，后台线程用 os.read 增量读 stdout（stderr 并入 stdout）。
    - 输出缓冲按“上次读到的位置”切片返回，每次调用只给新产生的部分（Codex 的语义）。
    - 不强制伪终端（PTY）：管道模式下多数场景够用（日志、按住状态的 shell）。
      需要真 PTY 的程序（进度条、密码提示）在缺 PTY 时会降级，属已知限制。
    - 结束用 taskkill /T /F 杀进程树，避免子进程残留。

会话在进程内存里登记，后端重启即全部失效（子进程随之退出），不落盘。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

MAX_SESSIONS = 8
MAX_BUFFER = 256 * 1024          # 每条会话最多缓存 256KB 输出，超出丢最老的
DEFAULT_OPEN_YIELD_MS = 1000
DEFAULT_WRITE_YIELD_MS = 250
MAX_YIELD_MS = 30000
READ_CHUNK = 65536


class ShellSessionError(RuntimeError):
    """会话不存在 / 达到上限 / 启动失败等可预期错误。"""


def _clamp_yield(value, default: int) -> int:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        ms = default
    return max(0, min(ms, MAX_YIELD_MS))


def _shell_kind(path: str) -> str:
    name = os.path.basename(path).lower()
    if "bash" in name or name in ("sh", "zsh"):
        return "bash"
    if "pwsh" in name or "powershell" in name:
        return "powershell"
    if name.startswith("cmd"):
        return "cmd"
    return "posix"


def resolve_shell(shell: str | None) -> str:
    """确定用哪个 shell 可执行文件。为空时挑一个默认的。"""
    if shell:
        found = shutil.which(shell) or (shell if os.path.isabs(shell) and os.path.exists(shell) else None)
        if not found:
            raise ShellSessionError(f"找不到 shell: {shell}")
        return found
    if os.name == "nt":
        bash = shutil.which("bash")            # Git Bash 优先，与 execute_command 一致
        if bash:
            return bash
        comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
        return comspec
    return os.environ.get("SHELL") or "/bin/sh"


def _build_argv(shell_path: str, command: str) -> list[str]:
    kind = _shell_kind(shell_path)
    if command:
        if kind == "bash":
            return [shell_path, "-c", command]
        if kind == "powershell":
            return [shell_path, "-NoProfile", "-Command", command]
        if kind == "cmd":
            return [shell_path, "/c", command]
        return [shell_path, "-c", command]
    # 交互式：不传 -c，直接从 stdin 读命令，状态跨写入保留
    if kind == "powershell":
        return [shell_path, "-NoLogo", "-NoProfile"]
    return [shell_path]


class ShellSession:
    def __init__(self, sid: str, proc: subprocess.Popen, command: str,
                 shell: str, cwd: str, tty: bool):
        self.id = sid
        self.proc = proc
        self.command = command
        self.shell = shell
        self.kind = _shell_kind(shell)
        self.cwd = cwd
        self.tty = tty
        self.created = time.time()
        self.last_active = self.created
        self._buf = bytearray()
        self._read_pos = 0
        self._eof = False
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        fd = self.proc.stdout.fileno() if self.proc.stdout else None
        try:
            while fd is not None:
                try:
                    chunk = os.read(fd, READ_CHUNK)
                except OSError:
                    break
                if not chunk:
                    break
                with self._cond:
                    self._buf.extend(chunk)
                    overflow = len(self._buf) - MAX_BUFFER
                    if overflow > 0:
                        del self._buf[:overflow]
                        self._read_pos = max(0, self._read_pos - overflow)
                    self._cond.notify_all()
        finally:
            with self._cond:
                self._eof = True
                self._cond.notify_all()

    def _drain(self, yield_ms: int, abort_check=None) -> str:
        deadline = time.monotonic() + yield_ms / 1000.0
        with self._cond:
            while True:
                if self._read_pos < len(self._buf) or self._eof:
                    break
                if abort_check is not None:
                    abort_check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(min(remaining, 0.1))
            chunk = bytes(self._buf[self._read_pos:])
            self._read_pos = len(self._buf)
        return _decode(chunk)

    def status(self) -> str:
        rc = self.proc.poll()
        if rc is None:
            return "running"
        return f"exited({rc})"

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def write(self, chars: str, yield_ms: int, abort_check=None) -> str:
        self.last_active = time.time()
        inp = self.proc.stdin
        if inp is not None and not self._eof:
            data = _encode_input(chars, self.kind)
            try:
                inp.write(data)
                inp.flush()
            except (BrokenPipeError, OSError):
                pass
        return self._drain(yield_ms, abort_check)

    def read(self, yield_ms: int, abort_check=None) -> str:
        self.last_active = time.time()
        return self._drain(yield_ms, abort_check)

    def terminate(self, force: bool = True) -> None:
        pid = self.proc.pid
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:
                import signal
                os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def meta(self, with_output: bool = False, abort_check=None) -> dict:
        info = {
            "session_id": self.id,
            "command": self.command,
            "shell": os.path.basename(self.shell),
            "cwd": self.cwd,
            "tty": self.tty,
            "status": self.status(),
            "age_s": round(time.time() - self.created, 1),
        }
        if with_output:
            info["output"] = self.read(0, abort_check)
        return info


def _decode(chunk: bytes) -> str:
    if not chunk:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return chunk.decode(enc)
        except UnicodeDecodeError:
            continue
    return chunk.decode("utf-8", "replace")


def _encode_input(chars: str, kind: str) -> bytes:
    # bash/powershell 走 utf-8；cmd 中文默认 gbk
    for enc in (("gbk", "utf-8") if kind == "cmd" else ("utf-8", "gbk")):
        try:
            return chars.encode(enc)
        except UnicodeEncodeError:
            continue
    return chars.encode("utf-8", "replace")


# --- 会话登记表 ---
_SESSIONS: dict[str, ShellSession] = {}
_REG_LOCK = threading.Lock()
_COUNTER = [0]


def _gc() -> None:
    """清掉已退出且没被读取超过 10 分钟的会话。"""
    now = time.time()
    with _REG_LOCK:
        dead = [
            sid for sid, s in _SESSIONS.items()
            if (not s.is_alive()) and now - s.last_active > 600
        ]
        for sid in dead:
            _SESSIONS.pop(sid, None)


def open_session(command: str = "", cwd: str | None = None, shell: str | None = None,
                 env: dict | None = None, tty: bool = False,
                 yield_ms: int = DEFAULT_OPEN_YIELD_MS, abort_check=None) -> dict:
    _gc()
    with _REG_LOCK:
        if len(_SESSIONS) >= MAX_SESSIONS:
            raise ShellSessionError(
                f"并发会话已达上限 {MAX_SESSIONS}，先 shell_close 掉不用的"
            )
    shell_path = resolve_shell(shell)
    workdir = str(cwd or os.getcwd())
    if not os.path.isdir(workdir):
        raise ShellSessionError(f"工作目录不存在: {workdir}")
    e = dict(os.environ)
    e["PYTHONUNBUFFERED"] = "1"
    if env:
        e.update({str(k): str(v) for k, v in env.items()})
    argv = _build_argv(shell_path, command)

    kwargs = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                  bufsize=0, cwd=workdir, env=e)
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except OSError as exc:
        raise ShellSessionError(f"启动进程失败: {exc}")

    with _REG_LOCK:
        _COUNTER[0] += 1
        sid = f"sh_{int(time.time() * 1000):x}_{_COUNTER[0]:x}"
        sess = ShellSession(sid, proc, command, shell_path, workdir, tty)
        _SESSIONS[sid] = sess

    out = sess._drain(_clamp_yield(yield_ms, DEFAULT_OPEN_YIELD_MS), abort_check)
    info = sess.meta()
    info["output"] = out
    return info


def _get(sid: str) -> ShellSession:
    with _REG_LOCK:
        sess = _SESSIONS.get(str(sid))
    if sess is None:
        raise ShellSessionError(f"会话不存在: {sid}（可能已关闭或被回收）")
    return sess


def write_stdin(sid: str, chars: str, yield_ms: int = DEFAULT_WRITE_YIELD_MS,
                abort_check=None) -> dict:
    sess = _get(sid)
    out = sess.write(chars or "", _clamp_yield(yield_ms, DEFAULT_WRITE_YIELD_MS), abort_check)
    return {"session_id": sess.id, "status": sess.status(), "output": out}


def read_output(sid: str, yield_ms: int = DEFAULT_WRITE_YIELD_MS, abort_check=None) -> dict:
    sess = _get(sid)
    out = sess.read(_clamp_yield(yield_ms, DEFAULT_WRITE_YIELD_MS), abort_check)
    return {"session_id": sess.id, "status": sess.status(), "output": out}


def close_session(sid: str) -> dict:
    with _REG_LOCK:
        sess = _SESSIONS.pop(str(sid), None)
    if sess is None:
        raise ShellSessionError(f"会话不存在: {sid}")
    sess.terminate()
    return {"session_id": sess.id, "status": sess.status(), "closed": True}


def list_sessions() -> dict:
    _gc()
    with _REG_LOCK:
        items = [s.meta() for s in _SESSIONS.values()]
    return {"count": len(items), "sessions": items, "max_sessions": MAX_SESSIONS}
