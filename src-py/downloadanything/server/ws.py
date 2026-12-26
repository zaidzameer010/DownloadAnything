"""WebSocket RPC server, origin/token authentication, and live snapshot streaming."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import inspect
import sqlite3
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import msgspec
import structlog
from litestar import WebSocket
from litestar.exceptions import WebSocketDisconnect
from litestar.handlers import websocket_listener

from ..aria2 import torrent as bt
from ..aria2.torrent import apply_torrent_settings
from ..extract.service import refilter_probe
from ..log import clean_text
from ..schema.taxonomy import MAX_WS_REQUESTS, SEND_TIMEOUT_SECS, UPDATE_INTERVAL
from ..schema.wire import (
    AppSettings,
    DownloadRequest,
    DownloadsSnapshot,
    ErrorCode,
    ExtractOptions,
    ProbeFilterOptions,
    RpcError,
    YtDlpInfo,
    code_for,
    error_body,
)
from ..store import generate_token, patch_settings
from .runtime import AppRuntime, thumb_token

log = structlog.get_logger(__name__)


# ---- transport helpers -------------------------------------------------------


async def send_text(runtime: AppRuntime, sockets: Iterable[WebSocket], body: bytes) -> int:
    async def one(ws: WebSocket) -> bool:
        try:
            await asyncio.wait_for(ws.send_text(body), SEND_TIMEOUT_SECS)
        except Exception as exc:
            log.debug("websocket send failed", error=str(exc))
            runtime.ws_clients.discard(ws)
            runtime.ui_clients.discard(ws)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), SEND_TIMEOUT_SECS)
            return False
        else:
            return True

    return sum(await asyncio.gather(*(one(ws) for ws in list(sockets))))


async def send_json(runtime: AppRuntime, sockets: Iterable[WebSocket], msg: Any) -> int:
    return await send_text(runtime, sockets, msgspec.json.encode(msg))


def _has_running(snap: DownloadsSnapshot) -> bool:
    return bool(
        snap.active
        or snap.waiting
        or int(snap.stat.num_active) > 0
        or int(snap.stat.download_speed) > 0
    )


async def push_state(
    runtime: AppRuntime, sockets: list[WebSocket], *, force: bool = False
) -> DownloadsSnapshot:
    async with runtime.state_lock:
        snap, status = await asyncio.gather(
            asyncio.to_thread(runtime.tasks.build_snapshot, runtime.settings()),
            asyncio.to_thread(runtime.engine_status),
        )
        snap_body = msgspec.json.encode({"type": "downloads-snapshot", "payload": snap})
        if force or snap_body != runtime.last_snap:
            await send_text(runtime, sockets, snap_body)
        if not force:
            runtime.last_snap = snap_body
        eng_body = msgspec.json.encode({"type": "engine-status", "payload": status})
        if force or eng_body != runtime.last_engine:
            await send_text(runtime, sockets, eng_body)
        if not force:
            runtime.last_engine = eng_body
        return snap


async def push_now(runtime: AppRuntime) -> None:
    if not runtime.ui_clients:
        return
    snap = await push_state(runtime, list(runtime.ui_clients))
    runtime.last_active = _has_running(snap)


async def stream_state(runtime: AppRuntime) -> None:
    loop = asyncio.get_running_loop()
    last_push = 0.0
    while True:
        timeout = (
            max(0.0, last_push + UPDATE_INTERVAL - loop.time()) if runtime.last_active else None
        )
        try:
            await asyncio.wait_for(runtime.changed.wait(), timeout=timeout)
        except TimeoutError:
            pass
        else:
            runtime.changed.clear()
        if not runtime.ui_clients:
            runtime.last_active = False
            continue
        if runtime.last_active and loop.time() - last_push < UPDATE_INTERVAL:
            continue
        try:
            snap = await push_state(runtime, list(runtime.ui_clients))
            runtime.last_active = _has_running(snap)
            last_push = loop.time()
        except Exception:
            log.exception("state stream failed")
            await asyncio.sleep(2.0)


def _allowed_origin(origin: str) -> bool:
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme == "chrome-extension":
        return True
    if parsed.scheme == "tauri":
        return parsed.netloc == "localhost"
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in (
        "127.0.0.1",
        "localhost",
        "tauri.localhost",
    )


async def accept_socket(socket: WebSocket) -> None:
    runtime: AppRuntime = socket.scope["app"].state.runtime
    token = (socket.query_params or {}).get("token", "")
    if not hmac.compare_digest(str(token).encode(), runtime.settings().api_token.encode()):
        # Accept before raising so Litestar emits WS close 4401 instead of HTTP 403 / 1006.
        await socket.accept()
        raise WebSocketDisconnect(detail="bad token", code=4401)
    origin = (socket.headers or {}).get("origin", "")
    if origin and not _allowed_origin(origin):
        await socket.accept()
        raise WebSocketDisconnect(detail="bad origin", code=4403)
    await socket.accept()
    runtime.ws_clients.add(socket)
    if socket.query_params.get("client") == "ui":
        runtime.ui_clients.add(socket)

        async def initial() -> None:
            snap = await push_state(runtime, [socket], force=True)
            runtime.last_active = _has_running(snap)

        runtime.spawn(initial())


async def drop_socket(socket: WebSocket) -> None:
    runtime: AppRuntime = socket.scope["app"].state.runtime
    runtime.ws_clients.discard(socket)
    runtime.ui_clients.discard(socket)
    requests = runtime.ws_requests.pop(socket, set())
    for req in requests:
        req.cancel()
    if requests:
        await asyncio.gather(*requests, return_exceptions=True)


# ---- RPC handlers ------------------------------------------------------------


async def _extract(runtime: AppRuntime, p: dict[str, Any]) -> Any:
    urls = p.get("urls") or []
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        raise ValueError("no urls")
    settings = runtime.settings()
    base = settings.to_extract_options(runtime.config.resolve_ffmpeg(settings.ffmpeg_path))
    incoming = msgspec.convert(p.get("options") or {}, ExtractOptions)
    merged = msgspec.to_builtins(base)
    for k, v in msgspec.to_builtins(incoming).items():
        if v is not None and v != [] and v != {}:
            merged[k] = v
    opts = msgspec.convert(merged, ExtractOptions)
    if p.get("referer"):
        opts.referer = str(p["referer"])
    return await runtime.extractor.extract_urls(opts, urls)


async def _refilter(runtime: AppRuntime, p: dict[str, Any]) -> Any:
    items = p.get("items") or []
    if not isinstance(items, list):
        raise TypeError("items must be a list")
    opts = msgspec.convert(p.get("options") or {}, ProbeFilterOptions)
    extractor = str(p.get("extractor") or "")
    return {"items": refilter_probe(items, extractor, opts)}


async def _get_settings(runtime: AppRuntime, _p: dict[str, Any]) -> AppSettings:
    return runtime.settings()


async def _default_settings(_runtime: AppRuntime, _p: dict[str, Any]) -> AppSettings:
    return AppSettings()


async def _thumb_token(runtime: AppRuntime, _p: dict[str, Any]) -> dict[str, str]:
    return {"token": thumb_token(runtime.settings().api_token)}


async def _save_settings(runtime: AppRuntime, p: dict[str, Any]) -> dict[str, bool]:
    raw = p.get("settings") or {}
    if not isinstance(raw, dict):
        raise RpcError(ErrorCode.BAD_REQUEST, "settings must be an object")
    try:
        updated = patch_settings(runtime.settings(), raw)
    except msgspec.ValidationError as exc:
        raise RpcError(ErrorCode.BAD_REQUEST, f"invalid setting: {exc}") from None
    try:
        await asyncio.to_thread(runtime.db.save_settings, updated)
    except sqlite3.Error as exc:
        raise RpcError(ErrorCode.BAD_REQUEST, str(exc)) from None
    runtime.set_settings(updated)
    await runtime.aria2.sync_settings(updated)
    await apply_torrent_settings(runtime.aria2, runtime.tasks.all(), updated)
    log.info("settings saved")
    return {"ok": True}


async def _regenerate_tokens(runtime: AppRuntime, _p: dict[str, Any]) -> AppSettings:
    updated = msgspec.structs.replace(runtime.settings(), api_token=generate_token())
    try:
        await asyncio.to_thread(runtime.db.save_settings, updated)
    except sqlite3.Error as exc:
        raise RpcError(ErrorCode.INTERNAL, str(exc)) from None
    runtime.set_settings(updated)
    return updated


async def _engine_status(runtime: AppRuntime, _p: dict[str, Any]) -> Any:
    return await asyncio.to_thread(runtime.engine_status)


async def _control(runtime: AppRuntime, p: dict[str, Any]) -> Any:
    res, err = await runtime.tasks.control(
        runtime.settings(), str(p.get("gid") or ""), str(p.get("action") or "")
    )
    if err is not None:
        raise RpcError(ErrorCode.BAD_REQUEST, err)
    await push_now(runtime)
    return res


async def _add_download(runtime: AppRuntime, p: dict[str, Any]) -> dict[str, str]:
    req = msgspec.convert(p.get("req") or {}, DownloadRequest)
    gid, err = await runtime.tasks.enqueue(runtime.settings(), req)
    if err is not None or gid is None:
        raise RpcError(ErrorCode.BAD_REQUEST, err or "could not enqueue download")
    await push_now(runtime)
    return {"gid": gid}


async def _check_name(runtime: AppRuntime, p: dict[str, Any]) -> Any:
    req = msgspec.convert(p.get("req") or {}, DownloadRequest)
    return await asyncio.to_thread(runtime.tasks.check_name_conflict, runtime.settings(), req)


def _log_ui_error(_runtime: AppRuntime, p: dict[str, Any]) -> dict[str, bool]:
    structlog.get_logger("ui").error(clean_text(str(p.get("message") or "")))
    return {"ok": True}


async def _push(runtime: AppRuntime, p: dict[str, Any]) -> dict[str, bool]:
    url = p.get("url")
    if not url:
        raise ValueError("no url")
    if not runtime.ui_clients:
        raise RpcError(ErrorCode.UNAVAILABLE, "Open DownloadAnything before sending a download")
    delivered = await send_json(
        runtime,
        runtime.ui_clients,
        {
            "type": "downloadanything-push",
            "payload": {
                "url": url,
                "referer": p.get("referer"),
                "title": p.get("title"),
                "thumbnail": p.get("thumbnail"),
                "contexts": p.get("contexts") or [],
                "download": p.get("download"),
            },
        },
    )
    if not delivered:
        raise RpcError(
            ErrorCode.UNAVAILABLE, "DownloadAnything disconnected before receiving the download"
        )
    return {"ok": True}


async def _ping(runtime: AppRuntime, _p: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "acceptsPush": bool(runtime.ui_clients),
        "engine": await asyncio.to_thread(runtime.engine_status),
    }


async def _inspect_torrent(runtime: AppRuntime, p: dict[str, Any]) -> dict[str, Any]:
    settings = runtime.settings()
    data = str(p.get("data") or "").strip()
    if not data:
        url = str(p.get("url") or "").strip()
        if not bt.is_torrent_url(url):
            raise ValueError("not a .torrent URL")
        raw_ctxs = p.get("contexts") or []
        from ..schema.wire import RequestContext

        ctxs = [msgspec.convert(c, RequestContext) for c in raw_ctxs if isinstance(c, dict)]
        headers = bt.torrent_headers(url, p.get("referer"), ctxs)
        raw = await asyncio.to_thread(
            bt.fetch_torrent, url, headers, verify=settings.check_certificate
        )
        data = base64.b64encode(raw).decode()
    await runtime.aria2.ensure_running(settings)
    info = await runtime.aria2.rpc.inspect_torrent(data)
    info["torrent"] = data
    return info


async def _set_torrent_files(runtime: AppRuntime, p: dict[str, Any]) -> dict[str, Any]:
    gid = str(p.get("gid") or "")
    task = runtime.tasks.get(gid)
    if task is None:
        raise RpcError(ErrorCode.NOT_FOUND, "task not found")
    files = list(task.torrent_files)
    if not files:
        raise RpcError(ErrorCode.CONFLICT, "torrent metadata not ready")
    valid = bt.valid_selection(p.get("indices") or [], files)
    if not valid:
        raise RpcError(ErrorCode.BAD_REQUEST, "no files selected")
    from ..download.naming import format_selection

    sel = format_selection(valid)
    await runtime.aria2.rpc.change_option(gid, {"select-file": sel})
    await runtime.tasks.launch(task, runtime.settings())
    return {"ok": True, "selectFile": sel}


async def _ytdlp_info(runtime: AppRuntime, _p: dict[str, Any]) -> YtDlpInfo:
    from yt_dlp.version import __version__ as ytdlp_version

    settings = runtime.settings()
    ffmpeg, a2 = await asyncio.gather(
        asyncio.to_thread(runtime.config.resolve_ffmpeg, settings.ffmpeg_path),
        asyncio.to_thread(runtime.aria2.status_dict, settings),
    )
    return YtDlpInfo(
        ffmpeg_available=ffmpeg is not None,
        ytdlp_path=f"yt-dlp {ytdlp_version} (in-process)",
        ffmpeg_path=ffmpeg,
        aria2_next_available=bool(a2["available"]),
        aria2_next_running=bool(a2["running"]),
        aria2_next_path=a2["binaryPath"],
        aria2_next_version=a2["version"],
        aria2_next_rpc_port=a2["rpcPort"],
    )


_METHODS = {
    "push": _push,
    "ping": _ping,
    "extract_media": _extract,
    "refilter_probe": _refilter,
    "get_app_settings": _get_settings,
    "default_app_settings": _default_settings,
    "thumb_token": _thumb_token,
    "save_app_settings": _save_settings,
    "regenerate_tokens": _regenerate_tokens,
    "engine_status": _engine_status,
    "download_control": _control,
    "add_download": _add_download,
    "check_download_name": _check_name,
    "inspect_torrent": _inspect_torrent,
    "set_torrent_files": _set_torrent_files,
    "ytdlp_info": _ytdlp_info,
    "log_ui_error": _log_ui_error,
}
_EXT_METHODS = frozenset({"push", "ping"})


async def handle_ws_message(socket: WebSocket, data: Any) -> dict[str, Any]:
    def fail(rid: Any, code: ErrorCode, message: str) -> dict[str, Any]:
        return {"id": rid, "error": msgspec.to_builtins(error_body(code, message))}

    if not isinstance(data, dict):
        return fail(None, ErrorCode.BAD_REQUEST, "bad frame")
    rid, method = data.get("id"), data.get("method")
    if not isinstance(method, str) or not method:
        return fail(rid, ErrorCode.BAD_REQUEST, "method must be a non-empty string")
    params = data.get("params", {}) or {}
    if not isinstance(params, dict):
        return fail(rid, ErrorCode.BAD_REQUEST, "params must be an object")
    fn = _METHODS.get(method)
    if fn is None:
        return fail(rid, ErrorCode.NOT_FOUND, f"unknown method {method!r}")
    is_ui = (getattr(socket, "query_params", None) or {}).get("client") == "ui"
    if method not in _EXT_METHODS and not is_ui:
        return fail(rid, ErrorCode.BAD_REQUEST, f"method {method!r} requires the UI client")
    runtime: AppRuntime = socket.scope["app"].state.runtime
    try:
        res = fn(runtime, params)
        if inspect.isawaitable(res):
            res = await res
    except RpcError as exc:
        log.warning("ws request rejected", method=method, code=str(exc.code), error=exc.message)
        return fail(rid, exc.code, exc.message)
    except Exception as exc:
        code = code_for(exc)
        if code is ErrorCode.INTERNAL:
            log.exception("ws method failed", method=method, req_id=rid)
            return fail(rid, code, "internal error")
        log.warning("ws request rejected", method=method, code=str(code), error=str(exc))
        return fail(rid, code, clean_text(str(exc)))
    return {"id": rid, "result": res}


async def dispatch_ws_message(socket: WebSocket, data: Any) -> None:
    runtime: AppRuntime = socket.scope["app"].state.runtime
    reqs = runtime.ws_requests.setdefault(socket, set())
    if len(reqs) >= MAX_WS_REQUESTS:
        rid = data.get("id") if isinstance(data, dict) else None
        await send_json(
            runtime,
            [socket],
            {
                "id": rid,
                "error": msgspec.to_builtins(
                    error_body(ErrorCode.UNAVAILABLE, "too many pending requests")
                ),
            },
        )
        return

    async def respond() -> None:
        result = await handle_ws_message(socket, data)
        await send_json(runtime, [socket], result)

    task = runtime.spawn(respond())
    reqs.add(task)
    task.add_done_callback(reqs.discard)


ws_route = websocket_listener(
    "/ws",
    connection_accept_handler=accept_socket,
    on_disconnect=drop_socket,
)(dispatch_ws_message)
