"""Structured logging via structlog (console + optional rotating file mirror)."""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import structlog

LOG_MAX_BYTES = 5_000_000
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def clean_text(text: str) -> str:
    """Strip ANSI escape sequences for logs and user-facing error text."""
    return _ANSI_RE.sub("", text)


def is_debug_enabled() -> bool:
    env_log = os.environ.get("DOWNLOADANYTHING_LOG", "").upper()
    env_debug = os.environ.get("DOWNLOADANYTHING_DEBUG", "").lower()
    return env_log == "DEBUG" or env_debug in ("1", "true", "yes")


class _YdlLogger:
    """Bridge yt-dlp output into structlog (`debug` maps to info for parity)."""

    _log = structlog.get_logger("downloadanything.ytdlp")

    def debug(self, msg: str) -> None:
        self._log.info(clean_text(str(msg)))

    def warning(self, msg: str) -> None:
        self._log.warning(clean_text(str(msg)))

    def error(self, msg: str) -> None:
        cleaned = clean_text(str(msg))
        if (
            "Unsupported URL" in cleaned
            or "No suitable extractor" in cleaned
            or "primarily used for piracy" in cleaned
        ):
            self._log.debug(cleaned)
        else:
            self._log.error(cleaned)


YDL_LOGGER = _YdlLogger()

_SHARED_PRE: list[Any] = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=False),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
]

_FOREIGN_PRE: list[Any] = [
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.stdlib.ExtraAdder(),
    structlog.processors.TimeStamper(fmt="iso", utc=False),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
]


def _formatter(*, colors: bool) -> structlog.stdlib.ProcessorFormatter:
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=_FOREIGN_PRE,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.dev.ConsoleRenderer(colors=colors),
        ],
    )


def init_log(log_path: Path | None) -> None:
    """Configure structlog and stdlib handlers once at process startup."""
    level = (
        logging.DEBUG
        if is_debug_enabled()
        else getattr(logging, os.environ.get("DOWNLOADANYTHING_LOG", "INFO").upper(), logging.INFO)
    )
    structlog.configure(
        processors=[*_SHARED_PRE, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.handlers.clear()

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(_formatter(colors=True))
    root.addHandler(console)

    logging.getLogger("websockets").setLevel(level if level <= logging.DEBUG else logging.WARNING)

    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                log_path,
                maxBytes=LOG_MAX_BYTES,
                backupCount=1,
                encoding="utf-8",
            )
            handler.setLevel(level)
            handler.setFormatter(_formatter(colors=False))
            root.addHandler(handler)
        except OSError as exc:
            logging.getLogger(__name__).warning("cannot open log file %s: %s", log_path, exc)
