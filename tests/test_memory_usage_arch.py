#!/usr/bin/env python3
"""记忆应用层（Phase 0-3）单元测试。

覆盖：
  - cortexia_memory_usage：规则归因 / 账本 / utility / recall_weight / stats
  - cortexia_memory_pack：状态闸门 / 冲突标注 / 分块渲染 / surfaced 收集 / 约束缺失
  - cortexia_memory_bindings：allow / block / warn / default / override
全部走临时目录（环境变量覆盖），不碰真实数据。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cortexia_mem_arch_")
os.environ["CORTEXIA_MEMORY_USAGE_DIR"] = _TMP
os.environ["CORTEXIA_MEMORY_BINDINGS_FILE"] = str(Path(_TMP) / "bindings.json")

import cortexia_memory_usage as usage          # noqa: E402
import cortexia_memory_pack as pack            # noqa: E402
import cortexia_memory_bindings as bindings    # noqa: E402


class TestUsage(unittest.TestCase):
    def setUp(self):
        usage.reset()

    def test_attribute_used_vs_ignored(self):
        surfaced = [
            {"memory_id": "m1", "usable": "默认两层PCB板", "status": "active"},
            {"memory_id": "m2", "usable": "用户住在天津", "status": "active"},
        ]
        answer = "这次还是按两层 PCB 板来布线。"
        used, ignored = usage.attribute(surfaced, answer)
        self.assertIn("m1", used)
        self.assertIn("m2", ignored)

    def test_stale_is_ignored(self):
        surfaced = [{"memory_id": "m9", "usable": "两层板", "status": "stale"}]
        used, ignored = usage.attribute(surfaced, "两层板")
        self.assertIn("m9", ignored)
        self.assertNotIn("m9", used)

    def test_record_turn_and_utility(self):
        surfaced = [{"memory_id": "m1", "usable": "默认两层PCB板", "status": "active"}]
        usage.record_turn("s1", "布线", "按两层 PCB 板布线", surfaced)
        self.assertTrue(usage._utility_path().exists())
        # 样本不足 3 次，recall_weight 恒为 1.0
        self.assertEqual(usage.recall_weight("m1"), 1.0)
        # 再刷两次，样本够了且一直 helpful -> 权重应 >1.0
        usage.record_turn("s1", "布线", "按两层 PCB 板布线", surfaced)
        usage.record_turn("s1", "布线", "按两层 PCB 板布线", surfaced)
        w = usage.recall_weight("m1")
        self.assertGreater(w, 1.0)

    def test_contradicted_lowers_weight(self):
        surfaced = [{"memory_id": "m2", "usable": "默认四层板", "status": "active"}]
        for _ in range(4):
            usage.record_turn("s2", "q", "无关回答", surfaced,
                              contradicted=["m2"])
        w = usage.recall_weight("m2")
        self.assertLess(w, 1.0)

    def test_stats(self):
        surfaced = [{"memory_id": "m1", "usable": "两层板", "status": "active"}]
        usage.record_turn("s3", "q", "用两层板", surfaced)
        st = usage.stats()
        self.assertEqual(st["turns"], 1)
        self.assertEqual(st["total_surfaced"], 1)
        self.assertEqual(st["total_used"], 1)


class TestPack(unittest.TestCase):
    def test_status_gate(self):
        today = pack._today()
        self.assertEqual(pack._to_item({"id": "a", "text": "x", "confidence": "stated",
                                        "lifecycle": "long"})["status"], "active")
        self.assertEqual(pack._to_item({"id": "b", "text": "x", "confidence": "inferred",
                                        "lifecycle": "long"})["status"], "tentative")
        self.assertEqual(pack._to_item({"id": "c", "text": "x", "confidence": "stated",
                                        "candidate": True, "lifecycle": "long"})["status"],
                         "tentative")
        expired = pack._to_item({"id": "d", "text": "x", "confidence": "stated",
                                 "lifecycle": "task", "expires": "2000-01-01"})
        self.assertEqual(expired["status"], "stale")
        self.assertEqual(expired["lifecycle"], "task")

    def test_hard_marker(self):
        self.assertTrue(pack._to_item({"id": "a", "text": "默认两层板"})["hard"])
        self.assertFalse(pack._to_item({"id": "b", "text": "喜欢蓝色"})["hard"])

    def test_conflict_annotation(self):
        import cortexia_session_extract as se
        old_sim = se._fact_similarity
        old_thr = se.FACT_DEDUP_THRESHOLD
        se._fact_similarity = lambda a, b: 0.7
        se.FACT_DEDUP_THRESHOLD = 0.85
        try:
            items = [
                pack._to_item({"id": "a", "text": "默认两层板", "confidence": "stated",
                               "topic": "hw"}),
                pack._to_item({"id": "b", "text": "默认四层板", "confidence": "stated",
                               "topic": "hw"}),
            ]
            items = pack.annotate(items)
            self.assertEqual(items[0]["status"], "conflict")
            self.assertEqual(items[1]["status"], "conflict")
            self.assertIn("b", items[0]["conflicts_with"])
        finally:
            se._fact_similarity = old_sim
            se.FACT_DEDUP_THRESHOLD = old_thr

    def test_render_blocks(self):
        items = [
            {"memory_id": "1", "text": "默认两层板", "hard": True, "status": "active"},
            {"memory_id": "2", "text": "喜欢蓝色", "hard": False, "status": "active"},
            {"memory_id": "3", "text": "可能养猫", "hard": False, "status": "tentative"},
        ]
        text = pack.render_facts(items)
        self.assertIn("必须遵守", text)
        self.assertIn("已知事实", text)
        self.assertIn("待定", text)
        self.assertIn("默认两层板", text)

    def test_surfaced_collect(self):
        pack.begin_turn("sess-x", "布线")
        pack.stash("sess-x", "布线", [
            {"memory_id": "f1", "kind": "fact", "usable": "两层板", "status": "active"}])

        class Tail:
            id = "t1"
            title = "PCB 笔记"
            summary = "两层板布局"

        pack.note_tail("sess-x", "布线", Tail())
        items = pack.take_surfaced("sess-x", "布线")
        ids = {i["memory_id"] for i in items}
        self.assertEqual(ids, {"f1", "t1"})

    def test_constraint_misses(self):
        items = [
            {"memory_id": "h1", "text": "默认两层板", "hard": True, "status": "active"},
            {"memory_id": "h2", "text": "禁止使用钽电容", "hard": True, "status": "active"},
        ]
        missed = pack.constraint_misses(items, "这次用两层板，电容选了陶瓷的")
        self.assertNotIn("h1", missed)  # 提到两层板
        self.assertIn("h2", missed)     # 没提禁用钽电容


class TestBindings(unittest.TestCase):
    def _write(self, data):
        import json
        Path(os.environ["CORTEXIA_MEMORY_BINDINGS_FILE"]).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def setUp(self):
        self._write({"bindings": [
            {"id": "b_pcb_layers", "enabled": True,
             "when": {"tools": ["pcb_route"]},
             "target": {"tools": ["pcb_route"], "param": "layers"},
             "constraint": {"kind": "enum", "value": 2},
             "enforcement": "block", "reason": "默认两层板"},
            {"id": "b_default", "enabled": True,
             "target": {"tools": ["pcb_route"], "param": "layers"},
             "constraint": {"kind": "enum", "value": 2},
             "enforcement": "block", "apply_default": True, "reason": "默认两层板"},
        ]})

    def test_allow_when_compliant(self):
        d = bindings.precheck("pcb_route", {"layers": 2})
        self.assertEqual(d["action"], "allow")

    def test_block_when_violating(self):
        d = bindings.precheck("pcb_route", {"layers": 4})
        self.assertEqual(d["action"], "block")
        self.assertIn("b_pcb_layers", d["message"])

    def test_override_downgrades_to_warn(self):
        d = bindings.precheck("pcb_route", {"layers": 4, "override": "客户要求四层"})
        self.assertEqual(d["action"], "warn")

    def test_default_injected_when_missing(self):
        d = bindings.precheck("pcb_route", {})
        self.assertEqual(d["action"], "default")
        self.assertEqual(d["param"], "layers")
        self.assertEqual(d["value"], 2)

    def test_other_tool_unaffected(self):
        d = bindings.precheck("write_file", {"path": "a.txt"})
        self.assertEqual(d["action"], "allow")


if __name__ == "__main__":
    unittest.main(verbosity=2)
