#!/usr/bin/env python3
"""cortexia_note_import — 知识笔记批量导入链图（Phase 3）

把 知识/ 准知识/ 下的 Markdown 笔记变成链图里的链尾：

    链尾: session_id = "note:<相对路径>"
          title      = 笔记标题（文件名去掉日期前缀）
          summary    = 正文首段 / 首行标题
          source_path= 相对路径（正文不落盘，按需读取）
    链首: 笔记 frontmatter 的 tags + domain，按出现频率过滤
          （只在 >= MIN_HEAD_FREQ 篇笔记里出现的标签才成为链首，
           否则 2400+ 个一次性标签会把链图撑爆）

增量：按文件 mtime 跳过未变更的笔记；已导入但源文件消失的笔记链尾会被删除。

用法:
    python cortexia_note_import.py                 # 预览统计，不写入
    python cortexia_note_import.py --apply         # 执行导入
    python cortexia_note_import.py --apply --min-head-freq 3
    python cortexia_note_import.py --apply --rebuild-only   # 只重建缓存
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(VAULT_DIR))

from cortexia_workspace import VAULT_DIR as DATA_DIR  # noqa: E402

from cortexia_chain import (  # noqa: E402
    ChainGraph,
    NOTE_SESSION_PREFIX,
)
from cortexia_frontmatter import parse_frontmatter  # noqa: E402

SEARCH_ROOTS = ("知识", "准知识", "专家知识")

# 专家知识目录的笔记挂到 expert 维度，其余知识笔记仍挂 knowledge
EXPERT_ROOT = "专家知识"
EXPERT_DIMENSION = "expert"

# 只有出现在 >= N 篇笔记里的 tag/domain 才成为链首
DEFAULT_MIN_HEAD_FREQ = 2

# 文件名开头的日期前缀，如 2026-06-20-
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}[-_]?")

# 正文首行标题，如 "# 知识: xxx"
_BODY_TITLE = re.compile(r"^\s*#+\s*(?:知识|经验|想法|决策|反思)\s*[:：]\s*(.+)$")

# 正文里的日期行，如 "创建时间: 2026-06-18" / "日期：2026-06-18"
_BODY_DATE = re.compile(
    r"(?:创建|记录|日期|时间)\s*(?:时间)?\s*[:：]\s*(\d{4}-\d{2}-\d{2})"
)


# ---------------------------------------------------------------------------
# 笔记解析
# ---------------------------------------------------------------------------

def _as_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [s.strip() for s in re.split(r"[,，、;；]", value) if s.strip()]
    return []


def note_title(path: Path, fm: dict, body: str) -> str:
    """笔记标题：frontmatter.title > 正文首行标题 > 文件名（去日期前缀）。"""
    title = str(fm.get("title") or "").strip()
    if title:
        return title
    for line in body.splitlines()[:10]:
        m = _BODY_TITLE.match(line)
        if m:
            return m.group(1).strip()[:120]
    stem = _DATE_PREFIX.sub("", path.stem)
    return stem or path.stem


def note_summary(fm: dict, body: str, max_len: int = 160) -> str:
    """摘要：frontmatter.summary > 正文第一段非标题文字。"""
    summary = str(fm.get("summary") or "").strip()
    if summary:
        return summary[:max_len]
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(">"):
            continue
        line = re.sub(r"[*_`]", "", line)
        return line[:max_len]
    return ""


def note_created_at(path: Path, fm: dict, body: str = "") -> str:
    """创建时间：frontmatter.created_at/date > 文件名日期前缀 > 正文日期 > 文件 mtime。

    正文日期只认"创建/记录/日期"这类标签后面的日期，避免把正文里引用的
    文献日期当成笔记日期。都没有才退回 mtime（批量导入时 mtime 全是同一秒，
    时间轴视图会退化成一根柱子）。
    """
    for key in ("created_at", "date"):
        stamp = str(fm.get(key) or "").strip()
        if len(stamp) >= 10:
            try:
                return datetime.strptime(stamp[:10], "%Y-%m-%d").isoformat()
            except ValueError:
                pass
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", path.stem)
    if m:
        return datetime.strptime(m.group(1), "%Y-%m-%d").isoformat()
    m = _BODY_DATE.search(body[:2000])
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 学科领域（Phase 5）
# ---------------------------------------------------------------------------
# 知识笔记的维度全部是 knowledge，按维度分区只会得到一个大球。
# 所以在 knowledge 内部再分一层"学科领域"：按笔记所在目录归到领域。
# 领域是展示用的分区依据，不写进链图数据——链图里维度仍然只有 9 个。
# 目录名不在映射表里的，归到"其他"。

DOMAIN_OTHER = "其他"

FOLDER_DOMAIN: dict[str, str] = {
    # 物理
    "物理学": "物理", "物理": "物理", "热学": "物理", "热力学": "物理",
    "量子力学": "物理", "半导体物理": "物理", "电磁学": "物理",
    # 光学
    "物理光学": "光学", "光学": "光学", "几何光学": "光学",
    "光学工程": "光学", "大气光学": "光学",
    # 数学
    "数学": "数学", "概率论": "数学", "数理统计": "数学", "复变函数": "数学",
    "微积分": "数学", "线性代数": "数学", "统计学": "数学",
    # 电子
    "电子工程": "电子", "模拟电路": "电子", "电磁场": "电子",
    "嵌入式开发": "电子", "嵌入式系统": "电子",
    # 计算机
    "Python": "计算机", "Python编程": "计算机", "Python开发": "计算机",
    "Python 编程": "计算机", "Python 开发": "计算机", "Python工程实践": "计算机",
    "Python标准库": "计算机", "MATLAB": "计算机", "Git": "计算机",
    "版本控制": "计算机", "深度学习": "计算机", "计算机科学": "计算机",
    "数据结构": "计算机", "编程": "计算机", "软件工程": "计算机",
    "软件开发": "计算机", "数据可视化": "计算机", "NumPy": "计算机",
    "计算机视觉": "计算机", "并发编程": "计算机", "计算机基础": "计算机",
    "C++": "计算机", "C++编程": "计算机", "Qt": "计算机", "PySide6": "计算机",
    "Transformer": "计算机", "Transformer架构": "计算机",
    "AI Agent": "计算机", "AI代理": "计算机", "AI开发": "计算机",
    "AI工具链整合": "计算机", "AI交互设计": "计算机", "AI 交互设计": "计算机",
    "ModelScope": "计算机", "Matplotlib": "计算机", "LaTeX": "计算机",
    "UI设计": "计算机", "B站算法": "计算机", "B站算法运营": "计算机",
    # 知识管理 / 系统
    "知识管理": "知识管理", "Cortexia开发": "知识管理", "Cortexia架构": "知识管理",
    "AI普及教育": "知识管理",
    # 随笔：灵光一现、未验证的想法。只是存放分区，可信度看 frontmatter。
    "随笔": "随笔", "想法": "随笔", "灵感": "随笔",
}

# 领域展示顺序：大的在前，其余按名称排序
DOMAIN_ORDER = ["计算机", "物理", "光学", "数学", "电子", "知识管理", "随笔", DOMAIN_OTHER]


def note_domain(rel: str) -> str:
    """笔记所属学科领域：取 知识/<目录>/... 的目录名查映射表。"""
    parts = str(rel).replace("\\", "/").split("/")
    folder = parts[1] if len(parts) >= 2 else ""
    return note_domain_for_folder(folder)


def note_dimension(rel: str) -> str:
    """笔记所属链图维度：专家知识目录 → expert，其余 → knowledge。"""
    parts = str(rel).replace("\\", "/").split("/")
    return EXPERT_DIMENSION if parts and parts[0] == EXPERT_ROOT else "knowledge"


# 领域名直接当目录名用（导入器自己写出的笔记目录就是领域名）
_DOMAIN_NAMES = set(DOMAIN_ORDER) - {DOMAIN_OTHER}


_LLM_DOMAIN_CACHE: dict[str, str] = {}

_LLM_DOMAIN_SYSTEM = """把知识笔记的目录名归到一个学科领域，只输出 JSON：

{"domain": "计算机|物理|光学|数学|电子|知识管理|其他"}

判断依据是目录名本身（如 "AI工程" → 计算机，"半导体物理" → 物理）。拿不准用"其他"。
只输出 JSON，不要解释。"""


def _llm_domain_for_folder(folder: str) -> str | None:
    """用 LLM 把目录名归类到学科领域（按目录缓存）。未启用/失败返回 None。"""
    if not folder:
        return None
    if folder in _LLM_DOMAIN_CACHE:
        return _LLM_DOMAIN_CACHE[folder]
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
        data = llm_ops.call_operation_json("note.domain", _LLM_DOMAIN_SYSTEM, folder)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    dom = str(data.get("domain", "")).strip()
    if dom in DOMAIN_ORDER:
        _LLM_DOMAIN_CACHE[folder] = dom
        return dom
    return None


def note_domain_for_folder(folder: str) -> str:
    """按目录名归领域：明确映射优先，其次 LLM，最后前缀规则兜底。"""
    if not folder:
        return DOMAIN_OTHER
    # 明确映射表是人工维护的，必须压过 LLM 的自由归类
    if folder in FOLDER_DOMAIN:
        return FOLDER_DOMAIN[folder]
    llm_dom = _llm_domain_for_folder(folder)
    if llm_dom:
        return llm_dom
    if folder in _DOMAIN_NAMES:
        return folder
    low = folder.lower()
    if any(k in low for k in ("python", "git", "matlab", "numpy", "c++", "qt",
                              "latex", "pyside", "matplotlib", "transformer",
                              "ai", "agent", "编程", "开发", "算法", "软件",
                              "计算机", "深度学习", "数据结构", "可视化",
                              "嵌入式", "并发", "前端", "后端", "数据库",
                              "网络", "操作系统", "cortexia", "ui", "b站")):
        return "计算机"
    if any(k in folder for k in ("大语言", "LLM", "机器学习", "神经网络")):
        return "计算机"
    if any(k in folder for k in ("物理", "热", "量子", "半导体")):
        return "物理"
    if "光" in folder:
        return "光学"
    if any(k in folder for k in ("数学", "概率", "统计", "微积分", "代数", "函数")):
        return "数学"
    if any(k in folder for k in ("电子", "电路", "电磁", "嵌入式硬件", "硬件")):
        return "电子"
    if any(k in folder for k in ("知识管理", "笔记", "记忆", "元认知")):
        return "知识管理"
    return DOMAIN_OTHER



def load_note(path: Path, vault_dir: Path = None) -> dict | None:
    """解析一篇笔记，返回 {rel, title, summary, created_at, tags, domains, domain, mtime}。"""
    vault_dir = Path(vault_dir) if vault_dir else DATA_DIR
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        mtime = path.stat().st_mtime
    except OSError:
        return None
    fm, body = parse_frontmatter(text)
    rel = str(path.relative_to(vault_dir)).replace("\\", "/")
    return {
        "rel": rel,
        "title": note_title(path, fm, body),
        "summary": note_summary(fm, body),
        "created_at": note_created_at(path, fm, body),
        "tags": _as_list(fm.get("tags")),
        "domains": _as_list(fm.get("domain")),
        "domain": note_domain(rel),
        "dimension": note_dimension(rel),
        "mtime": mtime,
    }


def iter_notes(vault_dir: Path = None) -> list[Path]:
    vault_dir = Path(vault_dir) if vault_dir else DATA_DIR
    files: list[Path] = []
    for root in SEARCH_ROOTS:
        base = vault_dir / root
        if base.exists():
            files.extend(sorted(base.rglob("*.md")))
    return files


# ---------------------------------------------------------------------------
# 链首选择
# ---------------------------------------------------------------------------

def build_head_frequency(notes: list[dict]) -> tuple[dict[str, int], dict[str, int]]:
    """统计 tag 与 domain 的出现频次。

    返回的字典 key 是小写形式（用于过滤），value 是出现次数。
    """
    tag_freq: dict[str, int] = {}
    dom_freq: dict[str, int] = {}
    for note in notes:
        for t in set(note["tags"]):
            key = t.lower()
            tag_freq[key] = tag_freq.get(key, 0) + 1
        for d in set(note["domains"]):
            key = d.lower()
            dom_freq[key] = dom_freq.get(key, 0) + 1
    return tag_freq, dom_freq


def heads_for_note(note: dict, tag_freq: dict[str, int],
                   dom_freq: dict[str, int], min_freq: int) -> list[str]:
    """挑出该笔记的链首：高频 tag + 高频 domain，去重保序。

    一篇笔记的标签全是低频时，退而用它的目录名兜底，保证每篇笔记
    至少挂在一个链首上（否则这篇笔记在链图里不可召回）。
    专家知识笔记数量少、每个 tag 就是一个专业概念，不走频次门槛，全部当链首。
    """
    heads: list[str] = []
    seen: set[str] = set()
    if note.get("dimension") == EXPERT_DIMENSION:
        for t in note["tags"]:
            key = t.lower()
            if key not in seen:
                seen.add(key)
                heads.append(t)
        for d in note["domains"]:
            key = d.lower()
            if key not in seen:
                seen.add(key)
                heads.append(d)
        if not heads:
            folder = note["rel"].split("/")[1] if note["rel"].count("/") >= 1 else ""
            if folder:
                heads.append(folder)
        return heads
    for t in note["tags"]:
        key = t.lower()
        if tag_freq.get(key, 0) >= min_freq and key not in seen:
            seen.add(key)
            heads.append(t)
    for d in note["domains"]:
        key = d.lower()
        if dom_freq.get(key, 0) >= min_freq and key not in seen:
            seen.add(key)
            heads.append(d)
    if not heads:
        folder = note["rel"].split("/")[1] if note["rel"].count("/") >= 1 else ""
        if folder:
            heads.append(folder)
    return heads


# ---------------------------------------------------------------------------
# 状态文件（增量）
# ---------------------------------------------------------------------------

def _state_file(vault_dir: Path | None = None) -> Path:
    base = Path(vault_dir) if vault_dir else DATA_DIR
    return base / ".cortexia" / "note_import_state.json"


def load_state(vault_dir: Path | None = None) -> dict:
    state_file = _state_file(vault_dir)
    if state_file.exists():
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def save_state(state: dict, vault_dir: Path | None = None) -> None:
    state_file = _state_file(vault_dir)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def plan_import(notes: list[dict], state: dict, min_freq: int) -> dict:
    """计算导入计划：新增 / 更新 / 删除 / 跳过。"""
    tag_freq, dom_freq = build_head_frequency(notes)
    to_add, to_update, skipped = [], [], 0
    current = set()
    for note in notes:
        current.add(note["rel"])
        prev_mtime = state.get(note["rel"])
        if prev_mtime is not None and abs(prev_mtime - note["mtime"]) < 1e-6:
            skipped += 1
            continue
        note["heads"] = heads_for_note(note, tag_freq, dom_freq, min_freq)
        if prev_mtime is None:
            to_add.append(note)
        else:
            to_update.append(note)
    to_remove = [rel for rel in state if rel not in current]
    return {
        "tag_freq": tag_freq,
        "dom_freq": dom_freq,
        "to_add": to_add,
        "to_update": to_update,
        "to_remove": to_remove,
        "skipped": skipped,
    }


def apply_import(cg: ChainGraph, plan: dict, state: dict,
                 progress: bool = True, save_every: int = 200) -> dict:
    """执行导入计划，返回统计。

    批量导入时每篇笔记都写盘会很慢（tails/edges 全量序列化），
    这里每 save_every 篇写一次，结束时统一写盘。
    """
    added = updated = removed = no_heads = 0
    total = len(plan["to_add"]) + len(plan["to_update"])
    done = 0

    for note in plan["to_add"] + plan["to_update"]:
        done += 1
        heads = note.get("heads") or []
        if not heads:
            # 没有链首的笔记不记入 state，下次导入会重新尝试（规则可能已变）
            no_heads += 1
            continue

        existing_tid = cg.get_note_tail(note["rel"])
        if existing_tid:
            # 更新：先删旧链尾（连同旧边），再按新链首重建
            cg.remove_tail(existing_tid)
            updated += 1
        else:
            added += 1

        cg.add_project(
            keywords=heads,
            session_id=NOTE_SESSION_PREFIX + note["rel"],
            title=note["title"],
            summary=note["summary"],
            content="",
            dimension=note.get("dimension", "knowledge"),
            source_path=note["rel"],
            domain=note.get("domain", ""),
            recompute_cache=False,
            autosave=False,
        )
        state[note["rel"]] = note["mtime"]

        if save_every and done % save_every == 0:
            cg.save()
            if progress:
                print(f"    已处理 {done}/{total} …")

    for rel in plan["to_remove"]:
        tid = cg.get_note_tail(rel)
        if tid:
            cg.remove_tail(tid)
            removed += 1
        state.pop(rel, None)

    cg.save()
    return {"added": added, "updated": updated, "removed": removed,
            "no_heads": no_heads}


def main() -> None:
    # Windows 控制台默认 GBK，输出中文和符号前统一切到 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description="知识笔记批量导入链图")
    parser.add_argument("--apply", action="store_true", help="执行导入并写入")
    parser.add_argument("--min-head-freq", type=int, default=DEFAULT_MIN_HEAD_FREQ,
                        help=f"tag/domain 至少出现在 N 篇笔记才成为链首（默认 {DEFAULT_MIN_HEAD_FREQ}）")
    parser.add_argument("--rebuild-only", action="store_true",
                        help="只重建引力/相关度缓存，不导入")
    parser.add_argument("--refresh-meta", action="store_true",
                        help="内容没变的笔记也重写元数据（标题/摘要/时间/领域），不重建边")
    parser.add_argument("--json", action="store_true", help="输出 JSON 统计")
    parser.add_argument("--data-dir", default=None, help="链图数据目录")
    parser.add_argument("--vault", default=None, help="Vault 根目录（默认 CORTEXIA_HOME 或代码目录）")
    args = parser.parse_args()

    vault = Path(args.vault) if args.vault else DATA_DIR
    cg = ChainGraph(Path(args.data_dir) if args.data_dir else vault / ".cortexia" / "chain_graph")

    if args.rebuild_only:
        t0 = time.time()
        cg.rebuild_cache()
        s = cg.stats()
        print(f"  缓存已重建（{time.time()-t0:.1f}s）："
              f"引力边 {s['gravity_edges']}，相关度边 {s['relevance_edges']}")
        return

    t0 = time.time()
    paths = iter_notes(vault)
    notes = [n for n in (load_note(p, vault) for p in paths) if n]
    parse_time = time.time() - t0

    state = load_state(vault)
    plan = plan_import(notes, state, args.min_head_freq)

    if args.refresh_meta:
        refreshed = 0
        for note in notes:
            tid = cg.get_note_tail(note["rel"])
            if not tid:
                continue
            tail = cg.tails[tid]
            tail.title = note["title"]
            tail.summary = note["summary"]
            tail.created_at = note["created_at"]
            tail.domain = note.get("domain", "")
            refreshed += 1
        cg.mark_dirty("tails")
        cg.save()
        print(f"  已刷新 {refreshed} 篇笔记的元数据（标题/摘要/时间/领域）")

    unique_heads = set()
    for note in plan["to_add"] + plan["to_update"]:
        unique_heads.update(h.lower() for h in note.get("heads", []))
    edge_count = sum(len(n.get("heads", [])) for n in plan["to_add"] + plan["to_update"])

    summary = {
        "notes_total": len(notes),
        "parse_seconds": round(parse_time, 2),
        "to_add": len(plan["to_add"]),
        "to_update": len(plan["to_update"]),
        "to_remove": len(plan["to_remove"]),
        "skipped": plan["skipped"],
        "unique_tags": len(plan["tag_freq"]),
        "unique_domains": len(plan["dom_freq"]),
        "unique_heads_in_plan": len(unique_heads),
        "edges_in_plan": edge_count,
        "min_head_freq": args.min_head_freq,
    }

    if args.json and not args.apply:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    print(f"  扫描笔记: {len(notes)} 篇（{parse_time:.2f}s）")
    print(f"  tag 种类: {len(plan['tag_freq'])}，domain 种类: {len(plan['dom_freq'])}")
    print(f"  链首阈值: 出现 >= {args.min_head_freq} 篇")
    print(f"  计划: 新增 {len(plan['to_add'])}，更新 {len(plan['to_update'])}，"
          f"删除 {len(plan['to_remove'])}，跳过 {plan['skipped']}")
    print(f"  本次涉及链首: {len(unique_heads)}，边: {edge_count}")

    if not args.apply:
        print("\n  预览模式，未写入。加 --apply 执行导入。")
        return

    t1 = time.time()
    result = apply_import(cg, plan, state)
    import_time = time.time() - t1

    t2 = time.time()
    cg.rebuild_cache()
    cache_time = time.time() - t2
    save_state(state, vault)

    s = cg.stats()
    print(f"\n  [OK] 导入完成（{import_time:.1f}s，缓存重建 {cache_time:.1f}s）")
    print(f"     新增 {result['added']}，更新 {result['updated']}，"
          f"删除 {result['removed']}，无链首跳过 {result['no_heads']}")
    print(f"  链图现状: 链首 {s['heads_count']} / 链尾 {s['tails_count']}"
          f"（笔记 {s['note_tails_count']} / 会话 {s['session_tails_count']}）"
          f" / 边 {s['edges_count']}")
    print(f"  引力边 {s['gravity_edges']}，相关度边 {s['relevance_edges']}，"
          f"脉线 {s['pulse_lines']}")


if __name__ == "__main__":
    main()
