"""
MCP Scraper — BeautifulSoup-based content extraction server.

Engines:
- HTTP layer     → curl_cffi with Chrome impersonation (TLS/JA3 fingerprint),
                   which passes many anti-bot front-ends a plain requests cannot
- General pages  → BeautifulSoup (lxml) with deduplication
- Next.js pages  → __NEXT_DATA__ / embedded JSON extraction
- Reddit URLs    → Reddit JSON API (/url.json) for post + nested comments
- Sitemaps       → stdlib xml.etree (supports sitemap index recursion)
- Hard sites     → Oxylabs residential proxy retry (the only paid dependency
                   allowed; everything else must stay free)

Cache:
- In-memory with 15-minute TTL. Protects against repeated fetches of the same
  URL within a session. Cleared on process restart.

When a direct fetch is blocked (403/429/etc.) or returns little content, the
request is retried through the Oxylabs residential proxy. There is no headless
browser fallback — JavaScript-rendered SPAs that expose no content in the
initial HTML are out of scope (a browser-rendering service would be a paid
dependency, which this server deliberately avoids).
"""

import asyncio
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from curl_cffi import requests
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

# Browser to impersonate at the TLS/JA3 layer. curl_cffi mimics a real Chrome
# fingerprint, which gets past many anti-bot front-ends (Cloudflare, etc.) that
# block a plain python-requests handshake — without needing the proxy.
_IMPERSONATE = "chrome"

import url_ops

mcp = FastMCP("scraper")

# ── Proxy config ──────────────────────────────────────────────────────────────

# Minimum chars below which an extracted page is considered "empty" and worth a
# proxy retry. Pages still poor after the proxy attempt are returned as-is.
_MIN_CONTENT = 200

_OXYLABS_PATH = Path(__file__).parent.parent / "secrets" / "oxylabs" / "proxy-residential.txt"


def _load_oxylabs_proxy() -> Optional[str]:
    """Return the Oxylabs proxy URL or None if not configured.
    File format: customer-XXX:PASSWORD@pr.oxylabs.io:7777 (single line)."""
    try:
        with open(_OXYLABS_PATH) as f:
            raw = f.read().strip()
        if raw and "@" in raw:
            return f"http://{raw}"
    except Exception:
        pass
    return None

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
}
_NOISE_TAGS = ["script", "style", "noscript", "iframe"]
_CACHE_TTL = 900  # 15 minutes
_BATCH_CONCURRENCY = 5

# Status codes that warrant a proxy retry (Reddit returns 403 on JSON API and
# www. HTML when called from a datacenter IP; some sites return 429).
_PROXY_RETRY_STATUS = {403, 429, 451, 503}


# ── Low-content detection / proxy retry ───────────────────────────────────────

def _is_poor(text: str) -> bool:
    """True when extracted text is empty or too short to be a real page body."""
    return not text or len(text.strip()) < _MIN_CONTENT


# A page is "blocked-looking" when the server sent a sizable HTML document but
# almost no visible text came out of it — the signature of a JS wall, a bot
# challenge, or a soft block. A small document that yields little text is just a
# genuinely short page (e.g. example.com): retrying via proxy there only burns
# quota, so we require the HTML to be bulky before paying for a retry.
_BLOCKED_HTML_MIN_BYTES = 2000


def _looks_blocked(html: str) -> bool:
    return bool(html) and len(html) >= _BLOCKED_HTML_MIN_BYTES


# ── In-memory cache ───────────────────────────────────────────────────────────

_cache: dict[str, tuple[str, float]] = {}  # url → (html, timestamp)


def _cache_get(url: str) -> Optional[str]:
    entry = _cache.get(url)
    if entry and (time.time() - entry[1]) < _CACHE_TTL:
        return entry[0]
    return None


def _cache_set(url: str, html: str) -> None:
    _cache[url] = (html, time.time())


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def _fetch(url: str, use_proxy: bool = False) -> Optional[str]:
    """Fetch URL HTML. If the direct request returns a block status (403/429/etc.)
    and Oxylabs is configured, retry once through the residential proxy.
    `use_proxy=True` skips the direct attempt and goes through the proxy first."""
    # When forcing the proxy we must bypass the cache: the cached copy is the
    # poor direct-fetch result that prompted the retry in the first place.
    if not use_proxy:
        cached = _cache_get(url)
        if cached is not None:
            return cached

    proxies = None
    if use_proxy:
        proxy_url = _load_oxylabs_proxy()
        if proxy_url:
            proxies = {"http": proxy_url, "https": proxy_url}

    try:
        r = requests.get(url, headers=_HEADERS, timeout=30, allow_redirects=True,
                         proxies=proxies, impersonate=_IMPERSONATE)
        if r.status_code in _PROXY_RETRY_STATUS and not use_proxy:
            proxy_url = _load_oxylabs_proxy()
            if proxy_url:
                try:
                    r = requests.get(
                        url,
                        headers=_HEADERS,
                        timeout=45,
                        allow_redirects=True,
                        proxies={"http": proxy_url, "https": proxy_url},
                        impersonate=_IMPERSONATE,
                    )
                except Exception:
                    pass
        r.raise_for_status()
        _cache_set(url, r.text)
        return r.text
    except Exception:
        return None


# ── Text extraction ───────────────────────────────────────────────────────────

def _extract_text(html: str) -> list[str]:
    """Return deduplicated visible text fragments from an HTML string."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(_NOISE_TAGS):
        tag.decompose()
    seen: set[str] = set()
    result: list[str] = []
    for text in soup.stripped_strings:
        t = text.strip()
        if len(t) > 2 and t not in seen:
            seen.add(t)
            result.append(t)
    return result


def _extract_meta(html: str, url: str) -> dict:
    """Extract SEO metadata from HTML via meta/link tags."""
    soup = BeautifulSoup(html, "lxml")

    def meta_content(name=None, prop=None) -> Optional[str]:
        tag = soup.find("meta", attrs={"name": name} if name else {"property": prop})
        return tag.get("content") if tag else None

    canonical_tag = soup.find("link", rel="canonical")
    html_tag = soup.find("html")
    return {
        "title": soup.title.get_text(strip=True) if soup.title else None,
        "description": meta_content(name="description"),
        "og_title": meta_content(prop="og:title"),
        "og_description": meta_content(prop="og:description"),
        "og_image": meta_content(prop="og:image"),
        "canonical": canonical_tag.get("href") if canonical_tag else None,
        "language": html_tag.get("lang") if html_tag else None,
        "robots": meta_content(name="robots"),
        "url": url,
    }


# ── Embedded JSON extraction (Next.js / JSON-LD) ──────────────────────────────

def _extract_next_data(html: str) -> Optional[dict]:
    """Extract __NEXT_DATA__ JSON embedded by Next.js in a <script> tag."""
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return None
    try:
        return json.loads(tag.string)
    except (json.JSONDecodeError, ValueError):
        return None


def _extract_json_ld(html: str) -> list[dict]:
    """Extract all JSON-LD blocks from <script type='application/ld+json'> tags."""
    soup = BeautifulSoup(html, "lxml")
    results = []
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            results.append(json.loads(tag.string))
        except (json.JSONDecodeError, ValueError):
            continue
    return results


# ── Reddit JSON API ───────────────────────────────────────────────────────────

def _is_reddit(url: str) -> bool:
    return bool(re.search(r"reddit\.com", url))


def _reddit_json_url(url: str) -> str:
    """Convert any Reddit thread URL to its .json API equivalent."""
    clean = re.sub(r"\?.*$", "", url).rstrip("/")
    if not clean.endswith(".json"):
        clean += ".json"
    return clean


def _parse_comment_tree(children: list) -> list[dict]:
    """Recursively parse Reddit comment children into a clean tree."""
    comments = []
    for child in children:
        if child.get("kind") != "t1":
            continue
        d = child["data"]
        comment: dict = {
            "author": d.get("author"),
            "body": d.get("body", ""),
            "score": d.get("score"),
        }
        replies = d.get("replies", {})
        if isinstance(replies, dict):
            reply_children = replies.get("data", {}).get("children", [])
            nested = _parse_comment_tree(reply_children)
            if nested:
                comment["replies"] = nested
        comments.append(comment)
    return comments


def _fetch_reddit(url: str) -> Optional[dict]:
    """Fetch a Reddit thread (post + comment tree).
    Strategy:
      1. Try the JSON API directly (fast path; works for non-blocked threads).
      2. If JSON fails, fall back to scraping old.reddit.com HTML directly.

    Reddit blocks anonymous access server-side (403 "network security" block
    page) for many threads, and the block applies to residential proxy IPs too —
    verified that a paid proxy hop returns the identical block. So this branch is
    direct-only: it never spends proxy quota on Reddit (would be guaranteed
    waste) and returns None cleanly when Reddit blocks the request.
    """
    json_url = _reddit_json_url(url)

    # Attempt 1: JSON API, direct only.
    try:
        r = requests.get(
            json_url,
            headers={**_HEADERS, "Accept": "application/json"},
            timeout=30,
            impersonate=_IMPERSONATE,
        )
        if r.status_code not in _PROXY_RETRY_STATUS:
            r.raise_for_status()
            data = r.json()
            post = data[0]["data"]["children"][0]["data"]
            return {
                "title": post.get("title"),
                "author": post.get("author"),
                "text": post.get("selftext", ""),
                "score": post.get("score"),
                "url": post.get("url"),
                "subreddit": post.get("subreddit"),
                "comments": _parse_comment_tree(data[1]["data"]["children"]),
            }
    except Exception:
        pass

    # Attempt 2: HTML fallback via old.reddit.com, also direct only.
    return _fetch_reddit_html(url)


def _fetch_reddit_html(url: str) -> Optional[dict]:
    """Fallback: scrape old.reddit.com HTML and parse into the dict shape.

    Direct only — no proxy. Reddit's block applies to residential proxy IPs as
    well, so paying for a proxy hop here is guaranteed waste; we return None when
    the direct request is blocked."""
    clean = re.sub(r"\?.*$", "", url).rstrip("/")
    old_url = clean.replace("://www.reddit.com", "://old.reddit.com").replace("://reddit.com", "://old.reddit.com")
    if "old.reddit.com" not in old_url:
        old_url = old_url.replace("://", "://old.")
    old_url += "/?limit=200&sort=top"

    try:
        r = requests.get(
            old_url,
            headers=_HEADERS,
            timeout=60,
            impersonate=_IMPERSONATE,
        )
        if r.status_code in _PROXY_RETRY_STATUS:
            return None  # blocked → don't bother (proxy is blocked too)
        r.raise_for_status()
        html = r.text
    except Exception:
        return None

    soup = BeautifulSoup(html, "lxml")
    title_link = soup.find("a", class_=re.compile(r"\btitle\b"))
    title = title_link.get_text(strip=True) if title_link else None
    post_div = soup.find("div", attrs={"data-type": "link"})
    if not post_div:
        return None
    op_author = post_div.get("data-author")
    try:
        op_score = int(post_div.get("data-score") or 0)
    except ValueError:
        op_score = None
    ut = post_div.find("div", class_=re.compile(r"usertext-body"))
    op_body = ""
    if ut:
        md = ut.find("div", class_="md")
        if md:
            op_body = md.get_text(" ", strip=True)
    subreddit = post_div.get("data-subreddit")

    comments = []
    for c in soup.find_all("div", attrs={"data-type": "comment"}):
        author = c.get("data-author", "?")
        try:
            score = int(c.get("data-score") or 0)
        except ValueError:
            score = None
        ut = c.find("div", class_=re.compile(r"usertext-body"))
        body = ""
        if ut:
            md = ut.find("div", class_="md")
            if md:
                body = md.get_text(" ", strip=True)
        if body and author != "[deleted]":
            comments.append({"author": author, "body": body, "score": score})

    return {
        "title": title,
        "author": op_author,
        "text": op_body,
        "score": op_score,
        "url": clean,
        "subreddit": subreddit,
        "comments": comments,
    }


def _reddit_to_text(data: dict) -> str:
    """Flatten a Reddit thread dict into readable plain text."""
    lines = [data.get("title", ""), data.get("text", "")]

    def walk(comments: list, depth: int = 0):
        for c in comments:
            prefix = "  " * depth
            lines.append(f"{prefix}[{c['author']}]: {c['body']}")
            if c.get("replies"):
                walk(c["replies"], depth + 1)

    walk(data.get("comments", []))
    return "\n\n".join(l for l in lines if l)


# ── Sitemap ───────────────────────────────────────────────────────────────────

def _fetch_sitemap_urls(url: str, visited: Optional[set] = None) -> list[str]:
    """Recursively extract URLs from a sitemap or sitemap index."""
    if visited is None:
        visited = set()
    if url in visited:
        return []
    visited.add(url)

    raw = _fetch(url)
    if not raw:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    # Sitemap index — recurse into each child sitemap
    sub = root.findall(".//sm:sitemap/sm:loc", ns)
    if sub:
        all_urls: list[str] = []
        for loc in sub:
            all_urls.extend(_fetch_sitemap_urls(loc.text.strip(), visited))
        return all_urls
    # Regular sitemap
    return [loc.text.strip() for loc in root.findall(".//sm:url/sm:loc", ns) if loc.text]


# ── Wayback Machine CDX API ──────────────────────────────────────────────────

_WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
_WAYBACK_SNAPSHOT = "https://web.archive.org/web/{}id_/{}"
_WAYBACK_DEFAULT_LIMIT = 500
_WAYBACK_MAX_LIMIT = 2000


def _fetch_wayback(
    url: str,
    limit: int = _WAYBACK_DEFAULT_LIMIT,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> dict:
    """Query the Wayback Machine CDX API and return structured results."""
    query_url = f"{url}/*" if not url.endswith("*") else url

    params = {
        "url": query_url,
        "output": "json",
        "fl": "original,timestamp,mimetype,statuscode",
        "collapse": "urlkey",
        "limit": min(limit + 1, _WAYBACK_MAX_LIMIT + 1),
    }
    filters = ["statuscode:200", "mimetype:text/html"]
    if from_date:
        params["from"] = from_date
    if to_date:
        params["to"] = to_date

    qs = "&".join(
        [f"{k}={quote(str(v))}" for k, v in params.items()]
        + [f"filter={f}" for f in filters]
    )
    api_url = f"{_WAYBACK_CDX}?{qs}"

    try:
        r = requests.get(api_url, headers=_HEADERS, timeout=30, impersonate=_IMPERSONATE)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        return {"error": str(e), "url": url, "urls": []}

    if not isinstance(data, list) or len(data) < 2:
        return {"url": url, "total": 0, "returned": 0, "truncated": False, "urls": []}

    fields = data[0]
    rows = data[1:]
    actual_limit = min(limit, _WAYBACK_MAX_LIMIT)
    truncated = len(rows) > actual_limit
    rows = rows[:actual_limit]

    results = []
    for row in rows:
        entry = dict(zip(fields, row))
        entry["snapshot_url"] = _WAYBACK_SNAPSHOT.format(
            entry["timestamp"], entry["original"]
        )
        results.append(entry)

    return {
        "url": url,
        "total": len(results),
        "returned": len(results),
        "truncated": truncated,
        "urls": results,
    }


# ── Single-URL content extraction (shared by scrape_content and scrape_batch) ──

def _extract_content_text(url: str) -> str:
    """Fetch a single URL and return its visible text (or Reddit thread text).

    Fully synchronous and self-contained: handles the Reddit special case, the
    BeautifulSoup extraction, and a proxy retry when the direct fetch yields too
    little content. Safe to run inside a thread-pool executor for concurrent
    batch processing."""
    if _is_reddit(url):
        data = _fetch_reddit(url)
        if data:
            return _reddit_to_text(data)

    html = _fetch(url)
    primary = "\n".join(_extract_text(html)) if html else ""

    # Proxy retry — the only paid path this server allows, so it must fire ONLY
    # when it can plausibly help. Two cases are deliberately excluded to avoid
    # wasting proxy quota:
    #   - html is None  → the request already failed (404/timeout/etc.). _fetch
    #                     already retried via proxy for 403/429/451/503, so a
    #                     second attempt here buys nothing. A 404 stays a 404.
    #   - html present but the page is just genuinely short (e.g. example.com).
    # So we retry only when a 200 returned a body yet extraction came out poor —
    # the soft-block / geo-wall signature where a residential IP can differ.
    if html and _is_poor(primary) and _looks_blocked(html) and _load_oxylabs_proxy():
        proxied = _fetch(url, use_proxy=True)
        proxied_text = "\n".join(_extract_text(proxied)) if proxied else ""
        if len(proxied_text.strip()) > len(primary.strip()):
            primary = proxied_text

    return primary or f"Error: could not extract content from {url}"


# ── Async helper for batch ────────────────────────────────────────────────────

async def _process_one(url: str, sem: asyncio.Semaphore) -> tuple[str, str]:
    """Process a single URL (full pipeline) in a worker thread under the semaphore.

    Running the whole pipeline — including the Reddit JSON fetch and any proxy
    retry — inside the executor is what makes the batch genuinely concurrent. The
    previous version only parallelized the first HTML fetch and then ran Reddit +
    the fallback serially in the gather loop."""
    async with sem:
        loop = asyncio.get_event_loop()
        text = await loop.run_in_executor(None, _extract_content_text, url)
        return url, text


# ── MCP tools ─────────────────────────────────────────────────────────────────

@mcp.tool()
async def scrape_content(url: str) -> str:
    """Extract all visible text from a URL.
    Reddit threads: uses the JSON API to include post body and full comment tree.
    All other pages: BeautifulSoup visible-text extraction with deduplication.
    """
    return _extract_content_text(url)


@mcp.tool()
async def scrape_metadata(url: str) -> str:
    """Extract SEO metadata from a URL: title, description, og tags, canonical, language."""
    html = _fetch(url)
    if not html:
        return f"Error: could not fetch {url}"
    return json.dumps(_extract_meta(html, url), ensure_ascii=False, indent=2)


@mcp.tool()
async def scrape_full(url: str) -> str:
    """Extract full structured data (content + metadata) from a URL as JSON.
    Reddit: returns post + nested comment tree as structured JSON.
    Next.js pages: includes __NEXT_DATA__ and JSON-LD blocks when present.
    Other pages: returns metadata dict merged with a content array.
    """
    if _is_reddit(url):
        data = _fetch_reddit(url)
        if data:
            return json.dumps(data, ensure_ascii=False, indent=2)

    html = _fetch(url)

    # Same guarded proxy retry as _extract_content_text: only when a bulky 200
    # yielded little text (soft-block signature). Skips 404s and genuinely short
    # pages so we don't spend proxy quota where it can't help.
    if html and _looks_blocked(html) and _load_oxylabs_proxy():
        direct_text = "\n".join(_extract_text(html))
        if _is_poor(direct_text):
            proxied = _fetch(url, use_proxy=True)
            if proxied and len("\n".join(_extract_text(proxied))) > len(direct_text):
                html = proxied

    if html:
        meta = _extract_meta(html, url)
        meta["content"] = _extract_text(html)  # always a list of strings
        next_data = _extract_next_data(html)
        if next_data:
            meta["next_data"] = next_data
        json_ld = _extract_json_ld(html)
        if json_ld:
            meta["json_ld"] = json_ld
    else:
        meta = {"url": url, "content": []}

    return json.dumps(meta, ensure_ascii=False, indent=2)


@mcp.tool()
async def scrape_sitemap(url: str) -> str:
    """Extract all URLs from an XML sitemap. Supports sitemap index files (recursive)."""
    urls = _fetch_sitemap_urls(url)
    if not urls:
        return f"No URLs found in sitemap: {url}"
    return json.dumps(urls, ensure_ascii=False, indent=2)


@mcp.tool()
async def scrape_batch(urls: list[str]) -> str:
    """Scrape multiple URLs concurrently (up to 5 in parallel).
    Returns a JSON object mapping URL → content text.
    """
    sem = asyncio.Semaphore(_BATCH_CONCURRENCY)
    tasks = [_process_one(url, sem) for url in urls]
    processed = await asyncio.gather(*tasks)

    results: dict[str, str] = {url: text for url, text in processed}
    return json.dumps(results, ensure_ascii=False, indent=2)


@mcp.tool()
async def process_urls(urls: list[str], operations: list[dict]) -> str:
    """Preprocess a list of URLs through a pipeline of cleanup/filter/normalize operations.

    Useful before `scrape_batch` to reduce a sitemap dump or raw URL list to
    only the URLs worth fetching. All ops are pure list transformations — no
    network. Returns JSON: {initial_count, final_count, applied[], urls[]}.

    Operations (executed in order):
      - {"op": "clean"}                                       drop empty lines
      - {"op": "dedupe_urls"}                                 exact-match dedupe
      - {"op": "dedupe_domains"}                              one URL per domain (ignores www. and case)
      - {"op": "keep_only_duplicates"}                        keep only URLs that appear more than once
      - {"op": "filter_contains",     "phrases": ["/blog/"]}  keep URLs matching ANY phrase (case-insensitive)
      - {"op": "filter_not_contains", "phrases": ["/tag/"]}   drop URLs matching ANY phrase
      - {"op": "remove_under_length", "length": 10}           drop URLs shorter than N chars
      - {"op": "remove_over_length",  "length": 200}          drop URLs longer than N chars
      - {"op": "trim", "mode": "root|first|last|domain|subdomain"}
          root      → https://site.com/
          first     → https://site.com/blog/
          last      → https://site.com/post-slug/
          domain    → site.com  (registrable domain, 2 labels)
          subdomain → blog.site.com  (full hostname)
      - {"op": "shuffle", "seed": 42}                         randomize order (deterministic if seed given)

    Example:
      operations=[
        {"op": "filter_contains", "phrases": ["/blog/"]},
        {"op": "filter_not_contains", "phrases": ["/tag/", "/author/"]},
        {"op": "dedupe_urls"},
      ]
    """
    result = url_ops.apply_operations(urls, operations)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def scrape_wayback(
    url: str,
    limit: int = 500,
    from_date: str = "",
    to_date: str = "",
) -> str:
    """Get all archived URLs for a domain from the Wayback Machine CDX API.

    Returns deduplicated HTML pages (status 200) with their snapshot URLs.
    Snapshot URLs use the `id_` suffix (no Wayback toolbar) so they work
    directly with scrape_content / scrape_batch.

    Args:
        url: Domain or URL prefix to search (e.g. "example.com" or "example.com/blog").
        limit: Max results to return (default 500, max 2000).
        from_date: Optional start date filter (YYYYMMDD format, e.g. "20230101").
        to_date: Optional end date filter (YYYYMMDD format, e.g. "20231231").

    Typical pipeline: scrape_wayback → process_urls (filter/dedupe) → scrape_batch.
    """
    result = _fetch_wayback(
        url,
        limit=limit,
        from_date=from_date or None,
        to_date=to_date or None,
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
