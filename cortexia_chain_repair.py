#!/usr/bin/env python3
"""cortexia_chain_repair — 链图重复链尾修复工具

按 (标题, 摘要) 判定重复链尾，保留链接最多的那一条，合并 H→T 边与脉线，
最后重建引力/相关度缓存。

用法:
    python cortexia_chain_repair.py            # 只检查，不写入
    python cortexia_chain_repair.py --apply    # 执行合并并保存
"""

import argparse

from cortexia_chain import ChainGraph, _keyed


def find_duplicate_groups(cg: ChainGraph) -> dict[tuple[str, str], list[str]]:
    """找出重复链尾，返回 {代表(标题, 摘要): [tail_id, ...]}。

    两条链尾满足任一条即为重复：
      - 同一会话 + 同一标题（重新提取同一会话，摘要措辞会变）
      - 同一标题 + 同一摘要（不同会话产出了同一条笔记）

    用并查集合并，避免 A≈B、B≈C 但 A≉C 时漏组。
    """
    parent = {tid: tid for tid in cg.tails}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    by_session_title: dict[tuple[str, str], str] = {}
    by_session_summary: dict[tuple[str, str], str] = {}
    by_title_summary: dict[tuple[str, str], str] = {}
    for tid, tail in cg.tails.items():
        title = (tail.title or "").strip().lower()
        summary = (tail.summary or "").strip().lower()
        sid = (tail.session_id or "").strip()
        if title:
            key = (sid, title)
            if key in by_session_title:
                union(tid, by_session_title[key])
            else:
                by_session_title[key] = tid
            if summary:
                key2 = (title, summary)
                if key2 in by_title_summary:
                    union(tid, by_title_summary[key2])
                else:
                    by_title_summary[key2] = tid
        elif summary:
            key = (sid, summary)
            if key in by_session_summary:
                union(tid, by_session_summary[key])
            else:
                by_session_summary[key] = tid

    grouped: dict[str, list[str]] = {}
    for tid in cg.tails:
        grouped.setdefault(find(tid), []).append(tid)

    result: dict[tuple[str, str], list[str]] = {}
    for tids in grouped.values():
        if len(tids) < 2:
            continue
        tids = sorted(tids)
        rep = cg.tails[tids[0]]
        result[(rep.title, rep.summary)] = tids
    return result


def choose_keeper(cg: ChainGraph, tids: list[str]) -> str:
    """链接最多、内容最全、创建最早的链尾作为保留项。"""
    return sorted(
        tids,
        key=lambda t: (
            -len(cg.tail_heads.get(t, set())),
            -len(cg.tails[t].content or ""),
            cg.tails[t].created_at or "",
        ),
    )[0]


def merge_group(cg: ChainGraph, keeper: str, duplicates: list[str]) -> None:
    """把 duplicates 合并进 keeper，删除重复项。"""
    keeper_heads = cg.tail_heads.setdefault(keeper, set())

    for dup in duplicates:
        keeper_heads |= cg.tail_heads.get(dup, set())

        # 重定向 H→T 边
        for tids in cg.head_to_tail.values():
            if dup in tids:
                tids.discard(dup)
                tids.add(keeper)

        # 合并脉线
        for key, count in list(cg.pulse_lines.items()):
            if dup not in key:
                continue
            a, b = key
            na = keeper if a == dup else a
            nb = keeper if b == dup else b
            del cg.pulse_lines[key]
            if na != nb:
                new_key = _keyed(na, nb)
                cg.pulse_lines[new_key] = cg.pulse_lines.get(new_key, 0) + count

        # 保留非空内容
        if not cg.tails[keeper].content and cg.tails[dup].content:
            cg.tails[keeper].content = cg.tails[dup].content

        cg.tail_heads.pop(dup, None)
        del cg.tails[dup]


def clean_orphans(cg: ChainGraph) -> int:
    """删除指向不存在链尾或链首的边，返回清理条数。"""
    removed = 0
    for hid in list(cg.head_to_tail):
        if hid not in cg.heads:
            del cg.head_to_tail[hid]
            removed += 1
            continue
        valid = {t for t in cg.head_to_tail[hid] if t in cg.tails}
        if valid != cg.head_to_tail[hid]:
            removed += len(cg.head_to_tail[hid]) - len(valid)
            cg.head_to_tail[hid] = valid
    return removed


def apply_repairs(cg: ChainGraph,
                  groups: dict[tuple[str, str], list[str]]) -> tuple[int, int]:
    """合并所有重复组、清孤儿边、重建缓存并全量落盘。

    merge_group 直接改内存结构，不经过 mark_dirty；这里必须强制全量写，
    否则 save() 只写缓存，链尾/边留在旧文件里。
    """
    total_dupes = 0
    for tids in groups.values():
        keeper = choose_keeper(cg, tids)
        dupes = [t for t in tids if t != keeper]
        total_dupes += len(dupes)
        merge_group(cg, keeper, dupes)
    orphans = clean_orphans(cg)
    cg._rebuild_reverse_index()
    cg._recompute_all_gravity()
    cg._recompute_all_relevance()
    cg.save(force=True)
    return total_dupes, orphans


def main() -> None:
    parser = argparse.ArgumentParser(description="链图重复链尾修复")
    parser.add_argument("--apply", action="store_true", help="执行修复并保存")
    args = parser.parse_args()

    cg = ChainGraph()
    before = cg.stats()
    print(f"修复前: 链首 {before['heads_count']} / 链尾 {before['tails_count']}"
          f" / 边 {before['edges_count']} / 脉线 {before['pulse_lines']}")

    groups = find_duplicate_groups(cg)
    if not groups:
        print("未发现重复链尾。")
        return

    for (title, summary), tids in groups.items():
        keeper = choose_keeper(cg, tids)
        dupes = [t for t in tids if t != keeper]
        print(f"\n重复组: {title or '(无标题)'}")
        print(f"  摘要: {summary[:60] or '(空)'}")
        print(f"  保留: {keeper}  ({len(cg.tail_heads.get(keeper, set()))} 链首)")
        for dup in dupes:
            print(f"  合并: {dup}  ({len(cg.tail_heads.get(dup, set()))} 链首)")

    if not args.apply:
        print(f"\n共 {len(groups)} 组 / "
              f"{sum(len(v) - 1 for v in groups.values())} 条重复。"
              f"这是检查模式，加 --apply 执行修复。")
        return

    total_dupes, orphans = apply_repairs(cg, groups)

    after = cg.stats()
    print(f"\n修复后: 链首 {after['heads_count']} / 链尾 {after['tails_count']}"
          f" / 边 {after['edges_count']} / 脉线 {after['pulse_lines']}")
    print(f"已删除重复链尾 {total_dupes} 条，清理孤立边 {orphans} 条。")
    print("引力/相关度缓存已重建。")


if __name__ == "__main__":
    main()
