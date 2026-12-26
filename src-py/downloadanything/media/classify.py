"""Pure URL identity, expiry, media classification, and junk/asset filters."""

from __future__ import annotations

import calendar
import contextlib
import re
import time
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from ..schema.taxonomy import (
    ALL_AUDIO_EXTS,
    ALL_VIDEO_EXTS,
    DASH_EXTS,
    HLS_EXTS,
    IMAGE_EXTS,
    MASTER_STEMS,
    MEDIA_EXTS,
    MEDIA_SIGNAL_TOKENS,
    MIME_CONTAINERS,
    PLAYLIST_EXTS,
    SCRIPT_EXTS,
    SEGMENT_STEMS_TRANSPORT,
    TRANSPORT_EXTS,
)

_HLS_SET = frozenset(HLS_EXTS)
_DASH_SET = frozenset(DASH_EXTS)
_PLAYLIST_SET = frozenset(PLAYLIST_EXTS)
_IMAGE_SET = frozenset(IMAGE_EXTS)
_SCRIPT_SET = frozenset(SCRIPT_EXTS)
_TRANSPORT_SET = frozenset(TRANSPORT_EXTS)
_EXPIRY_KEYS = ("expires", "expire", "expiry", "exp", "e", "valid_until", "validuntil")
_START_KEYS = ("s", "st", "start", "starts", "issued", "iat")
_MAX_EXPIRY_SECS = 30 * 86_400

_MULTI_QUERY_RE = re.compile(r"(?:^|[/&])multi=", re.I)
_MANIFEST_QUERY = ("format=m3u8", "format=mpd", "type=m3u8", "type=mpd")
_INIT_DIGITS_RE = re.compile(r"init\d+")
_QUERY_MPD_RE = re.compile(r"\.mpd(?:$|[?&#])")
_QUERY_M3U8_RE = re.compile(r"\.(?:m3u8|m3u)(?:$|[?&#])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_RESOLUTION_RE = re.compile(r"(?:^|[^0-9])(\d{3,4})p(?:[^0-9]|$)", re.I)
_DIMENSIONS_RE = re.compile(r"(?:^|[^0-9])(\d{3,4})x(\d{3,4})(?:[^0-9]|$)", re.I)
_HEIGHT_STEPS = frozenset({144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320})
_QUERY_MEDIA_KEYS = frozenset(
    {"file", "src", "source", "url", "video", "stream", "manifest", "playlist", "media"}
)

_JUNK_EXACT = {
    "poster": "thumb",
    "screenshot": "thumb",
    "brandmark": "thumb",
    "promo": "trailer",
    "sample": "sample",
    "fb": "preview",
    "ad": "ad",
    "ads": "ad",
    "advert": "ad",
    "advertisement": "ad",
    "commercial": "ad",
    "preroll": "ad",
    "midroll": "ad",
    "postroll": "ad",
    "bumper": "ad",
    "adbreak": "ad",
    "adserver": "ad",
    "adservice": "ad",
    "adslot": "ad",
    "adtag": "ad",
    "adunit": "ad",
    "adzone": "ad",
    "doubleclick": "ad",
    "googlesyndication": "ad",
    "imasdk": "ad",
    "interstitial": "ad",
    "popunder": "ad",
    "popup": "ad",
    "promoted": "ad",
    "sponsored": "ad",
    "vast": "ad",
    "vpaid": "ad",
    "sprite": "sprite",
}
_JUNK_PREFIX = (
    ("preview", "preview"),
    ("thumb", "thumb"),
    ("trailer", "trailer"),
    ("teaser", "trailer"),
    ("storyboard", "sprite"),
    ("logo", "thumb"),
    ("watermark", "thumb"),
)
_ROLE_KEYS = ("type", "role", "kind", "mode", "content")
HARD_JUNK = frozenset({"preview", "thumb", "trailer", "ad", "sprite", "sample"})
_PREVIEW_STEMS = frozenset({"td"})
_ASSET_TOKENS = (
    "logo",
    "watermark",
    "brandmark",
    "favicon",
    "avatar",
    "user_pic",
    "user-pic",
    "user_avatar",
    "profile_pic",
    "author",
    "spinner",
    "loader",
    "loading",
    "spacer",
    "blank",
    "placeholder",
    "default_avatar",
    "default_thumb",
    "nothumb",
    "no_thumb",
    "no-thumb",
    "no_image",
    "no-image",
    "pixel",
    "tracking",
    "analytics",
    "badge",
    "header-logo",
    "site-logo",
    "apple-touch-icon",
    "storyboard",
    "play_button",
    "play_btn",
    "play-btn",
    "btn_play",
    "button",
    "btn",
    "ad-",
    "adserver",
    "adservice",
    "adslot",
    "adtag",
    "adunit",
    "adzone",
    "advert",
    "sponsor",
    "sponsored",
    "promoted",
    "doubleclick",
    "googlesyndication",
    "imasdk",
    "interstitial",
    "popunder",
    "popup",
    "vast",
    "vpaid",
    "banner",
)
_JUNK_IMG_EXTS = (".svg", ".ico", ".cur", ".vtt", ".vt")
_JUNK_DIMS = ("1x1", "16x16", "32x32", "48x48", "64x64")
_ASSET_RE = re.compile("|".join(map(re.escape, _ASSET_TOKENS)))
_JUNK_DIM_RE = re.compile("|".join(map(re.escape, _JUNK_DIMS)))
_IMGPROXY_OP_RE = re.compile(r"^[a-z]{2,6}:")


# ---- URL identity & expiry ---------------------------------------------------


@lru_cache(maxsize=2048)
def url_parts(url: str) -> tuple[str, str, str, str]:
    """Return `(path, query, lower_stem, lower_ext)`, skipping trailing slashes."""
    parsed = urlsplit(url)
    seg = next((part for part in reversed(parsed.path.split("/")) if part), "")
    stem, dot, ext = seg.rpartition(".")
    if not dot:
        stem, ext = seg, ""
    return parsed.path, parsed.query, stem.lower(), ext.lower()


@lru_cache(maxsize=2048)
def path_key(url: str) -> str:
    return urlsplit(url)._replace(query="", fragment="").geturl()


@lru_cache(maxsize=2048)
def dedup_key(url: str) -> str:
    parsed = urlsplit(url)
    pairs = sorted(f"{k}={v}" for k, v in parse_qsl(parsed.query, keep_blank_values=True))
    return parsed._replace(query="&".join(pairs), fragment="").geturl()


def expires_at_from_url(url: str, now: int | None = None) -> int | None:
    """Extract signed-URL expiry timestamp from AWS/CloudFront/generic query params."""
    try:
        query = urlsplit(url).query
    except ValueError:
        return None
    if not query:
        return None
    pairs = {k.lower(): v for k, v in parse_qsl(query, keep_blank_values=True)}
    current = int(time.time()) if now is None else now
    candidates: list[int] = []
    if (date := pairs.get("x-amz-date")) and (expires := pairs.get("x-amz-expires")):
        try:
            start = calendar.timegm(time.strptime(date, "%Y%m%dT%H%M%SZ"))
            candidates.append(start + int(expires))
        except ValueError, TypeError:
            pass
    if raw := pairs.get("expires"):
        try:
            candidates.append(int(raw))
        except ValueError:
            with contextlib.suppress(TypeError, ValueError, OverflowError):
                candidates.append(int(parsedate_to_datetime(raw).timestamp()))
    start = next(
        (
            int(pairs[key])
            for key in _START_KEYS
            if pairs.get(key, "").isdigit() and len(pairs[key]) >= 9
        ),
        0,
    )
    for key in _EXPIRY_KEYS:
        raw = pairs.get(key, "")
        if not raw.isdigit():
            continue
        value = int(raw)
        if value <= 0:
            continue
        if key in ("e", "exp", "expiry") and not start and value < 1_000_000_000:
            continue
        candidates.append((start or current) + value if value < 1_000_000_000 else value)
    return next(
        (exp for exp in candidates if current - 300 < exp <= current + _MAX_EXPIRY_SECS), None
    )


# ---- media classification ----------------------------------------------------


def is_multi_query(query: str) -> bool:
    return bool(_MULTI_QUERY_RE.search(query))


def is_master_stem(stem: str, query: str) -> bool:
    return any(tok in stem for tok in MASTER_STEMS) or is_multi_query(query)


@lru_cache(maxsize=2048)
def height_from_url(url: str) -> int | None:
    text = unquote(url)
    if (m := _DIMENSIONS_RE.search(text)) and (h := int(m.group(2))) in _HEIGHT_STEPS:
        return h
    if (m := _RESOLUTION_RE.search(text)) and (h := int(m.group(1))) in _HEIGHT_STEPS:
        return h
    return None


def is_segment(stem: str, ext: str) -> bool:
    if stem == "init" or stem.startswith(("init-", "init_")) or _INIT_DIGITS_RE.fullmatch(stem):
        return True
    if ext not in _TRANSPORT_SET:
        return False
    numbered = bool(stem) and all(c.isdigit() or c in "_-" for c in stem)
    return numbered or stem.startswith(SEGMENT_STEMS_TRANSPORT)


@lru_cache(maxsize=2048)
def stream_protocol_of(
    url: str,
    kind_hint: str | None = None,
    *,
    mime: str | None = None,
    protocol: str | None = None,
) -> str | None:
    for value, source in ((protocol, "protocol"), (mime, "mime")):
        text = str(value or "").lower()
        if not text:
            continue
        if "m3u8" in text or "hls" in text or (source == "mime" and "mpegurl" in text):
            return "hls"
        if "dash" in text or "mpd" in text:
            return "dash"
    path, query, _, ext = url_parts(url)
    q = query.lower()
    if ext in _DASH_SET or "format=mpd" in q or "type=mpd" in q:
        return "dash"
    if ext in _HLS_SET or "format=m3u8" in q or "type=m3u8" in q:
        return "hls"
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key.lower() not in _QUERY_MEDIA_KEYS:
            continue
        text = unquote(value).lower()
        if _QUERY_MPD_RE.search(text):
            return "dash"
        if _QUERY_M3U8_RE.search(text):
            return "hls"
    if is_multi_query(query):
        return "hls"
    if not ext or ext in _SCRIPT_SET:
        low = f"{path}?{q}".lower()
        if "/dash/" in low:
            return "dash"
        if "/hls/" in low:
            return "hls"
    kind = str(kind_hint or "").lower()
    if kind.startswith("hls"):
        return "hls"
    if kind == "dash":
        return "dash"
    return None


def stream_role_for_protocol(url: str, protocol: str) -> str:
    _, query, stem, _ = url_parts(url)
    text = f"{stem}?{query}".lower()
    return "master" if protocol == "dash" or any(t in text for t in MASTER_STEMS) else "variant"


@lru_cache(maxsize=2048)
def media_role(url: str, kind: str | None = None) -> str | None:
    if not url.startswith(("http://", "https://")):
        return None
    path, query, stem, ext = url_parts(url)
    if ext and ext not in MEDIA_EXTS and ext not in _SCRIPT_SET:
        return None
    if is_multi_query(f"{path}?{query}"):
        return "master"
    if ext in _HLS_SET:
        return "master" if is_master_stem(stem, query) else "variant"
    if ext in _DASH_SET:
        return "master"
    if ext in _PLAYLIST_SET:
        return "variant"
    if ext in ALL_VIDEO_EXTS:
        return None if is_segment(stem, ext) else "progressive"
    if ext in ALL_AUDIO_EXTS:
        return None if is_segment(stem, ext) else "audio"
    if ext not in _SCRIPT_SET:
        low = f"{path}?{query}".lower()
        if (
            any(tok in low for tok in _MANIFEST_QUERY)
            or "/manifest" in low
            or "/master." in low
            or "/playlist." in low
        ):
            return "master"
    if protocol := stream_protocol_of(url):
        return stream_role_for_protocol(url, protocol)
    kind_key = str(kind or "").lower()
    if kind_key == "hls-master":
        return "master"
    return {"stream": "variant", "hls": "variant", "dash": "master", "audio": "audio"}.get(
        kind_key, "progressive"
    )


@lru_cache(maxsize=2048)
def media_kind_of(url: str, kind_hint: str | None = None) -> str:
    if stream_protocol_of(url, kind_hint):
        return "stream"
    _, _, _, ext = url_parts(url)
    if ext in ALL_AUDIO_EXTS:
        return "audio"
    if str(kind_hint or "").lower() == "stream":
        return "stream"
    if kind_hint in ("audio", "progressive"):
        return str(kind_hint)
    return "stream" if media_role(url) == "master" else "progressive"


def is_stream_format(fmt: dict[str, Any]) -> bool:
    kind = str(fmt.get("kind") or "").lower()
    media = str(fmt.get("media") or "").lower()
    protocol = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or fmt.get("manifest_url") or "")
    return (
        kind in ("stream", "hls", "hls-master", "dash")
        or media in ("stream", "hls", "hls-master", "dash")
        or "m3u8" in protocol
        or "dash" in protocol
        or bool(fmt.get("fragments"))
        or stream_protocol_of(url, kind, protocol=protocol) is not None
    )


def container_from_mime(mime: str) -> str | None:
    head = (mime or "").split(";", 1)[0].strip().lower()
    _, _, sub = head.partition("/")
    if not sub:
        return None
    if sub == "mpeg":
        return "mp3" if head.startswith("audio/") else None
    return MIME_CONTAINERS.get(sub)


def kind_from_mime(mime: str) -> str | None:
    head = (mime or "").split(";", 1)[0].strip().lower()
    if "mpegurl" in head or "vnd.apple" in head or "dash+xml" in head:
        return "stream"
    if head.startswith("audio/"):
        return "audio"
    if head.startswith("video/"):
        return "progressive"
    return None


def query_media_ext(query: str) -> str | None:
    for _, value in parse_qsl(query, keep_blank_values=True):
        _, dot, ext = unquote(value).rpartition(".")
        if dot and ext.lower() in (ALL_VIDEO_EXTS | ALL_AUDIO_EXTS):
            return ext.lower()
    return None


@lru_cache(maxsize=2048)
def container_of(url: str) -> str | None:
    _, query, _, ext = url_parts(url)
    if ext in ALL_VIDEO_EXTS or ext in ALL_AUDIO_EXTS:
        return ext
    return query_media_ext(query) if ext in _SCRIPT_SET else None


@lru_cache(maxsize=2048)
def is_media_url(url: str) -> bool:
    return container_of(url) is not None or media_role(url) in ("master", "variant", "audio")


@lru_cache(maxsize=2048)
def media_signal(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    text = f"{parts.path}?{parts.query}".lower()
    return any(tok in MEDIA_SIGNAL_TOKENS for tok in _TOKEN_SPLIT_RE.split(text) if tok)


@lru_cache(maxsize=2048)
def plausible_media(url: str, hint: str | None = None) -> bool:
    if hint in ("stream", "hls", "hls-master", "dash", "audio"):
        return True
    if container_of(url) is not None:
        return True
    role = media_role(url, hint)
    if role in ("master", "variant", "audio"):
        return True
    return role == "progressive" and media_signal(url)


# ---- junk & asset filters ----------------------------------------------------


@lru_cache(maxsize=2048)
def junk_kind(url: str) -> str | None:
    path, query, stem, _ = url_parts(url)
    if stem in _PREVIEW_STEMS:
        return "preview"
    for seg in path.split("/"):
        low = seg.lower()
        if _IMGPROXY_OP_RE.match(low):
            return "sprite"
        for tok in _TOKEN_SPLIT_RE.split(low):
            if not tok:
                continue
            hit = _JUNK_EXACT.get(tok) or next(
                (kind for prefix, kind in _JUNK_PREFIX if tok.startswith(prefix)),
                None,
            )
            if hit:
                return hit
    for key, value in parse_qsl(query, keep_blank_values=True):
        key = key.lower()
        if key == "preview" and value.lower() not in ("", "0", "false", "no", "off"):
            return "preview"
        if key in _ROLE_KEYS and (hit := _JUNK_EXACT.get(value.lower())):
            return hit
    return None


@lru_cache(maxsize=2048)
def site_asset(url: str) -> bool:
    raw = url.strip()
    if not raw:
        return True
    lower = raw.lower()
    if raw.startswith("data:"):
        return "svg" in lower or "gif" in lower or len(raw) < 128
    if urlsplit(raw).path.lower().endswith(_JUNK_IMG_EXTS):
        return True
    return bool(_ASSET_RE.search(lower) or _JUNK_DIM_RE.search(lower))


@lru_cache(maxsize=2048)
def is_image_url(url: str) -> bool:
    return url_parts(url)[3] in _IMAGE_SET
