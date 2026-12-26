"""BitTorrent support: detection, SSRF-safe .torrent fetch, preview, and libtorrent runner."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import time
from typing import Any
from urllib.parse import urlsplit

import structlog

from ..config import AppConfig
from ..download.naming import output_dir
from ..log import clean_text
from ..net import fetch_public_bytes, host_matches, host_of, seeds_from_contexts
from ..schema.taxonomy import (
    DEFAULT_UA,
    MAX_TORRENT_BYTES,
    SEED_SAMPLE_SECS,
    UPDATE_INTERVAL,
)
from ..schema.wire import AppSettings, DownloadRequest, Status, TorrentRequest
from ..store import Store
from .client import Aria2Error
from .daemon import STATUS_KEYS
from .options import torrent_switch_options, torrent_task_options
from .service import Aria2Service

log = structlog.get_logger(__name__)

_TORRENT_KEYS = [*STATUS_KEYS, "uploadSpeed", "bittorrent"]


def is_magnet(url: str) -> bool:
    return url.strip().lower().startswith("magnet:")


def is_torrent_url(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    name = parts.path.rstrip("/").rsplit("/", 1)[-1].lower()
    return parts.scheme in ("http", "https") and name.split(";", 1)[0].endswith(".torrent")


def is_torrent_request(req: DownloadRequest) -> bool:
    return isinstance(req, TorrentRequest) or is_magnet(req.url)


def valid_selection(indices: list[int], files: list[dict[str, Any]]) -> list[int]:
    known = {int(f["index"]) for f in files if str(f.get("index") or "").isdigit()}
    return sorted({int(i) for i in indices} & known)


def torrent_headers(url: str, referer: str | None, contexts: list[Any]) -> dict[str, str]:
    headers = {"User-Agent": DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
    host = host_of(url)
    cookies = [
        hdr
        for chost, hdr in seeds_from_contexts(contexts)
        if not (host and chost) or host_matches(host, chost)
    ]
    if cookies:
        headers["Cookie"] = "; ".join(cookies)
    return headers


def fetch_torrent(url: str, headers: dict[str, str], *, verify: bool = True) -> bytes:
    """Fetch `.torrent` bytes via the shared SSRF-safe public fetcher."""
    body, _ = fetch_public_bytes(
        url,
        headers,
        max_bytes=MAX_TORRENT_BYTES,
        timeout=30.0,
        verify=verify,
        require_image=False,
        strip_auth_on_cross_host=True,
    )
    if not body:
        raise ValueError("empty torrent file")
    return body


def _apply_bt_snapshot(task: Any, st: dict[str, Any]) -> tuple[str, str, int, int]:
    status = str(st.get("status") or "")
    raw_bt = st.get("bittorrent")
    bt: dict[str, Any] = raw_bt if isinstance(raw_bt, dict) else {}
    bt_state = str(bt.get("state") or "")
    dl = int(st.get("completedLength") or 0)
    total = int(st.get("totalLength") or 0)
    speed = float(st.get("downloadSpeed") or 0.0)
    up_speed = float(st.get("uploadSpeed") or 0.0)
    raw_files_obj = st.get("files")
    raw_files: list[Any] = raw_files_obj if isinstance(raw_files_obj, list) else []
    files = [
        {
            "index": str(f.get("index") or ""),
            "path": str(f.get("path") or ""),
            "length": str(f.get("length") or "0"),
            "completedLength": str(f.get("completedLength") or "0"),
            "selected": str(f.get("selected") or "true"),
        }
        for f in raw_files
        if isinstance(f, dict)
    ]
    info: dict[str, Any] = {"uploadSpeed": str(int(up_speed))}
    for key in (
        "infoHash",
        "name",
        "mode",
        "state",
        "fileSelectionState",
        "numPeers",
        "numSeeds",
        "progress",
        "availability",
        "seedingTime",
    ):
        if bt.get(key) is not None:
            info[key] = str(bt[key])
    if files:
        best_path = next((f["path"] for f in files if f["path"]), "")
        if len(files) > 1 and bt.get("name"):
            best_path = os.path.join(os.path.dirname(best_path), str(bt["name"]))
    else:
        best_path = ""
    with task.lock:
        task.downloaded = dl
        if total > 0:
            task.total = total
        task.speed = speed
        task.upload_speed = up_speed
        task.torrent = info
        if files:
            task.torrent_files = files
        if best_path:
            task.filename = best_path
    task.changed()
    return status, bt_state, dl, total


async def apply_torrent_settings(
    service: Aria2Service, tasks: list[Any], settings: AppSettings
) -> None:
    if not service.is_running:
        return
    opts = torrent_switch_options(settings)
    for task in tasks:
        if not is_torrent_request(task.req):
            continue
        with contextlib.suppress(Aria2Error, TimeoutError):
            await service.rpc.change_option(task.gid, opts)


async def watch_seeding(task: Any, service: Aria2Service, gen: int, db: Store) -> None:
    """Poll seeding stats gently until complete, paused, or removed."""
    while True:
        await asyncio.sleep(SEED_SAMPLE_SECS)
        with task.lock:
            if task.gen != gen or task.status != Status.SEEDING or task.cancel.is_set():
                return
        try:
            st = await service.rpc.tell_status(task.gid, _TORRENT_KEYS, timeout=5.0)
        except Aria2Error as exc:
            if "not found" in exc.rpc_message:
                with task.lock:
                    if task.gen == gen and task.status == Status.SEEDING:
                        task.status = Status.COMPLETE
                        task.speed = 0.0
                        task.upload_speed = 0.0
                        path, size = task.filename, task.total
                    else:
                        return
                db.mark_complete(task.gid, path, size)
                task.changed()
                return
            continue
        status, bt_state, _, total = _apply_bt_snapshot(task, st)
        if status == Status.COMPLETE or (status == Status.ACTIVE and bt_state == "finished"):
            with task.lock:
                if task.gen == gen:
                    task.status = Status.COMPLETE
                    task.speed = 0.0
                    task.upload_speed = 0.0
                    path = task.filename
                    size = total or task.total
            db.mark_complete(task.gid, path, size)
            task.changed()
            return
        if status in (Status.PAUSED, Status.REMOVED, Status.ERROR):
            with task.lock:
                if task.gen == gen:
                    task.status = Status.COMPLETE if status == Status.PAUSED else Status(status)
                    task.speed = 0.0
                    task.upload_speed = 0.0
                    path = task.filename
                    size = total or task.total
            db.mark_complete(task.gid, path, size)
            task.changed()
            return


async def run_torrent_task(
    task: Any,
    settings: AppSettings,
    db: Store,
    config: AppConfig,
    service: Aria2Service,
    gen: int,
) -> None:
    """Async BitTorrent task runner executing directly on the main event loop."""
    req: TorrentRequest = task.req
    dest_dir = output_dir(config, settings, req.category)
    os.makedirs(dest_dir, exist_ok=True)
    rpc = await service.ensure_running(settings)
    opts = torrent_task_options(settings, req, dir_path=dest_dir)
    opts["gid"] = task.gid
    with task.lock:
        task.aria2_gid = task.gid
        task.aria2_gids.add(task.gid)

    attached = False
    try:
        st = await rpc.tell_status(task.gid, _TORRENT_KEYS, timeout=3.0)
        status = str(st.get("status") or "")
        if status == Status.PAUSED:
            if req.select_files:
                await rpc.change_option(task.gid, {"select-file": req.select_files})
            await rpc.unpause(task.gid)
            attached = True
        elif status in (Status.ACTIVE, Status.WAITING, Status.COMPLETE):
            attached = True
        else:
            with contextlib.suppress(Aria2Error):
                await rpc.remove_download_result(task.gid)
    except Aria2Error:
        pass

    if not attached:
        try:
            if req.torrent:
                await rpc.add_torrent(req.torrent, [], opts)
            elif is_torrent_url(req.url):
                headers = torrent_headers(req.url, req.referer, list(req.contexts))
                raw = await asyncio.to_thread(
                    fetch_torrent, req.url, headers, verify=settings.check_certificate
                )
                await rpc.add_torrent(base64.b64encode(raw).decode(), [], opts)
            else:
                await rpc.add_uri([req.url], opts)
        except Exception as exc:
            with task.lock:
                if task.gen == gen and not task.cancel.is_set():
                    task.status = Status.ERROR
                    task.error = clean_text(str(exc))
                    err = task.error
                else:
                    return
            db.mark_error(task.gid, err)
            log.exception("torrent start failed", gid=task.gid, error=err)
            task.changed()
            return

    last_persist = 0.0
    while True:
        if task.cancel.is_set() or task.gen != gen:
            return
        lost_err = ""
        try:
            st = await rpc.tell_status(task.gid, _TORRENT_KEYS, timeout=5.0)
        except Aria2Error as exc:
            if "not found" in exc.rpc_message:
                lost_err = exc.rpc_message
            else:
                await asyncio.sleep(UPDATE_INTERVAL)
                continue
        if lost_err:
            with task.lock:
                if task.gen == gen and not task.cancel.is_set():
                    task.status = Status.ERROR
                    task.error = lost_err
            db.mark_error(task.gid, lost_err)
            log.error("torrent lost in aria2-next", gid=task.gid, error=lost_err)
            task.changed()
            return

        status, bt_state, dl, total = _apply_bt_snapshot(task, st)
        file_sel = str((st.get("bittorrent") or {}).get("fileSelectionState") or "")
        if file_sel == "awaiting" and not req.select_files:
            with task.lock:
                task.status = Status.SELECTING
                task.phase = "Select files"
                task.speed = 0.0
            db.update_status(task.gid, Status.SELECTING)
            task.changed()
            return

        if bt_state == "seeding" or (status == Status.COMPLETE and settings.bt_seed_ratio != 0):
            with task.lock:
                task.status = Status.SEEDING
                task.speed = 0.0
                task.phase = "Seeding"
                path = task.filename
                size = total or dl or task.total
            db.mark_seeding(task.gid, path, size)
            task.changed()
            await watch_seeding(task, service, gen, db)
            return

        if status == Status.COMPLETE:
            with task.lock:
                task.status = Status.COMPLETE
                task.error = ""
                task.speed = 0.0
                task.phase = ""
                path = task.filename
                size = total or dl or task.total
            db.mark_complete(task.gid, path, size)
            task.changed()
            return

        if status == Status.ERROR:
            err = str(st.get("errorMessage") or "torrent failed")
            with task.lock:
                task.status = Status.ERROR
                task.error = err
                task.speed = 0.0
            db.mark_error(task.gid, err)
            log.error("torrent download failed", gid=task.gid, error=err)
            task.changed()
            return

        if status == Status.REMOVED:
            return

        now = time.monotonic()
        if now - last_persist >= 2.0:
            last_persist = now
            db.update_progress(task.gid, Status.ACTIVE, dl, total)
        with task.lock:
            task.phase = {
                "downloadingMetadata": "Fetching metadata",
                "checking": "Checking files",
            }.get(bt_state, "Downloading")
        await asyncio.sleep(UPDATE_INTERVAL)
