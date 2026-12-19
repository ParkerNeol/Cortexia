#!/usr/bin/env python3
"""test_project_probe.py — 工程探针测试

覆盖：各生态识别、多步命令、嵌套扫描、动作规划、执行成功/失败/超时。
全部写入临时目录，不依赖本机装没装对应工具链。

运行:
    python tests/test_project_probe.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_project_probe as pp


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write(root: Path, rel: str, content: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _stacks(result: dict) -> list[dict]:
    return [stack for project in result.get("projects", []) for stack in project["stacks"]]


def _stack(result: dict, ecosystem: str) -> dict:
    for stack in _stacks(result):
        if stack["ecosystem"] == ecosystem:
            return stack
    raise AssertionError(f"没有识别到 {ecosystem}: {_stacks(result)}")


def test_node_with_pnpm():
    root = _tmp()
    _write(root, "package.json", '{"name":"demo","scripts":{"build":"tsc","test":"vitest","dev":"next dev"}}')
    _write(root, "pnpm-lock.yaml")
    result = pp.probe_path(root)
    stack = _stack(result, "node")
    assert "pnpm-lock.yaml" in stack["markers"], stack
    assert stack["actions"]["install"] == [["pnpm", "install"]], stack["actions"]
    assert stack["actions"]["build"] == [["pnpm", "run", "build"]], stack["actions"]
    assert stack["actions"]["test"] == [["pnpm", "run", "test"]], stack["actions"]
    assert stack["actions"]["run"] == [["pnpm", "run", "dev"]], stack["actions"]


def test_python_pytest():
    root = _tmp()
    _write(root, "pyproject.toml", '[project]\nname="demo"\n\n[tool.pytest.ini_options]\n')
    _write(root, "tests/test_demo.py", "def test_ok():\n    assert True\n")
    stack = _stack(pp.probe_path(root), "python")
    test = stack["actions"]["test"][0]
    assert test[0] in ("python", "py"), test
    assert test[1:] == ["-m", "pytest"], test


def test_python_package_run():
    root = _tmp()
    _write(root, "pyproject.toml", "[project]\nname=\"demo\"\n")
    _write(root, "pkg/__init__.py")
    _write(root, "pkg/__main__.py")
    stack = _stack(pp.probe_path(root), "python")
    run = stack["actions"]["run"][0]
    assert run[1:] == ["-m", "pkg"], run


def test_cmake_multistep():
    root = _tmp()
    _write(root, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\n")
    stack = _stack(pp.probe_path(root), "cpp-cmake")
    assert len(stack["actions"]["build"]) == 2, stack["actions"]
    assert stack["actions"]["build"][0][:3] == ["cmake", "-S", "."], stack["actions"]


def test_make_test_target():
    root = _tmp()
    _write(root, "Makefile", "build:\n\t@echo build\n\ntest:\n\t@echo test\n")
    stack = _stack(pp.probe_path(root), "make")
    assert stack["actions"]["test"] == [["make", "test"]], stack["actions"]


def test_rust_and_go():
    root = _tmp()
    _write(root, "Cargo.toml", '[package]\nname="demo"\n')
    _write(root, "go.mod", "module demo\n")
    ecosystems = {stack["ecosystem"] for stack in _stacks(pp.probe_path(root))}
    assert {"rust", "go"} <= ecosystems, ecosystems


def test_unknown_directory():
    root = _tmp()
    result = pp.probe_path(root)
    assert result["ok"] is True
    assert result["count"] == 0, result
    assert result["notes"], result


def test_nested_scan():
    root = _tmp()
    _write(root, "sub/package.json", '{"name":"sub","scripts":{"test":"node test.js"}}')
    result = pp.probe_path(root, depth=1, base=root)
    assert result["count"] == 1, result
    assert result["projects"][0]["root"] == "sub", result


def test_plan_auto_prefers_test():
    root = _tmp()
    _write(root, "package.json", '{"name":"demo","scripts":{"build":"tsc","test":"vitest"}}')
    planned = pp.plan(root)
    assert planned["ok"], planned
    assert planned["action"] == "test", planned


def test_plan_ambiguity():
    root = _tmp()
    _write(root, "a/package.json", '{"name":"a","scripts":{"test":"x"}}')
    _write(root, "b/Cargo.toml", '[package]\nname="b"\n')
    planned = pp.plan(root, depth=1)
    assert planned["ok"] is False, planned
    assert len(planned["candidates"]) == 2, planned


def test_plan_ecosystem_disambiguates():
    root = _tmp()
    _write(root, "a/package.json", '{"name":"a","scripts":{"test":"x"}}')
    _write(root, "b/Cargo.toml", '[package]\nname="b"\n')
    planned = pp.plan(root, ecosystem="rust", depth=1)
    assert planned["ok"], planned
    assert planned["ecosystem"] == "rust", planned


def test_run_steps_success():
    root = _tmp()
    result = pp.run_steps([[sys.executable, "-c", "print('probe ok')"]], root, timeout_seconds=10)
    assert result["ok"] is True, result
    assert "probe ok" in result["steps"][0]["stdout"], result


def test_run_steps_failure_stops():
    root = _tmp()
    steps = [
        [sys.executable, "-c", "import sys; sys.exit(3)"],
        [sys.executable, "-c", "print('should not run')"],
    ]
    result = pp.run_steps(steps, root, timeout_seconds=10)
    assert result["ok"] is False, result
    assert len(result["steps"]) == 1, result
    assert result["steps"][0]["exit_code"] == 3, result


def test_run_steps_timeout():
    root = _tmp()
    result = pp.run_steps(
        [[sys.executable, "-c", "import time; time.sleep(5)"]],
        root,
        timeout_seconds=1,
    )
    assert result["ok"] is False, result
    assert result["steps"][0]["timed_out"] is True, result


def test_probe_rejects_file():
    root = _tmp()
    file_path = _write(root, "a.txt", "x")
    result = pp.probe_path(file_path)
    assert result["ok"] is False, result


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
