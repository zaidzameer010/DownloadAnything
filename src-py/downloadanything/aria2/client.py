"""Async JSON-RPC 2.0 WebSocket client for aria2-next (runs on the main event loop)."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from typing import Any

import orjson
import structlog
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from ..schema.taxonomy import (
    DEFAULT_RPC_PORT,
    RPC_CLOSE_TIMEOUT_SECS,
    RPC_CONNECT_TIMEOUT_SECS,
    RPC_MAX_MESSAGE_BYTES,
    RPC_PING_INTERVAL_SECS,
    RPC_TIMEOUT_SECS,
)
from .options import format_rpc_options

log = structlog.get_logger(__name__)

_IDEMPOTENT = frozenset(
    {"aria2.getVersion", "aria2.tellStatus", "aria2.tellActive", "aria2.inspectTorrent"}
)


class Aria2Error(RuntimeError):
    def __init__(self, code: int, message: str, method: str = "") -> None:
        self.code = code
        self.rpc_message = message
        self.method = method
        super().__init__(f"{method}: {message} (code {code})" if method else message)


class RpcDisconnected(ConnectionError):
    pass


class AsyncRpcClient:
    """Single-connection multiplexed JSON-RPC 2.0 client."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_RPC_PORT,
        secret: str = "",
        timeout: float = RPC_TIMEOUT_SECS,
    ) -> None:
        self.host = host
        self.port = port
        self.secret = secret
        self.timeout = timeout
        self._ws: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._pending: dict[int, tuple[asyncio.Future[Any], str]] = {}
        self._id_seq = itertools.count(1)
        self._closed = False

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/jsonrpc"

    @property
    def connected(self) -> bool:
        return self._ws is not None

    async def configure(self, port: int, secret: str) -> None:
        if self.port == port and self.secret == secret:
            return
        await self.close()
        self.port = port
        self.secret = secret
        self._closed = False

    def reopen(self) -> None:
        self._closed = False

    async def connect(self) -> ClientConnection:
        if self._closed:
            raise RpcDisconnected("aria2-next RPC client closed")
        if self._ws is not None:
            return self._ws
        async with self._connect_lock:
            if self._ws is not None:
                return self._ws
            ws = await connect(
                self.ws_url,
                open_timeout=min(self.timeout, RPC_CONNECT_TIMEOUT_SECS),
                close_timeout=RPC_CLOSE_TIMEOUT_SECS,
                max_size=RPC_MAX_MESSAGE_BYTES,
                ping_interval=RPC_PING_INTERVAL_SECS,
                ping_timeout=RPC_PING_INTERVAL_SECS,
                compression=None,
            )
            self._ws = ws
            self._reader = asyncio.create_task(self._reader_loop(ws), name="aria2-ws-reader")
            return ws

    async def _reader_loop(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                try:
                    msg = orjson.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict) and (rid := msg.get("id")) is not None:
                    self._resolve(rid, msg)
        except asyncio.CancelledError:
            raise
        except (ConnectionClosed, OSError, WebSocketException) as exc:
            log.debug("aria2-next ws closed", error=str(exc))
        finally:
            if self._ws is ws:
                self._ws = None
                self._reader = None
                self._fail_pending(RpcDisconnected("aria2-next WebSocket closed"))

    def _resolve(self, rid: Any, msg: dict[str, Any]) -> None:
        try:
            key = int(rid)
        except TypeError, ValueError:
            return
        slot = self._pending.pop(key, None)
        if slot is None:
            return
        fut, method = slot
        if fut.done():
            return
        err = msg.get("error")
        if isinstance(err, dict):
            fut.set_exception(
                Aria2Error(
                    int(err.get("code") or 1), str(err.get("message") or "RPC error"), method
                )
            )
        else:
            fut.set_result(msg.get("result"))

    def _fail_pending(self, exc: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut, _ in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _auth_params(self, params: list[Any] | None) -> list[Any]:
        args = list(params) if params else []
        return [f"token:{self.secret}", *args] if self.secret else args

    async def call(
        self,
        method: str,
        params: list[Any] | None = None,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Any:
        wait = self.timeout if timeout is None else timeout
        attempts = 2 if method in _IDEMPOTENT else 1
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                ws = await self.connect()
            except (OSError, TimeoutError, WebSocketException, RpcDisconnected) as exc:
                last = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05)
                    continue
                raise
            rid = next(self._id_seq)
            fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self._pending[rid] = (fut, method)
            payload = orjson.dumps(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": self._auth_params(params)}
            )
            try:
                await ws.send(payload)
            except (OSError, WebSocketException) as exc:
                self._pending.pop(rid, None)
                if self._ws is ws:
                    self._ws = None
                with contextlib.suppress(Exception):
                    await ws.close()
                last = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05)
                    continue
                raise RpcDisconnected(f"aria2-next RPC {method} send failed: {exc}") from exc
            try:
                async with asyncio.timeout(wait):
                    return await fut
            except TimeoutError:
                self._pending.pop(rid, None)
                raise TimeoutError(f"aria2-next RPC {method} timed out after {wait}s") from None
            except RpcDisconnected as exc:
                last = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05)
                    continue
                raise
        raise last or RpcDisconnected(f"aria2-next RPC {method} failed")

    async def close(self) -> None:
        self._closed = True
        ws, reader = self._ws, self._reader
        self._ws = None
        self._reader = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        self._fail_pending(RpcDisconnected("aria2-next RPC client closed"))

    # ---- typed RPC helpers ---------------------------------------------------

    async def get_version(self, *, timeout: float = 3.0) -> dict[str, Any]:  # noqa: ASYNC109
        res = await self.call("aria2.getVersion", [], timeout=timeout)
        return res if isinstance(res, dict) else {}

    async def tell_active(self, keys: list[str]) -> list[dict[str, Any]]:
        res = await self.call("aria2.tellActive", [keys])
        return [item for item in res if isinstance(item, dict)] if isinstance(res, list) else []

    async def tell_status(
        self,
        gid: str,
        keys: list[str] | None = None,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        params: list[Any] = [gid, keys] if keys else [gid]
        res = await self.call("aria2.tellStatus", params, timeout=timeout)
        return res if isinstance(res, dict) else {}

    async def add_uri(self, uris: list[str], options: dict[str, Any] | None = None) -> str:
        return str(await self.call("aria2.addUri", [uris, format_rpc_options(options)]))

    async def add_torrent(
        self, torrent_b64: str, uris: list[str] | None = None, options: dict[str, Any] | None = None
    ) -> str:
        return str(
            await self.call(
                "aria2.addTorrent", [torrent_b64, list(uris or ()), format_rpc_options(options)]
            )
        )

    async def inspect_torrent(self, torrent_b64: str) -> dict[str, Any]:
        res = await self.call("aria2.inspectTorrent", [torrent_b64])
        return res if isinstance(res, dict) else {}

    async def change_option(self, gid: str, options: dict[str, Any]) -> str:
        return str(await self.call("aria2.changeOption", [gid, format_rpc_options(options)]))

    async def change_global_option(self, options: dict[str, Any]) -> str:
        return str(await self.call("aria2.changeGlobalOption", [format_rpc_options(options)]))

    async def pause(self, gid: str, *, force: bool = False) -> str:
        return str(await self.call("aria2.forcePause" if force else "aria2.pause", [gid]))

    async def unpause(self, gid: str) -> str:
        return str(await self.call("aria2.unpause", [gid]))

    async def remove(self, gid: str, *, force: bool = False) -> str:
        return str(await self.call("aria2.forceRemove" if force else "aria2.remove", [gid]))

    async def remove_download_result(self, gid: str) -> str:
        return str(await self.call("aria2.removeDownloadResult", [gid]))

    async def purge_download_result(self) -> str:
        return str(await self.call("aria2.purgeDownloadResult", []))

    async def retry_media(self, gid: str, options: dict[str, Any] | None = None) -> str:
        params: list[Any] = [gid, format_rpc_options(options)] if options else [gid]
        return str(await self.call("aria2.retryMedia", params))

    async def evict(self, gid: str, *, settle: float = 2.0) -> None:
        with contextlib.suppress(Aria2Error):
            await self.remove(gid, force=True)
        deadline = asyncio.get_running_loop().time() + settle
        while True:
            try:
                st = await self.tell_status(gid, ["status"], timeout=3.0)
            except Aria2Error:
                break
            if (
                st.get("status") in ("removed", "complete", "error")
                or asyncio.get_running_loop().time() >= deadline
            ):
                break
            await asyncio.sleep(0.05)
        with contextlib.suppress(Aria2Error):
            await self.remove_download_result(gid)

    async def shutdown(self, *, force: bool = False) -> str:
        return str(
            await self.call("aria2.forceShutdown" if force else "aria2.shutdown", [], timeout=3.0)
        )
