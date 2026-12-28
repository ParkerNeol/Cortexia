#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
接口验真仪 2.1 (API Polygraph) —— 给一个 OpenAI 兼容端点做“验明正身”

相比 2.0 消除的局限：
  · 单条回显 → 5 条回显题库（mixed/english/code/science/url），用“切分边界 Jaccard”比相似度
  · 库外陌生模型不再被硬认：严格门槛（总分≥0.95 且 切分题库逐条一致）才判 identified，
    否则 uncertain / unknown（留一法验证见 eval_loo.py）
  · 上游不吐 logprobs：自动降级为「方言 + 风格」只给低置信候选（degraded），不再假装能认
  · 库外模型补库：--enroll NAME 把本次探测结果一键写进 library.json

用法：
  python verify.py --base-url http://127.0.0.1:8899/v1 --model claude-opus-4.8
  python verify.py --base-url ... --model ... --enroll my-new-model
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

from . import sentinel as S


# ---------------- 相似度 ----------------

def seq_boundary_sim(tokens_a: list, tokens_b: list) -> float:
    """两条回显的切分相似度：token 序列相同=1；否则比“切分边界”的 Jaccard（回显文本不同再打折）。"""
    if tokens_a == tokens_b:
        return 1.0
    ja, jb = "".join(tokens_a), "".join(tokens_b)

    def bounds(toks):
        b, acc = set(), 0
        for t in toks[:-1]:
            acc += len(t)
            b.add(acc)
        return b

    A, B = bounds(tokens_a), bounds(tokens_b)
    if not A and not B:
        base = 1.0 if ja == jb else 0.0
    else:
        base = len(A & B) / max(len(A | B), 1)
    if ja != jb:  # 回显被改写（缺字/多字/换字）→ 额外打折
        base *= 0.7
    return base


def tok_sim(a: dict, b: dict) -> float:
    ba, bb = a.get("tokenizer_battery"), b.get("tokenizer_battery")
    if ba and bb and ba.get("probes") and bb.get("probes"):
        sims = []
        for name, pa in ba["probes"].items():
            pb = bb["probes"].get(name) or {}
            if pa.get("ok") and pb.get("ok"):
                sims.append(seq_boundary_sim(pa["tokens"], pb["tokens"]))
        if sims:
            return sum(sims) / len(sims)
        return 0.0
    # 兼容旧库：单条回显
    if not a.get("ok") or not b.get("ok"):
        return 0.0
    ta, tb = a.get("tokens") or [], b.get("tokens") or []
    if ta == tb:
        return 1.0
    return difflib.SequenceMatcher(None, ta, tb, autojunk=False).ratio()


def tok_exact(a: dict, b: dict) -> bool:
    """切分是否逐条完全一致（回显题库全对才 True）。"""
    ba, bb = a.get("tokenizer_battery"), b.get("tokenizer_battery")
    if ba and bb and ba.get("probes") and bb.get("probes"):
        n = 0
        for name, pa in ba["probes"].items():
            pb = bb["probes"].get(name) or {}
            if pa.get("ok") and pb.get("ok") and pa["tokens"] == pb["tokens"]:
                n += 1
        return n == len(ba["probes"]) and n > 0
    if a.get("ok") and b.get("ok") and a.get("tokens") == b.get("tokens"):
        return True
    return False


def dia_sim(a: dict, b: dict) -> dict:
    pa, pb = a.get("picks") or [], b.get("picks") or []
    n = max(len(pa), len(pb)) or 1
    same = sum(1 for x, y in zip(pa, pb) if x == y)
    pick_agree = same / n
    hits_close = 1.0 - abs(a.get("hits", 0) - b.get("hits", 0)) / n
    return {"pick_agreement": round(pick_agree, 3), "hits_close": round(hits_close, 3),
            "score": round(0.6 * pick_agree + 0.4 * hits_close, 3)}


def weights_for(tokenizer_ok: bool) -> dict:
    """正常：0.50/0.30/0.20；上游不吐 logprobs：降级 0/0.60/0.40。"""
    if tokenizer_ok:
        return {"tokenizer": 0.50, "dialect": 0.30, "style": 0.20}
    return {"tokenizer": 0.0, "dialect": 0.60, "style": 0.40}


def tok_trusted(cur: dict) -> bool:
    """切分指纹是否可采信：要 logprobs 拿到了，且 token 串能拼回正文（3.0 抗伪造校验）。"""
    return bool(cur["tokenizer"].get("ok")) and not cur.get("logprobs_suspicious")


def compare(cur: dict, lib: dict) -> list[dict]:
    tok_ok = tok_trusted(cur)
    w = weights_for(tok_ok)
    cur_fp = {"tokenizer": cur["tokenizer"], "tokenizer_battery": cur.get("tokenizer_battery")}
    rows = []
    for name, m in lib["models"].items():
        ts = tok_sim(cur_fp, m) if tok_ok else 0.0
        anc = anchor_match(cur_fp, m) if tok_ok else {"strict": False, "tolerant": False, "anchor": False,
                                                      "count_eq": 0, "seq_min": 0.0, "seq_avg": 0.0}
        ex = anc["strict"]
        ds = dia_sim(cur["dialect"], m["dialect"])
        ss = S.style_similarity(cur["style"].get("features"), m["style"].get("features"))
        total = w["tokenizer"] * ts + w["dialect"] * ds["score"] + w["style"] * ss
        rows.append({"model": name, "total": round(total, 3), "tokenizer_sim": round(ts, 3),
                     "tokenizer_exact": ex, "anchor": anc["anchor"], "anchor_strict": anc["strict"],
                     "anchor_tolerant": anc["tolerant"], "anchor_count_eq": anc["count_eq"],
                     "anchor_seq_min": anc["seq_min"], "dialect_sim": ds, "style_sim": round(ss, 3),
                     "lib_tokenizer_count": m["tokenizer"].get("count"),
                     "lib_dialect_hits": m["dialect"].get("hits"),
                     "lib_style": m["style"].get("features")})
    rows.sort(key=lambda r: r["total"], reverse=True)
    return rows


def _trim_ws(toks: list) -> list:
    t = list(toks or [])
    while t and str(t[-1]).strip() == "":
        t.pop()
    return t


def anchor_match(cur_fp: dict, lib_model: dict) -> dict:
    """3.0 容错硬锚：回显被系统提示词改写一两个字 / 多吐几个尾随空白时，仍能认出同一个模型。
       · strict（逐条一致）：5 条回显的 token 序列（去尾随空白）逐 token 相同；
       · tolerant（容错硬锚）：5 条回显的 token 数逐条相同，且每条切分序列相似度 ≥ 0.90。
       留一法离线复核：6 个模型两两之间没有任何一对满足 tolerant（最近的 gemma2↔gemma3 也只有 4/5 条数一致）。"""
    ba = (cur_fp.get("tokenizer_battery") or {}).get("probes") or {}
    bb = ((lib_model.get("tokenizer_battery") or {}).get("probes")) or {}
    if not ba or not bb:
        return {"strict": False, "tolerant": False, "anchor": False, "count_eq": 0, "seq_min": 0.0, "seq_avg": 0.0}
    cnt_eq = 0
    ratios = []
    strict = True
    for name, pa in ba.items():
        pb = bb.get(name) or {}
        if not pa.get("ok") or not pb.get("ok"):
            return {"strict": False, "tolerant": False, "anchor": False, "count_eq": 0, "seq_min": 0.0, "seq_avg": 0.0}
        x, y = _trim_ws(pa.get("tokens")), _trim_ws(pb.get("tokens"))
        if len(x) == len(y):
            cnt_eq += 1
        if x != y:
            strict = False
        ratios.append(difflib.SequenceMatcher(None, x, y, autojunk=False).ratio())
    seq_min = round(min(ratios), 3) if ratios else 0.0
    seq_avg = round(sum(ratios) / len(ratios), 3) if ratios else 0.0
    tolerant = cnt_eq == len(ba) and seq_min >= 0.90
    return {"strict": bool(strict and len(ba) > 0), "tolerant": bool(tolerant), "anchor": bool(strict or tolerant),
            "count_eq": cnt_eq, "seq_min": seq_min, "seq_avg": seq_avg}


def fingerprint_digest(cur: dict) -> str:
    """把这次验真拿到的指纹压成 sha256 摘要，可写进报告/合同留档，日后重验可逐位比对。"""
    bat = (cur.get("tokenizer_battery") or {}).get("probes") or {}
    payload = {"tokenizer_battery": {k: v.get("tokens") for k, v in bat.items()},
               "dialect_picks": (cur.get("dialect") or {}).get("picks"),
               "style": (cur.get("style") or {}).get("features")}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def judge(cur: dict, rows: list[dict]) -> dict:
    """结论判定（3.0 无对手版）：
       · 硬锚优先：5 条回显题库切分逐条一致 → 直接定身份，不再被方言/风格（可被系统提示词伪装）拖累；
       · 伪造告警：logprobs 拼不回正文 → 拒绝采信，降级 degraded，绝不判 identified；
       · 没有硬锚：≥0.80 只给 uncertain，否则 unknown（留一法 6/6 拒识的由来）。"""
    top = rows[0]
    tok_ok = bool(cur["tokenizer"].get("ok"))
    if tok_ok and cur.get("logprobs_suspicious"):
        return {"verdict": "degraded", "matched": None,
                "reason": "logprobs 自洽性校验失败：token 串拼不回正文（疑似伪造/篡改），拒绝采信切分指纹；已降级为 方言+风格，不判定身份"}
    if not tok_ok:
        return {"verdict": "degraded", "matched": None,
                "reason": "上游未返回 logprobs：切分指纹不可用，已降级为 方言+风格，只给低置信候选，不判定身份"}
    anchors = [r for r in rows if r.get("anchor")]
    if len(anchors) == 1:
        r = anchors[0]
        if r.get("anchor_strict"):
            how = "5 条回显题库切分逐条一致（严格硬锚）"
        else:
            how = (f"容错硬锚：5 条回显 token 数逐条一致 + 切分序列最低相似 {r.get('anchor_seq_min'):.3f} ≥ 0.90"
                   f"（回显被系统提示词/空白扰动，仍认出同一模型）")
        return {"verdict": "identified", "matched": r["model"],
                "reason": f"硬锚命中：{how} → {r['model']}（总分 {r['total']:.3f}；方言/风格仅作旁证，不参与定身份）"}
    if len(anchors) > 1:
        return {"verdict": "uncertain", "matched": None,
                "reason": f"{len(anchors)} 个模型同时命中硬锚（同 tokenizer 家族），硬锚无法唯一确定，拒绝硬认"}
    if top["total"] >= 0.80:
        return {"verdict": "uncertain", "matched": None,
                "reason": f"最高候选 {top['model']} 总分 {top['total']:.3f}，但没有模型命中硬锚（切分题库逐条一致 / 容错硬锚均未中）；可能是库外同家族模型或伪装，拒绝硬认"}
    return {"verdict": "unknown", "matched": None,
            "reason": f"指纹库里没有足够接近的模型（最高 {top['model']} {top['total']:.3f} < 0.80，且硬锚未命中）"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--model", required=True, help="端点对外宣称的模型名（别名）")
    ap.add_argument("--library", default=str(ROOT / "library.json"))
    ap.add_argument("--out", default=str(ROOT / "verify_result.json"))
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--enroll", default="", help="把本次探测到的指纹以这个名字写进指纹库（补库）")
    args = ap.parse_args()

    lib = json.loads(Path(args.library).read_text(encoding="utf-8"))
    cfg = {"upstream": args.base_url.rstrip("/"), "api_key": args.api_key, "model": args.model, "timeout": args.timeout}
    t0 = time.time()
    cur = {"ts": datetime.now().isoformat(timespec="seconds"), "alias": args.model, "base_url": args.base_url}
    if cur_battery := S.probe_tokenizer_battery(cfg):
        cur["tokenizer_battery"] = cur_battery
        mixed = cur_battery["probes"].get("mixed") or {}
        cur["tokenizer"] = mixed
        integ = cur_battery.get("integrity") or {}
        cur["logprobs_integrity"] = integ
        cur["logprobs_suspicious"] = bool(integ.get("suspicious"))
    cur["dialect"] = S.probe_dialect(cfg)
    cur["style"] = S.probe_style(cfg)
    cur["elapsed_s"] = round(time.time() - t0, 1)
    digest = fingerprint_digest(cur)

    rows = compare(cur, lib)
    j = judge(cur, rows)
    top = rows[0]
    result = {"ts": cur["ts"], "engine_version": "3.0", "alias": args.model, "base_url": args.base_url,
              "claimed_in_library": args.model in lib["models"],
              "verdict": j["verdict"], "matched": j["matched"], "reason": j["reason"],
              "logprobs_integrity": cur.get("logprobs_integrity"),
              "logprobs_suspicious": bool(cur.get("logprobs_suspicious")),
              "fingerprint_sha256": digest,
              "best_match": top, "ranking": rows,
              "current": {"tokenizer": cur["tokenizer"], "tokenizer_battery": cur.get("tokenizer_battery"),
                          "dialect": cur["dialect"], "style": cur["style"]},
              "elapsed_s": cur["elapsed_s"]}

    tk = cur["tokenizer"]
    bat = cur.get("tokenizer_battery") or {}
    print(f"\n=== 接口验真仪 3.0（无对手版）===")
    print(f"端点   : {args.base_url}")
    print(f"宣称   : {args.model}  （本地指纹库共 {len(lib['models'])} 个模型，{'含' if result['claimed_in_library'] else '不含'}此名）")
    if tk.get("ok"):
        ex_summary = " ".join(f"{k}={'✓' if p.get('exact') else '✗'}" for k, p in bat.get("probes", {}).items())
        print(f"切分   : 题库 5 条 [mixed] {tk['count']} tokens · 回显保真 {ex_summary}")
        integ = cur.get("logprobs_integrity") or {}
        if integ:
            flag = "⚠ 拼不回正文，疑似伪造 → 拒绝采信切分指纹！" if integ.get("suspicious") else "✓ token 串可拼回正文"
            print(f"自洽   : logprobs 自洽校验 {integ.get('recon_ok')}/{integ.get('checked')} —— {flag}")
        print(f"         mixed tokens: {tk['tokens']}")
    else:
        print(f"切分   : 不可用（{tk.get('reason')}）→ 降级为 方言+风格")
    dia = cur["dialect"]
    print(f"方言   : {dia['hits']}/{dia['total']}  pick身份={dia['picks']}  屏幕编号={dia.get('raw_picks')}  ({'编号已加盐打乱' if dia.get('shuffled') else '未打乱'})")
    print(f"风格   : {cur['style'].get('features')}")
    w = weights_for(tok_trusted(cur))
    print(f"— 与指纹库比对（总分 = {w['tokenizer']:.2f}×切分 + {w['dialect']:.2f}×方言 + {w['style']:.2f}×风格）—")
    for r in rows:
        anc_tag = ' (逐条一致)' if (r.get("anchor_strict") or r.get("tokenizer_exact")) else (' (容错硬锚)' if r.get("anchor") else '')
        print(f"  {r['total']:.3f}  {r['model']}  切分 {r['tokenizer_sim']:.2f}{anc_tag} · 方言 {r['dialect_sim']['score']:.2f} · 风格 {r['style_sim']:.2f}")
    print(f"判定   : {j['verdict'].upper()} — {j['reason']}")
    if j["matched"]:
        print(f"结论   : 实际后端是 【{j['matched']}】 (匹配度 {top['total']:.3f})")
    print(f"留档   : 指纹摘要 sha256:{digest[:16]}…（可写进报告/合同，日后重验逐位比对）")

    if args.enroll and cur.get("logprobs_suspicious"):
        print("入库   : 已拒绝 —— 本次 logprobs 自洽性校验未过（疑似伪造），不把不可信指纹写进指纹库")
    elif args.enroll:
        lib["models"][args.enroll] = {"tokenizer": cur["tokenizer"], "tokenizer_battery": cur.get("tokenizer_battery"),
                                      "dialect": cur["dialect"], "style": cur["style"],
                                      "elapsed_s": cur["elapsed_s"],
                                      "enrolled_from": f"{args.base_url} (别名 {args.model}) @ {cur['ts']}"}
        Path(args.library).write_text(json.dumps(lib, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"入库   : 已把本次指纹登记为 【{args.enroll}】，指纹库现有 {len(lib['models'])} 个模型")

    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written {args.out}  ({cur['elapsed_s']}s)\n")


if __name__ == "__main__":
    main()