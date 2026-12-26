"""yt-dlp extraction engine: params, scoped transport, probe, and error classification."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import re
from collections.abc import Generator
from typing import Any

import structlog
from cachebox import TTLCache
from yt_dlp import YoutubeDL
from yt_dlp.extractor import gen_extractor_classes
from yt_dlp.extractor.generic import GenericIE
from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import UnsupportedError

from ..log import YDL_LOGGER, clean_text
from ..media.classify import is_media_url, is_stream_format
from ..media.rank import (
    finalize_links,
    media_item,
    merge_probe_metadata,
    order_alternative_items,
    playlist_info,
    public_format_rows,
)
from ..net import (
    CookieJarStore,
    apply_headers,
    host_of,
    impersonate_target,
    replay_context_headers,
    seed_cookies,
)
from ..schema.taxonomy import (
    CODE_FAIL,
    CODE_NO_MEDIA,
    DEFAULT_ACCEPT_LANG,
    DEFAULT_UA,
    IMPERSONATE,
    ORIG_AUDIO,
)
from ..schema.wire import ExtractOptions
from .cache import ProbeCache
from .meta import MediaProber, filename_title, looks_like_filename

log = structlog.get_logger(__name__)


@functools.cache
def _extractors() -> tuple[Any, ...]:
    return tuple(gen_extractor_classes())


def youtube_client_args(player_client: str | None) -> list[str]:
    """Combine explicit YouTube player_client with default pool (excluding broken web_embedded)."""
    pick = player_client if player_client and player_client != "default" else "default"
    clients = [pick]
    if pick != "default":
        clients.append("default")
    if "web_embedded" not in clients:
        clients.append("-web_embedded")
    return clients


def apply_common_ydl_opts(
    params: dict[str, Any],
    check_certificate: bool | None,
    player_client: str | None,
) -> None:
    """Apply shared cert, logger, YouTube client, and curl_cffi impersonation options."""
    if check_certificate is False:
        params["nocheckcertificate"] = True
    params["noprogress"] = True
    params["logger"] = YDL_LOGGER
    args = params.setdefault("extractor_args", {})
    args["youtube"] = {
        "player_client": youtube_client_args(player_client),
        # shortcut: "tv" JS avoids addOnDisposeCallback crash (yt-dlp#18123); drop once fixed.
        "player_js_variant": ["tv"],
    }
    if target := impersonate_target():
        params["impersonate"] = target
        args["generic"] = {"impersonate": [IMPERSONATE]}


def build_probe_params(
    opts: ExtractOptions, url: str
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Build yt-dlp extraction params and host-scoped cookie seeds (never in http_headers)."""
    headers: dict[str, str] = {
        "User-Agent": opts.user_agent or DEFAULT_UA,
        "Accept-Language": DEFAULT_ACCEPT_LANG,
    }
    if opts.referer:
        headers["Referer"] = opts.referer
    cookies = replay_context_headers(
        headers,
        opts.contexts,
        url,
        collect_cookies=True,
        ua_from_ctx=not opts.user_agent,
        custom=is_media_url(url),
    )
    timeout = opts.timeout_secs if opts.timeout_secs is not None else 30
    retries = opts.retries if opts.retries is not None else 3
    params: dict[str, Any] = {
        "quiet": False,
        "http_headers": headers,
        "socket_timeout": timeout,
        "retries": retries,
        "extractor_retries": retries,
        "ignore_no_formats_error": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
    }
    if not opts.playlist:
        params["noplaylist"] = True
    if opts.proxy:
        params["proxy"] = opts.proxy
    if opts.max_items:
        params["playlistend"] = opts.max_items
    if opts.rate_limit_rps:
        params["sleep_interval_requests"] = 1.0 / opts.rate_limit_rps
    apply_common_ydl_opts(params, opts.check_certificate, opts.player_client)
    return params, cookies


@contextlib.contextmanager
def scoped_ydl(
    opts: ExtractOptions,
    url: str,
    cookies: CookieJarStore,
    *,
    headers: dict[str, str] | None = None,
    direct_only: bool = False,
    params_override: dict[str, Any] | None = None,
) -> Generator[YoutubeDL]:
    """Open a YoutubeDL instance with copied browser cookies and host-scoped captured seeds."""
    params, seeds = build_probe_params(opts, url)
    if params_override:
        params.update(params_override)
    ydl_ctx = YoutubeDL(params, auto_init=False) if direct_only else YoutubeDL(params)
    if direct_only:
        ydl_ctx.add_info_extractor(GenericIE())
    with ydl_ctx as ydl:
        if headers:
            apply_headers(ydl, headers)
        cookies.copy_into(opts, ydl)
        if seeds:
            seed_cookies(ydl, seeds)
        yield ydl


def clean_error(exc: BaseException) -> str:
    msg = str(exc)
    msg = re.sub(r"^\[.*?\]\s*", "", msg)
    return clean_text(msg.removeprefix("ERROR: ").strip())


def is_unsupported_error(exc: BaseException) -> bool:
    if isinstance(exc, UnsupportedError):
        return True
    msg = str(exc)
    return (
        "Unsupported URL" in msg
        or "No suitable extractor" in msg
        or "primarily used for piracy" in msg
    )


def is_extractor_bug(exc: BaseException) -> bool:
    """True for upstream extractor crashes (excludes transport/OS errors)."""
    if "please report this issue" not in str(exc):
        return False
    if "Unable to download webpage" in str(exc):
        return False
    return not any(
        isinstance(cause, (TransportError, OSError))
        for cause in (getattr(exc, "cause", None), exc.__cause__)
    )


class YtdlpExtractor:
    """Instance-owned yt-dlp extractor with dedicated/broken host caches."""

    def __init__(
        self,
        cookies: CookieJarStore,
        cache: ProbeCache,
        prober: MediaProber,
    ) -> None:
        self._cookies = cookies
        self._cache = cache
        self._prober = prober
        self._broken: TTLCache[str, bool] = TTLCache(1024, 1800)
        self._dedicated: TTLCache[str, str] = TTLCache(4096, 1800)

    def _ie_key(self, url: str) -> str:
        if (hit := self._dedicated.get(url)) is not None:
            return hit
        key = ""
        for ie in _extractors():
            if ie.suitable(url):
                key = ie.ie_key()
                break
        self._dedicated.insert(url, key)
        return key

    def has_dedicated(self, url: str) -> bool:
        return self._ie_key(url) not in ("", "Generic", "KnownPiracy")

    def is_broken(self, url: str) -> bool:
        host = host_of(url)
        return bool(host and self._broken.get(host))

    def mark_broken(self, url: str) -> None:
        if host := host_of(url):
            self._broken.insert(host, True)

    def _extract_blocking(
        self,
        opts: ExtractOptions,
        url: str,
        *,
        probe: bool,
        headers: dict[str, str] | None,
        fast_fallback: bool,
    ) -> tuple[dict[str, Any], Any]:
        overrides: dict[str, Any] | None = None
        if probe or fast_fallback:
            base_params, _ = build_probe_params(opts, url)
            overrides = {
                "retries": min(int(base_params["retries"] or 0), 1),
                "extractor_retries": min(int(base_params["extractor_retries"] or 0), 1),
                "socket_timeout": min(int(base_params["socket_timeout"] or 0), 15),
            }
        direct_only = is_media_url(url) and not self.has_dedicated(url)
        with scoped_ydl(
            opts,
            url,
            self._cookies,
            headers=headers,
            direct_only=direct_only,
            params_override=overrides,
        ) as ydl:
            info = ydl.extract_info(url, download=False)
            return ydl.sanitize_info(info), ydl.build_format_selector(f"{ORIG_AUDIO}/ba")

    async def extract(
        self,
        opts: ExtractOptions,
        url: str,
        *,
        probe: bool = False,
        headers: dict[str, str] | None = None,
        fallback: bool = False,
        enrich_streams: Any = None,
    ) -> dict[str, Any]:
        """Run one yt-dlp extraction pass and shape camelCase probe results."""
        fast_fallback = fallback and not self.has_dedicated(url)
        if (
            fast_fallback
            and not is_media_url(url)
            and await asyncio.to_thread(self._ie_key, url) == "KnownPiracy"
        ):
            log.debug("yt-dlp piracy stub — skipping fallback", url=url)
            return {
                "input": url,
                "items": [],
                "error": "no media found on page",
                "errorCode": CODE_NO_MEDIA,
            }
        try:
            info, pick = await asyncio.to_thread(
                self._extract_blocking,
                opts,
                url,
                probe=probe,
                headers=headers,
                fast_fallback=fast_fallback,
            )
        except Exception as exc:
            bug = is_extractor_bug(exc)
            unsupported = is_unsupported_error(exc)
            if bug:
                self.mark_broken(url)
            if fallback and unsupported:
                log.debug("no yt-dlp extractor for url — falling back", url=url)
                return {
                    "input": url,
                    "items": [],
                    "error": "no media found on page",
                    "errorCode": CODE_NO_MEDIA,
                }
            if fallback:
                log.warning("extractor failed — falling back", url=url, error=clean_error(exc))
            else:
                emit = log.warning if probe or bug else log.error
                emit(
                    "extract failed",
                    url=url,
                    error=clean_error(exc),
                    exc_info=not probe and not bug and not unsupported,
                )
            return {
                "input": url,
                "items": [],
                "error": clean_error(exc),
                "errorCode": CODE_FAIL,
            }
        if not info:
            return {
                "input": url,
                "items": [],
                "error": "no media found on page",
                "errorCode": CODE_NO_MEDIA,
            }

        entries = (
            list(info["entries"])
            if info.get("_type") == "playlist" and info.get("entries") is not None
            else None
        )
        direct_media = is_media_url(url) and not self.has_dedicated(url)
        sources = entries if entries else [info]
        pairs = [
            (e, it)
            for e in sources
            if e and (it := media_item(e, opts.referer, pick, drop_junk=not direct_media))
        ]
        if opts.max_items:
            pairs = pairs[: opts.max_items]
        if headers:
            info["http_headers"] = {**(info.get("http_headers") or {}), **headers}
            for entry, _ in pairs:
                entry["http_headers"] = {**(entry.get("http_headers") or {}), **headers}
        items = [it for _, it in pairs]

        enrich_error: str | None = None
        if not probe and enrich_streams is not None:
            stream_sources = [
                src
                for src in sources
                if src and any(is_stream_format(fmt) for fmt in src.get("formats") or ())
            ]
            if stream_sources:
                try:
                    for src in stream_sources:
                        items, err = await enrich_streams(opts, src, items)
                        enrich_error = enrich_error or err
                except Exception:
                    log.debug("stream page enrichment failed", url=url, exc_info=True)

        if not probe:
            if is_media_url(url) and len(items) == 1:
                await asyncio.to_thread(self._prober.enrich_item, opts, items[0])
            direct_rows = [
                fmt
                for it in items
                if not it.get("stream")
                for fmt in it.get("formats") or ()
                if fmt.get("kind") in ("progressive", "audio")
                and (fmt.get("probedSize") is None or not fmt.get("codecs"))
            ]
            if direct_rows:
                await self._prober.probe_direct_files(direct_rows, opts)
                reranked: list[dict[str, Any]] = []
                for item in items:
                    merge_probe_metadata(item.get("sourceFormats") or [], item.get("formats") or [])
                    item["sourceFormats"] = public_format_rows(item.get("sourceFormats") or [])
                    if item.get("stream"):
                        reranked.append(item)
                        continue
                    formats = finalize_links(
                        item.get("formats") or [],
                        item.get("durationSecs"),
                        drop_anonymous=False,
                        drop_junk=not direct_media,
                    )
                    if formats:
                        item["formats"] = formats
                        reranked.append(item)
                    elif item.get("sourceFormats"):
                        item["formats"] = []
                        reranked.append(item)
                items = order_alternative_items(reranked)
            for item in items:
                for fmt in item["formats"]:
                    filename = fmt.pop("_filename", None)
                    if filename and (
                        not item.get("title")
                        or looks_like_filename(str(item["title"]), str(fmt.get("url") or ""))
                    ):
                        item["title"] = filename_title(filename) or filename

        ie = (info.get("extractor_key") or info.get("extractor") or "").lower()
        page: dict[str, Any] = {
            "input": url,
            "extractor": "yt-dlp:generic" if ie == "generic" else "yt-dlp",
            "items": items,
        }
        if info.get("webpage_url"):
            page["finalUrl"] = info["webpage_url"]
        if entries is not None:
            page["playlist"] = playlist_info(info, entries)
        if items or entries is not None:
            self._cache.register_info(opts, url, info, pairs)
        if not items and entries is None:
            page["error"] = enrich_error or "no media found on page"
            page["errorCode"] = CODE_NO_MEDIA
        log.info(
            "extract complete",
            url=url,
            items=len(items),
            formats=sum(len(i["formats"]) for i in items),
            error=page.get("error"),
        )
        return page
