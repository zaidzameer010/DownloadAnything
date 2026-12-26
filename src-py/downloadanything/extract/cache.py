"""Instance-owned probe result cache, replay info cache, and durable task probe.json."""

from __future__ import annotations

import contextlib
import os
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import msgspec
import orjson
import structlog
from cachebox import LRUCache, TTLCache

from ..config import AppConfig
from ..net import host_of
from ..schema.wire import ExtractOptions

log = structlog.get_logger(__name__)

PROBE_TTL_SECS = 120
PROBE_RESULT_SIZE = 512
PROBE_INFO_SIZE = 4096
PROBE_FILE = "probe.json"
PROBE_VERSION = 2


def context_key(opts: ExtractOptions) -> tuple[Any, ...]:
    """Host-scoped header fingerprint (ignores churning URL path/query tokens)."""
    return tuple(
        (host_of(ctx.url), tuple(sorted((h.name.lower(), h.value) for h in ctx.headers)))
        for ctx in opts.contexts
    )


def session_key(opts: ExtractOptions) -> tuple[Any, ...]:
    """Cookie-by-host identity so login changes invalidate cached results."""
    return tuple(
        sorted(
            {
                (host_of(ctx.url), h.value)
                for ctx in opts.contexts
                for h in ctx.headers
                if h.name.lower() == "cookie"
            }
        )
    )


def options_key(opts: ExtractOptions) -> tuple[Any, ...]:
    """Result-cache identity: only fields that affect extracted media."""
    return (
        opts.cookies_file,
        opts.cookies_browser,
        opts.referer,
        opts.user_agent,
        opts.proxy,
        opts.max_items,
        opts.player_client,
        opts.check_certificate,
        bool(opts.playlist),
        session_key(opts),
    )


def info_signature(opts: ExtractOptions) -> tuple[Any, ...]:
    """Replay-info identity shared between extraction and download start."""
    return (
        opts.cookies_file,
        opts.cookies_browser,
        opts.proxy,
        opts.user_agent,
        opts.player_client,
        opts.check_certificate,
        bool(opts.playlist),
        context_key(opts),
    )


def _download_payload(info: dict[str, Any]) -> dict[str, Any]:
    """Strip YouTube's massive `automatic_captions` map before caching."""
    if "automatic_captions" not in info:
        return info
    payload = dict(info)
    payload.pop("automatic_captions", None)
    return payload


class ProbeCache:
    """Owns both in-memory probe caches and per-task durable `probe.json` files."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._results: TTLCache[tuple[Any, ...], dict[str, Any]] = TTLCache(
            PROBE_RESULT_SIZE, PROBE_TTL_SECS
        )
        self._infos: LRUCache[tuple[Any, ...], dict[str, Any]] = LRUCache(PROBE_INFO_SIZE)
        self._aliases: LRUCache[tuple[Any, ...], tuple[tuple[Any, ...], ...]] = LRUCache(
            PROBE_INFO_SIZE
        )

    def clear(self) -> None:
        self._results.clear()
        self._infos.clear()
        self._aliases.clear()

    def get_result(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        return self._results.get(key)

    def put_result(self, key: tuple[Any, ...], page: dict[str, Any]) -> None:
        self._results.insert(key, page)

    def register_info(
        self,
        opts: ExtractOptions,
        raw: str,
        info: dict[str, Any],
        pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    ) -> None:
        sig = info_signature(opts)
        groups: dict[int, tuple[dict[str, Any], list[Any]]] = {}
        payloads: dict[int, dict[str, Any]] = {}

        def payload_for(entry: dict[str, Any]) -> dict[str, Any]:
            key = id(entry)
            if key not in payloads:
                payloads[key] = _download_payload(entry)
            return payloads[key]

        def add(entry: dict[str, Any], urls: Iterable[Any]) -> None:
            groups.setdefault(id(entry), (entry, []))[1].extend(urls)

        for entry, _ in pairs:
            add(payload_for(entry), (entry.get("webpage_url"), entry.get("original_url")))
        add(payload_for(info), (raw, info.get("webpage_url"), info.get("original_url")))

        for entry, urls in groups.values():
            keys = tuple(dict.fromkeys((u, sig) for u in urls if u))
            for key in keys:
                self._infos.insert(key, entry)
                self._aliases.insert(key, keys)

    def get_info(self, opts: ExtractOptions, url: str) -> dict[str, Any] | None:
        """Return a private copy of the cached info dict (msgspec round-trip)."""
        key = (url, info_signature(opts))
        hit = self._infos.get(key)
        if not isinstance(hit, dict):
            return None
        try:
            return orjson.loads(orjson.dumps(hit))
        except TypeError:
            self.drop_info(opts, url)
            return None

    def drop_info(self, opts: ExtractOptions, url: str) -> None:
        key = (url, info_signature(opts))
        for alias in self._aliases.pop(key, None) or (key,):
            self._infos.pop(alias, None)
            self._aliases.pop(alias, None)

    def task_path(self, gid: str) -> Path:
        return self._config.task_tmp_dir(gid) / PROBE_FILE

    def write_task(self, gid: str, info: dict[str, Any]) -> None:
        path = self.task_path(gid)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = orjson.dumps(
            {
                "version": PROBE_VERSION,
                "savedAt": int(time.time()),
                "info": _download_payload(info),
            }
        )
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".probe-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def read_task(self, gid: str) -> dict[str, Any] | None:
        path = self.task_path(gid)
        if not path.is_file():
            return None
        try:
            doc = orjson.loads(path.read_bytes())
        except OSError, ValueError:
            return None
        if not isinstance(doc, dict) or doc.get("version") != PROBE_VERSION:
            return None
        info = doc.get("info")
        return info if isinstance(info, dict) else None

    def seed_task(
        self,
        gid: str,
        opts: ExtractOptions,
        urls: Iterable[str],
        *,
        playlist: bool = False,
    ) -> bool:
        variants = (msgspec.structs.replace(opts, playlist=True), opts) if playlist else (opts,)
        for variant in variants:
            for url in urls:
                if not url:
                    continue
                if info := self.get_info(variant, url):
                    self.write_task(gid, info)
                    return True
        return False
