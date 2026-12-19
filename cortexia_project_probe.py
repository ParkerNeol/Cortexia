#!/usr/bin/env python3
"""cortexia_project_probe — 工程探针

识别一个目录属于什么工程、该用什么命令构建/测试/运行。只做检测和命令规划，
不执行；执行在 plugins/devtools/tools.py 里，走工具权限层。

设计约束：
- 纯静态：只读标记文件和 package.json/pyproject 等，不运行任何项目代码。
- 不猜：拿不准的命令宁可不给，返回空槽位，让模型用 execute_command 自己决定。
- 命令是列表的列表（steps），因为 CMake、前端安装+构建这类动作需要多步。

对外接口：
    probe_path(root, depth=1, base=None) -> dict
    plan(root, action="auto", ecosystem=None, depth=1, base=None) -> dict
    run_steps(steps, cwd, timeout_seconds=300, abort_check=None) -> dict
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "dist", "build", "target", "bin", "obj", ".next", ".next-desktop",
    ".idea", ".vscode", ".gradle", ".tox", "vendor",
}
MAX_DIRS = 800
MAX_OUTPUT = 8000
MAX_TIMEOUT = 600
_ACTIONS = ("install", "build", "test", "run", "lint")
_AUTO_ORDER = ("test", "build", "run", "install", "lint")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _which(*names: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _marker(directory: Path, name: str) -> bool:
    if any(char in name for char in "*?["):
        return any(directory.glob(name))
    return (directory / name).is_file()


def _first_marker(directory: Path, names: tuple[str, ...]) -> list[str]:
    return [name for name in names if _marker(directory, name)]


def _has_dir(directory: Path, name: str) -> bool:
    return (directory / name).is_dir()


def _relative(path: Path, base: Path | None) -> str:
    if base is None:
        return str(path)
    try:
        return path.resolve().relative_to(base.resolve()).as_posix() or "."
    except ValueError:
        return str(path)


def _tool_status(tool: str, cwd: Path) -> tuple[bool, str]:
    if not tool:
        return True, ""
    if "/" in tool or "\\" in tool:
        candidate = Path(tool)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        exists = candidate.exists()
        return exists, str(candidate) if exists else tool
    found = shutil.which(tool)
    return bool(found), found or tool


# ---------------------------------------------------------------------------
# 各生态检测器
# ---------------------------------------------------------------------------

def _stack(ecosystem: str, markers: list[str], actions: dict, tool: str,
           cwd: Path, notes: list[str] | None = None) -> dict:
    clean = {
        action: [list(step) for step in steps]
        for action, steps in actions.items()
        if steps
    }
    available, resolved = _tool_status(tool, cwd)
    summary_bits = [f"{action}: {' && '.join(_display(step) for step in steps)}"
                    for action, steps in clean.items()]
    return {
        "ecosystem": ecosystem,
        "markers": markers,
        "actions": clean,
        "tool": tool,
        "tool_resolved": resolved,
        "tool_available": available,
        "notes": notes or [],
        "summary": ecosystem + (" | " + " | ".join(summary_bits) if summary_bits else ""),
    }


def _display(step: list[str]) -> str:
    return " ".join(step)


def _detect_node(directory: Path) -> dict | None:
    if not (directory / "package.json").is_file():
        return None
    data = _read_json(directory / "package.json")
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    scripts = {k: v for k, v in scripts.items() if isinstance(v, str)}

    markers = ["package.json"]
    manager = "npm"
    if (directory / "bun.lockb").exists() or (directory / "bun.lock").exists():
        manager, markers = "bun", markers + ["bun.lock"]
    elif (directory / "pnpm-lock.yaml").exists():
        manager, markers = "pnpm", markers + ["pnpm-lock.yaml"]
    elif (directory / "yarn.lock").exists():
        manager, markers = "yarn", markers + ["yarn.lock"]
    elif (directory / "package-lock.json").exists():
        manager, markers = "npm", markers + ["package-lock.json"]

    actions: dict[str, list[list[str]]] = {"install": [[manager, "install"]]}
    if "build" in scripts:
        actions["build"] = [[manager, "run", "build"]]
    if "test" in scripts:
        actions["test"] = [[manager, "run", "test"]]
    if "dev" in scripts:
        actions["run"] = [[manager, "run", "dev"]]
    elif "start" in scripts:
        actions["run"] = [[manager, "run", "start"]]
    if "lint" in scripts:
        actions["lint"] = [[manager, "run", "lint"]]

    notes = []
    if scripts:
        notes.append("package.json 脚本: " + ", ".join(sorted(scripts)))
    return _stack("node", markers, actions, manager, directory, notes)


def _detect_python(directory: Path) -> dict | None:
    markers = _first_marker(directory, (
        "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
        "Pipfile", "poetry.lock", "uv.lock", "tox.ini", "pytest.ini",
        "manage.py", "environment.yml",
    ))
    if not markers:
        return None

    tool = "python" if _which("python") else ("py" if _which("py") else "python")
    actions: dict[str, list[list[str]]] = {}

    if (directory / "uv.lock").exists():
        actions["install"] = [["uv", "sync"]]
    elif (directory / "poetry.lock").exists():
        actions["install"] = [["poetry", "install"]]
    elif (directory / "Pipfile").exists():
        actions["install"] = [["pipenv", "install"]]
    elif (directory / "requirements.txt").is_file():
        actions["install"] = [[tool, "-m", "pip", "install", "-r", "requirements.txt"]]
    elif (directory / "pyproject.toml").is_file() or (directory / "setup.py").is_file():
        actions["install"] = [[tool, "-m", "pip", "install", "-e", "."]]

    pyproject = directory / "pyproject.toml"
    if pyproject.is_file():
        actions["build"] = [[tool, "-m", "build"]]

    pyproject_text = _read_text(pyproject)
    requirements_text = _read_text(directory / "requirements.txt")
    wants_pytest = (
        (directory / "pytest.ini").is_file()
        or (directory / "conftest.py").is_file()
        or "pytest" in pyproject_text
        or "pytest" in requirements_text
        or ((directory / "tox.ini").is_file()
            and "pytest" in _read_text(directory / "tox.ini"))
    )
    if wants_pytest:
        actions["test"] = [[tool, "-m", "pytest"]]
    elif _has_dir(directory, "tests") or any(directory.glob("test_*.py")):
        actions["test"] = [[tool, "-m", "unittest", "discover"]]

    if (directory / "manage.py").is_file():
        actions["run"] = [[tool, "manage.py", "runserver"]]
    elif (directory / "main.py").is_file():
        actions["run"] = [[tool, "main.py"]]
    else:
        package = _python_package(directory)
        if package:
            actions["run"] = [[tool, "-m", package]]

    notes = []
    if not _which("python") and not _which("py"):
        notes.append("本机没有可用 python 解释器，建议命令无法执行")
    return _stack("python", markers, actions, tool, directory, notes)


def _python_package(directory: Path) -> str | None:
    for child in sorted(directory.iterdir()):
        if not child.is_dir() or child.name in SKIP_DIRS:
            continue
        if (child / "__init__.py").is_file() and (child / "__main__.py").is_file():
            return child.name
    return None


def _detect_rust(directory: Path) -> dict | None:
    if not (directory / "Cargo.toml").is_file():
        return None
    actions = {
        "build": [["cargo", "build"]],
        "test": [["cargo", "test"]],
        "run": [["cargo", "run"]],
    }
    return _stack("rust", ["Cargo.toml"], actions, "cargo", directory)


def _detect_go(directory: Path) -> dict | None:
    if not (directory / "go.mod").is_file():
        return None
    actions = {
        "build": [["go", "build", "./..."]],
        "test": [["go", "test", "./..."]],
    }
    if (directory / "main.go").is_file():
        actions["run"] = [["go", "run", "."]]
    return _stack("go", ["go.mod"], actions, "go", directory)


def _detect_maven(directory: Path) -> dict | None:
    if not (directory / "pom.xml").is_file():
        return None
    wrapper = "mvnw.cmd" if os.name == "nt" and (directory / "mvnw.cmd").exists() else (
        "./mvnw" if (directory / "mvnw").exists() else None
    )
    tool = wrapper or "mvn"
    actions = {
        "build": [[tool, "-q", "-DskipTests", "package"]],
        "test": [[tool, "-q", "test"]],
    }
    return _stack("java-maven", ["pom.xml"], actions, tool, directory)


def _detect_gradle(directory: Path) -> dict | None:
    markers = _first_marker(directory, ("build.gradle", "build.gradle.kts"))
    if not markers:
        return None
    if os.name == "nt" and (directory / "gradlew.bat").exists():
        tool = "gradlew.bat"
    elif (directory / "gradlew").exists():
        tool = "./gradlew"
    else:
        tool = "gradle"
    actions = {
        "build": [[tool, "build"]],
        "test": [[tool, "test"]],
    }
    return _stack("java-gradle", markers, actions, tool, directory)


def _detect_dotnet(directory: Path) -> dict | None:
    markers = []
    for pattern in ("*.sln", "*.csproj", "*.fsproj", "*.vbproj"):
        markers.extend(path.name for path in sorted(directory.glob(pattern)))
    if not markers:
        return None
    actions = {
        "build": [["dotnet", "build"]],
        "test": [["dotnet", "test"]],
        "run": [["dotnet", "run"]],
    }
    return _stack("dotnet", markers[:6], actions, "dotnet", directory)


def _detect_cmake(directory: Path) -> dict | None:
    if not (directory / "CMakeLists.txt").is_file():
        return None
    actions = {
        "build": [
            ["cmake", "-S", ".", "-B", "build"],
            ["cmake", "--build", "build"],
        ],
        "test": [["ctest", "--test-dir", "build", "--output-on-failure"]],
    }
    return _stack("cpp-cmake", ["CMakeLists.txt"], actions, "cmake", directory)


def _detect_make(directory: Path) -> dict | None:
    if (directory / "CMakeLists.txt").is_file():
        return None
    names = [name for name in ("Makefile", "makefile", "GNUmakefile")
             if (directory / name).is_file()]
    if not names:
        return None
    actions = {"build": [["make"]]}
    text = _read_text(directory / names[0])
    if re.search(r"^test\s*:", text, re.MULTILINE):
        actions["test"] = [["make", "test"]]
    return _stack("make", names, actions, "make", directory)


def _detect_ruby(directory: Path) -> dict | None:
    if not (directory / "Gemfile").is_file():
        return None
    actions = {"install": [["bundle", "install"]]}
    if (directory / "spec").is_dir():
        actions["test"] = [["bundle", "exec", "rspec"]]
    elif (directory / "test").is_dir():
        actions["test"] = [["bundle", "exec", "rake", "test"]]
    return _stack("ruby", ["Gemfile"], actions, "bundle", directory)


def _detect_php(directory: Path) -> dict | None:
    if not (directory / "composer.json").is_file():
        return None
    data = _read_json(directory / "composer.json")
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    actions = {"install": [["composer", "install"]]}
    if "test" in scripts:
        actions["test"] = [["composer", "test"]]
    elif (directory / "vendor" / "bin" / "phpunit").exists():
        actions["test"] = [["vendor/bin/phpunit"]]
    return _stack("php", ["composer.json"], actions, "composer", directory)


def _detect_swift(directory: Path) -> dict | None:
    if not (directory / "Package.swift").is_file():
        return None
    actions = {
        "build": [["swift", "build"]],
        "test": [["swift", "test"]],
    }
    return _stack("swift", ["Package.swift"], actions, "swift", directory)


def _detect_deno(directory: Path) -> dict | None:
    markers = _first_marker(directory, ("deno.json", "deno.jsonc"))
    if not markers:
        return None
    data = _read_json(directory / markers[0])
    tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
    actions = {}
    if "build" in tasks:
        actions["build"] = [["deno", "task", "build"]]
    if "test" in tasks:
        actions["test"] = [["deno", "task", "test"]]
    else:
        actions["test"] = [["deno", "test"]]
    if "dev" in tasks:
        actions["run"] = [["deno", "task", "dev"]]
    elif "start" in tasks:
        actions["run"] = [["deno", "task", "start"]]
    return _stack("deno", markers, actions, "deno", directory)


def _detect_elixir(directory: Path) -> dict | None:
    if not (directory / "mix.exs").is_file():
        return None
    actions = {
        "build": [["mix", "compile"]],
        "test": [["mix", "test"]],
    }
    return _stack("elixir", ["mix.exs"], actions, "mix", directory)


_DETECTORS = (
    _detect_node,
    _detect_python,
    _detect_rust,
    _detect_go,
    _detect_maven,
    _detect_gradle,
    _detect_dotnet,
    _detect_cmake,
    _detect_make,
    _detect_ruby,
    _detect_php,
    _detect_swift,
    _detect_deno,
    _detect_elixir,
)


# ---------------------------------------------------------------------------
# 扫描与规划
# ---------------------------------------------------------------------------

def _detect_dir(directory: Path) -> list[dict]:
    stacks = []
    for detector in _DETECTORS:
        try:
            stack = detector(directory)
        except Exception:
            continue
        if stack:
            stacks.append(stack)
    return stacks


def probe_path(root: Path, depth: int = 1, base: Path | None = None) -> dict:
    """扫描 root 及其子目录，返回识别到的工程和可用动作。"""
    root = Path(root).resolve()
    if not root.is_dir():
        return {"ok": False, "error": f"不是目录: {root}"}
    depth = max(0, min(int(depth), 3))

    queue: list[tuple[Path, int]] = [(root, 0)]
    projects: list[dict] = []
    seen = 0
    truncated = False

    while queue:
        if seen >= MAX_DIRS:
            truncated = True
            break
        directory, level = queue.pop(0)
        seen += 1
        stacks = _detect_dir(directory)
        if stacks:
            projects.append({
                "root": _relative(directory, base),
                "stacks": stacks,
            })
        if level >= depth:
            continue
        try:
            children = sorted(directory.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.is_symlink():
                continue
            if child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            queue.append((child, level + 1))

    return {
        "ok": True,
        "root": _relative(root, base),
        "count": len(projects),
        "projects": projects,
        "truncated": truncated,
        "notes": [] if projects else ["没有找到常见工程标记文件（package.json / pyproject.toml / Cargo.toml 等）"],
    }


def _candidate_projects(result: dict) -> list[tuple[dict, dict]]:
    pairs = []
    for project in result.get("projects", []):
        for stack in project.get("stacks", []):
            pairs.append((project, stack))
    return pairs


def plan(root: Path, action: str = "auto", ecosystem: str | None = None,
         depth: int = 1, base: Path | None = None) -> dict:
    """选择要执行的工程和动作，返回步骤。不执行。"""
    result = probe_path(root, depth=depth, base=base)
    if not result.get("ok"):
        return result

    pairs = _candidate_projects(result)
    if ecosystem:
        pairs = [(project, stack) for project, stack in pairs
                 if stack.get("ecosystem") == ecosystem]
    if not pairs:
        return {
            "ok": False,
            "error": "没有识别到匹配的工程" + (f"（ecosystem={ecosystem}）" if ecosystem else ""),
            "projects": result.get("projects", []),
        }

    root_rel = _relative(Path(root).resolve(), base)
    at_root = [(project, stack) for project, stack in pairs if project.get("root") == root_rel]
    pool = at_root or pairs

    if len(pool) > 1:
        ecosystems = {stack.get("ecosystem") for _project, stack in pool}
        if len(ecosystems) > 1 or not at_root:
            return {
                "ok": False,
                "error": "有多个工程，请用 path 指定具体目录，或用 ecosystem 指定类型",
                "candidates": [
                    {"root": project.get("root"), "ecosystem": stack.get("ecosystem")}
                    for project, stack in pool
                ],
            }

    project, stack = pool[0]
    actions = stack.get("actions", {})
    chosen = action
    if chosen == "auto":
        chosen = next((name for name in _AUTO_ORDER if name in actions), None)
        if chosen is None:
            return {
                "ok": False,
                "error": "该工程没有可自动选择的操作",
                "ecosystem": stack.get("ecosystem"),
                "available": sorted(actions),
                "root": project.get("root"),
            }
    if chosen not in actions:
        return {
            "ok": False,
            "error": f"该工程没有 {chosen} 命令",
            "ecosystem": stack.get("ecosystem"),
            "available": sorted(actions),
            "root": project.get("root"),
        }

    return {
        "ok": True,
        "project": project.get("root"),
        "ecosystem": stack.get("ecosystem"),
        "action": chosen,
        "steps": actions[chosen],
        "tool": stack.get("tool"),
        "tool_available": stack.get("tool_available"),
        "notes": stack.get("notes", []),
    }


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def _prepare(step: list[str], cwd: Path) -> tuple[object, bool, str, str]:
    """返回 (命令列表/字符串, 是否 shell, 展示文本, 错误)。"""
    if not step:
        return [], False, "", "空命令"
    token = str(step[0])
    rest = [str(part) for part in step[1:]]
    display = " ".join([token, *rest])
    win = os.name == "nt"

    has_sep = "/" in token or "\\" in token
    if has_sep:
        candidate = Path(token)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        if not candidate.exists():
            return [], False, display, f"找不到可执行文件: {token}"
        if win:
            return subprocess.list2cmdline([str(candidate), *rest]), True, display, ""
        return [str(candidate), *rest], False, display, ""

    candidate = cwd / token
    if candidate.exists():
        if win:
            return subprocess.list2cmdline([str(candidate), *rest]), True, display, ""
        return [str(candidate), *rest], False, display, ""

    resolved = shutil.which(token)
    if not resolved:
        return [], False, display, f"本机找不到 {token}，请先安装对应工具链"
    if win and resolved.lower().endswith((".cmd", ".bat")):
        return subprocess.list2cmdline([resolved, *rest]), True, display, ""
    return [resolved, *rest], False, display, ""


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _tail(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return "…（输出过长，省略前段）\n" + text[-limit:]


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        else:
            proc.kill()
    except Exception:
        pass


def _run_one(step: list[str], cwd: Path, timeout_seconds: int,
             abort_check=None) -> dict:
    command, use_shell, display, error = _prepare(step, cwd)
    if error:
        return {
            "command": display,
            "exit_code": None,
            "timed_out": False,
            "aborted": False,
            "duration_seconds": 0.0,
            "stdout": "",
            "stderr": error,
        }

    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("NO_COLOR", "1")
    env.setdefault("FORCE_COLOR", "0")

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    start = time.monotonic()
    timed_out = False
    aborted = False

    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.Popen(
                command,
                shell=use_shell,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=err_file,
                **kwargs,
            )
        except (OSError, ValueError) as exc:
            return {
                "command": display,
                "exit_code": None,
                "timed_out": False,
                "aborted": False,
                "duration_seconds": round(time.monotonic() - start, 2),
                "stdout": "",
                "stderr": f"启动命令失败: {exc}",
            }
        deadline = start + max(1, timeout_seconds)
        while True:
            if abort_check is not None:
                try:
                    abort_check()
                except Exception:
                    aborted = True
                    _kill(proc)
                    break
            if proc.poll() is not None:
                break
            if time.monotonic() > deadline:
                timed_out = True
                _kill(proc)
                break
            time.sleep(0.2)

        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill(proc)
        out_file.seek(0)
        err_file.seek(0)
        stdout = _decode(out_file.read())
        stderr = _decode(err_file.read())

    return {
        "command": display,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "aborted": aborted,
        "duration_seconds": round(time.monotonic() - start, 2),
        "stdout": _tail(stdout),
        "stderr": _tail(stderr),
    }


def run_steps(steps: list[list[str]], cwd: Path, timeout_seconds: int = 300,
              abort_check=None) -> dict:
    """依次执行步骤，任一失败即停。返回每步结果。"""
    cwd = Path(cwd).resolve()
    if not cwd.is_dir():
        return {"ok": False, "error": f"目录不存在: {cwd}"}
    timeout_seconds = max(1, min(int(timeout_seconds or 300), MAX_TIMEOUT))

    results = []
    ok = True
    for step in steps:
        result = _run_one(step, cwd, timeout_seconds, abort_check)
        results.append(result)
        if result.get("timed_out"):
            result.setdefault("stderr", "")
            result["stderr"] = (result["stderr"] + f"\n命令超过 {timeout_seconds} 秒，已终止").strip()
            ok = False
            break
        if result.get("aborted"):
            ok = False
            break
        if result.get("exit_code") != 0:
            ok = False
            break

    return {
        "ok": bool(ok and results and all(r.get("exit_code") == 0 for r in results)),
        "cwd": str(cwd),
        "steps": results,
        "duration_seconds": round(sum(r.get("duration_seconds", 0) for r in results), 2),
    }
