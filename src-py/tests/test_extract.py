import pytest

from downloadanything.extract.cache import ProbeCache, info_signature, options_key
from downloadanything.extract.service import ExtractorService
from downloadanything.schema.taxonomy import CODE_FAIL
from downloadanything.schema.wire import ExtractOptions, RequestContext


def _media_page(url: str = "https://page.example/v") -> dict:
    return {
        "input": url,
        "items": [
            {
                "id": "v1",
                "pageUrl": url,
                "formats": [
                    {"url": "https://cdn/x1080.mp4", "kind": "progressive"},
                    {"url": "https://cdn/x720.mp4", "kind": "progressive"},
                ],
            }
        ],
    }


def _stage(calls: list[str], name: str, page: dict | None):
    async def run(*_a, **_k):
        calls.append(name)
        return page

    return run


@pytest.fixture
def extractor(config, cookies) -> ExtractorService:
    return ExtractorService(config, cookies)


async def test_chain_stops_at_rich_custom_and_yields_when_thin(extractor, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        extractor.discoverer, "extract_custom", _stage(calls, "custom", _media_page())
    )
    monkeypatch.setattr(extractor.ytdlp, "has_dedicated", lambda _u: False)
    monkeypatch.setattr(extractor.ytdlp, "extract", _stage(calls, "ytdlp", {"items": []}))
    monkeypatch.setattr(extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", None))
    page = await extractor.extract_url(ExtractOptions(), "https://page.example/v")
    assert page["items"] and calls == ["custom"]

    calls.clear()
    thin = _media_page()
    thin["items"][0]["formats"] = thin["items"][0]["formats"][:1]
    rich = _media_page()
    monkeypatch.setattr(extractor.discoverer, "extract_custom", _stage(calls, "custom", thin))
    monkeypatch.setattr(extractor.ytdlp, "extract", _stage(calls, "ytdlp", rich))
    page = await extractor.extract_url(ExtractOptions(), "https://page.example/v")
    assert calls == ["custom", "ytdlp"] and page is rich


async def test_chain_falls_back_to_ytdlp_then_sniffed(extractor, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(extractor.ytdlp, "has_dedicated", lambda _u: False)
    monkeypatch.setattr(
        extractor.discoverer, "extract_custom", _stage(calls, "custom", {"items": []})
    )
    monkeypatch.setattr(extractor.ytdlp, "extract", _stage(calls, "ytdlp", {"items": []}))
    monkeypatch.setattr(
        extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", _media_page())
    )
    page = await extractor.extract_url(ExtractOptions(), "https://page.example/v")
    assert page["items"] and calls == ["custom", "ytdlp", "sniffed"]


async def test_direct_media_image_manifest_and_dedicated_routing(extractor, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(extractor.ytdlp, "has_dedicated", lambda u: "youtube.com" in u)
    monkeypatch.setattr(extractor.ytdlp, "extract", _stage(calls, "ytdlp", _media_page()))
    monkeypatch.setattr(extractor.discoverer, "extract_custom", _stage(calls, "custom", {}))
    monkeypatch.setattr(
        extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", _media_page())
    )
    extractor.bind_streams(
        _stage(calls, "stream", _media_page()),
        _stage(calls, "enrich", ([], None)),
        lambda *a: [],
    )

    await extractor.extract_url(ExtractOptions(), "https://cdn.example/video.mp4")
    assert calls == ["ytdlp"]

    calls.clear()
    await extractor.extract_url(ExtractOptions(), "https://cdn.example/cover.jpg")
    assert calls == ["sniffed"]

    calls.clear()
    await extractor.extract_url(ExtractOptions(), "https://cdn.example/master.m3u8")
    assert calls == ["stream"]

    calls.clear()
    monkeypatch.setattr(
        extractor.ytdlp, "extract", _stage(calls, "ytdlp", {"items": [], "error": "no media"})
    )
    res = await extractor.extract_url(ExtractOptions(), "https://www.youtube.com/watch?v=abc")
    assert res["items"] == [] and calls == ["ytdlp"]


async def test_extract_urls_dedupes_and_reports_failures(extractor, monkeypatch):
    calls: list[str] = []

    async def once(_opts, url):
        calls.append(url)
        if "bad" in url:
            raise RuntimeError("probe failed")
        return _media_page(url)

    monkeypatch.setattr(extractor, "extract_url", once)
    res = await extractor.extract_urls(
        ExtractOptions(), ["https://page.example/v", "https://page.example/v"]
    )
    assert len(res) == 2 and calls == ["https://page.example/v"]

    bad = await extractor.extract_urls(ExtractOptions(), ["https://bad.example/v"])
    assert bad[0]["errorCode"] == CODE_FAIL and "probe failed" in bad[0]["error"]


async def test_sniffed_hls_and_direct_coexist(extractor, monkeypatch):
    direct = "https://cdn.example/movie.mp4"
    manifest = "https://cdn.example/master.m3u8"
    seen: dict = {}

    async def fake_probe(_opts, raw_items, *_a, **_k):
        seen["direct"] = raw_items[0].get("formats") or []
        return [
            {"id": "direct", "pageUrl": "https://page.example/watch", "formats": [{"url": direct}]}
        ]

    async def fake_enrich(_opts, info, items):
        seen["stream"] = info.get("formats") or []
        return [
            *items,
            {"id": "stream", "pageUrl": info.get("webpage_url") or "", "formats": []},
        ], None

    extractor.bind_streams(None, fake_enrich, lambda direct, stream: [*direct, *stream])
    monkeypatch.setattr(extractor.discoverer, "probe_items", fake_probe)
    opts = ExtractOptions(
        contexts=[
            RequestContext(url=direct, mime="video/mp4"),
            RequestContext(url=manifest, kind="hls"),
        ]
    )
    page = await extractor.discoverer.extract_sniffed(opts, "https://page.example/watch")
    assert page is not None
    assert [f["url"] for f in seen["direct"]] == [direct]
    assert [f["url"] for f in seen["stream"]] == [manifest]
    assert [item["id"] for item in page["items"]] == ["direct", "stream"]


def test_probe_cache_keys_and_drops_automatic_captions(cache: ProbeCache):
    assert getattr(cache._infos, "global_ttl", None) is None
    assert options_key(ExtractOptions(playlist=False)) == options_key(ExtractOptions())
    assert info_signature(ExtractOptions(playlist=False)) == info_signature(ExtractOptions())

    opts = ExtractOptions()
    url = "https://page.example/watch"
    info = {
        "id": "v1",
        "webpage_url": url,
        "formats": [{"format_id": "1", "url": "https://cdn.example/v.mp4"}],
        "automatic_captions": {"en": [{"ext": "vtt", "url": "https://cdn.example/en.vtt"}]},
        "subtitles": {"en": [{"ext": "srt", "url": "https://cdn.example/en.srt"}]},
    }
    cache.register_info(opts, url, info, [(info, {})])
    hit = cache.get_info(opts, url)
    assert hit is not None and "automatic_captions" not in hit
    assert hit["subtitles"] == info["subtitles"]

    cache.write_task("g1", info)
    stored = cache.read_task("g1")
    assert stored is not None and "automatic_captions" not in stored
    assert stored["formats"] == info["formats"]


async def test_fallback_unsupported_url_returns_no_media_and_preserves_custom_error(
    extractor, monkeypatch
):
    from yt_dlp.utils import UnsupportedError

    from downloadanything.schema.taxonomy import CODE_NO_MEDIA

    monkeypatch.setattr(extractor.ytdlp, "has_dedicated", lambda _u: False)
    monkeypatch.setattr(
        extractor.ytdlp,
        "_extract_blocking",
        lambda *_a, **_k: (_ for _ in ()).throw(
            UnsupportedError("Unsupported URL: https://spa.example/d/abc")
        ),
    )
    page = await extractor.ytdlp.extract(
        ExtractOptions(), "https://spa.example/d/abc", fallback=True
    )
    assert page["items"] == []
    assert page["errorCode"] == CODE_NO_MEDIA
    assert page["error"] == "no media found on page"

    # Dedicated (non-fallback) unsupported errors stay CODE_FAIL with the original message
    ded = await extractor.ytdlp.extract(
        ExtractOptions(), "https://spa.example/d/abc", fallback=False
    )
    assert ded["errorCode"] == CODE_FAIL
    assert "Unsupported URL" in ded["error"]

    # When fallback yt-dlp yields CODE_NO_MEDIA, a specific custom_page error wins
    monkeypatch.setattr(
        extractor.discoverer,
        "extract_custom",
        _stage(
            [], "custom", {"input": "u", "items": [], "error": "HTTP 403", "errorCode": CODE_FAIL}
        ),
    )
    monkeypatch.setattr(extractor.discoverer, "extract_sniffed", _stage([], "sniffed", None))
    res = await extractor.extract_url(ExtractOptions(), "https://spa.example/d/abc")
    assert res["error"] == "HTTP 403" and res["errorCode"] == CODE_FAIL


async def test_known_piracy_uses_custom_and_sniffed_fallback(extractor, monkeypatch):
    from yt_dlp.utils import ExtractorError

    from downloadanything.extract.ytdlp import is_unsupported_error
    from downloadanything.schema.taxonomy import CODE_NO_MEDIA

    piracy_url = "https://dood.to/e/123456789"
    assert extractor.ytdlp.has_dedicated(piracy_url) is False
    assert extractor.ytdlp.has_dedicated("https://gofile.io/d/abc123") is False
    assert extractor.ytdlp.has_dedicated("https://open.spotify.com/track/1") is True

    calls: list[str] = []

    def fail_if_called(*_a, **_k):
        calls.append("ytdlp_blocking")
        raise AssertionError("yt-dlp blocking extractor should not run for KnownPiracy fallback")

    monkeypatch.setattr(extractor.ytdlp, "_extract_blocking", fail_if_called)
    monkeypatch.setattr(
        extractor.discoverer, "extract_custom", _stage(calls, "custom", {"items": []})
    )
    monkeypatch.setattr(extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", None))
    page = await extractor.extract_url(ExtractOptions(), piracy_url)
    assert calls == ["custom", "sniffed"]
    assert page["errorCode"] == CODE_NO_MEDIA
    assert page["error"] == "no media found on page"

    # Direct media URLs on KnownPiracy hosts still go through GenericIE (direct_only=True)
    direct_calls: list[str] = []

    def fake_direct(*_a, **_k):
        direct_calls.append("ytdlp_blocking")
        return (
            {
                "id": "v",
                "extractor_key": "Generic",
                "url": "https://gofile.io/d/abc/video.mp4",
                "ext": "mp4",
                "webpage_url": "https://gofile.io/d/abc/video.mp4",
            },
            lambda _ctx: [],
        )

    monkeypatch.setattr(extractor.ytdlp, "_extract_blocking", fake_direct)
    direct = await extractor.ytdlp.extract(
        ExtractOptions(), "https://gofile.io/d/abc/video.mp4", probe=True, fallback=True
    )
    assert direct_calls == ["ytdlp_blocking"] and direct["items"]

    # Redirecting from an unknown host into KnownPiracyIE still maps to CODE_NO_MEDIA on fallback
    piracy_exc = ExtractorError(
        "[Piracy] This website is no longer supported since it has been determined to be "
        "primarily used for piracy. DO NOT open issues for it",
        expected=True,
    )
    assert is_unsupported_error(piracy_exc) is True
    monkeypatch.setattr(
        extractor.ytdlp,
        "_extract_blocking",
        lambda *_a, **_k: (_ for _ in ()).throw(piracy_exc),
    )
    redir = await extractor.ytdlp.extract(
        ExtractOptions(), "https://short.example/to-piracy", fallback=True
    )
    assert redir["errorCode"] == CODE_NO_MEDIA
    assert redir["error"] == "no media found on page"


async def test_extension_sniffed_runs_right_after_custom_when_contexts_present(
    extractor, monkeypatch
):
    from downloadanything.schema.taxonomy import CODE_NO_MEDIA

    opts = ExtractOptions(contexts=[RequestContext(url="https://cdn.example/master.m3u8")])
    stream_page = {
        "input": "https://page.example/v",
        "extractor": "extension",
        "items": [
            {
                "id": "s1",
                "pageUrl": "https://page.example/v",
                "stream": {"tracks": [{"kind": "video", "height": 1080}]},
                "formats": [{"url": "https://cdn.example/master.m3u8", "kind": "stream"}],
            }
        ],
    }
    calls: list[str] = []
    monkeypatch.setattr(extractor.ytdlp, "has_dedicated", lambda _u: False)
    monkeypatch.setattr(
        extractor.discoverer, "extract_custom", _stage(calls, "custom", _media_page())
    )
    monkeypatch.setattr(
        extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", stream_page)
    )
    monkeypatch.setattr(extractor.ytdlp, "extract", _stage(calls, "ytdlp", {"items": []}))
    page = await extractor.extract_url(opts, "https://page.example/v")
    assert calls == ["custom", "sniffed"]
    assert page is stream_page

    # When both custom (error) and sniffed return nothing, sniffed is not called twice
    calls.clear()
    err_page = {
        "input": "https://page.example/v",
        "items": [],
        "error": "HTTP 403",
        "errorCode": CODE_FAIL,
    }
    monkeypatch.setattr(extractor.discoverer, "extract_custom", _stage(calls, "custom", err_page))
    monkeypatch.setattr(extractor.discoverer, "extract_sniffed", _stage(calls, "sniffed", None))
    monkeypatch.setattr(
        extractor.ytdlp,
        "extract",
        _stage(
            calls,
            "ytdlp",
            {
                "input": "https://page.example/v",
                "items": [],
                "error": "no media found on page",
                "errorCode": CODE_NO_MEDIA,
            },
        ),
    )
    res = await extractor.extract_url(opts, "https://page.example/v")
    assert calls == ["custom", "sniffed", "ytdlp"]
    assert res is err_page
