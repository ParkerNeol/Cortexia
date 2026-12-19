#!/usr/bin/env python3
"""test_workflows.py — 工作流定义与渲染测试

工作流存的是操作说明（自然语言），不是死步骤。
覆盖：校验、参数替换、清单生成、保存/删除。

运行:
    python tests/test_workflows.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_workflows as wf


def _with_dir(tmp: Path):
    original = wf.WORKFLOW_DIR
    wf.WORKFLOW_DIR = tmp
    return original


def test_validate_ok():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        w = wf.save_workflow({
            "name": "demo-flow",
            "description": "测试",
            "params": ["kw"],
            "instructions": "1. 打开浏览器\n2. 搜索 {{kw}}",
        })
        assert w.name == "demo-flow"
        assert w.params == ["kw"]
        assert "{{kw}}" in w.instructions
    finally:
        wf.WORKFLOW_DIR = original


def test_bad_name_rejected():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        try:
            wf.save_workflow({
                "name": "Bad Name", "description": "x", "instructions": "做点什么",
            })
            assert False, "应该拒绝非法名字"
        except wf.WorkflowError:
            pass
    finally:
        wf.WORKFLOW_DIR = original


def test_missing_instructions_rejected():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        try:
            wf.save_workflow({"name": "no-instr", "description": "x"})
            assert False, "应该拒绝没有 instructions 的工作流"
        except wf.WorkflowError as exc:
            assert "instructions" in str(exc)
    finally:
        wf.WORKFLOW_DIR = original


def test_missing_description_rejected():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        try:
            wf.save_workflow({"name": "no-desc", "instructions": "做点什么"})
            assert False, "应该拒绝没有 description 的工作流"
        except wf.WorkflowError as exc:
            assert "description" in str(exc)
    finally:
        wf.WORKFLOW_DIR = original


def test_render_params():
    w = wf.Workflow(
        name="demo", description="x",
        instructions="搜索 {{keyword}}，然后等 {{seconds}} 秒",
        params=["keyword", "seconds"],
    )
    rendered = wf.render_instructions(w, {"keyword": "天气", "seconds": "3"})
    assert rendered == "搜索 天气，然后等 3 秒"


def test_render_missing_param_keeps_placeholder():
    w = wf.Workflow(
        name="demo", description="x",
        instructions="搜索 {{missing}}",
    )
    rendered = wf.render_instructions(w, {})
    assert rendered == "搜索 {{missing}}"


def test_list_and_delete():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        wf.save_workflow({
            "name": "temp-flow", "description": "x",
            "instructions": "做点什么",
        })
        assert "temp-flow" in wf.list_workflows()
        assert wf.delete_workflow("temp-flow")
        assert "temp-flow" not in wf.list_workflows()
    finally:
        wf.WORKFLOW_DIR = original


def test_catalog_prompt():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        wf.save_workflow({
            "name": "search-flow", "description": "搜索关键词",
            "params": ["kw"], "instructions": "搜索 {{kw}}",
        })
        catalog = wf.catalog_prompt()
        assert "search-flow" in catalog
        assert "搜索关键词" in catalog
        assert "kw" in catalog
    finally:
        wf.WORKFLOW_DIR = original


def test_catalog_empty():
    tmp = Path(tempfile.mkdtemp())
    original = _with_dir(tmp)
    try:
        assert wf.catalog_prompt() == ""
    finally:
        wf.WORKFLOW_DIR = original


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
