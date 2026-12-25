#!/usr/bin/env python3
"""cortexia_watch — 关注领域的信息聚合。

按 .cortexia/watch_sources.json 扫描 RSS / 网页，用指纹去重，
再用 LLM 按用户兴趣筛一遍并写一句摘要，攒到每天固定时间发一条 digest。

配置示例放在 DEFAULT_SOURCES；首次运行会落一份到 .cortexia/watch_sources.json。
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import cortexia_outbox as outbox

VAULT_DIR = outbox.VAULT_DIR
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36")

DEFAULT_TOPICS = ["人工智能", "AI", "嵌入式", "芯片", "机器人", "大模型", "具身智能"]

DEFAULT_SOURCES = [
    {
        "id": "example-news",
        "name": "示例新闻源",
        "type": "html",
        "url": "https://example.com/news/",
        "interval_hours": 6,
        "topics": ["人工智能", "AI", "嵌入式", "芯片", "机器人", "讲座", "学术"],
        "include": "新闻|讲座|通知|学术|智能|科技|研究",
        "exclude": "登录|English|无障碍",
        "min_title_len": 6,
        "render": False,
        "enabled": True,
    },
    {
        "id": "arxiv-cs-ai",
        "name": "arXiv cs.AI",
        "type": "rss",
        "url": "http://export.arxiv.org/rss/cs.AI",
        "interval_hours": 12,
        "topics": ["LLM", "agent", "reasoning", "multimodal", "embedded", "robot"],
        "enabled": True,
    },
]

MAX_SEEN = 1000
MAX_PENDING = 30
PENDING_TTL_DAYS = 2


# ---------------------------------------------------------------------------
# 配置与状态
# ---------------------------------------------------------------------------

def sources_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "watch_sources.json"


def state_path(root: str | Path | None = None) -> Path:
    return outbox.proactive_dir(root) / "watch_state.json"


def load_sources_doc(root: str | Path | None = None) -> dict:
    path = sources_path(root)
    if not path.exists():
        return {"topics": list(DEFAULT_TOPICS),
                "sources": [dict(s) for s in DEFAULT_SOURCES]}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, list):
        data = {"sources": data}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("topics", list(DEFAULT_TOPICS))
    data["sources"] = [s for s in (data.get("sources") or [])
                       if isinstance(s, dict)]
    return data


def save_sources_doc(doc: dict, root: str | Path | None = None) -> Path:
    path = sources_path(root)
    outbox.atomic_write_json(path, doc)
    return path


def load_sources(root: str | Path | None = None) -> list[dict]:
    return load_sources_doc(root)["sources"]


def ensure_sources_file(root: str | Path | None = None) -> Path:
    path = sources_path(root)
    if not path.exists():
        save_sources_doc(load_sources_doc(root), root)
    return path


def upsert_source(source: dict, root: str | Path | None = None) -> tuple[dict, str]:
    """按 id 新增或合并一个信息源，返回 (条目, "added"|"updated")。"""
    sid = str(source.get("id") or "").strip()
    if not sid:
        raise ValueError("source.id 不能为空")
    doc = load_sources_doc(root)
    sources = doc["sources"]
    for index, existing in enumerate(sources):
        if existing.get("id") == sid:
            sources[index] = {**existing, **source}
            save_sources_doc(doc, root)
            return sources[index], "updated"
    sources.append(dict(source))
    save_sources_doc(doc, root)
    return sources[-1], "added"


def remove_source(source_id: str, root: str | Path | None = None) -> dict | None:
    doc = load_sources_doc(root)
    removed = next((s for s in doc["sources"] if s.get("id") == source_id), None)
    if removed is None:
        return None
    doc["sources"] = [s for s in doc["sources"] if s.get("id") != source_id]
    save_sources_doc(doc, root)
    return removed


def _empty_state() -> dict:
    return {"sources": {}}


def load_state(root: str | Path | None = None) -> dict:
    path = state_path(root)
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        return _empty_state()
    return data


def save_state(state: dict, root: str | Path | None = None) -> None:
    outbox.atomic_write_json(state_path(root), state)


def _source_state(state: dict, source_id: str) -> dict:
    sources = state.setdefault("sources", {})
    entry = sources.setdefault(source_id, {})
    entry.setdefault("last_scan", "")
    entry.setdefault("seen", [])
    entry.setdefault("failures", 0)
    entry.setdefault("muted_until", "")
    entry.setdefault("pending", [])
    return entry


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

def _http_get_text(url: str) -> str:
    import requests

    response = requests.get(url, timeout=20, headers={"User-Agent": UA})
    response.raise_for_status()
    if not response.encoding or response.encoding.lower() == "iso-8859-1":
        response.encoding = response.apparent_encoding or "utf-8"
    return response.text


def _local(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1].lower()


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split())


def _strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return " ".join(unescape(text).split())


def parse_rss(text: str) -> list[dict]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        for child in list(el):
            name = _local(child.tag)
            if name == "link":
                fields.setdefault("link", (child.text or "").strip()
                                  or child.attrib.get("href", ""))
            elif name in ("title", "description", "summary", "content",
                          "pubdate", "updated", "published"):
                fields.setdefault(name, _text(child))
        title = _strip_html(fields.get("title", ""))
        link = fields.get("link", "").strip()
        summary = _strip_html(fields.get("description", "")
                              or fields.get("summary", "")
                              or fields.get("content", ""))
        published = (fields.get("pubdate", "") or fields.get("updated", "")
                     or fields.get("published", "")).strip()
        if title and link:
            items.append({"title": title, "url": link, "summary": summary[:500],
                          "published": published})
    return items


_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
              "link", "meta", "param", "source", "track", "wbr"}
_TITLE_CLASSES = {"tit", "title", "subject", "name", "biaoti"}
_SUMMARY_CLASSES = {"desc", "description", "summary", "abstract", "intro", "zhaiyao"}
_DATE_CLASSES = {"date", "time", "riqi"}


class _LinkParser(HTMLParser):
    """从 <a> 里取链接文本；有 .tit/.desc/.date 这类 class 时按字段拆开。

    高校站点的列表项通常是 <a><div class="tit">标题</div><div class="date">…
    </div></a>，直接拼文本会把日期和摘要混进标题，所以优先读结构化字段。
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []
        self._href = ""
        self._chunks: list[str] = []
        self._open: list[tuple[str, str]] = []
        self._fields: dict[str, list[str]] = {}

    @staticmethod
    def _field_for(attrs) -> str:
        tokens = set((dict(attrs).get("class") or "").lower().split())
        if tokens & _TITLE_CLASSES:
            return "title"
        if tokens & _SUMMARY_CLASSES:
            return "summary"
        if tokens & _DATE_CLASSES:
            return "date"
        return ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "a":
            self._href = (dict(attrs).get("href") or "").strip()
            self._chunks = []
            self._open = []
            self._fields = {}
            return
        if self._href and tag not in _VOID_TAGS:
            self._open.append((tag, self._field_for(attrs)))

    def handle_data(self, data):
        if not self._href:
            return
        self._chunks.append(data)
        for _, field in reversed(self._open):
            if field:
                self._fields.setdefault(field, []).append(data)
                break

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a":
            self._finish()
            return
        if not self._href or tag in _VOID_TAGS:
            return
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                break

    def _finish(self):
        href = self._href
        chunks = self._chunks
        fields = self._fields
        self._href = ""
        self._chunks = []
        self._open = []
        self._fields = {}
        if not href:
            return

        def joined(key: str) -> str:
            return " ".join(" ".join(fields.get(key) or []).split())

        title = joined("title") or " ".join("".join(chunks).split())
        if not title:
            return
        self.links.append({
            "title": title,
            "url": href,
            "summary": joined("summary"),
            "published": _normalize_date(joined("date")),
        })


def _normalize_date(text: str) -> str:
    match = re.match(r"^(\d{4})[-/.](\d{1,2})\s+(\d{1,2})$", text)
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    match = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", text)
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return text


def parse_html(text: str, base_url: str = "", include: str = "",
               exclude: str = "", min_title_len: int = 4,
               url_include: str = "", url_exclude: str = "") -> list[dict]:
    parser = _LinkParser()
    try:
        parser.feed(text)
    except Exception:  # noqa: BLE001 - 页面再乱也别拖垮扫描
        pass
    items = []
    seen_urls = set()
    for link in parser.links:
        title = link["title"]
        url = urljoin(base_url, link["url"])
        if not url.startswith(("http://", "https://")):
            continue
        if url_include and not re.search(url_include, url, re.I):
            continue
        if url_exclude and re.search(url_exclude, url, re.I):
            continue
        if len(title) < min_title_len:
            continue
        if include and not re.search(include, title, re.I):
            continue
        if exclude and re.search(exclude, title, re.I):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        items.append({"title": title, "url": url,
                      "summary": link["summary"][:500],
                      "published": link["published"]})
    return items


def _render_html(source: dict) -> list[dict]:
    """JS 渲染页面：用 Playwright 读链接。只在源配置 render=true 时调用。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=UA, locale="zh-CN")
            page.goto(source["url"], wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)
            rows = page.eval_on_selector_all(
                "a", "els => els.map(e => [e.innerText, e.href])")
        finally:
            browser.close()
    items = []
    for title, href in rows:
        title = " ".join((title or "").split())
        if title:
            items.append({"title": title, "url": href,
                          "summary": "", "published": ""})
    return items


def fetch_items(source: dict, fetch=None) -> list[dict]:
    kind = str(source.get("type") or "rss").lower()
    url = str(source.get("url") or "").strip()
    if not url:
        return []
    include = str(source.get("include") or "")
    exclude = str(source.get("exclude") or "")
    url_include = str(source.get("url_include") or "")
    url_exclude = str(source.get("url_exclude") or "")
    if kind == "html" and source.get("render"):
        items = _render_html(source)
    else:
        text = (fetch or _http_get_text)(url)
        items = parse_rss(text) if kind == "rss" else parse_html(
            text, base_url=url,
            include=include, exclude=exclude,
            min_title_len=int(source.get("min_title_len") or 4),
            url_include=url_include, url_exclude=url_exclude,
        )
    if kind == "html" and source.get("render"):
        items = [it for it in items
                 if (not include or re.search(include, it["title"], re.I))
                 and (not exclude or not re.search(exclude, it["title"], re.I))
                 and (not url_include or re.search(url_include, it["url"], re.I))
                 and (not url_exclude or not re.search(url_exclude, it["url"], re.I))]
    limit = int(source.get("max_per_source") or 50)
    return items[:limit]


def fingerprint(item: dict) -> str:
    title = re.sub(r"\s+", "", item.get("title", "")).lower()
    url = str(item.get("url", "")).strip().lower()
    return hashlib.sha1(f"{title}|{url}".encode("utf-8")).hexdigest()


def _published_date(item: dict) -> date | None:
    match = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})",
                     str(item.get("published") or "").strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 相关性
# ---------------------------------------------------------------------------

def _parse_hm(text: str) -> int:
    try:
        hour, minute = str(text).split(":")[:2]
        return int(hour) * 60 + int(minute)
    except (ValueError, IndexError, TypeError):
        return 18 * 60 + 30


def profile_text(root: str | Path | None = None, limit: int = 10) -> str:
    base = Path(root or VAULT_DIR) / "memory"
    chunks = []
    for folder in ("about-user", "兴趣", "偏好"):
        directory = base / folder
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.md"))[:limit]:
            try:
                text = path.read_text(encoding="utf-8")[:300]
            except OSError:
                continue
            if text.strip():
                chunks.append(text.strip())
    return "\n".join(chunks)[:2000]


_SYSTEM = (
    "你是信息筛选器。根据用户的关注领域，从候选条目里挑出真正相关的，"
    "并给每条写一句中文摘要。只输出 JSON 数组。"
)


def _parse_selection(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return []
    return [item for item in data if isinstance(item, dict)]


def score_items(items: list[dict], topics: list[str], profile: str,
                call_llm=None, max_items: int = 8,
                avoid: list[str] | None = None) -> list[dict]:
    if not items:
        return []
    call_llm = call_llm or _default_call_llm
    listing = "\n".join(
        f"{i}. {item['title']}\n   {(item.get('summary') or '')[:200]}"
        for i, item in enumerate(items)
    )
    avoid_line = ""
    if avoid:
        avoid_line = f"用户不想看到：{'、'.join(str(a) for a in avoid)}\n"
    user = (
        f"用户关注：{'、'.join(topics) if topics else '（未指定）'}\n"
        f"{avoid_line}"
        f"用户画像：\n{profile or '（无）'}\n\n"
        f"候选条目：\n{listing}\n\n"
        "输出格式：[{\"id\": 0, \"summary\": \"一句中文摘要\"}]。"
        f"只保留确实相关、且不涉及用户不想看主题的条目，最多 {max_items} 条；都不相关就输出 []。"
        "不要输出 JSON 以外的文字。"
    )
    raw = call_llm(_SYSTEM, user, "fast")
    selected = []
    for row in _parse_selection(raw):
        try:
            index = int(row.get("id"))
        except (TypeError, ValueError):
            continue
        if not 0 <= index < len(items):
            continue
        original = items[index]
        summary = str(row.get("summary") or "").strip()
        selected.append({
            "title": original["title"],
            "url": original["url"],
            "summary": summary or (original.get("summary") or "")[:160],
            "published": original.get("published", ""),
        })
        if len(selected) >= max_items:
            break
    if selected:
        return selected

    # LLM 失败或没选出：按关键词兜底，至少不丢信息
    lowered = [(it, f"{it.get('title','')} {it.get('summary','')}".lower())
               for it in items]
    matched = [it for it, text in lowered
               if any(t.lower() in text for t in topics if t)]
    pool = matched or items[:3]
    return [{**it, "summary": (it.get("summary") or "")[:160]}
            for it in pool[:max_items]]


def _default_call_llm(system: str, user: str, tier: str = "") -> str:
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("watch.filter", system, user)
            if text:
                return text
    except Exception:
        pass
    try:
        from cortexia_session_extract import _call_llm
        return _call_llm(system, user, tier=tier)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------

def _global_topics(root: str | Path | None = None) -> list[str]:
    return [str(t) for t in (load_sources_doc(root).get("topics")
                             or DEFAULT_TOPICS)]


def scan_sources(sources: list[dict], state: dict,
                 now: datetime | None = None,
                 root: str | Path | None = None,
                 cfg: dict | None = None,
                 fetch=None, call_llm=None,
                 force: bool = False) -> dict:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    watch_cfg = cfg.get("watch") or {}
    default_interval = float(watch_cfg.get("default_interval_hours", 4))
    max_items = int(watch_cfg.get("max_items", 8))
    profile = profile_text(root)
    learned_topics: list[str] = []
    avoid_topics: list[str] = []
    if watch_cfg.get("use_interest_profile", True):
        try:
            import cortexia_interest as interest

            prof = interest.build(root, cfg)
            learned_topics = list(prof.get("topics") or [])
            avoid_topics = list(prof.get("avoid") or [])
            text = interest.profile_text(prof)
            if text:
                profile = text
        except Exception:
            pass
    global_topics = _global_topics(root)

    stats = {"scanned": 0, "skipped": 0, "failed": 0, "new": 0, "kept": 0}
    for source in sources:
        sid = str(source.get("id") or "").strip()
        if not sid or not source.get("enabled", True):
            continue
        entry = _source_state(state, sid)
        muted_until = outbox.parse_iso(entry.get("muted_until", ""))
        if muted_until and muted_until > now:
            stats["skipped"] += 1
            continue
        last = outbox.parse_iso(entry.get("last_scan", ""))
        interval = float(source.get("interval_hours") or default_interval)
        if not force and last and now - last < timedelta(hours=interval):
            stats["skipped"] += 1
            continue

        entry["last_scan"] = outbox.to_iso(now)
        stats["scanned"] += 1
        try:
            items = fetch_items(source, fetch=fetch)
        except Exception:  # noqa: BLE001 - 单源失败不影响其它
            entry["failures"] = int(entry.get("failures", 0)) + 1
            stats["failed"] += 1
            if entry["failures"] >= 3:
                entry["muted_until"] = outbox.to_iso(now + timedelta(hours=24))
                entry["failures"] = 0
            continue
        entry["failures"] = 0

        max_age = int(source.get("max_age_days") or 0)
        if max_age > 0:
            cutoff_day = now.date() - timedelta(days=max_age)
            kept = []
            for item in items:
                published = _published_date(item)
                if published is None or published >= cutoff_day:
                    kept.append(item)
            items = kept

        seen = set(entry.get("seen") or [])
        fresh = []
        for item in items:
            fp = fingerprint(item)
            if fp in seen:
                continue
            seen.add(fp)
            fresh.append((fp, item))
        entry["seen"] = list(entry.get("seen") or []) + [fp for fp, _ in fresh]
        entry["seen"] = entry["seen"][-MAX_SEEN:]
        stats["new"] += len(fresh)

        if not fresh:
            continue
        base_topics = [str(t) for t in (source.get("topics") or global_topics)]
        topics = list(dict.fromkeys(base_topics + learned_topics))
        selected = score_items([item for _, item in fresh], topics, profile,
                               call_llm=call_llm, max_items=max_items,
                               avoid=avoid_topics)
        pending = list(entry.get("pending") or [])
        known = {item.get("url") for item in pending}
        for item in selected:
            if item.get("url") in known:
                continue
            pending.append({
                "title": item["title"],
                "url": item["url"],
                "summary": item.get("summary", ""),
                "published": item.get("published", ""),
                "source_id": sid,
                "source_name": source.get("name") or sid,
                "collected_at": outbox.to_iso(now),
            })
            known.add(item.get("url"))
        entry["pending"] = pending[-MAX_PENDING:]
        stats["kept"] += len(selected)

    return stats


# ---------------------------------------------------------------------------
# 摘要
# ---------------------------------------------------------------------------

def _digest_enabled(cfg: dict) -> bool:
    return bool((cfg.get("watch") or {}).get("digest_enabled", False))


def _digest_due(now: datetime, cfg: dict) -> bool:
    at = str((cfg.get("watch") or {}).get("digest_at") or "18:30")
    return now.hour * 60 + now.minute >= _parse_hm(at)


def _digest_sent(now: datetime, root: str | Path | None) -> bool:
    key = f"digest:{now.strftime('%Y-%m-%d')}"
    ledger = outbox.load_ledger(root)
    return key in (ledger.get("keys") or {})


def _fair_pick(entries: list[dict], limit: int) -> list[dict]:
    """按来源轮转取条目，避免一个高产源把其它源挤出当天的摘要。"""
    buckets: dict[str, list[dict]] = {}
    order: list[str] = []
    for item in entries:
        key = str(item.get("source_id") or "")
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(item)
    picked: list[dict] = []
    while len(picked) < limit and any(buckets[key] for key in order):
        for key in order:
            if buckets[key] and len(picked) < limit:
                picked.append(buckets[key].pop(0))
    picked.sort(key=lambda x: (order.index(str(x.get("source_id") or "")),
                               x.get("collected_at", "")))
    return picked


def build_digest(state: dict, now: datetime | None = None,
                 root: str | Path | None = None, cfg: dict | None = None) -> dict | None:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    max_items = int((cfg.get("watch") or {}).get("max_items", 8))
    cutoff = now - timedelta(days=PENDING_TTL_DAYS)

    entries = []
    for sid, entry in (state.get("sources") or {}).items():
        kept = []
        for item in (entry.get("pending") or []):
            collected = outbox.parse_iso(item.get("collected_at", ""))
            if collected and collected < cutoff:
                continue
            kept.append(item)
            entries.append(item)
        entry["pending"] = kept
    if not entries:
        return None

    entries.sort(key=lambda x: x.get("collected_at", ""))
    entries = _fair_pick(entries, max_items)

    lines = [f"**信息摘要 · {now.strftime('%Y-%m-%d')}**", ""]
    current = None
    for item in entries:
        name = item.get("source_name") or item.get("source_id") or ""
        if name != current:
            lines.append(f"**{name}**")
            current = name
        lines.append(f"- [{item['title']}]({item['url']})"
                     + (f"（{item['published']}）" if item.get("published") else ""))
        if item.get("summary"):
            lines.append(f"  {item['summary']}")
    body = "\n".join(lines).strip()

    item = outbox.enqueue(
        "digest", f"digest:{now.strftime('%Y-%m-%d')}", "信息摘要", body,
        priority="low", root=root, now=now, cfg=cfg,
        data={"count": len(entries)},
    )
    if not item:
        return None

    # 发出去的清掉；超出上限的留到明天，但最多攒两天
    sent_urls = {e["url"] for e in entries}
    for entry in (state.get("sources") or {}).values():
        entry["pending"] = [p for p in (entry.get("pending") or [])
                            if p.get("url") not in sent_urls]
    return item


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, fetch=None, call_llm=None,
        dry_run: bool = False) -> dict:
    now = now or outbox.now_cst()
    cfg = cfg or outbox.load_config(root)
    state = load_state(root)
    sources = load_sources(root)
    stats = scan_sources(sources, state, now=now, root=root, cfg=cfg,
                         fetch=fetch, call_llm=call_llm)
    digest = None
    if (not dry_run and _digest_enabled(cfg) and _digest_due(now, cfg)
            and not _digest_sent(now, root)):
        digest = build_digest(state, now=now, root=root, cfg=cfg)
    if not dry_run:
        save_state(state, root)
    stats["digest"] = bool(digest)
    return stats
