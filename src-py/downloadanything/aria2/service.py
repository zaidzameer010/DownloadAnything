"""Single-loop aria2-next service: daemon, sampler, file/media legs, and sync bridge."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import os
import re
import threading
from collections.abc import Callable
from typing import Any

import structlog

from ..config import AppConfig
from ..net import host_of
from ..schema.taxonomy import MAX_GLOBAL_DOWNLOADS, UPDATE_INTERVAL
from ..schema.wire import Action, AppSettings, EngineKind, Status
from .client import Aria2Error, AsyncRpcClient
from .daemon import STATUS_KEYS, Aria2Daemon, LegOutcome, Progress, ResumeStore
from .options import (
    MediaSelectionError,
    apply_site_connection_cap,
    match_media_track,
    media_options,
    site_connection_cap,
)

log = structlog.get_logger(__name__)

_MEDIA_PROBE_SECS = 90.0
_MEDIA_RETRYABLE = re.compile(r"status=(?:429|5\d\d)|curl=(?:5|6|7|18|28|35|52|55|56|92)\b")
_MEDIA_RATE_LIMITED = re.compile(r"status=429\b")
_MEDIA_MAX_ATTEMPTS = 3
_MEDIA_RATE_LIMIT_ATTEMPTS = 5
_MEDIA_BACKOFF_BASE = 10.0
_MEDIA_BACKOFF_MAX = 120.0
_MEDIA_ERROR_TEXT = {
    "unsupported_source": "the source is not a supported media presentation",
    "protected_media": "the presentation is DRM-protected and cannot be downloaded",
    "authentication_required": "the origin requires authentication",
    "unsupported_selection": "the requested track selection is not supported",
}


class _HostBudget:
    __slots__ = ("cond", "inflight", "limit")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.inflight = 0
        self.cond = asyncio.Condition()


class Aria2Service:
    """Owns the aria2-next daemon, RPC client, resume store, and progress sampler.

    Lives on the application's single asyncio event loop. Worker threads invoke
    async operations via `run_sync()` (using `run_coroutine_threadsafe`).
    """

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self.daemon = Aria2Daemon(config)
        self.resume = ResumeStore(config.aria2_state_dir)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._slots = asyncio.Semaphore(MAX_GLOBAL_DOWNLOADS)
        self._hosts: dict[str, _HostBudget] = {}
        self._subscribers: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._sampler: asyncio.Task[None] | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._slots = asyncio.Semaphore(MAX_GLOBAL_DOWNLOADS)
        self._hosts.clear()
        self._subscribers.clear()

    @staticmethod
    def is_enabled(s: AppSettings) -> bool:
        return s.downloader_engine == EngineKind.ARIA2_NEXT

    @property
    def is_running(self) -> bool:
        return self.daemon.is_running

    @property
    def rpc(self) -> AsyncRpcClient:
        return self.daemon.rpc

    def status_dict(self, s: AppSettings) -> dict[str, Any]:
        binary = self._config.resolve_aria2(s.aria2_next_path)
        return {
            "available": binary is not None,
            "running": self.daemon.is_running,
            "binaryPath": binary,
            "version": self.daemon.version,
            "rpcPort": self.daemon.rpc_port if self.daemon.is_running else s.aria2_rpc_port,
        }

    def run_sync(self, coro: Any, timeout: float | None = None) -> Any:
        """Bridge a blocking worker thread onto the main application event loop."""
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("aria2-next service loop is not running")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("cannot block the main event loop from an async coroutine")
        future: concurrent.futures.Future[Any] = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout)

    async def ensure_running(self, s: AppSettings) -> AsyncRpcClient:
        return await self.daemon.ensure_running(s)

    async def sync_settings(self, s: AppSettings) -> None:
        await self.daemon.sync_settings(s)

    async def shutdown(self) -> None:
        if self._sampler is not None:
            self._sampler.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._sampler
            self._sampler = None
        await self.daemon.stop()

    # ---- shared tellActive progress sampler ----------------------------------

    def _subscribe(self, gid: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4)
        self._subscribers[gid] = q
        if self._sampler is None or self._sampler.done():
            self._sampler = asyncio.create_task(self._sample_loop(), name="aria2-sampler")
        return q

    def _unsubscribe(self, gid: str) -> None:
        self._subscribers.pop(gid, None)

    async def _sample_loop(self) -> None:
        keys = [*STATUS_KEYS, "media"]
        while self._subscribers:
            try:
                rows = await self.daemon.rpc.tell_active(keys)
            except Exception:
                await asyncio.sleep(UPDATE_INTERVAL)
                continue
            for st in rows:
                gid = str(st.get("gid") or "")
                q = self._subscribers.get(gid)
                if q is None:
                    continue
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(st)
            await asyncio.sleep(UPDATE_INTERVAL)

    # ---- host budget ---------------------------------------------------------

    async def _acquire_host(self, s: AppSettings, url: str) -> tuple[str, _HostBudget] | None:
        host = host_of(url)
        if not host:
            return None
        cap = site_connection_cap(s, [url])
        if cap is None:
            return None
        budget = self._hosts.setdefault(host, _HostBudget(cap))
        budget.limit = cap
        async with budget.cond:
            while budget.inflight >= budget.limit:
                await budget.cond.wait()
            budget.inflight += 1
        return host, budget

    async def _release_host(self, slot: tuple[str, _HostBudget] | None) -> None:
        if slot is None:
            return
        _, budget = slot
        async with budget.cond:
            budget.inflight = max(0, budget.inflight - 1)
            budget.cond.notify_all()

    # ---- HTTP file leg -------------------------------------------------------

    async def download_leg(
        self,
        *,
        gid: str,
        urls: list[str],
        dest: str,
        options: dict[str, Any],
        settings: AppSettings,
        cancel: threading.Event | None = None,
        pause: Callable[[], bool] | None = None,
        on_progress: Callable[[Progress], None] | None = None,
    ) -> LegOutcome:
        rpc = await self.ensure_running(settings)
        opts = dict(options)
        opts["gid"] = gid
        apply_site_connection_cap(opts, settings, urls)
        partial = f"{dest}.inc"
        if await asyncio.to_thread(os.path.isfile, partial):
            await asyncio.to_thread(self.resume.truncate_partial, gid, partial)
        async with self._slots:
            with contextlib.suppress(Aria2Error):
                await rpc.remove_download_result(gid)
            rpc_err: Aria2Error | None = None
            try:
                await rpc.add_uri(urls, opts)
            except Aria2Error as exc:
                rpc_err = exc
            if rpc_err is not None:
                log.error(
                    "aria2-next add_uri failed",
                    gid=gid,
                    code=rpc_err.code,
                    error=rpc_err.rpc_message,
                )
                return LegOutcome(
                    ok=False, error=rpc_err.rpc_message, status="error", error_code=rpc_err.code
                )
            return await self._watch_leg(
                rpc, gid, dest, cancel=cancel, pause=pause, on_progress=on_progress
            )

    def download_leg_sync(self, **kwargs: Any) -> LegOutcome:
        return self.run_sync(self.download_leg(**kwargs))

    async def _watch_leg(
        self,
        rpc: AsyncRpcClient,
        gid: str,
        dest: str,
        *,
        cancel: threading.Event | None = None,
        pause: Callable[[], bool] | None = None,
        on_progress: Callable[[Progress], None] | None = None,
    ) -> LegOutcome:
        sub = self._subscribe(gid)
        fallback_ticks = 0
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    with contextlib.suppress(Aria2Error, TimeoutError):
                        if pause is not None and pause():
                            await rpc.pause(gid, force=True)
                        else:
                            await rpc.evict(gid)
                    return LegOutcome(ok=False, status="removed", cancelled=True)
                st: dict[str, Any] | None = None
                try:
                    st = await asyncio.wait_for(sub.get(), timeout=UPDATE_INTERVAL)
                    fallback_ticks = 0
                except TimeoutError:
                    fallback_ticks += 1
                    if fallback_ticks >= 2:
                        fallback_ticks = 0
                        try:
                            st = await rpc.tell_status(gid, STATUS_KEYS, timeout=5.0)
                        except Aria2Error as exc:
                            if "not found" in exc.rpc_message:
                                return LegOutcome(ok=False, error=exc.rpc_message, status="error")
                            continue
                if st is None:
                    continue
                prog = Progress.from_status(st)
                if on_progress is not None:
                    on_progress(prog)
                if prog.status == Status.COMPLETE:
                    with contextlib.suppress(Aria2Error, TimeoutError):
                        await rpc.remove_download_result(gid)
                    path = str((prog.files[0].get("path") if prog.files else "") or dest)
                    return LegOutcome(ok=True, path=path, status=Status.COMPLETE)
                if prog.status in (Status.ERROR, Status.REMOVED):
                    return LegOutcome(
                        ok=False,
                        error=prog.error_message or f"aria2-next status {prog.status}",
                        status=prog.status,
                        error_code=prog.error_code,
                        cancelled=prog.status == Status.REMOVED,
                    )
        finally:
            self._unsubscribe(gid)

    # ---- native HLS/DASH media leg ------------------------------------------

    async def download_media_leg(
        self,
        *,
        gid: str,
        manifest_url: str,
        headers: dict[str, str],
        cookies: list[tuple[str, str]],
        captured: list[dict[str, Any]] | None,
        out_dir: str,
        out_name: str,
        settings: AppSettings,
        expected_video: dict[str, Any] | None,
        expected_audios: list[dict[str, Any]],
        proxy: str = "",
        container: str = "mp4",
        check_certificate: bool = True,
        cancel: threading.Event | None = None,
        pause: Callable[[], bool] | None = None,
        on_progress: Callable[[Progress], None] | None = None,
    ) -> LegOutcome:
        rpc = await self.ensure_running(settings)
        opts = media_options(
            settings,
            manifest_url=manifest_url,
            headers=headers,
            cookies=cookies,
            captured=captured,
            out_dir=out_dir,
            out_name=out_name,
            proxy=proxy,
            container=container,
            check_certificate=check_certificate,
        )
        opts["gid"] = gid
        host_slot = await self._acquire_host(settings, manifest_url)
        try:
            resumed = False
            try:
                existing = await rpc.tell_status(gid, [*STATUS_KEYS, "media"], timeout=3.0)
                st_name = str(existing.get("status") or "")
                if st_name in (Status.PAUSED, "waiting", Status.ACTIVE):
                    resumed = True
                elif st_name == Status.ERROR:
                    await rpc.retry_media(gid, opts)
                    resumed = True
                else:
                    with contextlib.suppress(Aria2Error):
                        await rpc.remove_download_result(gid)
            except Aria2Error:
                pass
            if not resumed:
                media_err: Aria2Error | None = None
                try:
                    await rpc.add_uri([manifest_url], opts)
                except Aria2Error as exc:
                    media_err = exc
                if media_err is not None:
                    log.error(
                        "aria2-next media add_uri failed",
                        gid=gid,
                        code=media_err.code,
                        error=media_err.rpc_message,
                    )
                    return LegOutcome(
                        ok=False,
                        error=media_err.rpc_message,
                        status="error",
                        error_code=media_err.code,
                    )

            # Wait for probe gate & apply exact track picks.
            deadline = asyncio.get_running_loop().time() + _MEDIA_PROBE_SECS
            while asyncio.get_running_loop().time() < deadline:
                if cancel is not None and cancel.is_set():
                    await self._stop_media(rpc, gid, pause)
                    return LegOutcome(ok=False, status="removed", cancelled=True)
                st = await rpc.tell_status(gid, [*STATUS_KEYS, "media"], timeout=5.0)
                raw_media = st.get("media")
                media: dict[str, Any] = raw_media if isinstance(raw_media, dict) else {}
                state = str(media.get("state") or "")
                status = str(st.get("status") or "")
                if status == Status.ERROR:
                    raw = str(media.get("error") or st.get("errorMessage") or "media probe failed")
                    err = _MEDIA_ERROR_TEXT.get(raw, raw)
                    log.error("aria2-next media probe failed", gid=gid, error=err)
                    return LegOutcome(ok=False, error=err, status="error")
                if status == Status.COMPLETE:
                    with contextlib.suppress(Aria2Error, TimeoutError):
                        await rpc.remove_download_result(gid)
                    files = st.get("files") or []
                    path = str(
                        (files[0].get("path") if files else "") or os.path.join(out_dir, out_name)
                    )
                    return LegOutcome(ok=True, path=path, status=Status.COMPLETE)
                if state == "awaiting-selection" or (
                    status == Status.PAUSED and media.get("tracks")
                ):
                    if on_progress is not None:
                        on_progress(Progress.from_status(st))
                    tracks = [t for t in media.get("tracks") or () if isinstance(t, dict)]
                    sel_opts: dict[str, Any] = {"media-pause-after-probe": "false"}
                    sel_err: str | None = None
                    try:
                        if expected_video:
                            sel_opts["media-video"] = match_media_track(
                                tracks, expected_video, kind="video"
                            )
                        if expected_audios:
                            audio_ids = [
                                match_media_track(tracks, spec, kind="audio")
                                for spec in expected_audios
                            ]
                            sel_opts["media-audio"] = ",".join(dict.fromkeys(audio_ids))
                    except MediaSelectionError as exc:
                        sel_err = str(exc)
                    if sel_err is not None:
                        log.error("aria2-next track selection failed", gid=gid, error=sel_err)
                        await rpc.evict(gid)
                        return LegOutcome(ok=False, error=sel_err, status="error")
                    await rpc.change_option(gid, sel_opts)
                    await rpc.unpause(gid)
                    break
                if state in ("downloading", "muxing", "remuxing", "finalizing") or (
                    status == Status.ACTIVE and state and state != "probing"
                ):
                    break
                await asyncio.sleep(0.15)
            else:
                log.error("aria2-next media probe timed out", gid=gid, url=manifest_url)
                await rpc.evict(gid)
                return LegOutcome(ok=False, error="media manifest probe timed out", status="error")

            # Watch download with retry/backoff for transient 429/5xx/curl failures.
            attempts = 0
            max_attempts = _MEDIA_MAX_ATTEMPTS
            current_conns = int(str(opts.get("max-connection-per-server") or 16))
            while True:
                outcome = await self._watch_media_loop(
                    rpc,
                    gid,
                    os.path.join(out_dir, out_name),
                    cancel=cancel,
                    pause=pause,
                    on_progress=on_progress,
                )
                if outcome.ok or outcome.cancelled:
                    return outcome
                msg = outcome.error
                rate_limited = bool(_MEDIA_RATE_LIMITED.search(msg))
                if rate_limited:
                    max_attempts = _MEDIA_RATE_LIMIT_ATTEMPTS
                if attempts + 1 >= max_attempts or not _MEDIA_RETRYABLE.search(msg):
                    log.error(
                        "aria2-next media leg failed",
                        gid=gid,
                        attempts=attempts + 1,
                        error=msg,
                    )
                    return outcome
                attempts += 1
                if rate_limited and current_conns > 1:
                    current_conns = max(1, current_conns // 2)
                delay = min(_MEDIA_BACKOFF_MAX, _MEDIA_BACKOFF_BASE * (2 ** (attempts - 1)))
                log.warning(
                    "media leg transient error — retrying",
                    gid=gid,
                    attempt=attempts,
                    delay=delay,
                    conns=current_conns,
                    error=msg,
                )
                waited = 0.0
                while waited < delay:
                    if cancel is not None and cancel.is_set():
                        await self._stop_media(rpc, gid, pause)
                        return LegOutcome(ok=False, status="removed", cancelled=True)
                    step = min(0.25, delay - waited)
                    await asyncio.sleep(step)
                    waited += step
                retry_opts = (
                    {"max-connection-per-server": str(current_conns)} if rate_limited else None
                )
                retry_err: Aria2Error | None = None
                try:
                    await rpc.retry_media(gid, retry_opts)
                except Aria2Error as exc:
                    retry_err = exc
                if retry_err is not None:
                    log.error(
                        "aria2-next media retry failed",
                        gid=gid,
                        code=retry_err.code,
                        error=retry_err.rpc_message,
                    )
                    return LegOutcome(
                        ok=False,
                        error=retry_err.rpc_message,
                        status="error",
                        error_code=retry_err.code,
                    )
        finally:
            await self._release_host(host_slot)

    def download_media_leg_sync(self, **kwargs: Any) -> LegOutcome:
        return self.run_sync(self.download_media_leg(**kwargs))

    async def _stop_media(
        self, rpc: AsyncRpcClient, gid: str, pause: Callable[[], bool] | None
    ) -> None:
        with contextlib.suppress(Aria2Error, TimeoutError):
            if pause is not None and pause():
                await rpc.pause(gid, force=True)
            else:
                await rpc.evict(gid)

    async def _watch_media_loop(
        self,
        rpc: AsyncRpcClient,
        gid: str,
        dest: str,
        *,
        cancel: threading.Event | None,
        pause: Callable[[], bool] | None,
        on_progress: Callable[[Progress], None] | None,
    ) -> LegOutcome:
        sub = self._subscribe(gid)
        fallback_ticks = 0
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    await self._stop_media(rpc, gid, pause)
                    return LegOutcome(ok=False, status="removed", cancelled=True)
                st: dict[str, Any] | None = None
                try:
                    st = await asyncio.wait_for(sub.get(), timeout=UPDATE_INTERVAL)
                    fallback_ticks = 0
                except TimeoutError:
                    fallback_ticks += 1
                    if fallback_ticks >= 2:
                        fallback_ticks = 0
                        try:
                            st = await rpc.tell_status(gid, [*STATUS_KEYS, "media"], timeout=5.0)
                        except Aria2Error as exc:
                            return LegOutcome(ok=False, error=exc.rpc_message, status="error")
                if st is None:
                    continue
                prog = Progress.from_status(st)
                if on_progress is not None:
                    on_progress(prog)
                if prog.status == Status.COMPLETE:
                    with contextlib.suppress(Aria2Error, TimeoutError):
                        await rpc.remove_download_result(gid)
                    path = str((prog.files[0].get("path") if prog.files else "") or dest)
                    return LegOutcome(ok=True, path=path, status=Status.COMPLETE)
                if prog.status in (Status.ERROR, Status.REMOVED):
                    return LegOutcome(
                        ok=False,
                        error=prog.error_message or f"aria2-next media {prog.status}",
                        status=prog.status,
                        error_code=prog.error_code,
                        cancelled=prog.status == Status.REMOVED,
                    )
        finally:
            self._unsubscribe(gid)

    # ---- control dispatch ----------------------------------------------------

    async def control(self, gids: list[str], action: str) -> None:
        if not self.is_running:
            return
        if action == Action.PURGE:
            with contextlib.suppress(Aria2Error, TimeoutError):
                await self.daemon.rpc.purge_download_result()
            return
        for gid in gids:
            if not gid:
                continue
            with contextlib.suppress(Aria2Error, TimeoutError):
                if action in (Action.PAUSE, Action.PAUSE_ALL):
                    await self.daemon.rpc.pause(gid, force=True)
                elif action in (Action.REMOVE, Action.RETRY):
                    await self.daemon.rpc.evict(gid)
