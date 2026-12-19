#!/usr/bin/env python3
"""cortexia-knowledge-graph — 类型化知识图谱引擎

在 Cortexia 现有云团系统（NoteGraph 模糊聚类）之上叠加类型化的实体-关系图。
灵感与核心设计移植自 AutoSci (PKU DAIR Lab) 的 research_wiki.py + runtime/。

与 cortexia_graph.py (NoteGraph) 的关系：
  - cortexia_graph.py 做模糊聚类：wiki links + tags → 社区发现 → 云团密度计算
  - cortexia_knowledge_graph.py 做精确关系：实体类型 + 类型化边 → BFS 遍历 → 上下文编译
  - 两者互补：云团做检索，图谱做推理

核心概念:
  - 实体(Entity): 有类型的节点（论文/概念/方法/笔记/实验/想法）
  - 边(Edge): 类型化的有向/无向关系（引用/使用概念/引入概念/相关/支持/对比）
  - 图谱(Graph): 通过 BFS 遍历在实体间导航

用法:
    from cortexia_knowledge_graph import KnowledgeGraph
    kg = KnowledgeGraph(vault_dir)
    kg.add_edge("papers/attention", "concepts/self-attention", "introduces_concept")
    result = kg.neighbors("papers/attention", depth=2)
    context = kg.compile_context("papers/attention")
"""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# 实体类型定义
# ---------------------------------------------------------------------------

ENTITY_TYPES = {
    "papers": {
        "dir": "知识/论文",
        "description": "学术论文",
        "fields": {
            "title": {"type": "str", "required": True},
            "authors": {"type": "list_str", "default": []},
            "year": {"type": "int"},
            "venue": {"type": "str"},
            "arxiv_id": {"type": "str"},
            "tags": {"type": "list_str", "default": []},
            "tldr": {"type": "str"},
        },
    },
    "concepts": {
        "dir": "知识/概念",
        "description": "核心概念",
        "fields": {
            "title": {"type": "str", "required": True},
            "aliases": {"type": "list_str", "default": []},
            "tags": {"type": "list_str", "default": []},
            "definition": {"type": "str"},
            "maturity": {
                "type": "enum",
                "values": ["stable", "active", "emerging", "deprecated"],
                "default": "active",
            },
        },
    },
    "methods": {
        "dir": "知识/方法",
        "description": "技术方法/算法",
        "fields": {
            "title": {"type": "str", "required": True},
            "tags": {"type": "list_str", "default": []},
            "category": {"type": "str"},
            "year": {"type": "int"},
        },
    },
    "notes": {
        "dir": None,
        "description": "通用笔记（知识/准知识）",
        "fields": {
            "title": {"type": "str", "required": True},
            "tags": {"type": "list_str", "default": []},
        },
    },
    "experiments": {
        "dir": "知识/实验",
        "description": "实验记录",
        "fields": {
            "title": {"type": "str", "required": True},
            "status": {
                "type": "enum",
                "values": ["planned", "running", "completed", "failed"],
                "default": "planned",
            },
            "tags": {"type": "list_str", "default": []},
        },
    },
    "ideas": {
        "dir": "知识/想法",
        "description": "研究想法",
        "fields": {
            "title": {"type": "str", "required": True},
            "status": {
                "type": "enum",
                "values": ["draft", "active", "abandoned", "completed"],
                "default": "draft",
            },
            "tags": {"type": "list_str", "default": []},
        },
    },
}

# 边类型定义
EDGE_TYPES = {
    # 论文→论文
    "cites": {
        "from": "papers", "to": "papers",
        "direction": "directed", "description": "引用",
    },
    "inspired_by": {
        "from": "papers", "to": "papers",
        "direction": "directed", "description": "受启发",
    },
    "contradicts": {
        "from": "papers", "to": "papers",
        "direction": "symmetric", "description": "矛盾/冲突",
    },
    "supports": {
        "from": "papers", "to": "papers",
        "direction": "directed", "description": "支持/验证",
    },
    # 论文→概念
    "introduces_concept": {
        "from": "papers", "to": "concepts",
        "direction": "directed", "description": "引入概念",
    },
    "uses_concept": {
        "from": "papers", "to": "concepts",
        "direction": "directed", "description": "使用概念",
    },
    "extends_concept": {
        "from": "papers", "to": "concepts",
        "direction": "directed", "description": "扩展概念",
    },
    "critiques_concept": {
        "from": "papers", "to": "concepts",
        "direction": "directed", "description": "批判概念",
    },
    # 论文→方法
    "implements": {
        "from": "papers", "to": "methods",
        "direction": "directed", "description": "实现方法",
    },
    "proposes_method": {
        "from": "papers", "to": "methods",
        "direction": "directed", "description": "提出方法",
    },
    # 通用
    "related_to": {
        "from": None, "to": None,
        "direction": "symmetric", "description": "通用相关",
    },
    "evaluates_on": {
        "from": "papers", "to": "notes",
        "direction": "directed", "description": "在...上评估",
    },
    "produces": {
        "from": "experiments", "to": "papers",
        "direction": "directed", "description": "产出论文",
    },
    "has_idea": {
        "from": "papers", "to": "ideas",
        "direction": "directed", "description": "包含想法",
    },
}

VALID_EDGE_TYPES = set(EDGE_TYPES.keys())


# ---------------------------------------------------------------------------
# 图谱引擎
# ---------------------------------------------------------------------------

class KnowledgeGraph:
    """类型化知识图谱引擎：管理实体和类型化边。"""

    def __init__(self, vault_dir: str | Path):
        self.vault_dir = Path(vault_dir).resolve()
        self._edges_cache: list[dict] | None = None

    # ── 实体操作 ──────────────────────────────────────────────────────────

    def list_entities(self, entity_type: str | None = None) -> list[dict]:
        """列出所有实体。"""
        types_to_scan = [entity_type] if entity_type else list(ENTITY_TYPES.keys())
        results = []
        for etype in types_to_scan:
            info = ENTITY_TYPES.get(etype)
            if not info:
                continue
            d = info.get("dir")
            if d is None:
                continue
            ent_dir = self.vault_dir / d
            if not ent_dir.exists():
                continue
            for f in sorted(ent_dir.glob("**/*.md")):
                rel = f.relative_to(self.vault_dir)
                slug = f.stem
                title = self._read_title(f)
                results.append({
                    "id": f"{etype}/{slug}",
                    "type": etype,
                    "title": title or slug,
                    "slug": slug,
                    "path": str(rel),
                })
        return results

    def get_entity(self, entity_id: str) -> dict | None:
        """获取单个实体信息。"""
        parts = entity_id.split("/", 1)
        if len(parts) != 2:
            return None
        etype, slug = parts
        info = ENTITY_TYPES.get(etype)
        if not info:
            return None
        d = info.get("dir")
        if d is None:
            return self._find_generic_note(slug)
        ent_dir = self.vault_dir / d
        fp = ent_dir / f"{slug}.md"
        if fp.exists():
            return self._read_entity_file(fp, etype)
        return None

    def _find_generic_note(self, slug: str) -> dict | None:
        for search_dir in ["知识", "准知识"]:
            sd = self.vault_dir / search_dir
            if not sd.exists():
                continue
            for f in sd.rglob(f"{slug}.md"):
                return self._read_entity_file(f, "notes")
        return None

    def _read_entity_file(self, fp: Path, etype: str) -> dict:
        slug = fp.stem
        title = self._read_title(fp)
        rel = fp.relative_to(self.vault_dir)
        return {
            "id": f"{etype}/{slug}",
            "type": etype,
            "title": title or slug,
            "slug": slug,
            "path": str(rel),
            "file_path": str(fp),
        }

    def _read_title(self, fp: Path) -> str:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")[:2000]
            m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
            if m:
                for line in m.group(1).split("\n"):
                    line = line.strip()
                    if line.startswith("title:"):
                        return line.split(":", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
        return ""

    # ── 边操作 ──────────────────────────────────────────────────────────

    def _edges_path(self) -> Path:
        p = self.vault_dir / "图谱"
        p.mkdir(parents=True, exist_ok=True)
        return p / "edges.jsonl"

    def _load_edges(self) -> list[dict]:
        if self._edges_cache is not None:
            return self._edges_cache
        edges = []
        ep = self._edges_path()
        if ep.exists():
            for line in ep.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        edges.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        self._edges_cache = edges
        return edges

    def _save_edges(self, edges: list[dict]):
        self._edges_path().write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in edges) + "\n",
            encoding="utf-8",
        )
        self._edges_cache = edges

    def add_edge(
        self,
        from_id: str,
        to_id: str,
        edge_type: str,
        attributes: dict | None = None,
    ) -> dict:
        """添加一条类型化边。"""
        if edge_type not in VALID_EDGE_TYPES:
            return {"error": f"无效边类型: {edge_type}。有效: {', '.join(sorted(VALID_EDGE_TYPES))}"}

        spec = EDGE_TYPES[edge_type]
        if spec.get("from") is not None:
            if from_id.split("/", 1)[0] != spec["from"]:
                return {"error": f"边类型 {edge_type} 要求 from 实体类型为 {spec['from']}"}
        if spec.get("to") is not None:
            if to_id.split("/", 1)[0] != spec["to"]:
                return {"error": f"边类型 {edge_type} 要求 to 实体类型为 {spec['to']}"}

        edge = {
            "from": from_id,
            "to": to_id,
            "type": edge_type,
            "attributes": attributes or {},
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        edges = self._load_edges()
        for e in edges:
            if e["from"] == from_id and e["to"] == to_id and e["type"] == edge_type:
                return {"error": "边已存在", "edge": e}

        edges.append(edge)

        # 无向边自动添加反向
        if spec["direction"] == "symmetric":
            rev = {**edge, "from": to_id, "to": from_id}
            if not any(e["from"] == to_id and e["to"] == from_id and e["type"] == edge_type for e in edges):
                edges.append(rev)

        self._save_edges(edges)
        return {"success": True, "edge": edge}

    def remove_edge(self, from_id: str, to_id: str, edge_type: str) -> dict:
        edges = self._load_edges()
        new_edges = [
            e for e in edges
            if not (e["from"] == from_id and e["to"] == to_id and e["type"] == edge_type)
        ]
        if len(new_edges) == len(edges):
            return {"error": "未找到边"}
        spec = EDGE_TYPES.get(edge_type)
        if spec and spec["direction"] == "symmetric":
            new_edges = [
                e for e in new_edges
                if not (e["from"] == to_id and e["to"] == from_id and e["type"] == edge_type)
            ]
        self._save_edges(new_edges)
        return {"success": True, "removed": len(edges) - len(new_edges)}

    def get_edges(
        self,
        from_id: str | None = None,
        to_id: str | None = None,
        edge_type: str | None = None,
    ) -> list[dict]:
        edges = self._load_edges()
        if from_id:
            edges = [e for e in edges if e["from"] == from_id]
        if to_id:
            edges = [e for e in edges if e["to"] == to_id]
        if edge_type:
            edges = [e for e in edges if e["type"] == edge_type]
        return edges

    # ── 图遍历 ──────────────────────────────────────────────────────────

    def neighbors(
        self,
        node_id: str,
        depth: int = 1,
        edge_types: list[str] | None = None,
        direction: str = "both",
    ) -> dict:
        """BFS 遍历图。"""
        edges = self._load_edges()

        out_edges: defaultdict[str, list[dict]] = defaultdict(list)
        in_edges: defaultdict[str, list[dict]] = defaultdict(list)
        for e in edges:
            if edge_types and e["type"] not in edge_types:
                continue
            out_edges[e["from"]].append(e)
            in_edges[e["to"]].append(e)

        visited: set[str] = {node_id}
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        result_edges: list[dict] = []

        while queue:
            current, d = queue.popleft()
            if d >= depth:
                continue
            if direction in ("outgoing", "both"):
                for e in out_edges.get(current, []):
                    if e["to"] not in visited:
                        visited.add(e["to"])
                        result_edges.append(e)
                        queue.append((e["to"], d + 1))
            if direction in ("incoming", "both"):
                for e in in_edges.get(current, []):
                    if e["from"] not in visited:
                        visited.add(e["from"])
                        result_edges.append({**e, "from": e["to"], "to": e["from"], "_reverse": True})
                        queue.append((e["from"], d + 1))

        neighbor_list = []
        for nid in visited:
            if nid == node_id:
                continue
            entity = self.get_entity(nid)
            neighbor_list.append(entity or {"id": nid, "title": nid.split("/", 1)[-1]})

        return {
            "node": node_id,
            "total_neighbors": len(neighbor_list),
            "neighbors": neighbor_list,
            "edges": result_edges,
            "depth": depth,
        }

    def find_path(self, from_id: str, to_id: str, max_depth: int = 4) -> list[list[dict]]:
        """查找两节点间所有路径（BFS）。"""
        edges = self._load_edges()
        adj: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        for e in edges:
            adj[e["from"]].append((e["to"], e["type"]))
            adj[e["to"]].append((e["from"], f"{e['type']}(逆)"))

        paths = []
        queue: deque[tuple[str, list[dict], set[str]]] = deque([(from_id, [], {from_id})])
        while queue:
            current, path, visited = queue.popleft()
            if current == to_id and path:
                paths.append(path)
                continue
            if len(path) >= max_depth:
                continue
            for nbr, etype in adj.get(current, []):
                if nbr not in visited:
                    queue.append((
                        nbr,
                        path + [{"from": current, "to": nbr, "type": etype}],
                        visited | {nbr},
                    ))
        return paths

    # ── 上下文编译 ──────────────────────────────────────────────────────

    def compile_context(
        self,
        node_id: str,
        max_chars: int = 4000,
        include_neighbors: bool = True,
        include_entity: bool = True,
    ) -> str:
        """为 LLM 编译知识图谱上下文。"""
        parts = []
        remaining = max_chars

        if include_entity:
            entity = self.get_entity(node_id)
            if entity:
                text = f"[{entity.get('type','?')}] {entity.get('title','?')}\n路径: {entity.get('path','?')}\n"
                fp = entity.get("file_path")
                if fp:
                    fm = self._read_frontmatter(Path(fp))
                    if fm:
                        for k, v in fm.items():
                            if k == "title":
                                continue
                            if isinstance(v, list):
                                v = ", ".join(str(x) for x in v)
                            text += f"  {k}: {v}\n"
                parts.append(text)
                remaining -= len(text)

        if include_neighbors and remaining > 200:
            nbr = self.neighbors(node_id, depth=1)
            if nbr["edges"]:
                text = "\n[关系]\n"
                for e in nbr["edges"]:
                    ft = self._title(e["from"])
                    tt = self._title(e["to"])
                    desc = EDGE_TYPES.get(e["type"], {}).get("description", e["type"])
                    text += f"  {ft} --[{desc}]--> {tt}\n"
                if len(text) < remaining:
                    parts.append(text)

        return "\n".join(parts)

    def _title(self, entity_id: str) -> str:
        entity = self.get_entity(entity_id)
        return entity.get("title", entity_id.split("/", 1)[-1]) if entity else entity_id.split("/", 1)[-1]

    def _read_frontmatter(self, fp: Path) -> dict:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")[:5000]
            m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
            if m:
                fm = {}
                for line in m.group(1).split("\n"):
                    line = line.strip()
                    if ":" in line:
                        k, v = line.split(":", 1)
                        fm[k.strip()] = v.strip().strip('"').strip("'")
                return fm
        except Exception:
            pass
        return {}

    # ── 统计 ──────────────────────────────────────────────────────────

    def stats(self) -> dict:
        edges = self._load_edges()
        entity_counts = {}
        for etype in ENTITY_TYPES:
            ents = self.list_entities(etype)
            if ents:
                entity_counts[etype] = len(ents)
        edge_type_counts = defaultdict(int)
        for e in edges:
            if not e.get("_reverse"):
                edge_type_counts[e["type"]] += 1
        return {
            "entities": {"total": sum(entity_counts.values()), "by_type": dict(entity_counts)},
            "edges": {"total": sum(edge_type_counts.values()), "by_type": dict(edge_type_counts)},
            "entity_types": list(ENTITY_TYPES.keys()),
            "edge_types": list(VALID_EDGE_TYPES),
        }

    def export_graphml(self) -> str:
        """导出为 GraphML 格式（可导入 Gephi/yEd）。"""
        edges = self._load_edges()
        nodes = {}
        for e in edges:
            for nid in (e["from"], e["to"]):
                if nid not in nodes:
                    entity = self.get_entity(nid)
                    nodes[nid] = {
                        "title": entity.get("title", nid.split("/", 1)[-1]) if entity else nid.split("/", 1)[-1],
                        "type": nid.split("/", 1)[0] if "/" in nid else "unknown",
                    }

        def _safe(nid: str) -> str:
            return nid.replace("/", "_").replace("-", "_").replace(".", "_")

        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<graphml xmlns="http://graphml.graphdrawing.org/xmlns">',
            '  <key id="label" for="node" attr.name="label" attr.type="string"/>',
            '  <key id="type" for="node" attr.name="type" attr.type="string"/>',
            '  <key id="etype" for="edge" attr.name="edge_type" attr.type="string"/>',
            '  <graph edgedefault="directed">',
        ]
        for nid, info in nodes.items():
            lines.append(f'    <node id="{_safe(nid)}"><data key="label">{info["title"]}</data><data key="type">{info["type"]}</data></node>')
        for e in edges:
            if e.get("_reverse"):
                continue
            lines.append(f'    <edge source="{_safe(e["from"])}" target="{_safe(e["to"])}"><data key="etype">{e["type"]}</data></edge>')
        lines.append("  </graph>")
        lines.append("</graphml>")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    import argparse

    parser = argparse.ArgumentParser(description="Cortexia 知识图谱工具")
    sub = parser.add_subparsers(dest="command", required=True)

    ae = sub.add_parser("add-edge", help="添加关系边")
    ae.add_argument("from_id", help="源实体 ID (如 papers/attention)")
    ae.add_argument("to_id", help="目标实体 ID")
    ae.add_argument("--type", "-t", required=True, choices=sorted(VALID_EDGE_TYPES), help="边类型")
    ae.add_argument("--confidence", choices=["high", "medium", "low"], default="medium")
    ae.add_argument("--evidence", help="证据描述")

    rm = sub.add_parser("remove-edge", help="删除边")
    rm.add_argument("from_id")
    rm.add_argument("to_id")
    rm.add_argument("--type", "-t", required=True)

    nb = sub.add_parser("neighbors", help="查看邻居节点")
    nb.add_argument("node_id")
    nb.add_argument("--depth", type=int, default=1)
    nb.add_argument("--direction", choices=["outgoing", "incoming", "both"], default="both")

    el = sub.add_parser("entities", help="列出实体")
    el.add_argument("--type")

    st = sub.add_parser("stats", help="图统计")

    fp = sub.add_parser("path", help="查找路径")
    fp.add_argument("from_id")
    fp.add_argument("to_id")
    fp.add_argument("--max-depth", type=int, default=4)

    ctx = sub.add_parser("context", help="编译节点上下文")
    ctx.add_argument("node_id")
    ctx.add_argument("--max-chars", type=int, default=4000)

    ex = sub.add_parser("export", help="导出 GraphML")

    args = parser.parse_args()
    from cortexia_workspace import VAULT_DIR
    kg = KnowledgeGraph(VAULT_DIR)

    if args.command == "add-edge":
        attrs = {}
        if args.confidence:
            attrs["confidence"] = args.confidence
        if args.evidence:
            attrs["evidence"] = args.evidence
        print(json.dumps(kg.add_edge(args.from_id, args.to_id, args.type, attrs), ensure_ascii=False, indent=2))

    elif args.command == "remove-edge":
        print(json.dumps(kg.remove_edge(args.from_id, args.to_id, args.type), ensure_ascii=False, indent=2))

    elif args.command == "neighbors":
        r = kg.neighbors(args.node_id, depth=args.depth, direction=args.direction)
        print(f"  [{r['node']}] 邻居: {r['total_neighbors']} (深度 {r['depth']})")
        for n in r["neighbors"]:
            print(f"    {n.get('title','?')} ({n.get('type','?')}) [{n.get('id','?')}]")
        for e in r["edges"]:
            f = kg._title(e["from"]);
            t = kg._title(e["to"]);
            rv = " (逆)" if e.get("_reverse") else ""
            print(f"    {f} --[{e['type']}]--> {t}{rv}")

    elif args.command == "entities":
        ents = kg.list_entities(args.type)
        print(f"  实体数: {len(ents)}")
        for e in ents:
            print(f"    [{e['type']}] {e['title']} ({e['id']})")

    elif args.command == "stats":
        s = kg.stats()
        print(f"  实体数: {s['entities']['total']}")
        for t, c in sorted(s['entities']['by_type'].items()):
            print(f"    {t}: {c}")
        print(f"  边数: {s['edges']['total']}")
        for t, c in sorted(s['edges']['by_type'].items()):
            print(f"    {t}: {c}")

    elif args.command == "path":
        paths = kg.find_path(args.from_id, args.to_id, max_depth=args.max_depth)
        print(f"  找到 {len(paths)} 条路径")
        for i, p in enumerate(paths, 1):
            print(f"  --- 路径 {i} ---")
            for e in p:
                print(f"    {kg._title(e['from'])} --[{e['type']}]--> {kg._title(e['to'])}")

    elif args.command == "context":
        print(kg.compile_context(args.node_id, max_chars=args.max_chars))

    elif args.command == "export":
        out = vault_dir / "图谱" / "graph.graphml"
        out.write_text(kg.export_graphml(), encoding="utf-8")
        print(f"  导出到 {out}")


if __name__ == "__main__":
    main()
