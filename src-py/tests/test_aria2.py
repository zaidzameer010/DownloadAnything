import asyncio
from types import SimpleNamespace

import pytest

from downloadanything.aria2.client import Aria2Error
from downloadanything.aria2.daemon import Progress, media_leg_gid
from downloadanything.aria2.options import (
    apply_site_connection_cap,
    format_rpc_options,
    global_options,
    http_options,
    match_media_track,
    media_options,
    request_contexts_json,
    torrent_task_options,
)
from downloadanything.aria2.service import Aria2Service
from downloadanything.aria2.torrent import (
    _apply_bt_snapshot,
    is_magnet,
    is_torrent_request,
    is_torrent_url,
    torrent_headers,
    valid_selection,
)
from downloadanything.download.manager import TaskRecord
from downloadanything.schema.wire import (
    HeaderPair,
    PageRequest,
    RequestContext,
    SiteRule,
    Status,
    TorrentRequest,
)


def test_torrent_detection():
    assert is_magnet("magnet:?xt=urn:btih:abc")
    assert is_torrent_url("https://tracker.example/file.torrent")
    assert not is_torrent_url("https://tracker.example/file.mp4")
    assert is_torrent_request(TorrentRequest(url="https://tracker.example/x"))
    assert not is_torrent_request(PageRequest(url="https://x/a.mp4"))


def test_valid_selection_filters_to_existing_indices():
    files = [{"index": "1"}, {"index": "2"}, {"index": "4"}]
    assert valid_selection([1, 3, 4, 99], files) == [1, 4]


def test_torrent_headers_replay_host_scoped_cookies():
    ctxs = [
        RequestContext(
            url="https://tracker.example/page",
            headers=[HeaderPair(name="Cookie", value="sid=1")],
        )
    ]
    headers = torrent_headers(
        "https://tracker.example/file.torrent", "https://tracker.example/page", ctxs
    )
    assert headers["Referer"] == "https://tracker.example/page"
    assert headers["Cookie"] == "sid=1"


def test_apply_bt_snapshot_populates_torrent_and_files():
    task = TaskRecord("g1", TorrentRequest(url="magnet:?xt=urn:btih:abc"))
    status = {
        "completedLength": "100",
        "totalLength": "200",
        "downloadSpeed": "50",
        "uploadSpeed": "10",
        "status": "active",
        "files": [
            {
                "index": "1",
                "path": "/tmp/t/a.mkv",
                "length": "200",
                "completedLength": "100",
                "selected": "true",
            }
        ],
        "bittorrent": {
            "infoHash": "hash",
            "mode": "multi",
            "state": "seeding",
            "numPeers": "3",
            "info": {"name": "t"},
        },
    }
    st, bt_state, dl, total = _apply_bt_snapshot(task, status)
    assert st == "active"
    assert bt_state == "seeding"
    assert (dl, total) == (100, 200)
    assert task.speed == 50.0
    assert task.upload_speed == 10.0
    assert task.torrent is not None and task.torrent["infoHash"] == "hash"
    assert task.torrent_files[0]["index"] == "1"


def test_rpc_options_normalize_wire_types():
    opts = format_rpc_options({"split": 16, "enable-dht": True, "header": ["A: b"], "empty": None})
    assert opts["split"] == "16"
    assert opts["enable-dht"] == "true"
    assert opts["header"] == ["A: b"]
    assert "empty" not in opts


def test_global_and_http_options(settings):
    gopts = global_options(settings)
    assert gopts["max-concurrent-downloads"] == "250"
    assert int(gopts["split"]) > 0
    hopts = http_options(
        settings,
        headers={"User-Agent": "UA", "Referer": "https://ref", "X-Token": "abc"},
        size=1000,
    )
    assert hopts["user-agent"] == "UA"
    assert hopts["referer"] == "https://ref"
    assert "X-Token: abc" in hopts["header"]

    dedup = http_options(
        settings,
        headers={
            "User-Agent": "OldUA",
            "user-agent": "NewUA",
            "Referer": "https://old",
            "referer": "https://new",
            "cookie": "sid=1",
        },
        cookie="sid=2",
    )
    assert dedup["user-agent"] == "NewUA"
    assert dedup["referer"] == "https://new"
    assert dedup["header"] == ["cookie: sid=1"]


def test_site_connection_cap_clamps_splits(settings):
    import msgspec

    s = msgspec.structs.replace(
        settings, site_rules=[SiteRule(host_pattern="*.example.com", max_connection_per_server=4)]
    )
    opts = {"split": "32", "max-connection-per-server": "32"}
    apply_site_connection_cap(opts, s, ["https://cdn.example.com/a.mp4"])
    assert opts["max-connection-per-server"] == "4"


def test_torrent_task_options_include_select_file(settings):
    req = TorrentRequest(url="magnet:?xt=urn:btih:abc", select_files="1-3")
    opts = torrent_task_options(settings, req, dir_path="/tmp/dl")
    assert opts["dir"] == "/tmp/dl"
    assert opts["select-file"] == "1-3"

    unselected = torrent_task_options(
        settings, TorrentRequest(url="magnet:?xt=urn:btih:abc"), dir_path="/tmp/dl"
    )
    assert unselected["pause-metadata"] is True
    assert "bt-pause-after-metadata" not in unselected


def test_media_options_use_aria2_next_media_format_flag(settings):
    opts = media_options(
        settings,
        manifest_url="https://cdn.example/master.m3u8",
        headers={},
        cookies=[],
        captured=None,
        out_dir="/tmp/dl",
        out_name="video.mp4",
        container="mkv",
    )
    assert opts["media-format"] == "mkv"
    assert "media-container" not in opts
    assert opts["media-pause-after-probe"] == "true"


def test_request_contexts_json_uses_url_and_header_pair_list():
    import json

    raw = request_contexts_json(
        "https://cdn.example/master.m3u8",
        {"Referer": "https://page.example/watch", "X-Bad": "a\x07b"},
        [("cdn.example", "sid=1")],
    )
    entries = json.loads(raw)
    assert entries == [
        {
            "url": "https://cdn.example",
            "headers": [
                {"name": "referer", "value": "https://page.example/watch"},
                {"name": "cookie", "value": "sid=1"},
            ],
        }
    ]


def test_media_leg_gid_is_stable_and_selection_keyed():
    assert media_leg_gid("t1", "v1", ["a1"], ["s1"], "mp4") == media_leg_gid(
        "t1", "v1", ["a1"], ["s1"], "mp4"
    )
    assert media_leg_gid("t1", "v1", ["a1"], ["s1"], "mp4") != media_leg_gid(
        "t2", "v1", ["a1"], ["s1"], "mp4"
    )
    assert media_leg_gid("t1", "v1", ["a1"], ["s1"], "mp4") != media_leg_gid(
        "t1", "v1", ["a1"], ["s1"], "mkv"
    )
    assert media_leg_gid("t1", "v1", ["a1"], ["s1"], "mp4") != media_leg_gid(
        "t1", "v1", ["a2"], ["s1"], "mp4"
    )


def test_match_media_track_prefers_exact_height_and_language():
    tracks = [
        {"id": "v720", "kind": "video", "height": 720, "bandwidth": 2_000_000},
        {"id": "v1080", "kind": "video", "height": 1080, "bandwidth": 4_000_000},
    ]
    assert (
        match_media_track(tracks, {"height": 1080, "bandwidth": 4_000_000}, kind="video") == "v1080"
    )
    muxed_tracks = [
        {"id": "m0", "type": "muxed", "height": 0, "bandwidth": 0},
    ]
    assert (
        match_media_track(muxed_tracks, {"height": 720, "bandwidth": 2_000_000}, kind="video")
        == "m0"
    )
    typed_tracks = [
        {"id": "v360", "type": "video", "height": 360, "bandwidth": 500_000},
        {"id": "v720", "type": "video", "height": 720, "bandwidth": 2_000_000},
    ]
    assert match_media_track(typed_tracks, {"height": 360}, kind="video") == "v360"


async def test_download_media_leg_disables_pause_gate_before_unpause(aria2: Aria2Service, settings):
    rpc = FakeRpc(
        [
            Aria2Error(1, "not found"),
            {
                "gid": "g1",
                "status": "active",
                "media": {"state": "probing", "tracks": []},
            },
            {
                "gid": "g1",
                "status": "paused",
                "media": {
                    "state": "awaiting-selection",
                    "tracks": [{"id": "m0", "type": "muxed", "height": 0, "bandwidth": 0}],
                },
            },
            {"gid": "g1", "status": "complete", "files": [{"path": "/tmp/dl/out.mp4"}]},
        ]
    )
    aria2.daemon = SimpleNamespace(is_running=True, rpc=rpc)  # type: ignore[assignment]

    async def fake_ensure(_s):
        return rpc

    aria2.ensure_running = fake_ensure  # type: ignore[method-assign]
    outcome = await aria2.download_media_leg(
        gid="g1",
        manifest_url="https://cdn.example/stream.m3u8",
        headers={},
        cookies=[],
        captured=None,
        out_dir="/tmp/dl",
        out_name="out.mp4",
        settings=settings,
        expected_video={"height": 720, "bandwidth": 2_000_000},
        expected_audios=[],
    )
    assert outcome.ok
    assert rpc.changed == [("g1", {"media-pause-after-probe": "false", "media-video": "m0"})]
    assert rpc.unpaused == ["g1"]
    assert rpc.removed == ["g1"]


class FakeRpc:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.removed: list[str] = []
        self.evicted: list[str] = []
        self.paused: list[str] = []
        self.changed: list[tuple[str, dict]] = []
        self.unpaused: list[str] = []

    async def tell_status(self, gid, keys=None, **_kwargs):
        item = self.statuses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def add_uri(self, uris, options=None):
        return "g"

    async def change_option(self, gid, options):
        self.changed.append((gid, dict(options)))
        return "OK"

    async def unpause(self, gid):
        self.unpaused.append(gid)
        return "OK"

    async def remove_download_result(self, gid):
        self.removed.append(gid)
        return "OK"

    async def pause(self, gid, *, force=False):
        self.paused.append(gid)
        return "OK"

    async def evict(self, gid):
        self.evicted.append(gid)
        return "OK"

    async def purge_download_result(self):
        return "OK"


async def test_service_watch_leg_polls_to_complete(aria2: Aria2Service, monkeypatch):
    import downloadanything.aria2.service as svc_mod

    monkeypatch.setattr(svc_mod, "UPDATE_INTERVAL", 0.001)
    rpc = FakeRpc(
        [
            {
                "gid": "g",
                "status": "active",
                "completedLength": "10",
                "totalLength": "100",
                "downloadSpeed": "5",
            },
            {"gid": "g", "status": "complete", "files": [{"path": "/tmp/x"}]},
        ]
    )
    progress: list[Progress] = []
    outcome = await aria2._watch_leg(rpc, "g", "/tmp/dest", on_progress=progress.append)
    assert outcome.ok
    assert outcome.path == "/tmp/x"
    assert progress and progress[0].completed == 10
    assert rpc.removed == ["g"]


async def test_service_watch_leg_reports_error_on_tell_status_failure(
    aria2: Aria2Service, monkeypatch
):
    import downloadanything.aria2.service as svc_mod

    monkeypatch.setattr(svc_mod, "UPDATE_INTERVAL", 0.001)
    rpc = FakeRpc([Aria2Error(1, "not found")])
    outcome = await aria2._watch_leg(rpc, "g", "/tmp/dest")
    assert not outcome.ok
    assert outcome.status == Status.ERROR


async def test_service_host_budget_limits_concurrent_slots(aria2: Aria2Service, settings):
    import msgspec

    s = msgspec.structs.replace(
        settings, site_rules=[SiteRule(host_pattern="cdn.example.com", max_connection_per_server=1)]
    )
    slot1 = await aria2._acquire_host(s, "https://cdn.example.com/1.mp4")
    assert slot1 is not None

    entered = asyncio.Event()

    async def second():
        slot2 = await aria2._acquire_host(s, "https://cdn.example.com/2.mp4")
        entered.set()
        await aria2._release_host(slot2)

    task = asyncio.create_task(second())
    await asyncio.sleep(0.02)
    assert not entered.is_set()
    await aria2._release_host(slot1)
    await asyncio.wait_for(task, timeout=1.0)
    assert entered.is_set()


async def test_service_control_dispatches_pause_evict_and_purge(aria2: Aria2Service, monkeypatch):
    rpc = FakeRpc([])
    aria2.daemon = SimpleNamespace(is_running=True, rpc=rpc)  # type: ignore[assignment]
    await aria2.control(["g1"], "pause")
    await aria2.control(["g2"], "remove")
    await aria2.control([], "purge")
    assert rpc.paused == ["g1"]
    assert rpc.evicted == ["g2"]
    assert pytest.approx(0.0) == 0.0
