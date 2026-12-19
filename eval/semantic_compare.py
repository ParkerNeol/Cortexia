#!/usr/bin/env python3
"""semantic_compare —— 语义召回「全量目录」vs「向量预筛」的对照评测。

同一批用例、同一个 LLM 选择器，只切换候选集来源：
    full  = 现在线上做法，把全部链尾目录发给 LLM
    embed = 先用向量检索取 top-K，再交给同一个 LLM 挑

指标是最终 select_tails 返回结果里是否包含期望链尾（hit@1 / hit@3）。

用法：
    python eval/semantic_compare.py [--k 24] [--limit 12]
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES_PATH = ROOT / "eval" / "recall_cases.json"


def _call_llm(system: str, user: str) -> str:
    import cortexia_llm_ops as llm_ops

    return llm_ops.call_operation("memory.semantic_recall", system, user)


def _load():
    from cortexia_chain import ChainGraph

    tails = list(ChainGraph().tails.values())
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    return tails, cases


def run(mode: str, tails: list, cases: list, top_k: int) -> dict:
    import cortexia_semantic_recall as SR

    import cortexia_embeddings as emb

    original = emb.retrieve_tails
    if mode == "full":
        emb.retrieve_tails = lambda *a, **kw: None  # type: ignore[assignment]
    else:
        emb.retrieve_tails = lambda msg, ts, top_k=None: original(msg, ts, top_k or top_k)  # type: ignore[assignment]
    hits = [0, 0]
    total = 0
    seconds = []
    rows = []
    try:
        for case in cases:
            query = case.get("query", "")
            expect = [frag for frag in case.get("expect", []) if frag]
            started = time.time()
            picked = SR.select_tails(query, tails, _call_llm)
            seconds.append(time.time() - started)
            titles = [t.title for t in picked]
            hit = any(any(frag in title for frag in expect) for title in titles)
            hit3 = any(any(frag in title for frag in expect) for title in titles[:3])
            total += 1
            hits[0] += 1 if hit else 0
            hits[1] += 1 if hit3 else 0
            rows.append({"id": case.get("id"), "hit": hit, "picked": titles[:3]})
    finally:
        emb.retrieve_tails = original  # type: ignore[assignment]
    return {"mode": mode, "n": total,
            "hit@1": round(hits[0] / (total or 1), 2),
            "hit@3": round(hits[1] / (total or 1), 2),
            "avg_seconds": round(sum(seconds) / len(seconds), 2) if seconds else 0,
            "rows": rows}


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=24, help="向量预筛候选数")
    parser.add_argument("--limit", type=int, default=12)
    args = parser.parse_args()

    tails, cases = _load()
    cases = cases[: args.limit]
    print(f"链尾 {len(tails)} 条，用例 {len(cases)} 条\n")
    reports = []
    for mode in ("full", "embed"):
        report = run(mode, tails, cases, args.k)
        reports.append(report)
        print(f"{mode:<6} n={report['n']:<2} hit@1={report['hit@1']} "
              f"hit@3={report['hit@3']} 单轮 {report['avg_seconds']}s")
        for row in report["rows"]:
            if not row["hit"]:
                print(f"   未命中 {row['id']}: {row['picked']}")
        print()
    (ROOT / "eval" / "last_semantic_report.json").write_text(
        json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    print("已写入 eval/last_semantic_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
