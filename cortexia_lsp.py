#!/usr/bin/env python3
"""cortexia_lsp — 轻量 LSP 客户端（零依赖）

把语言服务器（pylsp / clangd / typescript-language-server / rust-analyzer / gopls）
拉起来，走 stdio + JSON-RPC(Content-Length 分帧)，对外提供几件模型最需要的事：

    diagnostics   编译/类型/lint 诊断（file:line:col + 严重度）
    definition    跳转定义
    references    找引用
    hover         悬停类型/文档
    symbols       文档符号大纲

为什么值得有：review 子代理是纯静态读代码，靠 grep 猜。LSP 给的是真编译器/类型检查器
的判断，bug 定位会准很多。

设计约束：
    - 一个语言服务器按 (语言, 工作区根) 缓存一个进程，进程内复用，不每调用起一次。
    - 找不到对应语言服务器时，工具返回明确错误 + 建议，不抛栈。
    - 位置对外统一 1-based line/column（人/grep/review 的习惯），内部转 0-based。
    - 只读查询，不改文件。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_REQUEST_TIMEOUT = 20.0
DIAGNOSTICS_TIMEOUT = 12.0
INIT_TIMEOUT = 30.0


class LspError(RuntimeError):
    """可预期的 LSP 错误（服务器不存在、握手失败、请求超时等）。"""


# 语言 -> 候选服务器命令（按优先级）。实际用哪个看 shutil.which。
SERVER_CANDIDATES: dict[str, list[list[str]]] = {
    "python": [["pylsp"], ["pyright-langserver", "--stdio"], ["basedpyright-langserver", "--stdio"]],
    "c": [["clangd"]],
    "cpp": [["clangd"]],
    "typescript": [["typescript-language-server", "--stdio"]],
    "typescriptreact": [["typescript-language-server", "--stdio"]],
    "javascript": [["typescript-language-server", "--stdio"]],
    "javascriptreact": [["typescript-language-server", "--stdio"]],
    "rust": [["rust-analyzer"]],
    "go": [["gopls"]],
}

_EXT_LANG = {
    ".py": "python", ".pyi": "python",
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp",
    ".ts": "typescript", ".tsx": "typescriptreact",
    ".js": "javascript", ".jsx": "javascriptreact", ".mjs": "javascript", ".cjs": "javascript",
    ".rs": "rust", ".go": "go",
}

_SEVERITY = {1: "error", 2: "warning", 3: "info", 4: "hint"}


def language_for_path(path: str | Path) -> str | None:
    return _EXT_LANG.get(Path(path).suffix.lower())


def detect_servers() -> dict[str, dict]:
    """探测本机每种语言能用的服务器。"""
    out: dict[str, dict] = {}
    for lang, candidates in SERVER_CANDIDATES.items():
        chosen = None
        for cand in candidates:
            exe = shutil.which(cand[0])
            if exe:
                chosen = [exe, *cand[1:]]
                break
        out[lang] = {"available": chosen is not None, "command": chosen}
    return out


def _path_to_uri(path: str | Path) -> str:
    return Path(path).resolve().as_uri()


def _uri_to_path(uri: str) -> str:
    parsed = urllib.parse.urlparse(uri)
    p = urllib.request.url2pathname(parsed.path)
    # Windows: /E:/foo -> E:/foo
    if os.name == "nt" and len(p) >= 3 and p[0] in "/" and p[2] == ":":
        p = p[1:]
    return p


def _offset_to_pos(text: str) -> tuple[int, int]:
    line = text.count("\n")
    last = text.rfind("\n")
    ch = len(text) - (last + 1)
    return line, ch


class LspClient:
    def __init__(self, command: list[str], root: str):
        self.command = command
        self.root = str(Path(root).resolve())
        self._id = 0
        self._lock = threading.Lock()          # 保护 id/结果表
        self._req_lock = threading.Lock()      # 串行化 request
        self._events: dict[int, threading.Event] = {}
        self._results: dict[int, tuple] = {}
        self._diag: dict[str, list] = {}
        self._diag_seq = 0
        self._diag_cond = threading.Condition()
        self._closed = False
        self._init_done = False
        self._docs: dict[str, int] = {}        # uri -> version
        self.capabilities: dict = {}

        self.proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=self.root, bufsize=0,
        )
        self._reader = io.BufferedReader(self.proc.stdout, buffer_size=65536)
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    # --- 传输层 ---
    def _send(self, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        try:
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise LspError(f"写入语言服务器失败: {exc}")

    def _read_message(self) -> dict | None:
        headers: dict[str, str] = {}
        while True:
            line = self._reader.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().lower().decode("ascii", "replace")] = v.strip().decode("ascii", "replace")
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            return None
        body = self._reader.read(length)
        if not body:
            return None
        return json.loads(body.decode("utf-8", "replace"))

    def _read_loop(self) -> None:
        try:
            while True:
                msg = self._read_message()
                if msg is None:
                    break
                self._dispatch(msg)
        finally:
            self._closed = True
            with self._lock:
                for ev in self._events.values():
                    ev.set()
            with self._diag_cond:
                self._diag_cond.notify_all()

    def _dispatch(self, msg: dict) -> None:
        if "method" in msg and "id" in msg:
            # 服务器发来的请求（registerCapability 等），一律回 result=null，别让它卡住
            try:
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
            except LspError:
                pass
            return
        if "id" in msg and ("result" in msg or "error" in msg):
            rid = msg["id"]
            with self._lock:
                if "error" in msg:
                    self._results[rid] = (None, msg["error"])
                else:
                    self._results[rid] = (msg.get("result"), None)
                ev = self._events.get(rid)
            if ev:
                ev.set()
            return
        method = msg.get("method")
        if method == "textDocument/publishDiagnostics":
            uri = (msg.get("params") or {}).get("uri")
            diags = (msg.get("params") or {}).get("diagnostics") or []
            if uri:
                with self._diag_cond:
                    self._diag[uri] = diags
                    self._diag_seq += 1
                    self._diag_cond.notify_all()

    # --- RPC ---
    def request(self, method: str, params: dict, timeout: float = DEFAULT_REQUEST_TIMEOUT):
        with self._req_lock:
            with self._lock:
                self._id += 1
                rid = self._id
                ev = threading.Event()
                self._events[rid] = ev
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if not ev.wait(timeout):
                with self._lock:
                    self._events.pop(rid, None)
                    self._results.pop(rid, None)
                raise LspError(f"请求 {method} 超时（{timeout:.0f}s）")
            with self._lock:
                self._events.pop(rid, None)
                result, error = self._results.pop(rid, (None, None))
        if error:
            raise LspError(f"{method} 返回错误: {error}")
        return result

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self) -> None:
        if self._init_done:
            return
        root_uri = _path_to_uri(self.root)
        params = {
            "processId": os.getpid(),
            "rootUri": root_uri,
            "rootPath": self.root,
            "capabilities": {
                "textDocument": {
                    "synchronization": {"dynamicRegistration": False},
                    "definition": {"linkSupport": True},
                    "references": {},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {"workspaceFolders": True},
            },
            "workspaceFolders": [{"uri": root_uri, "name": Path(self.root).name}],
        }
        result = self.request("initialize", params, timeout=INIT_TIMEOUT)
        self.capabilities = (result or {}).get("capabilities") or {}
        self.notify("initialized", {})
        self._init_done = True

    def _ensure_doc(self, path: str, text: str) -> str:
        uri = _path_to_uri(path)
        version = self._docs.get(uri)
        if version is None:
            self._docs[uri] = 1
            self.notify("textDocument/didOpen", {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_for_path(path) or "plaintext",
                    "version": 1,
                    "text": text,
                }
            })
        else:
            self._docs[uri] = version + 1
            self.notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": version + 1},
                "contentChanges": [{"text": text}],
            })
        return uri

    def diagnostics(self, path: str, timeout: float = DIAGNOSTICS_TIMEOUT) -> list:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        uri = _path_to_uri(path)
        with self._diag_cond:
            start_seq = self._diag_seq
        self._ensure_doc(path, text)
        deadline = time.monotonic() + timeout
        with self._diag_cond:
            # 等到这次打开/改动之后服务器推了新一轮诊断
            while self._diag_seq == start_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    break
                self._diag_cond.wait(min(remaining, 0.1))
            return list(self._diag.get(uri) or [])

    def shutdown(self) -> None:
        try:
            self.request("shutdown", {}, timeout=5.0)
            self.notify("exit", {})
        except Exception:
            pass
        try:
            self.proc.terminate()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass
        try:
            self._reader.close()
        except Exception:
            pass
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def alive(self) -> bool:
        return not self._closed and self.proc.poll() is None


_CLIENTS: dict[tuple[str, str], LspClient] = {}
_CLIENTS_LOCK = threading.Lock()


def _get_client(language: str, root: str) -> LspClient:
    key = (language, str(Path(root).resolve()))
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is not None and client.alive():
            return client
        detected = detect_servers().get(language)
        if not detected or not detected.get("available"):
            raise LspError(
                f"没有可用的 {language} 语言服务器。装一个再试："
                f"{_install_hint(language)}"
            )
        client = LspClient(detected["command"], key[1])
        try:
            client.initialize()
        except Exception as exc:
            client.shutdown()
            raise LspError(f"{language} 语言服务器初始化失败: {exc}")
        _CLIENTS[key] = client
        return client


def _install_hint(language: str) -> str:
    return {
        "python": "pip install python-lsp-server",
        "c": "安装 clangd（LLVM 附带）",
        "cpp": "安装 clangd（LLVM 附带）",
        "typescript": "npm i -g typescript-language-server typescript",
        "javascript": "npm i -g typescript-language-server typescript",
        "rust": "rustup component add rust-analyzer",
        "go": "go install golang.org/x/tools/gopls@latest",
    }.get(language, "对应语言的 LSP 服务器")


def _norm_locations(result) -> list[dict]:
    if not result:
        return []
    if isinstance(result, dict):
        result = [result]
    out = []
    for loc in result:
        if not isinstance(loc, dict):
            continue
        uri = loc.get("uri") or loc.get("targetUri")
        rng = loc.get("range") or loc.get("targetSelectionRange") or loc.get("targetRange") or {}
        if not uri:
            continue
        start = rng.get("start") or {}
        end = rng.get("end") or {}
        out.append({
            "path": _uri_to_path(uri),
            "start_line": int(start.get("line", 0)) + 1,
            "start_column": int(start.get("character", 0)) + 1,
            "end_line": int(end.get("line", 0)) + 1,
            "end_column": int(end.get("character", 0)) + 1,
        })
    return out


def _norm_hover(result) -> str:
    if not result:
        return ""
    contents = result.get("contents") if isinstance(result, dict) else result
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        return contents.get("value") or ""
    if isinstance(contents, list):
        parts = []
        for c in contents:
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, dict):
                parts.append(c.get("value") or c.get("language") or "")
        return "\n".join(p for p in parts if p)
    return str(contents)


def _fmt_diagnostics(diags: list) -> list[dict]:
    out = []
    for d in diags:
        rng = d.get("range") or {}
        start = rng.get("start") or {}
        sev = d.get("severity")
        out.append({
            "severity": _SEVERITY.get(sev, "info") if sev else "info",
            "message": d.get("message", ""),
            "line": int(start.get("line", 0)) + 1,
            "column": int(start.get("character", 0)) + 1,
            "source": d.get("source", ""),
            "code": d.get("code", ""),
        })
    # 严重度优先排序：error > warning > info > hint
    order = {"error": 0, "warning": 1, "info": 2, "hint": 3}
    out.sort(key=lambda x: (order.get(x["severity"], 9), x["line"]))
    return out


# --- 对外函数 ---
def diagnostics(path: str, root: str) -> dict:
    lang = language_for_path(path)
    if not lang:
        raise LspError(f"不认识的文件类型: {path}")
    client = _get_client(lang, root)
    diags = _fmt_diagnostics(client.diagnostics(path))
    return {"path": path, "language": lang, "count": len(diags),
            "errors": sum(1 for d in diags if d["severity"] == "error"),
            "warnings": sum(1 for d in diags if d["severity"] == "warning"),
            "diagnostics": diags}


def definition(path: str, line: int, column: int, root: str) -> dict:
    lang = language_for_path(path)
    if not lang:
        raise LspError(f"不认识的文件类型: {path}")
    client = _get_client(lang, root)
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    client._ensure_doc(path, text)
    result = client.request("textDocument/definition", {
        "textDocument": {"uri": _path_to_uri(path)},
        "position": {"line": max(0, line - 1), "character": max(0, column - 1)},
    })
    locs = _norm_locations(result)
    return {"path": path, "count": len(locs), "locations": locs}


def references(path: str, line: int, column: int, root: str,
               include_declaration: bool = True) -> dict:
    lang = language_for_path(path)
    if not lang:
        raise LspError(f"不认识的文件类型: {path}")
    client = _get_client(lang, root)
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    client._ensure_doc(path, text)
    result = client.request("textDocument/references", {
        "textDocument": {"uri": _path_to_uri(path)},
        "position": {"line": max(0, line - 1), "character": max(0, column - 1)},
        "context": {"includeDeclaration": bool(include_declaration)},
    })
    locs = _norm_locations(result)
    return {"path": path, "count": len(locs), "locations": locs}


def hover(path: str, line: int, column: int, root: str) -> dict:
    lang = language_for_path(path)
    if not lang:
        raise LspError(f"不认识的文件类型: {path}")
    client = _get_client(lang, root)
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    client._ensure_doc(path, text)
    result = client.request("textDocument/hover", {
        "textDocument": {"uri": _path_to_uri(path)},
        "position": {"line": max(0, line - 1), "character": max(0, column - 1)},
    })
    return {"path": path, "contents": _norm_hover(result)}


def document_symbols(path: str, root: str) -> dict:
    lang = language_for_path(path)
    if not lang:
        raise LspError(f"不认识的文件类型: {path}")
    client = _get_client(lang, root)
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    client._ensure_doc(path, text)
    result = client.request("textDocument/documentSymbol", {
        "textDocument": {"uri": _path_to_uri(path)},
    })
    symbols = _flatten_symbols(result or [])
    return {"path": path, "count": len(symbols), "symbols": symbols}


def _flatten_symbols(items, depth: int = 0) -> list[dict]:
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        sel = it.get("selectionRange") or it.get("range") or it.get("location", {}).get("range") or {}
        start = sel.get("start") or {}
        loc = it.get("location") or {}
        if loc and not sel:
            sel = loc.get("range") or {}
            start = sel.get("start") or {}
        name = it.get("name") or ""
        kind = it.get("kind")
        out.append({
            "name": name,
            "kind": kind,
            "line": int(start.get("line", 0)) + 1,
            "column": int(start.get("character", 0)) + 1,
            "depth": depth,
        })
        children = it.get("children")
        if children:
            out.extend(_flatten_symbols(children, depth + 1))
    return out


def status() -> dict:
    servers = detect_servers()
    with _CLIENTS_LOCK:
        running = [
            {"language": k[0], "root": k[1], "alive": c.alive()}
            for k, c in _CLIENTS.items()
        ]
    return {
        "servers": servers,
        "any_available": any(v["available"] for v in servers.values()),
        "running_clients": running,
    }


def shutdown_all() -> dict:
    with _CLIENTS_LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for c in clients:
        c.shutdown()
    return {"closed": len(clients)}
