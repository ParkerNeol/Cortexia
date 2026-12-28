#!/usr/bin/env python3
"""cortexia_chain — 链图：Cortexia 新一代云团存储系统

取代旧的 msgpack 密度物理云团模型，改用二分图链式结构：

   链首 (Chain Head) ──→ 链尾 (Chain Tail)
   专业术语关键词        会话项目笔记

核心概念：
  - 链首 (Head)：每会话结束时 LLM 提取的 5 个代表性专业术语
  - 链尾 (Tail)：一次会话产生的项目笔记
  - 引力 (Gravity)：两链尾共享链首越多，引力越大（引线越短）
  - 相关度 (Relevance)：两链首共享链尾越多，相关度越大
  - 脉线 (Pulse Line)：同会话中引用的旧链尾与新链尾之间额外加固

数据流：
  会话结束 → LLM 提取关键词 → add_project() → 自动计算引力/相关度
  新会话   → recall() 检测命中链首 → 高置信度注入上下文

用法：
    from cortexia_chain import ChainGraph
    cg = ChainGraph()

    # 会话结束时添加项目
    tail_id = cg.add_project(
        keywords=["transformer", "self-attention"],
        session_id="2026-06-26-001",
        title="Transformer 架构研究",
        summary="研究了 attention 机制的各种变体...",
        content="full session text..."
    )

    # 新会话中召回
    results = cg.recall(["transformer", "nlp"], min_confidence=0.6)
    for r in results:
        print(r["tail"].title, r["score"])
"""

import json
import math
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional

# ---------------------------------------------------------------------------
# 路径配置
# ---------------------------------------------------------------------------

from cortexia_workspace import VAULT_DIR
from cortexia_journal import journal_write, recover as journal_recover
from cortexia_writeguard import WriteGuard

CHAIN_DIR = VAULT_DIR / ".cortexia" / "chain_graph"

HEADS_FILE  = CHAIN_DIR / "heads.json"
TAILS_FILE  = CHAIN_DIR / "tails.json"
EDGES_FILE  = CHAIN_DIR / "head_to_tail.json"
CACHE_FILE  = CHAIN_DIR / "cache.json"

DEFAULT_CONFIDENCE_THRESHOLD = 0.3
PULSE_WEIGHT = 0.5  # 每条脉线对引力的贡献

# 知识笔记链尾的 session_id 前缀。笔记链尾的正文不落盘到 tails.json，
# 只记 source_path，按需读取。
NOTE_SESSION_PREFIX = "note:"

# 引力/相关度缓存只保留权重 >= 该值的边。全量两两配对在 1500+ 链尾时
# 会产生数万条权重为 1 的噪声边，过滤后规模可控且语义上更有意义。
CACHE_MIN_WEIGHT = 2

# ---------------------------------------------------------------------------
# 召回打分参数（Phase 4）
# ---------------------------------------------------------------------------
# score = 0.7 * 覆盖率 + 0.3 * 精确度
#   覆盖率 = 命中链首数 / 查询 token 数        （查询里的词有多少被这条链尾覆盖）
#   精确度 = 命中链首数 / 链尾自身链首数        （这条链尾的链首有多少被命中）
# 只用覆盖率会让链尾越多链首越占便宜（一篇挂了 10 个链首的笔记总能命中几个），
# 只用精确度会偏向只有 1 个链首的孤立链尾。两者加权后短链尾不再占便宜。
RECALL_COVERAGE_WEIGHT = 0.7
RECALL_PRECISION_WEIGHT = 0.3

# IDF 加权：命中一个"稀有链首"比命中一个"到处都有的链首"更有信息量。
# 查询"Python 装饰器"时，命中"装饰器"（挂 3 篇笔记）远比命中"Python"
# （挂 200 篇）更能说明这篇笔记相关。权重 = ln(1 + 链尾总数 / 该链首挂载数)，
# 再按"本次查询命中的链首"的最大/最小权重归一化到 0~1000 整数档，
# 保证覆盖率仍是 0~1，且常见词和中等常见词不会被压成同一档。
RECALL_IDF_ENABLED = True
# 覆盖率里 IDF 加权占多少，其余给"平权命中"。
# 0 = 纯平权（旧行为），1 = 纯 IDF。取 0.6 让稀有词显著加分，
# 但不会让一篇只挂了一个稀有词的笔记压过挂了多个常见词的笔记。
RECALL_IDF_BLEND = 0.6
# 多词查询里只命中部分语义词的降权系数（IDF 开启时用这个，更狠）
RECALL_PARTIAL_MATCH_PENALTY_IDF = 0.35

# 子串匹配的"语义锚定"要求：查询 token 必须覆盖链首的至少这么大比例，
# 才允许子串命中。否则长 token 里的一个碎片（"机制"之于"召回机制"、
# "机制"之于"情感失控与防御机制"）会把无关链首捞进来，再被精确度公式
# 推成高分——查询"优化召回机制"召回"情感失控与防御机制"就是这么来的。
# 0.5 = 查询词至少覆盖链首一半内容才算相关；链首比查询词短时恒满足。
RECALL_SUBSTRING_ANCHOR = 0.5

# 二元组碎片在覆盖率分母里的权重。长语义 token 切出的碎片（"召回机制"→
# 召回/回机/机制）只算部分期望，避免碎片独立命中把无关链尾的覆盖率抬起来。
RECALL_FRAGMENT_WEIGHT = 0.3

# 引力扩散：直接命中链尾的引力邻居按 GRAVITY_DIFFUSION_FACTOR 折算分数
GRAVITY_DIFFUSION_FACTOR = 0.3
# 扩散只从分数最高的前 N 条直接命中链尾出发
GRAVITY_DIFFUSION_SEEDS = 5
# 扩散引入的链尾分数上限（不能超过直接命中的分数）
GRAVITY_DIFFUSION_CAP = 0.5
# 扩散邻居至少要共享这么多链首才算强关联（共享 1 个链首的邻居太多，是噪声）
GRAVITY_DIFFUSION_MIN_SHARED = 2
# 每个种子最多扩散这么多邻居（按引力权重取前 N）
GRAVITY_DIFFUSION_TOP_NEIGHBORS = 10

# 记忆簇（hub）：语境节点把零词面重叠但同属一个生活面的链尾绑在一起。
# 它不进精确打分，只作为"同簇提示"返回成员标题，避免伪造相关度。
# 每个 hub 最多列出这么多条成员标题，控制注入体积。
HUB_CONTEXT_MAX = 32

# ---------------------------------------------------------------------------
# 维度模型
# ---------------------------------------------------------------------------
# 维度是链首的属性，不是链图的切分：只有一个链图，链首带 dimension 字段，
# 跨维度联系由共享链首自然产生。详见 docs/cloud-chain-plan.md §1。

DIMENSIONS = {
    "values":    "价值观与心智底层",
    "social":    "社会拓扑与人际关系网",
    "profile":   "用户画像",
    "knowledge": "知识",
    "expert":    "专家知识",
    "timeline":  "时空与动态时间线",
    "emotion":   "情绪、创伤与心理流变",
    "decision":  "决策与行动记录",
    "body":      "身体与生活状态",
    "project":   "项目",
}

DEFAULT_DIMENSION = "knowledge"

# 召回策略：auto 参与自动召回，explicit_only 只在用户主动进入该话题时检索
RECALL_POLICIES = ("auto", "explicit_only")
DEFAULT_RECALL_POLICY = "auto"

# 默认按 explicit_only 处理的维度（敏感内容不得被随口一句话召回）
DIMENSION_DEFAULT_POLICY = {
    "emotion": "explicit_only",
}


def normalize_dimension(value) -> str:
    """把任意输入规整成合法维度 key，非法值回退到默认维度。"""
    if isinstance(value, str) and value.strip() in DIMENSIONS:
        return value.strip()
    return DEFAULT_DIMENSION


def default_recall_policy(dimension: str) -> str:
    """维度对应的默认召回策略。"""
    return DIMENSION_DEFAULT_POLICY.get(dimension, DEFAULT_RECALL_POLICY)


def normalize_recall_policy(value, dimension: str = DEFAULT_DIMENSION) -> str:
    """把任意输入规整成合法召回策略，非法值按维度默认值处理。"""
    if isinstance(value, str) and value.strip() in RECALL_POLICIES:
        return value.strip()
    return default_recall_policy(normalize_dimension(dimension))


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------

class ChainHead:
    """链首——一条专业术语关键词，或一个记忆簇（hub）语境节点。"""

    __slots__ = ("id", "keyword", "aliases", "dimension", "recall_policy",
                 "kind", "created_at", "updated_at")

    def __init__(self, head_id: str, keyword: str, aliases: list = None,
                 created_at: str = None, updated_at: str = None,
                 dimension: str = DEFAULT_DIMENSION,
                 recall_policy: str = None, kind: str = "keyword"):
        self.id = head_id
        self.keyword = keyword
        self.aliases = aliases or []
        self.dimension = normalize_dimension(dimension)
        self.recall_policy = (
            normalize_recall_policy(recall_policy, self.dimension)
            if recall_policy is not None
            else default_recall_policy(self.dimension)
        )
        # keyword = 普通链首；hub = 语境节点，只用于簇扩散，不参与精确打分
        self.kind = "hub" if kind == "hub" else "keyword"
        self.created_at = created_at or _now()
        self.updated_at = updated_at or self.created_at

    def to_dict(self):
        return {"id": self.id, "keyword": self.keyword,
                "aliases": self.aliases,
                "dimension": self.dimension,
                "recall_policy": self.recall_policy,
                "kind": self.kind,
                "created_at": self.created_at, "updated_at": self.updated_at}

    @classmethod
    def from_dict(cls, d):
        # 旧数据没有 dimension / recall_policy / kind 字段，按默认值补齐
        return cls(d["id"], d["keyword"], d.get("aliases", []),
                   d.get("created_at"), d.get("updated_at"),
                   dimension=d.get("dimension", DEFAULT_DIMENSION),
                   recall_policy=d.get("recall_policy"),
                   kind=d.get("kind", "keyword"))


class ChainTail:
    """链尾——一个会话项目或一篇知识笔记。

    content 字段的语义按 session_id 前缀区分：
      - 普通会话链尾：content 存会话/尾链正文
      - 知识笔记链尾（session_id 以 "note:" 开头）：content 为空，
        正文按需从 source_path 读取，避免 tails.json 膨胀
    """
    __slots__ = ("id", "session_id", "title", "summary", "content",
                 "created_at", "source_path", "domain")

    def __init__(self, tail_id: str, session_id: str, title: str = "",
                 summary: str = "", content: str = "", created_at: str = None,
                 source_path: str = "", domain: str = ""):
        self.id = tail_id
        self.session_id = session_id
        self.title = title
        self.summary = summary
        self.content = content
        self.created_at = created_at or _now()
        self.source_path = source_path
        # 学科领域（Phase 5）：笔记链尾按目录归类，用于 Web 分区布局。
        # 不是维度：维度只有 9 个，领域是 knowledge 内部展示用的分区。
        self.domain = domain

    @property
    def is_note(self) -> bool:
        return self.session_id.startswith(NOTE_SESSION_PREFIX)

    @property
    def age_label(self) -> str:
        return memory_age_label(self.created_at)

    def to_dict(self):
        d = {"id": self.id, "session_id": self.session_id,
             "title": self.title, "summary": self.summary,
             "content": self.content, "created_at": self.created_at}
        # 只有笔记链尾才写 source_path，会话链尾保持旧格式
        if self.source_path:
            d["source_path"] = self.source_path
        if self.domain:
            d["domain"] = self.domain
        return d

    @classmethod
    def from_dict(cls, d):
        return cls(d["id"], d["session_id"], d.get("title", ""),
                   d.get("summary", ""), d.get("content", ""),
                   d.get("created_at"), d.get("source_path", ""),
                   d.get("domain", ""))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def memory_age_label(created_at: str) -> str:
    """把 ISO 时间戳转成中文年龄标签，用于注入时提示记忆新鲜度。

    返回 "今天" / "昨天" / "N 天前"。解析失败或未来时间返回空串，调用方
    自己决定要不要加括号。只影响展示，不参与召回打分。模型对日期算术很差，
    "47 天前"比一个 ISO 时间戳更能让它意识到记忆可能过期。
    """
    if not created_at:
        return ""
    try:
        ts = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return ""
    now = datetime.now(ts.tzinfo) if ts.tzinfo is not None else datetime.now()
    days = (now - ts).days
    if days < 1:
        return "今天"
    if days == 1:
        return "昨天"
    return f"{days} 天前"


# ---------------------------------------------------------------------------
# 链图数据库
# ---------------------------------------------------------------------------

class ChainGraph:
    """二分链图数据库：链首 ←→ 链尾 以及 引力/相关度/脉线。"""

    def __init__(self, data_dir: Path = None):
        if data_dir is None:
            from cortexia_workspace import VAULT_DIR as _vault
            data_dir = _vault / ".cortexia" / "chain_graph"
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 主数据
        self.heads: dict[str, ChainHead] = {}
        self.tails: dict[str, ChainTail] = {}
        self.head_to_tail: dict[str, set[str]] = {}  # head_id → {tail_id, ...}
        self.tail_heads: dict[str, set[str]] = {}     # tail_id → {head_id, ...} (反向索引)

        # 缓存
        self.gravity: dict[tuple[str, str], float] = {}      # (a,b) → 引力
        self.pulse_lines: dict[tuple[str, str], int] = {}    # (a,b) → 脉线数
        self.relevance: dict[tuple[str, str], float] = {}    # (a,b) → 相关度

        # 脏标记：save() 只写有变化的文件，避免每次 add_project 全量重写
        self._dirty: set[str] = set()
        # 各文件加载时的 mtime，用于外部修改检测（增量导入用）
        self._file_mtime: dict[str, float] = {}
        # 手改保护：记录每个数据文件由 Cortexia 写入时的哈希基线
        self._guard = WriteGuard(self.data_dir)

        self._load()

    # ═══════════════════════════════════════════════════════════════════════
    # 持久化
    # ═══════════════════════════════════════════════════════════════════════

    def _load(self):
        """从磁盘加载全部数据（先补完未完成的 journal 写入）。"""
        journal_recover(self.data_dir)
        heads_file = self.data_dir / "heads.json"
        tails_file = self.data_dir / "tails.json"
        edges_file = self.data_dir / "head_to_tail.json"
        cache_file = self.data_dir / "cache.json"
        if not hasattr(self, "_guard"):
            self._guard = WriteGuard(self.data_dir)
        self._guard.ensure([heads_file, tails_file, edges_file, cache_file])
        for name, path in (("heads", heads_file), ("tails", tails_file),
                           ("edges", edges_file), ("cache", cache_file)):
            try:
                self._file_mtime[name] = path.stat().st_mtime
            except OSError:
                self._file_mtime[name] = 0.0
        if heads_file.exists():
            with open(heads_file, "r", encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    self.heads[k] = ChainHead.from_dict(v)
        if tails_file.exists():
            with open(tails_file, "r", encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    self.tails[k] = ChainTail.from_dict(v)
        if edges_file.exists():
            with open(edges_file, "r", encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    self.head_to_tail[k] = set(v)
        self._rebuild_reverse_index()
        if cache_file.exists():
            with open(cache_file, "r", encoding="utf-8") as f:
                cache = json.load(f)
                for key, val in cache.get("gravity", {}).items():
                    a, b = key.split("|")
                    self.gravity[(a, b)] = val
                for key, val in cache.get("pulse_lines", {}).items():
                    a, b = key.split("|")
                    self.pulse_lines[(a, b)] = val
                for key, val in cache.get("relevance", {}).items():
                    a, b = key.split("|")
                    self.relevance[(a, b)] = val

    def reload_if_changed(self) -> bool:
        """外部进程（如批量导入）改写了数据文件时重新加载。

        返回是否发生了重载。只比较 mtime，不读内容。
        """
        changed = False
        for name, fname in (("heads", "heads.json"), ("tails", "tails.json"),
                            ("edges", "head_to_tail.json"), ("cache", "cache.json")):
            try:
                mtime = (self.data_dir / fname).stat().st_mtime
            except OSError:
                mtime = 0.0
            if mtime != self._file_mtime.get(name):
                changed = True
                break
        if not changed:
            return False
        self.heads.clear()
        self.tails.clear()
        self.head_to_tail.clear()
        self.gravity.clear()
        self.pulse_lines.clear()
        self.relevance.clear()
        self._dirty.clear()
        self._load()
        return True

    def mark_dirty(self, *parts: str):
        """标记某个数据文件需要写盘。parts 取值：heads/tails/edges/cache。"""
        self._dirty.update(parts)

    def save(self, force: bool = False):
        """保存数据到磁盘。

        默认只写脏文件（add_project 只改 tails/edges/cache，不动 heads.json）。
        force=True 时全量写入。
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        parts = {"heads", "tails", "edges", "cache"} if force else set(self._dirty)
        if not parts:
            return
        payloads: dict[str, str] = {}
        if "heads" in parts:
            payloads["heads.json"] = json.dumps(
                {k: v.to_dict() for k, v in self.heads.items()},
                ensure_ascii=False, separators=(",", ":"))
        if "tails" in parts:
            payloads["tails.json"] = json.dumps(
                {k: v.to_dict() for k, v in self.tails.items()},
                ensure_ascii=False, separators=(",", ":"))
        if "edges" in parts:
            payloads["head_to_tail.json"] = json.dumps(
                {k: list(v) for k, v in self.head_to_tail.items()},
                ensure_ascii=False, separators=(",", ":"))
        if "cache" in parts:
            cache = {
                "gravity":     {f"{a}|{b}": v for (a, b), v in self.gravity.items()},
                "pulse_lines": {f"{a}|{b}": v for (a, b), v in self.pulse_lines.items()},
                "relevance":   {f"{a}|{b}": v for (a, b), v in self.relevance.items()},
            }
            payloads["cache.json"] = json.dumps(
                cache, ensure_ascii=False, separators=(",", ":"))
        guard = self._guard
        # 用户手改过的文件先备份到 .user_edits/ 再接管，改写后清掉手改标记
        for fname in payloads:
            path = self.data_dir / fname
            if guard.is_user_modified(path):
                guard.backup_user_file(path)
        # 四个文件作为一个 journal 事务写入，中途崩溃下次 _load 会补完
        journal_write(self.data_dir,
                      {Path(fname): text for fname, text in payloads.items()})
        for fname, text in payloads.items():
            guard.record_write(self.data_dir / fname, text, user_edited=False)
        # 更新 mtime 记录，避免自己写完后 reload_if_changed 误判
        for name, fname in (("heads", "heads.json"), ("tails", "tails.json"),
                            ("edges", "head_to_tail.json"), ("cache", "cache.json")):
            if name in parts:
                try:
                    self._file_mtime[name] = (self.data_dir / fname).stat().st_mtime
                except OSError:
                    pass
        self._dirty.clear()

    def _rebuild_reverse_index(self):
        """从 head_to_tail 重建 tail_heads 反向索引。"""
        self.tail_heads = {}
        for head_id, tail_ids in self.head_to_tail.items():
            for tail_id in tail_ids:
                self.tail_heads.setdefault(tail_id, set()).add(head_id)

    # ═══════════════════════════════════════════════════════════════════════
    # 核心操作
    # ═══════════════════════════════════════════════════════════════════════

    # ── 链首查找/创建 ──────────────────────────────────────────────────────

    def _resolve_head(self, keyword: str, dimension: str = DEFAULT_DIMENSION,
                      recall_policy: str = None) -> tuple[str, bool]:
        """查找或创建链首。返回 (head_id, is_new)。

        已存在的链首不会被改维度：维度是链首的稳定属性，要改维度用
        set_head_dimension()。
        """
        kw = keyword.strip()
        if not kw:
            raise ValueError("keyword cannot be empty")
        kw_lower = kw.lower()

        # 精确匹配
        for hid, h in self.heads.items():
            if h.keyword.lower() == kw_lower:
                h.updated_at = _now()
                return hid, False
            # 别名匹配
            if kw_lower in [a.lower() for a in h.aliases]:
                h.updated_at = _now()
                return hid, False

        # 新建链首
        hid = f"h_{uuid.uuid4().hex[:12]}"
        self.heads[hid] = ChainHead(hid, kw, created_at=_now(),
                                    dimension=dimension,
                                    recall_policy=recall_policy)
        self.head_to_tail.setdefault(hid, set())
        self.mark_dirty("heads")
        return hid, True

    def _resolve_heads(self, keywords: list[str],
                       dimension: str = DEFAULT_DIMENSION,
                       recall_policy: str = None) -> tuple[list[str], int]:
        """批量解析关键词，返回 (head_ids, new_count)。"""
        ids, new_count = [], 0
        for kw in keywords:
            if kw.strip():
                hid, is_new = self._resolve_head(kw, dimension, recall_policy)
                ids.append(hid)
                if is_new:
                    new_count += 1
        return ids, new_count

    # ── 记忆簇（hub） ──────────────────────────────────────────────────────

    def is_hub(self, head_id: str) -> bool:
        head = self.heads.get(head_id)
        return bool(head and head.kind == "hub")

    def hub_head_ids(self) -> set[str]:
        return {hid for hid, h in self.heads.items() if h.kind == "hub"}

    def ensure_hub(self, keyword: str) -> str:
        """查找或创建 hub 链首。hub 不参与别名匹配，避免普通关键词抢占。"""
        kw = keyword.strip()
        for hid, h in self.heads.items():
            if h.keyword == kw:
                if h.kind != "hub":
                    h.kind = "hub"
                    self.mark_dirty("heads")
                return hid
        hid = f"h_{uuid.uuid4().hex[:12]}"
        self.heads[hid] = ChainHead(hid, kw, dimension="profile", kind="hub")
        self.head_to_tail.setdefault(hid, set())
        self.mark_dirty("heads")
        return hid

    def rename_hub(self, old_keyword: str, new_keyword: str) -> str | None:
        """把 hub 改名；新名字已存在时合并两条 hub 的成员边。"""
        old_keyword = (old_keyword or "").strip()
        new_keyword = (new_keyword or "").strip()
        if not old_keyword or not new_keyword or old_keyword == new_keyword:
            return next((hid for hid, h in self.heads.items()
                         if h.keyword == old_keyword and h.kind == "hub"), None)
        old_id = next((hid for hid, h in self.heads.items()
                       if h.keyword == old_keyword and h.kind == "hub"), None)
        if old_id is None:
            return None
        new_id = next((hid for hid, h in self.heads.items()
                       if h.keyword == new_keyword and h.kind == "hub"), None)
        if new_id is None:
            self.heads[old_id].keyword = new_keyword
            self.heads[old_id].updated_at = _now()
            self.mark_dirty("heads")
            return old_id
        for tid in list(self.head_to_tail.get(old_id, ())):
            self.head_to_tail.setdefault(new_id, set()).add(tid)
            self.tail_heads.get(tid, set()).discard(old_id)
            self.tail_heads.get(tid, set()).add(new_id)
        self.head_to_tail.pop(old_id, None)
        self.heads.pop(old_id, None)
        self.mark_dirty("heads", "edges")
        return new_id

    def set_tail_hubs(self, tail_id: str, keywords: list[str]) -> list[str]:
        """把链尾挂到指定 hub 上（覆盖式：先摘掉旧 hub 再挂新的）。

        返回最终挂上的 hub head_id 列表。传空列表等于清空该链尾的 hub。
        """
        if tail_id not in self.tails:
            return []
        wanted = {self.ensure_hub(kw) for kw in keywords if kw and kw.strip()}
        current = set(self.tail_heads.get(tail_id, ()))
        to_remove = {hid for hid in current
                     if self.is_hub(hid) and hid not in wanted}
        for hid in to_remove:
            self.head_to_tail.get(hid, set()).discard(tail_id)
        current -= to_remove
        for hid in wanted:
            self.head_to_tail.setdefault(hid, set()).add(tail_id)
            current.add(hid)
        self.tail_heads[tail_id] = current
        self.mark_dirty("edges")
        return sorted(wanted)

    def clear_hubs(self) -> int:
        """删除所有 hub 链首及其边，返回删掉的 hub 数。可逆回滚用。"""
        hub_ids = self.hub_head_ids()
        for hid in hub_ids:
            for tid in list(self.head_to_tail.get(hid, ())):
                self.tail_heads.get(tid, set()).discard(hid)
            self.head_to_tail.pop(hid, None)
            self.heads.pop(hid, None)
        if hub_ids:
            self.mark_dirty("heads", "edges")
        return len(hub_ids)

    # ── 添加项目（链尾） ────────────────────────────────────────────────────

    def _find_equivalent_tail(self, session_id: str, title: str,
                              summary: str) -> Optional[str]:
        """查找同一会话下标题一致的已有链尾。

        同一会话 + 同一标题就视为同一条链尾，不再要求摘要逐字相同。
        重新提取同一会话时 LLM 会换措辞，摘要必然不同；按摘要判重会漏判，
        不断产生重复链尾（生产数据里已出现「唱歌学习与声乐训练」两条）。
        标题为空时退回摘要比对。
        """
        norm_title = (title or "").strip().lower()
        norm_summary = (summary or "").strip().lower()
        for tid, tail in self.tails.items():
            if tail.session_id != session_id:
                continue
            if norm_title:
                if (tail.title or "").strip().lower() == norm_title:
                    return tid
            elif (tail.summary or "").strip().lower() == norm_summary:
                return tid
        return None

    def add_project(self, keywords: list[str], session_id: str,
                    title: str = "", summary: str = "",
                    content: str = "",
                    dimension: str = DEFAULT_DIMENSION,
                    recall_policy: str = None,
                    source_path: str = "",
                    domain: str = "",
                    recompute_cache: bool = True,
                    autosave: bool = True) -> str:
        """添加一个新链尾（项目），同时更新链首和引力/相关度。

        参数:
            keywords:        专业术语关键词列表（链首）
            session_id:      会话 ID；知识笔记用 "note:<rel_path>"
            title:           项目标题
            summary:         简短摘要
            content:         完整项目笔记（笔记链尾留空，正文走 source_path）
            dimension:       新建链首所属维度（已存在的链首保持原维度）
            recall_policy:   新建链首的召回策略（None 时按维度默认值）
            source_path:     笔记链尾的源文件相对路径（仅笔记链尾使用）
            domain:          笔记链尾的学科领域（仅用于展示分区，不是维度）
            recompute_cache: 是否立即增量更新引力/相关度。批量导入时置 False，
                             导入结束后统一 rebuild_cache()，避免每篇都全量扫描。
            autosave:        是否立即写盘。批量导入时置 False，由调用方控制写盘节奏。

        返回:
            新链尾的 tail_id
        """
        if not keywords:
            raise ValueError("add_project requires at least one keyword")

        final_title = title or f"会话 {session_id}"

        # 1. 同一会话重复提取 → 复用已有链尾（幂等）
        existing_id = self._find_equivalent_tail(
            session_id, final_title, summary
        )
        if existing_id:
            tail_id = existing_id
            existing = self.tails[tail_id]
            if content and not existing.content:
                existing.content = content
            if source_path and not existing.source_path:
                existing.source_path = source_path
            if domain and existing.domain != domain:
                existing.domain = domain
                self.mark_dirty("tails")
            self.mark_dirty("tails")
        else:
            # 创建新链尾
            tail_id = f"t_{uuid.uuid4().hex[:12]}"
            self.tails[tail_id] = ChainTail(
                tail_id, session_id,
                title=final_title,
                summary=summary, content=content,
                source_path=source_path, domain=domain,
            )
            self.tail_heads[tail_id] = set()
            self.mark_dirty("tails")

        # 2. 解析关键词 → 链首，建立 H→T 边
        head_ids, _ = self._resolve_heads(keywords, dimension, recall_policy)
        for hid in head_ids:
            self.head_to_tail.setdefault(hid, set()).add(tail_id)
            self.tail_heads.setdefault(tail_id, set()).add(hid)
        self.mark_dirty("edges")

        # 2.5 自动分簇：新会话链尾交给 LLM 归档到生活面。
        # 判不出就留空，由 cortexia_chain_hubs.py report 暴露，不硬塞。
        if not session_id.startswith(NOTE_SESSION_PREFIX):
            try:
                from cortexia_hubs import classify_items

                hub_text = " ".join([final_title, " ".join(keywords)])
                names = classify_items(
                    [{"id": tail_id, "text": hub_text}]).get(tail_id) or []
                if names:
                    self.set_tail_hubs(tail_id, [f"簇:{n}" for n in names])
            except Exception:  # noqa: BLE001 - 分簇失败不影响主流程
                pass

        # 3. 增量更新引力/相关度（批量导入时跳过，最后统一 rebuild）
        if recompute_cache:
            self._recompute_gravity_for(tail_id)
            for hid in head_ids:
                self._recompute_relevance_for(hid)
            self.mark_dirty("cache")

        # 4. 脉线：检查本 session 中是否已引用过旧链尾
        #   （引用追踪由外部调用 add_pulse() 完成）

        if autosave:
            self.save()
        return tail_id

    # ── 引力计算 ────────────────────────────────────────────────────────────

    def _recompute_gravity_for(self, tail_id: str):
        """重新计算 tail_id 与所有其他链尾的引力。

        遍历与 tail_id 共享链首的链尾（倒排索引），再加上脉线连接的链尾
        （脉线不需要共享链首，是"同会话引用"的显式关联）。
        """
        if tail_id not in self.tail_heads:
            return
        shared_count: dict[str, int] = {}
        for hid in self.tail_heads[tail_id]:
            # hub 边由簇扩散单独处理，不能进引力缓存，否则同簇所有链尾两两互连
            if self.is_hub(hid):
                continue
            for other_id in self.head_to_tail.get(hid, ()):
                if other_id != tail_id:
                    shared_count[other_id] = shared_count.get(other_id, 0) + 1
        # 脉线邻居即使不共享链首也要算引力
        for (a, b) in self.pulse_lines:
            if a == tail_id and b != tail_id:
                shared_count.setdefault(b, 0)
            elif b == tail_id and a != tail_id:
                shared_count.setdefault(a, 0)
        for other_id, shared in shared_count.items():
            key = _keyed(tail_id, other_id)
            pulse = self.pulse_lines.get(key, 0)
            g = shared + pulse * PULSE_WEIGHT
            # 有脉线的边不受缓存阈值过滤：脉线是显式关联，权重再小也要保留
            if g >= CACHE_MIN_WEIGHT or pulse > 0:
                self.gravity[key] = g
            else:
                self.gravity.pop(key, None)
        self.mark_dirty("cache")

    def _recompute_relevance_for(self, head_id: str):
        """重新计算 head_id 与所有其他链首的相关度。

        只遍历通过共享链尾与 head_id 相连的链首。
        """
        if head_id not in self.head_to_tail:
            return
        # hub 不参与相关度：它天然和同簇所有链首共尾，会把缓存撑爆且语义无意义
        if self.is_hub(head_id):
            return
        shared_count: dict[str, int] = {}
        for tid in self.head_to_tail[head_id]:
            for other_id in self.tail_heads.get(tid, ()):
                if other_id != head_id and not self.is_hub(other_id):
                    shared_count[other_id] = shared_count.get(other_id, 0) + 1
        for other_id, shared in shared_count.items():
            key = _keyed(head_id, other_id)
            if shared >= CACHE_MIN_WEIGHT:
                self.relevance[key] = shared
            else:
                self.relevance.pop(key, None)
        self.mark_dirty("cache")

    def _recompute_all_gravity(self):
        """完全重建引力缓存。

        用倒排索引（链首 → 链尾列表）做两两配对，复杂度正比于
        Σ C(链首度数, 2)，而不是链尾总数的平方。权重低于 CACHE_MIN_WEIGHT
        的边丢弃，避免 1500+ 链尾时产生数万条噪声边。
        """
        self.gravity.clear()
        for hid, tail_ids in self.head_to_tail.items():
            if self.is_hub(hid):
                continue
            tids = [t for t in tail_ids if t in self.tails]
            for i in range(len(tids)):
                for j in range(i + 1, len(tids)):
                    key = _keyed(tids[i], tids[j])
                    self.gravity[key] = self.gravity.get(key, 0) + 1
        # 叠加脉线权重
        for key, count in self.pulse_lines.items():
            self.gravity[key] = self.gravity.get(key, 0) + count * PULSE_WEIGHT
        # 有脉线的边不受阈值过滤（脉线是显式关联）
        self.gravity = {k: v for k, v in self.gravity.items()
                        if v >= CACHE_MIN_WEIGHT or k in self.pulse_lines}
        self.mark_dirty("cache")

    def _recompute_all_relevance(self):
        """完全重建相关度缓存。

        用倒排索引（链尾 → 链首列表）做两两配对，复杂度正比于
        Σ C(链尾链首数, 2)。权重低于 CACHE_MIN_WEIGHT 的边丢弃。
        """
        self.relevance.clear()
        for tid, head_ids in self.tail_heads.items():
            hids = [h for h in head_ids
                    if h in self.heads and not self.is_hub(h)]
            for i in range(len(hids)):
                for j in range(i + 1, len(hids)):
                    key = _keyed(hids[i], hids[j])
                    self.relevance[key] = self.relevance.get(key, 0) + 1
        self.relevance = {k: v for k, v in self.relevance.items()
                          if v >= CACHE_MIN_WEIGHT}
        self.mark_dirty("cache")

    def rebuild_cache(self):
        """全量重建引力/相关度并保存。批量导入结束后调用一次。"""
        self._recompute_all_gravity()
        self._recompute_all_relevance()
        self.save()

    # ═══════════════════════════════════════════════════════════════════════
    # 回忆
    # ═══════════════════════════════════════════════════════════════════════

    def recall(self, keywords: list[str], top_k: int = 5,
               min_confidence: float = DEFAULT_CONFIDENCE_THRESHOLD,
               dimensions: list[str] | None = None,
               include_explicit_only: bool = False,
               expand_aliases: bool = True,
               diffuse: bool = False,
               content_keywords: list[str] | None = None,
               query_text: str = "",
               ) -> list[dict]:
        """根据当前命中的链首关键词，召回最相关的链尾。

        评分公式（Phase 4）：
            coverage  = 命中链首数 / 查询 token 数
            precision = 命中链首数 / 链尾自身链首数
            score     = 0.7 * coverage + 0.3 * precision

        参数:
            keywords:              当前会话中检测到的关键词列表
                                   （建议用 cortexia_note_search.query_tokens 生成）
            top_k:                 最多返回条数
            min_confidence:        最低置信度阈值 (0.0~1.0)
            dimensions:            只在这些维度内召回；None 表示不限维度
            include_explicit_only: 是否包含 recall_policy=explicit_only 的链首。
                                   默认 False：情绪等敏感维度的链首不参与自动召回，
                                   只有用户主动进入该话题时才由调用方置 True。
            expand_aliases:        是否把查询 token 按链首别名展开
            diffuse:               是否对直接命中链尾做引力扩散。默认关闭：
                                   纯共享链首的扩散分恒 < 0.3×种子分，过不了
                                   生产阈值，留着只会放大脉线自增强。引力
                                   数据仍保留，供可视化/解释使用。
            content_keywords:      覆盖率分母用的"语义 token"（如
                                   cortexia_note_search.content_tokens 的结果）。
                                   None 时用 keywords 本身。keywords 里可以包含
                                   二元组碎片用于兜底匹配，但不应计入分母。

        返回:
            [{
                "tail_id": str,
                "tail": ChainTail,
                "score": float,
                "shared_heads": int,
                "total_active_heads": int,
                "coverage": float,
                "precision": float,
                "matched_keywords": [str, ...],
                "matched_dimensions": [str, ...],
                "via_gravity": bool,        # 是否由引力扩散引入
            }, ...]
            按 score 降序，仅返回 >= min_confidence 的结果。
        """
        if not keywords or not self.heads:
            return []

        tokens = [k.strip().lower() for k in keywords if k and k.strip()]
        if not tokens:
            return []

        # 1. 匹配链首（按维度与召回策略过滤；可选别名扩展）
        matched_head_ids = self._match_heads(
            tokens,
            dimensions=dimensions,
            include_explicit_only=include_explicit_only,
            expand_aliases=expand_aliases,
        )
        # hub 只做同簇提示，不参与精确打分：泛词（"学习""管理"）会子串命中
        # 簇名，把整簇成员以同一分数铺满结果，挤掉真正精确的命中。
        # 簇成员由 cluster_context() 单独注入，这里剔除不会丢信息。
        matched_head_ids = {hid for hid in matched_head_ids
                            if not self.is_hub(hid)}
        if not matched_head_ids:
            return []

        # 2. 直接命中：按覆盖率 + 精确度打分
        # 覆盖率分母 = 查询中"能匹配到某个链首"的 token 数（期望命中数）。
        # 只统计能匹配的 token：查询里大量虚词碎片（"怎么"、"的"）不该稀释分母。
        # 长词在链图里不存在时（"光学像差"），拆成二元组，命中的二元组各算一个
        # 期望（"光学" + "像差" → 2）。
        # 精确度 = 命中链首数 / 链尾自身链首数，分子封顶为分母，保证分数 <= 1。
        if content_keywords:
            sem_tokens = [k.strip().lower() for k in content_keywords
                          if k and k.strip()]
        else:
            sem_tokens = list(set(tokens))
        # 二元组碎片（长语义 token 切出来的"召回/回机/机制"）只用于兜底匹配，
        # 在分母里按 RECALL_FRAGMENT_WEIGHT 降权。否则一次"召回机制"查询会被
        # 拆成 3 份期望，只挂"机制"的无关链尾也能拿到 1/3 覆盖率。
        sem_set = {t.strip().lower() for t in sem_tokens if t and t.strip()}
        frag_tokens = {t for t in tokens if t not in sem_set}
        denominator = 0.0
        for tok in sem_set:
            if self._token_matches_any_head(tok, matched_head_ids):
                denominator += 1
            else:
                # 长词没命中，拆二元组；每个命中的二元组算一个降权期望
                bigrams = {tok[i:i + 2] for i in range(len(tok) - 1)}
                hit = sum(1 for bg in bigrams
                          if self._token_matches_any_head(bg, matched_head_ids))
                denominator += hit * RECALL_FRAGMENT_WEIGHT
        for tok in frag_tokens:
            if self._token_matches_any_head(tok, matched_head_ids):
                denominator += RECALL_FRAGMENT_WEIGHT
        # 没有任何 token 能匹配（理论上 matched 非空时不会发生），兜底为 1
        token_count = max(denominator, 1.0)
        # 多词查询：期望命中 >= 2 个链首。命中数不足时降权。
        multi_word = token_count >= 2
        # 查询里实际有几个语义词（去重后）。token_count 是"期望命中的链首数"，
        # 一个语义词可能对应多个链首（"Transformer"→ Transformer + Transformer架构），
        # 判断"是否覆盖全部语义词"要用这个数，不能用 token_count。
        #
        # 只数"链图里真的存在对应链首"的语义词：查询"Python 装饰器"时，
        # 链图里没有"装饰器"这个链首，如果把它算进总数，所有笔记都会被判成
        # "只命中一部分"而封顶 0.4，连真正相关的笔记也拿不到分。
        # 不存在的词交给 _has_unmatched_semantic 单独处理。
        semantic_count = sum(
            1 for t in {t.strip().lower() for t in sem_tokens if t and t.strip()}
            if self._heads_matching_token(t, matched_head_ids)
            or any(self._heads_matching_token(t[i:i + 2], matched_head_ids)
                   for i in range(len(t) - 1))
        ) or token_count
        # IDF 权重：每个命中链首按"挂载链尾越少越稀有"加权。
        # 分母用链尾总数，权重按本次查询命中的链首归一化到 0~1000，
        # 这样 coverage 仍然是 0~1，后面的阈值和封顶不用改。
        head_idf: dict[str, int] = {}
        if RECALL_IDF_ENABLED and self.tails:
            total_tails = len(self.tails)
            raw = {}
            for hid in matched_head_ids:
                degree = max(len(self.head_to_tail.get(hid, ())), 1)
                raw[hid] = math.log(1.0 + total_tails / degree)
            if raw:
                # 归一化到 0~1000：0 = 查询里最常见的链首，1000 = 最稀有的。
                # 不用链图全局最大/最小值，否则"Transformer"（16 篇）这种
                # 中等常见词会被压成 0，和"Python"（136 篇）一样。
                lo = min(raw.values())
                hi = max(raw.values())
                span = hi - lo
                for hid, w in raw.items():
                    head_idf[hid] = int(round((w - lo) / span * 1000)) if span > 1e-9 else 500
        scored: dict[str, dict] = {}
        for tid, tail_heads in self.tail_heads.items():
            shared_ids = matched_head_ids & tail_heads
            shared = len(shared_ids)
            if shared == 0:
                continue
            flat_coverage = min(shared / token_count, 1.0)
            if head_idf:
                # 加权覆盖率：命中链首的 IDF 权重之和 / 查询期望的 IDF 总量。
                # 期望总量 = 查询里每个语义词"命中的最强链首"的权重之和。
                # 每个 token 只取最强链首：一个 token 命中多个链首时
                # （"装饰器"同时命中 Python装饰器 和 装饰器），只算一次，
                # 否则分母被撑大，真正命中稀有词的那篇反而被稀释。
                expected = 0
                for tok in set(sem_tokens):
                    hit_ids = self._heads_matching_token(tok, matched_head_ids)
                    if not hit_ids:
                        bigrams = {tok[i:i + 2] for i in range(len(tok) - 1)}
                        for bg in bigrams:
                            hit_ids |= self._heads_matching_token(bg, matched_head_ids)
                    if hit_ids:
                        expected += max(head_idf.get(hid, 0) for hid in hit_ids)
                # 查询里所有词都只命中"常见链首"时 expected 可能为 0：
                # 这时退回平权口径，避免除零。
                if expected > 0:
                    idf_coverage = min(sum(head_idf.get(hid, 0) for hid in shared_ids) / expected, 1.0)
                    # 覆盖率封顶 1：命中链首的权重和可能超过查询期望（一个词
                    # 命中多个链首，比如"Transformer"同时命中 Transformer 和
                    # Transformer架构），不封顶会让加权覆盖率超过 1。
                    idf_coverage = min(idf_coverage, 1.0)
                    coverage = min(
                        (1 - RECALL_IDF_BLEND) * flat_coverage + RECALL_IDF_BLEND * idf_coverage,
                        1.0)
                else:
                    idf_coverage = flat_coverage
                    coverage = flat_coverage
            else:
                idf_coverage = flat_coverage
                coverage = flat_coverage
            precision = (min(shared, token_count)
                         / max(len([h for h in tail_heads if not self.is_hub(h)]), 1))
            # 精确度加权：同样命中 2 个链首，挂了 4 个链首的链尾比挂了 7 个的
            # 更聚焦（"像差"只挂 光学+像差，比 zernike 那篇 7 个链首的更相关）。
            # 用 precision^2 放大这个差异。
            score = (RECALL_COVERAGE_WEIGHT * coverage
                     + RECALL_PRECISION_WEIGHT * precision * precision)
            # 语义 token 全部命中时给奖励：查询"光学像差"→ 光学+像差 都命中的
            # 链尾才是真正相关的，只挂 光学 的只是沾边。
            # 只有在"查询里每个语义词都能在链图里找到链首"时，全命中才给奖励。
            # 查询"Python 装饰器"时链图没有"装饰器"，挂满 Python 系链首的笔记
            # 也只是覆盖了半个查询，不该拿全命中奖励。
            if (multi_word and shared >= semantic_count
                    and not self._has_unmatched_semantic(sem_tokens, matched_head_ids)):
                score += 0.3
            # 覆盖率封顶后，命中更多链首的链尾要更靠前。
            score += 0.01 * shared
            # 多词查询里，只命中一部分语义词的链尾降权：查询"光学像差"时，
            # 只挂"光学"的笔记不该和同时挂"光学+像差"的笔记同分。
            # IDF 开启时按"漏掉的词有多稀有"分档降权：漏掉常见词（Python，
            # 136 篇）降得狠，漏掉稀有词（装饰器，25 篇）降得轻。
            if multi_word and shared < semantic_count:
                if not head_idf:
                    score *= 0.6
                else:
                    miss_ratio = self._idf_miss_ratio(
                        matched_head_ids, shared_ids, head_idf, sem_tokens)
                    score *= 1.0 - (1.0 - RECALL_PARTIAL_MATCH_PENALTY_IDF) * (1.0 - miss_ratio)
            # 精确度做最后一级微调：同分同命中数时，链首更少的链尾更聚焦。
            score += 0.005 * precision
            # 多词查询里命中全部语义词的链尾，按"每个语义词命中的最强链首"
            # 的稀有度加分：查询"Transformer 注意力机制"时，同时挂"注意力机制"
            # （3 篇）的笔记比只挂"Transformer"（16 篇）的更聚焦。
            # 按语义词取最强链首而不是把共享链首全加起来：挂了一堆无关链首
            # 的笔记不该因为"链首多"而占便宜。加分幅度很小，只用来打破并列。
            if head_idf and multi_word and shared >= semantic_count:
                best_per_token = 0.0
                for tok in set(sem_tokens):
                    hit_ids = self._heads_matching_token(tok, matched_head_ids)
                    if not hit_ids:
                        for i in range(len(tok) - 1):
                            hit_ids |= self._heads_matching_token(tok[i:i + 2], matched_head_ids)
                    hit_ids &= shared_ids
                    if hit_ids:
                        best_per_token += max(head_idf.get(hid, 0) for hid in hit_ids)
                score += 0.05 * (best_per_token / (1000.0 * semantic_count))
            # 多词查询里，覆盖率不足的链尾封顶：只挂"光学"的笔记覆盖率只有
            # 1/2，不该和两个词都命中的笔记同分。
            # IDF 开启时按"漏掉的词有多稀有"分档：查询"Python 装饰器"时，
            # 只挂 Python（136 篇）的笔记封 0.4，只挂 装饰器（25 篇）的封 0.65
            # —— 漏掉常见词比漏掉稀有词更不可原谅。
            # 没有链首对应的语义词（"装饰器"没建链首）也算漏掉：这类笔记
            # 缺了一整块语义，和"漏掉常见词"同样不可原谅，封 0.4。
            if multi_word and shared < semantic_count:
                if not head_idf:
                    score = min(score, 0.65)
                else:
                    miss_ratio = self._idf_miss_ratio(
                        matched_head_ids, shared_ids, head_idf, sem_tokens)
                    # 漏掉的词越常见（miss_ratio 越小），封顶越低。
                    score = min(score, 0.4 + 0.25 * miss_ratio)
            elif head_idf and self._has_unmatched_semantic(sem_tokens, matched_head_ids):
                # 查询里有语义词在链图里根本没建链首（"装饰器"没有对应链首）：
                # 这篇笔记只覆盖了查询的一部分，不能拿满分。
                # 封顶按"命中的链首有多常见"分档：命中 Python（136 篇）封 0.7，
                # 命中 zernike（3 篇）封 0.9——稀有词本身就说明相关。
                # 注意：这里不能只在"单链首命中"时生效。查询"Python 装饰器"
                # 时，一篇笔记同时挂 Python 和 Python编程 两个链首，但它们
                # 对应的是同一个语义词，"装饰器"仍然没被覆盖。
                # 按"每个已命中语义词命中的最强链首"分档，取最弱的那个：
                # 查询"Python 装饰器"时，"python" 同时命中 Python（常见）和
                # Python编程（稀有），但这两个链首都只对应"python"这一个词，
                # 取最强（Python编程）会高估。这里按 token 分组，每个 token
                # 只算一次，再取所有 token 里最弱的——一篇笔记挂了常见词和
                # 稀有词，它对查询的贡献只相当于那个常见词。
                per_token_best: list[int] = []
                for tok in {t.strip().lower() for t in sem_tokens if t and t.strip()}:
                    hit_ids = self._heads_matching_token(tok, matched_head_ids)
                    if not hit_ids:
                        for i in range(len(tok) - 1):
                            hit_ids |= self._heads_matching_token(tok[i:i + 2], matched_head_ids)
                    hit_ids &= shared_ids
                    if hit_ids:
                        per_token_best.append(max(head_idf.get(hid, 0) for hid in hit_ids))
                weakest = min(per_token_best) if per_token_best else 0
                score = min(score, 0.7 + 0.2 * (weakest / 1000.0))
            score = min(score, 1.0)
            # 记忆应用层（Phase 3）：按历史使用效用微调召回分。
            # 样本不足恒为 1.0；样本够时用过的抬升、反复注入却总被忽略的降权。
            try:
                import cortexia_memory_usage as _mem_usage

                score = min(score * _mem_usage.recall_weight(tid), 1.0)
            except Exception:
                pass
            scored[tid] = {
                "tail_id": tid,
                "tail": self.tails[tid],
                "score": score,
                "shared_heads": shared,
                "total_active_heads": len(matched_head_ids),
                "coverage": round(coverage, 4),
                "idf_coverage": round(idf_coverage, 4),
                "precision": round(precision, 4),
                "matched_keywords": [self.heads[hid].keyword for hid in shared_ids],
                "matched_head_ids": list(shared_ids),
                "matched_dimensions": sorted({
                    self.heads[hid].dimension for hid in shared_ids
                }),
                "via_gravity": False,
            }

        # 3. 引力扩散：高分链尾的引力邻居按比例折算分数
        if diffuse and scored:
            self._diffuse_by_gravity(scored, matched_head_ids, token_count)

        # 4. 过滤 + 排序：分数优先；同分时命中链首多的优先；再同分按时间降序
        results = [r for r in scored.values() if r["score"] >= min_confidence]
        results.sort(
            key=lambda x: (x["score"], x["shared_heads"], x["tail"].created_at or ""),
            reverse=True
        )
        for r in results:
            r["score"] = round(r["score"], 4)

        final = results[:top_k]
        # LLM 重排：粗排负责找得到，LLM 负责排得准
        if query_text:
            reranked = self._llm_rerank_results(query_text, results)
            if reranked is not None:
                final = reranked[:top_k]
        return final

    def _llm_rerank_results(self, query_text: str, results: list[dict]) -> list[dict] | None:
        """用 LLM 对召回候选按查询相关度重排。未启用/失败返回 None。"""
        if not query_text or len(results) <= 1:
            return None
        try:
            import cortexia_llm_ops as llm_ops

            if not llm_ops.enabled():
                return None
        except Exception:
            return None

        pool = results[: max(30, 10)]
        items = []
        for i, r in enumerate(pool):
            tail = r["tail"]
            items.append({
                "id": i,
                "title": tail.title or "",
                "summary": (tail.summary or "")[:200],
                "heads": r.get("matched_keywords", []),
            })
        system = (
            "你是记忆检索排序器。根据用户当前查询，把候选记忆按相关度从高到低排序。"
            "只输出 JSON：{\"order\": [候选编号, ...]}。"
            "要求：按真实语义相关度排序；order 包含每个编号且不重复；只输出 JSON。"
        )
        data = llm_ops.call_operation_json(
            "chain.rerank", system,
            json.dumps({"query": query_text, "candidates": items}, ensure_ascii=False),
        )
        if not isinstance(data, dict):
            return None
        order = data.get("order")
        if not isinstance(order, list):
            return None

        seen: set[int] = set()
        reranked: list[dict] = []
        for raw in order:
            try:
                idx = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(pool) and idx not in seen:
                seen.add(idx)
                reranked.append(pool[idx])
        if not reranked:
            return None
        for i, r in enumerate(pool):
            if i not in seen:
                reranked.append(r)
        return reranked

    def _diffuse_by_gravity(self, scored: dict[str, dict],
                            matched_head_ids: set[str], token_count: int):
        """把直接命中链尾的引力邻居按折算分数加入候选。

        引力权重 = 共享链首数（+ 脉线），折算分数 = 种子分数 * 引力权重 / 种子链首数
        * GRAVITY_DIFFUSION_FACTOR，并封顶 GRAVITY_DIFFUSION_CAP。
        已经有直接命中的链尾不会被扩散覆盖；每个邻居只取最高的一次折算。
        """
        seeds = sorted(scored.values(), key=lambda r: -r["score"])[:GRAVITY_DIFFUSION_SEEDS]
        best: dict[str, float] = {}
        for seed in seeds:
            seed_tid = seed["tail_id"]
            seed_score = seed["score"]
            seed_heads = max(len([h for h in self.tail_heads.get(seed_tid, ())
                                  if not self.is_hub(h)]), 1)
            neighbors = [
                (tid, w) for tid, w in self._gravity_neighbors(seed_tid)
                if w >= GRAVITY_DIFFUSION_MIN_SHARED
            ][:GRAVITY_DIFFUSION_TOP_NEIGHBORS]
            for other_tid, weight in neighbors:
                if other_tid in scored:
                    continue
                diffused = min(
                    seed_score * (weight / seed_heads) * GRAVITY_DIFFUSION_FACTOR,
                    GRAVITY_DIFFUSION_CAP,
                )
                if diffused > best.get(other_tid, 0.0):
                    best[other_tid] = diffused
        for other_tid, diffused in best.items():
            other_heads = self.tail_heads.get(other_tid, set())
            shared_ids = matched_head_ids & other_heads
            scored[other_tid] = {
                "tail_id": other_tid,
                "tail": self.tails[other_tid],
                "score": diffused,
                "shared_heads": len(shared_ids),
                "total_active_heads": len(matched_head_ids),
                "coverage": round(len(shared_ids) / token_count, 4),
                "precision": round(len(shared_ids) / max(len(other_heads), 1), 4),
                "matched_keywords": [self.heads[hid].keyword for hid in shared_ids],
                "matched_head_ids": list(shared_ids),
                "matched_dimensions": sorted({
                    self.heads[hid].dimension for hid in shared_ids
                }),
                "via_gravity": True,
            }

    def cluster_titles(self, text: str, per_hub: int = HUB_CONTEXT_MAX,
                       exclude: set[str] | None = None) -> list[str]:
        """返回与文本线索同簇的链尾标题，供"同簇提示"注入。

        粗簇只能说明"属于同一个生活面"，不能说明哪条最相关，所以这里不打分、
        不冒充召回结果，只把成员标题列出来，让主模型自己联想和追问。
        """
        if not text or not self.heads:
            return []
        try:
            from cortexia_hubs import classify_query
        except Exception:  # noqa: BLE001 - 分类器缺失时退化为不提示
            return []
        hub_keywords = classify_query(text)
        if not hub_keywords:
            return []
        by_kw = {h.keyword: hid for hid, h in self.heads.items()
                 if h.kind == "hub"}
        exclude = exclude or set()
        titles: list[str] = []
        seen: set[str] = set()
        for name in hub_keywords:
            hid = by_kw.get(f"簇:{name}")
            if not hid:
                continue
            members = [tid for tid in self.head_to_tail.get(hid, ())
                       if tid in self.tails and tid not in exclude]
            members.sort(key=lambda tid: self.tails[tid].created_at or "",
                         reverse=True)
            for tid in members[:per_hub]:
                title = self.tails[tid].title
                if title in seen:
                    continue
                seen.add(title)
                titles.append(title)
        return titles

    def cluster_context(self, text: str,
                        exclude: set[str] | None = None) -> str:
        """把同簇成员渲染成上下文块。没有命中任何簇时返回空串。"""
        titles = self.cluster_titles(text, exclude=exclude)
        if not titles:
            return ""
        lines = ["同簇记忆（按生活面归类，只供联想，不代表精确匹配）："]
        lines.extend(f"- {title}" for title in titles)
        return "\n".join(lines)

    def _token_matches_any_head(self, token: str,
                                matched_head_ids: set[str]) -> bool:
        """判断某个 token 是否能匹配到 matched_head_ids 里的任一链首。

        与 _match_heads 的匹配规则保持一致：精确 / 别名 / 语义锚定子串。
        """
        tok = token.strip().lower()
        if not tok:
            return False
        for hid in matched_head_ids:
            h = self.heads.get(hid)
            if h is None:
                continue
            hk = h.keyword.lower()
            if hk == tok:
                return True
            if any(a.lower() == tok for a in h.aliases):
                return True
            if self._substring_anchored(hk, tok):
                return True
        return False

    def _heads_matching_token(self, token: str,
                              matched_head_ids: set[str]) -> set[str]:
        """返回某个 token 命中的全部链首 id（规则同 _token_matches_any_head）。

        IDF 加权覆盖率需要知道一个 token 命中了哪些链首，而不只是"有没有命中"。
        """
        tok = token.strip().lower()
        if not tok:
            return set()
        out: set[str] = set()
        for hid in matched_head_ids:
            h = self.heads.get(hid)
            if h is None:
                continue
            hk = h.keyword.lower()
            if hk == tok or any(a.lower() == tok for a in h.aliases):
                out.add(hid)
            elif self._substring_anchored(hk, tok):
                out.add(hid)
        return out

    def _idf_miss_ratio(self, matched_head_ids: set[str], shared_ids: set[str],
                        head_idf: dict[str, int], sem_tokens: list[str]) -> float:
        """漏掉的语义词有多稀有：0 = 漏掉的都是常见词，1 = 漏掉了最稀有的词。

        查询"Python 装饰器"时，只挂 Python（136 篇）的笔记漏掉"装饰器"，
        漏掉的是稀有词 → 接近 1，降权轻；只挂 装饰器 的笔记漏掉 Python，
        漏掉的是常见词 → 接近 0，降权狠。
        """
        missed: list[int] = []
        for tok in set(sem_tokens):
            hit_ids = self._heads_matching_token(tok, matched_head_ids)
            if not hit_ids:
                for i in range(len(tok) - 1):
                    hit_ids |= self._heads_matching_token(tok[i:i + 2], matched_head_ids)
            if not hit_ids:
                # 这个语义词在链图里根本没有链首（"装饰器"没建链首）：
                # 漏掉它说明这篇笔记缺了一整块语义，按最稀有处理。
                missed.append(1000)
            elif not (hit_ids & shared_ids):
                missed.append(max(head_idf.get(hid, 0) for hid in hit_ids))
        if not missed:
            return 1.0
        return min(max(missed) / 1000.0, 1.0)

    def _has_unmatched_semantic(self, sem_tokens: list[str],
                                matched_head_ids: set[str]) -> bool:
        """查询里是否有语义词在链图里完全找不到对应链首。"""
        for tok in set(sem_tokens):
            if self._heads_matching_token(tok, matched_head_ids):
                continue
            if any(self._heads_matching_token(tok[i:i + 2], matched_head_ids)
                   for i in range(len(tok) - 1)):
                continue
            return True
        return False

    def _gravity_neighbors(self, tail_id: str) -> list[tuple[str, float]]:
        """返回某链尾的引力邻居 [(other_tail_id, weight), ...]，按权重降序。

        用倒排索引 head_to_tail 现算：与 tail_id 共享链首的链尾就是引力邻居，
        共享链首数就是引力权重。不遍历全量 gravity 缓存（3 万条边时太慢）。
        """
        counts: dict[str, int] = {}
        for hid in self.tail_heads.get(tail_id, ()):
            if self.is_hub(hid):
                continue
            for other in self.head_to_tail.get(hid, ()):
                if other != tail_id:
                    counts[other] = counts.get(other, 0) + 1
        # 叠加脉线
        for (a, b), count in self.pulse_lines.items():
            if a == tail_id:
                counts[b] = counts.get(b, 0) + count
            elif b == tail_id:
                counts[a] = counts.get(a, 0) + count
        neighbors = [(tid, w) for tid, w in counts.items() if tid in self.tails]
        neighbors.sort(key=lambda x: -x[1])
        return neighbors

    def _substring_anchored(self, head_kw: str, token: str) -> bool:
        """判断 token 与链首的子串匹配是否"语义锚定"。

        规则（三条同时满足才放行）：
          1. 两边都 >= 2 字符；纯 ASCII 的 2 字串仍要求 >= 3（避免 mqtt 命中 Qt）
          2. 一方是另一方的子串
          3. 较短方覆盖较长方的比例 >= RECALL_SUBSTRING_ANCHOR

        第 3 条是这次加的核心：查询"召回机制"里的"机制"能子串命中
        "情感失控与防御机制"，但"机制"只占该链首 2/8，不算相关。
        链首比 token 短时（"减脂"命中"减脂餐"）比例恒为 1，照常放行。
        """
        hk = head_kw.lower()
        tok = token.lower()
        if len(hk) < 2 or len(tok) < 2:
            return False
        if len(hk) < 3 and hk.isascii():
            return False
        if len(tok) < 3 and tok.isascii():
            return False
        if hk not in tok and tok not in hk:
            return False
        shorter, longer = (hk, tok) if len(hk) <= len(tok) else (tok, hk)
        return len(shorter) / len(longer) >= RECALL_SUBSTRING_ANCHOR

    def _match_heads(self, keywords: list[str],
                     dimensions: list[str] | None = None,
                     include_explicit_only: bool = False,
                     expand_aliases: bool = True) -> set[str]:
        """将输入关键词匹配到现存链首。返回匹配到的 head_id 集合。

        dimensions 不为 None 时只匹配这些维度；include_explicit_only 为 False
        时跳过 recall_policy=explicit_only 的链首。

        匹配优先级：精确匹配 > 别名匹配 > 子串匹配。子串匹配见
        _substring_anchored：长 token 里的碎片不再命中无关长链首。
        """
        kw_lower = {k.strip().lower() for k in keywords if k.strip()}
        dim_set = set(dimensions) if dimensions else None
        matched = set()

        # 别名展开：把查询 token 按链首别名换成正式关键词
        expanded = set(kw_lower)
        if expand_aliases:
            for h in self.heads.values():
                for alias in h.aliases:
                    if alias.lower() in kw_lower:
                        expanded.add(h.keyword.lower())

        for hid, h in self.heads.items():
            if dim_set is not None and h.dimension not in dim_set:
                continue
            if not include_explicit_only and h.recall_policy == "explicit_only":
                continue
            hk_lower = h.keyword.lower()
            # 精确匹配
            if hk_lower in expanded:
                matched.add(hid)
                continue
            # 别名匹配（受 expand_aliases 控制）
            if expand_aliases and any(alias.lower() in kw_lower for alias in h.aliases):
                matched.add(hid)
                continue
            # 子串匹配（语义锚定）
            for kw in expanded:
                if self._substring_anchored(hk_lower, kw):
                    matched.add(hid)
                    break

        return matched

    # ═══════════════════════════════════════════════════════════════════════
    # 脉线
    # ═══════════════════════════════════════════════════════════════════════

    def add_pulse(self, tail_a_id: str, tail_b_id: str):
        """在两个链尾之间添加/加固脉线。

        当同一会话中引用了旧链尾，且结束生成新链尾时调用。
        增加两者之间的引力。
        """
        if tail_a_id not in self.tails or tail_b_id not in self.tails:
            return
        if tail_a_id == tail_b_id:
            return

        key = _keyed(tail_a_id, tail_b_id)
        self.pulse_lines[key] = self.pulse_lines.get(key, 0) + 1

        # 更新引力
        self._recompute_gravity_for(tail_a_id)
        self.mark_dirty("cache")
        self.save()

    # ═══════════════════════════════════════════════════════════════════════
    # 查询
    # ═══════════════════════════════════════════════════════════════════════

    def get_heads_for_tail(self, tail_id: str,
                           include_hubs: bool = False) -> list[ChainHead]:
        """获取连接到指定链尾的所有链首。默认不返回 hub（语境节点不是关键词）。"""
        return [self.heads[hid] for hid in self.tail_heads.get(tail_id, set())
                if hid in self.heads
                and (include_hubs or self.heads[hid].kind != "hub")]

    def get_tails_for_head(self, head_id: str) -> list[ChainTail]:
        """获取连接到指定链首的所有链尾。"""
        return [self.tails[tid] for tid in self.head_to_tail.get(head_id, set())
                if tid in self.tails]

    def activation(self, text: str,
                   include_explicit_only: bool = False) -> dict[str, float]:
        """把一段文本映射成链首上的激活分布（概率单纯形，和为 1）。

        每个命中链首按 IDF 加权：挂载链尾越少的链首越稀有、权重越大。
        返回 {head_id: 权重}；没有任何命中时返回空 dict。
        """
        from cortexia_note_search import query_tokens
        tokens = query_tokens(text)
        if not tokens:
            return {}
        matched = self._match_heads(
            tokens, include_explicit_only=include_explicit_only)
        if not matched:
            # 整词都没命中时拆二元组再试一次：追问里常有"多头注意力"
            # 这种链图没建链首的复合词，但"注意"能命中"注意力机制"。
            # 这是预召回能跟上追问而不只是跟住首句的关键。
            bigrams = {t[i:i + 2] for t in tokens for i in range(len(t) - 1)}
            if bigrams:
                matched = self._match_heads(
                    list(bigrams), include_explicit_only=include_explicit_only)
        if not matched:
            return {}
        total_tails = max(len(self.tails), 1)
        raw = {
            hid: math.log(1.0 + total_tails
                          / max(len(self.head_to_tail.get(hid, ())), 1))
            for hid in matched
        }
        norm = sum(raw.values())
        if norm <= 0:
            return {}
        return {hid: w / norm for hid, w in raw.items()}

    def _diffuse_activation(self, act: dict[str, float],
                            factor: float = 0.5) -> dict[str, float]:
        """沿相关度把激活铺到相邻链首：每个链首分 factor 的权重给邻居。

        没有相关度缓存的链首保留自己的全部权重，所以孤立链首不会被稀释掉。
        """
        spread: dict[str, float] = {}
        for hid, w in act.items():
            neighbors = self._relevance_neighbors(hid)
            if not neighbors:
                spread[hid] = spread.get(hid, 0.0) + w
                continue
            spread[hid] = spread.get(hid, 0.0) + w * (1.0 - factor)
            neighbor_total = sum(nw for _, nw in neighbors) or 1.0
            for nid, nw in neighbors:
                spread[nid] = spread.get(nid, 0.0) + w * factor * (nw / neighbor_total)
        return spread

    def _relevance_neighbors(self, head_id: str) -> list[tuple[str, float]]:
        """返回某链首的相关度邻居 [(head_id, weight), ...]，按权重降序。"""
        out: list[tuple[str, float]] = []
        for (a, b), w in self.relevance.items():
            if a == head_id and b in self.heads:
                out.append((b, w))
            elif b == head_id and a in self.heads:
                out.append((a, w))
        out.sort(key=lambda x: -x[1])
        return out

    def pre_recall(self, act: dict[str, float],
                   top_k: int = 5,
                   include_notes: bool = True) -> list[dict]:
        """从激活分布预召回链尾：链尾得分 = 它挂的链首激活权重之和。

        与 recall() 的区别：这里不要求查询词精确命中，激活已经沿相关度
        扩散过，所以能捞到"语境上相关但没被提到"的链尾——这就是预召回。
        """
        if not act:
            return []
        scored: list[dict] = []
        for tid, head_ids in self.tail_heads.items():
            tail = self.tails.get(tid)
            if tail is None:
                continue
            if tail.is_note and not include_notes:
                continue
            hit = [hid for hid in head_ids if hid in act]
            if not hit:
                continue
            score = sum(act[hid] for hid in hit)
            scored.append({
                "tail_id": tid,
                "tail": tail,
                "score": score,
                "matched_keywords": [self.heads[hid].keyword for hid in hit
                                     if hid in self.heads],
            })
        scored.sort(key=lambda x: (x["score"], x["tail"].created_at or ""),
                    reverse=True)
        return scored[:top_k]

    def get_gravity_between(self, a_id: str, b_id: str) -> float:
        """获取两链尾之间的引力。"""
        return self.gravity.get(_keyed(a_id, b_id), 0.0)

    def get_relevance_between(self, a_id: str, b_id: str) -> float:
        """获取两链首之间的相关度。"""
        return self.relevance.get(_keyed(a_id, b_id), 0.0)

    def get_top_tails(self, top_k: int = 10,
                      include_notes: bool = False) -> list[dict]:
        """获取链首连接数最多的链尾（最活跃项目）。

        默认排除知识笔记链尾：1500+ 篇笔记的链首数接近，会把会话链尾挤掉。
        """
        stats = []
        for tid, hs in self.tail_heads.items():
            tail = self.tails[tid]
            if tail.is_note and not include_notes:
                continue
            stats.append({"tail_id": tid, "title": tail.title,
                          "head_count": len(hs),
                          "created_at": tail.created_at})
        stats.sort(key=lambda x: (-x["head_count"], x["created_at"]))
        return stats[:top_k]

    def get_top_heads(self, top_k: int = 10,
                      dimension: str | None = None) -> list[dict]:
        """获取链尾连接数最多的链首（最常用关键词）。"""
        stats = []
        for hid, ts in self.head_to_tail.items():
            # 删除链首后可能残留空的/悬空的边键，跳过，别让统计整段崩掉
            head = self.heads.get(hid)
            if head is None or not ts:
                continue
            if dimension is not None and head.dimension != dimension:
                continue
            stats.append({"head_id": hid, "keyword": head.keyword,
                          "dimension": head.dimension,
                          "recall_policy": head.recall_policy,
                          "tail_count": len(ts)})
        stats.sort(key=lambda x: -x["tail_count"])
        return stats[:top_k]

    # ═══════════════════════════════════════════════════════════════════════
    # 知识笔记链尾
    # ═══════════════════════════════════════════════════════════════════════

    def get_note_tail(self, rel_path: str) -> Optional[str]:
        """按笔记相对路径查找已有笔记链尾的 tail_id。"""
        session_id = NOTE_SESSION_PREFIX + rel_path.replace("\\", "/")
        for tid, tail in self.tails.items():
            if tail.session_id == session_id:
                return tid
        return None

    def note_tails(self) -> dict[str, ChainTail]:
        """所有笔记链尾，key 为 tail_id。"""
        return {tid: t for tid, t in self.tails.items() if t.is_note}

    def remove_tail(self, tail_id: str) -> bool:
        """删除链尾及其所有 H→T 边、引力/相关度/脉线。返回是否删除。"""
        if tail_id not in self.tails:
            return False
        for hid in self.tail_heads.pop(tail_id, set()):
            self.head_to_tail.get(hid, set()).discard(tail_id)
        del self.tails[tail_id]
        for key in [k for k in self.gravity if tail_id in k]:
            del self.gravity[key]
        for key in [k for k in self.pulse_lines if tail_id in k]:
            del self.pulse_lines[key]
        self.mark_dirty("tails", "edges", "cache")
        return True

    def read_tail_content(self, tail_id: str, max_chars: int = 0) -> str:
        """读取链尾正文。

        会话链尾直接返回 content；笔记链尾按 source_path 从磁盘读取。
        max_chars > 0 时截断。
        """
        tail = self.tails.get(tail_id)
        if tail is None:
            return ""
        if tail.content:
            text = tail.content
        elif tail.source_path:
            path = Path(tail.source_path)
            if not path.is_absolute():
                path = self.data_dir.parent.parent / path
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""
        else:
            return ""
        return text[:max_chars] if max_chars > 0 else text

    # ═══════════════════════════════════════════════════════════════════════
    # 维度
    # ═══════════════════════════════════════════════════════════════════════

    def set_head_dimension(self, head_id: str, dimension: str,
                           recall_policy: str | None = None) -> bool:
        """修改链首的维度（可选同时改召回策略）。返回是否成功。"""
        head = self.heads.get(head_id)
        if head is None:
            return False
        head.dimension = normalize_dimension(dimension)
        if recall_policy is not None:
            head.recall_policy = normalize_recall_policy(recall_policy, head.dimension)
        elif head.recall_policy == DEFAULT_RECALL_POLICY and default_recall_policy(head.dimension) != DEFAULT_RECALL_POLICY:
            # 维度默认策略更严格时，跟随维度默认值
            head.recall_policy = default_recall_policy(head.dimension)
        head.updated_at = _now()
        self.mark_dirty("heads")
        return True

    def set_head_aliases(self, head_id: str, aliases: list[str]) -> bool:
        """设置链首别名（整体替换）。返回是否成功。"""
        head = self.heads.get(head_id)
        if head is None:
            return False
        head.aliases = [a.strip() for a in aliases if a and a.strip()]
        head.updated_at = _now()
        self.mark_dirty("heads")
        return True

    def dimension_stats(self) -> dict:
        """按维度统计链首数、链尾数、边数。

        链尾可以挂在多个维度上，所以各维度链尾数之和可能大于链尾总数。
        """
        result = {
            dim: {"name": name, "heads": 0, "tails": 0, "edges": 0,
                  "explicit_only_heads": 0}
            for dim, name in DIMENSIONS.items()
        }
        tails_by_dim: dict[str, set[str]] = {dim: set() for dim in DIMENSIONS}
        for hid, head in self.heads.items():
            bucket = result[head.dimension]
            bucket["heads"] += 1
            if head.recall_policy == "explicit_only":
                bucket["explicit_only_heads"] += 1
            tail_ids = self.head_to_tail.get(hid, set())
            bucket["edges"] += len(tail_ids)
            tails_by_dim[head.dimension] |= tail_ids
        for dim, tail_ids in tails_by_dim.items():
            result[dim]["tails"] = len(tail_ids)
        return result

    def get_heads_by_dimension(self, dimension: str) -> list[ChainHead]:
        """获取某维度下的全部链首。"""
        dim = normalize_dimension(dimension)
        return [h for h in self.heads.values() if h.dimension == dim]

    # ═══════════════════════════════════════════════════════════════════════
    # 统计
    # ═══════════════════════════════════════════════════════════════════════

    def stats(self) -> dict:
        """链图统计信息。hub 单独计数，不计入关键词链首。"""
        n_hubs = len(self.hub_head_ids())
        n_heads = len(self.heads) - n_hubs
        n_tails = len(self.tails)
        n_note_tails = sum(1 for t in self.tails.values() if t.is_note)
        n_edges = sum(len(ts) for hid, ts in self.head_to_tail.items()
                      if not self.is_hub(hid))
        n_hub_edges = sum(len(ts) for hid, ts in self.head_to_tail.items()
                          if self.is_hub(hid))
        return {
            "heads_count": n_heads,
            "hubs_count": n_hubs,
            "hub_edges": n_hub_edges,
            "tails_count": n_tails,
            "note_tails_count": n_note_tails,
            "session_tails_count": n_tails - n_note_tails,
            "edges_count": n_edges,
            "gravity_edges": len(self.gravity),
            "relevance_edges": len(self.relevance),
            "pulse_lines": len(self.pulse_lines),
            "avg_heads_per_tail": round(
                sum(len([h for h in hs if not self.is_hub(h)])
                    for hs in self.tail_heads.values()) / max(n_tails, 1), 2
            ),
            "avg_tails_per_head": round(n_edges / max(n_heads, 1), 2),
            "dimensions": self.dimension_stats(),
        }


# ═══════════════════════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════════════════════

def _keyed(a: str, b: str) -> tuple[str, str]:
    """返回规范化的键 (a <= b)，确保对称性。"""
    return (a, b) if a <= b else (b, a)


def format_recall_result(result: dict, verbose: bool = False) -> str:
    """格式化单条回忆结果为可读字符串。"""
    tail = result["tail"]
    matched = ", ".join(result["matched_keywords"][:3])
    extra = f" (+{len(result['matched_keywords'])-3} more)" if len(result["matched_keywords"]) > 3 else ""
    line = (f"  [{result['score']:.0%}] {tail.title}"
            f"  ← {matched}{extra}")
    if verbose:
        line += f"\n      {tail.summary[:120]}"
    return line


def show_chain(cg: ChainGraph, tail_id: str) -> str:
    """展示指定链尾的完整链信息（用于调试/可视化）。"""
    tail = cg.tails.get(tail_id)
    if not tail:
        return f"链尾 {tail_id} 不存在"
    heads = cg.get_heads_for_tail(tail_id)
    lines = [
        f"═ 链尾: {tail.title} ═",
        f"  Session: {tail.session_id}",
        f"  时间: {tail.created_at}",
        f"  摘要: {tail.summary[:200]}" if tail.summary else "",
        f"  链首 ({len(heads)}):",
    ]
    for h in heads:
        count = len(cg.head_to_tail.get(h.id, set()))
        policy = "" if h.recall_policy == DEFAULT_RECALL_POLICY else f", {h.recall_policy}"
        lines.append(f"    [{count} 链尾] {h.keyword}  ({h.dimension}{policy})")
        # 显示相关链首
        rel_heads = []
        for (a, b), rel in cg.relevance.items():
            other = b if a == h.id else (a if b == h.id else None)
            if other and rel > 0:
                rel_heads.append((cg.heads[other].keyword, int(rel)))
        if rel_heads:
            rel_heads.sort(key=lambda x: -x[1])
            top_rels = [f"{kw}({r})" for kw, r in rel_heads[:3]]
            lines.append(f"      相关链首: {', '.join(top_rels)}")
    # 引力链尾
    grav_tails = []
    for (a, b), g in cg.gravity.items():
        other = b if a == tail_id else (a if b == tail_id else None)
        if other and g > 0:
            grav_tails.append((cg.tails[other].title, int(g)))
    if grav_tails:
        grav_tails.sort(key=lambda x: -x[1])
        lines.append(f"  强引力链尾 ({len(grav_tails)}):")
        for title, g in grav_tails[:5]:
            lines.append(f"    gravity={g}  {title}")

    return "\n".join(filter(None, lines))


# ═══════════════════════════════════════════════════════════════════════════
# CLI 入口（快速测试 / 调试）
# ═══════════════════════════════════════════════════════════════════════════

def cmd_chain(args_list: list[str] = None):
    """cortexia-ai chain 子命令入口。"""
    import argparse
    parser = argparse.ArgumentParser(prog="chain", description="链图管理")
    sub = parser.add_subparsers(dest="cmd")

    p_add = sub.add_parser("add", help="添加项目")
    p_add.add_argument("--keywords", "-k", nargs="+", required=True)
    p_add.add_argument("--session", "-s", default="cli")
    p_add.add_argument("--title", "-t", default="")
    p_add.add_argument("--summary", "-m", default="")
    p_add.add_argument("--dimension", "-d", choices=list(DIMENSIONS), default=DEFAULT_DIMENSION)
    p_add.add_argument("--recall-policy", choices=list(RECALL_POLICIES), default=None)

    p_recall = sub.add_parser("recall", help="根据关键词回忆")
    p_recall.add_argument("keywords", nargs="+")
    p_recall.add_argument("--min-confidence", "-c", type=float, default=0.3)
    p_recall.add_argument("--top-k", "-k", type=int, default=5)
    p_recall.add_argument("--dimension", "-d", choices=list(DIMENSIONS), default=None,
                          help="只在该维度内召回（默认不限）")
    p_recall.add_argument("--include-explicit-only", action="store_true",
                          help="包含 explicit_only 链首（情绪等敏感维度）")

    p_show = sub.add_parser("show", help="展示链尾详情")
    p_show.add_argument("tail_id")

    p_stats = sub.add_parser("stats", help="统计数据")

    p_top = sub.add_parser("top", help="Top 链首/链尾")
    p_top.add_argument("--type", "-t", choices=["heads", "tails"], default="heads")

    p_pulse = sub.add_parser("pulse", help="添加脉线")
    p_pulse.add_argument("tail_a")
    p_pulse.add_argument("tail_b")

    p_rebuild = sub.add_parser("rebuild", help="重建所有引力/相关度缓存")

    args = parser.parse_args(args_list)
    cg = ChainGraph()

    if args.cmd == "add":
        tid = cg.add_project(args.keywords, args.session, args.title, args.summary,
                             dimension=args.dimension,
                             recall_policy=args.recall_policy)
        print(f"✅ 添加成功: {tid}")
        print(show_chain(cg, tid))

    elif args.cmd == "recall":
        results = cg.recall(
            args.keywords, top_k=args.top_k,
            min_confidence=args.min_confidence,
            dimensions=[args.dimension] if args.dimension else None,
            include_explicit_only=args.include_explicit_only,
        )
        if results:
            print(f"  {len(results)} 个相关链尾（score≥{args.min_confidence}）：")
            for r in results:
                print(f"  [{r['score']:.0%}] {r['tail'].title}  — {', '.join(r['matched_keywords'][:4])}")
        else:
            print("  无匹配结果")

    elif args.cmd == "show":
        print(show_chain(cg, args.tail_id))

    elif args.cmd == "stats":
        s = cg.stats()
        print(f"  链首: {s['heads_count']}")
        print(f"  链尾: {s['tails_count']}（笔记 {s['note_tails_count']} / 会话 {s['session_tails_count']}）")
        print(f"  边:   {s['edges_count']}")
        print(f"  引力: {s['gravity_edges']}")
        print(f"  相关: {s['relevance_edges']}")
        print(f"  脉线: {s['pulse_lines']}")
        print(f"  平均每链尾链首数: {s['avg_heads_per_tail']}")
        print(f"  平均每链首链尾数: {s['avg_tails_per_head']}")
        print("")
        print("  维度分布:")
        for dim, info in s["dimensions"].items():
            if info["heads"] == 0 and info["tails"] == 0:
                continue
            extra = f", {info['explicit_only_heads']} 个 explicit_only" if info["explicit_only_heads"] else ""
            print(f"    {info['name']:<14} 链首 {info['heads']:3d}  链尾 {info['tails']:3d}  边 {info['edges']:3d}{extra}")

    elif args.cmd == "top":
        if args.type == "heads":
            for item in cg.get_top_heads(15):
                print(f"  {item['tail_count']:3d} 链尾  ←  {item['keyword']}  [{item['dimension']}]")
        else:
            for item in cg.get_top_tails(15):
                print(f"  {item['head_count']:3d} 链首  →  {item['title']}")

    elif args.cmd == "pulse":
        cg.add_pulse(args.tail_a, args.tail_b)
        print(f"✅ 脉线加固: {args.tail_a} ↔ {args.tail_b}")

    elif args.cmd == "rebuild":
        cg.rebuild_cache()
        print("✅ 引力/相关度已重建")


if __name__ == "__main__":
    cmd_chain(sys.argv[1:] if len(sys.argv) > 1 else ["stats"])
