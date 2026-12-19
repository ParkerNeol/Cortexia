#!/usr/bin/env python3
"""test_skill_check.py — 技能静态校验测试

覆盖：frontmatter 合法性、CLI 子命令存在性、工具名拼写、正文长度、校验日期过期。
全部写入临时目录，不碰真实 skills/。

运行:
    python tests/test_skill_check.py
"""

import sys
import tempfile
from datetime import date
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_skill_check import check_skill

CLI = {"chain", "ingest", "session-import"}
TOOLS = {"read_file", "write_file", "apply_patch", "execute_command", "glob_files"}
TODAY = date(2026, 11, 24)


def _skill(body: str, name: str = "good-skill", description: str = "测试用技能") -> Path:
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _checks(path: Path) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for issue in check_skill(path, CLI, TOOLS, today=TODAY):
        found.setdefault(issue.check, []).append(issue.message)
    return found


def test_clean_skill_passes():
    path = _skill("用 `read_file` 读文件。\n\n最后校验: 2026-11-01")
    assert _checks(path) == {}


def test_bad_name_reported():
    path = _skill("正文", name="Bad_Name")
    assert "frontmatter" in _checks(path)


def test_missing_description_reported():
    path = _skill("正文", description="")
    assert "frontmatter" in _checks(path)


def test_unknown_cli_command_reported():
    path = _skill("```bash\npython cortexia-ai.py chain-nope\n```\n\n最后校验: 2026-11-01")
    assert "cli-command" in _checks(path)


def test_known_cli_command_ok():
    path = _skill("```bash\npython cortexia-ai.py chain stats\n```\n\n最后校验: 2026-11-01")
    assert "cli-command" not in _checks(path)


def test_misspelled_tool_reported():
    path = _skill("用 `read_fil` 读文件。\n\n最后校验: 2026-11-01")
    assert "tool-name" in _checks(path)


def test_short_word_not_mistaken_for_tool():
    """glob 是 glob_files 的前缀，但作为普通词不该误报。"""
    path = _skill("用 `glob` 参数过滤。\n\n最后校验: 2026-11-01")
    assert "tool-name" not in _checks(path)


def test_long_body_warns():
    body = "\n".join(f"第 {i} 行" for i in range(100)) + "\n\n最后校验: 2026-11-01"
    assert "body-length" in _checks(_skill(body))


def test_stale_date_warns():
    path = _skill("正文\n\n最后校验: 2026-01-01")
    assert "stale" in _checks(path)


def test_missing_check_date_warns():
    path = _skill("正文没有日期")
    assert "stale" in _checks(path)


def test_bad_enables_reported():
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "SKILL.md"
    path.write_text(
        "---\nname: x-skill\ndescription: d\nenables: [read_file, no_such_tool]\n---\n\n"
        "正文\n\n最后校验: 2026-11-01",
        encoding="utf-8",
    )
    assert "enables" in _checks(path)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  [OK] {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  [FAIL] {fn.__name__}  {exc}")
    print("=" * 50)
    if failed:
        print(f"  {failed} 个测试失败")
        sys.exit(1)
    print("  全部测试通过 [OK]")
