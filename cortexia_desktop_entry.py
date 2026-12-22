#!/usr/bin/env python3
"""cortexia_desktop_entry — 桌面版 Python 后端的统一入口（PyInstaller 打包目标）

打包成 cortexia-backend.exe 后，Electron 主进程用三种方式调用：
    cortexia-backend.exe api --port 8765      # 常驻 API 服务
    cortexia-backend.exe cli chain stats      # 一次性 CLI（BFF 写操作用）
    cortexia-backend.exe daemon               # 主动守护进程（含空闲后台工作者）

与源码运行的区别只有两处：
1. 代码在 exe 内部（sys._MEIPASS），数据根由 CORTEXIA_HOME 指定
2. 不能再 importlib 加载 cortexia-ai.py 的源码路径，改用 runpy 跑同一份代码

源码环境下也能直接跑，方便验证打包前后的行为一致。
"""

import os
import runpy
import sys
from pathlib import Path


def _code_dir() -> Path:
    """代码所在目录：打包后是解压目录，源码运行是脚本目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


CODE_DIR = _code_dir()
sys.path.insert(0, str(CODE_DIR))

# 打包后 __file__ 在解压目录里，各模块靠它定位 cortexia-ai.py 等子脚本，
# 所以这里不需要再改；数据根统一由 CORTEXIA_HOME 决定。
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")


def _run_api(argv: list[str]) -> None:
    sys.argv = ["cortexia_api.py", *argv]
    runpy.run_path(str(CODE_DIR / "cortexia_api.py"), run_name="__main__")


def _run_cli(argv: list[str]) -> None:
    sys.argv = ["cortexia-ai.py", *argv]
    runpy.run_path(str(CODE_DIR / "cortexia-ai.py"), run_name="__main__")


def _run_daemon(argv: list[str]) -> None:
    sys.argv = ["cortexia_proactive_daemon.py", *argv]
    runpy.run_path(str(CODE_DIR / "cortexia_proactive_daemon.py"), run_name="__main__")


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        print("用法: cortexia-backend api [--port N] | cli <子命令> ... | daemon")
        sys.exit(2)

    mode, rest = argv[0], argv[1:]
    if mode == "api":
        _run_api(rest)
    elif mode == "cli":
        _run_cli(rest)
    elif mode == "daemon":
        _run_daemon(rest)
    else:
        print(f"未知模式: {mode}")
        sys.exit(2)


if __name__ == "__main__":
    main()
