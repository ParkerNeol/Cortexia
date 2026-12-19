#!/usr/bin/env python3
"""test_experience_push.py — 晨间经验摘要推送单元测试

覆盖：从链尾 lessons_learned 收集经验、生成出站消息、无经验时不推。
不依赖真实数据，用临时目录。

运行:
    python tests/test_experience_push.py
"""

import json
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_session_extract as se
import cortexia_outbox as outbox


CST = timezone(timedelta(hours=8))


def _setup_vault() -> Path:
    tmp = Path(tempfile.mkdtemp())
    (tmp / "project").mkdir(parents=True)
    (tmp / ".cortexia").mkdir()
    return tmp


def _write_tail(tmp: Path, project: str, lessons: list[dict]) -> Path:
    tails = tmp / "project" / project / "tails"
    tails.mkdir(parents=True)
    path = tails / "t_example.yaml"
    path.write_text(
        "layer: 2\n"
        "type: chain_tail_summary\n"
        f"project: {project}\n"
        "lessons_learned:\n"
        + "".join(
            f"- problem: {item.get('problem', '')}\n"
            f"  solution: {item.get('solution', '')}\n"
            f"  insight: {item.get('insight', '')}\n"
            for item in lessons
        ),
        encoding="utf-8",
    )
    return path


def test_collect_lessons():
    tmp = _setup_vault()
    tail = _write_tail(tmp, "演示项目", [
        {"problem": "重复踩同一个坑", "solution": "先写测试", "insight": "验证器先行再写实现"},
        {"problem": "只有问题没有结论", "solution": "", "insight": ""},
    ])
    lessons = se.collect_lessons_from_results([{"tail_file": tail, "project": "演示项目"}])
    assert len(lessons) == 2, lessons
    assert lessons[0]["text"] == "验证器先行再写实现"
    assert lessons[0]["project"] == "演示项目"
    assert lessons[1]["text"] == "只有问题没有结论"
    print("  [OK] 收集 lessons_learned\n")


def test_push_digest():
    tmp = _setup_vault()
    tail = _write_tail(tmp, "演示项目", [
        {"insight": "验证器先行再写实现"},
    ])
    now = datetime(2026, 12, 11, 8, 0, tzinfo=CST)
    item = se.push_experience_digest(
        [{"tail_file": tail, "project": "演示项目"}], tmp, now=now)
    assert item, "应入队"
    assert item["kind"] == "experience"
    assert item["dedupe_key"] == "experience:2026-12-11"
    assert "验证器先行再写实现" in item["body"]
    assert item["title"] == "昨天的经验"

    saved = json.loads(
        (outbox.outbox_dir(tmp) / f"{item['id']}.json").read_text(encoding="utf-8"))
    assert saved["kind"] == "experience"

    again = se.push_experience_digest(
        [{"tail_file": tail, "project": "演示项目"}], tmp, now=now)
    assert again is None, "同一天去重"
    print("  [OK] 经验入队与去重\n")


def test_no_lessons_no_push():
    tmp = _setup_vault()
    tail = _write_tail(tmp, "空项目", [])
    now = datetime(2026, 12, 11, 8, 0, tzinfo=CST)
    assert se.push_experience_digest(
        [{"tail_file": tail, "project": "空项目"}], tmp, now=now) is None
    print("  [OK] 无经验不推送\n")


def main() -> None:
    test_collect_lessons()
    test_push_digest()
    test_no_lessons_no_push()
    print("  全部通过")


if __name__ == "__main__":
    main()
