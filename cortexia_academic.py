#!/usr/bin/env python3
"""cortexia-academic — 学术搜索模块

从 AutoSci (PKU DAIR Lab) 移植的学术论文搜索能力:
  - arXiv RSS 订阅获取
  - Semantic Scholar API 搜索/详情/引用/推荐
  - DeepXiv API 搜索/阅读（可选，需要 deepxiv-sdk）

用法:
    from cortexia_academic import search_papers, fetch_paper, daily_arxiv
    results = search_papers("low rank adaptation")
    paper = fetch_paper("2106.09685")
    feed = daily_arxiv(categories=["cs.AI", "cs.LG"])
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

# ---------------------------------------------------------------------------
# 环境变量：从 .env 加载 API keys
# ---------------------------------------------------------------------------

def _load_env():
    """加载 .env 文件到环境变量（不覆盖已有变量）。"""
    for env_path in [os.path.expanduser("~/.env"), ".env"]:
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = value.strip()
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError:
            pass

_load_env()

# ---------------------------------------------------------------------------
# arXiv RSS
# ---------------------------------------------------------------------------

DEFAULT_ARXIV_CATEGORIES = ["cs.LG", "cs.CV", "cs.CL", "cs.AI", "stat.ML"]

try:
    import feedparser
except ImportError:
    feedparser = None  # type: ignore


def _extract_arxiv_id(url: str) -> str:
    """从 arXiv URL 中提取 ID，去掉版本后缀。"""
    parts = url.rstrip("/").split("/")
    raw = parts[-1] if parts else ""
    return re.sub(r"v\d+$", "", raw)


def search_arxiv(
    hours: int = 24,
    categories: list[str] | None = None,
    max_results: int = 50,
) -> list[dict]:
    """从 arXiv RSS 获取最新论文。

    Args:
        hours: 只返回 N 小时内发表的论文
        categories: arXiv 分类列表
        max_results: 最大返回数

    Returns:
        论文列表，每篇含 title, abstract, authors, arxiv_url, arxiv_id, category, published
    """
    if feedparser is None:
        return {"error": "需要安装 feedparser: pip install feedparser", "papers": []}

    cats = categories or DEFAULT_ARXIV_CATEGORIES
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    papers: list[dict] = []

    for cat in cats:
        try:
            feed = feedparser.parse(f"https://arxiv.org/rss/{cat}")
            if getattr(feed, "bozo", False) and not feed.entries:
                continue
        except Exception:
            continue

        for entry in feed.entries:
            # 时间过滤
            published_str = entry.get("published", "")
            if published_str:
                try:
                    pub_dt = datetime.fromisoformat(published_str.replace("Z", "+00:00"))
                    if pub_dt < cutoff:
                        continue
                except (ValueError, TypeError):
                    pass

            papers.append({
                "title": entry.get("title", "").strip().replace("\n", " "),
                "abstract": entry.get("summary", "").strip(),
                "authors": [a.get("name", "") for a in entry.get("authors", [])],
                "arxiv_url": entry.get("link", ""),
                "arxiv_id": _extract_arxiv_id(entry.get("link", "")),
                "category": cat,
                "published": published_str,
            })

    # 去重
    seen: set[str] = set()
    unique: list[dict] = []
    for p in papers:
        aid = p["arxiv_id"]
        if aid and aid not in seen:
            seen.add(aid)
            unique.append(p)
        elif not aid:
            unique.append(p)

    return unique[:max_results]


# ---------------------------------------------------------------------------
# Semantic Scholar API
# ---------------------------------------------------------------------------

S2_BASE_URL = "https://api.semanticscholar.org/graph/v1"
S2_RECS_URL = "https://api.semanticscholar.org/recommendations/v1"

S2_FIELDS = (
    "paperId,title,abstract,authors.authorId,authors.name,authors.hIndex,"
    "authors.paperCount,year,citationCount,influentialCitationCount,venue,"
    "publicationTypes,fieldsOfStudy,tldr,externalIds,url"
)

S2_FLAT_FIELDS = (
    "paperId,title,abstract,authors,year,citationCount,influentialCitationCount,"
    "venue,publicationTypes,fieldsOfStudy,externalIds,url"
)

S2_API_KEY = os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "")
S2_DELAY = 1.0 if S2_API_KEY else 3.1  # 有 key 可以更快
S2_MAX_RETRIES = 3
S2_HEADERS = {"x-api-key": S2_API_KEY} if S2_API_KEY else {}


def _bare_arxiv_id(arxiv_id: str) -> str:
    return arxiv_id.removeprefix("ARXIV:").removeprefix("arxiv:")


def _s2_request(method: str, url: str, *, params: dict | None = None, json_body: dict | None = None) -> dict | list:
    """带速率限制和重试的 S2 API 请求。"""
    time.sleep(S2_DELAY)
    import requests
    for attempt in range(S2_MAX_RETRIES):
        try:
            resp = requests.request(
                method, url, params=params or {}, json=json_body,
                headers=S2_HEADERS, timeout=30,
            )
            if resp.status_code == 429:
                wait = 60 * (attempt + 1)
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.RequestException as e:
            if attempt < S2_MAX_RETRIES - 1:
                time.sleep(2 ** attempt)
                continue
            raise
    raise RuntimeError("S2 API rate limited after retries")


def search_s2(query: str, limit: int = 10) -> list[dict]:
    """搜索 Semantic Scholar 论文。

    Args:
        query: 搜索关键词
        limit: 返回数量 (1-100)

    Returns:
        论文列表
    """
    try:
        data = _s2_request("GET", f"{S2_BASE_URL}/paper/search", params={
            "query": query, "limit": min(limit, 100), "fields": S2_FIELDS,
        })
        if isinstance(data, dict):
            return data.get("data", [])
        return []
    except Exception as e:
        return [{"error": f"S2 search failed: {e}"}]


def paper_details(arxiv_id: str) -> dict:
    """获取论文详情（含 TLDR、引用数等）。

    Args:
        arxiv_id: arXiv ID，如 "2106.09685"

    Returns:
        论文详细信息
    """
    try:
        result = _s2_request("GET", f"{S2_BASE_URL}/paper/ARXIV:{_bare_arxiv_id(arxiv_id)}", params={"fields": S2_FIELDS})
        if isinstance(result, dict):
            return result
        return {"error": "Paper not found"}
    except Exception as e:
        return {"error": f"S2 paper fetch failed: {e}"}


def paper_citations(arxiv_id: str, limit: int = 50) -> list[dict]:
    """获取引用该论文的论文列表。"""
    try:
        data = _s2_request("GET", f"{S2_BASE_URL}/paper/ARXIV:{_bare_arxiv_id(arxiv_id)}/citations", params={
            "limit": limit, "fields": f"isInfluential,{S2_FLAT_FIELDS}",
        })
        if isinstance(data, dict):
            out = []
            for item in data.get("data", []):
                cp = item.get("citingPaper") or {}
                if cp:
                    cp["_is_influential"] = bool(item.get("isInfluential"))
                    out.append(cp)
            return out
        return []
    except Exception as e:
        return [{"error": f"S2 citations failed: {e}"}]


def paper_references(arxiv_id: str, limit: int = 50) -> list[dict]:
    """获取该论文引用的论文列表。"""
    try:
        data = _s2_request("GET", f"{S2_BASE_URL}/paper/ARXIV:{_bare_arxiv_id(arxiv_id)}/references", params={
            "limit": limit, "fields": f"isInfluential,{S2_FLAT_FIELDS}",
        })
        if isinstance(data, dict):
            out = []
            for item in data.get("data", []):
                cp = item.get("citedPaper") or {}
                if cp:
                    cp["_is_influential"] = bool(item.get("isInfluential"))
                    out.append(cp)
            return out
        return []
    except Exception as e:
        return [{"error": f"S2 references failed: {e}"}]


def recommend_papers(
    positive_ids: list[str],
    negative_ids: list[str] | None = None,
    limit: int = 50,
) -> list[dict]:
    """推荐与锚点论文相似的论文。

    Args:
        positive_ids: 正例论文 ID 列表（arXiv ID 或 S2 paperId）
        negative_ids: 负例论文 ID 列表（可选）
        limit: 最大返回数

    Returns:
        推荐论文列表
    """
    negative_ids = negative_ids or []
    if not positive_ids:
        return []

    def _normalize(pid: str) -> str:
        rid = pid.removeprefix("ARXIV:").removeprefix("arxiv:")
        if "/" in rid or len(rid) == 40 or (rid.isdigit() and len(rid) > 12):
            return rid  # S2 paperId
        if rid and rid[0].isdigit() and "." in rid:
            return f"ARXIV:{rid}"
        return rid

    positive = [_normalize(p) for p in positive_ids]
    negative = [_normalize(p) for p in negative_ids]

    try:
        if len(positive) == 1 and not negative:
            data = _s2_request("GET", f"{S2_RECS_URL}/papers/forpaper/{positive[0]}", params={
                "limit": limit, "fields": S2_FLAT_FIELDS,
            })
        else:
            data = _s2_request("POST", "/papers", params={"limit": limit, "fields": S2_FLAT_FIELDS},
                               json_body={"positivePaperIds": positive, "negativePaperIds": negative},
                               )
        if isinstance(data, dict):
            return data.get("recommendedPapers", [])
        return []
    except Exception as e:
        return [{"error": f"S2 recommend failed: {e}"}]


# ---------------------------------------------------------------------------
# DeepXiv (可选，需要 deepxiv-sdk)
# ---------------------------------------------------------------------------

try:
    from deepxiv_sdk import Reader as DeepXivReader
    HAS_DEEPXIV = True
except ImportError:
    HAS_DEEPXIV = False
    DeepXivReader = None  # type: ignore


def _deepxiv_token() -> str:
    token = os.environ.get("DEEPXIV_TOKEN", "").strip()
    if token:
        return token
    try:
        from pathlib import Path
        root = Path(os.environ.get("CORTEXIA_HOME") or Path(__file__).resolve().parent)
        cfg = json.loads((root / ".cortexia" / "config.json").read_text(encoding="utf-8"))
        return str((cfg.get("academic") or {}).get("deepxiv_token") or "").strip()
    except Exception:
        return ""


def _get_deepxiv_reader():
    """创建 DeepXiv Reader 实例。"""
    if not HAS_DEEPXIV:
        return None
    token = _deepxiv_token()
    kwargs = {"token": token} if token else {}
    return DeepXivReader(**kwargs)


def search_deepxiv(
    query: str,
    limit: int = 10,
    mode: str = "hybrid",
    categories: list[str] | None = None,
    min_citation: int | None = None,
) -> list[dict]:
    """用 DeepXiv 语义搜索论文。"""
    reader = _get_deepxiv_reader()
    if reader is None:
        return [{"error": "需要安装 deepxiv-sdk: pip install deepxiv-sdk"}]

    try:
        data = reader.search(
            query=query, size=limit, search_mode=mode,
            categories=categories, min_citation=min_citation,
        )
        results = data.get("results") or data.get("result", [])
        papers = []
        for r in results:
            authors_raw = r.get("authors", [])
            if authors_raw and isinstance(authors_raw[0], dict):
                authors = [a.get("name", "") for a in authors_raw]
            else:
                authors = list(authors_raw)
            papers.append({
                "arxiv_id": r.get("arxiv_id", ""),
                "title": r.get("title", ""),
                "abstract": r.get("abstract", ""),
                "authors": authors,
                "categories": r.get("categories", []),
                "year": r.get("year"),
                "citation_count": r.get("citation_count", r.get("citation", 0)),
                "relevance_score": r.get("score", 0.0),
                "published": r.get("publish_at", ""),
            })
        return papers
    except Exception as e:
        return [{"error": f"DeepXiv search failed: {e}"}]


# ---------------------------------------------------------------------------
# 统一搜索接口
# ---------------------------------------------------------------------------

def search_papers(
    query: str,
    sources: list[str] | None = None,
    limit: int = 10,
) -> dict:
    """统一的学术论文搜索入口。

    同时搜索多来源（arXiv RSS 近期 + S2 语义搜索），合并去重后返回。

    Args:
        query: 搜索关键词
        sources: 来源列表，默认 ["arxiv", "s2"]
        limit: 每来源最大返回数

    Returns:
        {"papers": [...], "total": N, "source_counts": {...}}
    """
    sources = sources or ["arxiv", "s2"]
    all_papers: list[dict] = []
    counts = {}

    if "arxiv" in sources:
        try:
            # arXiv RSS 不太适合精确搜索，用关键词匹配标题
            recent = search_arxiv(hours=168, max_results=limit * 2)  # 最近7天
            q_lower = query.lower()
            matched = [
                p for p in recent
                if q_lower in p.get("title", "").lower()
                or q_lower in p.get("abstract", "").lower()
            ]
            for p in matched:
                p["_source"] = "arxiv"
            all_papers.extend(matched[:limit])
            counts["arxiv"] = len(matched)
        except Exception as e:
            counts["arxiv"] = f"error: {e}"

    if "s2" in sources:
        try:
            s2_results = search_s2(query, limit=limit)
            for p in s2_results:
                p["_source"] = "s2"
                # 确保字段一致
                p["arxiv_url"] = p.get("url", "")
                p["arxiv_id"] = (
                    (p.get("externalIds") or {}).get("ArXiv", "")
                    or _extract_arxiv_id(p.get("url", ""))
                )
            all_papers.extend(s2_results[:limit])
            counts["s2"] = len(s2_results)
        except Exception as e:
            counts["s2"] = f"error: {e}"

    # 去重（按 arxiv_id 或 title 近似）
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    unique = []
    for p in all_papers:
        pid = p.get("arxiv_id", "") or p.get("paperId", "")
        title = (p.get("title", "") or "").lower().strip()
        if pid and pid in seen_ids:
            continue
        if title and title in seen_titles:
            continue
        if pid:
            seen_ids.add(pid)
        if title:
            seen_titles.add(title)
        unique.append(p)

    return {
        "papers": unique,
        "total": len(unique),
        "source_counts": counts,
    }


def fetch_paper(arxiv_id: str) -> dict:
    """获取论文完整信息（详情 + 引用 + 参考文献）。

    Args:
        arxiv_id: arXiv ID

    Returns:
        包含 details、citations、references 的综合信息
    """
    result: dict[str, Any] = {"arxiv_id": arxiv_id}

    details = paper_details(arxiv_id)
    if "error" not in details:
        result["details"] = {
            "title": details.get("title", ""),
            "abstract": details.get("abstract", ""),
            "authors": [a.get("name", "") for a in (details.get("authors") or [])],
            "year": details.get("year"),
            "venue": details.get("venue", ""),
            "citation_count": details.get("citationCount", 0),
            "tldr": (details.get("tldr") or {}).get("text", "") if isinstance(details.get("tldr"), dict) else "",
            "fields_of_study": details.get("fieldsOfStudy", []),
            "arxiv_url": f"https://arxiv.org/abs/{_bare_arxiv_id(arxiv_id)}",
        }
    else:
        result["details_error"] = details.get("error")

    result["citations"] = paper_citations(arxiv_id, limit=20)
    result["references"] = paper_references(arxiv_id, limit=20)

    return result


def daily_arxiv(
    categories: list[str] | None = None,
    hours: int = 24,
    max_results: int = 20,
) -> list[dict]:
    """每日 arXiv 论文推荐。

    Args:
        categories: arXiv 分类列表
        hours: 时间窗口（小时）
        max_results: 最大返回数

    Returns:
        论文列表，按发布时间排序
    """
    papers = search_arxiv(hours=hours, categories=categories, max_results=max_results)
    # 按时间排序（最新的在前）
    papers.sort(key=lambda p: p.get("published", ""), reverse=True)
    return papers


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------

def main():
    """命令行入口"""
    import argparse

    parser = argparse.ArgumentParser(description="Cortexia 学术搜索工具")
    sub = parser.add_subparsers(dest="command", required=True)

    # search
    p_search = sub.add_parser("search", help="搜索学术论文")
    p_search.add_argument("query", help="搜索关键词")
    p_search.add_argument("--limit", type=int, default=10, help="返回数量")
    p_search.add_argument("--sources", nargs="+", default=["arxiv", "s2"], choices=["arxiv", "s2", "deepxiv"])

    # fetch
    p_fetch = sub.add_parser("fetch", help="获取论文详情")
    p_fetch.add_argument("arxiv_id", help="arXiv ID (如 2106.09685)")

    # daily
    p_daily = sub.add_parser("daily", help="每日 arXiv 论文")
    p_daily.add_argument("--hours", type=int, default=24, help="时间窗口（小时）")
    p_daily.add_argument("--categories", nargs="+", default=None, help="arXiv 分类")
    p_daily.add_argument("--limit", type=int, default=20, help="最大返回数")

    # s2
    p_s2 = sub.add_parser("s2", help="Semantic Scholar 子命令")
    p_s2.add_argument("action", choices=["search", "citations", "references", "recommend"])
    p_s2.add_argument("query_or_id", help="搜索词或 arXiv ID")
    p_s2.add_argument("--limit", type=int, default=10)
    p_s2.add_argument("--negative", nargs="+", default=None, help="负例 ID（仅 recommend）")

    args = parser.parse_args()

    if args.command == "search":
        result = search_papers(args.query, sources=args.sources, limit=args.limit)

    elif args.command == "fetch":
        result = fetch_paper(args.arxiv_id)

    elif args.command == "daily":
        result = daily_arxiv(categories=args.categories, hours=args.hours, max_results=args.limit)

    elif args.command == "s2":
        if args.action == "search":
            result = search_s2(args.query_or_id, args.limit)
        elif args.action == "citations":
            result = paper_citations(args.query_or_id)
        elif args.action == "references":
            result = paper_references(args.query_or_id)
        elif args.action == "recommend":
            result = recommend_papers([args.query_or_id], args.negative, args.limit)
        else:
            result = {}

    else:
        result = {}

    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
