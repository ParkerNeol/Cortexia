#!/usr/bin/env python3
"""test_shell_session.py — 持久交互式 shell 会话测试

覆盖：起交互式 shell 后状态跨写入保留（变量）、游标不重复吐输出、
command 模式增量读、会话列表、关闭杀进程、会话不存在报错、并发上限。

跑法：python eval/test_shell_session.py
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT))

import cortexia_shell_session as ss


class ShellSessionTests(unittest.TestCase):
    def tearDown(self):
        for s in ss.list_sessions()["sessions"]:
            try:
                ss.close_session(s["session_id"])
            except ss.ShellSessionError:
                pass

    def test_state_preserved_across_writes(self):
        info = ss.open_session(command="", yield_ms=600)
        sid = info["session_id"]
        self.assertEqual(info["status"], "running")
        ss.write_stdin(sid, "MYVAR=123\n", yield_ms=200)
        out = ss.write_stdin(sid, "echo VAL=$MYVAR\n", yield_ms=600)["output"]
        self.assertIn("VAL=123", out)

    def test_cursor_no_duplicate(self):
        sid = ss.open_session(command="", yield_ms=400)["session_id"]
        ss.write_stdin(sid, "echo UNIQUE_MARK\n", yield_ms=500)
        again = ss.read_output(sid, yield_ms=100)["output"]
        self.assertNotIn("UNIQUE_MARK", again)

    def test_command_mode_incremental(self):
        cmd = "for i in 1 2 3; do echo L$i; sleep 0.15; done; sleep 1; echo END"
        sid = ss.open_session(command=cmd, yield_ms=100)["session_id"]
        time.sleep(0.8)
        out = ss.read_output(sid, yield_ms=300)["output"]
        self.assertIn("L2", out)
        self.assertIn("L3", out)

    def test_list_and_close(self):
        sid = ss.open_session(command="", yield_ms=300)["session_id"]
        self.assertGreaterEqual(ss.list_sessions()["count"], 1)
        res = ss.close_session(sid)
        self.assertTrue(res["closed"])

    def test_unknown_session_raises(self):
        with self.assertRaises(ss.ShellSessionError):
            ss.write_stdin("nope_not_real", "x", yield_ms=10)

    def test_open_bad_cwd(self):
        with self.assertRaises(ss.ShellSessionError):
            ss.open_session(command="", cwd="Z:/definitely/not/here", yield_ms=10)

    def test_max_sessions(self):
        opened = []
        try:
            for _ in range(ss.MAX_SESSIONS):
                opened.append(ss.open_session(command="", yield_ms=100)["session_id"])
            with self.assertRaises(ss.ShellSessionError):
                ss.open_session(command="", yield_ms=50)
        finally:
            for sid in opened:
                try:
                    ss.close_session(sid)
                except ss.ShellSessionError:
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
