"""Tests for url_ops — the pure URL-list manipulation primitives.

These functions have no I/O, so they're fully deterministic and the highest-value
thing to lock down before refactoring. Run with: pytest tests/ -v
"""

import pytest

import url_ops


# ── dedupe ────────────────────────────────────────────────────────────────────

def test_dedupe_urls_preserves_order_and_counts():
    urls = ["https://a.com", "https://b.com", "https://a.com", "https://c.com"]
    out, removed = url_ops.dedupe_urls(urls)
    assert out == ["https://a.com", "https://b.com", "https://c.com"]
    assert removed == 1


def test_dedupe_domains_ignores_www_and_case():
    urls = [
        "https://www.Example.com/a",
        "https://example.com/b",
        "https://other.com/c",
    ]
    out, removed = url_ops.dedupe_domains(urls)
    # First occurrence wins; www. and case are normalized away.
    assert out == ["https://www.Example.com/a", "https://other.com/c"]
    assert removed == 1


def test_keep_only_duplicate_urls():
    urls = ["https://a.com", "https://a.com", "https://b.com"]
    out, removed = url_ops.keep_only_duplicate_urls(urls)
    assert out == ["https://a.com", "https://a.com"]
    assert removed == 1


# ── filters ───────────────────────────────────────────────────────────────────

def test_filter_keep_matches_case_insensitive():
    urls = ["https://x.com/Blog/1", "https://x.com/tag/2", "https://x.com/blog/3"]
    out, removed = url_ops.filter_by_phrases(urls, ["/blog/"], keep_matches=True)
    assert out == ["https://x.com/Blog/1", "https://x.com/blog/3"]
    assert removed == 1


def test_filter_drop_matches():
    urls = ["https://x.com/blog/1", "https://x.com/tag/2", "https://x.com/author/3"]
    out, removed = url_ops.filter_by_phrases(urls, ["/tag/", "/author/"], keep_matches=False)
    assert out == ["https://x.com/blog/1"]
    assert removed == 2


def test_filter_empty_phrases_is_noop():
    urls = ["https://x.com/a", "https://x.com/b"]
    out, removed = url_ops.filter_by_phrases(urls, ["", "  "], keep_matches=True)
    assert out == urls
    assert removed == 0


# ── length filters ──────────────────────────────────────────────────────────--

def test_remove_under_and_over_length():
    urls = ["a", "https://x.com", "x" * 300]
    out, _ = url_ops.remove_under_length(urls, 5)
    assert "a" not in out
    out2, _ = url_ops.remove_over_length(out, 200)
    assert "x" * 300 not in out2


# ── trim ───────────────────────────────────────────────────────────────────────

def test_trim_to_root():
    assert url_ops.trim_to_root(["https://site.com/blog/post"]) == ["https://site.com/"]


def test_trim_to_first_folder():
    assert url_ops.trim_to_first_folder(["https://site.com/blog/post/x"]) == ["https://site.com/blog/"]


def test_trim_to_last_folder():
    assert url_ops.trim_to_last_folder(["https://site.com/blog/post-slug"]) == ["https://site.com/post-slug/"]


def test_trim_to_subdomain_level():
    assert url_ops.trim_to_subdomain_level(["https://blog.site.com/x"]) == ["blog.site.com"]


def test_trim_to_domain_level_simple():
    assert url_ops.trim_to_domain_level(["https://blog.site.com/x"]) == ["site.com"]


@pytest.mark.xfail(
    reason="Bug #8: _to_domain_level uses last 2 labels, so multi-part TLDs collapse wrong "
    "(site.co.uk -> co.uk). Needs a public-suffix list to fix.",
    strict=True,
)
def test_trim_to_domain_level_multipart_tld():
    # Documents the known public-suffix bug. When fixed, flip this to a plain assert.
    assert url_ops.trim_to_domain_level(["https://shop.site.co.uk/x"]) == ["site.co.uk"]


def test_trim_invalid_input_passthrough():
    # Non-URL-like strings are returned unchanged rather than mangled.
    assert url_ops.trim_to_root(["not a url"]) == ["not a url"]


# ── shuffle ──────────────────────────────────────────────────────────────────--

def test_shuffle_is_deterministic_with_seed():
    import random
    urls = [f"https://x.com/{i}" for i in range(20)]
    a = url_ops.shuffle_urls(urls, random.Random(42))
    b = url_ops.shuffle_urls(urls, random.Random(42))
    assert a == b
    assert sorted(a) == sorted(urls)  # same set, just reordered


# ── apply_operations pipeline ──────────────────────────────────────────────────

def test_apply_operations_pipeline_end_to_end():
    urls = [
        "https://x.com/blog/1",
        "https://x.com/blog/1",
        "https://x.com/tag/2",
        "",
        "https://x.com/blog/3",
    ]
    ops = [
        {"op": "clean"},
        {"op": "filter_contains", "phrases": ["/blog/"]},
        {"op": "filter_not_contains", "phrases": ["/tag/"]},
        {"op": "dedupe_urls"},
    ]
    result = url_ops.apply_operations(urls, ops)
    assert result["initial_count"] == 5
    assert result["final_count"] == 2
    assert result["urls"] == ["https://x.com/blog/1", "https://x.com/blog/3"]
    assert [step["op"] for step in result["applied"]] == [
        "clean", "filter_contains", "filter_not_contains", "dedupe_urls"
    ]


def test_apply_operations_unknown_op_is_logged_not_fatal():
    result = url_ops.apply_operations(["https://x.com"], [{"op": "nonexistent"}])
    assert result["applied"][0]["error"] == "unknown op"
    assert result["final_count"] == 1


def test_apply_operations_invalid_trim_mode():
    result = url_ops.apply_operations(["https://x.com/a"], [{"op": "trim", "mode": "bogus"}])
    assert "error" in result["applied"][0]
    assert result["urls"] == ["https://x.com/a"]  # unchanged
