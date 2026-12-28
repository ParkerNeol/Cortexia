#!/usr/bin/env python3
"""cortexia_code_review 验收测试（零第三方依赖，unittest）。

运行：python eval/test_cortexia_code_review.py
也兼容 python -I：脚本自己把仓库根目录加进 sys.path。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import cortexia_code_review as rv  # noqa: E402


SAMPLE = {
    "overall_correctness": "patch is incorrect",
    "overall_explanation": "存在空指针风险。",
    "overall_confidence_score": 0.9,
    "findings": [
        {
            "title": "未判空直接取属性",
            "body": "user 可能为 None，取 .name 会崩溃。",
            "confidence_score": 0.95,
            "priority": 1,
            "code_location": {
                "absolute_file_path": "src/a.py",
                "line_range": {"start": 10, "end": 12},
            },
        },
        {
            "title": "边界少一位",
            "body": "range(n) 应为 range(n+1)。",
            "confidence_score": 0.6,
            "priority": 0,
            "code_location": {"absolute_file_path": "src/b.py", "line_range": {"start": 3, "end": 3}},
        },
    ],
}


class TestParse(unittest.TestCase):
    def test_plain_json(self):
        r = rv.parse_review_output(json.dumps(SAMPLE))
        self.assertEqual(r.parsed_mode, "json")
        self.assertEqual(len(r.findings), 2)
        self.assertEqual(r.findings[0].priority, 0)  # P0 排前
        self.assertEqual(r.findings[0].path, "src/b.py")
        self.assertFalse(r.ok)

    def test_code_fence(self):
        text = "```json\n" + json.dumps(SAMPLE) + "\n```"
        r = rv.parse_review_output(text)
        self.assertEqual(r.parsed_mode, "json")
        self.assertEqual(len(r.findings), 2)

    def test_trailing_commas(self):
        text = '{"overall_correctness":"patch is correct","findings":[{"title":"x","priority":2,"confidence_score":40,},],}'
        r = rv.parse_review_output(text)
        self.assertEqual(r.parsed_mode, "json")
        self.assertEqual(r.findings[0].priority, 2)
        self.assertAlmostEqual(r.findings[0].confidence, 0.4, places=4)
        self.assertTrue(r.ok)

    def test_embedded_object_with_braces_in_string(self):
        payload = json.dumps({"findings": [{"title": "含有 {花括号} 的标题", "priority": 1}]})
        text = "先说明一下背景，结论如下：\n" + payload + "\n以上。"
        r = rv.parse_review_output(text)
        self.assertEqual(r.parsed_mode, "extracted")
        self.assertEqual(len(r.findings), 1)
        self.assertIn("{花括号}", r.findings[0].title)

    def test_fallback_plain_text(self):
        r = rv.parse_review_output("这不像是 JSON，只是纯文本结论。")
        self.assertEqual(r.parsed_mode, "fallback")
        self.assertEqual(r.findings, [])
        self.assertIn("纯文本", r.overall_explanation)

    def test_priority_and_line_variants(self):
        f1 = rv._parse_finding({"title": "a", "priority": "P2", "code_location": {"file_path": "x.py", "lines": [7, 9]}})
        self.assertEqual(f1.priority, 2)
        self.assertEqual((f1.start, f1.end), (7, 9))
        self.assertEqual(f1.location(), "x.py:7-9")
        f2 = rv._parse_finding({"title": "b", "severity": 3, "path": "y.py", "line_range": "12-14"})
        self.assertEqual(f2.priority, 3)
        self.assertEqual((f2.start, f2.end), (12, 14))
        f3 = rv._parse_finding({"summary": "c", "line": 5})
        self.assertEqual((f3.start, f3.end), (5, 5))

    def test_out_of_range_priority_dropped(self):
        f = rv._parse_finding({"title": "a", "priority": 9})
        self.assertIsNone(f.priority)
        self.assertEqual(f.priority_label, "P?")


class TestRender(unittest.TestCase):
    def test_markdown_contains_checklist_and_location(self):
        r = rv.parse_review_output(json.dumps(SAMPLE))
        md = rv.render_review_markdown(r)
        self.assertIn("[ ] P0", md)
        self.assertIn("src/b.py:3-3", md)
        self.assertIn("共 2 条问题", md)

    def test_selection_marks(self):
        r = rv.parse_review_output(json.dumps(SAMPLE))
        md = rv.render_review_markdown(r, selection=[True, False])
        self.assertIn("[x] P0", md)
        self.assertIn("[ ] P1", md)

    def test_summary_line(self):
        r = rv.parse_review_output(json.dumps(SAMPLE))
        line = rv.summary_line(r)
        self.assertIn("发现 2 条", line)
        self.assertIn("改动有问题", line)

    def test_empty_findings(self):
        r = rv.parse_review_output('{"overall_correctness":"patch is correct","findings":[]}')
        self.assertIn("未发现", rv.render_review_markdown(r))
        self.assertTrue(r.ok)


class TestPrompt(unittest.TestCase):
    def test_includes_files_diff_intent(self):
        p = rv.build_review_prompt("diff --git a b\n+hello", ["a.py", "b.py"], user_intent="看安全")
        self.assertIn("变更文件（共 2 个", p)
        self.assertIn("a.py", p)
        self.assertIn("```diff", p)
        self.assertIn("看安全", p)

    def test_truncation_note(self):
        big = "x" * 5000
        p = rv.build_review_prompt(big, ["a.py"], max_diff_chars=1000)
        self.assertIn("已截断", p)

    def test_caps_file_list(self):
        files = ["f%d.py" % i for i in range(60)]
        p = rv.build_review_prompt("d", files)
        self.assertIn("仅列前 40", p)


class TestSchema(unittest.TestCase):
    def test_tool_schema_shape(self):
        self.assertEqual(rv.REVIEW_TOOL_SCHEMA["name"], "code_review")
        props = rv.REVIEW_TOOL_SCHEMA["input_schema"]["properties"]
        self.assertIn("base", props)
        self.assertIn("intent", props)


class TestGitAndRun(unittest.TestCase):
    def _make_repo(self, td):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "init", "-q"], cwd=td, check=True, env=env)
        with open(os.path.join(td, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("def f():\n    return 1\n")
        subprocess.run(["git", "add", "a.py"], cwd=td, check=True, env=env)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=td, check=True, env=env)
        with open(os.path.join(td, "a.py"), "w", encoding="utf-8") as fh:
            fh.write("def f():\n    return 2\n")
        with open(os.path.join(td, "new.py"), "w", encoding="utf-8") as fh:
            fh.write("print('hi')\n")

    def test_collect_and_run(self):
        if shutil.which("git") is None:
            self.skipTest("git 不可用")
        td = tempfile.mkdtemp()
        try:
            self._make_repo(td)
            diff, files, err = rv.collect_git_diff(td, base="HEAD")
            self.assertEqual(err, "")
            self.assertIn("a.py", files)
            self.assertIn("new.py", files)  # 未跟踪也纳入
            self.assertIn("return 2", diff)
            self.assertIn("print('hi')", diff)

            def fake_runner(system_prompt, user_prompt):
                self.assertIn("代码评审", system_prompt)
                self.assertIn("a.py", user_prompt)
                return json.dumps(SAMPLE)

            out = rv.run_review(diff, files, fake_runner, cwd=td)
            self.assertEqual(out["result"].parsed_mode, "json")
            self.assertTrue(os.path.exists(out["paths"]["json"]))
            self.assertTrue(os.path.exists(out["paths"]["md"]))
            with open(out["paths"]["json"], encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(len(saved["findings"]), 2)
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
