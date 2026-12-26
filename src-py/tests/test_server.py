from types import SimpleNamespace

import msgspec
import pytest
from litestar.exceptions import WebSocketDisconnect

from downloadanything.config import AppConfig
from downloadanything.extract.service import refilter_probe
from downloadanything.schema.wire import ProbeFilterOptions
from downloadanything.server.app import create_app
from downloadanything.server.http import health
from downloadanything.server.runtime import thumb_token
from downloadanything.server.ws import _METHODS, _allowed_origin, accept_socket, handle_ws_message


class FakeSocket:
    def __init__(
        self,
        runtime,
        client: str = "ui",
        *,
        token: str = "",
        origin: str = "",
    ) -> None:
        self.app = SimpleNamespace(state=SimpleNamespace(runtime=runtime))
        self.scope = {"app": self.app}
        self.query_params = {"client": client, "token": token}
        self.headers = {"origin": origin} if origin else {}
        self.accepted = False
        self.closed: tuple[int, str] | None = None

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


def test_thumb_token_is_derived_and_not_the_api_token():
    token = thumb_token("api-token")
    assert token != "api-token"
    assert token == thumb_token("api-token")
    assert token != thumb_token("other-token")


def test_ws_origin_policy():
    assert _allowed_origin("")
    assert _allowed_origin("chrome-extension://abc")
    assert _allowed_origin("tauri://localhost")
    assert _allowed_origin("http://127.0.0.1:16801")
    assert not _allowed_origin("https://evil.example")
    assert not _allowed_origin("http://192.168.1.10")


def test_app_exposes_only_health_thumb_and_ws_routes(config: AppConfig):
    app = create_app(config, configure_logging=False)
    paths = {route.path for route in app.routes}
    assert "/health" in paths
    assert "/thumb" in paths
    assert "/ws" in paths
    assert "/" not in paths


async def test_health_response_identifies_the_process(runtime):
    runtime.port = 16801
    response = await health.fn(runtime)
    payload = msgspec.json.decode(response.content)
    assert payload["app"] == "downloadanything"
    assert payload["instance"] == runtime.instance
    assert payload["port"] == 16801
    assert payload["pid"] > 0


async def test_ws_dispatch_returns_settings(runtime):
    socket = FakeSocket(runtime)
    reply = await handle_ws_message(socket, {"id": 1, "method": "get_app_settings", "params": {}})
    assert reply["id"] == 1
    assert reply["result"].api_token == "test-token"


async def test_ws_unknown_method_is_an_error(runtime):
    socket = FakeSocket(runtime)
    reply = await handle_ws_message(socket, {"id": 2, "method": "nope", "params": {}})
    assert reply["error"]["code"] == "not_found"
    assert "unknown method" in reply["error"]["message"]


async def test_extension_socket_cannot_call_admin_methods(runtime):
    socket = FakeSocket(runtime, client="extension")
    reply = await handle_ws_message(socket, {"id": 3, "method": "get_app_settings", "params": {}})
    assert reply["error"]["code"] == "bad_request"
    assert "requires the UI client" in reply["error"]["message"]


async def test_bad_frames_are_rejected_without_raising(runtime):
    socket = FakeSocket(runtime)
    bad = await handle_ws_message(socket, [])
    assert bad["error"]["code"] == "bad_request"
    assert bad["error"]["message"] == "bad frame"
    bad_method = await handle_ws_message(socket, {"id": 1, "method": 3})
    assert "non-empty string" in bad_method["error"]["message"]


async def test_accept_socket_emits_close_codes_4401_and_4403(runtime):
    bad_tok = FakeSocket(runtime, token="stale-token")
    with pytest.raises(WebSocketDisconnect) as exc_tok:
        await accept_socket(bad_tok)
    assert bad_tok.accepted is True
    assert exc_tok.value.code == 4401

    bad_origin = FakeSocket(runtime, token="test-token", origin="https://evil.example")
    with pytest.raises(WebSocketDisconnect) as exc_orig:
        await accept_socket(bad_origin)
    assert bad_origin.accepted is True
    assert exc_orig.value.code == 4403


def test_ws_method_surface_includes_core_methods():
    assert "add_download" in _METHODS
    assert "extract_media" in _METHODS
    assert "refilter_probe" in _METHODS


def test_refilter_probe_reorders_codecs_and_reveals_filtered_rows():
    av1 = {
        "url": "https://cdn.example/video-av1.mp4",
        "kind": "progressive",
        "container": "mp4",
        "codecs": "av01.0.08M.08, mp4a.40.2",
        "quality": {"height": 1080, "width": 1920, "bandwidth": 4_000_000, "label": "1080p"},
    }
    h264 = {
        "url": "https://cdn.example/video-h264.mp4",
        "kind": "progressive",
        "container": "mp4",
        "codecs": "avc1.640028, mp4a.40.2",
        "quality": {"height": 1080, "width": 1920, "bandwidth": 5_000_000, "label": "1080p"},
    }
    low = {
        "url": "https://cdn.example/video-240.mp4",
        "kind": "progressive",
        "container": "mp4",
        "codecs": "avc1.4d401e, mp4a.40.2",
        "quality": {"height": 240, "width": 426, "bandwidth": 500_000, "label": "240p"},
    }
    item = {
        "id": "v",
        "pageUrl": "https://example.test/v",
        "formats": [av1],
        "sourceFormats": [av1, h264, low],
    }

    efficiency = refilter_probe(
        [item],
        "custom",
        ProbeFilterOptions(codec_priority="efficiency", min_height=360),
    )
    assert [row["url"] for row in efficiency[0]["formats"]] == [av1["url"]]

    compatibility = refilter_probe(
        [item],
        "custom",
        ProbeFilterOptions(codec_priority="compatibility", min_height=0),
    )
    rows = compatibility[0]["formats"]
    assert rows[0]["url"] == h264["url"]
    assert low["url"] in [row["url"] for row in rows]

    no_dedupe = refilter_probe(
        [item],
        "custom",
        ProbeFilterOptions(codec_priority="compatibility", min_height=0, dedupe_renditions=False),
    )
    urls = [row["url"] for row in no_dedupe[0]["formats"]]
    assert urls[:2] == [h264["url"], av1["url"]]
    assert low["url"] in urls


def test_refilter_probe_bitrate_priority_ignores_codec_order():
    av1 = {
        "url": "https://cdn.example/video-av1.mp4",
        "kind": "progressive",
        "container": "mp4",
        "codecs": "av01.0.08M.08, mp4a.40.2",
        "quality": {"height": 1080, "width": 1920, "bandwidth": 5_000_000, "label": "1080p"},
    }
    h264 = {
        "url": "https://cdn.example/video-h264.mp4",
        "kind": "progressive",
        "container": "mp4",
        "codecs": "avc1.640028, mp4a.40.2",
        "quality": {"height": 1080, "width": 1920, "bandwidth": 4_000_000, "label": "1080p"},
    }
    item = {
        "id": "v",
        "pageUrl": "https://example.test/v",
        "formats": [h264],
        "sourceFormats": [av1, h264],
    }
    result = refilter_probe(
        [item],
        "custom",
        ProbeFilterOptions(
            codec_priority="compatibility", rendition_priority="bitrate", min_height=0
        ),
    )
    assert [row["url"] for row in result[0]["formats"]] == [av1["url"]]


def test_refilter_probe_controls_unknown_resolution_and_stream_tracks():
    unknown = {
        "id": "u",
        "pageUrl": "https://example.test/u",
        "formats": [],
        "sourceFormats": [
            {
                "url": "https://cdn.example/unknown.mp4",
                "kind": "progressive",
                "container": "mp4",
                "quality": {"label": "video"},
            }
        ],
    }
    hidden = refilter_probe(
        [unknown],
        "custom",
        ProbeFilterOptions(include_unknown_resolution=False),
    )
    assert hidden == []

    stream_item = {
        "id": "s",
        "pageUrl": "https://example.test/s",
        "formats": [],
        "stream": {
            "sourceId": "src",
            "revision": "rev",
            "protocol": "hls",
            "durationSecs": 60,
            "tracks": [],
            "sourceTracks": [
                {
                    "id": "av1",
                    "kind": "video",
                    "height": 1080,
                    "width": 1920,
                    "bandwidth": 4_000_000,
                    "codecs": "av01.0.08M.08",
                },
                {
                    "id": "h264",
                    "kind": "video",
                    "height": 1080,
                    "width": 1920,
                    "bandwidth": 5_000_000,
                    "codecs": "avc1.640028",
                },
                {
                    "id": "low",
                    "kind": "video",
                    "height": 240,
                    "width": 426,
                    "bandwidth": 500_000,
                    "codecs": "avc1.4d401e",
                },
                {"id": "audio", "kind": "audio", "bandwidth": 128_000, "codecs": "mp4a.40.2"},
            ],
            "warnings": [],
            "protection": "clear",
        },
    }
    result = refilter_probe(
        [stream_item],
        "custom",
        ProbeFilterOptions(codec_priority="compatibility", min_height=0, dedupe_renditions=False),
    )
    tracks = result[0]["stream"]["tracks"]
    assert [track["id"] for track in tracks if track["kind"] == "video"] == ["h264", "av1", "low"]
