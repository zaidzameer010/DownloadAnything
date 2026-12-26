import sqlite3
from pathlib import Path

import msgspec
import pytest

from downloadanything.download.naming import output_dir
from downloadanything.schema.wire import (
    AppSettings,
    Category,
    PageRequest,
    Status,
    TorrentRequest,
)
from downloadanything.store import SETTINGS_VERSION, Store, generate_token, patch_settings


def test_mismatched_settings_table_is_recreated(tmp_path: Path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE settings ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "api_token TEXT NOT NULL DEFAULT '', "
        "api_port INTEGER NOT NULL DEFAULT 16801)"
    )
    conn.execute("INSERT INTO settings (id, api_token) VALUES (1, 'old')")
    conn.commit()
    conn.close()

    store = Store(path)
    try:
        loaded = store.load_settings()
        assert loaded.api_token
        updated = msgspec.structs.replace(loaded, api_token="fresh-token")
        store.save_settings(updated)
        assert store.load_settings().api_token == "fresh-token"
    finally:
        store.close()


def test_future_settings_version_resets(tmp_path: Path):
    path = tmp_path / "future.db"
    store = Store(path)
    store.save_settings(AppSettings(api_token="tok"))
    store.close()

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE settings SET version = ?, doc = ? WHERE id = 1",
            (SETTINGS_VERSION + 1, '{"apiToken": "future"}'),
        )
        conn.commit()

    reopened = Store(path)
    try:
        fresh = reopened.load_settings()
        assert fresh.api_token != "future"
        assert len(fresh.api_token) == 24
    finally:
        reopened.close()


def test_settings_roundtrip_and_categories(store: Store):
    s = AppSettings(
        api_token="tok",
        api_port=17001,
        max_concurrent_downloads=6,
        categories=[Category(name="Video", path="/tmp/video")],
        media_format="mkv",
    )
    store.save_settings(s)
    loaded = store.load_settings()
    assert loaded.api_token == "tok"
    assert loaded.api_port == 17001
    assert loaded.max_concurrent_downloads == 6
    assert loaded.categories == [Category(name="Video", path="/tmp/video")]
    assert loaded.media_format == "mkv"


def test_patch_settings_merges_and_clamps():
    base = AppSettings(api_token="tok", api_port=17001, max_concurrent_downloads=4)
    patched = patch_settings(base, {"apiPort": 18000, "maxConcurrentDownloads": 99})
    assert patched.api_port == 18000
    assert patched.max_concurrent_downloads == 16
    assert patched.api_token == "tok"


def test_patch_settings_rejects_wrong_type():
    base = AppSettings(api_token="tok")
    with pytest.raises(msgspec.ValidationError):
        patch_settings(base, {"timeoutSecs": "not-a-number", "retries": 7})


def test_generate_token_produces_distinct_24_char_values():
    t1 = generate_token()
    t2 = generate_token()
    assert len(t1) == 24
    assert t1 != t2


def test_output_dir_uses_category_then_downloads(config, tmp_path: Path):
    s = AppSettings(
        api_token="tok",
        categories=[Category(name="Video", path=str(tmp_path))],
    )
    assert output_dir(config, s, "Video") == str(tmp_path)
    assert output_dir(config, s, "Missing") == str(config.downloads_dir)


def test_task_lifecycle_persists(store: Store):
    req = PageRequest(url="https://x/a.mp4", filename_hint="a")
    store.upsert_task("g1", req, Status.WAITING, 100, created_at=1)
    store.update_progress("g1", Status.ACTIVE, 40, 100)
    rows = store.load_tasks()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == Status.PAUSED
    assert row.completed_length == 40
    assert isinstance(row.req, PageRequest)
    assert row.req.url == "https://x/a.mp4"

    store.mark_complete("g1", "/tmp/a.mp4", 100)
    row = store.load_tasks()[0]
    assert row.status == Status.COMPLETE
    assert row.file_path == "/tmp/a.mp4"
    assert row.total_length == 100


def test_seeding_status_roundtrips(store: Store):
    req = TorrentRequest(url="magnet:?xt=urn:btih:abc")
    store.upsert_task("g1", req, Status.ACTIVE, 10, created_at=1)
    store.mark_seeding("g1", "/tmp/t", 10)
    row = store.load_tasks()[0]
    assert row.status == Status.SEEDING
    assert row.file_path == "/tmp/t"


def test_purge_finished_removes_only_complete(store: Store):
    store.upsert_task("done", PageRequest(url="https://x/done"), Status.COMPLETE, 1, 1)
    store.upsert_task("live", PageRequest(url="https://x/live"), Status.ACTIVE, 1, 2)
    assert store.purge_finished() == 1
    assert store.task_gids() == {"live"}


def test_delete_task_preserves_others(store: Store):
    store.upsert_task("a", PageRequest(url="https://x/a"), Status.WAITING, 1, 1)
    store.upsert_task("b", PageRequest(url="https://x/b"), Status.WAITING, 1, 2)
    store.delete_task("a")
    assert store.task_gids() == {"b"}


def test_close_is_idempotent_and_ignores_writes(store: Store):
    store.close()
    store.close()
    store.upsert_task("a", PageRequest(url="https://x/a"), Status.WAITING, 1, 1)
    assert store.task_gids() == set()
