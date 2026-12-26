#!/usr/bin/env python3
"""test_path_hint.py — 路径失败提示（把死路变成一次重试）

覆盖：
- 目标不存在时列出同级目录实际条目并给最接近的名字（.spill 猜哈希文件族）
- 中文项目目录猜错时列出真实目录
- workspace/ 前缀增删的候选纠正保持原行为

运行:
    python tests/test_path_hint.py
"""

import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_api as api

_ORIG_VAULT = api.VAULT_DIR


def test_sibling_lists_files():
    with tempfile.TemporaryDirectory() as tmp:
        api.VAULT_DIR = Path(tmp)
        try:
            d = api.VAULT_DIR / "workspace" / ".spill" / "sess_x"
            d.mkdir(parents=True)
            (d / "pcb_query-abc.txt").write_text("x", encoding="utf-8")
            (d / "board.png").write_text("x", encoding="utf-8")
            hint = api._sibling_hint(".spill/sess_x/pcb_query-none.txt")
            assert "pcb_query-abc.txt" in hint and "board.png" in hint, hint
            # 近似的长哈希文件名要能指出来
            (d / "read_file-1234567890ab.txt").write_text("x", encoding="utf-8")
            h2 = api._sibling_hint(".spill/sess_x/read_file-1234567890cd.txt")
            assert "read_file-1234567890ab.txt" in h2, h2
            # workspace 前缀写法也要命中
            h3 = api._sibling_hint("workspace/.spill/sess_x/pcb_query-none.txt")
            assert "pcb_query-abc.txt" in h3, h3
        finally:
            api.VAULT_DIR = _ORIG_VAULT
    print("  [OK] 同级目录条目 + 近似文件名")


def test_add_path_hint_end_to_end():
    with tempfile.TemporaryDirectory() as tmp:
        api.VAULT_DIR = Path(tmp)
        try:
            d = api.VAULT_DIR / "workspace" / "项目" / "灯的板"
            d.mkdir(parents=True)
            (d / "README.md").write_text("x", encoding="utf-8")
            r = {"error": "list_dir: 目录不存在：项目/灯的板x"}
            api._add_path_hint("list_dir", r)
            assert "提示" in r["error"] and "灯的板" in r["error"], r["error"]
        finally:
            api.VAULT_DIR = _ORIG_VAULT
    print("  [OK] 端到端补提示")


def test_workspace_prefix_candidate():
    with tempfile.TemporaryDirectory() as tmp:
        api.VAULT_DIR = Path(tmp)
        try:
            d = api.VAULT_DIR / "workspace" / "项目" / "灯的板"
            d.mkdir(parents=True)
            (d / "README.md").write_text("x", encoding="utf-8")
            r = {"error": "read_file: 文件不存在：项目/灯的板/README.md"}
            api._add_path_hint("read_file", r)
            assert "workspace/项目/灯的板/README.md" in r["error"], r["error"]
        finally:
            api.VAULT_DIR = _ORIG_VAULT
    print("  [OK] workspace/ 前缀候选纠正")


def test_file_vs_dir_hint():
    with tempfile.TemporaryDirectory() as tmp:
        api.VAULT_DIR = Path(tmp)
        try:
            f = api.VAULT_DIR / "workspace" / "note.md"
            f.parent.mkdir(parents=True)
            f.write_text("x", encoding="utf-8")
            r = {"error": "grep_search: 不是目录：workspace/note.md"}
            api._add_path_hint("grep_search", r)
            assert "read_file" in r["error"], r["error"]
        finally:
            api.VAULT_DIR = _ORIG_VAULT
    print("  [OK] 文件当目录的纠正保持")


if __name__ == "__main__":
    print("=" * 50)
    print()
    test_sibling_lists_files()
    test_add_path_hint_end_to_end()
    test_workspace_prefix_candidate()
    test_file_vs_dir_hint()
    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
