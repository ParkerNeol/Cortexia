#!/usr/bin/env python3
"""cortexia_websearch — 纯 HTTP 搜索与网页正文抓取

给后台工作者和工具循环用的轻量网络能力，不起浏览器、不碰桌面：

- web_search(query, ...)：按配置或自动顺序尝试 Bing / DuckDuckGo / Baidu，
  也可走 config.json 里已有的 search_provider=custom:URL 接入点。
- fetch_page(url, ...)：纯 HTTP 抓取，跟随重定向，限制内网/回环地址，
  抽取正文文本和标题，供模型阅读与引用。
- html_to_text(html)：把 HTML 转成可读文本（优先正文容器）。

所有失败都返回 {"ok": False, "error": ...}，不抛异常到调用方。
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = CODE_DIR

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

PROVIDER_ORDER = ("bing", "duckduckgo", "baidu")
PROVIDER_URLS = {
    "bing": "https://www.bing.com/search?q={query}&count={count}&setlang=zh-Hans",
    "duckduckgo": "https://html.duckduckgo.com/html/?q={query}",
    "baidu": "https://www.baidu.com/s?wd={query}&rn={count}",
}
MAX_QUERY_CHARS = 240
MAX_PAGE_CHARS = 20000
DEFAULT_TIMEOUT = 15
MAX_REDIRECTS = 5

_UNWANTED_TAGS = (
    "script", "style", "noscript", "svg", "canvas", "nav", "header",
    "footer", "aside", "form", "button", "iframe", "template",
)
_MAIN_SELECTORS = (
    "article", "main", "[role=main]", ".article-content", ".post-content",
    ".entry-content", ".markdown-body", ".content", "#content",
    ".article", ".post", "body",
)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def _root(root=None) -> Path:
    if root is not None:
        return Path(root)
    try:
        from cortexia_workspace import VAULT_DIR as data_dir

        return Path(data_dir)
    except Exception:
        return VAULT_DIR


def load_config(root=None) -> dict:
    """读取 web_search / search_provider 配置。"""
    path = _root(root) / ".cortexia" / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        return {}
    section = cfg.get("web_search")
    out = dict(section) if isinstance(section, dict) else {}
    if "provider" not in out and cfg.get("search_provider"):
        out["provider"] = str(cfg.get("search_provider") or "")
    return out


# ---------------------------------------------------------------------------
# URL 安全
# ---------------------------------------------------------------------------

def _is_public_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(url: str, allow_private: bool = False) -> tuple[bool, str]:
    """只允许访问公开的 http/https 地址，挡掉本机与内网。"""
    text = str(url or "").strip()
    if not text:
        return False, "URL 为空"
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        return False, f"URL 解析失败: {exc}"
    if parsed.scheme not in ("http", "https"):
        return False, "只允许 http / https URL"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "URL 缺少主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
        return False, "不允许访问本机或内网地址"
    if allow_private:
        return True, ""
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except OSError:
        # 解析失败交给 HTTP 层报错，这里不误杀正常域名
        return True, ""
    for info in infos:
        sockaddr = info[4]
        if sockaddr and not _is_public_ip(str(sockaddr[0])):
            return False, "目标解析到内网或保留地址，已拒绝"
    return True, ""


# ---------------------------------------------------------------------------
# HTML → 文本
# ---------------------------------------------------------------------------

class _TextExtractor:
    """bs4 不可用时的兜底 HTML 文本抽取器。"""

    def __init__(self):
        self.parts: list[str] = []
        self._skip: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _UNWANTED_TAGS:
            self._skip.append(tag)
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self._skip:
            # 关闭最近一个同名跳过标签
            for index in range(len(self._skip) - 1, -1, -1):
                if self._skip[index] == tag:
                    del self._skip[index:]
                    break
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip and data:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def _collapse_text(text: str) -> str:
    lines: list[str] = []
    for raw in (text or "").replace("\r", "\n").split("\n"):
        line = re.sub(r"[ \t\u3000]+", " ", raw).strip()
        if not line:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        lines.append(line)
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    out = []
    for line in lines:
        if line == "" or not out or out[-1] != line:
            out.append(line)
    return "\n".join(out)


def _extract_title(html: str) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
        if soup.title and soup.title.get_text(strip=True):
            return " ".join(soup.title.get_text(" ", strip=True).split())[:200]
        h1 = soup.find("h1")
        if h1:
            return " ".join(h1.get_text(" ", strip=True).split())[:200]
        return ""
    except Exception:
        pass
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    if match:
        return " ".join(re.sub(r"<[^>]+>", " ", match.group(1)).split())[:200]
    return ""


def html_to_text(html: str, max_chars: int | None = None) -> str:
    """把 HTML 转成正文文本。优先挑正文容器，去掉导航、脚本等噪音。"""
    text = ""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
        for tag in list(soup.find_all(_UNWANTED_TAGS)):
            tag.decompose()
        best = ""
        for selector in _MAIN_SELECTORS:
            for node in soup.select(selector):
                candidate = _collapse_text(node.get_text("\n"))
                if len(candidate) > len(best):
                    best = candidate
            if len(best) >= 400 and selector != "body":
                break
        text = best or _collapse_text(soup.get_text("\n"))
    except Exception:
        from html.parser import HTMLParser

        parser = _TextExtractor()
        try:
            parser.feed(html or "")
            parser.close()
            text = _collapse_text(parser.text())
        except Exception:
            text = _collapse_text(re.sub(r"<[^>]+>", " ", html or ""))
    if max_chars is not None and len(text) > max_chars:
        return text[:max_chars]
    return text


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _session():
    import requests

    session = requests.Session()
    session.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    return session


def _http_get(url: str, timeout: int = DEFAULT_TIMEOUT,
              headers: dict | None = None, data: dict | None = None,
              method: str = "GET", allow_private: bool = False) -> dict:
    """执行一次 HTTP 请求，手动跟随重定向并逐跳校验地址。"""
    import requests

    ok, reason = validate_url(url, allow_private=allow_private)
    if not ok:
        raise ValueError(reason)
    session = _session()
    if headers:
        session.headers.update(headers)
    current = url
    started = url
    for _ in range(MAX_REDIRECTS + 1):
        if method.upper() == "POST":
            resp = session.post(current, data=data, timeout=timeout, allow_redirects=False)
        else:
            resp = session.get(current, data=data, timeout=timeout, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location") or resp.headers.get("Location")
            if not location:
                break
            current = urljoin(current, location)
            ok, reason = validate_url(current, allow_private=allow_private)
            if not ok:
                raise ValueError(f"重定向被拒绝: {reason}")
            continue
        break
    else:
        raise ValueError("重定向次数过多")

    if not resp.encoding or str(resp.encoding).lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding or "utf-8"
    return {
        "text": resp.text,
        "url": current,
        "initial_url": started,
        "status": resp.status_code,
        "content_type": str(resp.headers.get("content-type") or "").split(";")[0].strip().lower(),
    }


# ---------------------------------------------------------------------------
# 搜索解析
# ---------------------------------------------------------------------------

def _clean_url(href: str, base: str = "") -> str:
    text = str(href or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    elif base:
        text = urljoin(base, text)
    if not (text.startswith("http://") or text.startswith("https://")):
        return ""
    return text


def _decode_ddg_url(href: str, base: str = "https://duckduckgo.com/") -> str:
    text = str(href or "").strip()
    if text.startswith("//"):
        text = "https:" + text
    try:
        parsed = urlparse(text)
        if "duckduckgo.com" in (parsed.hostname or "") and parsed.path.startswith("/l/"):
            qs = parse_qs(parsed.query)
            real = (qs.get("uddg") or [""])[0]
            if real:
                return unquote(real)
    except Exception:
        pass
    return _clean_url(text, base)


def _dedupe_results(results: list[dict], max_results: int) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in results:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        norm = re.sub(r"#.*$", "", url).rstrip("/")
        if norm in seen:
            continue
        seen.add(norm)
        title = " ".join(str(item.get("title") or "").split())
        snippet = " ".join(str(item.get("snippet") or "").split())
        if not title:
            continue
        out.append({
            "title": title[:240],
            "url": url,
            "snippet": snippet[:500],
        })
        if len(out) >= max_results:
            break
    return out


def _parse_bing(html: str, max_results: int) -> list[dict]:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return []
    results: list[dict] = []
    for li in soup.select("li.b_algo, .b_results > li"):
        a = li.select_one("h2 a") or li.select_one("h3 a")
        if not a:
            continue
        href = a.get("href") or ""
        title = a.get_text(" ", strip=True)
        if not title or not href:
            continue
        snippet_el = (
            li.select_one(".b_caption p") or li.select_one(".b_caption")
            or li.select_one("p")
        )
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
        results.append({"title": title, "url": _clean_url(href, "https://www.bing.com/"),
                        "snippet": snippet})
        if len(results) >= max_results * 2:
            break
    return _dedupe_results(results, max_results)


def _parse_baidu(html: str, max_results: int) -> list[dict]:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return []
    results: list[dict] = []
    for div in soup.select("div.result, div.c-container"):
        a = div.select_one("h3 a")
        if not a:
            continue
        href = a.get("href") or ""
        title = a.get_text(" ", strip=True)
        if not title or not href:
            continue
        snippet_el = (
            div.select_one("[class*=content-right]") or div.select_one(".c-abstract")
            or div.select_one("[class*=c-span]")
        )
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
        results.append({"title": title, "url": _clean_url(href, "https://www.baidu.com/"),
                        "snippet": snippet})
        if len(results) >= max_results * 2:
            break
    return _dedupe_results(results, max_results)


def _parse_duckduckgo(html: str, max_results: int) -> list[dict]:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return []
    results: list[dict] = []
    for div in soup.select(".result, .results_links"):
        a = div.select_one("a.result__a") or div.select_one(".result__title a")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        href = a.get("href") or ""
        if not title or not href:
            continue
        snippet_el = div.select_one(".result__snippet")
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
        results.append({"title": title, "url": _decode_ddg_url(str(href)), "snippet": snippet})
        if len(results) >= max_results * 2:
            break
    return _dedupe_results(results, max_results)


_PARSERS = {
    "bing": _parse_bing,
    "baidu": _parse_baidu,
    "duckduckgo": _parse_duckduckgo,
}


def _search_custom(query: str, max_results: int, endpoint: str,
                   timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    """已有 search_provider=custom:URL 接入点。"""
    try:
        import requests

        if "{query}" in endpoint:
            url = endpoint.replace("{query}", requests.utils.quote(query))
        else:
            sep = "&" if "?" in endpoint else "?"
            url = f"{endpoint}{sep}q={requests.utils.quote(query)}"
        ok, reason = validate_url(url)
        if not ok:
            return []
        resp = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        items = []
        if isinstance(data, dict):
            items = (
                (data.get("webPages") or {}).get("value")
                or data.get("items")
                or data.get("results")
                or []
            )
        elif isinstance(data, list):
            items = data
        results = []
        for item in items[: max_results * 2]:
            if not isinstance(item, dict):
                continue
            results.append({
                "title": item.get("name") or item.get("title") or "",
                "snippet": item.get("snippet") or item.get("body") or "",
                "url": item.get("url") or item.get("link") or "",
            })
        return _dedupe_results(results, max_results)
    except Exception:
        return []


def _provider_list(root=None, provider: str = "") -> tuple[list[str], str]:
    """返回 (要尝试的 HTML 提供方列表, custom 端点)。"""
    cfg = load_config(root)
    chosen = str(provider or cfg.get("provider") or "").strip().lower()
    endpoint = ""
    if chosen.startswith("custom:"):
        endpoint = chosen.split(":", 1)[1]
        chosen = ""
    elif str(cfg.get("custom_endpoint") or "").strip():
        endpoint = str(cfg.get("custom_endpoint") or "").strip()
    if chosen in ("", "auto"):
        return list(PROVIDER_ORDER), endpoint
    if chosen in _PARSERS:
        return [chosen], endpoint
    return list(PROVIDER_ORDER), endpoint


def web_search(query: str, max_results: int = 5, provider: str = "",
               root=None, timeout: int = DEFAULT_TIMEOUT,
               fetch=None) -> dict:
    """搜索网页，返回 {ok, query, provider, results, errors}。

    fetch: 可选注入函数，签名 fetch(url, timeout, method, data) -> dict(text,url,status)；
           测试时用来替代真实网络。
    """
    text = re.sub(r"\s+", " ", str(query or "")).strip()[:MAX_QUERY_CHARS]
    if not text:
        return {"ok": False, "error": "缺少 query", "query": "", "results": []}
    try:
        limit = max(1, min(int(max_results or 5), 10))
    except (TypeError, ValueError):
        limit = 5

    providers, custom_endpoint = _provider_list(root, provider)
    errors: list[str] = []

    if custom_endpoint:
        results = _search_custom(text, limit, custom_endpoint, timeout=timeout)
        if results:
            return {"ok": True, "query": text, "provider": "custom",
                    "results": results, "errors": []}
        errors.append("custom: 无结果")

    for name in providers:
        url = PROVIDER_URLS[name].format(query=quote(text), count=limit)
        try:
            if fetch is not None:
                try:
                    payload = fetch(url, timeout=timeout, method="GET", data=None)
                except TypeError:
                    payload = fetch(url)
            else:
                payload = _http_get(url, timeout=timeout)
            html = payload.get("text", "") if isinstance(payload, dict) else str(payload or "")
            status = payload.get("status") if isinstance(payload, dict) else None
            if status and int(status) >= 400:
                errors.append(f"{name}: HTTP {status}")
                continue
            results = _PARSERS[name](html, limit)
            if results:
                return {"ok": True, "query": text, "provider": name,
                        "results": results, "errors": errors}
            errors.append(f"{name}: 0 条结果")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    return {
        "ok": False,
        "error": "搜索失败: " + "; ".join(errors[-3:]) if errors else "搜索无结果",
        "query": text,
        "provider": providers[0] if providers else "",
        "results": [],
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 抓取页面
# ---------------------------------------------------------------------------

def fetch_page(url: str, max_chars: int = 8000, timeout: int = 20,
               root=None, allow_private: bool = False,
               fetch=None) -> dict:
    """抓取单个网页并抽取正文文本。"""
    target = str(url or "").strip()
    ok, reason = validate_url(target, allow_private=allow_private)
    if not ok:
        return {"ok": False, "error": reason, "url": target}
    try:
        limit = max(500, min(int(max_chars or 8000), MAX_PAGE_CHARS))
    except (TypeError, ValueError):
        limit = 8000

    try:
        if fetch is not None:
            try:
                payload = fetch(target, timeout=timeout)
            except TypeError:
                payload = fetch(target)
            if isinstance(payload, str):
                payload = {"text": payload, "url": target, "status": 200,
                           "content_type": "text/html"}
        else:
            payload = _http_get(target, timeout=timeout, allow_private=allow_private)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"抓取失败: {type(exc).__name__}: {exc}",
                "url": target}

    if not isinstance(payload, dict):
        return {"ok": False, "error": "抓取返回格式异常", "url": target}
    status = int(payload.get("status") or 200)
    final_url = str(payload.get("url") or target)
    if status >= 400:
        return {"ok": False, "error": f"页面返回 HTTP {status}",
                "url": target, "final_url": final_url, "status": status}
    ok_final, why = validate_url(final_url, allow_private=allow_private)
    if not ok_final:
        return {"ok": False, "error": f"最终地址被拒绝: {why}",
                "url": target, "final_url": final_url}

    raw = str(payload.get("text") or "")
    ctype = str(payload.get("content_type") or "text/html").lower()
    if ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or "json" in ctype):
        return {"ok": False, "error": f"不支持的内容类型: {ctype}",
                "url": target, "final_url": final_url, "status": status}

    title = ""
    if "html" in ctype or "<html" in raw[:500].lower() or "<body" in raw[:1000].lower():
        title = _extract_title(raw)
        text = html_to_text(raw, max_chars=None)
    else:
        text = _collapse_text(raw)
    truncated = len(text) > limit
    text = text[:limit]
    return {
        "ok": True,
        "url": target,
        "final_url": final_url,
        "status": status,
        "title": title,
        "text": text,
        "chars": len(text),
        "truncated": truncated,
        "content_type": ctype,
    }
