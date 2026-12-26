import asyncio
import threading
import time
from pathlib import Path

from downloadanything.download.manager import TaskManager
from downloadanything.schema.wire import (
    Action,
    PageRequest,
    PlaylistDownloadRequest,
    PlaylistItem,
    PlaylistRequest,
    Status,
)


def test_manager_add_get_remove(tasks: TaskManager):
    task = tasks.add(PageRequest(url="https://x/a.mp4"))
    assert tasks.get(task.gid) is task
    assert task.status == Status.WAITING
    tasks.remove_record(task.gid)
    assert tasks.get(task.gid) is None


def test_snapshot_sections(tasks: TaskManager, settings):
    tasks.add(PageRequest(url="https://x/a.mp4"))
    active = tasks.add(PageRequest(url="https://x/b.mp4"))
    with active.lock:
        active.status = Status.ACTIVE
    snap = tasks.build_snapshot(settings)
    assert len(snap.waiting) == 1
    assert len(snap.active) == 1
    assert snap.stat.num_active == "1"


async def test_pause_resume_retry_remove(tasks: TaskManager, settings, monkeypatch):
    async def fake_launch(task, _settings):
        task.status = Status.WAITING

    monkeypatch.setattr(tasks, "launch", fake_launch)
    task = tasks.add(PageRequest(url="https://x/a.mp4"))
    await tasks.control(settings, task.gid, Action.PAUSE)
    assert task.status == Status.PAUSED
    await tasks.control(settings, task.gid, Action.RESUME)
    assert task.status == Status.WAITING
    await tasks.control(settings, task.gid, Action.RETRY)
    assert task.status == Status.WAITING
    await tasks.control(settings, task.gid, Action.REMOVE)
    assert tasks.get(task.gid) is None


async def test_launch_bounds_async_workers(tasks: TaskManager, settings, monkeypatch):
    tasks.set_max_concurrent(2)
    running = 0
    peak = 0
    running_lock = threading.Lock()

    def fake_blocking(task, _settings, _gen):
        nonlocal running, peak
        with running_lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with task.lock:
            task.status = Status.COMPLETE
        with running_lock:
            running -= 1

    monkeypatch.setattr(tasks, "_run_ytdlp_blocking", fake_blocking)
    added = [tasks.add(PageRequest(url=f"https://x/{i}.mp4")) for i in range(4)]
    await asyncio.gather(*(tasks.launch(t, settings) for t in added))
    await asyncio.gather(*(t.worker for t in added if t.worker is not None))
    assert peak == 2
    assert all(t.status == Status.COMPLETE for t in added)


def test_filename_conflict_suggests_incrementing_rename(
    tasks: TaskManager, settings, out_dir: Path
):
    (out_dir / "video.mp4").write_bytes(b"x")
    req = PageRequest(url="https://x/v", filename_hint="video", category="Test")
    result = tasks.check_name_conflict(settings, req)
    assert result.conflict is True
    assert result.suggested == "video (2)"


def test_filename_conflict_skips_playlist(tasks: TaskManager, settings):
    req = PlaylistDownloadRequest(
        url="https://x/pl",
        playlist=PlaylistRequest(title="List", items=[PlaylistItem(index=1)]),
    )
    result = tasks.check_name_conflict(settings, req)
    assert result.conflict is False


def test_restore_brings_unfinished_back_paused(tasks: TaskManager, store):
    task = tasks.add(PageRequest(url="https://x/a.mp4"))
    with task.lock:
        task.status = Status.ACTIVE
    store.update_status(task.gid, Status.ACTIVE)
    tasks.restore()
    restored = tasks.get(task.gid)
    assert restored is not None
    assert restored.status == Status.PAUSED
