"""Quality ordering, floor filtering, candidate dedupe, and probe wire shaping.

Note: probe items internally use camelCase keys matching `schema/wire.py` so
converting across the WebSocket boundary requires zero key translation.
"""

from __future__ import annotations

import contextlib
import copy
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from functools import lru_cache, partial
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from ..net import host_of
from ..schema.taxonomy import (
    ALL_AUDIO_EXTS,
    ALL_VIDEO_EXTS,
    LOW_TITLE_SOURCES,
)
from ..schema.taxonomy import MEDIA_EXTS as _MEDIA_EXTS
from ..schema.wire import ExtractOptions
from .classify import (
    HARD_JUNK,
    container_of,
    dedup_key,
    expires_at_from_url,
    height_from_url,
    is_media_url,
    is_multi_query,
    is_stream_format,
    junk_kind,
    media_kind_of,
    media_role,
    path_key,
    site_asset,
    stream_protocol_of,
    url_parts,
)

MAX_FORMATS = 16
MAX_CANDIDATES = 12
MIN_VIDEO_HEIGHT = 360
MIN_VIDEO_DURATION_SECS = 20.0

_MIN_VIDEO_BPS = 16_000
_MIN_BITRATE_CHECK_SECS = 60.0
_TIER_MASTER = 0
_TIER_PROGRESSIVE = 1
_ROLE_TIER = {"master": _TIER_MASTER, "progressive": _TIER_PROGRESSIVE, "variant": 2, "audio": 3}

_CONTAINER_RANKS: dict[str, int] = {
    "mp4": 9,
    "mkv": 8,
    "webm": 7,
    "mov": 6,
    "m4v": 5,
    "ts": 4,
    "m2ts": 4,
    "flv": 3,
    "avi": 2,
    "wmv": 1,
    "mpg": 1,
    "mpeg": 1,
}
_AVAILABILITY_RANKS: dict[str, float] = {
    "verified": 4.0,
    "listed": 3.0,
    "unknown": 2.0,
    "inaccessible": 1.0,
    "unsupported": 0.0,
}
_PROTECTION_RANKS: dict[str, float] = {
    "clear": 4.0,
    "aes-128": 3.0,
    "unknown": 2.0,
    "unsupported": 0.0,
}
_HDR_RANKS: dict[str, int] = {
    "dolbyvision": 7,
    "hdr12": 6,
    "hdr10plus": 5,
    "hdr10": 4,
    "hlg": 3,
    "sdr": 2,
}
_CODEC_RANKS_COMPAT: dict[str, int] = {
    "h264": 7,
    "avc": 7,
    "avc1": 7,
    "hevc": 6,
    "h265": 6,
    "hvc1": 6,
    "hev1": 6,
    "vp9": 5,
    "vp09": 5,
    "av1": 3,
    "av01": 3,
    "vp8": 2,
    "theora": 1,
    "h263": 1,
}
_CODEC_RANKS_EFFICIENCY: dict[str, int] = {
    "av1": 7,
    "av01": 7,
    "hevc": 6,
    "h265": 6,
    "hvc1": 6,
    "hev1": 6,
    "vp9": 4,
    "vp09": 4,
    "h264": 3,
    "avc": 3,
    "avc1": 3,
    "vp8": 2,
    "theora": 1,
    "h263": 1,
}
_AUDIO_CODEC_RANKS: dict[str, int] = {
    "flac": 9,
    "alac": 9,
    "pcm": 8,
    "wav": 8,
    "aiff": 8,
    "opus": 7,
    "vorbis": 6,
    "aac": 5,
    "mp4a": 5,
    "mp3": 4,
    "mp3a": 4,
    "ac4": 3,
    "eac3": 3,
    "ec3": 3,
    "ac3": 3,
}
_STREAM_ACCESS_PARAMS = frozenset(
    {
        "auth",
        "e",
        "exp",
        "expires",
        "expire",
        "expiry",
        "hdnea",
        "iat",
        "issued",
        "jwt",
        "key-pair-id",
        "policy",
        "s",
        "sig",
        "sign",
        "signature",
        "st",
        "start",
        "starts",
        "token",
        "valid_until",
        "validuntil",
    }
)
_STREAM_FAMILY_GENERIC = frozenset(
    {
        "master",
        "manifest",
        "multivariant",
        "multi",
        "playlist",
        "index",
        "chunklist",
        "media",
        "stream",
        "hls",
        "dash",
        "video",
        "audio",
    }
)
_DIM_TOKEN_RE = re.compile(r"\d{3,4}x\d{3,4}")
_RES_TOKEN_RE = re.compile(r"\d{3,4}p")
_FAMILY_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_FAMILY_INDEX_RE = re.compile(r"[va]?\d+")
_FAMILY_DIR_RE = re.compile(r"(?:\d{3,4}p|\d{3,4}x\d{3,4}|[va]?\d+|\d+k|rendition\d*)")
_QUALITY_KEYS = ("height", "width", "bandwidth", "label", "fps", "hdr", "channels", "sampleRate")


def _field(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _quality(source: Any) -> dict[str, Any]:
    q = _field(source, "quality")
    return q if isinstance(q, dict) else {}


def _num(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except TypeError, ValueError:
        return 0.0


def _split_codecs(codecs: Any) -> list[str]:
    if not isinstance(codecs, str):
        return []
    return [part.strip() for part in codecs.split(",") if part.strip()]


def _height(source: Any) -> float:
    return _num(_quality(source).get("height") or _field(source, "height"))


def _width(source: Any) -> float:
    return _num(_quality(source).get("width") or _field(source, "width"))


def _resolution(source: Any) -> float:
    h, w = _height(source), _width(source)
    return min(h, w) if h and w else h


def _fps(source: Any) -> float:
    return _num(_quality(source).get("fps") or _field(source, "frame_rate"))


def _bandwidth(source: Any) -> float:
    return _num(
        _quality(source).get("bandwidth")
        or _field(source, "bandwidth")
        or _field(source, "average_bandwidth")
    )


def _channels(source: Any) -> float:
    return _num(_quality(source).get("channels") or _field(source, "channels"))


def _sample_rate(source: Any) -> float:
    return _num(_quality(source).get("sampleRate") or _field(source, "sample_rate"))


def _probed_size(source: Any) -> float:
    q = _quality(source)
    val = q.get("probedSize")
    if val is None:
        val = _field(source, "probedSize")
    return _num(val)


def _desc(values: tuple[float, ...]) -> tuple[float, ...]:
    return tuple(-v for v in values)


@lru_cache(maxsize=2048)
def canonical_stream_key(url: str) -> str:
    """Access-independent identity of a manifest URL (drops signed query params)."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    pairs = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        low = key.lower()
        if (low in {"s", "e", "st"} and not value.isdigit()) or (
            low not in _STREAM_ACCESS_PARAMS and not low.startswith("x-amz-")
        ):
            pairs.append((low, value))
    return parsed._replace(
        netloc=parsed.netloc.lower(), query=urlencode(sorted(pairs)), fragment=""
    ).geturl()


def _canonical_page_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    return parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        path=parsed.path.rstrip("/") or "/",
        fragment="",
    ).geturl()


def availability_rank(value: Any) -> float:
    return _AVAILABILITY_RANKS.get(str(value or "unknown").lower(), 2.0)


def protection_rank(value: Any) -> float:
    return _PROTECTION_RANKS.get(str(value or "unknown").lower(), 1.0)


def hdr_identity(source: Any) -> str:
    raw = _quality(source).get("hdr") or _field(source, "dynamic_range")
    norm = ""
    if isinstance(raw, str) and raw.strip():
        norm = raw.lower().replace(" ", "").replace("_", "").replace("-", "")
    codecs = str(_quality(source).get("codecs") or _field(source, "codecs") or "").lower()
    if not norm and codecs.split(".", 1)[0] in {"dvhe", "dvh1"}:
        norm = "dolbyvision"
    if "dolbyvision" in norm or "dovi" in norm or norm.startswith("dv"):
        return "dolbyvision"
    if "hdr12" in norm:
        return "hdr12"
    if "hdr10plus" in norm or "hdr10+" in norm:
        return "hdr10plus"
    if "hdr10" in norm or norm == "pq":
        return "hdr10"
    if "hlg" in norm:
        return "hlg"
    if "sdr" in norm:
        return "sdr"
    return norm


def _hdr_rank(source: Any) -> int:
    ident = hdr_identity(source)
    return _HDR_RANKS.get(ident, 1) if ident else 0


def _video_codec_rank(codecs: Any, priority: str = "efficiency") -> int:
    parts = _split_codecs(codecs)
    if not parts:
        return 0
    first = parts[0].lower()
    codec = first.split(".", 1)[0]
    if priority == "compatibility":
        rank = _CODEC_RANKS_COMPAT.get(codec, 0)
        return rank + 1 if first.startswith(("vp09.02", "vp9.2")) else rank
    if first.startswith(("vp09.02", "vp9.2")):
        return 5
    return _CODEC_RANKS_EFFICIENCY.get(codec, 0)


def _audio_codec_rank(codecs: Any, *, video_row: bool = False) -> int:
    parts = _split_codecs(codecs)
    if not parts:
        return 0
    pick = parts[1] if video_row and len(parts) > 1 else parts[0]
    codec = pick.lower().split(".", 1)[0]
    if codec in _AUDIO_CODEC_RANKS:
        return _AUDIO_CODEC_RANKS[codec]
    return 2 if codec.startswith("dts") else 0


def _is_muxed(source: Any) -> bool:
    flag = _field(source, "muxed")
    if flag is not None:
        return bool(flag)
    return len(_split_codecs(_field(source, "codecs") or _quality(source).get("codecs"))) > 1


def rendition_slot_of(source: Any) -> tuple[float, float, str, str, str, str] | None:
    res = _resolution(source)
    if res <= 0:
        return None
    return (
        res,
        round(_fps(source), 3),
        hdr_identity(source),
        str(_field(source, "role") or "").lower(),
        str(_field(source, "language") or "").lower(),
        str(_field(source, "group") or "").lower(),
    )


def is_below_floor(
    source: Any,
    duration: float | None,
    *,
    min_height: int = MIN_VIDEO_HEIGHT,
    include_unknown: bool = True,
    is_audio: bool | None = None,
) -> bool:
    if duration is not None and 0 < duration < MIN_VIDEO_DURATION_SECS:
        return True
    audio = (_field(source, "kind") == "audio") if is_audio is None else is_audio
    if audio:
        return False
    res = _resolution(source)
    if res <= 0:
        return not include_unknown
    return min_height > 0 and res < min_height


def below_floor(
    link: dict[str, Any],
    duration: float | None,
    min_height: int = MIN_VIDEO_HEIGHT,
    include_unknown: bool = True,
) -> bool:
    return is_below_floor(
        link,
        duration,
        min_height=min_height,
        include_unknown=include_unknown,
        is_audio=link.get("kind") == "audio",
    )


def _video_core(
    source: Any,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
) -> tuple[float, ...]:
    codecs = _quality(source).get("codecs") or _field(source, "codecs")
    bitrate = _bandwidth(source)
    codec_rank = float(_video_codec_rank(codecs, codec_priority))
    primary, secondary = (
        (bitrate, codec_rank) if rendition_priority == "bitrate" else (codec_rank, bitrate)
    )
    return (
        _resolution(source),
        _fps(source),
        float(_hdr_rank(source)),
        primary,
        secondary,
        _channels(source),
        _sample_rate(source),
        float(_audio_codec_rank(codecs, video_row=True)),
        1.0 if _is_muxed(source) else 0.0,
    )


def _video_key(
    source: Any,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
) -> tuple[float, ...]:
    return (*_video_core(source, codec_priority, rendition_priority), _probed_size(source))


def _audio_key(source: Any) -> tuple[float, ...]:
    codecs = _quality(source).get("codecs") or _field(source, "codecs")
    return (
        _bandwidth(source),
        _channels(source),
        _sample_rate(source),
        float(_audio_codec_rank(codecs)),
        _probed_size(source),
    )


def stream_video_quality_key(
    track: Any,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
) -> tuple[float, ...]:
    return _video_core(track, codec_priority, rendition_priority)


def stream_audio_quality_key(track: Any) -> tuple[float, ...]:
    return (
        _bandwidth(track),
        _channels(track),
        _sample_rate(track),
        float(_audio_codec_rank(_field(track, "codecs"))),
    )


def _track_playable(track: Any) -> float:
    return (
        0.0
        if str(_field(track, "availability") or "unknown").lower()
        in {"inaccessible", "unsupported"}
        else 1.0
    )


def _stream_video_order_key(
    track: Any,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
) -> tuple[float, ...]:
    return (
        _track_playable(track),
        *stream_video_quality_key(track, codec_priority, rendition_priority),
        availability_rank(_field(track, "availability")),
    )


def _stream_audio_order_key(track: Any) -> tuple[float, ...]:
    return (
        _track_playable(track),
        *stream_audio_quality_key(track),
        availability_rank(_field(track, "availability")),
        1.0 if _field(track, "default") else 0.0,
    )


def _best_per_rendition(tracks: list[Any], *, dedupe: bool) -> list[Any]:
    if not dedupe:
        return tracks
    seen: set[tuple[float, float, str, str, str, str]] = set()
    out = []
    for track in tracks:
        slot = rendition_slot_of(track)
        if slot is not None:
            if slot in seen:
                continue
            seen.add(slot)
        out.append(track)
    return out


def sort_stream_tracks(
    tracks: list[Any],
    *,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
    dedupe_renditions: bool = True,
) -> list[Any]:
    videos = [t for t in tracks if _field(t, "kind") == "video"]
    audios = [t for t in tracks if _field(t, "kind") == "audio"]
    subs = [t for t in tracks if _field(t, "kind") == "subtitle"]
    others = [t for t in tracks if _field(t, "kind") not in {"video", "audio", "subtitle"}]
    key_fn = partial(
        _stream_video_order_key,
        codec_priority=codec_priority,
        rendition_priority=rendition_priority,
    )
    playable = _best_per_rendition(
        sorted((t for t in videos if not _field(t, "iframe")), key=key_fn, reverse=True),
        dedupe=dedupe_renditions,
    )
    iframes = _best_per_rendition(
        sorted((t for t in videos if _field(t, "iframe")), key=key_fn, reverse=True),
        dedupe=dedupe_renditions,
    )
    audios.sort(key=_stream_audio_order_key, reverse=True)
    subs.sort(
        key=lambda t: (
            0.0 if _field(t, "default") else 1.0,
            str(_field(t, "language") or ""),
            str(_field(t, "name") or ""),
        )
    )
    return [*playable, *iframes, *audios, *subs, *others]


def _item_playable(stream: Any) -> float:
    if stream is None:
        return 1.0
    if _field(stream, "support") or _field(stream, "live") is True:
        return 0.0
    if str(_field(stream, "protection") or "").lower() == "unsupported":
        return 0.0
    return 1.0


def _item_quality_key(item: Mapping[str, Any]) -> tuple[float, ...]:
    stream = item.get("stream")
    playable = _item_playable(stream)
    tracks = _field(stream, "tracks") or []
    if tracks:
        videos = [t for t in tracks if _field(t, "kind") == "video" and not _field(t, "iframe")]
        if videos:
            best = max(videos, key=_stream_video_order_key)
            return (playable, 1.0, *_video_core(best), 1.0, 0.0)
        audios = [t for t in tracks if _field(t, "kind") == "audio"]
        if audios:
            best = max(audios, key=_stream_audio_order_key)
            return (playable, 0.0, *stream_audio_quality_key(best), 1.0, 0.0)
    formats = item.get("formats") or []
    videos = [f for f in formats if f.get("kind") != "audio"]
    if videos:
        best = max(videos, key=_video_key)
        return (playable, 1.0, *_video_core(best), 0.0, _probed_size(best))
    if formats:
        best = max(formats, key=_audio_key)
        return (
            playable,
            0.0,
            _bandwidth(best),
            _channels(best),
            _sample_rate(best),
            float(_audio_codec_rank(_quality(best).get("codecs") or _field(best, "codecs"))),
            0.0,
            _probed_size(best),
        )
    return (0.0, 0.0)


def order_alternative_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, int], list[int]] = {}
    for idx, item in enumerate(items):
        title = str(item.get("title") or "").strip().lower()
        duration = item.get("durationSecs")
        page_url = str(item.get("pageUrl") or "")
        if not title or duration is None or not page_url:
            continue
        groups.setdefault(
            (_canonical_page_url(page_url), title, round(float(duration))), []
        ).append(idx)
    out = list(items)
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        members = sorted((items[i] for i in indexes), key=_item_quality_key, reverse=True)
        for idx, member in zip(indexes, members, strict=True):
            out[idx] = member
    return out


# ---- candidate dedupe & selection --------------------------------------------


def is_downloadable(link: dict[str, Any]) -> bool:
    url = str(link.get("url") or "")
    if not url.startswith(("http://", "https://")):
        return False
    drm = link.get("drm") or {}
    return drm.get("type") not in ("widevine", "play_ready", "fair_play", "unknown")


def has_media(page: dict[str, Any] | None) -> bool:
    if not page:
        return False
    return any(
        is_downloadable(fmt)
        for item in page.get("items") or ()
        for fmt in item.get("formats") or ()
    )


def stream_candidate_url(link: dict[str, Any]) -> str:
    return str(link.get("manifest_url") or link.get("url") or "")


def probe_key(url: str) -> str:
    _, query, _, ext = url_parts(url)
    return path_key(url) if ext in _MEDIA_EXTS and not is_multi_query(query) else dedup_key(url)


def _richness(link: dict[str, Any]) -> tuple[float, ...]:
    return (*_video_key(link), 1.0 if (link.get("quality") or {}).get("label") else 0.0)


def _merge_missing(dst: dict[str, Any], src: dict[str, Any]) -> None:
    qd = dst.setdefault("quality", {})
    qs = src.get("quality") or {}
    if isinstance(qd, dict):
        for k in _QUALITY_KEYS:
            if qd.get(k) is None and qs.get(k) is not None:
                qd[k] = qs[k]
    for k in ("container", "codecs", "probedSize", "reprId", "protocol", "streamRole"):
        if dst.get(k) is None and src.get(k) is not None:
            dst[k] = src[k]
    if src_headers := src.get("headers"):
        dst_headers = dst.setdefault("headers", {})
        if isinstance(dst_headers, dict):
            for k, v in src_headers.items():
                dst_headers.setdefault(k, v)


def _dedupe_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for link in links:
        stream = is_stream_format(link)
        url = stream_candidate_url(link) if stream else str(link.get("url") or "")
        key = canonical_stream_key(url) if stream else dedup_key(url)
        cur = by_key.get(key)
        if cur is None:
            by_key[key] = link
            order.append(key)
            continue
        signed = bool(urlsplit(url).query) if stream else False
        cur_signed = bool(urlsplit(str(cur.get("url") or "")).query) if stream else False
        if (signed, _richness(link)) > (cur_signed, _richness(cur)):
            _merge_missing(link, cur)
            by_key[key] = link
        else:
            _merge_missing(cur, link)
    return [by_key[k] for k in order]


def _stream_role(link: dict[str, Any]) -> str | None:
    explicit = str(link.get("streamRole") or link.get("stream_role") or "").lower()
    if explicit in ("master", "variant"):
        return explicit
    url = stream_candidate_url(link)
    kind = str(link.get("kind") or "").lower()
    proto = stream_protocol_of(url, kind, protocol=str(link.get("protocol") or "") or None)
    hint = proto or (kind if kind in ("hls", "hls-master", "dash") else None)
    role = media_role(url, hint)
    return role if role in ("master", "variant") else None


def _stream_family_key(link: dict[str, Any]) -> str | None:
    group = link.get("streamGroup") or link.get("stream_group")
    url = stream_candidate_url(link)
    if not stream_protocol_of(
        url, str(link.get("kind") or ""), protocol=str(link.get("protocol") or "") or None
    ):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    _, _, stem, _ = url_parts(url)
    cleaned = _RES_TOKEN_RE.sub(" ", _DIM_TOKEN_RE.sub(" ", unquote(stem).lower()))
    tokens = [
        tok
        for tok in _FAMILY_SPLIT_RE.split(cleaned)
        if tok and tok not in _STREAM_FAMILY_GENERIC and not _FAMILY_INDEX_RE.fullmatch(tok)
    ]
    dirs = parsed.path.rsplit("/", 1)[0].lower().split("/")
    while dirs and _FAMILY_DIR_RE.fullmatch(dirs[-1]):
        dirs.pop()
    family = f"{parsed.netloc.lower()}{'/'.join(dirs)}/{'-'.join(tokens)}"
    return f"{group}|{family}" if group else family


def _prefer_masters(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[tuple[dict[str, Any], str | None, str | None]] = []
    masters: set[str] = set()
    for link in links:
        role = _stream_role(link) if is_stream_format(link) else None
        group = _stream_family_key(link) if role in ("master", "variant") else None
        entries.append((link, role, group))
        if role == "master" and group:
            masters.add(group)
    return [
        link
        for link, role, group in entries
        if not (role == "variant" and group and group in masters)
    ]


def order_stream_candidates(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    streams = [
        link
        for link in links
        if isinstance(link, dict)
        and is_stream_format(link)
        and (_stream_role(link) == "master" or not below_floor(link, None))
    ]

    def sort_key(link: dict[str, Any]) -> tuple[float, ...]:
        role_rank = 0.0 if _stream_role(link) == "master" else 1.0
        proto_rank = (
            0.0
            if stream_protocol_of(
                stream_candidate_url(link),
                str(link.get("kind") or ""),
                protocol=str(link.get("protocol") or "") or None,
            )
            else 1.0
        )
        return (*_desc(_video_key(link)), role_rank, proto_rank)

    return sorted(_prefer_masters(_dedupe_links(streams)), key=sort_key)


def _role_tier(link: dict[str, Any]) -> int:
    return _ROLE_TIER.get(
        media_role(str(link.get("url") or ""), link.get("kind")) or "", _TIER_PROGRESSIVE
    )


def _is_media_row(link: dict[str, Any]) -> bool:
    url = str(link.get("url") or "")
    return media_role(url, link.get("kind")) is not None and junk_kind(url) not in HARD_JUNK


def order_candidates(
    links: list[dict[str, Any]], limit: int = MAX_CANDIDATES
) -> list[dict[str, Any]]:
    media = [link for link in links if _is_media_row(link)]
    media = _dedupe_links(media)
    media = [
        link
        for link in media
        if media_role(str(link.get("url") or ""), link.get("kind")) == "master"
        or not below_floor(link, None)
    ]
    media = _prefer_masters(media)
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for link in media:
        url = str(link.get("url") or "")
        key = canonical_stream_key(url) if is_stream_format(link) else probe_key(url)
        cur = by_key.get(key)
        if cur is None:
            by_key[key] = link
            order.append(key)
        elif (bool(urlsplit(url).query), _richness(link)) > (
            bool(urlsplit(str(cur.get("url") or "")).query),
            _richness(cur),
        ):
            _merge_missing(link, cur)
            by_key[key] = link
        else:
            _merge_missing(cur, link)
    out = [by_key[k] for k in order]
    out.sort(key=lambda link: (_role_tier(link), _desc(_video_key(link))))
    return out[:limit]


def _is_storyboard(link: dict[str, Any]) -> bool:
    return link.get("container") in ("mhtml", "json") or str(link.get("reprId") or "").startswith(
        "sb"
    )


def _impossible_size(link: dict[str, Any], duration: float | None) -> bool:
    if duration is None or duration < _MIN_BITRATE_CHECK_SECS or link.get("kind") == "audio":
        return False
    try:
        size = int(link.get("probedSize") or 0)
    except TypeError, ValueError:
        return False
    return size > 0 and size * 8 / duration < _MIN_VIDEO_BPS


def finalize_links(
    links: list[dict[str, Any]],
    duration: float | None = None,
    *,
    limit: int = MAX_FORMATS,
    drop_anonymous: bool = True,
    drop_junk: bool = True,
    min_height: int = MIN_VIDEO_HEIGHT,
    codec_priority: str = "efficiency",
    rendition_priority: str = "codec",
    dedupe_renditions: bool = True,
    include_unknown_resolution: bool = True,
) -> list[dict[str, Any]]:
    rows = [
        link
        for link in links
        if (
            _is_media_row(link)
            if drop_junk
            else media_role(str(link.get("url") or ""), link.get("kind")) is not None
        )
        and is_downloadable(link)
        and not _is_storyboard(link)
    ]
    rows = _dedupe_links(rows)
    rows = [
        link
        for link in rows
        if not below_floor(link, duration, min_height, include_unknown_resolution)
        and not _impossible_size(link, duration)
    ]
    auds = [link for link in rows if link.get("kind") == "audio"]
    videos = [link for link in rows if link.get("kind") != "audio"]
    if drop_anonymous and any(
        _height(link) or (link.get("quality") or {}).get("label") for link in videos
    ):
        videos = [
            link
            for link in videos
            if is_stream_format(link) or _height(link) or (link.get("quality") or {}).get("label")
        ]

    def row_key(link: dict[str, Any]) -> tuple[float, ...]:
        return (
            *_desc(_video_key(link, codec_priority, rendition_priority)),
            0.0 if link.get("container") or link.get("reprId") else 1.0,
            float(_role_tier(link)),
            -float(_CONTAINER_RANKS.get(str(link.get("container") or "").lower(), 0)),
        )

    keyed = [(row_key(link), link) for link in videos]
    if dedupe_renditions:
        slots: dict[Any, tuple[tuple[float, ...], dict[str, Any]]] = {}
        for key, link in keyed:
            slot = rendition_slot_of(link) or (
                int((link.get("quality") or {}).get("bandwidth") or 0) or str(link.get("url") or "")
            )
            cur = slots.get(slot)
            if cur is None or key < cur[0]:
                slots[slot] = (key, link)
        keyed = list(slots.values())
    keyed.sort(key=lambda pair: pair[0])
    out = [link for _, link in keyed[: (limit - 1 if auds else limit)]]
    if auds:
        out.append(max(auds, key=_audio_key))
    for row in out:
        if "expiresAt" not in row and (expires := expires_at_from_url(str(row.get("url") or ""))):
            row["expiresAt"] = expires
    return out


def merge_probe_metadata(rows: list[dict[str, Any]], probed: list[dict[str, Any]]) -> None:
    by_key = {dedup_key(str(r.get("url") or "")): r for r in probed if r.get("url")}
    for row in rows:
        match = by_key.get(dedup_key(str(row.get("url") or "")))
        if match is None:
            continue
        dst_q = row.setdefault("quality", {})
        src_q = match.get("quality") or {}
        if isinstance(dst_q, dict):
            for k in _QUALITY_KEYS:
                if dst_q.get(k) is None and src_q.get(k) is not None:
                    dst_q[k] = copy.deepcopy(src_q[k])
        for k in ("container", "codecs", "probedSize", "reprId", "protocol"):
            if row.get(k) is None and match.get(k) is not None:
                row[k] = copy.deepcopy(match[k])


# ---- wire shaping (camelCase) ------------------------------------------------


def public_format_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    public = []
    for row in rows:
        clean = {k: copy.deepcopy(v) for k, v in row.items() if not k.startswith("_")}
        if isinstance(q := clean.get("quality"), dict):
            clean["quality"] = {k: v for k, v in q.items() if not str(k).startswith("_")}
        public.append(clean)
    return public


def join_codecs(*parts: str | None) -> str | None:
    codecs: list[str] = []
    for part in parts:
        for codec in (part or "").split(","):
            codec = codec.strip()
            if codec and len(codec) <= 64 and codec.lower() not in ("none", "unknown"):
                codecs.append(codec)
    return ", ".join(codecs[:8]) or None


def _best_audio(
    formats: list[dict[str, Any]], duration: float | None, pick: Any
) -> tuple[int, float]:
    auds = [
        f
        for f in formats
        if f.get("vcodec") == "none"
        and f.get("acodec") not in (None, "none")
        and f.get("url")
        and not f.get("has_drm")
        and not is_stream_format(f)
    ]
    if not auds:
        return 0, 0.0
    best = None
    if pick is not None:
        with contextlib.suppress(Exception):
            best = next((f for f in pick({"formats": formats}) if f in auds), None)
    if best is None:
        best = max(auds, key=lambda f: f.get("tbr") or f.get("abr") or 0)
    tbr = float(best.get("tbr") or best.get("abr") or 0.0)
    size = best.get("filesize") or best.get("filesize_approx")
    if not size and tbr and duration:
        size = tbr * 1000 * duration / 8
    return int(size or 0), tbr


def format_link(
    fmt: dict[str, Any],
    referer: str | None,
    audio: tuple[int, float] = (0, 0.0),
) -> dict[str, Any] | None:
    url = fmt.get("url")
    if not url or url.startswith("data:") or is_stream_format(fmt):
        return None
    if fmt.get("ext") in ("mhtml", "json") or str(fmt.get("format_id", "")).startswith("sb"):
        return None
    pair = fmt.get("vcodec") not in (None, "none") and fmt.get("acodec") in (None, "none")
    audio_only = fmt.get("vcodec") in (None, "none") and fmt.get("acodec") not in (None, "none")
    link: dict[str, Any] = {
        "url": url,
        "kind": media_kind_of(url, "audio" if audio_only else None),
    }
    quality: dict[str, Any] = {}
    if height := fmt.get("height") or height_from_url(url):
        quality["height"] = height
    if width := fmt.get("width"):
        with contextlib.suppress(TypeError, ValueError):
            quality["width"] = int(width)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if pair:
        tbr = (tbr or 0) + audio[1]
    if tbr:
        quality["bandwidth"] = int(tbr * 1000)
    if fps := fmt.get("fps"):
        with contextlib.suppress(TypeError, ValueError):
            quality["fps"] = float(fps)
    if dynamic_range := fmt.get("dynamic_range"):
        quality["hdr"] = str(dynamic_range)
    if channels := fmt.get("audio_channels"):
        with contextlib.suppress(TypeError, ValueError):
            quality["channels"] = int(channels)
    if sample_rate := fmt.get("asr"):
        with contextlib.suppress(TypeError, ValueError):
            quality["sampleRate"] = int(sample_rate)
    if label := fmt.get("format_note") or fmt.get("format"):
        quality["label"] = str(label)
    if quality:
        link["quality"] = quality
    ext = str(fmt.get("ext") or "").lower()
    container = ext if ext in (ALL_VIDEO_EXTS | ALL_AUDIO_EXTS) else container_of(str(url))
    if container:
        link["container"] = container
    if codecs := join_codecs(fmt.get("vcodec"), fmt.get("acodec")):
        link["codecs"] = codecs
    if ref := (fmt.get("http_headers") or {}).get("Referer") or referer:
        link["headers"] = {"referer": ref}
    if fmt.get("has_drm"):
        link["drm"] = {"type": "unknown", "scheme": "drm"}
    raw_proto = str(fmt.get("protocol") or "").lower()
    proto = {"m3u8_native": "hls", "m3u8": "hls", "http_dash_segments": "dash"}.get(
        raw_proto, str(fmt.get("protocol") or "")
    )
    if proto:
        link["protocol"] = proto
    if fmt.get("format_id"):
        link["reprId"] = str(fmt["format_id"])
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and pair:
        size += audio[0]
    if size:
        link["probedSize"] = int(size)
    return link


def pick_thumbnail(info: dict[str, Any]) -> str | None:
    if (thumb := info.get("thumbnail")) and not site_asset(str(thumb)):
        return str(thumb)
    for cand in reversed(info.get("thumbnails") or ()):
        url = cand.get("url") if isinstance(cand, dict) else None
        if url and not site_asset(str(url)):
            return str(url)
    return None


def _subtitle_tracks(info: dict[str, Any]) -> list[dict[str, Any]]:
    tracks: list[dict[str, Any]] = []
    for lang, entries in (info.get("subtitles") or {}).items():
        for entry in entries or ():
            url = entry.get("url")
            if not url:
                continue
            track: dict[str, Any] = {"url": str(url)}
            if lang:
                track["lang"] = str(lang)
            if name := entry.get("name"):
                track["name"] = str(name)
            tracks.append(track)
    return tracks


def media_item(
    info: dict[str, Any], referer: str | None, pick: Any = None, *, drop_junk: bool = True
) -> dict[str, Any] | None:
    raw_formats: list[dict[str, Any]] = list(info.get("formats") or ())
    if not raw_formats:
        direct_url = str(info.get("url") or "")
        if direct_url and is_media_url(direct_url) and not is_stream_format(info):
            raw_formats = [info]
    audio = _best_audio(raw_formats, info.get("duration"), pick)
    shaped = [
        (link, bool(fmt.get("__needs_testing")))
        for fmt in raw_formats
        if (link := format_link(fmt, referer, audio))
    ]
    if not shaped:
        return None
    video_flags = [flag for link, flag in shaped if link.get("kind") != "audio"]
    has_manifest = any(is_stream_format(fmt) for fmt in raw_formats)
    if video_flags and all(video_flags) and has_manifest:
        return None
    source_formats = public_format_rows([link for link, _ in shaped])
    formats = finalize_links(
        [link for link, _ in shaped],
        info.get("duration"),
        drop_anonymous=False,
        drop_junk=drop_junk,
    )
    duration = info.get("duration")
    short_media = duration is not None and 0 < duration < MIN_VIDEO_DURATION_SECS
    if not formats and (short_media or not any(below_floor(link, duration) for link, _ in shaped)):
        return None
    item: dict[str, Any] = {
        "id": str(info.get("id") or info.get("webpage_url") or ""),
        "pageUrl": info.get("webpage_url") or info.get("original_url") or "",
        "formats": formats,
        "sourceFormats": source_formats,
    }
    if info.get("title"):
        item["title"] = info["title"]
    if duration:
        item["durationSecs"] = float(duration)
    if desc := info.get("description"):
        item["description"] = str(desc)[:2000]
    if uploader := info.get("uploader") or info.get("channel") or info.get("creator"):
        item["uploader"] = str(uploader)[:200]
    published = info.get("timestamp") or info.get("release_timestamp")
    date = str(info.get("upload_date") or "")
    if not published and len(date) == 8 and date.isdigit():
        with contextlib.suppress(ValueError):
            published = int(datetime(int(date[:4]), int(date[4:6]), int(date[6:])).timestamp())
    if published:
        with contextlib.suppress(TypeError, ValueError):
            item["publishedAt"] = int(published)
    for key in ("width", "height"):
        if (val := info.get(key)) is not None:
            item[key] = int(val)
        else:
            nums = [
                int(v)
                for fmt in formats
                if isinstance(v := (fmt.get("quality") or {}).get(key), (int, float)) and v
            ]
            if nums:
                item[key] = max(nums)
    if thumb := pick_thumbnail(info):
        item["thumbnail"] = thumb
    if subs := _subtitle_tracks(info):
        item["subtitles"] = subs
    return item


def playlist_info(info: dict[str, Any], entries: Iterable[Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        it: dict[str, Any] = {
            "index": int(entry.get("playlist_index") or idx + 1),
            "id": str(entry.get("id") or ""),
            "url": str(entry.get("url") or entry.get("webpage_url") or ""),
            "title": str(entry.get("title") or ""),
        }
        if key := entry.get("ie_key"):
            it["ieKey"] = str(key)
        if entry.get("duration"):
            it["durationSecs"] = float(entry["duration"])
        if thumb := pick_thumbnail(entry):
            it["thumbnail"] = thumb
        items.append(it)
    return {
        "id": str(info.get("id") or ""),
        "title": str(info.get("title") or ""),
        "url": str(info.get("webpage_url") or info.get("original_url") or ""),
        "count": int(info.get("playlist_count") or len(items)),
        "entries": items,
    }


def pick_page_title(
    page_meta: dict[str, Any] | None,
    opts: ExtractOptions,
    page_url: str | None = None,
) -> str | None:
    meta = page_meta or {}
    meta_title = (meta.get("title") or "").strip()
    source = (meta.get("title_source") or "").strip().lower()
    ext_title = (opts.title or "").strip() or None
    if meta_title and source not in LOW_TITLE_SOURCES:
        return meta_title
    if not ext_title:
        return meta_title or None
    if meta_title:
        label = host_of(page_url).split(".")[0] if page_url else ""
        ext_norm = re.sub(r"[^a-z0-9]", "", ext_title.lower())
        if label and ext_norm and (ext_norm == label or ext_norm in label):
            return meta_title
        meta_l, ext_l = meta_title.lower(), ext_title.lower()
        if meta_l != ext_l and (meta_l.startswith(ext_l) or meta_l.endswith(ext_l)):
            return meta_title
    return ext_title
