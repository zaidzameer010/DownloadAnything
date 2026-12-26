"""Direct-file probing: bounded HEAD/range stat + optional ffprobe metadata."""

from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import orjson
import structlog
from cachebox import TTLCache

from ..log import clean_text
from ..media.classify import container_from_mime, kind_from_mime
from ..media.rank import join_codecs
from ..net import CookieJarStore, header_value, host_of
from ..net import session as http_session
from ..schema.taxonomy import MAX_PROBE_WORKERS
from ..schema.wire import ExtractOptions
from .values import as_float, as_int, as_timestamp

log = structlog.get_logger(__name__)

_CODEC_TAGS = (
    b"avc1",
    b"avc3",
    b"hvc1",
    b"hev1",
    b"vp09",
    b"vp08",
    b"av01",
    b"mp4v",
    b"mp4a",
    b"ac-3",
    b"ec-3",
    b"Opus",
    b"fLaC",
)
_STAT_BYTES = 64 * 1024
_FFPROBE_TIMEOUT_SECS = 10

_DISPOSITION_RFC5987_RE = re.compile(r"filename\*\s*=\s*([^;]+)", re.I)
_DISPOSITION_QUOTED_RE = re.compile(r'filename\s*=\s*"([^"]+)"', re.I)
_DISPOSITION_PLAIN_RE = re.compile(r"filename\s*=\s*([^;]+)", re.I)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)\s*$")
_SOURCE_TOKENS_RE = re.compile(
    r"\b(?:x264|x265|h\.?264|h\.?265|hevc|av1|vp9|web[-_. ]?dl|webrip|bluray"
    r"|brrip|hdrip|dvdrip|remux|proper|repack|aac|dts|ac3|eac3)\b",
    re.I,
)
_RES_TOKEN_RE = re.compile(r"\b(?:2160|1440|1080|720|576|540|480|360|240)p\b", re.I)
_CONTAINERS = (
    ("mp4", "mp4"),
    ("matroska", "mkv"),
    ("webm", "webm"),
    ("mov", "mov"),
    ("mp3", "mp3"),
    ("flac", "flac"),
    ("ogg", "ogg"),
    ("wav", "wav"),
    ("aac", "aac"),
)

_StatHit = tuple[int | None, str | None, str, str | None]


def disposition_filename(value: str) -> str | None:
    if not value:
        return None
    if match := _DISPOSITION_RFC5987_RE.search(value):
        raw = match.group(1).strip().strip('"')
        if "''" in raw:
            raw = raw.split("''", 1)[1]
        return unquote(raw).strip() or None
    match = _DISPOSITION_QUOTED_RE.search(value) or _DISPOSITION_PLAIN_RE.search(value)
    return match.group(1).strip().strip('"') if match else None


def looks_like_filename(title: str, url: str) -> bool:
    stem = re.sub(r"[^a-z0-9]+", "", Path(unquote(urlsplit(url).path)).stem.lower())
    norm = re.sub(r"[^a-z0-9]+", "", title.lower())
    return bool(stem and norm and (norm == stem or stem.startswith(norm) or norm.startswith(stem)))


def filename_title(url: str) -> str | None:
    stem = Path(unquote(urlsplit(url).path)).stem
    if not stem:
        return None
    text = re.sub(r"[._+]+", " ", stem)
    text = _SOURCE_TOKENS_RE.sub(" ", text)
    text = _RES_TOKEN_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" -_")
    return text[:200] or None


def _frame_rate(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text or text.startswith("0/"):
        return None
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            d = float(den)
            return float(num) / d if d else None
        except ValueError:
            return None
    return as_float(value)


def _dynamic_range(video: dict[str, Any]) -> str | None:
    side_data = video.get("side_data_list")
    if isinstance(side_data, list) and any(
        isinstance(entry, dict) and "dovi" in str(entry.get("side_data_type") or "").lower()
        for entry in side_data
    ):
        return "DV"
    transfer = str(video.get("color_transfer") or "").lower()
    if "smpte2084" in transfer or transfer == "pq":
        return "PQ"
    if "arib-std-b67" in transfer or "hlg" in transfer:
        return "HLG"
    return None


def _ffprobe_facts(data: dict[str, Any]) -> dict[str, Any]:
    raw_fmt = data.get("format")
    fmt: dict[str, Any] = raw_fmt if isinstance(raw_fmt, dict) else {}
    raw_streams = data.get("streams")
    streams: list[Any] = raw_streams if isinstance(raw_streams, list) else []
    video = next(
        (
            s
            for s in streams
            if isinstance(s, dict)
            and s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"),
        None,
    )
    tags = {str(k).lower(): v for k, v in (fmt.get("tags") or {}).items() if isinstance(v, str)}
    facts: dict[str, Any] = {"has_video": video is not None}
    if duration := as_float(fmt.get("duration")):
        facts["durationSecs"] = duration
    if size := as_int(fmt.get("size"), high=10**12):
        facts["size"] = size
    if bitrate := as_int(fmt.get("bit_rate"), high=10**9):
        facts["bandwidth"] = bitrate
    if video is not None:
        if width := as_int(video.get("width")):
            facts["width"] = width
        if height := as_int(video.get("height")):
            facts["height"] = height
        if fps := _frame_rate(video.get("avg_frame_rate") or video.get("r_frame_rate")):
            facts["fps"] = fps
        if hdr := _dynamic_range(video):
            facts["hdr"] = hdr
    if audio is not None:
        if channels := as_int(audio.get("channels"), high=64):
            facts["channels"] = channels
        if rate := as_int(audio.get("sample_rate"), high=384000):
            facts["sampleRate"] = rate
    if codecs := join_codecs(
        video.get("codec_name") if video else None,
        audio.get("codec_name") if audio else None,
    ):
        facts["codecs"] = codecs
    fmt_name = str(fmt.get("format_name") or "").lower()
    if container := next((c for tok, c in _CONTAINERS if tok in fmt_name), None):
        facts["container"] = container
    if title := tags.get("title"):
        facts["title"] = title
    if desc := tags.get("description") or tags.get("comment"):
        facts["description"] = desc
    if artist := tags.get("artist"):
        facts["uploader"] = artist
    if stamp := as_timestamp(tags.get("date") or tags.get("creation_time")):
        facts["publishedAt"] = stamp
    return facts


def _apply_stat(
    fmt: dict[str, Any],
    size: int | None,
    codecs: str | None,
    content_type: str,
    filename: str | None,
) -> None:
    if fmt.get("probedSize") is None and size is not None:
        fmt["probedSize"] = size
    if not fmt.get("codecs") and codecs:
        fmt["codecs"] = codecs
    if not fmt.get("container") and (container := container_from_mime(content_type)):
        fmt["container"] = container
    if fmt.get("kind") == "progressive" and kind_from_mime(content_type) == "audio":
        fmt["kind"] = "audio"
    if not fmt.get("_filename") and filename:
        fmt["_filename"] = filename


class MediaProber:
    """Instance-owned HEAD/range and ffprobe metadata caches."""

    def __init__(self, cookies: CookieJarStore) -> None:
        self._cookies = cookies
        self._stat_cache: TTLCache[tuple[str, str, str, bool], _StatHit] = TTLCache(2048, 600)
        self._ffprobe_cache: TTLCache[tuple[str, str, str], dict[str, Any]] = TTLCache(512, 600)
        self._ffprobe_paths: dict[str, str | None] = {}

    def clear(self) -> None:
        self._stat_cache.clear()
        self._ffprobe_cache.clear()

    def ffprobe_path(self, opts: ExtractOptions) -> str | None:
        key = opts.ffmpeg_path or ""
        if key in self._ffprobe_paths:
            return self._ffprobe_paths[key]
        found: str | None = None
        if key:
            sibling = Path(key).expanduser().with_name("ffprobe")
            if sibling.is_file():
                found = str(sibling)
        if found is None:
            found = shutil.which("ffprobe")
        if found is None:
            for candidate in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe"):
                if Path(candidate).is_file():
                    found = candidate
                    break
        self._ffprobe_paths[key] = found
        return found

    def verify_and_stat(self, fmt: dict[str, Any], opts: ExtractOptions) -> bool:
        """Confirm URL responds `<400` and populate stat cache (HEAD then 1-byte Range)."""
        url = str(fmt.get("url") or "")
        if not url.startswith(("http://", "https://")):
            return False
        headers = self._cookies.probe_headers(fmt, opts, url)
        verify = opts.check_certificate is not False
        key = (url, header_value(headers, "referer"), header_value(headers, "cookie"), verify)
        if (hit := self._stat_cache.get(key)) is not None:
            _apply_stat(fmt, *hit)
            return True
        try:
            sess = http_session()
            head = sess.head(url, headers=headers, timeout=10, verify=verify)
            try:
                status = head.status_code
                ct = str(head.headers.get("content-type") or "")
                fn = disposition_filename(str(head.headers.get("content-disposition") or ""))
                cl = head.headers.get("content-length") if status < 400 else None
            finally:
                head.close()
            size: int | None = None
            if cl:
                with contextlib.suppress(ValueError):
                    size = int(cl) or None
            if status in (405, 501):
                resp = sess.get(
                    url,
                    headers={**headers, "Range": "bytes=0-0"},
                    timeout=10,
                    stream=True,
                    verify=verify,
                )
                try:
                    status = resp.status_code
                    ct = ct or str(resp.headers.get("content-type") or "")
                    fn = fn or disposition_filename(
                        str(resp.headers.get("content-disposition") or "")
                    )
                    if size is None:
                        if resp.status_code == 206 and (
                            m := _CONTENT_RANGE_TOTAL_RE.search(
                                str(resp.headers.get("content-range") or "")
                            )
                        ):
                            size = int(m.group(1)) or None
                        elif resp.status_code == 200 and (
                            rcl := resp.headers.get("content-length")
                        ):
                            with contextlib.suppress(ValueError):
                                size = int(rcl) or None
                finally:
                    resp.close()
        except Exception:
            return False
        if status >= 400:
            return False
        _apply_stat(fmt, size, None, ct, fn)
        if size is not None or ct or fn:
            self._stat_cache.insert(key, (size, None, ct, fn))
        return True

    def _stat_one(self, fmt: dict[str, Any], opts: ExtractOptions) -> None:
        url = str(fmt.get("url") or "")
        if not url.startswith(("http://", "https://")):
            return
        headers = self._cookies.probe_headers(fmt, opts, url)
        verify = opts.check_certificate is not False
        key = (url, header_value(headers, "referer"), header_value(headers, "cookie"), verify)
        cached_size: int | None = None
        cached_ct = ""
        cached_fn: str | None = None
        if (hit := self._stat_cache.get(key)) is not None:
            _apply_stat(fmt, *hit)
            if fmt.get("probedSize") is not None and (
                fmt.get("codecs") or (hit[2] and "video" not in hit[2].lower())
            ):
                return
            cached_size, _, cached_ct, cached_fn = hit
        try:
            sess = http_session()
            size = cached_size if cached_size is not None else fmt.get("probedSize")
            codecs: str | None = None
            ct = cached_ct
            fn = cached_fn
            if size is None and not fmt.get("codecs"):
                # Single Range GET returns type, Content-Range total, and codec atoms in 1 RTT.
                head = None
            elif size is None or not ct:
                try:
                    head = sess.head(url, headers=headers, timeout=10, verify=verify)
                except Exception:
                    head = None
            else:
                head = None
            if head is not None:
                try:
                    ct = str(head.headers.get("content-type") or "")
                    fn = fn or disposition_filename(
                        str(head.headers.get("content-disposition") or "")
                    )
                    if (
                        size is None
                        and head.status_code < 400
                        and (cl := head.headers.get("content-length"))
                    ):
                        with contextlib.suppress(ValueError):
                            size = int(cl) or None
                finally:
                    head.close()
            if size is None or (not fmt.get("codecs") and "video" in ct.lower()):
                resp = sess.get(
                    url,
                    headers={**headers, "Range": f"bytes=0-{_STAT_BYTES - 1}"},
                    timeout=10,
                    stream=True,
                    verify=verify,
                )
                try:
                    ct = ct or str(resp.headers.get("content-type") or "")
                    fn = fn or disposition_filename(
                        str(resp.headers.get("content-disposition") or "")
                    )
                    if size is None:
                        if resp.status_code == 206 and (
                            m := _CONTENT_RANGE_TOTAL_RE.search(
                                str(resp.headers.get("content-range") or "")
                            )
                        ):
                            size = int(m.group(1)) or None
                        elif resp.status_code == 200 and (
                            rcl := resp.headers.get("content-length")
                        ):
                            with contextlib.suppress(ValueError):
                                size = int(rcl) or None
                    if (
                        not fmt.get("codecs")
                        and resp.status_code < 400
                        and "video" in str(resp.headers.get("content-type") or "").lower()
                    ):
                        buf = bytearray()
                        for chunk in resp.iter_content():
                            buf.extend(chunk)
                            if len(buf) >= _STAT_BYTES:
                                break
                        if tags := dict.fromkeys(t for t in _CODEC_TAGS if t in buf):
                            codecs = ", ".join(t.decode() for t in tags)
                finally:
                    resp.close()
            _apply_stat(fmt, size, codecs, ct, fn)
            if size is not None or codecs is not None or container_from_mime(ct) or fn:
                self._stat_cache.insert(key, (size, codecs, ct, fn))
        except Exception as exc:
            log.debug("stat probe failed", host=host_of(url), error=clean_text(str(exc)))

    async def probe_direct_files(self, formats: list[dict[str, Any]], opts: ExtractOptions) -> None:
        rows = [
            fmt
            for fmt in formats
            if fmt.get("kind") in ("progressive", "audio")
            and (fmt.get("probedSize") is None or not fmt.get("codecs"))
        ]
        if not rows:
            return
        sem = asyncio.Semaphore(min(len(rows), MAX_PROBE_WORKERS))

        async def one(fmt: dict[str, Any]) -> None:
            async with sem:
                await asyncio.to_thread(self._stat_one, fmt, opts)

        await asyncio.gather(*(one(fmt) for fmt in rows))

    def ffprobe_url(
        self, opts: ExtractOptions, url: str, headers: dict[str, str]
    ) -> dict[str, Any] | None:
        binary = self.ffprobe_path(opts)
        if not binary or not url.startswith(("http://", "https://")):
            return None
        key = (url, headers.get("Referer") or "", headers.get("Cookie") or "")
        if (cached := self._ffprobe_cache.get(key)) is not None:
            return cached or None
        blob = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
        cmd = [
            binary,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-probesize",
            "500K",
            "-analyzeduration",
            "1M",
            "-rw_timeout",
            str(_FFPROBE_TIMEOUT_SECS * 1_000_000),
            *(("-headers", blob) if blob else ()),
            url,
        ]
        try:
            res = subprocess.run(  # noqa: S603 — absolute resolved ffprobe binary
                cmd,
                capture_output=True,
                timeout=_FFPROBE_TIMEOUT_SECS + 2,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("ffprobe failed", host=host_of(url), error=clean_text(str(exc)))
            self._ffprobe_cache.insert(key, {})
            return None
        if res.returncode != 0 or not res.stdout:
            self._ffprobe_cache.insert(key, {})
            return None
        try:
            data = orjson.loads(res.stdout)
        except ValueError:
            self._ffprobe_cache.insert(key, {})
            return None
        facts = _ffprobe_facts(data)
        self._ffprobe_cache.insert(key, facts)
        return facts

    def enrich_item(self, opts: ExtractOptions, item: dict[str, Any]) -> None:
        fmt = next(
            (r for r in item.get("formats") or () if r.get("kind") in ("progressive", "audio")),
            None,
        )
        if fmt is None:
            return
        url = str(fmt.get("url") or "")
        if not url:
            return
        facts = self.ffprobe_url(opts, url, self._cookies.probe_headers(fmt, opts, url))
        if not facts:
            return
        if item.get("durationSecs") is None and (dur := facts.get("durationSecs")):
            item["durationSecs"] = float(dur)
        for key in ("width", "height"):
            if item.get(key) is None and (val := facts.get(key)):
                item[key] = int(val)
        for key in ("description", "uploader", "publishedAt"):
            if item.get(key) is None and (val := facts.get(key)):
                item[key] = val
        title = str(item.get("title") or "")
        if facts.get("title") and (not title or looks_like_filename(title, url)):
            item["title"] = facts["title"].strip()
        quality = fmt.setdefault("quality", {})
        if isinstance(quality, dict):
            for key in ("height", "width", "bandwidth", "channels", "sampleRate"):
                if quality.get(key) is None and (val := facts.get(key)):
                    quality[key] = int(val)
            if quality.get("fps") is None and (fps := facts.get("fps")):
                quality["fps"] = float(fps)
            if quality.get("hdr") is None and (hdr := facts.get("hdr")):
                quality["hdr"] = str(hdr)
        for key in ("codecs", "container"):
            if not fmt.get(key) and (val := facts.get(key)):
                fmt[key] = val
        if fmt.get("probedSize") is None and (size := facts.get("size")):
            fmt["probedSize"] = int(size)
        if fmt.get("kind") == "progressive" and facts.get("has_video") is False:
            fmt["kind"] = "audio"
