"""Stream inventory cache, page enrichment, discovery, and selection planning."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import msgspec
import structlog
from cachebox import TTLCache

from ..config import AppConfig
from ..download.naming import output_dir, output_name
from ..extract.cache import session_key
from ..extract.meta import MediaProber
from ..extract.ytdlp import build_probe_params, scoped_ydl
from ..log import clean_text
from ..media.classify import expires_at_from_url
from ..media.rank import (
    availability_rank,
    canonical_stream_key,
    order_alternative_items,
    order_stream_candidates,
    protection_rank,
    rendition_slot_of,
    stream_audio_quality_key,
    stream_candidate_url,
    stream_video_quality_key,
)
from ..net import CookieJarStore, host_matches, host_of
from ..net import session as http_session
from ..schema.taxonomy import (
    CODE_DRM,
    CODE_FAIL,
    CODE_NO_MEDIA,
    MAX_PROBE_WORKERS,
    STREAM_INVENTORY_CACHE,
    STREAM_INVENTORY_TTL,
)
from ..schema.wire import (
    AppSettings,
    Availability,
    ExtractOptions,
    Protection,
    StreamActionRequired,
    StreamInventory,
    StreamProtocol,
    StreamRequest,
    StreamSelection,
    StreamTrack,
    TrackKind,
)
from .manifest import (
    EngineTrack,
    StreamFetchError,
    StreamingError,
    SubtitlePlan,
    UnsupportedStream,
    build_source_id,
    check_url_policy,
    fetch_manifest_with_ydl,
    fetch_text,
    inventory_from_native,
    native_formats,
    norm_url,
    sniff_manifest,
    text_facts,
    variant_uri,
)

log = structlog.get_logger(__name__)


@dataclass(slots=True)
class InventoryEntry:
    source_id: str
    input_url: str
    session_key: tuple[Any, ...]
    inventory: StreamInventory
    engine: dict[str, EngineTrack]
    subtitles: dict[str, SubtitlePlan]
    http_headers: dict[str, str]
    cookies: list[tuple[str, str]]
    proxy: str | None
    check_certificate: bool
    opts: ExtractOptions
    manifest_url: str
    manifest_text: str


@dataclass(slots=True)
class ResolvedSelection:
    format_ids: list[str]
    video: EngineTrack | None
    audios: list[EngineTrack]
    subtitles: list[SubtitlePlan]
    container: str


@dataclass(slots=True)
class StreamPlan:
    """In-process execution plan for one streaming download (no subprocess IPC)."""

    task_id: str
    generation: int
    protocol: str
    source_id: str
    revision: str
    manifest_url: str
    manifest_text: str
    page_url: str | None
    title: str
    duration_secs: float | None
    container: str
    filename: str
    output_dir: str
    temp_dir: str
    overwrite: bool
    video_format_id: str | None
    audio_format_ids: list[str]
    subtitles: list[SubtitlePlan]
    http_headers: dict[str, str]
    cookies: list[tuple[str, str]]
    proxy: str | None
    check_certificate: bool
    ffmpeg: str | None
    retries: int
    socket_timeout: int
    thumbnail: str | None = None
    embed_thumbnail: bool = False
    embed_metadata: bool = True
    embed_chapters: bool = True
    video_url: str = ""
    audio_urls: list[str] = field(default_factory=list)
    video_track_id: str | None = None
    audio_track_ids: list[str] = field(default_factory=list)
    request_contexts: list[dict[str, Any]] = field(default_factory=list)
    expected: dict[str, Any] = field(default_factory=dict)


def _best_track(inv: StreamInventory) -> StreamTrack | None:
    videos = [
        t
        for t in inv.tracks
        if t.kind == TrackKind.VIDEO and t.availability == Availability.LISTED and not t.iframe
    ]
    if videos:
        return videos[0]
    return next(
        (
            t
            for t in inv.tracks
            if t.kind == TrackKind.AUDIO and t.availability == Availability.LISTED
        ),
        None,
    )


def _head_len(url: str, headers: dict[str, str], verify: bool) -> int | None:
    try:
        resp = http_session().head(url, headers=headers, timeout=10, verify=verify)
        try:
            if resp.status_code < 400:
                return int(resp.headers.get("content-length") or 0) or None
        finally:
            resp.close()
    except Exception:
        return None
    return None


def _stream_candidates(info: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
    ordered = order_stream_candidates([f for f in info.get("formats") or () if isinstance(f, dict)])
    pairs: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()
    for fmt in ordered:
        url = stream_candidate_url(fmt)
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        headers = fmt.get("headers")
        referer = (
            str(headers.get("referer") or headers.get("Referer") or "") or None
            if isinstance(headers, dict)
            else None
        )
        group = str(fmt.get("streamGroup") or fmt.get("stream_group") or "") or None
        pairs.append((url, referer, group))
    return pairs


def _order_key(entry: InventoryEntry) -> tuple[float, ...]:
    inv = entry.inventory
    videos = [t for t in inv.tracks if t.kind == TrackKind.VIDEO and not t.iframe]
    audios = [t for t in inv.tracks if t.kind == TrackKind.AUDIO]
    quality = (
        stream_video_quality_key(videos[0])
        if videos
        else stream_audio_quality_key(audios[0])
        if audios
        else (0.0,)
    )
    media = [t for t in inv.tracks if t.kind in (TrackKind.VIDEO, TrackKind.AUDIO)]
    avail = max((availability_rank(t.availability) for t in media), default=0.0)
    prot = protection_rank(inv.protection)
    complete = 0.0 if (videos and not videos[0].muxed and not audios) else 1.0
    playable = (
        1.0
        if (
            str(inv.protection) != Protection.UNSUPPORTED.value
            and not inv.live
            and not inv.support
            and avail > 1.0
        )
        else 0.0
    )
    return (playable, *quality, prot, 0.0 if inv.live else 1.0, avail, complete)


def _video_coverage(
    inv: StreamInventory, tracks: list[StreamTrack] | None = None
) -> tuple[tuple[Any, ...], ...] | None:
    slots = []
    for t in inv.tracks if tracks is None else tracks:
        if t.kind != TrackKind.VIDEO or t.iframe:
            continue
        slot = rendition_slot_of(t)
        if slot is None:
            return None
        res, fps, hdr, role, lang, _group = slot
        slots.append((res, fps, hdr, role, lang, bool(t.muxed)))
    return tuple(slots)


def _ladder_identity(inv: StreamInventory) -> tuple[Any, ...] | None:
    vslots = _video_coverage(inv)
    if vslots is None:
        return None
    audios = tuple(
        sorted(
            (
                str(t.language or "").lower(),
                str(t.role or "").lower(),
                float(t.channels or 0),
                float(t.sample_rate or 0),
            )
            for t in inv.tracks
            if t.kind == TrackKind.AUDIO
        )
    )
    subs = tuple(
        sorted(
            (str(t.language or "").lower(), str(t.role or "").lower(), bool(t.forced))
            for t in inv.tracks
            if t.kind == TrackKind.SUBTITLE
        )
    )
    return (bool(inv.live), round(float(inv.duration_secs or 0), 1), vslots, audios, subs)


def _canonical_page(url: Any) -> str:
    raw = str(url or "")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    return parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        path=parsed.path.rstrip("/") or "/",
        fragment="",
    ).geturl()


def _asset_key(item: dict[str, Any]) -> tuple[str, str, int]:
    return (
        _canonical_page(item.get("pageUrl")),
        str(item.get("title") or "").strip().lower(),
        round(float(item.get("durationSecs") or 0)),
    )


def merge_stream_items(
    items: list[dict[str, Any]], stream_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not stream_items:
        return items
    covered: dict[tuple[str, str, int], set[int]] = {}
    for item in stream_items:
        inv = item.get("stream")
        if (
            not isinstance(inv, StreamInventory)
            or inv.support
            or inv.protection == Protection.UNSUPPORTED
        ):
            continue
        heights = {
            int(t.height)
            for t in (inv.source_tracks or inv.tracks)
            if t.kind == TrackKind.VIDEO and t.height
        }
        covered.setdefault(_asset_key(item), set()).update(heights)
    merged: list[dict[str, Any]] = []
    for item in items:
        if item.get("stream"):
            merged.append(item)
            continue
        heights = {
            int((f.get("quality") or {}).get("height") or 0) for f in item.get("formats") or ()
        } - {0}
        if heights and heights <= covered.get(_asset_key(item), set()):
            continue
        merged.append(item)
    merged.extend(stream_items)
    return order_alternative_items(merged)


def resolve_selection(
    inv: StreamInventory,
    engine: dict[str, EngineTrack],
    subtitles: dict[str, SubtitlePlan],
    selection: StreamSelection,
    *,
    media_format: str = "mp4",
) -> ResolvedSelection:
    if selection.inventory_revision and selection.inventory_revision != inv.revision:
        raise UnsupportedStream("the inventory revision changed; re-probe the source")
    video_tracks = [t for t in inv.tracks if t.kind == TrackKind.VIDEO]
    audio_tracks = [t for t in inv.tracks if t.kind == TrackKind.AUDIO]
    video: EngineTrack | None = None
    if video_tracks:
        if not selection.video_track_id:
            raise UnsupportedStream("select a video track")
        video = engine.get(selection.video_track_id)
        if video is None or video.kind != TrackKind.VIDEO:
            raise UnsupportedStream("the selected video track is no longer available")
    elif selection.video_track_id:
        raise UnsupportedStream("the selected video track no longer exists")

    audios: list[EngineTrack] = []
    seen: set[str] = set()
    for tid in selection.audio_track_ids:
        if tid in seen:
            raise UnsupportedStream("duplicate audio track selection")
        seen.add(tid)
        audio = engine.get(tid)
        if audio is None or audio.kind != TrackKind.AUDIO:
            raise UnsupportedStream("a selected audio track is no longer available")
        audios.append(audio)

    if video is not None:
        if video.iframe and audios:
            raise UnsupportedStream("an I-frame track carries no audio to mux")
        if video.muxed and audios:
            raise UnsupportedStream("the selected video already contains its audio")
        if not video.muxed and not video.iframe:
            if any(t.id in engine for t in audio_tracks) and not audios:
                raise UnsupportedStream("select an audio track for this video")
            if video.group and any(a.group and a.group != video.group for a in audios):
                raise UnsupportedStream("the selected audio rendition belongs to another group")
    elif not audios:
        raise UnsupportedStream(
            "select an audio track" if audio_tracks else "the asset has no selectable media track"
        )

    subs: list[SubtitlePlan] = []
    for tid in selection.subtitle_track_ids:
        plan = subtitles.get(tid)
        track = inv.track(tid)
        if plan is None or track is None or track.kind != TrackKind.SUBTITLE:
            raise UnsupportedStream("a selected subtitle track is no longer available")
        if track.protection == Protection.UNSUPPORTED:
            raise UnsupportedStream("the selected subtitle is not supported")
        subs.append(plan)

    container = (media_format or "mp4").lower()
    if container not in ("mp4", "mkv"):
        raise UnsupportedStream("only MP4 and MKV output containers are supported")
    # aria2-next v3.1.5 writes an empty vpcC box for VP9 in MP4, and MP4 rejects VP8/Vorbis.
    selected_tracks = ([video] if video else []) + audios
    if container == "mp4" and any(
        tok in (track.codecs or "").lower()
        for track in selected_tracks
        for tok in ("vp8", "vp08", "vp9", "vp09", "vorbis")
    ):
        container = "mkv"
    format_ids = ([video.format_id] if video else []) + [a.format_id for a in audios]
    if not format_ids:
        raise UnsupportedStream("the selection produced no engine format")
    return ResolvedSelection(
        format_ids=format_ids, video=video, audios=audios, subtitles=subs, container=container
    )


class StreamService:
    """Instance-owned HLS/DASH discovery, inventory caching, and plan resolution."""

    def __init__(self, config: AppConfig, cookies: CookieJarStore, prober: MediaProber) -> None:
        self._config = config
        self._cookies = cookies
        self._prober = prober
        self._cache: TTLCache[str, InventoryEntry] = TTLCache(
            STREAM_INVENTORY_CACHE, STREAM_INVENTORY_TTL
        )

    def clear_cache(self) -> None:
        self._cache.clear()

    def _request_context(
        self, opts: ExtractOptions, url: str
    ) -> tuple[dict[str, str], list[tuple[str, str]]]:
        params, seeds = build_probe_params(opts, url)
        headers = {str(k): str(v) for k, v in (params.get("http_headers") or {}).items()}
        out = list(seeds)
        host = host_of(url)
        if jar := self._cookies.load(opts):
            for c in jar:
                raw_domain = str(getattr(c, "domain", "") or "").lower()
                domain = raw_domain.lstrip(".")
                if domain and host and host_matches(host, domain):
                    out.append((raw_domain, f"{c.name}={c.value}"))
        return headers, out

    def build_inventory(
        self, opts: ExtractOptions, url: str, *, title: str | None = None
    ) -> InventoryEntry:
        check_url_policy(url)
        with scoped_ydl(opts, url, self._cookies) as ydl:
            fetched = fetch_manifest_with_ydl(ydl, url)
            native = native_formats(fetched.protocol, fetched.text, fetched.url, ydl)
        inv, engine, subs = inventory_from_native(fetched, native, title)
        headers, cookies = self._request_context(opts, fetched.url)
        entry = InventoryEntry(
            source_id=inv.source_id,
            input_url=norm_url(url),
            session_key=session_key(opts),
            inventory=inv,
            engine=engine,
            subtitles=subs,
            http_headers=headers,
            cookies=cookies,
            proxy=opts.proxy,
            check_certificate=opts.check_certificate is not False,
            opts=opts,
            manifest_url=fetched.url,
            manifest_text=fetched.text,
        )
        self._cache.insert(entry.source_id, entry)
        return entry

    def load_inventory(
        self, opts: ExtractOptions, url: str, *, title: str | None = None
    ) -> InventoryEntry:
        hit = self._cache.get(build_source_id(url))
        if hit is not None and hit.session_key == session_key(opts):
            return hit
        return self.build_inventory(opts, url, title=title)

    def verify_media_playlist(self, opts: ExtractOptions, url: str) -> dict[str, Any]:
        with scoped_ydl(opts, url, self._cookies) as ydl:
            _final_url, text, _ = fetch_text(ydl, url)
        protocol = sniff_manifest(text) or str(StreamProtocol.HLS)
        live, protection, duration = text_facts(protocol, text)
        segs = text.count("#EXTINF") if protocol == StreamProtocol.HLS else None
        return {
            "live": live,
            "protection": protection,
            "duration": duration,
            "segments": segs or None,
        }

    async def _measure_hls_size(
        self,
        entry: InventoryEntry,
        manifest_url: str | None = None,
        manifest_text: str | None = None,
    ) -> int | None:
        text = entry.manifest_text if manifest_text is None else manifest_text
        if "#EXT-X-STREAM-INF" in text:
            return None
        base = entry.manifest_url if manifest_url is None else manifest_url
        segments = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        if not segments:
            return None
        sizes = await asyncio.gather(
            *(
                asyncio.to_thread(
                    _head_len,
                    urljoin(base, segments[i]),
                    entry.http_headers,
                    entry.check_certificate,
                )
                for i in sorted({0, len(segments) // 2, len(segments) - 1})
            )
        )
        measured = [s for s in sizes if s]
        return int(sum(measured) / len(measured) * len(segments)) if measured else None

    def _fetch_hls_variant(
        self, entry: InventoryEntry, track: StreamTrack
    ) -> tuple[str, str, float | None]:
        vurl = variant_uri(entry.manifest_text, entry.manifest_url, track)
        if not vurl:
            return "", "", None
        with scoped_ydl(entry.opts, vurl, self._cookies) as ydl:
            final_url, text, _ = fetch_text(ydl, vurl)
        _, _, duration = text_facts(str(StreamProtocol.HLS), text)
        return final_url, text, duration

    async def build_stream_item(
        self,
        entry: InventoryEntry,
        *,
        title: str | None = None,
        page_url: str | None = None,
        thumbnail: str | None = None,
        duration_secs: float | None = None,
        description: str | None = None,
        uploader: str | None = None,
        published_at: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        inv = entry.inventory
        best = _best_track(inv)
        declared_bw = 0
        if best is not None:
            declared_bw = int(best.bandwidth or 0)
            if not best.muxed:
                audios = [
                    t
                    for t in inv.tracks
                    if t.kind == TrackKind.AUDIO and t.availability == Availability.LISTED
                ]
                if audios:
                    declared_bw += max(int(t.bandwidth or 0) for t in audios)

        async def none_result() -> None:
            return None

        dur_hint = duration_secs or inv.duration_secs
        child_url = ""
        child_text = ""
        if (
            dur_hint is None
            and best is not None
            and inv.protocol == StreamProtocol.HLS
            and "#EXT-X-STREAM-INF" in entry.manifest_text
        ):
            try:
                child_url, child_text, child_dur = await asyncio.to_thread(
                    self._fetch_hls_variant, entry, best
                )
            except Exception as exc:
                log.debug("hls variant duration probe failed", error=clean_text(str(exc)))
                child_dur = None
            if child_dur:
                dur_hint = child_dur
                inv.duration_secs = child_dur

        meta_task = (
            asyncio.to_thread(
                self._prober.ffprobe_url, entry.opts, entry.manifest_url, entry.http_headers
            )
            if best is not None and (best.bandwidth is None or best.height is None)
            else none_result()
        )
        size_task = (
            self._measure_hls_size(
                entry,
                manifest_url=child_url or None,
                manifest_text=child_text or None,
            )
            if dur_hint
            and best is not None
            and declared_bw == 0
            and inv.protocol == StreamProtocol.HLS
            else none_result()
        )
        facts_raw, sampled = await asyncio.gather(meta_task, size_task)
        facts = facts_raw or {}
        duration = dur_hint or facts.get("durationSecs")
        quality: dict[str, Any] = {}
        if best is not None:
            if best.height or facts.get("height"):
                quality["height"] = int(best.height or facts["height"])
            if best.bandwidth:
                quality["bandwidth"] = int(best.bandwidth)
            if best.name:
                quality["label"] = best.name
        link: dict[str, Any] = {
            "url": entry.manifest_url,
            "kind": "stream",
            "protocol": str(inv.protocol),
        }
        if quality:
            link["quality"] = quality
        if facts.get("codecs"):
            link["codecs"] = facts["codecs"]
        if expires := expires_at_from_url(entry.manifest_url):
            link["expiresAt"] = expires
        item: dict[str, Any] = {
            "id": inv.source_id,
            "pageUrl": page_url or entry.input_url,
            "formats": [link],
            "stream": inv,
        }
        if title or inv.title:
            item["title"] = title or inv.title
        if duration:
            item["durationSecs"] = float(duration)
        if duration and best is not None:
            if declared_bw:
                item["expectedSize"] = int(declared_bw * duration / 8)
            elif inv.protocol == StreamProtocol.HLS and sampled:
                item["expectedSize"] = sampled
        if thumbnail:
            item["thumbnail"] = thumbnail
        if description:
            item["description"] = description[:2000]
        if uploader:
            item["uploader"] = uploader[:200]
        if published_at:
            item["publishedAt"] = int(published_at)
        for key, explicit in (("width", width), ("height", height)):
            if explicit:
                item[key] = int(explicit)
            elif best is not None and (tv := getattr(best, key, None)):
                item[key] = int(tv)
            elif fv := facts.get(key):
                item[key] = int(fv)
        return item

    async def discover_direct(self, opts: ExtractOptions, url: str) -> dict[str, Any]:
        try:
            entry = await asyncio.to_thread(self.load_inventory, opts, url)
        except StreamingError as exc:
            return {"input": url, "items": [], "error": str(exc), "errorCode": CODE_FAIL}
        except StreamFetchError as exc:
            code = CODE_FAIL if exc.category in ("auth", "network", "http") else CODE_NO_MEDIA
            return {"input": url, "items": [], "error": str(exc), "errorCode": code}
        except UnsupportedStream as exc:
            return {"input": url, "items": [], "error": str(exc), "errorCode": CODE_NO_MEDIA}
        inv = entry.inventory
        title = (
            inv.title
            or Path(urlsplit(entry.manifest_url).path).stem
            or host_of(entry.manifest_url)
            or "Stream"
        )
        page: dict[str, Any] = {
            "input": url,
            "finalUrl": entry.manifest_url,
            "extractor": "stream",
            "items": [],
        }
        if inv.protection == Protection.UNSUPPORTED:
            page["error"] = inv.support or "protected media"
            page["errorCode"] = CODE_DRM
        elif inv.support or not (inv.tracks or inv.source_tracks):
            page["error"] = inv.support or "no selectable tracks in this manifest"
            page["errorCode"] = CODE_NO_MEDIA
        else:
            page["items"] = [await self.build_stream_item(entry, title=title, page_url=url)]
        log.info("stream discovered", url=url, protocol=inv.protocol, tracks=len(inv.tracks))
        return page

    async def enrich_page(
        self, opts: ExtractOptions, info: dict[str, Any], items: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], str | None]:
        candidates = _stream_candidates(info)
        if not candidates:
            return items, None
        seen: set[str] = set()
        for it in items:
            s = it.get("stream")
            if isinstance(s, dict) and s.get("sourceId"):
                seen.add(str(s["sourceId"]))
            elif isinstance(s, StreamInventory) and s.source_id:
                seen.add(s.source_id)
        first_error: str | None = None
        title = str(info.get("title") or "") or None
        sem = asyncio.Semaphore(min(MAX_PROBE_WORKERS, len(candidates)))

        def load_one(
            cand: tuple[str, str | None, str | None],
        ) -> tuple[str, str | None, InventoryEntry | None, str]:
            murl, ref, group = cand
            popts = (
                msgspec.structs.replace(opts, referer=ref) if ref and ref != opts.referer else opts
            )
            try:
                return murl, group, self.load_inventory(popts, murl, title=title), ""
            except Exception as exc:
                return murl, group, None, clean_text(str(exc))

        async def probe_one(
            cand: tuple[str, str | None, str | None],
        ) -> tuple[str, str | None, InventoryEntry | None, str]:
            async with sem:
                return await asyncio.to_thread(load_one, cand)

        results = await asyncio.gather(*(probe_one(c) for c in candidates))
        pairs: list[tuple[InventoryEntry, str | None]] = []
        seen_manifests: set[str] = set()
        for murl, group, entry, err in results:
            if entry is None:
                log.debug("stream enrichment failed", host=host_of(murl), error=err)
                first_error = first_error or err or None
                continue
            if not any(
                t.kind in (TrackKind.VIDEO, TrackKind.AUDIO)
                for t in (*entry.inventory.tracks, *entry.inventory.source_tracks)
            ):
                continue
            canon = canonical_stream_key(entry.manifest_url)
            if canon in seen_manifests or entry.inventory.source_id in seen:
                continue
            seen_manifests.add(canon)
            seen.add(entry.inventory.source_id)
            pairs.append((entry, group))
        pairs.sort(key=lambda pair: _order_key(pair[0]), reverse=True)

        kept: list[tuple[InventoryEntry, str | None]] = []
        seen_ladders: set[tuple[Any, ...]] = set()
        for entry, group in pairs:
            ladder = _ladder_identity(entry.inventory)
            if ladder is not None:
                key = (group or "", *ladder)
                if key in seen_ladders:
                    continue
                seen_ladders.add(key)
            kept.append((entry, group))

        ladder_cov: dict[str, set[tuple[Any, ...]]] = {}
        ladder_vars: dict[str, set[str]] = {}
        for entry, group in kept:
            cov_tracks = entry.inventory.source_tracks or entry.inventory.tracks
            vids = [t for t in cov_tracks if t.kind == TrackKind.VIDEO and not t.iframe]
            if len(vids) < 2:
                continue
            key = group or ""
            if cov := _video_coverage(entry.inventory, cov_tracks):
                ladder_cov.setdefault(key, set()).update(cov)
            ladder_vars.setdefault(key, set()).update(
                canonical_stream_key(e.url)
                for e in entry.engine.values()
                if e.kind == TrackKind.VIDEO
            )

        entries: list[InventoryEntry] = []
        for entry, group in kept:
            cov_tracks = entry.inventory.source_tracks or entry.inventory.tracks
            vids = [t for t in cov_tracks if t.kind == TrackKind.VIDEO and not t.iframe]
            has_audio = any(t.kind == TrackKind.AUDIO for t in entry.inventory.tracks)
            has_sub = any(t.kind == TrackKind.SUBTITLE for t in entry.inventory.tracks)
            if len(vids) == 1 and not has_audio and not has_sub and (group or "") in ladder_vars:
                key = group or ""
                cov = _video_coverage(entry.inventory, cov_tracks)
                slots = set(cov) if cov is not None else set()
                if canonical_stream_key(entry.manifest_url) in ladder_vars[key] or not (
                    slots - ladder_cov.get(key, set())
                ):
                    continue
            entries.append(entry)

        stream_items = list(
            await asyncio.gather(
                *(
                    self.build_stream_item(
                        e,
                        title=title,
                        page_url=str(info.get("webpage_url") or info.get("original_url") or "")
                        or None,
                        thumbnail=str(info["thumbnail"]) if info.get("thumbnail") else None,
                        duration_secs=float(info["duration"]) if info.get("duration") else None,
                        description=str(info["description"]) if info.get("description") else None,
                        uploader=str(info.get("uploader") or info.get("channel") or "") or None,
                        published_at=int(
                            info.get("timestamp") or info.get("release_timestamp") or 0
                        )
                        or None,
                        width=int(info["width"]) if info.get("width") else None,
                        height=int(info["height"]) if info.get("height") else None,
                    )
                    for e in entries
                )
            )
        )
        return (merge_stream_items(items, stream_items) if stream_items else items), first_error

    def resolve_task_plan(
        self, gid: str, gen: int, req: StreamRequest, settings: AppSettings
    ) -> tuple[StreamPlan | None, StreamActionRequired | None, InventoryEntry | None]:
        opts = msgspec.structs.replace(
            settings.to_extract_options(self._config.resolve_ffmpeg(settings.ffmpeg_path)),
            contexts=list(req.contexts),
            referer=req.referer,
        )
        sel = req.stream
        if not req.url:
            raise StreamingError("selection", "the stream source URL is missing; re-probe it")
        entry = self._cache.get(sel.source_id) if sel.source_id else None
        if entry is not None and entry.session_key != session_key(opts):
            entry = None
        if entry is None:
            entry = self.load_inventory(opts, req.url, title=req.title)
        inv = entry.inventory
        if inv.protection == Protection.UNSUPPORTED:
            raise StreamingError("unsupported", inv.support or "protected media")
        if inv.live is True:
            raise StreamingError("live", "live streams are not supported")
        if inv.support:
            raise StreamingError("unsupported", inv.support)
        stale = bool(sel.inventory_revision) and sel.inventory_revision != inv.revision
        if stale:
            sel = msgspec.structs.replace(sel, inventory_revision=inv.revision)
        try:
            resolved = resolve_selection(
                inv, entry.engine, entry.subtitles, sel, media_format=settings.media_format or "mp4"
            )
        except UnsupportedStream as exc:
            if stale:
                return (
                    None,
                    StreamActionRequired(
                        code="inventory-changed",
                        message=(
                            "The manifest changed since it was probed and the selected tracks "
                            "no longer exist. Re-probe the source and choose the tracks again."
                        ),
                        choices=["reprobe"],
                    ),
                    entry,
                )
            raise StreamingError("selection", str(exc)) from exc
        if not settings.embed_subtitles:
            resolved = replace(resolved, subtitles=[])
        if inv.protocol == StreamProtocol.HLS:
            for selected in ([resolved.video] if resolved.video else []) + list(resolved.audios):
                track = inv.track(selected.track_id)
                if track is None or track.segments is not None:
                    continue
                vurl = selected.url
                if "#EXT-X-STREAM-INF" in entry.manifest_text:
                    vurl = variant_uri(entry.manifest_text, entry.manifest_url, track) or vurl
                try:
                    info = self.verify_media_playlist(opts, vurl)
                except Exception as exc:
                    log.debug("variant segment probe failed", url=vurl, error=str(exc))
                    continue
                if segs := info.get("segments"):
                    track.segments = int(segs)
        raw_name = req.title or inv.title or "video"
        stem = output_name(Path(raw_name).stem) or "video"
        filename = f"{stem}.{resolved.container}"
        contexts = [
            {
                "url": ctx.url,
                "headers": [{"name": h.name, "value": h.value} for h in ctx.headers if h.name],
            }
            for ctx in opts.contexts
            if ctx.url
        ]
        plan = StreamPlan(
            task_id=gid,
            generation=gen,
            protocol=inv.protocol,
            source_id=inv.source_id,
            revision=inv.revision,
            manifest_url=entry.manifest_url,
            manifest_text=entry.manifest_text,
            page_url=req.page_url,
            title=req.title or inv.title or stem,
            duration_secs=inv.duration_secs,
            container=resolved.container,
            filename=filename,
            output_dir=output_dir(self._config, settings, req.category),
            temp_dir=str(self._config.task_tmp_dir(gid)),
            overwrite=bool(req.overwrite),
            video_format_id=resolved.video.format_id if resolved.video else None,
            audio_format_ids=[a.format_id for a in resolved.audios],
            subtitles=resolved.subtitles,
            http_headers=entry.http_headers,
            cookies=entry.cookies,
            proxy=opts.proxy,
            check_certificate=opts.check_certificate is not False,
            ffmpeg=self._config.resolve_ffmpeg(settings.ffmpeg_path),
            retries=settings.retries,
            socket_timeout=settings.timeout_secs,
            thumbnail=req.thumbnail or None,
            embed_thumbnail=settings.embed_thumbnail,
            embed_metadata=settings.embed_metadata,
            embed_chapters=settings.embed_chapters,
            video_url=resolved.video.url if resolved.video else "",
            audio_urls=[a.url for a in resolved.audios],
            video_track_id=resolved.video.track_id if resolved.video else None,
            audio_track_ids=[a.track_id for a in resolved.audios],
            request_contexts=contexts,
        )
        return plan, None, entry
