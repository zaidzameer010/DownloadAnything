"""aria2-next daemon process lifecycle and resume-store helpers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import secrets
import socket
import sqlite3
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from ..config import AppConfig
from ..schema.taxonomy import DAEMON_START_TIMEOUT_SECS, DEFAULT_RPC_PORT
from ..schema.wire import AppSettings
from .client import Aria2Error, AsyncRpcClient, RpcDisconnected
from .options import global_options

log = structlog.get_logger(__name__)

STATUS_KEYS = [
    "gid",
    "status",
    "files",
    "completedLength",
    "totalLength",
    "downloadSpeed",
    "errorCode",
    "errorMessage",
]


@dataclass(slots=True)
class LegOutcome:
    ok: bool
    path: str = ""
    error: str = ""
    status: str = ""
    error_code: int = 0
    cancelled: bool = False


@dataclass(slots=True)
class Progress:
    gid: str
    status: str = ""
    completed: int = 0
    total: int = 0
    speed: float = 0.0
    files: list[dict[str, Any]] = field(default_factory=list)
    error_code: int = 0
    error_message: str = ""
    media: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_status(cls, st: dict[str, Any]) -> Progress:
        files = st.get("files")
        media = st.get("media")
        return cls(
            gid=str(st.get("gid") or ""),
            status=str(st.get("status") or ""),
            completed=int(st.get("completedLength") or 0),
            total=int(st.get("totalLength") or 0),
            speed=float(st.get("downloadSpeed") or 0.0),
            files=[f for f in files if isinstance(f, dict)] if isinstance(files, list) else [],
            error_code=int(st.get("errorCode") or 0),
            error_message=str(st.get("errorMessage") or ""),
            media=dict(media) if isinstance(media, dict) else {},
        )


def derive_leg_gid(task_gid: str, leg_name: str) -> str:
    digest = hashlib.blake2b(f"{task_gid}:{leg_name}".encode(), digest_size=8).hexdigest()
    return digest if digest != "0" * 16 else "0000000000000001"


def media_leg_gid(
    task_gid: str,
    video_track_id: str | None,
    audio_track_ids: list[str],
    subtitle_track_ids: list[str],
    container: str,
) -> str:
    key = "|".join(
        [
            (container or "mp4").lower(),
            video_track_id or "",
            ",".join(sorted(audio_track_ids)),
            ",".join(sorted(subtitle_track_ids)),
        ]
    )
    return derive_leg_gid(task_gid, f"media-{key}")


def _contiguous_prefix(path: str) -> int:
    if not hasattr(os, "SEEK_DATA"):
        return 0
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return 0
    try:
        size = os.fstat(fd).st_size
        if os.lseek(fd, 0, os.SEEK_DATA) != 0:
            return 0
        hole = os.lseek(fd, 0, os.SEEK_HOLE)
    except OSError:
        return 0
    else:
        return hole if 0 < hole < size else 0
    finally:
        os.close(fd)


class ResumeStore:
    """Read-only view of aria2-next's `<state-dir>/stream/state.db`."""

    def __init__(self, state_dir: Path) -> None:
        self._db_path = state_dir / "stream" / "state.db"

    def ranges(self, gid: str) -> list[tuple[int, int]] | None:
        if not self._db_path.is_file():
            return None
        try:
            con = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=1.0)
        except sqlite3.Error:
            return None
        try:
            row = con.execute(
                "SELECT completed_ranges FROM downloads WHERE gid = ?", (gid,)
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            con.close()
        if not row:
            return None
        out: list[tuple[int, int]] = []
        for part in str(row[0] or "").split(","):
            a_s, _, b_s = part.strip().partition("-")
            try:
                a, b = int(a_s), int(b_s)
            except ValueError:
                continue
            if b > a >= 0:
                out.append((a, b))
        return out

    def truncate_partial(self, gid: str, path: str) -> int:
        if not os.path.isfile(path):
            return 0
        ranges = self.ranges(gid)
        if ranges is not None:
            end = 0
            for start, stop in sorted(ranges):
                if start > end:
                    break
                end = max(end, stop)
            prefix = end
        else:
            prefix = _contiguous_prefix(path)
        size = os.path.getsize(path)
        if prefix < size:
            with contextlib.suppress(OSError):
                os.truncate(path, prefix)
        return min(prefix, size)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
        else:
            return True


def _pick_port(preferred: int) -> int:
    if 1024 <= preferred <= 65535 and _port_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Aria2Daemon:
    """Supervises one persistent aria2-next JSON-RPC daemon tied to this PID."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self.state_root = config.aria2_state_dir
        self.rpc = AsyncRpcClient()
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = asyncio.Lock()
        self.binary_path: str | None = None
        self.version: str | None = None
        self.rpc_port: int = DEFAULT_RPC_PORT

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def ensure_running(self, s: AppSettings) -> AsyncRpcClient:
        async with self._lock:
            binary = self._config.resolve_aria2(s.aria2_next_path)
            if binary is None:
                raise RuntimeError("aria2-next binary not configured or not found")
            if self.is_running and self.binary_path == binary:
                self.rpc.reopen()
                return self.rpc
            if self.is_running:
                await self._stop_locked()
            self.state_root.mkdir(parents=True, exist_ok=True)
            port = _pick_port(s.aria2_rpc_port or DEFAULT_RPC_PORT)
            secret = secrets.token_hex(16)
            cmd = [
                binary,
                "--enable-rpc=true",
                "--rpc-listen-all=false",
                f"--rpc-listen-port={port}",
                f"--rpc-secret={secret}",
                "--rpc-max-request-size=64M",
                f"--stop-with-process={os.getpid()}",
                f"--state-dir={self.state_root}",
                *(f"--{k}={v}" for k, v in global_options(s).items()),
            ]

            def _spawn() -> subprocess.Popen[bytes]:
                return subprocess.Popen(  # noqa: S603
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=False,
                )

            proc = await asyncio.to_thread(_spawn)
            self._proc = proc
            self.binary_path = binary
            self.rpc_port = port
            await self.rpc.configure(port, secret)
            deadline = asyncio.get_running_loop().time() + DAEMON_START_TIMEOUT_SECS
            while asyncio.get_running_loop().time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"aria2-next exited with code {proc.returncode}")
                try:
                    info = await self.rpc.get_version(timeout=1.0)
                except OSError, TimeoutError, Aria2Error, RpcDisconnected:
                    await asyncio.sleep(0.08)
                else:
                    self.version = str(info.get("version") or "") or None
                    log.info("aria2-next started", port=port, version=self.version)
                    return self.rpc
            await self._stop_locked()
            raise RuntimeError("aria2-next daemon failed to answer RPC in time")

    async def sync_settings(self, s: AppSettings) -> None:
        if not self.is_running:
            return
        try:
            await self.rpc.change_global_option(global_options(s))
        except Exception as exc:
            log.warning("aria2-next global option sync failed", error=str(exc))

    async def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                await self.rpc.shutdown(force=False)
            with contextlib.suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(proc.wait, 3.0)
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(proc.wait, 2.0)
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(proc.wait, 1.0)
        await self.rpc.close()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()
