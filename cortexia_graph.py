# cortexia_graph.py — Graph-based cloud cluster module
#
# Transforms Cortexia from folder-bounded, domain-field-based cloud grouping
# to a graph-based system where cloud clusters emerge from wikilink connections
# and tag relationships, with density/gravity physics models driving retrieval.
#
# Core concepts:
#   - Node density:   ρ(v) = Σw(u,v) / deg(v)
#   - Cloud density:  ρ(C) = Σw(u,v) / |C|²
#   - Cross gravity:  F(C1,C2) = Σw(u,v) / (|C1|·|C2|)
#   - Rings: core (top 20%), inner (20-50%), outer (50-100%) by density rank
#
# Integrates with cortexia-ai.py's graph commands (graph stats/context).

from __future__ import annotations

import glob
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Wikilink helpers
# ---------------------------------------------------------------------------

def extract_wikilinks(text: str) -> list[str]:
    """Extract all [[wikilink]] references from markdown text."""
    return re.findall(r'\[\[([^\]]+)\]\]', text)


def resolve_wikilink(link_name: str, vault_dir: Path) -> Optional[Path]:
    """Resolve a [[Name]] wikilink to an actual file path.

    Obsidian convention: [[Name]] -> Name.md (anywhere in vault).
    Searches across the entire vault for a file with matching stem.
    Returns None if no match found.
    """
    # Strip anchor/fragment suffix (e.g. [[Name#Section]] -> Name)
    base_name = link_name.split("#")[0].split("|")[0].strip()
    # Escape glob meta-characters so rglob doesn't choke on e.g. ** in link text
    safe_name = glob.escape(base_name)

    # First try exact stem match (most common case)
    for md_file in vault_dir.rglob(f"{safe_name}.md"):
        return md_file
    # Fallback: the link might be a prefix or include extra qualifiers
    for md_file in vault_dir.rglob(f"{safe_name}*.md"):
        if md_file.stem == base_name or md_file.stem.startswith(base_name):
            return md_file
    return None


def resolve_wikilinks_batch(link_names: list[str], vault_dir: Path) -> dict[str, Optional[Path]]:
    """Batch resolve multiple wikilinks for performance."""
    # Build a lookup: stem -> full path for all .md files
    stem_map: dict[str, Path] = {}
    for md_file in vault_dir.rglob("*.md"):
        stem = md_file.stem
        if stem not in stem_map:
            stem_map[stem] = md_file
    result = {}
    for name in link_names:
        # Exact match first
        if name in stem_map:
            result[name] = stem_map[name]
        else:
            # Fallback prefix match
            found = False
            for stem, path in stem_map.items():
                if stem.startswith(name) or name.startswith(stem):
                    result[name] = path
                    found = True
                    break
            if not found:
                # 终极后备：name 是 stem 的子串（兼容截断日期前缀的旧格式 [[xxx]]）
                for stem, path in stem_map.items():
                    if name in stem:
                        result[name] = path
                        found = True
                        break
            if not found:
                result[name] = None
    return result


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class NoteNode:
    """A single note node in the graph."""
    path: str                     # relative path from vault root, e.g. "知识/技术/foo.md"
    stem: str                     # filename without extension, e.g. "foo"
    type: str = ""                # note type: 经验/知识/想法/创新/画像/准知识
    tags: list[str] = field(default_factory=list)
    domain: list[str] = field(default_factory=list)
    activation_count: int = 0
    confidence: float = 0.0
    feedback_score: float = 0.0       # 用户反馈累积分（正=优质, 负=有误）
    body_preview: str = ""        # first few hundred chars for keyword matching
    outlinks: list[str] = field(default_factory=list)  # [[wikilinks]] found in body
    decay_factor: float = 1.0     # 时间衰减：1.0=最新, 0.3=最旧


class NoteGraph:
    """Weighted undirected graph of notes for community detection and density."""

    def __init__(self):
        self.nodes: dict[str, NoteNode] = {}         # rel_path -> NoteNode
        self.edges: dict[tuple[str, str], float] = {}  # (a, b) sorted -> weight
        self.tag_index: dict[str, list[str]] = {}     # tag -> [rel_paths]
        self.communities: dict[int, list[str]] = {}   # id -> [rel_paths]
        self._dirty = True

    # ------------------------------------------------------------------
    # Graph building
    # ------------------------------------------------------------------

    def scan_vault(self, vault_dir: Path) -> None:
        """Walk all .md files, parse frontmatter, extract wikilinks."""
        self.nodes.clear()
        self.tag_index.clear()
        self.edges.clear()
        self.communities.clear()

        for md_file in vault_dir.rglob("*.md"):
            try:
                rel = str(md_file.relative_to(vault_dir))
                text = md_file.read_text(encoding="utf-8")[:100000]  # 读足够长以覆盖底部的 [[链接]]
                fm, body = self._parse_simple_frontmatter(text)
                stem = md_file.stem
                tags = self._normalize_list_field(fm, "tags")
                domain = self._normalize_list_field(fm, "domain")
                act = int(fm.get("activation_count", 0))
                conf = float(fm.get("confidence", 0.0))
                outlinks = extract_wikilinks(body)

                # 时间衰减：优先使用 updated_at（最准确），然后 last_reviewed/date、文件名日期、mtime
                _note_date = None
                _ua = fm.get("updated_at", "")
                if isinstance(_ua, str) and len(_ua) >= 10:
                    try: _note_date = datetime.strptime(_ua[:10], "%Y-%m-%d")
                    except: pass
                if not _note_date:
                    _lr = fm.get("last_reviewed") or fm.get("date") or ""
                    if isinstance(_lr, str) and len(_lr) >= 10:
                        try: _note_date = datetime.strptime(_lr[:10], "%Y-%m-%d")
                        except: pass
                if not _note_date:
                    _dm = re.match(r"(\d{4}-\d{2}-\d{2})", stem)
                    if _dm:
                        try: _note_date = datetime.strptime(_dm.group(1), "%Y-%m-%d")
                        except: pass
                if not _note_date:
                    try: _note_date = datetime.fromtimestamp(md_file.stat().st_mtime)
                    except: pass
                _months = 0
                if _note_date:
                    _delta = datetime.now() - _note_date
                    _months = _delta.days / 30.44
                _decay = max(0.3, 1.0 - _months * 0.03)

                node = NoteNode(
                    path=rel, stem=stem,
                    type=fm.get("type", ""),
                    tags=tags, domain=domain,
                    activation_count=act, confidence=conf,
                    body_preview=body[:500],
                    outlinks=outlinks,
                    decay_factor=_decay,
                )
                self.nodes[rel] = node

                # Build tag index
                for t in tags:
                    self.tag_index.setdefault(t, []).append(rel)

            except Exception:
                continue

        self._dirty = True

    def build_edges(self, vault_dir: Optional[Path] = None) -> None:
        """Build weighted edges from wikilinks, tag overlap, and domain overlap."""
        if not self.nodes:
            return

        self.edges.clear()
        paths = list(self.nodes.keys())
        node_list = [self.nodes[p] for p in paths]

        # --- Wikilink edges (weight 0.8) ---
        # Batch resolve all wikilinks for performance
        all_links = set()
        for n in node_list:
            for link in n.outlinks:
                all_links.add(link)
        resolved = resolve_wikilinks_batch(list(all_links), vault_dir) if vault_dir else {}

        for n in node_list:
            for link in n.outlinks:
                target_path = resolved.get(link)
                if target_path:
                    try:
                        tgt_rel = str(target_path.relative_to(vault_dir)) if vault_dir else ""
                    except ValueError:
                        continue
                    if tgt_rel in self.nodes and tgt_rel != n.path:
                        a, b = sorted([n.path, tgt_rel])
                        old = self.edges.get((a, b), 0)
                        self.edges[(a, b)] = min(1.0, old + 0.8)

        # --- Tag co-occurrence edges (weight 0.3) ---
        for tag, members in self.tag_index.items():
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    key = tuple(sorted([a, b]))
                    old = self.edges.get(key, 0)
                    self.edges[key] = min(1.0, old + 0.3)

        # --- Domain co-occurrence edges (weight 0.5, backward compat) ---
        domain_index: dict[str, list[str]] = defaultdict(list)
        for n in node_list:
            for d in n.domain:
                domain_index[d].append(n.path)
        for domain, members in domain_index.items():
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    key = tuple(sorted([a, b]))
                    old = self.edges.get(key, 0)
                    self.edges[key] = min(1.0, old + 0.5)

        self._dirty = True

    # ------------------------------------------------------------------
    # Community detection
    # ------------------------------------------------------------------

    def detect_communities(self) -> dict[int, list[str]]:
        """Detect note communities (clouds) from the weighted graph.

        Uses a simple label-propagation approach for portability (no networkx).
        Falls back to tag-based grouping if graph is very sparse.
        """
        self.communities.clear()
        paths = list(self.nodes.keys())
        if not paths:
            return {}

        # Count total edges to decide if graph is sparse enough to need fallback
        total_possible = len(paths) * (len(paths) - 1) / 2
        edge_count = len(self.edges)
        sparsity = edge_count / total_possible if total_possible > 0 else 0

        if sparsity < 0.005 and self.tag_index:
            # Very sparse graph — fall back to tag-based grouping
            return self._tag_based_communities()

        # Label propagation algorithm
        # Each node starts with its own label; iteratively adopt the most common
        # label among weighted neighbors.
        labels: dict[str, int] = {p: i for i, p in enumerate(paths)}
        neighbor_cache: dict[str, list[str]] = {}

        for p in paths:
            neighbor_cache[p] = self._neighbors(p)

        for _iteration in range(20):
            changed = 0
            for p in paths:
                nbrs = neighbor_cache[p]
                if not nbrs:
                    continue
                # Weighted vote among neighbors
                vote_counts: dict[int, float] = defaultdict(float)
                for nb in nbrs:
                    w = self.edges.get(tuple(sorted([p, nb])), 0.1)
                    vote_counts[labels[nb]] += w
                if not vote_counts:
                    continue
                best_label = max(vote_counts, key=vote_counts.get)
                if labels[p] != best_label:
                    labels[p] = best_label
                    changed += 1
            if changed == 0:
                break

        # Collapse label IDs (they may have gaps after propagation)
        unique_labels = sorted(set(labels.values()))
        label_map = {old: new for new, old in enumerate(unique_labels)}
        remapped = {p: label_map[l] for p, l in labels.items()}

        for p, cid in remapped.items():
            self.communities.setdefault(cid, []).append(p)

        return self.communities

    def _tag_based_communities(self) -> dict[int, list[str]]:
        """Fallback: group notes by shared tags."""
        cid = 0
        # First pass: tags that appear at least twice form their own cloud
        for tag, members in sorted(self.tag_index.items()):
            if len(members) >= 2:
                self.communities[cid] = sorted(members)
                cid += 1
        # Unassigned nodes go to "other"
        assigned = set()
        for members in self.communities.values():
            assigned.update(members)
        unassigned = [p for p in self.nodes if p not in assigned]
        if unassigned:
            self.communities[cid] = sorted(unassigned)
        return self.communities

    # ------------------------------------------------------------------
    # Density calculations
    # ------------------------------------------------------------------

    def node_density(self, note_path: str) -> float:
        """ρ(v) = (Σ w(u,v) / deg(v)) × decay_factor

        decay_factor 基于笔记最后更新距今的月数：
          距今天数越久密度越低，最低保留 30%。
        """
        nbrs = self._neighbors(note_path)
        if not nbrs:
            return 0.0
        total_weight = 0.0
        for nb in nbrs:
            key = tuple(sorted([note_path, nb]))
            total_weight += self.edges.get(key, 0.0)
        base = total_weight / len(nbrs)
        # 应用时间衰减
        node = self.nodes.get(note_path)
        decay = node.decay_factor if node else 1.0
        return base * decay

    def cloud_density(self, community_id: int) -> float:
        """ρ(C) = Σ w(u,v) / |C|²"""
        nodes = self.communities.get(community_id, [])
        if len(nodes) < 2:
            return 0.0
        internal_edges = 0.0
        for i, u in enumerate(nodes):
            for v in nodes[i + 1:]:
                key = tuple(sorted([u, v]))
                internal_edges += self.edges.get(key, 0.0)
        return internal_edges / (len(nodes) ** 2)

    def cross_cloud_gravity(self, c1_id: int, c2_id: int) -> float:
        """F(C1, C2) = Σ w(u,v) / (|C1| × |C2|)"""
        nodes1 = self.communities.get(c1_id, [])
        nodes2 = self.communities.get(c2_id, [])
        if not nodes1 or not nodes2:
            return 0.0
        cross_edges = 0.0
        for u in nodes1:
            for v in nodes2:
                key = tuple(sorted([u, v]))
                cross_edges += self.edges.get(key, 0.0)
        return cross_edges / (len(nodes1) * len(nodes2))

    # ------------------------------------------------------------------
    # Ring assignment
    # ------------------------------------------------------------------

    def assign_rings(self, community_id: int) -> tuple[list[str], list[str], list[str], list[str]]:
        """Assign nodes to rings based on density thresholds (not hard percentages).

        Uses adaptive thresholds to better reflect the physics metaphor:
        - Core:  density >= 0.5  OR  top 10% (whichever is stricter)
        - Inner: density >= 0.2
        - Outer: density >= 0.05
        - Diffuse: density < 0.05  (no meaningful cluster structure)

        Returns (core, inner, outer, diffuse).
        """
        nodes = self.communities.get(community_id, [])
        scored = [(self.node_density(n), n) for n in nodes]
        scored.sort(key=lambda x: (-x[0], x[1]))
        n = len(scored)
        if n == 0:
            return [], [], [], []

        core, inner, outer, diffuse = [], [], [], []
        top10_cut = max(1, n // 10)

        for i, (d, p) in enumerate(scored):
            if d >= 0.5 or (i < top10_cut and d > 0):
                core.append(p)
            elif d >= 0.2:
                inner.append(p)
            elif d >= 0.05:
                outer.append(p)
            else:
                diffuse.append(p)

        # At least one node must be in core if the community exists
        if not core and scored:
            core = [scored[0][1]]

        return core, inner, outer, diffuse

    # ------------------------------------------------------------------
    # Tag cloud formation
    # ------------------------------------------------------------------

    def build_tag_clouds(self) -> dict[str, dict]:
        """Build supplementary tag-based clouds.

        Returns dict of tag -> {
            "nodes": [rel_paths],
            "density": float  (subgraph density within tag members)
        }
        """
        tag_clouds: dict[str, dict] = {}
        for tag, members in self.tag_index.items():
            if len(members) < 2:
                continue
            # Calculate density within this tag subgraph
            member_set = set(members)
            internal_edges = 0.0
            pair_count = len(members) * (len(members) - 1) / 2
            if pair_count > 0:
                for u in members:
                    for v in members:
                        if u < v:
                            key = tuple(sorted([u, v]))
                            internal_edges += self.edges.get(key, 0.0)
                density = internal_edges / pair_count if pair_count > 0 else 0.0
            else:
                density = 0.0
            tag_clouds[tag] = {
                "nodes": members,
                "density": round(density, 4),
            }
        return tag_clouds

    # ------------------------------------------------------------------
    # Hebbian update on graph edges
    # ------------------------------------------------------------------

    def hebbian_update(self, path_a: str, path_b: str, reinforce: bool = True) -> None:
        """Hebbian link weight update on a specific node pair.

        reinforce=True:  w += 0.1 * (1 - w)  — stronger links grow slower
        reinforce=False: w *= 0.95           — decay
        """
        if path_a not in self.nodes or path_b not in self.nodes:
            return
        key = tuple(sorted([path_a, path_b]))
        old = self.edges.get(key, 0.0)
        if reinforce:
            new = min(1.0, old + 0.1 * (1.0 - old))
        else:
            new = old * 0.95
        if new > 0.01:
            self.edges[key] = new
        elif key in self.edges:
            del self.edges[key]

    def hebbian_batch_update(self, pairs: list[tuple[str, str, bool]]) -> None:
        """Batch Hebbian updates."""
        for a, b, reinforce in pairs:
            self.hebbian_update(a, b, reinforce)

    # ------------------------------------------------------------------
    # Feedback reinforcement — user says "good" or "wrong"
    # ------------------------------------------------------------------

    def apply_feedback(self, paths: list[str], sentiment: int, confidence: float = 0.8) -> dict:
        """Reinforce or decay nodes and their mutual edges based on user feedback.

        Args:
            paths: list of note rel_paths that contributed to the answer
            sentiment: +1 (positive) / -1 (negative)
            confidence: 0~1 how sure the detector is

        Returns:
            { "nodes_affected": int, "edges_affected": int,
              "avg_delta": float, "sentiment": sentiment }
        """
        if not paths or sentiment not in (-1, 1):
            return {"nodes_affected": 0, "edges_affected": 0, "avg_delta": 0.0, "sentiment": sentiment}

        delta = sentiment * confidence * 0.3          # ±0.3 max per node
        edge_delta = sentiment * confidence * 0.15    # edges get half amplitude
        n_affected = 0
        e_affected = 0

        for path in paths:
            if path not in self.nodes:
                continue
            node = self.nodes[path]
            old = node.feedback_score
            node.feedback_score = max(-5.0, min(5.0, old + delta * 10))  # accumulate
            # Also adjust node_density indirectly via decay_factor
            # (density formulas use decay_factor — feedback makes it "fresher")
            if sentiment > 0:
                node.decay_factor = min(1.0, node.decay_factor + confidence * 0.05)
            else:
                node.decay_factor = max(0.3, node.decay_factor - confidence * 0.05)
            n_affected += 1

        # Strengthen/weaken edges between used notes (co-occurrence reinforcement)
        for i, a in enumerate(paths):
            for b in paths[i + 1:]:
                key = tuple(sorted([a, b]))
                if a not in self.nodes or b not in self.nodes:
                    continue
                old = self.edges.get(key, 0.0)
                if sentiment > 0:
                    new = min(1.0, old + edge_delta * (1.0 - old))
                else:
                    new = old * (1.0 - abs(edge_delta))
                if new > 0.01:
                    self.edges[key] = new
                elif key in self.edges:
                    del self.edges[key]
                e_affected += 1

        return {
            "nodes_affected": n_affected,
            "edges_affected": e_affected,
            "avg_delta": round(delta, 3),
            "sentiment": sentiment,
        }

    def aggregate_feedback_score(self, path: str) -> float:
        """Get the effective feedback score for a note (used in retrieval scoring)."""
        if path not in self.nodes:
            return 0.0
        return self.nodes[path].feedback_score

    # ------------------------------------------------------------------
    # Cloud naming
    # ------------------------------------------------------------------

    def name_community(self, community_id: int) -> str:
        """Generate a human-readable name for a community cloud.

        Uses the highest-density node's stem as the name,
        or the most common tag among members.
        """
        nodes = self.communities.get(community_id, [])
        if not nodes:
            return "未分类"
        # Find highest-density node
        best_node = max(nodes, key=lambda p: self.node_density(p))
        return self.nodes[best_node].stem if best_node in self.nodes else "未分类"

    # ------------------------------------------------------------------
    # Import / export
    # ------------------------------------------------------------------

    def to_json(self, path: Path) -> None:
        """Serialize graph state to JSON for caching."""
        data = {
            "nodes": {p: {"stem": n.stem, "type": n.type, "tags": n.tags,
                          "domain": n.domain, "activation_count": n.activation_count}
                      for p, n in self.nodes.items()},
            "edges": {f"{a}||{b}": w for (a, b), w in self.edges.items()},
            "communities": {str(cid): nodes for cid, nodes in self.communities.items()},
            "tag_index": {t: paths for t, paths in self.tag_index.items()},
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def from_json(self, path: Path) -> bool:
        """Load graph state from JSON cache. Returns True on success."""
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.nodes = {}
            for p, nd in data.get("nodes", {}).items():
                node = NoteNode(path=p, stem=nd["stem"], type=nd.get("type", ""),
                                tags=nd.get("tags", []), domain=nd.get("domain", []),
                                activation_count=nd.get("activation_count", 0))
                self.nodes[p] = node
            self.edges = {}
            for key_str, w in data.get("edges", {}).items():
                a, b = key_str.split("||", 1)
                self.edges[(a, b)] = w
            self.communities = {int(cid): nodes for cid, nodes in data.get("communities", {}).items()}
            self.tag_index = data.get("tag_index", {})
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _neighbors(self, note_path: str) -> list[str]:
        """Get all neighbors of a node in the graph."""
        result = []
        for a, b in self.edges:
            if a == note_path:
                result.append(b)
            elif b == note_path:
                result.append(a)
        return result

    @staticmethod
    def _parse_simple_frontmatter(text: str) -> tuple[dict, str]:
        """Minimal frontmatter parser matching cortexia-ai.py's style."""
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return {}, text
        yaml_lines = []
        start = 1
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
            yaml_lines.append(lines[i])
        body = "\n".join(lines[start:])
        fm = {}
        for line in yaml_lines:
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if value.startswith("[") and value.endswith("]"):
                items = [item.strip().strip('"').strip("'")
                         for item in value[1:-1].split(",") if item.strip()]
                fm[key] = items
            elif value.lower() == "true":
                fm[key] = True
            elif value.lower() == "false":
                fm[key] = False
            elif value.replace(".", "").replace("-", "").isdigit():
                fm[key] = float(value) if "." in value else int(value)
            else:
                fm[key] = value.strip('"').strip("'")
        return fm, body

    @staticmethod
    def _normalize_list_field(fm: dict, key: str) -> list[str]:
        """Normalize a YAML field that may be a list, string, or absent to a list."""
        val = fm.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, str):
            return [item.strip() for item in val.split(",") if item.strip()]
        return []


# ---------------------------------------------------------------------------
# Convenience function: build graph from vault
# ---------------------------------------------------------------------------

def build_graph(vault_dir: Path) -> NoteGraph:
    """One-shot: scan vault, build edges, detect communities.

    Save cache (skips body_preview — only stores graph structure, ~1-2 MB)
    """
    cache_file = Path(vault_dir) / ".cortexia" / "graph_cache.json"

    # Compute cache key: 所有 .md 文件名的有序列表（增删改名才失效，内容修改不影响）
    all_md = list(Path(vault_dir).rglob("*.md"))
    if not all_md:
        g = NoteGraph()
        g.scan_vault(vault_dir)
        return g
    file_list = sorted(str(f.relative_to(vault_dir)) for f in all_md if f.exists())
    cache_key = json.dumps(file_list, ensure_ascii=False)

    # Try loading from cache
    if cache_file.exists():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached.get("cache_version") == 4 and cached.get("file_list") == cache_key:
                g = NoteGraph()
                g.nodes = {}
                for k, nd in cached["nodes"].items():
                    g.nodes[k] = NoteNode(**nd)  # body_preview may be truncated
                g.edges = {tuple(k.split("\x00")): v for k, v in cached["edges"].items()}
                g.tag_index = cached["tag_index"]
                g.communities = {int(k): v for k, v in cached["communities"].items()}
                g._dirty = True
                return g
        except Exception:
            pass  # Cache corrupt → rebuild

    # Full rebuild
    g = NoteGraph()
    g.scan_vault(vault_dir)
    g.build_edges(vault_dir)

    g.detect_communities()

    # Save cache
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({
            "cache_version": 4,
            "file_list": cache_key,
            "nodes": {k: {
                "path": v.path, "stem": v.stem, "type": v.type,
                "tags": v.tags, "domain": v.domain,
                "activation_count": v.activation_count,
                "confidence": v.confidence,
                "feedback_score": v.feedback_score,
                "decay_factor": v.decay_factor,
                "body_preview": v.body_preview[:100],  # 只存 100 字检索够用
                "outlinks": v.outlinks,
            } for k, v in g.nodes.items()},
            "edges": {f"{a}\x00{b}": w for (a, b), w in g.edges.items()},
            "tag_index": g.tag_index,
            "communities": {str(k): v for k, v in g.communities.items()},
        }, ensure_ascii=False, default=str), encoding="utf-8")
    except Exception:
        pass  # Cache best-effort

    return g
