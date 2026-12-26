"""CLI entry point — `python -m downloadanything`."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from .config import AppConfig
from .log import is_debug_enabled
from .server.app import create_app


def acquire_instance_lock(lock_path: Path) -> int:
    """Hold an exclusive non-blocking process lock so only one backend runs."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit("DownloadAnything backend is already running") from None
    return fd


def main() -> None:
    cfg = AppConfig.from_env()
    _lock = acquire_instance_lock(cfg.lock_path)
    app = create_app(cfg)
    port = app.state.runtime.port
    log_level = (
        "debug" if is_debug_enabled() else os.environ.get("DOWNLOADANYTHING_LOG", "info").lower()
    )
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level=log_level,
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
