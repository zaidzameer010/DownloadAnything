"""Task state, registry, concurrency control, typed snapshots, and lifecycle verbs."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import msgspec
import structlog

from ..aria2.service import Aria2Service
from ..aria2.torrent import is_torrent_request, run_torrent_task
from ..config import AppConfig
from ..extract.cache import ProbeCache
from ..log import clean_text
from ..net import CookieJarStore
from ..schema.taxonomy import (
    MAX_CONCURRENT_TASKS,
    MAX_CONFLICT_RENAMES,
    MAX_PURGE_WORKERS,
    SHUTDOWN_JOIN_TIMEOUT,
    WORKER_JOIN_TIMEOUT,
)
from ..schema.wire import (
    GLOBAL_ACTIONS,
    PAUSABLE_STATUSES,
    RUNNING_STATUSES,
    Action,
    AppSettings,
    DownloadFile,
    DownloadInfo,
    DownloadRequest,
    DownloadsSnapshot,
    FileRequest,
    Fragments,
    GlobalStat,
    NameCheck,
    PageRequest,
    PlaylistDownloadRequest,
    PlaylistItemState,
    PlaylistTaskState,
    Status,
    StreamRequest,
    StreamTaskInfo,
    TaskMeta,
    TorrentInfo,
    TorrentRequest,
)
from ..store import Store, StoredTask
from ..streaming.inventory import StreamService
from ..streaming.runner import init_task_stream, run_stream_task
from .naming import (
    archived_ids,
    name_key,
    numbered_item_file,
    output_dir,
    playlist_dir_name,
    playlist_folder,
)
from .ytdlp_dl import clean_download_error, download_with_fallbacks

log = structlog.get_logger(__name__)


class TaskRecord:
    """Mutable runtime state for one download task."""

    def __init__(self, gid: str, req: DownloadRequest) -> None:
        self.gid = gid
        self.req = req
        self.status: Status = Status.WAITING
        self.downloaded = 0
        self.total = int(req.expected_size or 0)
        self.speed = 0.0
        self.done_bytes = 0
        self.pair = False
        self.filename = ""
        self.error = ""
        self.phase = ""
        self.created_at = int(req.created_at or time.time())
        self.cancel = threading.Event()
        self.dl_seen = False
        self.gen = 0
        self.worker: asyncio.Task[None] | None = None
        self.stream: dict[str, Any] | None = (
            init_task_stream(req) if isinstance(req, StreamRequest) else None
        )
        self.fragments: dict[str, int] | None = None
        self.aria2_gid = ""
        self.aria2_gids: set[str] = set()
        self.upload_speed = 0.0
        self.torrent: dict[str, Any] = {}
        self.torrent_files: list[dict[str, Any]] = []
        items = req.playlist.items if isinstance(req, PlaylistDownloadRequest) else []
        self.playlist_items: list[dict[str, Any]] = [
            {
                "index": int(it.index or i + 1),
                "id": it.id,
                "ieKey": it.ie_key,
                "url": it.url,
                "title": it.title,
                "thumbnail": it.thumbnail,
                "durationSecs": it.duration_secs,
                "status": Status.WAITING,
                "downloaded": 0,
                "total": 0,
                "done": 0,
                "speed": 0.0,
                "filename": "",
                "error": "",
            }
            for i, it in enumerate(items)
        ]
        self.playlist_by_index = {it["index"]: it for it in self.playlist_items}
        self.lock = threading.Lock()
        self.control_lock = threading.RLock()
        self.action_lock = asyncio.Lock()
        self.version = 0
        self._version_lock = threading.Lock()
        self.notify: Callable[[], None] | None = None

    def changed(self) -> None:
        with self._version_lock:
            self.version += 1
        if self.notify is not None:
            self.notify()

    def snapshot_version(self) -> int:
        with self._version_lock:
            return self.version

    def cancel_worker(self) -> None:
        self.cancel.set()

    async def wait_for_worker(self, wait_seconds: float) -> None:
        with self.lock:
            worker = self.worker
        if worker is None or worker.done():
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(worker), wait_seconds)

    def to_info(self, download_dir: str) -> DownloadInfo:
        with self.lock:
            dl, total, speed = self.downloaded, self.total, self.speed
            status, filename, error, phase = self.status, self.filename, self.error, self.phase
            torrent = dict(self.torrent)
            tfiles = [dict(f) for f in self.torrent_files]
            frags = dict(self.fragments) if self.fragments else None
            stream = dict(self.stream) if self.stream is not None else None
            pl_items = [dict(it) for it in self.playlist_items]
            pl_speed = sum(float(it.get("speed") or 0.0) for it in self.playlist_items)

        req = self.req
        meta = TaskMeta(
            url=req.url,
            filename_hint=req.filename_hint,
            filename=req.filename if isinstance(req, FileRequest) else None,
            title=req.title,
            duration_secs=req.duration_secs,
            description=req.description,
            uploader=req.uploader,
            published_at=req.published_at,
            width=req.width,
            height=req.height,
            quality=req.quality if isinstance(req, PageRequest) else None,
            repr_id=req.repr_id if isinstance(req, PageRequest) else None,
            page_url=req.page_url if isinstance(req, (PageRequest, StreamRequest)) else None,
            thumbnail=req.thumbnail,
            referer=req.referer,
            media=req.media if isinstance(req, (FileRequest, PageRequest)) else None,
            created_at=self.created_at,
        )
        files = [
            DownloadFile(
                path=filename,
                length=str(total),
                completed_length=str(dl),
            )
        ]
        playlist_state: PlaylistTaskState | None = None
        if isinstance(req, PlaylistDownloadRequest) and pl_items:
            if not files[0].path:
                files[0].path = str(Path(download_dir) / playlist_dir_name(req.playlist.title))
            pl_dl = sum(int(i["downloaded"]) for i in pl_items)
            pl_total = sum(int(i["total"]) for i in pl_items)
            if pl_dl > dl:
                dl = pl_dl
                files[0].completed_length = str(pl_dl)
            if pl_total > total:
                total = pl_total
                files[0].length = str(pl_total)
            if pl_speed > speed:
                speed = pl_speed
            playlist_state = PlaylistTaskState(
                title=req.playlist.title,
                url=req.playlist.url,
                count=req.playlist.count or len(pl_items),
                items=[
                    PlaylistItemState(
                        index=int(it["index"]),
                        status=it["status"],
                        downloaded=int(it["downloaded"]),
                        total=int(it["total"]),
                        url=it["url"] or None,
                        title=it["title"] or None,
                        duration_secs=it["durationSecs"],
                        filename=it["filename"] or None,
                        error=it["error"] or None,
                    )
                    for it in pl_items
                ],
            )
        torrent_info: TorrentInfo | None = None
        if torrent:
            torrent_info = TorrentInfo(
                info_hash=torrent.get("infoHash"),
                name=torrent.get("name"),
                mode=torrent.get("mode"),
                state=torrent.get("state"),
                file_selection_state=torrent.get("fileSelectionState"),
                num_peers=torrent.get("numPeers"),
                num_seeds=torrent.get("numSeeds"),
                upload_speed=torrent.get("uploadSpeed"),
                progress=torrent.get("progress"),
                availability=torrent.get("availability"),
                seeding_time=torrent.get("seedingTime"),
            )
            if tfiles:
                files = [
                    DownloadFile(
                        path=str(f.get("path") or ""),
                        index=f.get("index"),
                        length=f.get("length"),
                        completed_length=f.get("completedLength"),
                        selected=f.get("selected"),
                    )
                    for f in tfiles
                ]
        stream_info: StreamTaskInfo | None = None
        if stream is not None:
            stream_info = StreamTaskInfo(
                phase=str(stream.get("phase") or "resolve"),
                protocol=stream.get("protocol"),
                tracks=list(stream.get("tracks") or ()),
                action_required=stream.get("actionRequired"),
                warnings=list(stream.get("warnings") or ()),
                source_id=stream.get("sourceId"),
                revision=stream.get("revision"),
                video_track_id=stream.get("videoTrackId"),
                audio_track_ids=list(stream.get("audioTrackIds") or ()),
                subtitle_track_ids=list(stream.get("subtitleTrackIds") or ()),
            )
        return DownloadInfo(
            gid=self.gid,
            status=status,
            phase=phase,
            total_length=str(total),
            completed_length=str(dl),
            download_speed=str(int(speed)),
            dir=download_dir,
            created_at=self.created_at,
            files=files,
            error_message=error,
            fragments=Fragments(done=frags["done"], total=frags["total"]) if frags else None,
            bittorrent=torrent_info,
            playlist=playlist_state,
            stream=stream_info,
            downloadanything=meta,
        )


def _open_path(path: str, *, reveal: bool) -> tuple[str | None, str | None]:
    try:
        if os.name == "nt":
            cmd = ["explorer", f"/select,{path}" if reveal else path]
        elif open_bin := shutil.which("open"):
            cmd = [open_bin, "-R", path] if reveal else [open_bin, path]
        else:
            cmd = ["xdg-open", os.path.dirname(path) if reveal else path]
        subprocess.Popen(cmd)  # noqa: S603 — OS file manager launcher
    except OSError as exc:
        return None, str(exc)
    else:
        return "OK", None


class TaskManager:
    """Owns all live tasks, concurrency slots, snapshots, and download control verbs."""

    def __init__(
        self,
        config: AppConfig,
        db: Store,
        cookies: CookieJarStore,
        cache: ProbeCache,
        streams: StreamService,
        aria2: Aria2Service,
        settings: AppSettings,
    ) -> None:
        self._config = config
        self._db = db
        self._cookies = cookies
        self._cache = cache
        self._streams = streams
        self._aria2 = aria2
        self._tasks: dict[str, TaskRecord] = {}
        self._snap_cache: dict[str, tuple[int, str, DownloadInfo]] = {}
        self._lock = threading.Lock()
        self._slot_available = asyncio.Event()
        self._slot_available.set()
        self._max_concurrent = max(1, min(MAX_CONCURRENT_TASKS, settings.max_concurrent_downloads))
        self._running = 0
        self.on_change: Callable[[], None] | None = None

    def notify(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def set_max_concurrent(self, n: int) -> None:
        self._max_concurrent = max(1, min(MAX_CONCURRENT_TASKS, n))
        self._slot_available.set()

    def get(self, gid: str) -> TaskRecord | None:
        with self._lock:
            return self._tasks.get(gid)

    def all(self) -> list[TaskRecord]:
        with self._lock:
            return list(self._tasks.values())

    def add(
        self, req: DownloadRequest, *, gid: str | None = None, persist: bool = True
    ) -> TaskRecord:
        task = TaskRecord(gid or secrets.token_hex(8), req)
        task.notify = self.notify
        with self._lock:
            self._tasks[task.gid] = task
            self._snap_cache.pop(task.gid, None)
        if persist:
            self._db.upsert_task(task.gid, req, Status.WAITING, task.total, task.created_at)
        self.notify()
        return task

    def remove_record(self, gid: str) -> TaskRecord | None:
        with self._lock:
            task = self._tasks.pop(gid, None)
            self._snap_cache.pop(gid, None)
        if task is not None:
            self.notify()
        return task

    def restore(self) -> None:
        stored: list[StoredTask] = self._db.load_tasks()
        with self._lock:
            self._snap_cache.clear()
        for row in stored:
            task = TaskRecord(row.gid, row.req)
            task.notify = self.notify
            task.status = row.status
            task.downloaded = row.completed_length
            task.total = row.total_length
            task.filename = row.file_path
            task.error = row.error_message
            if row.created_at:
                task.created_at = row.created_at
            if task.status == Status.COMPLETE and task.playlist_items:
                folder = Path(task.filename) if task.filename else None
                if folder is not None and not folder.is_dir():
                    folder = None
                for it in task.playlist_items:
                    it["status"] = Status.COMPLETE
                    if folder and (hit := numbered_item_file(it["index"], folder)):
                        size = hit.stat().st_size
                        if size > 0:
                            it["filename"] = str(hit)
                            it["done"] = it["downloaded"] = it["total"] = size
            elif task.status == Status.ERROR and task.playlist_items:
                for it in task.playlist_items:
                    it["status"] = Status.ERROR
                    it["error"] = it["error"] or task.error
            elif task.status == Status.PAUSED and task.playlist_items:
                archived = archived_ids(self._config, task.gid)
                for it in task.playlist_items:
                    if it["id"] and it["id"] in archived:
                        it["status"] = Status.COMPLETE
            if is_torrent_request(row.req):
                task.aria2_gid = task.gid
            with self._lock:
                self._tasks[task.gid] = task
        if stored:
            log.info("tasks restored from db", count=len(stored))
            self.notify()
        self._sweep_orphans(self._db.task_gids())

    def _sweep_orphans(self, active_gids: set[str]) -> None:
        root = self._config.tmp_dir
        if not root.is_dir():
            return
        try:
            for entry in root.iterdir():
                if entry.name in active_gids or not entry.is_dir():
                    continue
                newest = max(
                    (f.stat().st_mtime for f in entry.rglob("*") if f.is_file()), default=0.0
                )
                if time.time() - newest > 3600:
                    shutil.rmtree(entry, ignore_errors=True)
                    log.info("orphan tmp dir swept", dir=entry.name)
        except OSError as exc:
            log.warning("tmp sweep failed", error=exc)

    def build_snapshot(self, settings: AppSettings) -> DownloadsSnapshot:
        active: list[DownloadInfo] = []
        waiting: list[DownloadInfo] = []
        stopped: list[DownloadInfo] = []
        total_speed = 0
        for task in self.all():
            d_dir = output_dir(self._config, settings, task.req.category)
            ver = task.snapshot_version()
            with self._lock:
                hit = self._snap_cache.get(task.gid)
            if hit is not None and hit[0] == ver and hit[1] == d_dir:
                entry = hit[2]
            else:
                entry = task.to_info(d_dir)
                with self._lock:
                    if self._tasks.get(task.gid) is task:
                        self._snap_cache[task.gid] = (ver, d_dir, entry)
            if entry.status == Status.REMOVED:
                continue
            if entry.status in RUNNING_STATUSES:
                active.append(entry)
                total_speed += int(entry.download_speed or 0)
            elif entry.status == Status.WAITING:
                waiting.append(entry)
            else:
                stopped.append(entry)
        for group in (active, waiting, stopped):
            group.sort(key=lambda item: -item.created_at)
        return DownloadsSnapshot(
            stat=GlobalStat(download_speed=str(total_speed), num_active=str(len(active))),
            active=active,
            waiting=waiting,
            stopped=stopped,
        )

    def check_name_conflict(self, settings: AppSettings, req: DownloadRequest) -> NameCheck:
        verbatim = req.filename if isinstance(req, FileRequest) else None
        raw_name = verbatim or req.filename_hint
        if not raw_name or isinstance(req, PlaylistDownloadRequest):
            return NameCheck(conflict=False)
        dest = output_dir(self._config, settings, req.category)
        stem = Path(raw_name).stem if verbatim else raw_name
        suffix = Path(raw_name).suffix if verbatim else ""
        disk_names: set[str] = set()
        disk_stems: set[str] = set()
        try:
            for item in Path(dest).iterdir():
                if item.is_file():
                    disk_names.add(name_key(item.name))
                    disk_stems.add(name_key(item.stem))
        except OSError:
            pass
        tracked_names: set[str] = set()
        tracked_stems: set[str] = set()
        for task in self.all():
            if task.status in (Status.COMPLETE, Status.ERROR, Status.REMOVED):
                continue
            if output_dir(self._config, settings, task.req.category) != dest:
                continue
            tv = task.req.filename if isinstance(task.req, FileRequest) else None
            tname = tv or task.req.filename_hint
            if not tname:
                continue
            (tracked_names if tv else tracked_stems).add(name_key(tname))

        def taken(cand: str) -> bool:
            if verbatim:
                exact = name_key(f"{cand}{suffix}")
                return exact in disk_names or exact in tracked_names
            return name_key(cand) in disk_stems or name_key(cand) in tracked_stems

        if not taken(stem):
            return NameCheck(conflict=False)
        for idx in range(2, MAX_CONFLICT_RENAMES):
            if not taken(f"{stem} ({idx})"):
                return NameCheck(conflict=True, dir=dest, suggested=f"{stem} ({idx}){suffix}")
        return NameCheck(
            conflict=True, dir=dest, suggested=f"{stem} ({MAX_CONFLICT_RENAMES}){suffix}"
        )

    async def enqueue(
        self, settings: AppSettings, req: DownloadRequest
    ) -> tuple[str | None, str | None]:
        if not req.url and not (isinstance(req, TorrentRequest) and req.torrent):
            return None, "no url"
        if req.created_at is None:
            req = msgspec.structs.replace(req, created_at=int(time.time()))
        if is_torrent_request(req):
            if not self._aria2.is_enabled(settings):
                return None, "torrents require the aria2-next engine"
        elif isinstance(req, PageRequest):
            from ..media.classify import is_stream_format

            if is_stream_format({"url": req.url}):
                return None, "probe this manifest before downloading"
            if req.repr_id and (req.probe_url or req.page_url):
                req = msgspec.structs.replace(req, url=req.probe_url or req.page_url or req.url)
        if isinstance(req, StreamRequest):
            if not req.stream.source_id:
                return None, "stream selection is missing its inventory source"
            task = self.add(req)
            await self.launch(task, settings)
            return task.gid, None
        task = self.add(req)
        try:
            opts = msgspec.structs.replace(
                settings.to_extract_options(self._config.resolve_ffmpeg(settings.ffmpeg_path)),
                contexts=list(req.contexts),
            )
            urls = [req.url]
            if isinstance(req, PageRequest):
                urls.extend(u for u in (req.probe_url, req.page_url) if u)
            await asyncio.to_thread(
                self._cache.seed_task,
                task.gid,
                opts,
                urls,
                playlist=isinstance(req, PlaylistDownloadRequest),
            )
        except Exception:
            log.warning("task probe seed failed", gid=task.gid, exc_info=True)
        await self.launch(task, settings)
        return task.gid, None

    async def launch(self, task: TaskRecord, settings: AppSettings) -> None:
        async def acquire_slot() -> bool:
            while self._running >= self._max_concurrent:
                if task.cancel.is_set():
                    return False
                self._slot_available.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._slot_available.wait(), 0.25)
            if task.cancel.is_set():
                return False
            self._running += 1
            return True

        async def worker_main() -> None:
            if prev is not None and not prev.done():
                try:
                    await asyncio.wait_for(asyncio.shield(prev), WORKER_JOIN_TIMEOUT)
                except TimeoutError:
                    with task.control_lock, task.lock:
                        if task.gen != gen:
                            return
                        task.status = Status.PAUSED
                        task.error = "previous worker did not stop — resume again"
                    self._db.update_status(task.gid, Status.PAUSED)
                    task.changed()
                    return
                except Exception as exc:
                    log.warning("previous worker failed", gid=task.gid, error=exc)
            with task.lock:
                if task.gen != gen or task.status != Status.WAITING:
                    return
                task.cancel.clear()
                task.error = ""
                task.dl_seen = False
                task.done_bytes = 0
                task.speed = 0.0
                task.phase = ""
            if not await acquire_slot():
                return
            try:
                with task.lock:
                    if task.gen != gen or task.status != Status.WAITING or task.cancel.is_set():
                        return
                await self._execute_task(task, settings, gen)
            finally:
                self._running -= 1
                self._slot_available.set()
                self.notify()

        def on_done(worker: asyncio.Task[None]) -> None:
            if not worker.cancelled() and (err := worker.exception()):
                log.error("download worker failed", gid=task.gid, error=clean_text(str(err)))

        with task.lock:
            prev = task.worker
            was_waiting = task.status == Status.WAITING
            task.gen += 1
            gen = task.gen
            task.status = Status.WAITING
            task.phase = "Resuming" if prev is not None and not prev.done() else ""
            worker = asyncio.create_task(worker_main(), name=f"dl-{task.gid}")
            task.worker = worker
        worker.add_done_callback(on_done)
        if not was_waiting:
            self._db.update_status(task.gid, Status.WAITING)
        task.changed()

    async def _execute_task(self, task: TaskRecord, settings: AppSettings, gen: int) -> None:
        with task.control_lock, task.lock:
            if task.cancel.is_set() or task.gen != gen:
                return
            task.status = Status.ACTIVE
            task.phase = "Starting"
        self._db.update_status(task.gid, Status.ACTIVE)
        task.changed()
        if is_torrent_request(task.req):
            await run_torrent_task(task, settings, self._db, self._config, self._aria2, gen)
            return
        if isinstance(task.req, StreamRequest):
            await run_stream_task(task, settings, self._db, self._streams, self._aria2, gen)
            if task.gen == gen and task.status in (Status.COMPLETE, Status.REMOVED):
                self._config.clean_task_tmp(task.gid)
            return
        await asyncio.to_thread(self._run_ytdlp_blocking, task, settings, gen)

    def _assert_active(self, task: TaskRecord, gen: int) -> None:
        with task.control_lock:
            stopped = task.cancel.is_set() or task.gen != gen
        if stopped:
            from yt_dlp.utils import DownloadCancelled

            raise DownloadCancelled("aborted by user")

    def _run_ytdlp_blocking(self, task: TaskRecord, settings: AppSettings, gen: int) -> None:
        from yt_dlp.utils import DownloadCancelled

        url = task.req.url
        try:
            if isinstance(task.req, PlaylistDownloadRequest):
                with task.lock:
                    task.filename = playlist_folder(
                        self._config, settings, task.req.category, task.req.playlist.title
                    )
                task.changed()
            info = download_with_fallbacks(
                task, settings, self._config, self._db, self._cookies, self._cache, self._aria2, url
            )
            self._assert_active(task, gen)
            with task.control_lock:
                if isinstance(task.req, PlaylistDownloadRequest):
                    final = playlist_folder(
                        self._config, settings, task.req.category, task.req.playlist.title
                    )
                    seen: dict[Any, dict[str, Any]] = {}
                    if isinstance(info, dict):
                        for entry in info.get("entries") or ():
                            if isinstance(entry, dict):
                                seen[entry.get("playlist_index")] = entry
                    archived = archived_ids(self._config, task.gid)
                    folder = Path(final)
                    with task.lock:
                        for it in task.playlist_items:
                            entry = seen.get(it["index"])
                            it["speed"] = 0.0
                            if it["status"] != Status.COMPLETE:
                                if entry is not None or (it["id"] and it["id"] in archived):
                                    it["status"] = Status.COMPLETE
                                else:
                                    it["status"] = Status.ERROR
                                    it["error"] = it["error"] or "download failed"
                                    continue
                            fp = ""
                            if entry is not None:
                                rd = entry.get("requested_downloads") or []
                                fp = (rd[0].get("filepath") if rd else entry.get("filepath")) or ""
                            if not fp or not os.path.isfile(fp):
                                hit = numbered_item_file(it["index"], folder)
                                fp = str(hit) if hit else fp or it["filename"]
                            if fp:
                                it["filename"] = fp
                                if os.path.isfile(fp) and (sz := os.path.getsize(fp)) > 0:
                                    it["done"] = it["downloaded"] = it["total"] = sz
                        failed = sum(
                            1 for it in task.playlist_items if it["status"] == Status.ERROR
                        )
                        item_bytes = sum(
                            int(it["downloaded"])
                            for it in task.playlist_items
                            if it["status"] != Status.ERROR
                        )
                        task.filename = final
                        if item_bytes:
                            task.downloaded = task.total = item_bytes
                        else:
                            task.total = max(task.total, task.downloaded)
                        if failed == len(task.playlist_items):
                            task.status = Status.ERROR
                            task.error = "all playlist items failed"
                            self._db.mark_error(task.gid, task.error)
                            log.error("playlist download failed", gid=task.gid, error=task.error)
                        else:
                            task.status = Status.COMPLETE
                            task.error = ""
                            self._db.mark_complete(task.gid, final, task.downloaded)
                else:
                    if isinstance(info, dict) and info.get("_type") == "playlist":
                        entries = info.get("entries") or []
                        info = entries[-1] if entries else info
                    rd = (info or {}).get("requested_downloads") or []
                    final = str(
                        (rd[0].get("filepath") if rd else None)
                        or (info or {}).get("filepath")
                        or task.filename
                    )
                    size = os.path.getsize(final) if final and os.path.isfile(final) else 0
                    with task.lock:
                        task.status = Status.COMPLETE
                        task.error = ""
                        task.filename = final
                        if size > 0:
                            task.total = task.downloaded = size
                        else:
                            task.total = max(task.total, task.downloaded)
                        final_size = size or task.downloaded
                    self._db.mark_complete(task.gid, final, final_size)
        except DownloadCancelled:
            reset = False
            with task.lock:
                for it in task.playlist_items:
                    if it["status"] == Status.ACTIVE:
                        it["status"] = Status.WAITING
                        it["speed"] = 0.0
                        reset = True
            if reset:
                task.changed()
            with task.control_lock, task.lock:
                if task.gen == gen and not task.cancel.is_set():
                    task.status = Status.PAUSED
                    self._db.update_status(task.gid, Status.PAUSED)
        except Exception as exc:
            with task.control_lock, task.lock:
                if task.cancel.is_set() or task.gen != gen:
                    return
                task.status = Status.ERROR
                task.error = clean_download_error(exc)
                err = task.error
            self._db.mark_error(task.gid, err)
            log.exception("download failed", gid=task.gid, error=err)
        finally:
            with task.lock:
                current = task.gen == gen
                if current:
                    task.speed = 0.0
                    task.phase = ""
                done = current and task.status in (Status.COMPLETE, Status.REMOVED)
            task.changed()
            if done:
                self._config.clean_task_tmp(task.gid)

    async def control(
        self,
        settings: AppSettings,
        gid: str,
        action: str,
        *,
        preserve_seeding: bool = False,
    ) -> tuple[Any, str | None]:
        if action in GLOBAL_ACTIONS:
            return await self._apply(settings, None, action, preserve_seeding=preserve_seeding)
        task = self.get(gid)
        if task is None:
            return None, "task not found"
        async with task.action_lock:
            if self.get(task.gid) is not task:
                return None, "task not found"
            return await self._apply(settings, task, action, preserve_seeding=preserve_seeding)

    async def _apply(
        self,
        settings: AppSettings,
        task: TaskRecord | None,
        action: str,
        *,
        preserve_seeding: bool = False,
    ) -> tuple[Any, str | None]:
        if action == Action.PAUSE_ALL:
            targets = [
                t for t in self.all() if not (preserve_seeding and t.status == Status.SEEDING)
            ]
            await asyncio.gather(
                *(self.control(settings, t.gid, Action.PAUSE) for t in targets),
                return_exceptions=True,
            )
            self.notify()
            return "OK", None
        if action == Action.UNPAUSE_ALL:
            targets = [t for t in self.all() if t.status == Status.PAUSED]
            await asyncio.gather(
                *(self.control(settings, t.gid, Action.RESUME) for t in targets),
                return_exceptions=True,
            )
            self.notify()
            return "OK", None
        if action == Action.PURGE:
            doomed = [t for t in self.all() if t.status in (Status.COMPLETE, Status.SEEDING)]
            for t in doomed:
                t.cancel_worker()
            await asyncio.gather(
                *(self._aria2.control(self._gids(t), Action.REMOVE) for t in doomed),
                return_exceptions=True,
            )
            for t in doomed:
                self.remove_record(t.gid)
            await self._aria2.control([], Action.PURGE)
            sem = asyncio.Semaphore(MAX_PURGE_WORKERS)

            async def clean_one(gid: str) -> None:
                async with sem:
                    await asyncio.to_thread(self._config.clean_task_tmp, gid)

            await asyncio.gather(*(clean_one(t.gid) for t in doomed))
            self._db.purge_finished()
            self.notify()
            return "OK", None
        if task is None:
            return None, "task not found"
        if action == Action.PAUSE:
            with task.control_lock, task.lock:
                pausable = task.status in PAUSABLE_STATUSES
                if pausable:
                    task.status = Status.PAUSED
                    task.phase = ""
                    task.speed = 0.0
                    task.upload_speed = 0.0
                    task.cancel_worker()
            if pausable:
                self._db.update_status(task.gid, Status.PAUSED)
                task.changed()
                await self._aria2.control(self._gids(task), action)
            return "OK", None
        if action == Action.RESUME:
            if task.status in (Status.PAUSED, Status.WAITING):
                with task.lock:
                    alive = (
                        task.worker is not None
                        and not task.worker.done()
                        and not task.cancel.is_set()
                    )
                    if task.status == Status.PAUSED:
                        task.cancel_worker()
                        alive = False
                    task.error = ""
                if not alive:
                    await self.launch(task, settings)
            return "OK", None
        if action == Action.RETRY:
            with task.control_lock, task.lock:
                task.status = Status.PAUSED
                task.cancel_worker()
            self._db.update_status(task.gid, Status.PAUSED)
            await self._aria2.control(self._gids(task), action)
            with task.lock:
                task.status = Status.WAITING
                task.error = ""
                task.speed = 0.0
                if task.stream is not None:
                    task.stream["actionRequired"] = None
                    task.stream["phase"] = "resolve"
            self._db.update_status(task.gid, Status.WAITING)
            task.changed()
            await self.launch(task, settings)
            return "OK", None
        if action == Action.SHOW_FILE:
            d_dir = output_dir(self._config, settings, task.req.category)
            path = task.filename or d_dir
            if not await asyncio.to_thread(os.path.exists, path):
                return None, "No path associated with task"
            return await asyncio.to_thread(_open_path, path, reveal=True)
        if action == Action.REMOVE:
            with task.control_lock, task.lock:
                task.status = Status.REMOVED
                task.cancel_worker()
            self._db.update_status(task.gid, Status.REMOVED)
            task.changed()
            await self._aria2.control(self._gids(task), action)
            await task.wait_for_worker(WORKER_JOIN_TIMEOUT)
            if task.worker is not None and not task.worker.done():
                with task.lock:
                    task.status = Status.PAUSED
                self._db.update_status(task.gid, Status.PAUSED)
                task.changed()
                return None, "download is still stopping; retry removal shortly"
            self.remove_record(task.gid)
            self._db.delete_task(task.gid)
            await asyncio.to_thread(self._config.clean_task_tmp, task.gid)
            return "OK", None
        return None, f"unknown action {action}"

    @staticmethod
    def _gids(task: TaskRecord) -> list[str]:
        with task.lock:
            gids = set(task.aria2_gids)
            if task.aria2_gid:
                gids.add(task.aria2_gid)
            if is_torrent_request(task.req):
                gids.add(task.gid)
        return list(gids)

    async def join_workers(self, wait_seconds: float = SHUTDOWN_JOIN_TIMEOUT) -> None:
        deadline = time.monotonic() + wait_seconds
        for task in self.all():
            with task.lock:
                worker = task.worker
            if worker is None or worker.done():
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(worker), max(0.0, deadline - time.monotonic())
                )
