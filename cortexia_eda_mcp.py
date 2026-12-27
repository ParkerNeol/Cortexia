"""常驻 lceda-pro MCP HTTP 客户端（供 pcb_router / eda 插件复用）。

每次 spawn `lceda-pro.exe invoke` 要 2~90s（Electron 启动 + 连接），走常驻
`lceda-pro --mcp http --port 3030` 连接后单次 ~0.1~0.5s。地址在
`.cortexia/eda.json` 的 `mcp_url` 覆盖，或环境变量 CORTEXIA_EDA_MCP_URL；设 false 关闭。
不可达时抛 McpDown，调用方自行回退 spawn CLI。
"""
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

_DEFAULT = "http://127.0.0.1:3030"


class McpDown(Exception):
    """MCP 常驻服务不可达 / 协议异常，调用方应回退 spawn CLI。"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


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
    try:
        obj = _rpc(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "lceda-pro.call",
                                    "arguments": {"path": path, "input": inp}}}, timeout_s)
        inner = _inner(obj)
    except Exception as exc:  # noqa: BLE001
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
