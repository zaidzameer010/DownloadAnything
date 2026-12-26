import pytest

from downloadanything.extract import meta as meta_mod
from downloadanything.extract.meta import (
    MediaProber,
    _ffprobe_facts,
    filename_title,
    looks_like_filename,
)
from downloadanything.media.classify import (
    expires_at_from_url,
    is_stream_format,
    media_kind_of,
    media_role,
    stream_protocol_of,
)
from downloadanything.media.rank import (
    canonical_stream_key,
    finalize_links,
    format_link,
    join_codecs,
    media_item,
    order_candidates,
    order_stream_candidates,
    pick_page_title,
    playlist_info,
)
from downloadanything.schema.wire import ExtractOptions


def test_expiry_parsing():
    start = 1_800_000_000
    assert expires_at_from_url(
        f"https://cdn.test/hls/master.m3u8?s={start}&e=28800", now=start
    ) == (start + 28800)
    now_aws = 1704164645
    assert (
        expires_at_from_url(
            "https://s3.test/v.mp4?X-Amz-Date=20240102T030405Z&X-Amz-Expires=3600", now=now_aws
        )
        == now_aws + 3600
    )
    assert expires_at_from_url(f"https://cdn.test/v.mp4?Expires={start + 600}", now=start) == (
        start + 600
    )
    assert expires_at_from_url(f"https://cdn.test/v.mp4?e=60&s={start - 3600}", now=start) is None
    assert (
        expires_at_from_url(f"https://cdn.test/v.mp4?Expires={start + 40 * 86400}", now=start)
        is None
    )
    assert expires_at_from_url("https://cdn.test/v.mp4", now=start) is None


def test_media_kind_role_and_protocol():
    assert media_kind_of("https://x/a.m3u8") == "stream"
    assert media_kind_of("https://x/a.mpd") == "stream"
    assert stream_protocol_of("https://x/a.m3u8") == "hls"
    assert stream_protocol_of("https://x/a.mpd") == "dash"
    assert media_kind_of("https://x/a.mp3") == "audio"
    assert media_kind_of("https://x/a.mp4") == "progressive"
    assert is_stream_format({"url": "https://x/a.m3u8"})
    assert not is_stream_format({"url": "https://x/a.mp4"})
    assert media_role("https://cdn/media/hls/?s=1&e=2") == "variant"
    assert media_role("https://cdn/player.php?file=master.mpd") == "master"
    assert media_role("https://cdn/v/x.ogg") == "audio"
    assert media_role("https://cdn/v/x.avi") == "progressive"
    assert media_role("https://cdn/v/x.pls") == "variant"
    master = (
        "https://video.example/key,master/media=hls4/"
        "multi=256x144:144p:,1920x1080:1080p:/v/_TPL_.av1.mp4.m3u8"
    )
    assert media_role(master) == "master"
    assert media_role("https://static.example/js/v0a086bebe2.hls-1.6.15.js") is None


def test_format_link_uses_camel_case_wire_keys():
    fmt = {
        "url": "https://cdn/x.mp4",
        "format_id": "137",
        "vcodec": "avc1.640028",
        "acodec": "none",
        "height": 1080,
        "fps": 60,
        "dynamic_range": "HDR10",
        "audio_channels": 2,
        "asr": 48000,
        "tbr": 4500,
        "ext": "mp4",
        "filesize": 1000,
    }
    link = format_link(fmt, "https://page.example")
    assert link is not None
    assert link["kind"] == "progressive"
    assert link["quality"]["height"] == 1080
    assert link["quality"]["bandwidth"] == 4_500_000
    assert link["quality"]["fps"] == 60
    assert link["quality"]["hdr"] == "HDR10"
    assert link["quality"]["channels"] == 2
    assert link["quality"]["sampleRate"] == 48000
    assert link["container"] == "mp4"
    assert link["reprId"] == "137"
    assert link["probedSize"] == 1000
    assert link["headers"]["referer"] == "https://page.example"
    assert format_link({"url": "https://x/a.m3u8", "vcodec": "avc1"}, None) is None
    assert format_link({"url": "https://x/sb0.jpg", "format_id": "sb0"}, None) is None


def test_media_item_ranking_floor_dedupe_and_cap():
    info = {
        "id": "v1",
        "webpage_url": "https://page.example/v",
        "title": "Clip",
        "duration": 60,
        "formats": [
            {
                "url": "https://cdn/a1",
                "format_id": "a1",
                "vcodec": "none",
                "acodec": "opus",
                "abr": 130,
                "ext": "webm",
            },
            {
                "url": "https://cdn/1080avc.mp4",
                "format_id": "vavc",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "height": 1080,
                "tbr": 5000,
                "ext": "mp4",
            },
            {
                "url": "https://cdn/1080av1.mp4",
                "format_id": "vav1",
                "vcodec": "av01.0.08",
                "acodec": "none",
                "height": 1080,
                "tbr": 4000,
                "ext": "mp4",
            },
            {
                "url": "https://cdn/240.mp4",
                "format_id": "v240",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": 240,
                "ext": "mp4",
            },
            {
                "url": "https://cdn/720.mp4",
                "format_id": "v720",
                "vcodec": "avc1",
                "acodec": "none",
                "height": 720,
                "ext": "mp4",
            },
        ],
    }
    item = media_item(info, None)
    assert item is not None
    assert [f["reprId"] for f in item["formats"]] == ["vav1", "v720", "a1"]
    assert any((f.get("quality") or {}).get("height") == 240 for f in item["sourceFormats"])

    short = dict(info, duration=10)
    assert media_item(short, None) is None


def test_finalize_links_codec_bitrate_portrait_sample_and_size():
    rows = [
        {
            "url": "https://cdn/v/1080-av1.mp4",
            "kind": "progressive",
            "container": "mp4",
            "codecs": "av01.0.08M.08",
            "quality": {"height": 1080, "bandwidth": 5_000_000},
        },
        {
            "url": "https://cdn/v/1080-h264.mp4",
            "kind": "progressive",
            "container": "mp4",
            "codecs": "avc1.640028",
            "quality": {"height": 1080, "bandwidth": 4_000_000},
        },
    ]
    assert [r["url"] for r in finalize_links(rows, 60, codec_priority="compatibility")] == [
        "https://cdn/v/1080-h264.mp4"
    ]
    assert [
        r["url"]
        for r in finalize_links(
            rows, 60, codec_priority="compatibility", rendition_priority="bitrate"
        )
    ] == ["https://cdn/v/1080-av1.mp4"]

    portrait_low = [
        {
            "url": "https://cdn/v/p.mp4",
            "kind": "progressive",
            "container": "mp4",
            "quality": {"width": 240, "height": 426},
        }
    ]
    assert finalize_links(portrait_low, 60) == []

    sample_and_real = [
        {
            "url": "https://cdn/v/sample.mp4",
            "kind": "progressive",
            "container": "mp4",
            "quality": {"height": 1080},
        },
        {
            "url": "https://cdn/v/movie.mp4",
            "kind": "progressive",
            "container": "mp4",
            "quality": {"height": 720},
            "probedSize": 20_000_000,
        },
        {
            "url": "https://cdn/v/noise.mp4",
            "kind": "progressive",
            "container": "mp4",
            "probedSize": 563_000,
        },
    ]
    assert [r["url"] for r in finalize_links(sample_and_real, 17 * 60 + 44)] == [
        "https://cdn/v/movie.mp4"
    ]

    many = [
        {
            "url": f"https://cdn/v/{h}.mp4",
            "kind": "progressive",
            "container": "mp4",
            "codecs": "avc1.640028",
            "quality": {"height": h},
        }
        for h in range(400, 700, 15)
    ]
    many.append({"url": "https://cdn/v/a.mp3", "kind": "audio", "container": "mp3"})
    capped = finalize_links(many, 60)
    assert len(capped) == 16 and capped[-1]["kind"] == "audio"


def test_order_candidates_and_stream_key():
    assert canonical_stream_key("https://cdn/v/master.m3u8?hdnea=st=1~exp=2") == (
        canonical_stream_key("https://cdn/v/master.m3u8")
    )
    assert canonical_stream_key("https://cdn/v/master.m3u8?multi=360") != canonical_stream_key(
        "https://cdn/v/master.m3u8?multi=1080"
    )
    links = [
        {"url": "https://cdn/v/index-v1-a1.m3u8"},
        {"url": "https://cdn/v/master.m3u8?hdnea=x"},
        {"url": "https://cdn/v/x_720.mp4", "quality": {"height": 720}},
        {"url": "https://cdn/v/x_720.mp4?sig=a"},
    ]
    out = order_candidates(links)
    assert out[0]["url"] == "https://cdn/v/master.m3u8?hdnea=x"
    assert out[1]["url"] == "https://cdn/v/x_720.mp4?sig=a"
    assert out[1]["quality"]["height"] == 720

    s_links = [
        {"url": "https://cdn/a/master.m3u8", "quality": {"height": 720}},
        {"url": "https://cdn/b/index-v1-a1.m3u8", "quality": {"height": 1080}},
    ]
    assert [x["url"] for x in order_stream_candidates(s_links)] == [
        "https://cdn/b/index-v1-a1.m3u8",
        "https://cdn/a/master.m3u8",
    ]


def test_playlist_title_and_codecs_helpers():
    pl = playlist_info(
        {"id": "pl", "title": "List", "webpage_url": "https://page/pl", "playlist_count": 2},
        [
            {"id": "a", "url": "https://page/a", "title": "A", "playlist_index": 1},
            {"id": "b", "url": "https://page/b", "title": "B", "playlist_index": 2},
        ],
    )
    assert pl["count"] == 2 and [e["index"] for e in pl["entries"]] == [1, 2]
    assert (
        pick_page_title(
            {"title": "Site Name", "title_source": "document_title"},
            ExtractOptions(title="Real Video Title"),
            "https://site.example/watch",
        )
        == "Real Video Title"
    )
    assert join_codecs("avc1.4d401f", "mp4a.40.2") == "avc1.4d401f, mp4a.40.2"
    assert join_codecs("none", None) is None


def test_meta_filename_ffprobe_and_enrich(prober: MediaProber, monkeypatch):
    url = "https://cdn.test/Movie.Name.2024.1080p.WEB-DL.x264.mp4"
    assert filename_title(url) == "Movie Name 2024"
    assert looks_like_filename("Movie.Name.2024.1080p", url)
    assert not looks_like_filename("Real Title", url)

    facts = _ffprobe_facts(
        {
            "format": {
                "duration": "10.000000",
                "size": "969201",
                "bit_rate": "775360",
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                "tags": {"title": "Big Buck Bunny", "artist": "Blender"},
            },
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1280,
                    "height": 720,
                    "avg_frame_rate": "60000/1001",
                    "color_transfer": "smpte2084",
                    "disposition": {"attached_pic": 0},
                },
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "channels": 2,
                    "sample_rate": "48000",
                },
            ],
        }
    )
    assert facts["durationSecs"] == 10.0
    assert facts["fps"] == pytest.approx(59.94, abs=0.01)
    assert facts["hdr"] == "PQ"
    assert facts["sampleRate"] == 48000

    monkeypatch.setattr(
        prober,
        "ffprobe_url",
        lambda *a, **k: {
            "durationSecs": 10.0,
            "width": 1920,
            "height": 1080,
            "codecs": "h264, aac",
            "size": 1000,
            "bandwidth": 800000,
            "title": "Real Title",
            "hasVideo": True,
        },
    )
    item = {
        "title": "Movie.Name.2024",
        "formats": [
            {"url": "https://cdn.test/Movie.Name.2024.mp4", "kind": "progressive", "quality": {}}
        ],
    }
    prober.enrich_item(ExtractOptions(), item)
    assert item["durationSecs"] == 10.0
    assert item["title"] == "Real Title"
    assert item["formats"][0]["probedSize"] == 1000
    assert meta_mod is not None


def test_direct_media_bypasses_junk_filter_and_handles_missing_formats():
    from downloadanything.media.rank import media_item

    direct_trailer = {
        "id": "trailer_480p",
        "url": "https://cdn.test/peach/trailer/trailer_480p.mov",
        "webpage_url": "https://cdn.test/peach/trailer/trailer_480p.mov",
        "ext": "mov",
        "formats": [
            {
                "format_id": "quicktime",
                "url": "https://cdn.test/peach/trailer/trailer_480p.mov",
                "ext": "mov",
                "protocol": "https",
            }
        ],
    }
    assert media_item(direct_trailer, None, drop_junk=True) is None
    kept = media_item(direct_trailer, None, drop_junk=False)
    assert kept is not None and kept["formats"][0]["url"].endswith("trailer_480p.mov")

    direct_mkv_no_formats = {
        "id": "sample_640x360",
        "url": "https://cdn.test/samples/sample_640x360.mkv",
        "webpage_url": "https://cdn.test/samples/sample_640x360.mkv",
        "ext": "mkv",
        "protocol": "https",
    }
    kept_mkv = media_item(direct_mkv_no_formats, None, drop_junk=False)
    assert kept_mkv is not None and kept_mkv["formats"][0]["url"].endswith("sample_640x360.mkv")

    vtt_file = {
        "id": "chapters",
        "url": "https://cdn.test/sintel-chapters.vtt",
        "ext": "vtt",
        "protocol": "https",
    }
    assert media_item(vtt_file, None, drop_junk=False) is None
