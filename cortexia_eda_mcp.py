"""常驻 lceda-pro MCP HTTP 客户端（供 pcb_router / eda 插件复用）。

每次 spawn `lceda-pro.exe invoke` 要 2~90s（Electron 启动 + 连接），走常驻
`lceda-pro --mcp http --port 3030` 连接后单次 ~0.1~0.5s。地址在
`.cortexia/eda.json` 的 `mcp_url` 覆盖，或环境变量 CORTEXIA_EDA_MCP_URL；设 false 关闭。
不可达时抛 McpDown，调用方自行回退 spawn CLI。
"""
import json
import os
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

_DEFAULT = "http://127.0.0.1:3030"
_SERVER_TRIED = False


class McpDown(Exception):
    """MCP 常驻服务不可达 / 协议异常，调用方应回退 spawn CLI。"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def _find_exe():
    env = os.environ.get("CORTEXIA_EDA_EXE")
    if env and Path(env).is_file():
        return env
    try:
        p = _repo_root() / ".cortexia" / "eda.json"
        if p.is_file():
            cfg = json.loads(p.read_text(encoding="utf-8"))
            if cfg.get("exe") and Path(cfg["exe"]).is_file():
                return cfg["exe"]
    except Exception:  # noqa: BLE001
        pass
    d = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"
    return d if Path(d).is_file() else None


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def ensure_server(url: str) -> bool:
    """端口没起就 detached 拉起 `lceda-pro --mcp http`，最多等 15s。每进程只试一次。"""
    global _SERVER_TRIED
    u = urlparse(url)
    host = u.hostname or "127.0.0.1"
    port = u.port or 3030
    if _port_open(host, port):
        return True
    if _SERVER_TRIED:
        return False
    _SERVER_TRIED = True
    exe = _find_exe()
    if not exe:
        return False
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
    try:
        subprocess.Popen([exe, "--mcp", "http", "--host", host, "--port", str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
    except Exception:  # noqa: BLE001
        return False
    for _ in range(30):
        if _port_open(host, port):
            return True
        time.sleep(0.5)
    return False


def mcp_url():
    env = os.environ.get("CORTEXIA_EDA_MCP_URL")
    if env is not None:
        return env if env not in ("", "0", "false", "off") else None
    try:
        p = _repo_root() / ".cortexia" / "eda.json"
        if p.is_file():
            cfg = json.loads(p.read_text(encoding="utf-8"))
            if "mcp_url" in cfg:
                v = cfg.get("mcp_url")
                return None if v in (False, "", "0", "off") else str(v)
    except Exception:  # noqa: BLE001
        pass
    return _DEFAULT


def _rpc(url: str, payload: dict, timeout_s: float):
    body = json.dumps(payload).encode("utf-8")
    req = Request(url.rstrip("/") + "/", data=body,
                  headers={"Content-Type": "application/json",
                           "Accept": "application/json, text/event-stream"})
    with urlopen(req, timeout=timeout_s) as r:
        data = r.read().decode("utf-8", "replace")
    obj = None
    for line in reversed(data.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                break
            except ValueError:
                continue
    return obj


def _inner(obj):
    if not obj or "result" not in obj:
        return None
    res = obj["result"] or {}
    if res.get("isError"):
        return None
    content = res.get("content") or []
    if not content or content[0].get("type") != "text":
        return None
    try:
        return json.loads(content[0]["text"])
    except ValueError:
        return None


def call(path: str, inp: dict, timeout_s: float):
    """调一个 CLI 子命令（lceda-pro.call）。返回内部业务封套 dict，不可达抛 McpDown。"""
    url = mcp_url()
    if not url:
        raise McpDown()
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "lceda-pro.call",
                          "arguments": {"path": path, "input": inp}}}
    try:
        obj = _rpc(url, payload, timeout_s)
        inner = _inner(obj)
    except Exception as exc:  # noqa: BLE001
        # 常驻服务没起 -> 自启一次再试
        if ensure_server(url):
            try:
                obj = _rpc(url, payload, timeout_s)
                inner = _inner(obj)
            except Exception as exc2:  # noqa: BLE001
                raise McpDown(str(exc2)) from exc2
        else:
            raise McpDown(str(exc)) from exc
    if inner is None:
        raise McpDown("empty/error MCP result")
    return inner


def invoke_code(session_id: str, code: str, timeout_ms: int = 60000, args=None):
    """执行一段编辑器命令空间 JS。成功返回 value；业务错误抛 RuntimeError；不可达抛 McpDown。"""
    inp = {"session": session_id, "code": code, "timeout": int(timeout_ms)}
    if args is not None:
        inp["args"] = args
    inner = call("invoke", inp, max(15.0, timeout_ms / 1000.0 + 15))
    if not inner.get("ok"):
        err = inner.get("error") or {}
        raise RuntimeError(f"{err.get('code')}: {err.get('message')}")
    return inner.get("data")
