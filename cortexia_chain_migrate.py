#!/usr/bin/env python3
"""cortexia_chain_migrate — 链首维度迁移

Phase 2 迁移脚本：给链首补 dimension / recall_policy 字段，并按关键词推断维度。

旧数据加载时 ChainHead.from_dict 已经会补默认值（knowledge / auto），
本脚本做的是"按语义重新归类"，把明显不属于知识维度的链首挪到正确维度。

用法:
    python cortexia_chain_migrate.py            # 只预览，不写入
    python cortexia_chain_migrate.py --apply    # 执行迁移并保存
    python cortexia_chain_migrate.py --apply --dry-run-json   # 输出变更 JSON
"""

import argparse
import os
import json
import re
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
sys.path.insert(0, str(CODE_DIR))

from cortexia_chain import (  # noqa: E402
    ChainGraph,
    DIMENSIONS,
    DIMENSION_DEFAULT_POLICY,
    normalize_dimension,
)


# ---------------------------------------------------------------------------
# 规则：关键词 → 维度
# ---------------------------------------------------------------------------
# 顺序敏感：先匹配到的规则生效。规则用正则，对关键词做 search。
# 只写"明显"的规则，拿不准的一律留在 knowledge，避免误判。
#
# Phase 5 修正：原来的规则是"关键词里出现某个字就算"，在真实数据上误判严重
# （"认知地形"→values、"目标检测"→values、"矩阵选择"→decision、"历史记录"→timeline）。
# 现在改成两类规则：
#   STRONG_RULES  强特征词，出现即判定（创伤、复盘、睡眠……）
#   WEAK_RULES    弱特征词，只在关键词以该词结尾时判定（"学习目标"→values，
#                 但"目标检测"不会；"历史记录"→timeline，但"数据结构"不会）

STRONG_RULES: list[tuple[str, str]] = [
    (r"创伤|焦虑|抑郁|内耗|孤独|恐惧|情绪|心情|心理|崩溃", "emotion"),
    (r"复盘|决策|取舍|权衡|教训", "decision"),
    (r"睡眠|作息|精力|疲劳|饮食|锻炼|健身", "body"),
    (r"人际|社交|导师|同事|家人|朋友", "social"),
    (r"价值观|信念|心智|思维模式|自我认知|人生意义", "values"),
    (r"用户画像|个人画像|性格", "profile"),
    (r"里程碑|发展史|演进史", "timeline"),
]

WEAK_RULES: list[tuple[str, str]] = [
    (r"项目$", "project"),
    (r"^压力$", "emotion"),
    (r"^反思$", "decision"),
    (r"^健康$|^身体$|^运动$|^作息", "body"),
    (r"^关系$|^沟通$|^协作$|^团队$|^人际", "social"),
    (r"^原则$|^哲学$|^意义$|目标$|^认知$|价值观$", "values"),
    (r"^偏好$|^习惯$|^画像$|^风格$", "profile"),
    (r"^时间线$|^阶段$|^周期$|^历史$", "timeline"),
]

RULES: list[tuple[str, str]] = STRONG_RULES + WEAK_RULES

_COMPILED = [(re.compile(p, re.IGNORECASE), dim) for p, dim in RULES]


def infer_dimension(keyword: str, current: str = "knowledge") -> str:
    """根据关键词推断维度。没有命中规则时保持当前维度。"""
    for pattern, dim in _COMPILED:
        if pattern.search(keyword):
            return dim
    return current


_LLM_DIM_SYSTEM = """给下面这批链首关键词分别标注维度，只输出 JSON：

{"assignments": {"关键词": "维度", ...}}

维度只能是：values（价值观）、social（人际社交）、profile（个人画像）、
knowledge（知识/技术）、timeline（时间线/阶段）、emotion（情绪心理）、
decision（决策复盘）、body（身体作息）、project（项目）。

规则：
- 按关键词的真实语义判断，不要望文生义（"目标检测"是 knowledge，不是 values；
  "矩阵选择"是 knowledge，不是 decision）。
- 拿不准的一律标 knowledge。
- 每个输入关键词都要出现在 assignments 里。
- 只输出 JSON，不要解释。"""


def infer_dimensions_batch(keywords: list[str],
                           current: str = "knowledge") -> dict[str, str]:
    """批量用 LLM 推断维度。未启用/失败返回空 dict（由规则兜底）。"""
    kws = [k.strip() for k in keywords if k and k.strip()]
    if not kws:
        return {}
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return {}
    except Exception:
        return {}

    out: dict[str, str] = {}
    # 链首可能上千个，分块喂，避免单次 prompt 过大
    chunk_size = 80
    for start in range(0, len(kws), chunk_size):
        chunk = kws[start:start + chunk_size]
        try:
            data = llm_ops.call_operation_json(
                "chain.dimension", _LLM_DIM_SYSTEM,
                json.dumps({"keywords": chunk}, ensure_ascii=False),
            )
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        assignments = data.get("assignments")
        if not isinstance(assignments, dict):
            continue
        for kw, dim in assignments.items():
            if not isinstance(kw, str) or not isinstance(dim, str):
                continue
            if kw.strip() in chunk and dim.strip() in DIMENSIONS:
                out[kw.strip()] = dim.strip()
    return out


# ---------------------------------------------------------------------------
# 学科领域：knowledge 链首按"主要挂载的笔记目录"归到领域
# ---------------------------------------------------------------------------
# 知识笔记的维度全是 knowledge，按维度分区只会得到一个球。所以在展示层
# 再分一层领域：链首 → 它连接最多的笔记链尾所在目录 → 目录映射到领域。
# 领域只写进链首别名（"领域:物理"），不新增字段，链图数据格式不变。

DOMAIN_ALIAS_PREFIX = "领域:"
DOMAIN_MIN_COVERAGE = 0.4   # 主导目录至少占该链首链尾的 40% 才认领


def infer_head_domain(cg: ChainGraph, head_id: str) -> str:
    """链首的学科领域：它连接的笔记链尾里，目录映射后占多数的领域。"""
    from cortexia_note_import import note_domain

    counts: dict[str, int] = {}
    total = 0
    for tid in cg.head_to_tail.get(head_id, ()):
        tail = cg.tails.get(tid)
        if tail is None or not tail.is_note:
            continue
        total += 1
        dom = note_domain(tail.source_path)
        counts[dom] = counts.get(dom, 0) + 1
    if not total:
        return ""
    dom, n = max(counts.items(), key=lambda kv: kv[1])
    if dom == "其他" or n / total < DOMAIN_MIN_COVERAGE:
        return ""
    return dom


def plan_domains(cg: ChainGraph) -> list[dict]:
    """计算学科领域迁移计划：给 knowledge 链首补/改 "领域:xx" 别名。"""
    plan = []
    for hid, head in cg.heads.items():
        if head.dimension != "knowledge":
            continue
        dom = infer_head_domain(cg, hid)
        if not dom:
            continue
        wanted = DOMAIN_ALIAS_PREFIX + dom
        current = [a for a in head.aliases if a.startswith(DOMAIN_ALIAS_PREFIX)]
        if current == [wanted]:
            continue
        plan.append({
            "head_id": hid,
            "keyword": head.keyword,
            "domain": dom,
            "from_aliases": current,
            "to_aliases": [a for a in head.aliases
                           if not a.startswith(DOMAIN_ALIAS_PREFIX)] + [wanted],
            "tail_count": len(cg.head_to_tail.get(hid, ())),
        })
    return plan


def apply_domains(cg: ChainGraph, plan: list[dict]) -> int:
    changed = 0
    for item in plan:
        if cg.set_head_aliases(item["head_id"], item["to_aliases"]):
            changed += 1
    if changed:
        cg.save()
    return changed


def plan_migration(cg: ChainGraph) -> list[dict]:
    """计算迁移计划，不修改任何数据。"""
    plan = []
    # 先用 LLM 批量标注（更准），拿不到的再按关键词规则兜底
    llm_dims = infer_dimensions_batch([h.keyword for h in cg.heads.values()])
    for hid, head in cg.heads.items():
        new_dim = llm_dims.get(head.keyword) or infer_dimension(head.keyword, head.dimension)
        new_policy = head.recall_policy
        # 维度默认策略更严格时（如 emotion → explicit_only），跟随维度。
        # 维度没变也要检查：手工把 emotion 链首设成 auto 的，迁移时收回来。
        default_policy = DIMENSION_DEFAULT_POLICY.get(new_dim)
        if default_policy == "explicit_only" and head.recall_policy == "auto":
            new_policy = default_policy
        if new_dim != head.dimension or new_policy != head.recall_policy:
            plan.append({
                "head_id": hid,
                "keyword": head.keyword,
                "from_dimension": head.dimension,
                "to_dimension": new_dim,
                "from_policy": head.recall_policy,
                "to_policy": new_policy,
                "tail_count": len(cg.head_to_tail.get(hid, set())),
            })
    return plan


def apply_migration(cg: ChainGraph, plan: list[dict]) -> int:
    """执行迁移计划，返回改动条数。"""
    changed = 0
    for item in plan:
        if cg.set_head_dimension(item["head_id"], item["to_dimension"],
                                 item["to_policy"]):
            changed += 1
    if changed:
        cg.save()
    return changed


def main() -> None:
    # Windows 控制台默认 GBK，输出中文前统一切到 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description="链首维度迁移")
    parser.add_argument("--apply", action="store_true", help="执行迁移并保存")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式的迁移计划")
    parser.add_argument("--data-dir", default=None, help="链图数据目录（默认 .cortexia/chain_graph）")
    parser.add_argument("--domains", action="store_true",
                        help="只做学科领域标注（knowledge 链首补 \"领域:xx\" 别名）")
    args = parser.parse_args()

    cg = ChainGraph(Path(args.data_dir) if args.data_dir else VAULT_DIR / ".cortexia" / "chain_graph")

    if args.domains:
        plan = plan_domains(cg)
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return
        print(f"  链首总数: {len(cg.heads)}")
        print(f"  需要标注领域: {len(plan)}")
        if not args.apply:
            for item in plan[:40]:
                print(f"  {item['keyword']:<20} → {item['domain']}  ({item['tail_count']} 链尾)")
            if len(plan) > 40:
                print(f"  … 其余 {len(plan) - 40} 条")
            print("")
            print("  预览模式，未写入。加 --apply 执行。")
            return
        changed = apply_domains(cg, plan)
        print("")
        print(f"  已标注 {changed} 个链首的学科领域")
        return

    plan = plan_migration(cg)

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return

    print(f"  链首总数: {len(cg.heads)}")
    print(f"  需要迁移: {len(plan)}")
    if plan:
        print("")
        for item in plan:
            print(f"  {item['keyword']:<20} "
                  f"{item['from_dimension']} → {item['to_dimension']}  "
                  f"({item['tail_count']} 链尾)"
                  + (f"  policy {item['from_policy']} → {item['to_policy']}"
                     if item["from_policy"] != item["to_policy"] else ""))

    if not args.apply:
        print("\n  预览模式，未写入。加 --apply 执行迁移。")
        return

    changed = apply_migration(cg, plan)
    print(f"\n  [OK] 已迁移 {changed} 个链首")

    # 迁移后按维度统计
    stats = cg.dimension_stats()
    print("\n  维度分布:")
    for dim, info in stats.items():
        if info["heads"] == 0:
            continue
        policy_note = f"，{info['explicit_only_heads']} 个 explicit_only" if info["explicit_only_heads"] else ""
        print(f"    {DIMENSIONS[dim]:<14} 链首 {info['heads']:3d}  链尾 {info['tails']:3d}{policy_note}")


if __name__ == "__main__":
    main()
