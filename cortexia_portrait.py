#!/usr/bin/env python3
"""PortraitAggregator — 画像聚合引擎

从 元笔记/个人画像/ 读取所有画像笔记, 提供:
- 结构化聚合 (按 category 分组)
- 矛盾检测 (同一 category 内的冲突条目)
- 演化追踪 (按时间排序的变化轨迹)
"""

import re
from datetime import date
from pathlib import Path
from typing import Optional


class PortraitAggregator:
    """聚合、矛盾检测、演化追踪用户画像。"""

    CATEGORIES = ("偏好", "习惯", "价值观", "技能", "人设")

    def __init__(self, vault_dir: Path):
        self.vault_dir = vault_dir
        self.portrait_dir = vault_dir / "元笔记" / "个人画像"

    def load_all(self) -> dict[str, list[dict]]:
        """读取所有画像笔记，按 category 分组返回。

        返回: {"偏好": [{"title":..., "desc":..., "date":..., "confidence":...}, ...], ...}
        """
        grouped: dict[str, list[dict]] = {c: [] for c in self.CATEGORIES}
        if not self.portrait_dir.exists():
            return grouped

        for md_file in sorted(self.portrait_dir.glob("*.md"), key=lambda p: p.stat().st_mtime):
            try:
                entry = self._parse_one(md_file)
                if entry:
                    cat = entry.get("category", "偏好")
                    if cat not in grouped:
                        cat = "偏好"
                    grouped[cat].append(entry)
            except Exception:
                continue
        return grouped

    def _parse_one(self, md_file: Path) -> Optional[dict]:
        """Parse a single portrait markdown file."""
        text = md_file.read_text(encoding="utf-8")
        m = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', text, re.DOTALL)
        if not m:
            return None
        fm_text, body = m.group(1), m.group(2).strip()
        fm = {}
        for line in fm_text.split('\n'):
            if ':' in line:
                k, v = line.split(':', 1)
                fm[k.strip()] = v.strip().strip('"')
        # Extract description from body
        desc_match = re.search(r'## 描述\s*\n>\s*(.+?)(?:\n##|\Z)', body, re.DOTALL)
        desc = desc_match.group(1).strip() if desc_match else body[:200].strip()
        # Extract context from body
        ctx_match = re.search(r'## 体现情境\s*\n>\s*(.+?)(?:\n##|\Z)', body, re.DOTALL)
        context = ctx_match.group(1).strip() if ctx_match else ""
        # Date from filename or frontmatter
        date_str = fm.get("date", "") or md_file.stem[:10]
        confidence = float(fm.get("confidence", 0.7))
        return {
            "title": fm.get("title", md_file.stem),
            "category": fm.get("category", "偏好"),
            "desc": desc,
            "context": context,
            "date": date_str,
            "confidence": confidence,
            "path": str(md_file.relative_to(self.vault_dir)),
        }

    def detect_contradictions(self) -> list[dict]:
        """检测同一 category 内的矛盾画像条目。

        冲突规则:
        - 偏好: 直接的语义对立（简洁↔详细, 正式↔随意）
        - 价值观: 同一话题立场反转
        - 人设: 自我描述与行为不一致
        返回: [{"category": ..., "entries": [A, B], "reason": ..., "suggestion": ...}, ...]
        """
        grouped = self.load_all()
        contradictions = []

        # Known opposition pairs for common preferences
        opposition_pairs = [
            ("简洁", "详细"), ("简短", "详细"), ("精炼", "展开"),
            ("正式", "随意"), ("严谨", "轻松"), ("书面", "口语"),
            ("技术", "通俗"), ("专业", "易懂"),
        ]

        for cat, entries in grouped.items():
            if len(entries) < 2:
                continue
            # Check each pair
            for i in range(len(entries)):
                for j in range(i + 1, len(entries)):
                    a, b = entries[i], entries[j]
                    a_text = (a["desc"] + " " + a.get("context", "")).lower()
                    b_text = (b["desc"] + " " + b.get("context", "")).lower()
                    for op_a, op_b in opposition_pairs:
                        has_a = op_a in a_text or op_a in b_text
                        has_b = op_b in a_text or op_b in b_text
                        if has_a and has_b:
                            contradictions.append({
                                "category": cat,
                                "entries": [a, b],
                                "reason": f"包含对立表述: 「{op_a}」↔「{op_b}」",
                                "suggestion": "可能因场景不同而偏好不同，建议区分上下文",
                            })
                            break
        return contradictions

    def track_evolution(self, category: Optional[str] = None) -> list[dict]:
        """按时间排序输出画像演化轨迹。

        返回: [{"date": ..., "category": ..., "title": ..., "desc": ..., "confidence": ...}, ...]
        """
        grouped = self.load_all()
        all_entries = []
        for cat, entries in grouped.items():
            if category and cat != category:
                continue
            for e in entries:
                all_entries.append({
                    "date": e["date"],
                    "category": cat,
                    "title": e["title"],
                    "desc": e["desc"],
                    "confidence": e["confidence"],
                })
        all_entries.sort(key=lambda x: x["date"])
        return all_entries

    def get_active_portrait(self) -> str:
        """返回格式化后的活跃画像文本（含矛盾标注），用于注入 system prompt。"""
        grouped = self.load_all()
        contradictions = self.detect_contradictions()
        parts = []

        # Normal entries
        for cat in self.CATEGORIES:
            entries = grouped.get(cat, [])
            if not entries:
                continue
            parts.append(f"[{cat}]")
            for e in entries[-3:]:  # last 3 per category
                conf = e.get("confidence", 0.7)
                ctx = f" ({e.get('context', '')})" if e.get('context') else ""
                parts.append(f"- {e['title']}: {e['desc']}{ctx} (conf: {conf:.0%})")
            parts.append("")

        # Contradiction warnings
        if contradictions:
            parts.append("⚠️ 画像矛盾检测:")
            for c in contradictions[:3]:
                a_title = c["entries"][0].get("title", "?")
                b_title = c["entries"][1].get("title", "?")
                a_date = c["entries"][0].get("date", "?")
                b_date = c["entries"][1].get("date", "?")
                parts.append(f"  - [{c['category']}] 「{a_title}」({a_date}) ↔ 「{b_title}」({b_date})")
                parts.append(f"    {c['reason']}")
                parts.append(f"    → {c['suggestion']}")

        if not parts:
            return ""
        return "已知用户画像信息：\n" + "\n".join(parts)
