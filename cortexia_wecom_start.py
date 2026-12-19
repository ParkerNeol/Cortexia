"""Cortexia 企业微信网关开机自启入口。

幂等：8765 已在跑就只起网关；否则先起 API 再起网关。
用 pythonw.exe 运行，无控制台窗口。日志写 .cortexia/wecom_gateway.log。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / ".cortexia"
API_URL = "http://127.0.0.1:8765"


def _log(msg: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    with (LOG_DIR / "wecom_gateway.log").open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def _api_alive() -> bool:
    try:
        with urllib.request.urlopen(f"{API_URL}/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def _spawn(args: list[str], log_name: str) -> subprocess.Popen:
    log = (LOG_DIR / log_name).open("a", encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.Popen(
        args,
        cwd=str(ROOT),
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def main() -> None:
    py = sys.executable

    if not _api_alive():
        _log("启动 cortexia_api.py")
        _spawn([py, "-u", "cortexia_api.py", "--port", "8765"], "wecom_api.log")
        for _ in range(60):
            if _api_alive():
                break
            time.sleep(1)
        else:
            _log("API 启动超时，仍尝试启动网关")
    else:
        _log("API 已在运行，跳过")

    _log("启动 cortexia_proactive_daemon.py")
    _spawn([py, "-u", "cortexia_proactive_daemon.py"],
           "proactive_daemon_console.log")

    _log("启动 cortexia_wecom.py")
    _spawn([py, "-u", "cortexia_wecom.py"], "wecom_gateway.log")


if __name__ == "__main__":
    main()
