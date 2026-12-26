"""ExtractorService: routes URLs across stream, yt-dlp, custom, and sniffed paths."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import msgspec
import structlog

from ..config import AppConfig
from ..log import clean_text
from ..media.classify import is_image_url, is_media_url, is_stream_format
from ..media.rank import (
    finalize_links,
    has_media,
    is_below_floor,
    public_format_rows,
    sort_stream_tracks,
)
from ..net import CookieJarStore
from ..schema.taxonomy import CODE_FAIL, CODE_NO_MEDIA
from ..schema.wire import ExtractOptions, ProbeFilterOptions, StreamTrack, TrackKind
from .cache import ProbeCache, options_key
from .discover import PageDiscoverer
from .meta import MediaProber
from .ytdlp import YtdlpExtractor

log = structlog.get_logger(__name__)


def _page_rank(page: dict[str, Any] | None) -> tuple[int, int, int]:
    items = (page or {}).get("items") or []
    streamed = sum(1 for item in items if item.get("stream"))
    rows = sum(len(item.get("formats") or []) for item in items)
    max_height = 0
    for item in items:
        for fmt in item.get("formats") or ():
            max_height = max(max_height, int((fmt.get("quality") or {}).get("height") or 0))
        if isinstance(stream := item.get("stream"), dict):
            for track in stream.get("tracks") or ():
                if isinstance(track, dict):
                    max_height = max(max_height, int(track.get("height") or 0))
    return streamed, rows, max_height


def _thin_result(page: dict[str, Any] | None) -> bool:
    if (page or {}).get("playlist"):
        return False
    items = (page or {}).get("items") or []
    if len(items) != 1:
        return False
    formats = items[0].get("formats") or []
    return len(formats) == 1 and not is_stream_format(formats[0]) and not items[0].get("stream")


def _refilter_stream(stream: dict[str, Any], options: ProbeFilterOptions) -> dict[str, Any]:
    out = copy.deepcopy(stream)
    tracks: list[StreamTrack] = []
    for raw in out.get("sourceTracks") or out.get("tracks") or ():
        if not isinstance(raw, dict):
            continue
        try:
            tracks.append(msgspec.convert(raw, StreamTrack))
        except msgspec.ValidationError:
            continue
    raw_dur = out.get("durationSecs")
    try:
        duration = float(raw_dur) if raw_dur is not None else None
    except TypeError, ValueError:
        duration = None
    media = [
        t
        for t in tracks
        if not (
            t.kind in (TrackKind.VIDEO, TrackKind.AUDIO)
            and is_below_floor(
                t,
                duration,
                min_height=options.min_height,
                include_unknown=options.include_unknown_resolution,
                is_audio=t.kind != TrackKind.VIDEO,
            )
        )
    ]
    ordered = (
        sort_stream_tracks(
            media,
            codec_priority=str(options.codec_priority),
            rendition_priority=str(options.rendition_priority),
            dedupe_renditions=options.dedupe_renditions,
        )
        if any(t.kind in (TrackKind.VIDEO, TrackKind.AUDIO) for t in media)
        else []
    )
    out["tracks"] = msgspec.to_builtins(ordered)
    return out


def refilter_probe(
    items: list[Any], extractor: str, options: ProbeFilterOptions
) -> list[dict[str, Any]]:
    drop_anonymous = not extractor.startswith("yt-dlp")
    out_items: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item = copy.deepcopy(raw)
        if isinstance(stream := item.get("stream"), dict):
            item["stream"] = _refilter_stream(stream, options)
            out_items.append(item)
            continue
        source = [
            r
            for r in (item.get("sourceFormats") or item.get("formats") or ())
            if isinstance(r, dict)
        ]
        formats = finalize_links(
            copy.deepcopy(source),
            item.get("durationSecs"),
            drop_anonymous=drop_anonymous,
            min_height=options.min_height,
            codec_priority=str(options.codec_priority),
            rendition_priority=str(options.rendition_priority),
            dedupe_renditions=options.dedupe_renditions,
            include_unknown_resolution=options.include_unknown_resolution,
        )
        if not formats:
            continue
        item["formats"] = public_format_rows(formats)
        for key in ("width", "height"):
            vals = [(f.get("quality") or {}).get(key) for f in item["formats"]]
            if best := max((v for v in vals if v), default=None):
                item[key] = int(best)
            else:
                item.pop(key, None)
        out_items.append(item)
    return out_items


class ExtractorService:
    """Single owner of extraction caches, cookie jars, probers, and stream hooks."""

    def __init__(self, config: AppConfig, cookies: CookieJarStore) -> None:
        self.cookies = cookies
        self.cache = ProbeCache(config)
        self.prober = MediaProber(cookies)
        self.ytdlp = YtdlpExtractor(cookies, self.cache, self.prober)
        self.discoverer = PageDiscoverer(cookies, self.prober, self.ytdlp)
        self._inflight: dict[tuple[Any, ...], asyncio.Task[dict[str, Any]]] = {}
        self._discover_direct_stream: Any = None
        self._enrich_streams: Any = None

    def bind_streams(self, discover_direct: Any, enrich_page: Any, merge_items: Any) -> None:
        self._discover_direct_stream = discover_direct
        self._enrich_streams = enrich_page
        self.discoverer.set_stream_hooks(enrich_page, merge_items)

    async def extract_url(self, opts: ExtractOptions, url: str) -> dict[str, Any]:
        if is_stream_format({"url": url}) and self._discover_direct_stream is not None:
            return await self._discover_direct_stream(opts, url)
        if is_image_url(url):
            return await self.discoverer.extract_sniffed(opts, url) or {
                "input": url,
                "items": [],
                "extractor": "extension",
                "error": "no media found on page",
                "errorCode": CODE_NO_MEDIA,
            }
        dedicated = await asyncio.to_thread(self.ytdlp.has_dedicated, url)
        broken = self.ytdlp.is_broken(url)
        if dedicated and not broken:
            return await self.ytdlp.extract(
                opts, url, fallback=False, enrich_streams=self._enrich_streams
            )
        if is_media_url(url):
            page = (
                None
                if broken
                else await self.ytdlp.extract(
                    opts, url, fallback=True, enrich_streams=self._enrich_streams
                )
            )
            if page is not None and (has_media(page) or page.get("playlist")):
                return page
            return (
                await self.discoverer.extract_sniffed(opts, url)
                or page
                or {"input": url, "items": [], "error": "extraction failed", "errorCode": CODE_FAIL}
            )
        custom_page = await self.discoverer.extract_custom(opts, url)
        custom_ok = custom_page is not None and (
            has_media(custom_page) or bool(custom_page.get("playlist"))
        )
        sniffed_checked = False
        if opts.contexts:
            sniffed_checked = True
            sniffed_page = await self.discoverer.extract_sniffed(opts, url, custom_page)
            if (
                sniffed_page is not None
                and has_media(sniffed_page)
                and (
                    not custom_ok
                    or (
                        not (custom_page or {}).get("playlist")
                        and _page_rank(sniffed_page) > _page_rank(custom_page)
                    )
                )
            ):
                custom_page, custom_ok = sniffed_page, True
        if custom_page is not None and custom_ok and not _thin_result(custom_page):
            return custom_page
        page = (
            None
            if broken
            else await self.ytdlp.extract(
                opts, url, fallback=True, enrich_streams=self._enrich_streams
            )
        )
        if (
            page is not None
            and (has_media(page) or page.get("playlist"))
            and (not custom_ok or _page_rank(page) > _page_rank(custom_page))
        ):
            return page
        if custom_page is not None and (custom_ok or custom_page.get("items")):
            return custom_page
        fallback_page = (
            custom_page
            if custom_page
            and custom_page.get("error")
            and page
            and page.get("errorCode") == CODE_NO_MEDIA
            else (page or custom_page)
        )
        if not sniffed_checked and (
            sniffed_page := await self.discoverer.extract_sniffed(opts, url, custom_page)
        ):
            return sniffed_page
        return fallback_page or {
            "input": url,
            "items": [],
            "error": "extraction failed",
            "errorCode": CODE_FAIL,
        }

    async def extract_urls(self, opts: ExtractOptions, urls: list[str]) -> list[dict[str, Any]]:
        limit = max(
            1, min(32, opts.extract_concurrency if opts.extract_concurrency is not None else 8)
        )
        sem = asyncio.Semaphore(limit)
        sig = options_key(opts)

        async def run_and_cache(url: str, key: tuple[Any, ...]) -> dict[str, Any]:
            async with sem:
                try:
                    page = await self.extract_url(opts, url)
                except Exception as exc:
                    log.exception("extract failed", url=url)
                    return {
                        "input": url,
                        "items": [],
                        "error": clean_text(str(exc)),
                        "errorCode": CODE_FAIL,
                    }
            if has_media(page) or page.get("playlist"):
                self.cache.put_result(key, page)
            return page

        async def shared(url: str) -> dict[str, Any]:
            key = (url, sig)
            if (cached := self.cache.get_result(key)) is not None:
                return cached
            task = self._inflight.get(key)
            if task is None:
                task = asyncio.create_task(run_and_cache(url, key))
                self._inflight[key] = task
                task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
            return await asyncio.shield(task)

        return list(await asyncio.gather(*(shared(u) for u in urls)))
