#!/usr/bin/env python3
"""cortexia_recall_eval — 链图召回评测

用固定用例跑确定性召回，输出 hit@1 / hit@3 / MRR，按 direct / context
分组。目的是让每次改召回都能回答"变好了还是变坏了"，而不是靠体感。

不调 LLM：分词走 rule_query_tokens / rule_content_tokens，query_text 留空，
所以结果可复现，也不需要网络。

用法:
    python cortexia_recall_eval.py
    python cortexia_recall_eval.py --top-k 8 --verbose
    python cortexia_recall_eval.py --json
    python cortexia_recall_eval.py --fail-under 0.8   # 低于阈值退出码 1
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(VAULT_DIR))

CASES_PATH = VAULT_DIR / "eval" / "recall_cases.json"
REPORT_PATH = VAULT_DIR / "eval" / "last_report.json"


def _load_cases(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    return list(cases or [])


def _match_rank(titles: list[str], expect: list[str]) -> int | None:
    """返回第一个命中的期望标题的排名（1 起），没命中返回 None。"""
    for i, title in enumerate(titles, 1):
        for piece in expect:
            if piece and piece in title:
                return i
    return None


def _run_case(cg, case: dict, top_k: int) -> dict:
    from cortexia_note_search import rule_query_tokens, rule_content_tokens

    query = case["query"]
    keywords = rule_query_tokens(query)
    content = rule_content_tokens(query)
    results = cg.recall(
        keywords, top_k=top_k, min_confidence=0.2,
        content_keywords=content, query_text="",
    )
    direct_titles = [r["tail"].title for r in results]
    scores = [round(float(r.get("score") or 0), 3) for r in results]
    try:
        cluster = cg.cluster_titles(query, exclude={
            r["tail_id"] for r in results})
    except Exception:  # noqa: BLE001
        cluster = []
    titles = direct_titles + [t for t in cluster if t not in direct_titles]
    expect = case.get("expect") or []
    rank = _match_rank(titles, expect)
    direct_rank = _match_rank(direct_titles, expect)
    cluster_rank = _match_rank(cluster, expect)
    return {
        "id": case.get("id") or query,
        "type": case.get("type") or "direct",
        "query": query,
        "expect": expect,
        "titles": direct_titles,
        "scores": scores,
        "cluster": cluster,
        "rank": rank,
        "direct_rank": direct_rank,
        "cluster_rank": cluster_rank,
        "hit@1": direct_rank == 1,
        "hit@3": bool(direct_rank and direct_rank <= 3),
        "hit@k": bool(direct_rank),
        "covered": bool(direct_rank or cluster_rank),
        "direct_hit": bool(direct_rank),
        "context_hit": bool(cluster_rank),
    }


def _summarize(rows: list[dict], top_k: int) -> dict:
    def group(name: str) -> list[dict]:
        return [r for r in rows if r["type"] == name]

    def stats(items: list[dict]) -> dict:
        n = len(items) or 1
        return {
            "cases": len(items),
            "hit@1": round(sum(1 for r in items if r["hit@1"]) / n, 3),
            "hit@3": round(sum(1 for r in items if r["hit@3"]) / n, 3),
            f"hit@{top_k}": round(sum(1 for r in items if r["hit@k"]) / n, 3),
            "covered": round(sum(1 for r in items if r["covered"]) / n, 3),
            "direct": round(sum(1 for r in items if r["direct_hit"]) / n, 3),
            "context": round(sum(1 for r in items if r["context_hit"]) / n, 3),
            "mrr": round(
                sum((1.0 / r["direct_rank"]) for r in items
                    if r["direct_rank"]) / n, 3),
        }

    direct = group("direct")
    context = group("context")
    return {
        "top_k": top_k,
        "all": stats(rows),
        "direct": stats(direct) if direct else {},
        "context": stats(context) if context else {},
    }


def _print_report(rows: list[dict], summary: dict, top_k: int,
                  verbose: bool) -> None:
    print("=" * 60)
    print("  链图召回评测")
    print("=" * 60)
    for r in rows:
        mark = "OK " if r["covered"] else "MISS"
        if r["direct_rank"]:
            rank = f"#{r['direct_rank']}"
        elif r["cluster_rank"]:
            rank = f"簇#{r['cluster_rank']}"
        else:
            rank = "-"
        print(f"[{mark}] {rank:>6}  {r['type']:<7} {r['query']}")
        if verbose or not r["covered"]:
            for title, score in zip(r["titles"], r["scores"]):
                print(f"         {score:>5}  {title}")
            if r.get("cluster"):
                print(f"         同簇 {len(r['cluster'])} 条: "
                      + " / ".join(r["cluster"][:8]))
            print(f"         expect: {' / '.join(r['expect'])}")
    print("-" * 60)
    for name in ("all", "direct", "context"):
        s = summary.get(name) or {}
        if not s:
            continue
        print(f"{name:<8} n={s['cases']:<3} "
              f"hit@1={s['hit@1']:.2f} hit@3={s['hit@3']:.2f} "
              f"hit@{top_k}={s[f'hit@{top_k}']:.2f} "
              f"covered={s['covered']:.2f} "
              f"(direct {s['direct']:.2f} / ctx {s['context']:.2f}) "
              f"mrr={s['mrr']:.2f}")
    print("=" * 60)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="链图召回评测")
    parser.add_argument("--cases", default=str(CASES_PATH))
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fail-under", type=float, default=None,
                        help="整体 hit@k 低于该值退出码 1")
    parser.add_argument("--no-save", action="store_true",
                        help="不写 eval/last_report.json")
    args = parser.parse_args(argv)

    cases_path = Path(args.cases)
    if not cases_path.exists():
        print(f"用例文件不存在: {cases_path}", file=sys.stderr)
        return 2

    from cortexia_chain import ChainGraph

    cg = ChainGraph()
    cases = _load_cases(cases_path)
    rows = [_run_case(cg, c, args.top_k) for c in cases]
    summary = _summarize(rows, args.top_k)

    if args.json:
        print(json.dumps({"summary": summary, "cases": rows},
                         ensure_ascii=False, indent=2))
    else:
        _print_report(rows, summary, args.top_k, args.verbose)

    if not args.no_save:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_PATH.write_text(
            json.dumps({"summary": summary, "cases": rows},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")

    if args.fail_under is not None:
        ok = summary["all"][f"hit@{args.top_k}"] >= args.fail_under
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
