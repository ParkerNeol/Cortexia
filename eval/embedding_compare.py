#!/usr/bin/env python3
"""embedding_compare —— 用 eval/recall_cases.json 比较不同 embedding 提供方。

口径和 cortexia_recall_eval 一致：链尾标题 + 摘要作为文档，用例里的
expect 片段匹配链尾标题得到正例。指标 hit@1 / hit@3 / hit@5，
按 direct（词面可命中）和 context（需要语境补全）分开算。

用法：
    python eval/embedding_compare.py xunfei bge-m3 qwen3-embedding:0.6b
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES_PATH = ROOT / "eval" / "recall_cases.json"
XUNFEI_URL = "https://maas-api.cn-huabei-1.xf-yun.com/v1/embeddings"


def _config_key() -> str:
    cfg = json.loads((ROOT / ".cortexia" / "config.json").read_text(encoding="utf-8"))
    for backend in cfg.get("llm_backends", []):
        if backend.get("name") == "xunfei":
            return str(backend.get("api_key") or "")
    return ""


def _post(url: str, payload: dict, headers: dict, timeout: float = 120) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers,
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def embed_xunfei(texts: list[str]) -> tuple[list[list[float]], float]:
    key = _config_key()
    started = time.time()
    out: list[list[float]] = []
    for i in range(0, len(texts), 32):
        chunk = texts[i:i + 32]
        data = _post(XUNFEI_URL, {"model": "xop3qwen8bembedding", "input": chunk},
                     {"Authorization": f"Bearer {key}",
                      "Content-Type": "application/json"})
        rows = sorted(data.get("data", []), key=lambda r: r.get("index", 0))
        out.extend([row["embedding"] for row in rows])
    return out, time.time() - started


def embed_ollama(model: str):
    def _run(texts: list[str]) -> tuple[list[list[float]], float]:
        started = time.time()
        out: list[list[float]] = []
        for i in range(0, len(texts), 32):
            data = _post("http://127.0.0.1:11434/api/embed",
                         {"model": model, "input": texts[i:i + 32]},
                         {"Content-Type": "application/json"})
            out.extend(data.get("embeddings") or [])
        return out, time.time() - started

    return _run


def _normalize(vec: list[float]) -> list[float]:
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def load_data():
    from cortexia_chain import ChainGraph

    graph = ChainGraph()
    tails = list(graph.tails.values())
    docs = []
    for tail in tails:
        summary = (tail.summary or "").strip().replace("\n", " ")
        docs.append((tail.id, tail.title, f"{tail.title}。{summary}"[:400]))
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    return docs, cases


def evaluate(name: str, embed, docs, cases) -> dict:
    doc_texts = [text for _, _, text in docs]
    doc_vecs, doc_seconds = embed(doc_texts)
    doc_vecs = [_normalize(v) for v in doc_vecs]

    hits = {"direct": [0, 0, 0], "context": [0, 0, 0]}
    totals = {"direct": 0, "context": 0}
    query_seconds: list[float] = []
    misses: list[tuple[str, list[str]]] = []
    for case in cases:
        query = case.get("query", "")
        expected = [frag for frag in case.get("expect", []) if frag]
        gold = {tid for tid, title, _ in docs
                if any(frag in title for frag in expected)}
        if not gold:
            continue
        kind = case.get("type", "direct")
        if kind not in totals:
            kind = "direct"
        totals[kind] += 1
        vecs, seconds = embed([query])
        query_seconds.append(seconds / max(len(vecs), 1))
        ranked = sorted(range(len(doc_vecs)),
                        key=lambda i: -_cosine(_normalize(vecs[0]), doc_vecs[i]))
        top_ids = [docs[i][0] for i in ranked[:5]]
        for rank, limit in enumerate((1, 3, 5)):
            if any(tid in gold for tid in top_ids[:limit]):
                hits[kind][rank] += 1
        if not any(tid in gold for tid in top_ids[:3]):
            misses.append((case.get("id", query), [docs[i][1] for i in ranked[:3]]))

    report = {"name": name, "doc_seconds": round(doc_seconds, 2),
              "query_ms": round(statistics.median(query_seconds) * 1000),
              "direct": {}, "context": {}, "misses": misses}
    for kind in ("direct", "context"):
        total = totals[kind] or 1
        report[kind] = {
            "n": totals[kind],
            "hit@1": round(hits[kind][0] / total, 2),
            "hit@3": round(hits[kind][1] / total, 2),
            "hit@5": round(hits[kind][2] / total, 2),
        }
    return report


def main() -> int:
    providers = sys.argv[1:] or ["xunfei", "bge-m3", "qwen3-embedding:0.6b"]
    docs, cases = load_data()
    print(f"链尾 {len(docs)} 条，用例 {len(cases)} 条\n")
    reports = []
    for name in providers:
        embed = embed_xunfei if name == "xunfei" else embed_ollama(name)
        try:
            report = evaluate(name, embed, docs, cases)
        except Exception as exc:  # noqa: BLE001 - 某个提供方挂了不影响其他
            print(f"{name}: 失败 {type(exc).__name__}: {exc}")
            continue
        reports.append(report)
        print(f"{name}")
        print(f"  建库 {report['doc_seconds']}s / 查询 {report['query_ms']}ms")
        for kind in ("direct", "context"):
            row = report[kind]
            print(f"  {kind:<8} n={row['n']:<2} hit@1={row['hit@1']} "
                  f"hit@3={row['hit@3']} hit@5={row['hit@5']}")
        for case_id, top in report["misses"][:3]:
            print(f"  未命中 {case_id}: {top}")
        print()

    if len(reports) > 1:
        (ROOT / "eval" / "last_embedding_report.json").write_text(
            json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
        print("已写入 eval/last_embedding_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
