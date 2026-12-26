"""Application runtime container owning all backend services and background tasks."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import secrets
from collections.abc import Coroutine
from typing import Any

import msgspec
import structlog

from ..aria2.service import Aria2Service
from ..aria2.torrent import is_torrent_request
from ..config import AppConfig
from ..download.manager import TaskManager
from ..extract.service import ExtractorService
from ..log import clean_text
from ..net import CookieJarStore
from ..schema.wire import Action, AppSettings, EngineStatus, Status
from ..store import Store
from ..streaming.inventory import StreamService, merge_stream_items

log = structlog.get_logger(__name__)


def thumb_token(api_token: str) -> str:
    """Read-only token for `/thumb`, derived via HMAC-SHA256 from `api_token`."""
    return hmac.new(api_token.encode(), b"thumb", "sha256").hexdigest()


class AppRuntime:
    """Single owner of DB, settings, caches, aria2-next, extractor, tasks, and WS state."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Store(config.db_path)
        self._settings = self.db.load_settings()
        self.db.save_settings(self._settings)
        self.port = self._settings.api_port
        self.instance = secrets.token_hex(8)
        self.cookies = CookieJarStore()
        self.extractor = ExtractorService(config, self.cookies)
        self.streams = StreamService(config, self.cookies, self.extractor.prober)
        self.extractor.bind_streams(
            self.streams.discover_direct,
            self.streams.enrich_page,
            merge_stream_items,
        )
        self.aria2 = Aria2Service(config)
        self.tasks = TaskManager(
            config,
            self.db,
            self.cookies,
            self.extractor.cache,
            self.streams,
            self.aria2,
            self._settings,
        )
        self.ws_clients: set[Any] = set()
        self.ui_clients: set[Any] = set()
        self.ws_requests: dict[Any, set[asyncio.Task[Any]]] = {}
        self.state_lock = asyncio.Lock()
        self._bg: set[asyncio.Task[Any]] = set()
        self.last_snap: bytes | None = None
        self.last_engine: bytes | None = None
        self.last_active = False
        self.changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.tasks.on_change = self.notify_changed

    def settings(self) -> AppSettings:
        return self._settings

    def set_settings(self, settings: AppSettings) -> None:
        self._settings = settings
        self.tasks.set_max_concurrent(settings.max_concurrent_downloads)
        self.notify_changed()

    def bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self.aria2.bind_loop(loop)

    def notify_changed(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self.changed.set)
        except RuntimeError:
            log.debug("state change signal dropped — loop closed")

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        def finished(task: asyncio.Task[Any]) -> None:
            self._bg.discard(task)
            if not task.cancelled() and (err := task.exception()) is not None:
                log.error("background task failed", error=clean_text(str(err)))

        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(finished)
        return task

    def health_payload(self) -> dict[str, Any]:
        return {
            "app": "downloadanything",
            "pid": os.getpid(),
            "instance": self.instance,
            "port": self.port,
        }

    def engine_status(self) -> EngineStatus:
        from yt_dlp.version import __version__ as ytdlp_version

        aria2_st = self.aria2.status_dict(self._settings)
        ver = f"yt-dlp {ytdlp_version}"
        if self.aria2.is_enabled(self._settings) and aria2_st["available"]:
            a2_ver = aria2_st["version"]
            ver = f"{ver} · aria2-next {a2_ver}" if a2_ver else f"{ver} · aria2-next"
        return EngineStatus(running=True, version=ver)

    def write_pidfile(self) -> None:
        self.config.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.pid_path.write_bytes(msgspec.json.encode(self.health_payload()))

    def remove_pidfile(self) -> None:
        with contextlib.suppress(OSError):
            self.config.pid_path.unlink(missing_ok=True)

    async def restore_torrents(self) -> None:
        from ..aria2.client import Aria2Error
        from ..aria2.torrent import watch_seeding

        if not self.aria2.is_running:
            return
        for task in self.tasks.all():
            if not is_torrent_request(task.req):
                continue
            try:
                st = await self.aria2.rpc.tell_status(
                    task.gid, ["status", "bittorrent", "files", "completedLength", "totalLength"]
                )
            except Exception as exc:
                missing = isinstance(exc, Aria2Error) and "not found" in exc.rpc_message
                if task.status == Status.SEEDING and missing:
                    with task.lock:
                        task.status = Status.COMPLETE
                        task.speed = 0.0
                        task.upload_speed = 0.0
                    self.db.mark_complete(task.gid, task.filename, task.total)
                    task.changed()
                else:
                    (log.debug if missing else log.warning)(
                        "torrent restore failed", gid=task.gid, error=str(exc)
                    )
                continue
            status = str(st.get("status") or "")
            raw_bt = st.get("bittorrent")
            bt: dict[str, Any] = raw_bt if isinstance(raw_bt, dict) else {}
            state = str(bt.get("state") or "")
            if (
                task.status == Status.SEEDING
                and status == Status.ACTIVE
                and state not in ("seeding", "finished")
            ):
                await self.aria2.control([task.gid], Action.PAUSE)
            elif task.status == Status.SEEDING and status in (Status.ACTIVE, Status.PAUSED):
                if status == Status.PAUSED:
                    with contextlib.suppress(Exception):
                        await self.aria2.rpc.unpause(task.gid)
                self.spawn(watch_seeding(task, self.aria2, task.gen, self.db))
            elif status in (Status.ACTIVE, Status.WAITING):
                await self.aria2.control([task.gid], Action.PAUSE)
            elif status == Status.COMPLETE or (
                status == Status.REMOVED and task.status == Status.SEEDING
            ):
                with task.lock:
                    task.status = Status.COMPLETE
                    task.speed = 0.0
                    task.upload_speed = 0.0
                self.db.mark_complete(task.gid, task.filename, task.total)
                task.changed()
            elif status == Status.ERROR:
                with task.lock:
                    task.status = Status.ERROR
                    task.error = str(st.get("errorMessage") or "torrent failed")
                self.db.mark_error(task.gid, task.error)
                task.changed()
            elif status == Status.PAUSED and task.status != Status.SEEDING:
                with task.lock:
                    task.status = Status.PAUSED
                self.db.update_status(task.gid, Status.PAUSED)
                task.changed()

    def finish_seeding_without_engine(self) -> None:
        for task in self.tasks.all():
            if task.status != Status.SEEDING:
                continue
            with task.lock:
                task.status = Status.COMPLETE
                task.speed = 0.0
                task.upload_speed = 0.0
            self.db.mark_complete(task.gid, task.filename, task.total)
            task.changed()

    async def shutdown(self) -> None:
        bg = list(self._bg)
        for task in bg:
            task.cancel()
        if bg:
            await asyncio.gather(*bg, return_exceptions=True)
        try:
            await self.tasks.control(self._settings, "", Action.PAUSE_ALL, preserve_seeding=True)
        except Exception as exc:
            log.warning("shutdown pause-all failed", error=str(exc))
        await self.tasks.join_workers()
        try:
            await self.aria2.shutdown()
        finally:
            await asyncio.to_thread(self.db.close)
            self.remove_pidfile()
