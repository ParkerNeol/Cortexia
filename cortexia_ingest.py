#!/usr/bin/env python3
"""cortexia-ingest — 论文摄入管线

移植自 AutoSci (PKU DAIR Lab) 的 /ingest + /init 管线。
将论文摄入内化为 Cortexia 的自身能力：接受 arXiv URL / 本地 PDF / arXiv ID，
自动提取内容、生成结构化笔记、构建知识图谱边。

核心功能:
  - ingest_paper(): 主入口，自动识别来源并处理
  - fetch_arxiv_metadata(): 从 arXiv API 获取元数据
  - fetch_s2_metadata(): 从 Semantic Scholar 获取元数据
  - extract_pdf_text(): 从 PDF 提取文本内容
  - create_paper_note(): 生成结构化知识笔记

用法:
    from cortexia_ingest import ingest_paper
    result = ingest_paper("https://arxiv.org/abs/2605.31468", vault_dir=Path("."))
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ARXIV_API = "https://export.arxiv.org/api/query"
S2_API = "https://api.semanticscholar.org/graph/v1"
S2_API_KEY = ""

PAPER_DIR = "知识/papers"
STOP_WORDS = frozenset({
    "a", "an", "the", "of", "for", "in", "on", "with", "via",
    "and", "to", "by", "is", "are", "from", "that", "this",
    "its", "at", "as", "or", "be", "it", "not", "but", "we",
    "can", "do", "has", "have", "was", "were", "been", "our",
})

# ---------------------------------------------------------------------------
# PDF 提取尝试导入
# ---------------------------------------------------------------------------

try:
    import fitz  # PyMuPDF
    HAS_PYMUPDF = True
except ImportError:
    fitz = None
    HAS_PYMUPDF = False

try:
    import pypdf
    HAS_PYPDF = True
except ImportError:
    pypdf = None
    HAS_PYPDF = False


# ---------------------------------------------------------------------------
# Slug 生成
# ---------------------------------------------------------------------------

def slugify(title: str) -> str:
    """从标题生成 kebab-case slug。"""
    text = re.sub(r"[^a-z0-9\s]", " ", title.lower())
    words = text.split()
    keywords = [w for w in words if w not in STOP_WORDS and len(w) > 1]
    if not keywords:
        keywords = [w for w in words if w]
    if not keywords:
        return "untitled"
    return "-".join(keywords[:6])


# ---------------------------------------------------------------------------
# arXiv 元数据
# ---------------------------------------------------------------------------

def fetch_arxiv_metadata(arxiv_id: str) -> dict[str, Any]:
    """从 arXiv API 获取论文元数据。

    Args:
        arxiv_id: arXiv ID (如 "2605.31468")

    Returns:
        dict with title, authors, abstract, categories, published, updated, doi, links
    """
    url = f"{ARXIV_API}?id_list={arxiv_id}&max_results=1"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Cortexia-ingest/1.0",
        "Accept": "application/atom+xml",
    })

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read().decode("utf-8")
    except Exception as e:
        return {"_error": f"arXiv API request failed: {e}"}

    # 简单 XML 解析 (避免依赖)
    result: dict[str, Any] = {"arxiv_id": arxiv_id}

    def _xml_field(tag: str, text: str = data) -> str:
        m = re.search(f"<{tag}[^>]*>(.*?)</{tag}>", text, re.DOTALL)
        return m.group(1).strip() if m else ""

    def _xml_fields(tag: str, text: str = data) -> list[str]:
        return [m.strip() for m in re.findall(f"<{tag}[^>]*>(.*?)</{tag}>", text, re.DOTALL)]

    result["title"] = _xml_field("title").replace("\n", " ").strip()
    result["abstract"] = _xml_field("summary").replace("\n", " ").strip()

    # 作者
    authors = []
    for author_entry in re.findall(r"<author>(.*?)</author>", data, re.DOTALL):
        name = _xml_field("name", author_entry)
        if name:
            authors.append(name)
    result["authors"] = authors

    # 分类
    categories = _xml_fields("category", data)
    result["categories"] = [c for c in categories if c]

    # 日期
    result["published"] = _xml_field("published")
    result["updated"] = _xml_field("updated")

    # DOI / 链接
    for link in re.findall(r"<link[^>]*/>", data):
        href_m = re.search(r'href="([^"]+)"', link)
        title_m = re.search(r'title="([^"]+)"', link)
        if href_m:
            href = href_m.group(1)
            link_title = title_m.group(1) if title_m else ""
            if link_title == "doi":
                result["doi"] = href
            elif link_title != "alternate":
                result.setdefault("links", []).append({"href": href, "title": link_title})

    result["arxiv_url"] = f"https://arxiv.org/abs/{arxiv_id}"
    result["pdf_url"] = f"https://arxiv.org/pdf/{arxiv_id}"

    return result


# ---------------------------------------------------------------------------
# Semantic Scholar 元数据
# ---------------------------------------------------------------------------

def fetch_s2_metadata(arxiv_id: str) -> dict[str, Any]:
    """从 Semantic Scholar API 获取论文元数据。

    Args:
        arxiv_id: arXiv ID

    Returns:
        dict with paperId, title, abstract, citationCount, venue, tldr, etc.
    """
    headers = {"User-Agent": "Cortexia-ingest/1.0"}
    if S2_API_KEY:
        headers["x-api-key"] = S2_API_KEY
        rate_limit = 1.0
    else:
        rate_limit = 3.1  # 未认证限速

    url = f"{S2_API}/paper/ArXiv:{arxiv_id}?fields=title,abstract,year,authors,citationCount,influentialCitationCount,venue,externalIds,tldr,publicationDate,referenceCount,fieldsOfStudy"
    try:
        resp = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(resp, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        time.sleep(rate_limit)
        return data
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"_not_found": True, "_error": f"Paper {arxiv_id} not found on Semantic Scholar"}
        return {"_error": f"S2 API HTTP {e.code}: {e.reason[:200]}"}
    except Exception as e:
        return {"_error": f"S2 API request failed: {e}"}


# ---------------------------------------------------------------------------
# PDF 文本提取
# ---------------------------------------------------------------------------

def extract_pdf_text(pdf_path: Path) -> str:
    """从 PDF 提取文本内容。

    优先使用 PyMuPDF (fitz)，回退到 pypdf。

    Args:
        pdf_path: PDF 文件路径

    Returns:
        提取的文本内容
    """
    if not pdf_path.exists():
        return ""

    text_parts: list[str] = []

    if HAS_PYMUPDF:
        try:
            doc = fitz.open(pdf_path)
            for page in doc:
                text_parts.append(page.get_text())
            doc.close()
            return "\n\n".join(text_parts)
        except Exception:
            pass

    if HAS_PYPDF:
        try:
            reader = pypdf.PdfReader(pdf_path)
            for page in reader.pages:
                t = page.extract_text()
                if t:
                    text_parts.append(t)
            return "\n\n".join(text_parts)
        except Exception:
            pass

    return ""  # 无可用 PDF 解析器


def download_arxiv_pdf(arxiv_id: str, dest_dir: Path) -> Path | None:
    """下载 arXiv 论文 PDF 到本地。

    Args:
        arxiv_id: arXiv ID
        dest_dir: 目标目录

    Returns:
        下载后的 PDF 路径，失败返回 None
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = dest_dir / f"{arxiv_id}.pdf"

    if pdf_path.exists():
        return pdf_path  # 已存在

    url = f"https://arxiv.org/pdf/{arxiv_id}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Cortexia-ingest/1.0",
        "Accept": "application/pdf",
    })

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            pdf_path.write_bytes(resp.read())
        return pdf_path
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 论文笔记生成
# ---------------------------------------------------------------------------

def create_paper_note(
    metadata: dict[str, Any],
    content: str = "",
    vault_dir: Path = Path("."),
) -> dict[str, Any]:
    """生成结构化论文笔记并保存到知识库。

    Args:
        metadata: 论文元数据 (title, authors, abstract, ...)
        content: 提取的正文文本
        vault_dir: vault 根目录

    Returns:
        {"success": True, "path": "...", "slug": "..."}
    """
    title = metadata.get("title", "Untitled")
    slug = slugify(title)
    arxiv_id = metadata.get("arxiv_id", "")

    # 构建 frontmatter
    authors = metadata.get("authors", [])
    if isinstance(authors, list):
        author_str = ", ".join(authors)
    else:
        author_str = str(authors)

    categories = metadata.get("categories", [])
    if isinstance(categories, list):
        cat_str = ", ".join(categories)
    else:
        cat_str = str(categories)

    paper_dir = vault_dir / PAPER_DIR
    paper_dir.mkdir(parents=True, exist_ok=True)
    note_path = paper_dir / f"{slug}.md"

    # 如果已存在，不覆盖
    if note_path.exists():
        return {"success": True, "path": str(note_path.relative_to(vault_dir)), "slug": slug, "exists": True}

    # 正文摘要 (前 5000 字符)
    content_excerpt = content[:5000].strip()
    if content:
        content_excerpt = f"\n\n## 正文摘要\n\n{content_excerpt}..."

    # TLDR
    tldr = ""
    if metadata.get("tldr"):
        if isinstance(metadata["tldr"], dict):
            tldr = metadata["tldr"].get("text", "")
        else:
            tldr = str(metadata["tldr"])
    tldr_section = f"\n\n> **TL;DR:** {tldr}" if tldr else ""

    # 引用信息
    citation_count = metadata.get("citationCount") or metadata.get("citation_count", 0)
    ref_count = metadata.get("referenceCount", 0)
    venue = metadata.get("venue", "")

    note_content = f"""---
title: "{title}"
slug: {slug}
type: paper
arxiv_id: "{arxiv_id}"
authors: "{author_str}"
year: {metadata.get("year", "?")}
venue: "{venue}"
categories: "{cat_str}"
tags: [{', '.join(f'"{c}"' for c in (categories[:5] if isinstance(categories, list) else []))}]
citations: {citation_count}
references: {ref_count}
ingested: {datetime.now().strftime("%Y-%m-%d %H:%M")}
---

# {title}

**作者:** {author_str}
**年份:** {metadata.get("year", "?")}
**引用:** {citation_count} | **参考文献:** {ref_count}
**链接:** [{metadata.get("arxiv_url", "")}]({metadata.get("arxiv_url", "")}){f" | DOI: {metadata['doi']}" if metadata.get("doi") else ""}

## 摘要

{metadata.get("abstract", "无摘要")}{tldr_section}{content_excerpt}
"""

    try:
        note_path.write_text(note_content.strip() + "\n", encoding="utf-8")
        return {
            "success": True,
            "path": str(note_path.relative_to(vault_dir)),
            "slug": slug,
            "title": title,
        }
    except OSError as e:
        return {"success": False, "error": f"写入笔记失败: {e}"}


# ---------------------------------------------------------------------------
# 论文 ID 解析
# ---------------------------------------------------------------------------

_ARXIV_NEW_ID = re.compile(r"(\d{4}\.\d{4,5}(?:v\d+)?)")
_ARXIV_OLD_ID = re.compile(r"([a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)", re.IGNORECASE)


def resolve_source(source: str) -> dict[str, Any]:
    """解析论文来源，返回标准化的 arXiv ID 和信息。

    Args:
        source: arXiv URL / arXiv ID / 本地 PDF 路径 / DOI

    Returns:
        {"type": "arxiv"|"pdf"|"unknown", "arxiv_id": "..."|None, "path": Path|None}
    """
    source = source.strip()

    # arXiv URL: https://arxiv.org/abs/XXXX.XXXXX
    arxiv_match = re.search(r"arxiv\.org/(?:abs|pdf)/(\S+)", source)
    if arxiv_match:
        raw_id = arxiv_match.group(1).rstrip("/")
        raw_id = re.sub(r"v\d+$", "", raw_id)
        return {"type": "arxiv", "arxiv_id": raw_id}

    # arXiv URL: https://arxiv.org/abs/astro-ph/XXXXXXX
    arxiv_old = re.search(r"arxiv\.org/(?:abs|pdf)/([a-z\-]+/\d{7})", source)
    if arxiv_old:
        raw_id = arxiv_old.group(1)
        return {"type": "arxiv", "arxiv_id": raw_id}

    # 纯 arXiv ID (新格式)
    new_match = _ARXIV_NEW_ID.match(source)
    if new_match:
        raw_id = re.sub(r"v\d+$", "", new_match.group(1))
        return {"type": "arxiv", "arxiv_id": raw_id}

    # 纯 arXiv ID (旧格式)
    old_match = _ARXIV_OLD_ID.match(source)
    if old_match:
        return {"type": "arxiv", "arxiv_id": old_match.group(1)}

    # 本地 PDF
    pdf_candidate = Path(source)
    if pdf_candidate.exists() and pdf_candidate.suffix.lower() == ".pdf":
        return {"type": "pdf", "path": pdf_candidate.resolve()}

    # 本地 PDF (相对于 vault)
    if not pdf_candidate.exists():
        pdf_candidate = Path("待处理") / source
        if pdf_candidate.exists() and pdf_candidate.suffix.lower() == ".pdf":
            return {"type": "pdf", "path": pdf_candidate.resolve()}

    return {"type": "unknown", "error": f"无法解析来源: {source}"}


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def ingest_paper(
    source: str,
    vault_dir: Path = Path("."),
    download_pdf: bool = True,
    extract_text: bool = True,
    add_to_graph: bool = True,
) -> dict[str, Any]:
    """摄入论文：解析来源 → 获取元数据 → 提取内容 → 生成笔记 → 图谱关联。

    Args:
        source: arXiv URL / arXiv ID / PDF 路径
        vault_dir: vault 根目录
        download_pdf: 是否下载 PDF
        extract_text: 是否提取 PDF 文本
        add_to_graph: 是否添加到知识图谱

    Returns:
        dict with status, path, slug, metadata
    """
    # 1. 解析来源
    resolved = resolve_source(source)
    if resolved.get("error"):
        return {"success": False, "error": resolved["error"]}

    arxiv_id = resolved.get("arxiv_id", "")
    pdf_path: Path | None = resolved.get("path")

    # 2. 获取元数据
    metadata: dict[str, Any] = {}

    if arxiv_id:
        # arXiv API
        arxiv_meta = fetch_arxiv_metadata(arxiv_id)
        if "_error" not in arxiv_meta:
            metadata.update(arxiv_meta)

        # Semantic Scholar (补全)
        s2_meta = fetch_s2_metadata(arxiv_id)
        if "_error" not in s2_meta and "_not_found" not in s2_meta:
            # 合并 (arXiv 优先)
            for key in ("citationCount", "influentialCitationCount", "venue", "tldr",
                        "referenceCount", "fieldsOfStudy", "publicationDate", "paperId"):
                if key in s2_meta and key not in metadata:
                    metadata[key] = s2_meta[key]
            if "authors" in s2_meta and not metadata.get("authors"):
                metadata["authors"] = [a.get("name", "") for a in s2_meta["authors"] if isinstance(a, dict)]
            if "year" not in metadata and "year" in s2_meta:
                metadata["year"] = s2_meta["year"]
    elif pdf_path:
        # 本地 PDF: 尝试从文件名提取 arXiv ID
        stem = pdf_path.stem
        id_match = _ARXIV_NEW_ID.match(stem) or _ARXIV_OLD_ID.match(stem)
        if id_match:
            arxiv_id = re.sub(r"v\d+$", "", id_match.group(1))
            metadata.update(fetch_arxiv_metadata(arxiv_id))
        else:
            # 无元数据，用文件名
            metadata["title"] = stem.replace("_", " ").replace("-", " ").title()
            metadata["authors"] = []
            metadata["year"] = ""
            metadata["abstract"] = ""

    if not metadata.get("title"):
        # 最后回退
        metadata["title"] = resolved.get("arxiv_id", "untitled") or (pdf_path.stem if pdf_path else "untitled")
        metadata["authors"] = []
        metadata["year"] = ""
        metadata["abstract"] = ""

    metadata["arxiv_id"] = arxiv_id or ""

    # 3. 下载 PDF (如果是 arXiv 且需要下载)
    if arxiv_id and download_pdf:
        pdf_dir = vault_dir / PAPER_DIR
        dl_path = download_arxiv_pdf(arxiv_id, pdf_dir)
        if dl_path:
            pdf_path = dl_path

    # 4. 提取文本
    content = ""
    if extract_text and pdf_path and pdf_path.exists():
        content = extract_pdf_text(pdf_path)

    # 5. 创建笔记
    note_result = create_paper_note(metadata, content, vault_dir)
    if not note_result.get("success"):
        return note_result

    # 5a. 自动补链
    try:
        import importlib.util as _cx_util
        _spec = _cx_util.spec_from_file_location("_cx_link", str(vault_dir / "cortexia-ai.py"))
        _cx_mod = _cx_util.module_from_spec(_spec)
        _spec.loader.exec_module(_cx_mod)
        _np = vault_dir / note_result["path"]
        if _np.exists():
            _cx_mod.auto_link_new_note(_np, vault_dir, _cx_mod.get_config(), "fast")
    except Exception:
        pass

    # 5b. 对于大论文，从正文中分块提取知识点笔记
    knowlege_extracted = 0
    if content and len(content) > 12000:
        print(f"  论文正文 {len(content)} 字符，正在分块提取知识点...")
        try:
            import importlib.util as _cx_util
            _spec = _cx_util.spec_from_file_location("_cx", str(vault_dir / "cortexia-ai.py"))
            _cx_mod = _cx_util.module_from_spec(_spec)
            _spec.loader.exec_module(_cx_mod)

            cfg = _cx_mod.get_config()
            _chunk_bks = _cx_mod.get_backends_for_tier(cfg)
            _chunk_bk = _chunk_bks[0] if _chunk_bks else None
            # Scale chunk size for small-context local models
            _ck_size = 12000
            if _chunk_bk:
                _ctx = _chunk_bk.get("context_size", 0) or 4096
                _ck_size = max(2000, min(12000, int(_ctx / 0.7 * 0.6)))
            system_prompt = _cx_mod._EXTRACTION_SYSTEM_PROMPT
            user_prompt_tpl = _cx_mod._EXTRACTION_USER_PROMPT
            chunks = _cx_mod.chunk_text(content, max_chars=_ck_size)
            seen_slugs: set[str] = set()

            for chunk_idx, chunk_text, cs, ce in chunks:
                label_pct = f" ({cs/len(content)*100:.0f}-{ce/len(content)*100:.0f}%)"
                print(f"    论文提取 [{chunk_idx+1}/{len(chunks)}]{label_pct}...", end="", flush=True)
                up = user_prompt_tpl.format(extracted_text=chunk_text)
                api_result = None
                if _chunk_bk:
                    _extra = f"{_chunk_bk['endpoint']}|{_chunk_bk['model']}"
                    api_result = _cx_mod.call_llm(
                        system_prompt, up,
                        _chunk_bk["api_key"], _chunk_bk["type"], _extra,
                    )
                if not api_result or api_result.startswith("ERROR:"):
                    try:
                        import cortexia_llm_ops as _llm_ops
                        api_result = _llm_ops.call_operation("note.ingest", system_prompt, up)
                    except Exception:
                        api_result = ""
                    if not api_result:
                        api_result = _cx_mod.call_llm_with_failover(cfg, system_prompt, up)
                if not api_result or api_result.strip() == "NO_EXPERIENCE_FOUND":
                    print(" 无内容", flush=True)
                    continue
                type_blocks = _cx_mod.parse_multi_type_result(api_result)
                if not type_blocks:
                    print(" 解析失败", flush=True)
                    continue
                new_c = 0
                for note_type, fm, body in type_blocks:
                    title = fm.get("title", "") or fm.get("topic", "") or fm.get("novelty", "") or metadata.get("title", "paper")
                    slug = _cx_mod.slugify(title)
                    if not slug or slug == "untitled":
                        slug = _cx_mod.slugify(metadata.get("title", "paper"))[:20]
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                    note_path = _cx_mod.write_typed_note(note_type, fm, body, slug, vault_dir)
                    knowlege_extracted += 1
                    new_c += 1
                    try:
                        _cx_mod.auto_link_new_note(note_path, vault_dir, cfg, "fast")
                    except Exception:
                        pass
                print(f" +{new_c}条", flush=True)
        except Exception as e:
            print(f"  论文知识提取出错（不影响主流程）: {e}")

    # 6. 添加到知识图谱
    graph_edge = None
    if add_to_graph:
        try:
            from cortexia_knowledge_graph import KnowledgeGraph
            kg = KnowledgeGraph(vault_dir)
            slug = note_result.get("slug", "")

            # 添加论文实体
            kg.add_entity("papers", slug, {
                "title": metadata.get("title", ""),
                "arxiv_id": arxiv_id,
                "year": metadata.get("year", ""),
            })

            # 关联引用关系 (如果 S2 有返回)
            if metadata.get("citationCount"):
                kg.add_edge(
                    f"papers/{slug}",
                    f"papers/{slug}",
                    "related_to",
                )

            graph_edge = {"entity": f"papers/{slug}", "added": True}
        except Exception as e:
            graph_edge = {"error": str(e)}

    # 新体系：笔记直接存为文件，链图仅记录会话项目

    return {
        "success": True,
        "path": note_result.get("path", ""),
        "slug": note_result.get("slug", ""),
        "title": metadata.get("title", ""),
        "arxiv_id": arxiv_id,
        "authors": metadata.get("authors", []),
        "citation_count": metadata.get("citationCount", 0),
        "graph": graph_edge,
        "knowledge_notes_extracted": knowlege_extracted,
    }


# ---------------------------------------------------------------------------
# 批量摄入 (从 arXiv RSS 或 S2 结果列表)
# ---------------------------------------------------------------------------

def ingest_papers_from_results(
    results: list[dict[str, Any]],
    vault_dir: Path = Path("."),
    max_papers: int = 5,
) -> list[dict[str, Any]]:
    """从搜索结果批量摄入论文。

    Args:
        results: 论文结果列表 (来自 search_academic)
        vault_dir: vault 根目录
        max_papers: 最大摄入数量

    Returns:
        摄入结果列表
    """
    ingested = []
    for paper in results[:max_papers]:
        source = paper.get("arxiv_id") or paper.get("url") or paper.get("title", "")
        if not source:
            continue
        result = ingest_paper(source, vault_dir)
        ingested.append(result)
    return ingested


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Cortexia 论文摄入工具")
    parser.add_argument("source", help="arXiv URL / arXiv ID / PDF 路径")
    parser.add_argument("--vault", default=".", help="Vault 根目录 (默认当前目录)")
    parser.add_argument("--no-pdf", action="store_true", help="不下载 PDF")
    parser.add_argument("--no-extract", action="store_true", help="不提取文本")
    parser.add_argument("--no-graph", action="store_true", help="不添加到知识图谱")
    args = parser.parse_args()

    result = ingest_paper(
        args.source,
        vault_dir=Path(args.vault),
        download_pdf=not args.no_pdf,
        extract_text=not args.no_extract,
        add_to_graph=not args.no_graph,
    )

    print(json.dumps(result, indent=2, ensure_ascii=False))

    if result.get("success"):
        print(f"\n✓ 论文笔记已创建: {result.get('path', '')}")
        if result.get("graph"):
            print(f"  图谱实体: papers/{result.get('slug', '')}")
    else:
        print(f"\n✗ 失败: {result.get('error', '未知错误')}")


if __name__ == "__main__":
    main()
