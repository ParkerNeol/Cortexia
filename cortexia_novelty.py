#!/usr/bin/env python3
"""cortexia-novelty — 新颖性检测模块

移植自 AutoSci (PKU DAIR Lab) 的 /novelty 技能 + /ideate 管线中的新颖性验证。
将多源新颖性检测内化为 Cortexia 的自身能力。

核心功能:
  - check_novelty(): 主入口 — 多源验证一个研究想法的新颖性
  - _search_academic(): 检索学术论文比对
  - _search_knowledge_base(): 检索本地知识库比对
  - _llm_review(): 第二 LLM 独立评估
  - _web_search(): 网络搜索验证

输出结构化新颖性报告:
  - novelty_score: 1-10 新颖性评分
  - existing_work: 相关已有工作列表
  - overlaps: 与现有工作的重叠点
  - suggestions: 改进建议

用法:
    from cortexia_novelty import check_novelty
    report = check_novelty("使用图神经网络预测蛋白质结构")
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class ExistingWork:
    """一条相关已有工作。"""
    title: str
    source: str  # "academic" | "knowledge_base" | "web"
    url: str = ""
    overlap: str = ""  # 与想法的重叠描述
    year: int | str = ""


@dataclass
class NoveltyReport:
    """新颖性检测报告。"""
    idea: str
    novelty_score: float = 5.0  # 1-10
    verdict: str = ""  # "高新颖性" | "中等新颖性" | "低新颖性"
    existing_work: list[dict] = field(default_factory=list)
    overlaps: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    llm_assessment: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 检测引擎
# ---------------------------------------------------------------------------

class NoveltyEngine:
    """新颖性检测引擎：多源检索 + 交叉验证。"""

    def __init__(self, vault_dir: Path = Path(".")):
        self.vault_dir = vault_dir
        self.report = NoveltyReport(idea="")

    # ---- 学术检索 ----

    def _search_academic(self, query: str, max_results: int = 10) -> list[dict]:
        """搜索学术论文，寻找与想法相关的已有工作。

        Returns:
            [{title, authors, year, arxiv_id, abstract, overlap_score}]
        """
        try:
            from cortexia_academic import search_papers
        except ImportError:
            return []

        try:
            result = search_papers(query, sources=["s2", "arxiv"], limit=max_results)
            papers = result.get("papers", [])
        except Exception:
            return []

        related = []
        for p in papers:
            title = p.get("title", "")
            abstract = p.get("abstract", "")
            # 粗略相关性：标题匹配加分
            query_terms = set(query.lower().split())
            title_terms = set(title.lower().split())
            overlap_count = len(query_terms & title_terms)

            related.append({
                "title": title,
                "source": "academic",
                "url": f"https://arxiv.org/abs/{p.get('arxiv_id', '')}" if p.get("arxiv_id") else "",
                "year": p.get("year", ""),
                "authors": p.get("authors", [])[:3],
                "abstract": abstract[:300] if abstract else "",
                "overlap_score": overlap_count / max(len(query_terms), 1),
            })

        # 按相关性排序
        related.sort(key=lambda x: x["overlap_score"], reverse=True)
        return related[:max_results]

    # ---- 知识库检索 ----

    def _search_knowledge_base(self, query: str, max_results: int = 5) -> list[dict]:
        """搜索本地知识库，寻找已有相关内容。

        Returns:
            [{title, path, content_excerpt, overlap_score}]
        """
        try:
            # 使用 vault 搜索 (如果可用)
            from cortexia_tools import tool_search_vault
            result = tool_search_vault({"query": query, "max_results": max_results}, self.vault_dir)
            notes = result.get("notes", [])
        except (ImportError, Exception):
            # 回退：直接搜索知识目录
            notes = []
            kb_dir = self.vault_dir / "知识"
            if kb_dir.exists():
                query_terms = set(query.lower().split())
                for f in kb_dir.rglob("*.md"):
                    try:
                        text = f.read_text(encoding="utf-8", errors="ignore")[:1000]
                        text_terms = set(text.lower().split())
                        overlap = len(query_terms & text_terms)
                        if overlap > 1:
                            notes.append({
                                "title": f.stem,
                                "path": str(f.relative_to(self.vault_dir)),
                                "content": text[:200],
                                "score": overlap / max(len(query_terms), 1),
                            })
                    except OSError:
                        pass
                notes.sort(key=lambda x: x["score"], reverse=True)

        return [{
            "title": n.get("title", n.get("path", "?")),
            "source": "knowledge_base",
            "path": n.get("path", ""),
            "content_excerpt": n.get("content", "")[:200],
            "overlap_score": n.get("score", 0),
        } for n in notes[:max_results]]

    # ---- 网络检索 ----

    def _web_search(self, query: str, max_results: int = 5) -> list[dict]:
        """搜索网络，寻找公开已有工作。"""
        try:
            from cortexia_tools import tool_web_search
            result = tool_web_search({"query": query, "max_results": max_results}, self.vault_dir)
            results_list = result.get("results", [])
        except (ImportError, Exception):
            return []

        return [{
            "title": r.get("title", ""),
            "source": "web",
            "url": r.get("url", ""),
            "content_excerpt": r.get("content", "")[:200],
        } for r in results_list]

    # ---- LLM 评估 ----

    def _llm_review(self, idea: str, evidence: dict) -> str:
        """使用第二 LLM 进行独立性新颖性评估。

        Returns:
            LLM 评估文本
        """
        try:
            from cortexia_review import review
        except ImportError:
            return ""

        existing_summary = []
        for work in evidence.get("academic", []):
            existing_summary.append(f"- 论文: {work['title']}")
        for work in evidence.get("knowledge_base", []):
            existing_summary.append(f"- 知识库: {work['title']}")
        for work in evidence.get("web", []):
            existing_summary.append(f"- 网络: {work['title']}")

        existing_text = "\n".join(existing_summary) if existing_summary else "未找到直接相关的工作"

        prompt = f"""研究想法: {idea}

已有的相关工作:
{existing_text}

请严格评估这个想法的新颖性:
1. 该想法与现有工作的本质区别是什么？
2. 它是否只是已有方法的简单组合？
3. 它是否解决了现有工作未解决的问题？
4. 它的核心创新点是否已有文献覆盖？
5. 综合新颖性评分 (1-10) 和原因

输出格式:
## 新颖性评分
[1-10]/10

## 与现有工作的区别
...

## 潜在重叠
...

## 改进建议
...

## 综合判断
[高新颖性 / 中等新颖性 / 低新颖性]"""

        result = review(prompt, temperature=0.3)
        if result.get("success"):
            return result["content"]
        return ""

    # ---- 分析 ----

    def _analyze_overlaps(self, idea: str, existing: list[dict]) -> list[str]:
        """分析想法与已有工作的重叠点。"""
        overlaps = []
        idea_lower = idea.lower()
        for work in existing:
            title = work.get("title", "")
            if not title:
                continue
            title_lower = title.lower()
            # 提取共同关键词
            idea_words = set(idea_lower.split())
            title_words = set(title_lower.split())
            common = idea_words & title_words
            common = {w for w in common if len(w) > 3}  # 只保留有意义的词
            if common:
                overlaps.append(f"与「{title}」共享关键词: {', '.join(sorted(common)[:5])}")
        return overlaps[:5]

    def _compute_score(self, academic_count: int, kb_count: int,
                       web_count: int, llm_text: str) -> float:
        """综合计算新颖性评分 (1-10)。"""
        # 基础分 8
        score = 8.0

        # 学术惩罚: 每篇相关论文 -0.5
        score -= min(academic_count * 0.5, 3.0)

        # 知识库惩罚: 每篇相关笔记 -0.3
        score -= min(kb_count * 0.3, 1.5)

        # LLM 评估解析
        if "低新颖性" in llm_text:
            score -= 2.0
        elif "高新颖性" in llm_text:
            score += 1.0

        # 从 LLM 评分行提取数字
        import re
        score_match = re.search(r"(\d+)/10", llm_text)
        if score_match:
            llm_score = float(score_match.group(1))
            score = (score + llm_score) / 2  # 平均

        return max(1.0, min(10.0, round(score, 1)))

    # ---- 主入口 ----

    def check(self, idea: str, domain: str = "") -> dict[str, Any]:
        """执行完整的新颖性检测。

        Args:
            idea: 研究想法描述
            domain: 领域 (可选，用于聚焦搜索)

        Returns:
            结构化新颖性报告 dict
        """
        self.report = NoveltyReport(idea=idea)
        query = f"{domain}: {idea}" if domain else idea

        # 1. 多源并行检索
        academic_results = self._search_academic(query)
        kb_results = self._search_knowledge_base(query)
        web_results = self._web_search(query)

        all_existing = academic_results + kb_results + web_results

        # 2. 分析重叠
        overlaps = self._analyze_overlaps(idea, all_existing)

        # 3. LLM 评估
        evidence = {
            "academic": academic_results[:5],
            "knowledge_base": kb_results[:3],
            "web": web_results[:3],
        }
        llm_text = self._llm_review(idea, evidence)

        # 4. 综合评分
        score = self._compute_score(
            len(academic_results), len(kb_results), len(web_results), llm_text
        )

        # 5. 提取建议
        suggestions = []
        if "改进" in llm_text:
            import re
            sug_sections = re.split(r"(?:建议|方向|可以)", llm_text)
            for s in sug_sections[1:]:
                lines = [l.strip("- *") for l in s.split("\n") if l.strip()]
                suggestions.extend(lines[:3])

        # 6. 判断
        if score >= 7:
            verdict = "高新颖性"
        elif score >= 4:
            verdict = "中等新颖性"
        else:
            verdict = "低新颖性"

        self.report.novelty_score = score
        self.report.verdict = verdict
        self.report.existing_work = [
            {"title": w.get("title", "?"), "source": w.get("source", "?"),
             "url": w.get("url", ""), "abstract": w.get("abstract", "")[:200] if w.get("abstract") else w.get("content_excerpt", "")[:200]}
            for w in all_existing[:8]
        ]
        self.report.overlaps = overlaps
        self.report.suggestions = suggestions[:5] if suggestions else [
            "尝试将想法与现有工作进行差异化",
            "考虑在现有方法基础上提出改进",
            "寻找尚未被探索的应用场景",
        ]
        self.report.llm_assessment = llm_text[:2000] if llm_text else ""
        self.report.details = {
            "academic_found": len(academic_results),
            "kb_found": len(kb_results),
            "web_found": len(web_results),
            "domain": domain,
        }

        return self.report.to_dict()


# ---------------------------------------------------------------------------
# 快捷函数
# ---------------------------------------------------------------------------

def check_novelty(
    idea: str,
    domain: str = "",
    vault_dir: Path = Path("."),
) -> dict[str, Any]:
    """检查一个研究想法的新颖性。

    Args:
        idea: 想法描述
        domain: 研究领域（可选）
        vault_dir: vault 根目录

    Returns:
        结构化新颖性报告
    """
    engine = NoveltyEngine(vault_dir)
    return engine.check(idea, domain)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Cortexia 新颖性检测工具")
    parser.add_argument("idea", help="研究想法描述")
    parser.add_argument("--domain", "-d", default="", help="研究领域")
    parser.add_argument("--vault", default=".", help="Vault 根目录")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    args = parser.parse_args()

    result = check_novelty(args.idea, args.domain, Path(args.vault))

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    # 可读输出
    print(f"\n{'='*60}")
    print(f"  新颖性检测: {args.idea}")
    print(f"{'='*60}")
    print(f"\n  评分: {result['novelty_score']}/10 — {result['verdict']}")
    print(f"\n  [检索结果]")
    d = result.get("details", {})
    print(f"    学术论文: {d.get('academic_found', 0)} 篇相关")
    print(f"    知识库:   {d.get('kb_found', 0)} 条相关")
    print(f"    网络:     {d.get('web_found', 0)} 条相关")

    if result.get("overlaps"):
        print(f"\n  [重叠分析]")
        for o in result["overlaps"]:
            print(f"    • {o}")

    if result.get("existing_work"):
        print(f"\n  [相关已有工作]")
        for w in result["existing_work"][:5]:
            print(f"    • {w['title']} ({w['source']})")

    if result.get("suggestions"):
        print(f"\n  [改进建议]")
        for s in result["suggestions"]:
            print(f"    • {s}")

    if result.get("llm_assessment"):
        print(f"\n  [LLM 评估摘要]")
        # 提取前 5 行评估
        lines = result["llm_assessment"].split("\n")[:8]
        for l in lines:
            if l.strip():
                print(f"    {l.strip()}")


if __name__ == "__main__":
    main()
