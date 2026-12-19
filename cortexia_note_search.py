#!/usr/bin/env python3
"""cortexia_note_search — 知识笔记检索（取代旧云团的 CloudRetrievalEngine）

旧云团引擎（cortexia_cloud.CloudRetrievalEngine）依赖 msgpack 云团注册表，
从未真正构建过，检索永远返回空。本模块用直接扫描 vault 的方式提供同样的
接口形态，供工具层、知识激活器、会话 REPL 使用。

检索流程：
  1. 查询分词：ASCII 词 + 中文二元组（与旧引擎 _extract_kw 一致）
  2. 扫描 知识/ 准知识/ 下的 Markdown 笔记（带 mtime 缓存；经验笔记已并入知识/）
  3. 评分：关键词覆盖率 + 置信度 + 激活次数 + 时效性
  4. 按分数降序返回 Top-K

返回结构（与旧引擎兼容）：
  {"notes": [{"path", "title", "type", "score", "position", "confidence",
              "tags", "snippet", "source_cloud"}], "clouds": [], "main_cloud": None}
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

from cortexia_frontmatter import parse_frontmatter

# 经验目录已并入 知识/，靠 frontmatter 的 type 区分
SEARCH_ROOTS = ("知识", "准知识")

# 旧引擎的环位置权重，这里统一给 "diffuse"，保留字段以兼容调用方
DEFAULT_POSITION = "diffuse"


_LLM_TOKENS_SYSTEM = """从下面这段用户查询里抽出用于检索的实词关键词，只输出 JSON：

{"keywords": ["关键词1", "关键词2", ...]}

要求：
- 只保留真正承载语义的词：专业术语、名词、动词性概念、中英混排术语（如 PN结、Transformer、C++多态）。
- 去掉虚词、口头语、客套话（"我想""帮我看看""怎么""一下"这类）。
- 长概念保持完整（"注意力机制" 不要拆成 "注意力""机制"）。
- 口语说法尽量映射成更通用的检索词（"想前女友" → 情绪、关系、前任）。
- 关键词不超过 12 个。
- 只输出 JSON，不要解释。"""


_TOKEN_CACHE: dict[tuple[str, str], list[str] | None] = {}


def _llm_tokens(text: str, op: str) -> list[str] | None:
    """用 LLM 把查询抽成语义关键词。未启用/失败返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    cache_key = (op, text)
    if cache_key in _TOKEN_CACHE:
        return _TOKEN_CACHE[cache_key]
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            _TOKEN_CACHE[cache_key] = None
            return None
        data = llm_ops.call_operation_json(op, _LLM_TOKENS_SYSTEM, text)
    except Exception:
        return None
    if not isinstance(data, dict):
        _TOKEN_CACHE[cache_key] = None
        return None
    raw = data.get("keywords")
    if not isinstance(raw, list):
        _TOKEN_CACHE[cache_key] = None
        return None
    out: list[str] = []
    for kw in raw:
        if isinstance(kw, str):
            tok = kw.strip().lower()
            if tok and tok not in out:
                out.append(tok)
    result = out or None
    _TOKEN_CACHE[cache_key] = result
    return result


def extract_keywords(text: str, use_llm: bool = False) -> set[str]:
    """Tokenize text into CJK bigrams + ASCII word tokens.

    use_llm=True 时先尝试 LLM 抽词；失败退回二元组切词。
    """
    if use_llm:
        llm = _llm_tokens(text, "note.tokens")
        if llm:
            return set(llm)
    kw: set[str] = set()
    for w in re.findall(r"[a-zA-Z0-9_]{2,}", text):
        kw.add(w.lower())
    for seq in re.findall(r"[一-鿿]+", text):
        if len(seq) >= 2:
            for i in range(len(seq) - 1):
                kw.add(seq[i:i + 2])
    return kw


# ---------------------------------------------------------------------------
# 查询分词（Phase 4）
# ---------------------------------------------------------------------------
# extract_keywords 只做二元组，长句里会产生大量跨词边界的碎片（"么实"、"制怎"），
# 链图召回时这些碎片会误匹配到无关链首，把分母撑大。query_tokens 在这里做
# 更克制的切分，专门给链图召回用：
#   1. ASCII 词（长度 >= 2）
#   2. 中文按标点/空白切段，段内用停用词表切掉虚词
#   3. 剩余实词段：整段作为候选，长度 >= 3 时再补全部二元组
# 这样 "注意力机制怎么实现" → 注意力机制 / 实现，而不是 注意/意力/力机/机制/么实/制怎/怎么/实现。

# 高频虚词，按长度降序匹配（先切长的，避免 "怎么办" 被 "怎么" 切坏）
_STOP_WORDS = sorted({
    "怎么办", "怎么样", "为什么", "是不是", "有没有", "能不能", "可不可以",
    "什么", "怎么", "如何", "为何", "哪些", "哪个", "哪里", "这个", "那个",
    "这些", "那些", "这种", "那种", "一下", "一个", "一些", "我们", "你们",
    "他们", "自己", "可以", "应该", "需要", "想要", "关于", "对于", "因为",
    "所以", "但是", "而且", "或者", "还是", "就是", "已经", "现在", "然后",
    "还有", "以及", "如果", "虽然", "不过", "只是", "这样", "那样", "上次",
    "之前", "以后", "东西", "的话", "时候", "问题", "请问", "帮我", "告诉",
    "知道", "觉得", "感觉", "看看", "说说", "讲一下", "怎么用", "有啥",
    "的", "了", "吗", "呢", "吧", "啊", "呀", "哦", "嗯", "是", "在", "和",
    "与", "及", "或", "把", "被", "让", "给", "对", "从", "到", "向", "往",
    "就", "都", "也", "还", "又", "再", "很", "太", "更", "最", "我", "你",
    "他", "她", "它", "这", "那", "哪", "个", "些", "有", "没", "不", "要",
    "会", "能", "想", "说", "做", "用", "看", "去", "来", "上", "下", "中",
}, key=len, reverse=True)

_CJK_RUN = re.compile(r"[一-鿿]+")
# 英文/数字与中文混排的复合词，如 PN结、C++多态、3D打印、TCP协议。
# 中文字限 1 个：多字时 ASCII 部分已是独立术语（MQTT 断连），不该整体粘成 token。
_MIXED_TERM = re.compile(r"[A-Za-z0-9+#._-]+[一-鿿]|[一-鿿][A-Za-z0-9+#._-]+")
# 中英混排复合词里属于 ASCII 的部分（含末尾可能粘连的中文字）
_ASCII_PART = re.compile(r"[A-Za-z0-9+#._-]+")


def _split_cjk_run(run: str) -> list[str]:
    """把一段连续中文按停用词切开，返回剩余实词段。"""
    segments: list[str] = []
    buf = ""
    i = 0
    while i < len(run):
        for w in _STOP_WORDS:
            if run.startswith(w, i):
                if buf:
                    segments.append(buf)
                    buf = ""
                i += len(w)
                break
        else:
            buf += run[i]
            i += 1
    if buf:
        segments.append(buf)
    return [s for s in segments if s]


def rule_query_tokens(text: str) -> list[str]:
    """确定性查询分词，不调 LLM。

    事实层路由每轮都跑，用规则分词足够匹配主题路径和事实正文，
    不必为每次消息多付一次 LLM 调用。
    """
    tokens: list[str] = []
    seen: set[str] = set()

    def add(tok: str):
        tok = tok.strip().lower()
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for w in re.findall(r"[a-zA-Z0-9_]{2,}", text):
        add(w)
    # 中英混排复合词整体作为一个 token（PN结 / C++多态 / 3D打印）
    for term in _MIXED_TERM.findall(text):
        add(term)
    # 去掉 ASCII 字母数字后再切中文，避免 "numpy数组" 被切成 "numpy数"。
    # 混排复合词（PN结）里粘连的那个中文字要保留，否则 "结" 会丢。
    cjk_only = _ASCII_PART.sub(" ", text)
    for term in _MIXED_TERM.findall(text):
        for ch in term:
            if _CJK_RUN.fullmatch(ch):
                cjk_only += " " + ch
    for run in _CJK_RUN.findall(cjk_only):
        for seg in _split_cjk_run(run):
            add(seg)
            if len(seg) >= 3:
                for i in range(len(seg) - 1):
                    add(seg[i:i + 2])
    return tokens


def query_tokens(text: str) -> list[str]:
    """链图召回用的查询分词。返回去重后的 token 列表（保序）。

    优先用 LLM 抽 semantic 概念；失败退回"切虚词 + 实词段 + 二元组"的规则分词。
    """
    llm = _llm_tokens(text, "chain.concepts")
    if llm:
        return llm
    return rule_query_tokens(text)


def rule_content_tokens(text: str) -> list[str]:
    """确定性语义 token：去虚词 + 实词段，不切长词二元组碎片。

    评测和离线召回要可复现，不能每跑一次就调 LLM。规则口径比 query_tokens
    少一些二元组兜底，但覆盖率分母更干净。
    """
    tokens: list[str] = []
    seen: set[str] = set()

    def add(tok: str):
        tok = tok.strip().lower()
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for w in re.findall(r"[a-zA-Z0-9_]{2,}", text):
        add(w)
    for term in _MIXED_TERM.findall(text):
        add(term)
    cjk_only = _ASCII_PART.sub(" ", text)
    for term in _MIXED_TERM.findall(text):
        for ch in term:
            if _CJK_RUN.fullmatch(ch):
                cjk_only += " " + ch
    for run in _CJK_RUN.findall(cjk_only):
        for seg in _split_cjk_run(run):
            add(seg)
    return tokens


def content_tokens(text: str) -> list[str]:
    """查询里真正承载语义的 token：去掉由长词切出来的二元组碎片。

    优先用 LLM 抽 semantic 概念（天然不含碎片）；失败退回规则分词。
    """
    llm = _llm_tokens(text, "chain.concepts")
    if llm:
        return llm
    return rule_content_tokens(text)


class NoteSearcher:
    """扫描 vault 的 Markdown 笔记并按关键词相关度排序。"""

    def __init__(self, vault_dir: Path):
        self.vault_dir = Path(vault_dir)
        self._index: dict[str, dict] = {}  # rel_path → {mtime, fm, body_lower, kw}

    # ── 索引 ────────────────────────────────────────────────────────────

    def _iter_notes(self, type_filter: str = ""):
        # type_filter 是笔记类型（知识/经验/创新…），不是目录名，所以总是扫全部根目录
        for root in SEARCH_ROOTS:
            base = self.vault_dir / root
            if not base.exists():
                continue
            for f in base.rglob("*.md"):
                yield f

    def _load(self, path: Path) -> dict | None:
        rel = str(path.relative_to(self.vault_dir))
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        cached = self._index.get(rel)
        if cached and cached["mtime"] == mtime:
            return cached
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        fm, body = parse_frontmatter(text)
        # 标题权重高于正文：文件名和 frontmatter.title 单独分词
        title_text = " ".join([
            path.stem,
            str(fm.get("title", "") or ""),
        ])
        entry = {
            "mtime": mtime,
            "fm": fm,
            "body_lower": body.lower(),
            "title_lower": title_text.lower(),
            "kw": extract_keywords(body[:4000]),
            "title_kw": extract_keywords(title_text),
        }
        self._index[rel] = entry
        return entry

    # ── 检索 ────────────────────────────────────────────────────────────

    def search(self, query: str, max_results: int = 5,
               type_filter: str = "") -> list[dict]:
        if not query or not query.strip():
            return []
        qllm = _llm_tokens(query, "note.tokens")
        qkw = set(qllm) if qllm else extract_keywords(query)
        if not qkw:
            return []
        q_count = len(qkw)

        scored: list[tuple[float, str, dict, dict]] = []
        for path in self._iter_notes(type_filter):
            entry = self._load(path)
            if not entry:
                continue
            fm = entry["fm"]
            if type_filter and type_filter != "全部":
                if str(fm.get("type", "")) != type_filter:
                    continue

            if qllm:
                # LLM 抽的是完整语义词，正文/标题用子串命中判定
                body_overlap = sum(1 for t in qllm if t in entry["body_lower"])
                title_overlap = sum(1 for t in qllm if t in entry["title_lower"])
            else:
                body_overlap = len(qkw & entry["kw"])
                title_overlap = len(qkw & entry["title_kw"])
            if body_overlap == 0 and title_overlap == 0:
                continue
            # 正文命中率 + 标题命中率（标题权重更高）
            kw_score = (
                body_overlap / q_count
                + (title_overlap / q_count) * 0.5
            )

            conf = _as_float(fm.get("confidence"), 0.0)
            activation = _as_int(fm.get("activation_count"), 0)
            recency = self._recency(fm, entry["mtime"])

            total = (
                kw_score
                + conf * 0.15
                + min(0.2, activation * 0.02)
                + recency * 0.1
            )
            scored.append((total, str(path.relative_to(self.vault_dir)), entry, {
                "body_overlap": body_overlap,
                "title_overlap": title_overlap,
                "kw_score": round(kw_score, 3),
            }))

        scored.sort(key=lambda x: (-x[0], x[1]))
        # 粗排留候选池，交给 LLM 按真实相关度重排
        pool = scored[: max(max_results * 4, 12)]
        ordered = _llm_rerank_notes(query, pool) or pool
        notes = []
        for total, rel, entry, detail in ordered[:max_results]:
            fm = entry["fm"]
            notes.append({
                "path": rel,
                "title": Path(rel).stem,
                "type": str(fm.get("type", "")),
                "score": round(total, 4),
                "position": DEFAULT_POSITION,
                "confidence": _as_float(fm.get("confidence"), 0),
                "tags": fm.get("tags", []) if isinstance(fm.get("tags"), list) else [],
                "snippet": entry["body_lower"][:200],
                "source_cloud": "",
                "matched_keywords": detail["body_overlap"] + detail["title_overlap"],
            })
        return notes

    def retrieve(self, query: str, context: dict | None = None,
                 max_results: int = 10) -> dict:
        """兼容旧 CloudRetrievalEngine.retrieve 的返回形态。"""
        notes = self.search(query, max_results=max_results)
        return {"notes": notes, "clouds": [], "main_cloud": None}

    # ── 辅助 ────────────────────────────────────────────────────────────

    @staticmethod
    def _recency(fm: dict, mtime: float) -> float:
        stamp = fm.get("updated_at") or fm.get("date") or ""
        if isinstance(stamp, str) and len(stamp) >= 10:
            try:
                d = datetime.strptime(stamp[:10], "%Y-%m-%d").date()
                return max(0.0, 1.0 - (date.today() - d).days / 90)
            except ValueError:
                pass
        try:
            days = (datetime.now().timestamp() - mtime) / 86400
            return max(0.0, 1.0 - days / 90)
        except (OSError, ValueError):
            return 0.0


# ── LLM 重排 ────────────────────────────────────────────────────────────

_LLM_RERANK_SYSTEM = """你是笔记检索排序器。根据用户查询，把候选笔记按与查询的相关度从高到低排序。只输出 JSON：

{"order": [候选编号, ...]}

要求：
- 按真实语义相关度排序，不要只看表面关键词。
- 只把确实相关的排在前面；不相关的放后面，但都保留。
- order 里必须包含每个候选编号，且不重复。
- 只输出 JSON，不要解释。"""


def _llm_rerank_notes(query: str, candidates: list) -> list | None:
    """用 LLM 对粗排候选重排。未启用/失败返回 None。"""
    if len(candidates) <= 1:
        return None
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
    except Exception:
        return None

    items = []
    for i, (_total, rel, entry, _detail) in enumerate(candidates):
        fm = entry["fm"]
        items.append({
            "id": i,
            "title": Path(rel).stem,
            "type": str(fm.get("type", "")),
            "snippet": entry["body_lower"][:200],
        })
    payload = {"query": query, "candidates": items}
    data = llm_ops.call_operation_json(
        "note.rerank", _LLM_RERANK_SYSTEM, json.dumps(payload, ensure_ascii=False)
    )
    if not isinstance(data, dict):
        return None
    order = data.get("order")
    if not isinstance(order, list):
        return None

    seen: set[int] = set()
    result = []
    for raw in order:
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(candidates) and idx not in seen:
            seen.add(idx)
            result.append(candidates[idx])
    if not result:
        return None
    for i, cand in enumerate(candidates):
        if i not in seen:
            result.append(cand)
    return result


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# 进程级单例：同一 vault 复用索引，避免每次检索重读全部笔记
_SEARCHERS: dict[str, NoteSearcher] = {}


def get_searcher(vault_dir: Path) -> NoteSearcher:
    key = str(Path(vault_dir).resolve())
    if key not in _SEARCHERS:
        _SEARCHERS[key] = NoteSearcher(Path(vault_dir))
    return _SEARCHERS[key]
