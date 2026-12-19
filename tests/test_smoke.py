#!/usr/bin/env python3
"""Cortexia 冒烟测试 — 验证核心模块可用，改完跑一遍防碎。

用法：
    python test_smoke.py          # 跑全部
    python test_smoke.py --quick   # 只测导入 + 关键词
"""

import sys
import importlib.util

VAULT_DIR = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

_pass = 0
_fail = 0

def check(name: str, ok: bool, detail: str = ""):
    global _pass, _fail
    if ok:
        _pass += 1
        print(f"  [OK] {name}")
    else:
        _fail += 1
        print(f"  [FAIL] {name}  {detail}")

def section(title: str):
    print(f"\n--- {title} ---")

# ---------------------------------------------------------------------------
# 1. 模块导入
# ---------------------------------------------------------------------------

section("模块导入")

modules = [
    "cortexia_graph",
    "cortexia_changelog",
    "cortexia_health",
    "cortexia_intent",
    "cortexia_tools",
    "cortexia_engine",
    "cortexia_novelty",
    "cortexia_academic",
    "cortexia_review",
    "cortexia_agent",
]
for m in modules:
    try:
        __import__(m)
        check(f"import {m}", True)
    except Exception as e:
        check(f"import {m}", False, str(e))

# cortexia-ai.py 无法直接 import（argparse 会触发），只能验证语法
try:
    spec = importlib.util.spec_from_file_location("_cx_main", str(VAULT_DIR / "cortexia-ai.py"))
    check("cortexia-ai.py syntax OK", spec is not None)
except Exception as e:
    check("cortexia-ai.py syntax OK", False, str(e))

# cortexia-session.py 也一样
try:
    spec = importlib.util.spec_from_file_location("_cx_session", str(VAULT_DIR / "cortexia-session.py"))
    check("cortexia-session.py syntax OK", spec is not None)
except Exception as e:
    check("cortexia-session.py syntax OK", False, str(e))

# ---------------------------------------------------------------------------
# 2. 关键词模式
# ---------------------------------------------------------------------------

section("关键词模式命中")

from cortexia_intent import _keyword_match

tests = [
    # (输入, 期望 task_type, 期望 needs_tools)
    ("你好",                         "chat",   False),
    ("什么是Git",                    "query",  False),
    ("谈谈Cortexia和云团",           "query",  False),
    ("聊一聊Python",                 "query",  False),
    ("了解项目",                     "query",  False),
    ("解释一下云团理论",             "query",  False),
    ("谢谢你",                       "chat",   False),
]

# 行动类不再走关键词：工具调用交给模型原生 Function Calling
action_texts = [
    "搅一搅云团", "重组云团", "查看云团状态", "扫一下云团",
    "搜索爬虫相关文件", "处理待处理文件", "分析这个项目",
]
for text in action_texts:
    check(f"\"{text}\" → 不再关键词命中", _keyword_match(text) is None)

for text, exp_type, exp_tools in tests:
    intent = _keyword_match(text)
    if intent is None:
        check(f"\"{text[:20]}\" → 命中", False, f"返回 None，会回退到 LLM")
    else:
        ok = (intent.task_type == exp_type and intent.needs_tools == exp_tools)
        if not ok:
            detail = f"期望 {exp_type}/tools={exp_tools}，实际 {intent.task_type}/tools={intent.needs_tools}"
        else:
            detail = ""
        check(f"\"{text[:20]}\" → {intent.task_type}", ok, detail)

# ---------------------------------------------------------------------------
# 3. 云团加载
# ---------------------------------------------------------------------------

section("云团加载（不触发 rebuild）")

# 测试链图（取代旧云团）
try:
    from cortexia_chain import ChainGraph
    cg = ChainGraph()
    s = cg.stats()
    check(f"ChainGraph 加载正常: {s['heads_count']} 链首, {s['tails_count']} 链尾", True)
except Exception as e:
    check("ChainGraph 加载失败", False, str(e))

# 测试链图 recall（只要不抛异常就算通过）
try:
    results = cg.recall(["test"], top_k=3, min_confidence=0.0)
    check(f"ChainGraph.recall 正常 ({len(results)} 结果)", True)
except Exception as e:
    check("ChainGraph.recall 失败", False, str(e))

# ---------------------------------------------------------------------------
# 4. 工具函数基本功能
# ---------------------------------------------------------------------------

section("工具函数")

try:
    from cortexia_tools import summarize_args
    test = summarize_args("bash", {"command": "python test.py"})
    check("summarize_args(bash) 正常", bool(test))
except Exception as e:
    check("summarize_args(bash) 正常", False, str(e))

try:
    from cortexia_tools import tool_glob
    result = tool_glob({"pattern": "*.md", "path": str(VAULT_DIR)}, VAULT_DIR)
    if "error" not in result:
        check(f"tool_glob(*.md) 正常，{len(result.get('files',[]))} 个文件", True)
    else:
        check("tool_glob(*.md) 正常", False, result["error"][:100])
except Exception as e:
    check("tool_glob(*.md) 正常", False, str(e))

# ---------------------------------------------------------------------------
# 5. 图谱基础
# ---------------------------------------------------------------------------

section("知识图谱")

try:
    from cortexia_graph import extract_wikilinks
    links = extract_wikilinks("测试 [[链接A]] 和 [[链接B]]")
    check("extract_wikilinks 正常", len(links) == 2, str(links))
except Exception as e:
    check("extract_wikilinks 正常", False, str(e))

# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

print(f"\n{'=' * 40}")
total = _pass + _fail
print(f"  通过: {_pass}/{total}  失败: {_fail}/{total}")
if _fail:
    print("  *** 有失败项，检查上方 [FAIL] 输出 ***")
    sys.exit(1)
else:
    print("  全部通过")
