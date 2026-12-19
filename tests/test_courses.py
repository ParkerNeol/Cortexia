#!/usr/bin/env python3
"""test_courses.py — 课程表存储与周次展开测试

覆盖：字段校验丢弃、单双周过滤、weeks 范围过滤、无学期起点时退回 ISO 周、
导入覆盖写入。运行：python tests/test_courses.py
"""

import sys
import tempfile
from datetime import date
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_courses as cc


GOOD = [
    {"name": "高数", "weekday": 1, "start": "08:00", "end": "09:40",
     "weeks": [1, 2, 3], "place": "教一301"},
    {"name": "英语", "weekday": 1, "start": "10:00", "end": "11:40",
     "pattern": "odd"},
    {"name": "物理", "weekday": 3, "start": "14:00", "end": "17:00",
     "pattern": "even"},
]
BAD = {"name": "坏", "weekday": 9, "start": "x", "end": "y"}


def test_save_validates():
    with tempfile.TemporaryDirectory() as td:
        r = cc.save_courses(GOOD + [BAD], root=td)
        assert r["saved"] == 3 and r["dropped"] == 1, r
        stored = cc.load_courses(root=td)
        assert stored[0]["weeks"] == [1, 2, 3]
        assert stored[1]["pattern"] == "odd"


def test_week_filter():
    with tempfile.TemporaryDirectory() as td:
        cc.save_courses(GOOD, semester_start="2026-09-07", root=td)
        # 2026-09-07 是第 1 周（odd）：英语在，高数在（第1周），物理不在（even）
        text = cc.week_text(reference=date(2026, 9, 7), days=7, root=td)
        assert "英语" in text and "高数" in text and "物理" not in text
        # 推到第 2 周（even）：物理出现，英语消失
        text2 = cc.week_text(reference=date(2026, 9, 14), days=7, root=td)
        assert "物理" in text2 and "英语" not in text2


def test_weeks_range():
    with tempfile.TemporaryDirectory() as td:
        cc.save_courses(GOOD, semester_start="2026-09-07", root=td)
        text = cc.week_text(reference=date(2026, 10, 5), days=7, root=td)
        # 第 5 周：高数（weeks [1,2,3]）退出，其余按 pattern 正常
        assert "高数" not in text
        assert "英语" in text  # odd 周


def test_iso_fallback():
    with tempfile.TemporaryDirectory() as td:
        cc.save_courses(GOOD, root=td)  # 无学期起点
        text = cc.week_text(days=7, root=td)
        # ISO 周退化也能展开到这周排了的课
        assert ("高数" in text) or ("英语" in text) or ("物理" in text)


def test_empty_and_clear():
    with tempfile.TemporaryDirectory() as td:
        assert cc.week_text(days=7, root=td) == ""
        cc.save_courses(GOOD, root=td)
        assert "物理" in cc.week_text(days=7, root=td)  # 今天周三，偶数周物理照常
        cc.clear_courses(root=td)
        assert cc.load_courses(root=td) == []
        assert cc.week_text(days=7, root=td) == ""


if __name__ == "__main__":
    test_save_validates()
    test_week_filter()
    test_weeks_range()
    test_iso_fallback()
    test_empty_and_clear()
    print("test_courses.py 全部通过")
