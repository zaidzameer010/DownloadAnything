from downloadanything.net import (
    header_value,
    host_matches,
    is_public_http_url,
    page_fetch_headers,
    replay_context_headers,
    seeds_from_contexts,
)
from downloadanything.schema.wire import ExtractOptions, HeaderPair, RequestContext


def test_host_matching_includes_subdomains_only():
    assert host_matches("cdn.example.com", "example.com")
    assert host_matches("example.com", "example.com")
    assert not host_matches("evilexample.com", "example.com")


def test_private_and_loopback_urls_are_blocked():
    assert not is_public_http_url("http://127.0.0.1/x")
    assert not is_public_http_url("http://localhost/x")
    assert not is_public_http_url("http://10.0.0.1/x")
    assert is_public_http_url("http://8.8.8.8/x")


def test_nat64_embedded_ipv4_determines_routability():
    assert is_public_http_url("http://[64:ff9b::b9f8:aba0]/x")
    assert not is_public_http_url("http://[64:ff9b::a00:1]/x")


def test_replay_context_headers_is_host_scoped():
    headers = {"User-Agent": "ua"}
    contexts = [
        RequestContext(
            url="https://cdn.example.com/media",
            headers=[
                HeaderPair(name="Referer", value="https://page.example"),
                HeaderPair(name="Origin", value="https://page.example"),
                HeaderPair(name="X-Token", value="abc"),
            ],
        ),
        RequestContext(
            url="https://other.example/media",
            headers=[
                HeaderPair(name="Referer", value="https://other.example"),
                HeaderPair(name="Origin", value="https://other.example"),
            ],
        ),
    ]
    seeds = replay_context_headers(headers, contexts, "https://cdn.example.com/a.mp4", custom=True)
    assert headers["Referer"] == "https://page.example"
    assert headers["Origin"] == "https://page.example"
    assert headers["x-token"] == "abc"
    assert seeds == []


def test_cookie_headers_become_host_scoped_seeds():
    contexts = [
        RequestContext(
            url="https://cdn.example.com/a",
            headers=[HeaderPair(name="Cookie", value="sid=1")],
        ),
        RequestContext(
            url="https://other.example/a",
            headers=[HeaderPair(name="Cookie", value="sid=2")],
        ),
    ]
    seeds = replay_context_headers({}, contexts, "https://cdn.example.com/a", collect_cookies=True)
    assert seeds == [("cdn.example.com", "sid=1"), ("other.example", "sid=2")]


def test_page_fetch_headers_pins_ua_and_language():
    opts = ExtractOptions(
        contexts=[
            RequestContext(
                url="https://page.example/watch",
                headers=[HeaderPair(name="User-Agent", value="CapturedUA")],
            )
        ]
    )
    headers = page_fetch_headers(opts, "https://page.example/watch")
    assert headers["User-Agent"] == "CapturedUA"
    assert headers["Accept-Language"].startswith("en-US")


def test_seeds_from_contexts_uses_context_host():
    contexts = [
        RequestContext(
            url="https://cdn.example.com/a",
            headers=[HeaderPair(name="Cookie", value="a=1")],
        ),
        RequestContext(
            url="",
            headers=[HeaderPair(name="Cookie", value="ignored=1")],
        ),
    ]
    assert seeds_from_contexts(contexts) == [("cdn.example.com", "a=1")]


def test_header_value_is_case_insensitive():
    assert header_value({"Referer": "x"}, "referer") == "x"
    assert header_value({"referer": "x"}, "Referer") == "x"
