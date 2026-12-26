import pytest
from yt_dlp import YoutubeDL

from downloadanything.download.manager import TaskRecord
from downloadanything.media.rank import order_alternative_items, sort_stream_tracks
from downloadanything.schema.wire import (
    ExtractOptions,
    StreamInventory,
    StreamProtocol,
    StreamRequest,
    StreamSelection,
    StreamTrack,
    TrackKind,
)
from downloadanything.streaming.inventory import (
    InventoryEntry,
    StreamPlan,
    StreamService,
    merge_stream_items,
    resolve_selection,
)
from downloadanything.streaming.manifest import (
    EngineTrack,
    FetchedManifest,
    StreamFetchError,
    UnsupportedStream,
    hls_segment_count,
    inventory_from_native,
    mpd_segment_counts,
    native_formats,
    text_facts,
    variant_uri,
)
from downloadanything.streaming.runner import _expected_spec, init_task_stream


def _inventory_for(text: str, protocol: str = "hls"):
    url = (
        "https://cdn.example/master.m3u8"
        if protocol == "hls"
        else "https://cdn.example/manifest.mpd"
    )
    with YoutubeDL({"quiet": True}) as ydl:
        native = native_formats(protocol, text, url, ydl)
    return inventory_from_native(FetchedManifest(url, text, protocol), native)


HLS_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="audio/en.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.4d401f",AUDIO="aud"
video/720.m3u8
"""

HLS_MEDIA = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:12
#EXT-X-PLAYLIST-TYPE:VOD
#EXTINF:12.0,
s0000.ts
#EXTINF:12.0,
s0001.ts
#EXT-X-ENDLIST
"""


def _entry(
    *,
    protection: str = "clear",
    support: str | None = None,
    height: int | None = 720,
    source_id: str = "src_1",
    manifest_url: str = "https://cdn.example/master.m3u8",
) -> InventoryEntry:
    inv = StreamInventory(
        source_id=source_id,
        revision="rev_1",
        protocol=StreamProtocol.HLS,
        title="T",
        duration_secs=60,
        protection=protection,
        support=support,
        tracks=[
            StreamTrack(id="v", kind=TrackKind.VIDEO, height=height, bandwidth=1000, muxed=True)
        ],
    )
    return InventoryEntry(
        source_id=source_id,
        input_url=manifest_url,
        session_key=(),
        inventory=inv,
        engine={},
        subtitles={},
        http_headers={},
        cookies=[],
        proxy=None,
        check_certificate=True,
        opts=ExtractOptions(),
        manifest_url=manifest_url,
        manifest_text="#EXTM3U\n",
    )


def test_hls_master_media_and_variant_uri():
    inv, engine, subtitles = _inventory_for(HLS_MASTER)
    assert {t.kind for t in inv.tracks} == {TrackKind.VIDEO, TrackKind.AUDIO}
    video = next(t for t in inv.tracks if t.kind == TrackKind.VIDEO)
    audio = next(t for t in inv.tracks if t.kind == TrackKind.AUDIO)
    assert video.height == 720 and not video.muxed
    assert audio.language == "en"
    assert engine[video.id].url.endswith("video/720.m3u8")
    assert subtitles == {}

    media_inv = _inventory_for(HLS_MEDIA)[0]
    assert len(media_inv.tracks) == 1 and media_inv.tracks[0].muxed
    assert media_inv.tracks[0].segments == 2

    ladder = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="EN",LANGUAGE="en",URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="ES",LANGUAGE="es",URI="audio/es.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,AUDIO="a"
video/720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,AUDIO="a"
video/360.m3u8
"""
    base = "https://cdn.example/master.m3u8"
    assert (
        variant_uri(ladder, base, StreamTrack(id="v", kind="video", width=640, height=360)) or ""
    ).endswith("360.m3u8")
    assert (
        variant_uri(ladder, base, StreamTrack(id="a", kind="audio", language="es")) or ""
    ).endswith("es.m3u8")


def test_hls_track_ordering_floor_hdr_and_text_facts():
    manifest = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=426x240,CODECS="avc1.4d401e"
video/240.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080,VIDEO-RANGE=SDR,CODECS="hvc1.2.4.L123.00"
video/sdr.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080,VIDEO-RANGE=HLG,CODECS="hvc1.2.4.L123.00"
video/hlg.m3u8
"""
    inv, engine, _ = _inventory_for(manifest)
    videos = [t for t in inv.tracks if t.kind == TrackKind.VIDEO]
    assert [t.dynamic_range for t in videos] == ["HLG", "SDR"]
    assert all(t.height >= 360 for t in videos)
    assert any(t.height == 240 for t in inv.source_tracks)

    hidden = next(t for t in inv.source_tracks if t.height == 240)
    resolved = resolve_selection(
        inv, engine, {}, StreamSelection(inventory_revision=inv.revision, video_track_id=hidden.id)
    )
    assert resolved.video is not None and resolved.video.height == 240

    live, prot, dur = text_facts(StreamProtocol.HLS, HLS_MEDIA)
    assert (live, prot, dur) == (False, "clear", 24.0)
    live_drm, prot_drm, _ = text_facts(
        StreamProtocol.HLS,
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key"\n#EXTINF:4,\nseg.ts\n',
    )
    assert live_drm is True and prot_drm == "unsupported"
    assert hls_segment_count(HLS_MEDIA) == 2
    assert hls_segment_count(HLS_MASTER) is None


def test_dash_segment_counts_and_inventory():
    mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
      mediaPresentationDuration="PT20S"><Period><AdaptationSet contentType="video">
      <Representation id="10" mimeType="video/mp4" codecs="avc1.4d401e"
      width="854" height="480" bandwidth="500000">
      <SegmentTemplate duration="4" timescale="1"/></Representation>
      </AdaptationSet></Period></MPD>"""
    assert mpd_segment_counts(mpd) == {("video", "10"): 5}
    inv, _, _ = _inventory_for(mpd, protocol="dash")
    assert next(t for t in inv.tracks if t.kind == TrackKind.VIDEO).segments == 5


def test_selection_rules_and_expected_spec():
    inv, engine, subs = _inventory_for(HLS_MASTER)
    video = next(t for t in inv.tracks if t.kind == TrackKind.VIDEO)
    audio = next(t for t in inv.tracks if t.kind == TrackKind.AUDIO)
    with pytest.raises(UnsupportedStream, match="select an audio track"):
        resolve_selection(
            inv,
            engine,
            subs,
            StreamSelection(inventory_revision=inv.revision, video_track_id=video.id),
        )
    resolved = resolve_selection(
        inv,
        engine,
        subs,
        StreamSelection(
            inventory_revision=inv.revision, video_track_id=video.id, audio_track_ids=[audio.id]
        ),
    )
    assert resolved.format_ids == [engine[video.id].format_id, engine[audio.id].format_id]

    muxed_v = StreamTrack(id="v", kind="video", height=720, muxed=True)
    extra_a = StreamTrack(id="a", kind="audio", language="en")
    with pytest.raises(UnsupportedStream, match="already contains its audio"):
        resolve_selection(
            StreamInventory(source_id="s", revision="r", protocol="hls", tracks=[muxed_v, extra_a]),
            {
                "v": EngineTrack(
                    track_id="v",
                    kind="video",
                    format_id="v",
                    url="v",
                    protocol="m3u8_native",
                    muxed=True,
                ),
                "a": EngineTrack(
                    track_id="a", kind="audio", format_id="a", url="a", protocol="m3u8_native"
                ),
            },
            {},
            StreamSelection(inventory_revision="r", video_track_id="v", audio_track_ids=["a"]),
        )

    plan = StreamPlan(
        task_id="g1",
        generation=1,
        source_id="src_1",
        revision="rev_1",
        protocol="hls",
        manifest_url="https://cdn.example/master.m3u8",
        manifest_text="#EXTM3U\n",
        page_url="https://page.example/v",
        title="T",
        duration_secs=60.0,
        container="mp4",
        filename="/tmp/out.mp4",
        output_dir="/tmp",
        temp_dir="/tmp/g1",
        overwrite=False,
        video_format_id="v1",
        audio_format_ids=[],
        subtitles=[],
        http_headers={},
        cookies=[],
        proxy=None,
        check_certificate=True,
        ffmpeg=None,
        retries=3,
        socket_timeout=30,
        expected={"video": {"height": 1080, "segments": 64}, "audios": [{"language": "en"}]},
    )
    v_spec, a_specs = _expected_spec(plan)
    assert v_spec and v_spec["segments"] == 64 and len(a_specs) == 1


def test_init_task_stream_and_track_sorting():
    req = StreamRequest(
        url="https://cdn.example/master.m3u8",
        stream=StreamSelection(
            source_id="src_1",
            inventory_revision="rev_1",
            video_track_id="v_1",
            audio_track_ids=["a_1", "a_2"],
            subtitle_track_ids=["s_1"],
        ),
    )
    info = init_task_stream(req)
    assert [t.kind for t in info["tracks"]] == [
        TrackKind.VIDEO,
        TrackKind.AUDIO,
        TrackKind.AUDIO,
        TrackKind.SUBTITLE,
    ]

    tracks = [
        StreamTrack(
            id="broken", kind="video", height=1080, bandwidth=5_000_000, availability="inaccessible"
        ),
        StreamTrack(id="ok", kind="video", height=720, bandwidth=2_000_000, availability="listed"),
    ]
    assert [t.id for t in sort_stream_tracks(tracks)] == ["ok", "broken"]

    direct = {
        "title": "Same Movie",
        "pageUrl": "https://page.test/watch",
        "durationSecs": 60.0,
        "formats": [
            {"url": "https://cdn.test/m.mp4", "kind": "progressive", "quality": {"height": 720}}
        ],
    }
    stream = {
        "title": "Same Movie",
        "pageUrl": "https://page.test/watch",
        "durationSecs": 60.0,
        "formats": [],
        "stream": StreamInventory(tracks=[StreamTrack(id="v", kind="video", height=1080)]),
    }
    assert order_alternative_items([direct, stream])[0] is stream


async def test_stream_service_discover_enrich_merge_and_errors(streams: StreamService, monkeypatch):
    monkeypatch.setattr(streams, "load_inventory", lambda *a, **k: _entry())
    page = await streams.discover_direct(ExtractOptions(), "https://cdn.example/master.m3u8")
    assert page["extractor"] == "stream" and len(page["items"]) == 1
    assert page["items"][0]["stream"].source_id == "src_1"

    monkeypatch.setattr(
        streams,
        "load_inventory",
        lambda *a, **k: _entry(protection="unsupported", support="protected media"),
    )
    prot_page = await streams.discover_direct(ExtractOptions(), "https://cdn.example/master.m3u8")
    assert prot_page["error"] == "protected media" and prot_page["items"] == []

    def fail(*_a, **_k):
        raise StreamFetchError("auth", "manifest request failed with HTTP 403")

    monkeypatch.setattr(streams, "load_inventory", fail)
    items, err = await streams.enrich_page(
        ExtractOptions(),
        {
            "webpage_url": "https://page.example/v",
            "formats": [{"url": "https://cdn.example/m.m3u8"}],
        },
        [],
    )
    assert items == [] and err == "manifest request failed with HTTP 403"

    inv = StreamInventory(
        source_id="s1",
        protocol="hls",
        source_tracks=[StreamTrack(id="v1", kind=TrackKind.VIDEO, height=720)],
    )
    flat = {
        "pageUrl": "https://p.test/v",
        "title": "T",
        "durationSecs": 60,
        "formats": [{"quality": {"height": 720}}],
    }
    stream_item = {"pageUrl": "https://p.test/v", "title": "T", "durationSecs": 60, "stream": inv}
    merged = merge_stream_items([flat], [stream_item])
    assert merged == [stream_item]


def test_resolve_task_plan_reuses_cached_inventory(streams: StreamService, settings, monkeypatch):
    streams.clear_cache()
    inv = StreamInventory(
        source_id="src_1",
        revision="rev_1",
        protocol="hls",
        tracks=[StreamTrack(id="v_1", kind="video", height=720, muxed=True)],
        protection="clear",
    )
    entry = InventoryEntry(
        source_id="src_1",
        input_url="https://cdn.example/master.m3u8",
        session_key=(),
        inventory=inv,
        engine={
            "v_1": EngineTrack(
                track_id="v_1",
                kind="video",
                format_id="v_1",
                url="https://cdn.example/720.m3u8",
                protocol="m3u8_native",
                muxed=True,
            )
        },
        subtitles={},
        http_headers={},
        cookies=[],
        proxy=None,
        check_certificate=True,
        opts=ExtractOptions(),
        manifest_url="https://cdn.example/master.m3u8",
        manifest_text="#EXTM3U\n",
    )
    streams._cache.insert(entry.source_id, entry)
    monkeypatch.setattr(
        streams,
        "load_inventory",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("re-probed")),
    )
    task = TaskRecord(
        "g1",
        StreamRequest(
            url="https://cdn.example/master.m3u8",
            stream=StreamSelection(
                source_id="src_1", inventory_revision="rev_1", video_track_id="v_1"
            ),
        ),
    )
    plan, action, used = streams.resolve_task_plan(task.gid, task.gen, task.req, settings)
    assert action is None and plan is not None and used is entry
    assert plan.video_format_id == "v_1"


def test_resolve_selection_auto_switches_vp9_to_mkv():
    inv = StreamInventory(
        source_id="src_vp9",
        revision="rev_1",
        protocol="dash",
        tracks=[
            StreamTrack(id="v_vp9", kind="video", codecs="vp09.00.21.08", height=360),
            StreamTrack(id="a_opus", kind="audio", codecs="opus"),
        ],
        protection="clear",
    )
    engine = {
        "v_vp9": EngineTrack(
            track_id="v_vp9",
            kind="video",
            format_id="v_vp9",
            url="https://cdn.example/v.webm",
            protocol="http_dash_segments",
            codecs="vp09.00.21.08",
        ),
        "a_opus": EngineTrack(
            track_id="a_opus",
            kind="audio",
            format_id="a_opus",
            url="https://cdn.example/a.webm",
            protocol="http_dash_segments",
            codecs="opus",
        ),
    }
    resolved = resolve_selection(
        inv,
        engine,
        {},
        StreamSelection(
            source_id="src_vp9",
            inventory_revision="rev_1",
            video_track_id="v_vp9",
            audio_track_ids=["a_opus"],
        ),
        media_format="mp4",
    )
    assert resolved.container == "mkv"


def test_check_url_policy_distinguishes_dns_failure(monkeypatch):
    import socket

    from downloadanything.streaming.manifest import StreamFetchError, check_url_policy

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: (_ for _ in ()).throw(socket.gaierror(8, "not found")),
    )
    with pytest.raises(StreamFetchError, match="could not resolve manifest host"):
        check_url_policy("https://dead.invalid/master.m3u8")


def test_media_bytes_and_total_uses_aria2_next_media_fields():
    from downloadanything.aria2.daemon import Progress
    from downloadanything.streaming.runner import _media_bytes_and_total

    # totalLength=0 with media.progress + downloadedLength -> derives total bytes
    p = Progress.from_status(
        {
            "gid": "g1",
            "status": "active",
            "completedLength": "0",
            "totalLength": "0",
            "media": {
                "downloadedLength": "25000000",
                "progress": "0.25",
                "duration": "600000",
                "completedDuration": "0",
            },
        }
    )
    assert _media_bytes_and_total(p, 0, 0) == (25_000_000, 100_000_000)

    # Falls back to completedDuration / duration when progress is absent
    p2 = Progress.from_status(
        {
            "gid": "g2",
            "status": "active",
            "completedLength": "10000000",
            "totalLength": "0",
            "media": {"duration": "100000", "completedDuration": "20000"},
        }
    )
    assert _media_bytes_and_total(p2, 0, 0) == (10_000_000, 50_000_000)

    # Seeds total from expected_bw * media.duration before download starts
    p3 = Progress.from_status(
        {
            "gid": "g3",
            "status": "paused",
            "completedLength": "0",
            "totalLength": "0",
            "media": {"duration": "80000"},
        }
    )
    assert _media_bytes_and_total(p3, 1_000_000, 0) == (0, 10_000_000)

    # Exact totalLength from aria2-next wins when provided
    p4 = Progress.from_status(
        {
            "gid": "g4",
            "status": "active",
            "completedLength": "1234",
            "totalLength": "5678",
            "media": {"downloadedLength": "1234", "progress": "0.5"},
        }
    )
    assert _media_bytes_and_total(p4, 1_000_000, 9999) == (1234, 5678)


async def test_measure_hls_size_ignores_master_playlists(streams: StreamService):
    entry = InventoryEntry(
        source_id="src_m",
        input_url="https://cdn.example/master.m3u8",
        session_key=(),
        inventory=StreamInventory(
            source_id="src_m", revision="r1", protocol="hls", protection="clear"
        ),
        engine={},
        subtitles={},
        http_headers={},
        cookies=[],
        proxy=None,
        check_certificate=True,
        opts=ExtractOptions(),
        manifest_url="https://cdn.example/master.m3u8",
        manifest_text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\n720.m3u8\n",
    )
    assert await streams._measure_hls_size(entry) is None
