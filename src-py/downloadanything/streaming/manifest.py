"""Bounded HLS/DASH manifest fetching, XML safety checks, and inventory parsing."""

from __future__ import annotations

import contextlib
import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import msgspec
from defusedxml import ElementTree as SafeET
from yt_dlp import YoutubeDL
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import parse_duration

from ..extract.values import as_duration, as_float
from ..extract.ytdlp import scoped_ydl
from ..log import clean_text
from ..media.classify import height_from_url
from ..media.rank import (
    MIN_VIDEO_DURATION_SECS,
    MIN_VIDEO_HEIGHT,
    is_below_floor,
    join_codecs,
    sort_stream_tracks,
)
from ..net import CookieJarStore, public_url_issue
from ..schema.taxonomy import (
    MAX_MANIFEST_BYTES,
    MAX_XML_ATTRIBUTES,
    MAX_XML_DEPTH,
    MAX_XML_NODES,
    MAX_XML_TEXT,
)
from ..schema.wire import (
    Availability,
    ExtractOptions,
    Protection,
    StreamInventory,
    StreamProtocol,
    StreamTrack,
    TrackKind,
)


class StreamingError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


class StreamFetchError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


class UnsupportedStream(ValueError):
    pass


class EngineTrack(msgspec.Struct):
    track_id: str
    kind: str
    format_id: str
    url: str
    protocol: str
    ext: str | None = None
    language: str | None = None
    name: str | None = None
    codecs: str | None = None
    width: int | None = None
    height: int | None = None
    group: str | None = None
    muxed: bool = False
    iframe: bool = False


class SubtitlePlan(msgspec.Struct):
    track_id: str
    lang: str
    url: str
    ext: str
    name: str | None = None
    protocol: str | None = None
    forced: bool = False
    entry: dict[str, Any] = msgspec.field(default_factory=dict)


@dataclass(slots=True)
class FetchedManifest:
    url: str
    text: str
    protocol: str
    content_type: str = ""


@dataclass(slots=True)
class NativeFormats:
    formats: list[dict[str, Any]]
    subtitles: dict[str, Any]


def opaque_id(prefix: str, *parts: str) -> str:
    digest = hashlib.blake2b("|".join(parts).encode(), digest_size=8).hexdigest()
    return f"{prefix}_{digest}"


def build_source_id(url: str) -> str:
    return opaque_id("src", norm_url(url))


def norm_url(url: str) -> str:
    parts = urlsplit(url)
    return parts._replace(
        scheme=parts.scheme.lower(), netloc=parts.netloc.lower(), fragment=""
    ).geturl()


def base_url(url: str) -> str:
    return urljoin(url, ".")


def check_url_policy(url: str) -> None:
    issue = public_url_issue(url)
    if issue == "invalid":
        raise StreamFetchError("invalid", "only http(s) manifest URLs are supported")
    if issue == "dns":
        raise StreamFetchError("network", "could not resolve manifest host")
    if issue == "blocked":
        raise StreamFetchError("blocked", "manifest host resolves to a local or private address")


def sniff_manifest(text: str) -> str | None:
    head = text.lstrip()[:4096].lower()
    if head.startswith("#extm3u"):
        return str(StreamProtocol.HLS)
    if "<mpd" in head:
        return str(StreamProtocol.DASH)
    return None


def _validate_xml_bounds(root: Any) -> None:
    nodes = 0
    attrs = 0
    stack = [(root, 0)]
    while stack:
        el, depth = stack.pop()
        if depth > MAX_XML_DEPTH:
            raise StreamFetchError("malformed", "DASH manifest exceeds nesting limit")
        nodes += 1
        if nodes > MAX_XML_NODES:
            raise StreamFetchError("malformed", "DASH manifest exceeds node limit")
        attrs += len(el.attrib)
        if attrs > MAX_XML_ATTRIBUTES:
            raise StreamFetchError("malformed", "DASH manifest exceeds attribute limit")
        if el.text and len(el.text) > MAX_XML_TEXT:
            raise StreamFetchError("malformed", "DASH manifest contains oversized text node")
        stack.extend((child, depth + 1) for child in el)


def fetch_text(ydl: YoutubeDL, url: str) -> tuple[str, str, str]:
    check_url_policy(url)
    try:
        resp = ydl.urlopen(url)
    except Exception as exc:
        raise StreamFetchError("network", clean_text(str(exc))) from exc
    try:
        status = int(getattr(resp, "status", 200) or 200)
        if status >= 400:
            category = "auth" if status in (401, 403) else "http"
            raise StreamFetchError(category, f"manifest request failed with HTTP {status}")
        ct = str(resp.headers.get("content-type") or "").lower()
        raw = resp.read(MAX_MANIFEST_BYTES + 1)
        final_url = str(getattr(resp, "url", url) or url)
    finally:
        with contextlib.suppress(Exception):
            resp.close()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise StreamFetchError("too-large", "manifest exceeds the size limit")
    if not raw:
        raise StreamFetchError("malformed", "manifest response is empty")
    return final_url, raw.decode("utf-8", "replace"), ct


def fetch_manifest_with_ydl(ydl: YoutubeDL, url: str) -> FetchedManifest:
    final_url, text, ct = fetch_text(ydl, url)
    if "text/html" in ct and sniff_manifest(text) is None:
        raise StreamFetchError(
            "auth", "the server returned an HTML login/challenge page, not a manifest"
        )
    protocol = sniff_manifest(text)
    if protocol is None:
        path = urlsplit(final_url).path.lower()
        if "dash+xml" in ct or path.endswith(".mpd"):
            protocol = str(StreamProtocol.DASH)
        elif "mpegurl" in ct or path.endswith(".m3u8"):
            protocol = str(StreamProtocol.HLS)
        else:
            raise StreamFetchError("malformed", "response is not an HLS or DASH manifest")
    return FetchedManifest(url=final_url, text=text, protocol=protocol, content_type=ct)


def fetch_manifest(opts: ExtractOptions, url: str, cookies: CookieJarStore) -> FetchedManifest:
    check_url_policy(url)
    with scoped_ydl(opts, url, cookies) as ydl:
        return fetch_manifest_with_ydl(ydl, url)


def native_formats(protocol: str, text: str, url: str, ydl: YoutubeDL) -> NativeFormats:
    extractor = InfoExtractor(ydl)
    if protocol == StreamProtocol.HLS:
        formats, subtitles = extractor._parse_m3u8_formats_and_subtitles(
            text, url, m3u8_id="hls", ext="mp4"
        )
        fill_hls_dynamic_ranges(formats, text, url)
    elif protocol == StreamProtocol.DASH:
        try:
            root = SafeET.fromstring(text.encode("utf-8", "replace"))
        except Exception as exc:
            raise StreamFetchError("malformed", f"malformed DASH manifest: {exc}") from exc
        _validate_xml_bounds(root)
        formats, subtitles = extractor._parse_mpd_formats_and_subtitles(
            root, mpd_base_url=base_url(url), mpd_url=url, mpd_id="dash"
        )
    else:
        raise UnsupportedStream(f"unsupported protocol {protocol!r}")
    return NativeFormats(formats=list(formats or ()), subtitles=dict(subtitles or {}))


def _bandwidth(fmt: dict[str, Any]) -> int | None:
    if tbr := fmt.get("tbr"):
        with contextlib.suppress(TypeError, ValueError):
            return int(float(tbr) * 1000)
    with contextlib.suppress(TypeError, ValueError):
        return int(bw) if (bw := fmt.get("bandwidth")) else None
    return None


def text_facts(protocol: str, text: str) -> tuple[bool | None, str, float | None]:
    if protocol == StreamProtocol.HLS:
        master = "#EXT-X-STREAM-INF" in text or "#EXT-X-MEDIA:" in text
        live = None if master else "#EXT-X-ENDLIST" not in text
        duration = (
            sum(float(m) for m in re.findall(r"#EXTINF:([0-9.]+)", text)) or None
            if not master
            else None
        )
        if (
            "METHOD=SAMPLE-AES" in text
            or "com.apple.streamingkeydelivery" in text
            or "urn:uuid:" in text
        ):
            protection = str(Protection.UNSUPPORTED)
        elif "METHOD=AES-128" in text:
            protection = str(Protection.AES_128)
        else:
            protection = str(Protection.CLEAR)
        return live, protection, duration
    if protocol == StreamProtocol.DASH:
        live = 'type="dynamic"' in text
        duration = None
        if match := re.search(r'mediaPresentationDuration="([^"]+)"', text):
            with contextlib.suppress(Exception):
                duration = parse_duration(match.group(1))
        protection = (
            str(Protection.UNSUPPORTED) if "<ContentProtection" in text else str(Protection.CLEAR)
        )
        return live, protection, duration
    return None, str(Protection.UNKNOWN), None


def hls_attrs(tag_line: str) -> dict[str, str]:
    _, _, rest = tag_line.partition(":")
    attrs: dict[str, str] = {}
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in rest:
        if ch == '"':
            in_quotes = not in_quotes
        if ch == "," and not in_quotes:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    for part in parts:
        name, eq, value = part.partition("=")
        name = name.strip()
        if not eq or not name:
            continue
        value = value.strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        attrs[name] = value
    return attrs


def hls_segment_count(text: str) -> int | None:
    if "#EXT-X-STREAM-INF" in text or "#EXT-X-MEDIA:" in text:
        return None
    if "#EXT-X-ENDLIST" not in text and "#EXT-X-PLAYLIST-TYPE:VOD" not in text:
        return None
    return text.count("#EXTINF") or None


def _resolution(attrs: dict[str, str]) -> tuple[int, int] | None:
    w, sep, h = (attrs.get("RESOLUTION") or "").partition("x")
    if not sep:
        return None
    try:
        return int(w), int(h)
    except ValueError:
        return None


def fill_hls_dynamic_ranges(formats: list[dict[str, Any]], text: str, manifest_url: str) -> None:
    ranges: dict[str, str] = {}
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = hls_attrs(line)
            vr = attrs.get("VIDEO-RANGE")
            uri = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
        elif line.startswith("#EXT-X-I-FRAME-STREAM-INF:"):
            attrs = hls_attrs(line)
            vr = attrs.get("VIDEO-RANGE")
            uri = attrs.get("URI") or ""
        else:
            continue
        if vr and uri and not uri.startswith("#"):
            ranges[urljoin(manifest_url, uri)] = vr
    for fmt in formats:
        if vr := ranges.get(str(fmt.get("url") or "")):
            fmt["dynamic_range"] = vr


def variant_uri(text: str, manifest_base: str, track: StreamTrack) -> str | None:
    if track.kind == TrackKind.AUDIO:
        first: str | None = None
        for line in text.splitlines():
            if not line.startswith("#EXT-X-MEDIA:"):
                continue
            attrs = hls_attrs(line)
            if attrs.get("TYPE") != "AUDIO" or not attrs.get("URI"):
                continue
            uri = attrs["URI"]
            if first is None:
                first = uri
            if track.language and attrs.get("LANGUAGE") == track.language:
                return urljoin(manifest_base, uri)
        return urljoin(manifest_base, first) if first else None
    if track.iframe:
        for line in text.splitlines():
            if line.startswith("#EXT-X-I-FRAME-STREAM-INF:") and (
                uri := hls_attrs(line).get("URI")
            ):
                return urljoin(manifest_base, uri)
        return None
    wanted = (track.width, track.height) if track.width and track.height else None
    first = None
    res_match = None
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        uri = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
        if not uri or uri.startswith("#"):
            continue
        attrs = hls_attrs(line)
        if wanted and _resolution(attrs) == wanted:
            if track.bandwidth and int(as_float(attrs.get("BANDWIDTH")) or 0) == track.bandwidth:
                return urljoin(manifest_base, uri)
            res_match = res_match or urljoin(manifest_base, uri)
        first = first or urljoin(manifest_base, uri)
    return res_match or first


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: Any, name: str) -> Any:
    return next((c for c in el if _local(c.tag) == name), None)


def _inherited(chain: list[Any], name: str) -> Any:
    return next(
        (found for el in chain if el is not None and (found := _child(el, name)) is not None), None
    )


def _adaptation_kind(aset: Any, rep: Any) -> str:
    raw = str(aset.get("contentType") or "").lower()
    if raw in ("video", "audio", "text", "image"):
        return raw
    head, _, _ = str(aset.get("mimeType") or rep.get("mimeType") or "").lower().partition("/")
    return head if head in ("video", "audio", "text", "image") else ""


def mpd_segment_counts(text: str) -> dict[tuple[str, str], int]:
    try:
        root = SafeET.fromstring(text.encode("utf-8", "replace"))
    except Exception:
        return {}
    if str(root.get("type") or "static") == "dynamic":
        return {}
    periods = [el for el in root.iter() if _local(el.tag) == "Period"]
    counts: dict[tuple[str, str], int] = {}
    for period in periods:
        period_dur = as_duration(period.get("duration"))
        if period_dur is None and len(periods) == 1:
            period_dur = as_duration(root.get("mediaPresentationDuration"))
        for aset in (el for el in period if _local(el.tag) == "AdaptationSet"):
            for rep in (el for el in aset if _local(el.tag) == "Representation"):
                rep_id = str(rep.get("id") or "")
                if not rep_id:
                    continue
                chain = [rep, aset, period, root]
                count: int | None = None
                if (tpl := _inherited(chain, "SegmentTemplate")) is not None:
                    if (tl := _child(tpl, "SegmentTimeline")) is not None:
                        count = (
                            sum(int(e.get("r") or 0) + 1 for e in tl if _local(e.tag) == "S")
                            or None
                        )
                    else:
                        seg_secs = as_float(tpl.get("duration"))
                        timescale = as_float(tpl.get("timescale")) or 1.0
                        if seg_secs and period_dur:
                            count = max(1, math.ceil(period_dur / (seg_secs / timescale)))
                elif (slist := _inherited(chain, "SegmentList")) is not None:
                    count = sum(1 for el in slist if _local(el.tag) == "SegmentURL") or None
                if count:
                    key = (_adaptation_kind(aset, rep), rep_id)
                    counts[key] = counts.get(key, 0) + count
    return counts


def _manifest_title(url: str) -> str:
    stem = urlsplit(url).path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    cleaned = re.sub(r"[_-]+", " ", stem).strip()
    return (
        cleaned
        if cleaned and cleaned.lower() not in ("master", "manifest", "playlist", "index")
        else "Stream"
    )


def inventory_from_native(
    fetched: FetchedManifest, native: NativeFormats, title: str | None = None
) -> tuple[StreamInventory, dict[str, EngineTrack], dict[str, SubtitlePlan]]:
    live, protection, duration = text_facts(fetched.protocol, fetched.text)
    hls_segs = hls_segment_count(fetched.text) if fetched.protocol == StreamProtocol.HLS else None
    dash_segs = mpd_segment_counts(fetched.text) if fetched.protocol == StreamProtocol.DASH else {}
    source_id = build_source_id(fetched.url)
    revision = opaque_id("rev", fetched.text)
    tracks: list[StreamTrack] = []
    engine: dict[str, EngineTrack] = {}
    subtitles: dict[str, SubtitlePlan] = {}
    seen: set[str] = set()

    for fmt in native.formats:
        url = str(fmt.get("url") or "")
        if not url:
            continue
        vcodec = str(fmt.get("vcodec") or "")
        acodec = str(fmt.get("acodec") or "")
        if vcodec not in ("", "none"):
            kind, muxed, prefix = TrackKind.VIDEO, acodec not in ("", "none"), "v"
        elif acodec not in ("", "none") or vcodec == "none":
            kind, muxed, prefix = TrackKind.AUDIO, False, "a"
        else:
            kind, muxed, prefix = TrackKind.VIDEO, True, "v"
        fid = str(fmt.get("format_id") or "")
        segments = (
            dash_segs.get((str(kind), fid.rsplit("-", 1)[-1]))
            or dash_segs.get(("", fid.rsplit("-", 1)[-1]))
            if fetched.protocol == StreamProtocol.DASH
            else hls_segs
        )
        base = opaque_id(prefix, fid or url)
        track_id = base
        suffix = 2
        while track_id in seen:
            track_id = f"{base}_{suffix}"
            suffix += 1
        seen.add(track_id)
        track = StreamTrack(
            id=track_id,
            kind=kind,
            codecs=join_codecs(vcodec, acodec),
            width=fmt.get("width"),
            height=fmt.get("height") or height_from_url(url),
            frame_rate=fmt.get("fps"),
            dynamic_range=fmt.get("dynamic_range"),
            language=fmt.get("language"),
            name=fmt.get("format_note") or fmt.get("format"),
            role=fmt.get("role"),
            channels=fmt.get("audio_channels"),
            sample_rate=fmt.get("asr"),
            bandwidth=_bandwidth(fmt),
            average_bandwidth=_bandwidth(fmt),
            default=bool(fmt.get("default")),
            forced=bool(fmt.get("forced")),
            group=fmt.get("group"),
            protection=protection,
            availability=str(Availability.LISTED),
            segmented=True,
            segments=segments,
            muxed=muxed,
            video_only=kind == TrackKind.VIDEO and not muxed,
            iframe=bool(fmt.get("iframe")),
        )
        tracks.append(track)
        engine[track_id] = EngineTrack(
            track_id=track_id,
            kind=str(kind),
            format_id=fid,
            url=url,
            protocol=str(
                fmt.get("protocol")
                or (
                    "m3u8_native"
                    if fetched.protocol == StreamProtocol.HLS
                    else "http_dash_segments"
                )
            ),
            ext=str(fmt.get("ext") or "") or None,
            language=track.language,
            name=track.name,
            codecs=track.codecs,
            width=track.width,
            height=track.height,
            group=track.group,
            muxed=track.muxed,
            iframe=track.iframe,
        )

    for lang, entries in native.subtitles.items():
        for entry in entries or ():
            if not isinstance(entry, dict) or not (url := str(entry.get("url") or "")):
                continue
            track_id = opaque_id("s", str(lang), url)
            track = StreamTrack(
                id=track_id,
                kind=TrackKind.SUBTITLE,
                language=str(lang),
                name=entry.get("name"),
                protection=str(Protection.CLEAR),
                availability=str(Availability.LISTED),
                segmented=bool(entry.get("protocol") and "segments" in str(entry["protocol"])),
                forced=bool(entry.get("forced")),
            )
            tracks.append(track)
            subtitles[track_id] = SubtitlePlan(
                track_id=track_id,
                lang=str(lang),
                name=track.name,
                url=url,
                ext=str(entry.get("ext") or "vtt"),
                protocol=str(entry.get("protocol") or "") or None,
                forced=track.forced,
                entry=dict(entry),
            )

    source_tracks = list(tracks)
    filtered = [
        t
        for t in tracks
        if t.kind not in (TrackKind.VIDEO, TrackKind.AUDIO)
        or not is_below_floor(
            t,
            duration,
            min_height=MIN_VIDEO_HEIGHT,
            include_unknown=True,
            is_audio=t.kind != TrackKind.VIDEO,
        )
    ]
    if not any(t.kind in (TrackKind.VIDEO, TrackKind.AUDIO) for t in filtered):
        filtered = []
        subtitles.clear()
    support = None
    if protection == Protection.UNSUPPORTED:
        support = "protected media"
    elif not filtered:
        short = duration is not None and 0 < duration < MIN_VIDEO_DURATION_SECS
        if short or not any(t.kind in (TrackKind.VIDEO, TrackKind.AUDIO) for t in source_tracks):
            support = "no selectable tracks in this manifest"
    inv = StreamInventory(
        source_id=source_id,
        revision=revision,
        protocol=fetched.protocol,
        title=title or _manifest_title(fetched.url),
        duration_secs=duration,
        tracks=sort_stream_tracks(filtered),
        source_tracks=source_tracks,
        warnings=[],
        live=live,
        protection=protection,
        support=support,
    )
    return inv, engine, subtitles
