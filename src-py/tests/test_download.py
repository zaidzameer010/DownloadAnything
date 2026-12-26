import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import msgspec
import pytest

from downloadanything.download import manager as mgr_mod
from downloadanything.download import ytdlp_dl
from downloadanything.download.manager import TaskManager, TaskRecord
from downloadanything.schema.wire import (
    DownloadRequest,
    EngineKind,
    FileRequest,
    PageRequest,
    QualitySelection,
    Status,
    StreamRequest,
    TorrentRequest,
)


def test_request_union_validates_kind_and_camel_case():
    req = msgspec.convert(
        {"kind": "page", "url": "https://x/a.mp4", "filenameHint": "a", "title": "T"},
        DownloadRequest,
    )
    assert isinstance(req, PageRequest)
    encoded = msgspec.json.decode(msgspec.json.encode(req))
    assert encoded["filenameHint"] == "a"
    assert encoded["kind"] == "page"

    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({"url": "https://x/a.mp4"}, DownloadRequest)
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({"kind": "nope", "url": "https://x/a.mp4"}, DownloadRequest)


def test_torrent_request_carries_only_torrent_fields():
    torrent = msgspec.convert(
        {"kind": "torrent", "url": "magnet:?xt=urn:btih:abc", "selectFiles": "1-3"},
        DownloadRequest,
    )
    assert isinstance(torrent, TorrentRequest)
    encoded = msgspec.json.decode(msgspec.json.encode(torrent))
    assert encoded["selectFiles"] == "1-3"
    assert "filename" not in encoded and "quality" not in encoded


def test_format_selector_height_audio_and_file():
    assert "b[height=1080]" in ytdlp_dl.format_selector(
        PageRequest(url="https://x/v", quality=QualitySelection(height=1080))
    )
    assert ytdlp_dl.format_selector(
        PageRequest(url="https://x/v", quality=QualitySelection(audio_only=True))
    ).startswith("ba[format_note*=original]")
    assert ytdlp_dl.format_selector(PageRequest(url="https://x/v", media="file")) == "b"
    assert "137" in ytdlp_dl.format_selector(
        PageRequest(url="https://x/v", repr_id="137", quality=QualitySelection(height=720))
    )


def test_build_download_params_native_chunking_and_manifest_guard(config, aria2, settings):
    task = TaskRecord(
        "g1", PageRequest(url="https://x/a.mp4", filename_hint="clip", category="Test")
    )
    params = ytdlp_dl.build_download_params(task, settings, config, aria2)
    assert params["format"].startswith("(")
    assert params["outtmpl"] == "clip.%(ext)s"
    assert params["paths"]["home"].endswith("out")
    assert params["http_chunk_size"] == 10 * 1024 * 1024
    assert "external_downloader" not in params
    assert params["retries"] == 3

    manifest = TaskRecord("g2", PageRequest(url="https://x/a.m3u8"))
    with pytest.raises(ValueError, match="probe this manifest"):
        ytdlp_dl.build_download_params(manifest, settings, config, aria2)


def test_long_verbatim_filename_truncation_preserves_extension(config, aria2, settings):
    filename = f"{'a' * 180}.mp4"
    task = TaskRecord(
        "g1",
        FileRequest(url="https://x/a.mp4", media="file", filename=filename, category="Test"),
    )
    outtmpl = ytdlp_dl.build_download_params(task, settings, config, aria2)["outtmpl"]
    assert len(outtmpl) <= 150
    assert outtmpl.endswith(".mp4")


async def test_enqueue_routing_and_guards(tasks: TaskManager, settings, monkeypatch):
    async def fake_launch(_task, _settings):
        return None

    monkeypatch.setattr(tasks, "launch", fake_launch)
    gid, error = await tasks.enqueue(settings, PageRequest(url="https://x/a.mp4"))
    assert error is None and gid
    assert tasks.get(gid) is not None

    gid, error = await tasks.enqueue(settings, PageRequest(url="https://x/a.m3u8"))
    assert gid is None and error is not None and "probe this manifest" in error

    gid, error = await tasks.enqueue(settings, StreamRequest(url="https://x/a.m3u8"))
    assert gid is None and error is not None and "inventory source" in error

    gid, error = await tasks.enqueue(settings, TorrentRequest(url="magnet:?xt=urn:btih:abc"))
    assert gid is None and error is not None and "aria2-next" in error


def test_direct_file_task_and_cache_replay(
    config, store, cookies, cache, aria2, settings, monkeypatch
):
    task = TaskRecord(
        "g1",
        FileRequest(
            url="https://cdn.example/video.mp4?click=1",
            media="file",
            postprocess=True,
            filename="video.mp4",
        ),
    )
    info = ytdlp_dl._direct_file_info(task, task.req.url)
    assert info["ext"] == "mp4"
    assert info["extractor"] == "DownloadAnything"

    url = "https://page.example/watch?v=1"
    probe_opts = ytdlp_dl._extract_opts(
        TaskRecord("g-cache", PageRequest(url=url, repr_id="1")), settings, config
    )
    sample = {
        "id": "v1",
        "webpage_url": url,
        "formats": [{"format_id": "1", "url": "https://cdn.example/v.mp4"}],
        "automatic_captions": {"en": [{"ext": "vtt", "url": "https://cdn.example/en.vtt"}]},
    }
    cache.register_info(probe_opts, url, sample, [(sample, {})])
    replay_task = TaskRecord("g-cache", PageRequest(url=url, repr_id="1"))
    assert cache.seed_task(replay_task.gid, probe_opts, (url,))

    class ReplayYdl:
        def __init__(self, p):
            self.params = dict(p)
            self.cookiejar = None

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def add_post_processor(self, *_a, **_k):
            return None

        def _write_subtitles(self, *_a, **_k):
            return {}

        def _write_thumbnails(self, *_a, **_k):
            return {}

        def post_process(self, *_a, **_k):
            return {}

        def extract_info(self, *args, **kwargs):
            raise AssertionError("seeded probe cache must skip re-extraction")

        def process_ie_result(self, info, download=False):
            assert download is True
            assert "automatic_captions" not in info
            return info

    monkeypatch.setattr(ytdlp_dl, "SanitizingYoutubeDL", ReplayYdl)
    params = ytdlp_dl.build_download_params(replay_task, settings, config, aria2)
    got = ytdlp_dl._download_with_ydl(
        replay_task, settings, config, store, cookies, cache, params, url
    )
    assert got["id"] == "v1"


def test_intercepted_media_file_downloads_as_a_file(
    config, store, cookies, cache, aria2, settings, tmp_path, out_dir
):
    payload = b"intercepted media bytes"
    source = tmp_path / "source.mp4"
    source.write_bytes(payload)
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    s = msgspec.structs.replace(
        settings,
        embed_thumbnail=False,
        embed_subtitles=False,
        embed_metadata=False,
        embed_chapters=False,
    )
    try:
        url = f"http://127.0.0.1:{server.server_port}/source.mp4?click=1"
        task = TaskRecord(
            "g1",
            FileRequest(
                url=url,
                media="file",
                postprocess=True,
                filename="video.mp4",
                category="Test",
            ),
        )
        params = ytdlp_dl.build_download_params(task, s, config, aria2)
        ytdlp_dl._download_with_ydl(task, s, config, store, cookies, cache, params, url)
        assert (out_dir / "video.mp4").read_bytes() == payload
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_progress_and_postprocessor_hooks(store):
    task = TaskRecord("g1", PageRequest(url="https://x/a.mp4"))
    hook = ytdlp_dl._progress_hook(task, store)
    hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100, "speed": 10})
    assert task.status == Status.ACTIVE
    assert task.downloaded == 50
    assert task.total == 100
    hook({"status": "finished", "total_bytes": 100})
    assert task.done_bytes == 100
    assert task.speed == 0.0

    frag_task = TaskRecord("g2", PageRequest(url="https://x/a.m3u8"))
    fhook = ytdlp_dl._progress_hook(frag_task, store)
    fhook({"status": "downloading", "fragment_index": 3, "fragment_count": 10})
    assert frag_task.fragments == {"done": 3, "total": 10}
    fhook({"status": "finished", "fragment_count": 10})
    assert frag_task.fragments == {"done": 10, "total": 10}

    pp_task = TaskRecord("g3", PageRequest(url="https://x/a.mp4"))
    pp_task.dl_seen = True
    phook = ytdlp_dl._pp_hook(pp_task, store)
    phook({"status": "started", "info_dict": {"filepath": "/tmp/a.mp4"}})
    assert pp_task.status == Status.POSTPROCESSING
    assert pp_task.filename == "/tmp/a.mp4"


def test_run_ytdlp_blocking_complete_fallback_error_and_cancel(
    tasks: TaskManager, settings, monkeypatch, out_dir
):
    from yt_dlp.utils import DownloadCancelled, DownloadError

    final = out_dir / "a.mp4"
    final.write_bytes(b"data")
    task = tasks.add(PageRequest(url="https://x/a.mp4"))
    monkeypatch.setattr(
        mgr_mod,
        "download_with_fallbacks",
        lambda *a, **k: {"requested_downloads": [{"filepath": str(final)}]},
    )
    tasks._run_ytdlp_blocking(task, settings, task.gen)
    assert task.status == Status.COMPLETE
    assert task.filename == str(final)
    assert task.total == 4

    # 403 from aria2-next falls back cleanly to native yt-dlp
    fb_task = tasks.add(PageRequest(url="https://x/b.mp4"))
    engines: list[str] = []

    def fake_ydl(_t, s, *_a, **_k):
        engines.append(str(s.downloader_engine))
        if len(engines) == 1:
            raise DownloadError("ERROR: aria2-next download failed: HTTP 403")
        return {"requested_downloads": [{"filepath": str(final)}]}

    monkeypatch.setattr(ytdlp_dl, "_download_with_ydl", fake_ydl)
    monkeypatch.setattr(mgr_mod, "download_with_fallbacks", ytdlp_dl.download_with_fallbacks)
    aria_settings = msgspec.structs.replace(settings, downloader_engine=EngineKind.ARIA2_NEXT)
    tasks._run_ytdlp_blocking(fb_task, aria_settings, fb_task.gen)
    assert engines == ["aria2_next", "ytdlp"]
    assert fb_task.status == Status.COMPLETE

    # Error path
    err_task = tasks.add(PageRequest(url="https://x/c.mp4"))

    def boom(*_a, **_k):
        raise RuntimeError("network down")

    monkeypatch.setattr(mgr_mod, "download_with_fallbacks", boom)
    tasks._run_ytdlp_blocking(err_task, settings, err_task.gen)
    assert err_task.status == Status.ERROR
    assert "network down" in err_task.error

    # Cancel path
    cancel_task = tasks.add(PageRequest(url="https://x/d.mp4"))

    def cancel(*_a, **_k):
        raise DownloadCancelled("aborted")

    monkeypatch.setattr(mgr_mod, "download_with_fallbacks", cancel)
    tasks._run_ytdlp_blocking(cancel_task, settings, cancel_task.gen)
    assert cancel_task.status == Status.PAUSED


def test_can_remux_skips_audio_and_incompatible_webm():
    assert not ytdlp_dl._can_remux("clip.mp3", {"ext": "mp3"}, "mp4", None)
    assert not ytdlp_dl._can_remux("clip.ogg", {"ext": "ogg"}, "mp4", None)
    assert not ytdlp_dl._can_remux("clip.wav", {"ext": "wav"}, "mp4", None)
    assert not ytdlp_dl._can_remux("clip.mp4", {"ext": "mp4"}, "mp4", None)
    assert not ytdlp_dl._can_remux("clip.bin", {"vcodec": "none", "ext": "mkv"}, "mp4", None)
    assert not ytdlp_dl._can_remux("clip.webm", {"ext": "webm"}, "mp4", None)
    assert ytdlp_dl._can_remux("clip.mov", {"ext": "mov"}, "mp4", None)
    assert ytdlp_dl._can_remux("clip.webm", {"ext": "webm"}, "mkv", None)


def test_apply_scoped_headers_and_aria2_downloader_merge_headers(settings, tmp_path):
    from types import SimpleNamespace

    from downloadanything.aria2.daemon import LegOutcome
    from downloadanything.schema.wire import HeaderPair, RequestContext

    req = FileRequest(
        url="https://cdn.example/video.mp4",
        media="file",
        referer="https://page.example/post",
        contexts=[
            RequestContext(
                url="https://cdn.example/video.mp4",
                headers=[
                    HeaderPair(name="origin", value="https://page.example"),
                    HeaderPair(name="referer", value="https://page.example/exact"),
                    HeaderPair(name="user-agent", value="BrowserUA"),
                    HeaderPair(name="accept-language", value="en-US"),
                    HeaderPair(name="x-auth", value="tok"),
                ],
            ),
            RequestContext(
                url="https://other.example/other",
                headers=[HeaderPair(name="origin", value="https://evil.example")],
            ),
        ],
    )
    info = {"url": "https://cdn.example/video.mp4"}
    ytdlp_dl._apply_scoped_headers(info, req)
    assert info["http_headers"] == {
        "origin": "https://page.example",
        "referer": "https://page.example/exact",
        "user-agent": "BrowserUA",
        "accept-language": "en-US",
        "x-auth": "tok",
    }

    seen: dict = {}

    class FakeAria2:
        def download_leg_sync(self, **kwargs):
            seen["options"] = kwargs["options"]
            return LegOutcome(ok=True, path=str(tmp_path / "video.mp4.part"))

    class FakeJar:
        def get_cookie_header(self, _url):
            return "sid=abc"

    fake_ydl = SimpleNamespace(cookiejar=FakeJar(), report_error=lambda _m: None)
    params = {
        "_da_aria2": FakeAria2(),
        "_da_settings": settings,
        "http_headers": {
            "User-Agent": "DefaultUA",
            "Accept-Language": "en",
            "Referer": "https://page.example/fallback",
        },
    }
    dl = object.__new__(ytdlp_dl.Aria2NextDownloader)
    dl.ydl = fake_ydl  # type: ignore[assignment]
    dl.params = params
    dl._hook_progress = lambda *_a, **_k: None
    part = tmp_path / "video.mp4.part"
    part.write_bytes(b"ok")
    info_x = {
        "url": "https://cdn.example/video.mp4",
        "http_headers": {"x-auth": "tok", "origin": "https://page.example"},
    }
    assert dl._call_downloader(str(part), info_x) == 0
    opts = seen["options"]
    assert opts["user-agent"] == "DefaultUA"
    assert opts["referer"] == "https://page.example/fallback"
    assert "x-auth: tok" in opts["header"]
    assert "origin: https://page.example" in opts["header"]
    assert "Accept-Language: en" in opts["header"]
    assert "Cookie: sid=abc" in opts["header"]


def test_custom_extractor_downloads_extracted_url_not_page_url(
    settings, config, store, cookies, cache, aria2, monkeypatch
):
    seen: list[tuple[str, str | None]] = []

    class FakeYdl:
        def __init__(self, params):
            self.params = params
            self.cookiejar = cookies
            self._pps: dict = {}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def add_post_processor(self, *_a, **_k):
            pass

        def _write_subtitles(self, *_a, **_k):
            return {}

        def _write_thumbnails(self, *_a, **_k):
            return {}

        def post_process(self, *_a, **_k):
            return {}

        def extract_info(self, url, download=False, ie_key=None):
            assert download is False
            seen.append((url, ie_key))
            return {"id": "v1", "url": url, "ext": "mp4"}

        def sanitize_info(self, info):
            return info

        def process_ie_result(self, info, download=True):
            assert download is True
            return info

    monkeypatch.setattr(ytdlp_dl, "SanitizingYoutubeDL", FakeYdl)
    monkeypatch.setattr(cookies, "copy_into", lambda *_a, **_k: None)

    cases = [
        (
            PageRequest(
                url="https://site.example/get_file/123/",
                page_url="https://site.example/videos/post/",
                extractor="custom",
                media="file",
            ),
            ("https://site.example/get_file/123/", "Generic"),
        ),
        (
            PageRequest(
                url="https://vimeo.com/12345",
                page_url="https://site.example/videos/post/",
                extractor="custom",
                repr_id="hd",
                media="file",
            ),
            ("https://vimeo.com/12345", None),
        ),
        (
            PageRequest(
                url="https://cdn.example/x.mp4",
                page_url="https://www.youtube.com/watch?v=abc",
                extractor="yt-dlp",
                repr_id="137",
                media="file",
            ),
            ("https://www.youtube.com/watch?v=abc", None),
        ),
    ]
    for idx, (req, expected) in enumerate(cases):
        task = TaskRecord(f"g-reprobe-{idx}", req)
        params = ytdlp_dl.build_download_params(task, settings, config, aria2)
        ytdlp_dl._download_with_ydl(task, settings, config, store, cookies, cache, params, req.url)
        assert seen[-1] == expected
