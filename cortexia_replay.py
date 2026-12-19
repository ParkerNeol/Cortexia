#!/usr/bin/env python3
"""cortexia_replay — 沟通层回放集（M3）

抽 20 条真实问过的问题固定下来。改 prompt 或改规则前后各跑一遍，
自动比对档位判定和合规率，人工只看两件事：结论是否在前、有没有废话。

用法:
    python cortexia_replay.py              # 跑一遍，出报告
    python cortexia_replay.py --save base  # 结果存基线，供以后对比
    python cortexia_replay.py --diff base  # 和基线对比

回放集在 memory/replay.jsonl，每行 {"q": 问题, "level": 期望档位, "note": 备注}。
"""

import argparse
import json
import re
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

import cortexia_style as st

VAULT_DIR = CODE_DIR
REPLAY_FILE = VAULT_DIR / "memory" / "replay.jsonl"
BASELINE_DIR = VAULT_DIR / "memory" / "replay-baselines"


def load_replay() -> list[dict]:
    if not REPLAY_FILE.exists():
        return []
    out = []
    for line in REPLAY_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _call_llm(system: str, user: str, tier: str = "fast") -> str:
    """调 LLM。复用 cortexia-ai 的 failover。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("cortexia_ai_mod", str(CODE_DIR / "cortexia-ai.py"))
    if not spec or not spec.loader:
        return ""
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return ""
    cfg = mod.get_config()
    if not cfg:
        return ""
    return mod.call_llm_with_failover(cfg, tier, system, user).strip()


JUDGE_SYSTEM = """你是一个回答质量评审。给下面这条回答打分，只输出 JSON：

{"conclusion_first": true/false, "has_filler": true/false, "reason": "一句话理由"}

- conclusion_first：结论是否在前？回答开头就是结论或直接答案，而不是铺垫、复述问题、背景介绍。
- has_filler：有没有废话？包括复述用户的话、垫场（"这是个好问题"）、结尾总结（"总之"）、没问的建议。
- reason：一句话说明判断依据。"""


def _judge(answer: str, question: str) -> dict:
    """LLM 判语义：结论是否在前、有没有废话。失败返回空。"""
    raw = _call_llm(JUDGE_SYSTEM, f"用户问题：{question}\n\n回答：\n{answer}")
    if not raw:
        return {}
    try:
        data = json.loads(raw.strip())
        return {
            "conclusion_first": bool(data.get("conclusion_first")),
            "has_filler": bool(data.get("has_filler")),
            "reason": str(data.get("reason", "")),
        }
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
                return {
                    "conclusion_first": bool(data.get("conclusion_first")),
                    "has_filler": bool(data.get("has_filler")),
                    "reason": str(data.get("reason", "")),
                }
            except Exception:
                pass
    return {}


def run_one(item: dict, judge: bool = False) -> dict:
    """跑一条：判档位、生成回答、检查合规、跑 PostChecker 重写。"""
    q = item["q"]
    level = st.resolve_level(q)
    constraint = st.style_constraint(level)

    answer = _call_llm(
        "你是一个简洁直接的助手。",
        f"用户消息：{q}\n\n{constraint}",
    )
    problems = st.check_answer(answer, q, level, vault_dir=VAULT_DIR)

    # 跑 PostChecker：命中就重写一次，看重写后是否合规
    rewritten = answer
    final_problems = problems
    if problems:
        def _rewrite(orig, probs, lv):
            return _call_llm(st.REWRITE_SYSTEM, st._rewrite_prompt(orig, probs, lv, VAULT_DIR))
        rewritten = st.post_check(VAULT_DIR, answer, q, level, _rewrite)
        final_problems = st.check_answer(rewritten, q, level, vault_dir=VAULT_DIR)

    result = {
        "q": q,
        "expected_level": item.get("level", ""),
        "level": level,
        "level_ok": level == item.get("level", ""),
        "answer": answer,
        "chars": len(answer),
        "problems": problems,
        "rewritten": rewritten != answer,
        "final_chars": len(rewritten),
        "final_problems": final_problems,
        "compliant": not problems,
        "compliant_after": not final_problems,
    }
    # LLM 判语义（可选，多花一次调用）
    if judge:
        result["judge"] = _judge(rewritten, q)
    return result


def summarize(results: list[dict]) -> dict:
    total = len(results)
    level_ok = sum(1 for r in results if r["level_ok"])
    compliant = sum(1 for r in results if r["compliant"])
    after = sum(1 for r in results if r.get("compliant_after", r["compliant"]))
    rewritten = sum(1 for r in results if r.get("rewritten"))
    judged = [r["judge"] for r in results if r.get("judge")]
    conclusion_ok = sum(1 for j in judged if j.get("conclusion_first"))
    filler_free = sum(1 for j in judged if not j.get("has_filler"))
    return {
        "total": total,
        "level_ok": level_ok,
        "level_rate": round(level_ok / total, 3) if total else 0,
        "compliant": compliant,
        "compliant_rate": round(compliant / total, 3) if total else 0,
        "compliant_after": after,
        "after_rate": round(after / total, 3) if total else 0,
        "rewritten": rewritten,
        "judged": len(judged),
        "conclusion_first_rate": round(conclusion_ok / len(judged), 3) if judged else None,
        "filler_free_rate": round(filler_free / len(judged), 3) if judged else None,
    }


def print_report(results: list[dict], summary: dict) -> None:
    for r in results:
        mark = "OK" if r["compliant"] else "XX"
        lv = "OK" if r["level_ok"] else f"XX({r['expected_level']}->{r['level']})"
        probs = ",".join(r["problems"]) if r["problems"] else "-"
        after = ""
        if r.get("rewritten"):
            after = f" → 重写后{'合规' if r.get('compliant_after') else '仍不合规'}"
        judge = ""
        if r.get("judge"):
            j = r["judge"]
            judge = f" [结论{'在前' if j.get('conclusion_first') else '在后'}/{'有废话' if j.get('has_filler') else '无废话'}]"
        print(f"  [{mark}] 档位{lv:8} {r['chars']:4}字 {r['q'][:28]:30} {probs}{after}{judge}")
    print()
    print(f"  档位判定:   {summary['level_ok']}/{summary['total']} ({summary['level_rate']:.0%})")
    print(f"  首轮合规:   {summary['compliant']}/{summary['total']} ({summary['compliant_rate']:.0%})")
    print(f"  重写后合规: {summary['compliant_after']}/{summary['total']} ({summary['after_rate']:.0%})"
          f"  （重写 {summary['rewritten']} 条）")
    if summary.get("judged"):
        print(f"  LLM 判语义: 结论在前 {summary['conclusion_first_rate']:.0%}"
              f" / 无废话 {summary['filler_free_rate']:.0%}  （{summary['judged']} 条）")


def save_baseline(name: str, results: list[dict], summary: dict) -> Path:
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    out = BASELINE_DIR / f"{name}.json"
    out.write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return out


def diff_baseline(name: str, results: list[dict], summary: dict) -> None:
    path = BASELINE_DIR / f"{name}.json"
    if not path.exists():
        print(f"  基线 {name} 不存在")
        return
    base = json.loads(path.read_text(encoding="utf-8"))
    bs = base["summary"]
    print(f"  基线 {name}: 档位 {bs['level_rate']:.0%} / 首轮合规 {bs['compliant_rate']:.0%}")
    print(f"  本次:      档位 {summary['level_rate']:.0%} / 首轮合规 {summary['compliant_rate']:.0%}")
    delta_lv = summary["level_rate"] - bs["level_rate"]
    delta_cp = summary["compliant_rate"] - bs["compliant_rate"]
    print(f"  变化:      档位 {delta_lv:+.0%} / 首轮合规 {delta_cp:+.0%}")

    # 逐条对比档位变化
    base_by_q = {r["q"]: r for r in base["results"]}
    for r in results:
        b = base_by_q.get(r["q"])
        if b and b["level"] != r["level"]:
            print(f"  档位变化: {r['q'][:30]} {b['level']}->{r['level']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="沟通层回放集")
    parser.add_argument("--save", default=None, help="结果存为基线")
    parser.add_argument("--diff", default=None, help="和指定基线对比")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    parser.add_argument("--judge", action="store_true", help="LLM 判语义（结论是否在前、有没有废话）")
    args = parser.parse_args()

    items = load_replay()
    if not items:
        print(f"  回放集为空: {REPLAY_FILE}")
        return
    if args.limit:
        items = items[:args.limit]

    print(f"  回放 {len(items)} 条...\n")
    results = []
    for i, item in enumerate(items, 1):
        print(f"  ({i}/{len(items)}) {item['q'][:40]}", flush=True)
        results.append(run_one(item, judge=args.judge))

    print()
    summary = summarize(results)
    print_report(results, summary)

    if args.save:
        out = save_baseline(args.save, results, summary)
        print(f"\n  基线已存: {out}")
    if args.diff:
        print()
        diff_baseline(args.diff, results, summary)


if __name__ == "__main__":
    main()
