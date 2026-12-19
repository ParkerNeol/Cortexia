#!/usr/bin/env python3
"""cortexia_chain_hubs — 链图记忆簇（hub）维护

分面不再写关键词表，全部交给 LLM（cortexia_hubs.classify_items）。
簇清单存在 .cortexia/hubs.json，随记忆增长；同义簇由 LLM 合并。

用法:
    python cortexia_chain_hubs.py report           # 看各簇规模与未分类链尾
    python cortexia_chain_hubs.py build            # 预览分面（会调 LLM，不写链图）
    python cortexia_chain_hubs.py build --apply    # 写盘
    python cortexia_chain_hubs.py normalize --apply  # 只合并同义簇
    python cortexia_chain_hubs.py reset --apply     # 清空簇清单、缓存和链图 hub
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(VAULT_DIR))

BATCH_SIZE = 25


def _tail_text(cg, tid: str) -> str:
    """分面只吃标题和链首。摘要常含跨话题细节，会误导分类。"""
    tail = cg.tails[tid]
    heads = [cg.heads[h].keyword for h in cg.tail_heads.get(tid, ())
             if h in cg.heads and cg.heads[h].kind != "hub"]
    return " ".join([tail.title or "", " ".join(heads)])


def _session_tails(cg) -> list[str]:
    return [tid for tid, t in cg.tails.items() if not t.is_note]


def _hub_head_id(cg, name: str) -> str | None:
    kw = f"簇:{name}"
    return next((hid for hid, h in cg.heads.items()
                 if h.keyword == kw and h.kind == "hub"), None)


def _hub_size(cg, name: str) -> int:
    hid = _hub_head_id(cg, name)
    if not hid:
        return 0
    return len([t for t in cg.head_to_tail.get(hid, ()) if t in cg.tails])


def cmd_report(cg) -> int:
    from cortexia_hubs import hub_names, load_store

    names = hub_names(load_store())
    print("记忆簇：")
    if not names:
        print("  还没有聚类，先跑 build --apply")
    for name in names:
        print(f"  簇:{name:<8} {_hub_size(cg, name):>3} 条")
    unclassified = []
    for tid in _session_tails(cg):
        if not any(cg.is_hub(h) for h in cg.tail_heads.get(tid, ())):
            unclassified.append(cg.tails[tid].title)
    print(f"\n未分类会话链尾：{len(unclassified)}")
    for title in sorted(unclassified):
        print(f"  - {title}")
    return 0


def _classify_all(cg, tids: list[str],
                  persist: bool) -> tuple[dict[str, list[str]], dict]:
    from cortexia_hubs import classify_items, load_store

    store = load_store()
    mapping: dict[str, list[str]] = {}
    for start in range(0, len(tids), BATCH_SIZE):
        batch = tids[start:start + BATCH_SIZE]
        items = [{"id": tid, "text": _tail_text(cg, tid)} for tid in batch]
        got = classify_items(items, store, persist=persist)
        mapping.update(got)
        print(f"  分面 {min(start + BATCH_SIZE, len(tids))}/{len(tids)}"
              f"（本批命中 {len(got)}，累计 {len(mapping)}）")
    return mapping, store


def cmd_build(cg, apply: bool, normalize: bool = False) -> int:
    from cortexia_hubs import normalize_store

    tids = _session_tails(cg)
    print(f"会话链尾 {len(tids)} 条，交给 LLM 分面…")
    mapping, store = _classify_all(cg, tids, persist=apply)
    if not mapping:
        print("LLM 没有返回可用分面，未修改。检查 LLM 配置（CORTEXIA_LLM_OPS）或后端。")
        return 1

    # 合并同义簇默认关闭：过度合并会把心理并进健康。需要时手动 --normalize。
    remap = normalize_store(store, persist=apply) if normalize else {}
    if remap:
        print(f"合并同义簇 {len(remap)} 项："
              f"{', '.join(f'{k}->{v}' for k, v in remap.items())}")
        for old, new in remap.items():
            cg.rename_hub(f"簇:{old}", f"簇:{new}")

    def _canon(name: str) -> str:
        return remap.get(name, name)

    # 重建前清掉旧 hub；上面已保证 mapping 非空
    if apply:
        cg.clear_hubs()

    unclassified: list[str] = []
    for tid in tids:
        names = [_canon(n) for n in mapping.get(tid, [])]
        cg.set_tail_hubs(tid, [f"簇:{n}" for n in names])
        if not names:
            unclassified.append(cg.tails[tid].title)

    sizes: dict[str, int] = {}
    for names in mapping.values():
        for name in {_canon(n) for n in names}:
            sizes[name] = sizes.get(name, 0) + 1
    print(f"\n分到簇 {len(mapping)} 条，未分类 {len(unclassified)} 条")
    for name, n in sorted(sizes.items(), key=lambda x: -x[1]):
        print(f"  簇:{name:<8} {n:>3} 条")
    if unclassified:
        print("未分类（会留空，不硬塞）：")
        for title in sorted(unclassified):
            print(f"  - {title}")

    if apply:
        cg.save()
        print("\n已写盘。")
    else:
        print("\n预览模式，未写盘。加 --apply 生效。")
    return 0


def cmd_normalize(cg, apply: bool) -> int:
    from cortexia_hubs import normalize_store

    remap = normalize_store()
    if not remap:
        print("没有需要合并的同义簇。")
        return 0
    print("合并：" + ", ".join(f"{k}->{v}" for k, v in remap.items()))
    if apply:
        for old, new in remap.items():
            cg.rename_hub(f"簇:{old}", f"簇:{new}")
        cg.save()
        print("已写盘。")
    else:
        print("预览模式，未写盘。加 --apply 生效。")
    return 0


def cmd_reset(cg, apply: bool) -> int:
    from cortexia_hubs import reset_store

    if not apply:
        print("预览模式：会清空 .cortexia/hubs.json、缓存和链图 hub。加 --apply 生效。")
        return 0
    n = cg.clear_hubs()
    reset_store()
    cg.save()
    print(f"已清空 {n} 个 hub、簇清单与缓存。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="链图记忆簇维护")
    sub = parser.add_subparsers(dest="cmd")
    for name in ("report", "build", "normalize", "reset"):
        p = sub.add_parser(name)
        if name != "report":
            p.add_argument("--apply", action="store_true", help="写盘")
        if name == "build":
            p.add_argument("--normalize", action="store_true",
                           help="分类后让 LLM 合并同义簇（默认关闭）")
    args = parser.parse_args(argv)
    cmd = args.cmd or "report"

    from cortexia_chain import ChainGraph

    cg = ChainGraph()
    if cmd == "report":
        return cmd_report(cg)
    if cmd == "build":
        return cmd_build(cg, args.apply, normalize=args.normalize)
    if cmd == "normalize":
        return cmd_normalize(cg, args.apply)
    if cmd == "reset":
        return cmd_reset(cg, args.apply)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
