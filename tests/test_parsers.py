"""Tests for the pure parsing/extraction helpers in scraper_server.

No network: every test feeds synthetic HTML/JSON. These also pin the behavior of
the three bug fixes (Cloudflare extractor, content-type normalization, shared
single-URL extraction path).
"""

import json

import scraper_server as s


# ── Reddit URL → JSON API conversion ───────────────────────────────────────────

def test_reddit_json_url_appends_suffix_and_strips_query():
    url = "https://www.reddit.com/r/python/comments/abc/title/?utm_source=x"
    assert s._reddit_json_url(url) == "https://www.reddit.com/r/python/comments/abc/title.json"


def test_reddit_json_url_idempotent():
    url = "https://www.reddit.com/r/python/comments/abc/title.json"
    assert s._reddit_json_url(url) == url


def test_is_reddit_detection():
    assert s._is_reddit("https://www.reddit.com/r/x")
    assert s._is_reddit("https://old.reddit.com/r/x")
    assert not s._is_reddit("https://example.com/page")


# ── Reddit comment tree parsing ────────────────────────────────────────────────

def test_parse_comment_tree_nested():
    children = [
        {
            "kind": "t1",
            "data": {
                "author": "alice",
                "body": "top",
                "score": 5,
                "replies": {
                    "data": {
                        "children": [
                            {"kind": "t1", "data": {"author": "bob", "body": "reply", "score": 2, "replies": ""}}
                        ]
                    }
                },
            },
        },
        {"kind": "more", "data": {}},  # non-comment node, must be skipped
    ]
    out = s._parse_comment_tree(children)
    assert len(out) == 1
    assert out[0]["author"] == "alice"
    assert out[0]["replies"][0]["author"] == "bob"


def test_reddit_to_text_flattens_tree():
    data = {
        "title": "T",
        "text": "body",
        "comments": [
            {"author": "a", "body": "c1", "replies": [{"author": "b", "body": "c2"}]}
        ],
    }
    text = s._reddit_to_text(data)
    assert "T" in text and "c1" in text and "[b]: c2" in text


# ── HTML metadata + text extraction ────────────────────────────────────────────

HTML = """
<html lang="es">
<head>
  <title>Title Here</title>
  <meta name="description" content="A description">
  <meta property="og:title" content="OG Title">
  <link rel="canonical" href="https://example.com/canonical">
  <script>var noise = 1;</script>
</head>
<body><p>Hello</p><p>Hello</p><p>World</p></body>
</html>
"""


def test_extract_meta_pulls_seo_fields():
    meta = s._extract_meta(HTML, "https://example.com/x")
    assert meta["title"] == "Title Here"
    assert meta["description"] == "A description"
    assert meta["og_title"] == "OG Title"
    assert meta["canonical"] == "https://example.com/canonical"
    assert meta["language"] == "es"


def test_extract_text_dedupes_and_drops_script():
    out = s._extract_text(HTML)
    assert "Hello" in out
    assert out.count("Hello") == 1  # deduped
    assert not any("noise" in t for t in out)  # script removed


def test_extract_json_ld():
    html = '<script type="application/ld+json">{"@type": "Article"}</script>'
    blocks = s._extract_json_ld(html)
    assert blocks == [{"@type": "Article"}]


def test_extract_next_data():
    html = '<script id="__NEXT_DATA__">{"props": {"x": 1}}</script>'
    assert s._extract_next_data(html) == {"props": {"x": 1}}


# ── Low-content detection ──────────────────────────────────────────────────────

def test_is_poor_thresholds():
    assert s._is_poor("")
    assert s._is_poor("short")
    assert not s._is_poor("x" * (s._MIN_CONTENT + 1))


# ── scrape_full: content is always a list, no paid fallback ────────────────────

def test_scrape_full_content_shape_is_list(monkeypatch):
    """content must be a list whether the page has body or not — no CF involved."""
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: None)  # no proxy in tests

    # Normal path: rich HTML.
    monkeypatch.setattr(s, "_fetch", lambda url, **kw: HTML)
    out = json.loads(_run(s.scrape_full("https://example.com/x")))
    assert isinstance(out["content"], list)
    assert "source" not in out  # no cloudflare_fallback marker anymore

    # Empty fetch: content is still a list (empty), no exception.
    monkeypatch.setattr(s, "_fetch", lambda url, **kw: "")
    out2 = json.loads(_run(s.scrape_full("https://example.com/y")))
    assert out2["content"] == []


# ── Proxy retry: fires only on a blocked-looking page, never wastes quota ──────

# A bulky HTML doc whose visible text is poor — the soft-block signature.
_BLOCKED_HTML = "<html><head>" + "<meta x='y'>" * 300 + "</head><body><p>x</p></body></html>"
assert len(_BLOCKED_HTML) >= s._BLOCKED_HTML_MIN_BYTES


def test_proxy_retry_on_blocked_looking_page(monkeypatch):
    """Bulky-but-empty 200 → retry via proxy → return the richer proxied body."""
    rich = "<html><body>" + "".join(f"<p>line{i} unique</p>" for i in range(60)) + "</body></html>"
    calls = []

    def fake_fetch(url, use_proxy=False):
        calls.append(use_proxy)
        return rich if use_proxy else _BLOCKED_HTML

    monkeypatch.setattr(s, "_fetch", fake_fetch)
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: "http://u:p@pr.oxylabs.io:7777")

    out = s._extract_content_text("https://example.com/x")
    assert calls == [False, True]   # direct, then proxy
    assert "line42 unique" in out


def test_no_proxy_retry_on_404(monkeypatch):
    """A failed fetch (html=None, e.g. 404) must NOT spend a proxy retry."""
    calls = []

    def fake_fetch(url, use_proxy=False):
        calls.append(use_proxy)
        return None   # _fetch returns None on HTTP error

    monkeypatch.setattr(s, "_fetch", fake_fetch)
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: "http://u:p@pr.oxylabs.io:7777")

    out = s._extract_content_text("https://httpstat.us/404")
    assert calls == [False]            # no proxy retry on a hard error
    assert out.startswith("Error:")


def test_no_proxy_retry_on_genuinely_short_page(monkeypatch):
    """A small page that is simply short (example.com) must NOT spend a proxy retry."""
    short = "<html><body><p>Example Domain. Short but valid.</p></body></html>"
    calls = []

    def fake_fetch(url, use_proxy=False):
        calls.append(use_proxy)
        return short

    monkeypatch.setattr(s, "_fetch", fake_fetch)
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: "http://u:p@pr.oxylabs.io:7777")

    out = s._extract_content_text("https://example.com")
    assert calls == [False]            # short ≠ blocked → no proxy
    assert "Example Domain" in out


def test_no_proxy_retry_when_proxy_unconfigured(monkeypatch):
    """Even a blocked-looking page returns as-is when no proxy is configured."""
    calls = []

    def fake_fetch(url, use_proxy=False):
        calls.append(use_proxy)
        return _BLOCKED_HTML

    monkeypatch.setattr(s, "_fetch", fake_fetch)
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: None)

    s._extract_content_text("https://example.com/x")
    assert calls == [False]            # no proxy available → no retry


# ── Fix #2: shared single-URL extraction ───────────────────────────────────────

def test_extract_content_text_uses_reddit_path(monkeypatch):
    monkeypatch.setattr(s, "_fetch_reddit", lambda url: {"title": "T", "text": "B", "comments": []})
    out = s._extract_content_text("https://www.reddit.com/r/x/comments/1/t")
    assert "T" in out and "B" in out


def test_extract_content_text_uses_html_path(monkeypatch):
    monkeypatch.setattr(s, "_load_oxylabs_proxy", lambda: None)
    monkeypatch.setattr(s, "_fetch", lambda url, **kw: HTML)
    out = s._extract_content_text("https://example.com/x")
    assert "Hello" in out and "World" in out


# ── helper ─────────────────────────────────────────────────────────────────────

def _run(coro):
    """Run an async MCP tool coroutine to completion in tests."""
    import asyncio
    return asyncio.run(coro)
