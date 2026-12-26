import asyncio
import base64
import hashlib
import html
import json
import threading
import time

from yt_dlp.aes import aes_ctr_decrypt, aes_ctr_encrypt, aes_encrypt, ghash, inc, key_expansion

from downloadanything.extract import discover as discover_mod
from downloadanything.extract import html as html_mod
from downloadanything.extract.discover import (
    PageDiscoverer,
    build_rendition_siblings,
    discover_page,
)
from downloadanything.extract.ytdlp import YtdlpExtractor
from downloadanything.schema.wire import ExtractOptions


def _formats(page: dict) -> list[dict]:
    return (page.get("items") or [{}])[0].get("formats") or []


def _analyze(text: str, url: str = "https://site.test/watch/1") -> dict:
    return html_mod.analyze_page(html_mod.parse_html(text), text, url)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _gcm_encrypt(plain: bytes, key: bytes, nonce: bytes) -> tuple[bytes, bytes]:
    hash_subkey = aes_encrypt([0] * 16, key_expansion(list(key)))
    j0 = [*nonce, 0, 0, 0, 1]
    counter = inc(j0)
    cipher = aes_ctr_decrypt(list(plain), list(key), counter + [0] * (16 - len(counter)))
    pad = (16 - len(cipher) % 16) % 16
    ghash_in = cipher + [0] * (pad + 8) + list((len(cipher) * 8).to_bytes(8))
    tag = aes_ctr_encrypt(ghash(hash_subkey, ghash_in), list(key), j0)
    return bytes(cipher), bytes(tag)


def _discoverer(cookies, prober, cache) -> PageDiscoverer:
    return PageDiscoverer(cookies, prober, YtdlpExtractor(cookies, cache, prober))


def test_json_ld_next_data_microdata_and_thumbnail():
    facts = _analyze(
        """
        <html><head><title>Real Page Title</title>
        <script type="application/ld+json">
        {"@context":"https://schema.org","@graph":[
         {"@type":"WebSite","name":"Example Site"},
         {"@type":"VideoObject","name":"The Actual Video",
          "thumbnailUrl":{"@type":"ImageObject","url":"https://cdn.test/real-thumb.jpg"},
          "duration":"PT1H2M3S","contentUrl":"https://cdn.test/a.mp4",
          "author":{"@type":"Person","name":"A"},
          "uploadDate":"2024-01-02T03:04:05Z","width":1920,"height":1080}
        ]}
        </script></head><body></body></html>
        """
    )
    assert facts["title"] == "The Actual Video"
    assert facts["title_source"] == "json_ld"
    assert facts["thumbnail"] == "https://cdn.test/real-thumb.jpg"
    assert facts["durationSecs"] == 3723
    assert facts["publishedAt"] == 1704164645

    next_facts = _analyze(
        """
        <html><head><script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"video":{"title":"Next Title",
         "poster":"https:\\/\\/cdn.test\\/p.jpg",
         "duration":742,"sources":[{"file":"https:\\/\\/cdn.test\\/hls\\/master.m3u8"}]}}}}
        </script></head></html>
        """
    )
    assert next_facts["title"] == "Next Title"
    assert next_facts["media"][0]["url"] == "https://cdn.test/hls/master.m3u8"

    thumb_facts = _analyze(
        """
        <html><head>
        <meta property="og:image" content="https://cdn.test/small.jpg">
        <meta property="og:image:width" content="320">
        <meta property="og:image:height" content="180">
        <meta property="og:image" content="https://cdn.test/large.jpg">
        <meta property="og:image:width" content="1920">
        <meta property="og:image:height" content="1080">
        </head></html>
        """
    )
    assert thumb_facts["thumbnail"] == "https://cdn.test/large.jpg"


def test_titles_packer_astro_and_decrypt_playback():
    assert html_mod.generic_title("3996bb8ef68b0d8b98692a69b0546f501489543e6d")
    assert (
        _analyze(
            "<html><head><title>My Video - ExampleTube.mp4</title>"
            '<meta property="og:site_name" content="ExampleTube"></head></html>'
        )["title"]
        == "My Video"
    )
    assert _analyze("<html><head><title>Embed</title></head></html>")["title"] == ""

    packed = (
        "eval(function(p,a,c,k,e,d){e=function(c){return c};"
        "if(!''.replace(/^/,String)){while(c--){d[c]=k[c]||c}"
        "k=[function(e){return d[e]}];e=function(){return'\\\\w+'};c=1};"
        "while(c--){if(k[c]){p=p.replace(new RegExp('\\\\b'+e(c)+'\\\\b','g'),k[c])}}return p}"
        "('{\"0\":\"1\"}',10,2,'hls4|master.m3u8'.split('|'),0,{}))"
    )
    assert {"url": "master.m3u8", "hint": "hls"} in _analyze(
        f"<html><body><script>{packed}</script></body></html>"
    )["media"]

    props = json.dumps(
        {
            "sources": [
                1,
                [
                    [
                        0,
                        {
                            "name": [0, "2K"],
                            "quality": [0, "2k"],
                            "src": [0, "https://cdn.test/v_1440p.mp4"],
                        },
                    ],
                    [
                        0,
                        {
                            "name": [0, "480p"],
                            "quality": [0, None],
                            "src": [0, "https://cdn.test/v.mp4"],
                        },
                    ],
                ],
            ]
        }
    )
    page = discover_page(
        f'<html><body><astro-island props="{html.escape(props)}"></astro-island></body></html>',
        "https://site.test/v/1",
    )
    rows = {e["url"]: e for e in _formats(page)}
    assert rows["https://cdn.test/v_1440p.mp4"]["quality"] == {"height": 1440, "label": "2K"}

    plain = {"sources": [{"url": "https://cdn.test/hls/master.m3u8", "height": 1080}]}
    key, nonce = bytes(range(32)), bytes(range(12))
    cipher, tag = _gcm_encrypt(json.dumps(plain).encode(), key, nonce)
    decoys = [bytes([i]) * 24 for i in range(30)]
    decoys[18], decoys[11] = key[:16], key[16:]
    data = {
        "playback": {
            "algorithm": "AES-256-GCM",
            "version": "19",
            "iv": _b64(nonce),
            "payload": _b64(cipher + tag),
            "key_parts": [_b64(p) for p in decoys],
        }
    }
    assert html_mod.decrypt_playback(data)["playback"] == plain


def test_discover_page_urls_iframes_encodings_and_siblings():
    b64 = base64.b64encode(b"https://cdn.test/hidden/secret_1080.mp4").decode()
    hexed = "".join(f"\\x{ord(c):02x}" for c in "https://c.t/z.mp4")
    page = discover_page(
        f"""
        <html><head>
        <meta http-equiv="refresh" content="0; url=https://next.test/embed/9">
        <link rel="alternate" type="application/dash+xml" href="https://cdn.test/alt-dash">
        </head><body>
        <iframe src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js"></iframe>
        <iframe src="https://www.youtube.com/embed/2I4qMBiK6hg"></iframe>
        <iframe data-src="https://embed.test/e/abc"></iframe>
        <script>
        var a = atob("{b64}");
        var b = ["https://cdn.test/join", "ed/movie_720.mp4"].join("");
        var c = "4pm.p088/x/tset.ndc//:sptth".split("").reverse().join("");
        var e = "{hexed}";
        player.innerHTML = '//cdn.test' + ('xx\\/tok.mp4?x=1').substring(2);
        </script></body></html>
        """,
        "https://site.test/watch/1",
    )
    urls = [f["url"] for f in _formats(page)]
    assert "https://cdn.test/hidden/secret_1080.mp4" in urls
    assert "https://cdn.test/joined/movie_720.mp4" in urls
    assert "https://cdn.test/x/880p.mp4" in urls
    assert "https://c.t/z.mp4" in urls
    assert "https://cdn.test/tok.mp4?x=1" in urls
    assert "https://cdn.test/alt-dash" in urls
    assert "https://www.youtube.com/embed/2I4qMBiK6hg" in page["_iframes"]
    assert "https://embed.test/e/abc" in page["_iframes"]
    assert "https://next.test/embed/9" in page["_iframes"]
    assert len(page["_iframes"]) == 3 <= discover_mod.MAX_IFRAMES
    assert all("googlesyndication" not in u for u in page["_iframes"])

    cand = {"url": "https://cdn.test/v/clip_720p.mp4/?access-token=abc", "kind": "progressive"}
    siblings = build_rendition_siblings(cand, [cand])
    sib_urls = [s["url"] for s in siblings]
    assert "https://cdn.test/v/clip_1080p.mp4/?access-token=abc" in sib_urls
    assert all(s["quality"]["height"] >= 360 for s in siblings)


def test_api_endpoints_and_pcfg_handshake(cookies, prober, cache, monkeypatch):
    text = (
        "<html><body><script>"
        'let filecode=getFilecodeFromURL(); let apiURL="/api/stream";'
        'fetch(apiURL,{method:"POST",body:JSON.stringify({filecode:filecode})});'
        "</script></body></html>"
    )
    endpoints = html_mod.api_endpoints("https://site.test/e/2c0e2af4d19b", text)
    assert ("https://site.test/api/stream/2c0e2af4d19b", None) in endpoints
    assert ("https://site.test/api/stream", {"filecode": "2c0e2af4d19b"}) in endpoints

    pcfg_html = (
        '<html><body><script type="application/json" id="pcfg">'
        '{"id":"vid123","title":"T","src":null,"plan":{"x":1},"pk":"k1","pe":9}'
        "</script></body></html>"
    )
    posted = {}

    def fake_api(_opts, url, _cookies, post=None):
        posted["url"], posted["post"] = url, post
        return {"ok": True, "src": "https://cdn.test/h/vid123.m3u8"}

    monkeypatch.setattr(html_mod, "fetch_api_json", fake_api)
    disc = _discoverer(cookies, prober, cache)
    found = disc._pcfg_media(ExtractOptions(), "https://player.test/e/vid123", pcfg_html)
    assert found is not None
    assert posted["url"] == "https://player.test/x/k/vid123"
    assert posted["post"]["pd"] == hashlib.sha256(b'{"x":1}').hexdigest()
    assert found["formats"][0]["url"] == "https://cdn.test/h/vid123.m3u8"


async def test_probe_items_drops_noise_caps_concurrency_and_isolates_errors(
    cookies, prober, cache, monkeypatch
):
    disc = _discoverer(cookies, prober, cache)
    active = 0
    max_active = 0
    lock = threading.Lock()

    async def fake_extract(_opts, url, **_k):
        def block():
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.02)
            finally:
                with lock:
                    active -= 1
            if "bad" in url:
                raise RuntimeError("boom")
            return {
                "items": [{"formats": [{"url": url, "kind": "progressive", "container": "mp4"}]}]
            }

        return await asyncio.to_thread(block)

    async def no_stat(*_a, **_k):
        return None

    monkeypatch.setattr(disc._ytdlp, "extract", fake_extract)
    monkeypatch.setattr(prober, "probe_direct_files", no_stat)
    monkeypatch.setattr(prober, "enrich_item", lambda *a, **k: None)

    raw = {
        "id": "https://site.test/p",
        "pageUrl": "https://site.test/p",
        "formats": [
            {"url": "https://cdn.test/bad", "kind": "progressive"},
            {"url": "https://cdn.test/v1", "kind": "progressive"},
            {"url": "https://cdn.test/v2", "kind": "progressive"},
            {"url": "https://cdn.test/v3", "kind": "progressive"},
        ],
    }
    items = await disc.probe_items(ExtractOptions(), [raw], "https://site.test/p")
    assert 1 < max_active <= discover_mod.MAX_PROBE_WORKERS
    urls = [f["url"] for item in items for f in item["formats"]]
    assert "https://cdn.test/v1" in urls and "https://cdn.test/bad" not in urls


def test_enhanced_decoders_player_configs_attrs_and_api_gating():
    # Multiple packed blocks including double-quoted payload
    p1 = "eval(function(p,a,c,k,e,d){return p}('{\"0\":\"1\"}',10,2,'hls|a.m3u8'.split('|'),0,{}))"
    p2 = (
        "eval(function(p,a,c,k,e,d){return p}"
        '("{\\"0\\":\\"1\\"}",10,2,"mp4|https://cdn.test/b.mp4".split("|"),0,{}))'
    )
    unpacked = html_mod.unpack_packers(f"{p1};{p2}")
    assert (
        len(unpacked) == 2 and "a.m3u8" in unpacked[0] and "https://cdn.test/b.mp4" in unpacked[1]
    )

    # Short base64, double base64, percent-encoded URL, double-escaped slash, plain JS concat
    short_b64 = base64.b64encode(b"https://a.t/v.mp4").decode()
    dbl_b64 = base64.b64encode(base64.b64encode(b"https://d.t/dbl_720p.mp4")).decode()
    pct = "https%3A%2F%2Fcdn.test%2Fpct%2Fmaster.m3u8"
    page = discover_page(
        f"""
        <html><body>
        <div class="player" data-hls="https://cdn.test/attr/master.m3u8"></div>
        <video data-setup="{{'sources':[{{'src':'https://cdn.test/vjs_720p.mp4','label':'720p'}}]}}"></video>
        <iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>
        <iframe src="https://maps.google.com/maps?q=1"></iframe>
        <iframe src="https://embed1.test/e/1"></iframe>
        <iframe src="https://embed2.test/e/2"></iframe>
        <iframe src="https://embed3.test/e/3"></iframe>
        <script>
        var s = "{short_b64}";
        var d = "{dbl_b64}";
        var p = "{pct}";
        var j = "https://cdn.test/" + "concat/" + "clip_1080p.mp4";
        var esc = "https:\\\\/\\\\/cdn.test\\\\/double_esc.mp4";
        window.__INITIAL_STATE__ = {{
            media: {{
                hlsUrl: "https://cdn.test/state/live.m3u8",
                tracks: [{{
                    file: "https://cdn.test/en.vtt",
                    kind: "captions",
                    srclang: "en",
                    label: "English"
                }}]
            }}
        }};
        jwplayer("p").setup({{file: "https://cdn.test/jw/main.m3u8"}});
        </script></body></html>
        """,
        "https://site.test/watch/99",
    )
    urls = {f["url"] for f in _formats(page)}
    assert "https://cdn.test/attr/master.m3u8" in urls
    assert "https://cdn.test/vjs_720p.mp4" in urls
    assert "https://a.t/v.mp4" in urls
    assert "https://d.t/dbl_720p.mp4" in urls
    assert "https://cdn.test/pct/master.m3u8" in urls
    assert "https://cdn.test/concat/clip_1080p.mp4" in urls
    assert "https://cdn.test/double_esc.mp4" in urls
    assert "https://cdn.test/state/live.m3u8" in urls
    assert "https://cdn.test/jw/main.m3u8" in urls
    vjs = next(f for f in _formats(page) if f["url"] == "https://cdn.test/vjs_720p.mp4")
    assert vjs["quality"]["label"] == "720p"
    subs = {s["url"] for s in (page["items"][0].get("subtitles") or [])}
    assert "https://cdn.test/en.vtt" in subs
    # Captcha/map widgets skipped and up to 4 real embeds kept
    assert all("recaptcha" not in u and "maps.google" not in u for u in page["_iframes"])
    assert len(page["_iframes"]) == 3

    # Blind REST API guesses only fire when SPA shell carries media cues
    plain_spa = (
        '<html><body><div id="root">   </div>'
        '<script type="module" src="/app.js"></script></body></html>'
    )
    assert html_mod.api_endpoints("https://site.test/page/abcdef12", plain_spa) == []
    media_spa = '<html><body><div id="root"></div><title>Watch Video</title></body></html>'
    assert len(html_mod.api_endpoints("https://site.test/d/abcdef12", media_spa)) == 8


async def test_api_early_cancel_subtitles_and_ffprobe_dedupe(cookies, prober, cache, monkeypatch):
    disc = _discoverer(cookies, prober, cache)
    # 1. _api_probe preserves subtitles and _discover_api_item cancels remaining slow probes
    monkeypatch.setattr(
        html_mod,
        "api_endpoints",
        lambda *_a: [
            ("https://site.test/api/fast/abc123", None),
            ("https://site.test/api/slow/abc123", None),
        ],
    )
    cancelled = []

    def fake_api(_opts, url, _cookies, _post=None):
        if "slow" in url:
            time.sleep(0.3)
            cancelled.append(False)
            return None
        return {
            "sources": [{"file": "https://cdn.test/api.m3u8"}],
            "tracks": [{"file": "https://cdn.test/api.vtt", "kind": "captions", "srclang": "en"}],
        }

    monkeypatch.setattr(html_mod, "fetch_api_json", fake_api)
    t0 = time.monotonic()
    item = await disc._discover_api_item(
        ExtractOptions(), "https://site.test/d/abc123", "<html></html>"
    )
    assert item is not None and (time.monotonic() - t0) < 0.25
    assert item["formats"][0]["url"] == "https://cdn.test/api.m3u8"
    assert item["subtitles"] == [{"url": "https://cdn.test/api.vtt", "lang": "en"}]

    # 2. run_ffprobes calls enrich_item once per item even when it has multiple formats
    enrich_calls = 0

    def fake_enrich(_opts, _item):
        nonlocal enrich_calls
        enrich_calls += 1

    async def no_stat(*_a, **_k):
        return None

    async def no_extract(*_a, **_k):
        return {"items": []}

    monkeypatch.setattr(prober, "enrich_item", fake_enrich)
    monkeypatch.setattr(prober, "probe_direct_files", no_stat)
    monkeypatch.setattr(disc._ytdlp, "extract", no_extract)
    raw = {
        "id": "multi",
        "pageUrl": "https://site.test/p",
        "formats": [
            {"url": "https://cdn.test/a.mp4", "kind": "progressive", "container": "mp4"},
            {"url": "https://cdn.test/b.mp4", "kind": "progressive", "container": "mp4"},
            {"url": "https://cdn.test/c.mp4", "kind": "progressive", "container": "mp4"},
        ],
    }
    await disc.probe_items(ExtractOptions(), [raw], "https://site.test/p")
    assert enrich_calls == 1


def test_html_fetch_blocks_private_targets(cookies):
    assert html_mod.fetch_page(ExtractOptions(), "http://127.0.0.1:1/secret", cookies) is None
    assert html_mod.fetch_api_json(ExtractOptions(), "http://127.0.0.1:1/api", cookies) is None
    assert html_mod.fetch_oembed(ExtractOptions(), "http://169.254.169.254/latest", cookies) is None


async def test_extract_sniffed_attaches_subtitles_to_stream_items(cookies, prober, cache):
    from downloadanything.schema.wire import RequestContext

    async def fake_enrich(_opts, info, _items):
        return [{"id": "s1", "pageUrl": info.get("webpage_url") or "", "formats": []}], None

    disc = _discoverer(cookies, prober, cache)
    disc.set_stream_hooks(fake_enrich, lambda d, s: [*d, *s])
    opts = ExtractOptions(
        contexts=[
            RequestContext(url="https://cdn.test/master.m3u8", kind="hls"),
            RequestContext(url="https://cdn.test/subs_en.vtt", label="English"),
        ]
    )
    page = await disc.extract_sniffed(opts, "https://site.test/watch")
    assert page is not None
    assert page["items"][0]["subtitles"] == [
        {"url": "https://cdn.test/subs_en.vtt", "name": "English"}
    ]


async def test_cloudflare_challenge_error_surfaces_from_custom_extract(
    cookies, prober, cache, monkeypatch
):
    from downloadanything import net
    from downloadanything.schema.taxonomy import CODE_FAIL

    class FakeResp:
        def __init__(self) -> None:
            self.status_code = 403
            self.headers = {"cf-mitigated": "challenge"}

        def close(self) -> None:
            pass

    class FakeSession:
        def get(self, *_a, **_k):
            return FakeResp()

    monkeypatch.setattr(net, "public_url_issue", lambda _u: None)
    monkeypatch.setattr(net, "session", lambda: FakeSession())
    disc = _discoverer(cookies, prober, cache)
    page = await disc.extract_custom(ExtractOptions(), "https://site.test/video")
    assert page is not None
    assert page["errorCode"] == CODE_FAIL
    assert "Cloudflare challenge" in page["error"]
    assert "extension" in page["error"]


async def test_custom_extract_logs_drop_stages_without_query_tokens(
    cookies, prober, cache, monkeypatch
):
    import structlog.testing

    from downloadanything.extract import html as html_mod

    html = (
        "<html><body>"
        "<video src='https://cdn.test/preview_clip.mp4?token=secret123'></video>"
        "</body></html>"
    )
    monkeypatch.setattr(
        html_mod,
        "fetch_page_with_error",
        lambda *_a, **_k: (("https://site.test/watch", html), None),
    )
    disc = _discoverer(cookies, prober, cache)
    with structlog.testing.capture_logs() as logs:
        page = await disc.extract_custom(ExtractOptions(), "https://site.test/watch")
    assert page is not None and page["items"] == []
    dropped = [e for e in logs if e.get("event") == "custom extract dropped all candidates"]
    assert len(dropped) == 1
    assert dropped[0]["directRaw"] == 1
    assert dropped[0]["ordered"] == 0
    assert dropped[0]["sample"] == ["progressive:mp4:preview:-:cdn.test/preview_clip.mp4"]
    assert "secret123" not in str(dropped[0])
