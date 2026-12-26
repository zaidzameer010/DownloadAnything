"""yt-dlp download execution, Aria2NextDownloader plugin, and postprocessing hooks."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import msgspec
import orjson
import structlog
from yt_dlp import YoutubeDL
from yt_dlp.downloader import external as ytdlp_external
from yt_dlp.downloader.external import ExternalFD
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.postprocessor.ffmpeg import FFmpegVideoRemuxerPP
from yt_dlp.utils import DownloadCancelled, DownloadError, determine_ext
from yt_dlp.utils._utils import _UnsafeExtensionError

from ..aria2.daemon import Progress, derive_leg_gid
from ..aria2.options import apply_site_connection_cap
from ..aria2.options import http_options as build_http_options
from ..aria2.service import Aria2Service
from ..config import AppConfig
from ..extract.cache import ProbeCache
from ..extract.ytdlp import apply_common_ydl_opts, clean_error
from ..log import clean_text
from ..media.classify import is_media_url, is_stream_format, query_media_ext
from ..media.rank import order_stream_candidates
from ..net import (
    CookieJarStore,
    host_matches,
    host_of,
    replay_context_headers,
    seed_cookies,
    seeds_from_contexts,
)
from ..schema.taxonomy import (
    ALL_AUDIO_EXTS,
    DEFAULT_ACCEPT_LANG,
    DEFAULT_UA,
    MAX_COVER_BYTES,
    ORIG_AUDIO,
    UPDATE_INTERVAL,
)
from ..schema.wire import (
    AppSettings,
    EngineKind,
    ExtractOptions,
    FileRequest,
    PageRequest,
    PlaylistDownloadRequest,
    Status,
)
from ..store import Store
from .naming import format_selection, output_dir, output_name, playlist_dir_name

log = structlog.get_logger(__name__)

_UNKNOWN_EXTS = frozenset({"unknown_video", "unknown_audio", "unknown"})
_NATIVE_CHUNK_BYTES = 10 * 1024 * 1024
_REPROBE_EXTRACTORS = frozenset({"yt-dlp", "yt-dlp:generic"})
_CONNECT_MARKERS = (
    "could not resolve host",
    "connection timed out",
    "connection refused",
    "failed to connect",
    "network is unreachable",
    "timeout",
)


def _check_cancelled(task: Any, gen: int) -> None:
    if task.cancel.is_set() or task.gen != gen:
        raise DownloadCancelled("aborted by user")


def _safe_ext(info: dict[str, Any]) -> str:
    cands = [
        *(f.get("ext") for f in info.get("requested_formats") or ()),
        info.get("container"),
        "mp4" if info.get("vcodec") != "none" else "m4a",
        "mp4",
    ]
    for cand in cands:
        if cand and cand != "none" and cand not in _UNKNOWN_EXTS:
            try:
                return _UnsafeExtensionError.sanitize_extension(cand)
            except _UnsafeExtensionError:
                continue
    return "mp4"


def _url_ext(url: str) -> str | None:
    try:
        return query_media_ext(urlsplit(url).query) if url else None
    except ValueError, AttributeError:
        return None


def sanitize_extension(info: dict[str, Any], *, force: bool = False) -> None:
    ext = str(info.get("ext") or "")
    if ext and ext not in _UNKNOWN_EXTS:
        with contextlib.suppress(_UnsafeExtensionError):
            _UnsafeExtensionError.sanitize_extension(ext)
            return
    if not force and not (info.get("url") or info.get("requested_formats")):
        return
    formats = sorted(
        info.get("requested_formats") or (),
        key=lambda f: f.get("vcodec") in (None, "none"),
    )
    for fmt in formats:
        if hit := _url_ext(str(fmt.get("url") or "")):
            info["ext"] = hit
            return
    if hit := _url_ext(str(info.get("url") or "")):
        info["ext"] = hit
        return
    info["ext"] = _safe_ext(info)


class SanitizingYoutubeDL(YoutubeDL):
    def prepare_filename(
        self,
        info_dict: dict[str, Any],
        dir_type: str = "",
        *,
        outtmpl: Any = None,
        warn: bool = False,
    ) -> str:
        sanitize_extension(info_dict)
        return super().prepare_filename(info_dict, dir_type, outtmpl=outtmpl, warn=warn)


# ---- aria2-next external downloader plugin for yt-dlp ------------------------


def _media_size(info_dict: dict[str, Any]) -> int:
    if size := info_dict.get("filesize") or info_dict.get("filesize_approx"):
        return int(size)
    return sum(
        int(f.get("filesize") or f.get("filesize_approx") or 0)
        for f in info_dict.get("requested_formats") or ()
    )


class Aria2NextDownloader(ExternalFD):
    """yt-dlp external downloader routing HTTP(S) legs through `Aria2Service`."""

    params: dict[str, Any]
    AVAILABLE_OPT = "--version"
    EXE_NAME = "aria2-next"
    FD_NAME = "aria2_next"
    SUPPORTED_PROTOCOLS = ("http", "https")
    SUPPORTED_FEATURES = ()

    @classmethod
    def get_basename(cls) -> str:
        return "aria2_next"

    @classmethod
    def available(cls, path: str | None = None) -> str | bool:
        if path and path not in ("aria2_next", "aria2-next", "aria2next"):
            p = Path(os.path.expanduser(path))
            if p.is_file():
                cls.exe = str(p)
                return str(p)
            return False
        exe = cls.exe
        return exe if isinstance(exe, str) and Path(exe).is_file() else False

    @classmethod
    def supports(cls, info_dict: dict[str, Any]) -> bool:
        if info_dict.get("to_stdout") or is_stream_format(info_dict):
            return False
        proto = str(info_dict.get("protocol") or "")
        return not proto or proto in cls.SUPPORTED_PROTOCOLS

    def _call_downloader(self, tmpfilename: str, info_dict: dict[str, Any]) -> int:
        task = self.params.get("_da_task")
        settings: AppSettings = self.params.get("_da_settings") or AppSettings()
        aria2: Aria2Service | None = self.params.get("_da_aria2")
        if aria2 is None:
            self.ydl.report_error("aria2-next service unavailable")
            return 1
        if task is not None and task.cancel.is_set():
            raise DownloadCancelled("aborted by user")

        abs_tmp = os.path.abspath(tmpfilename)
        os.makedirs(os.path.dirname(abs_tmp), exist_ok=True)
        url = str(info_dict.get("url") or "")
        leg_gid = derive_leg_gid(
            task.gid if task else "downloadanything", os.path.basename(abs_tmp)
        )
        if task is not None:
            with task.lock:
                task.aria2_gid = leg_gid
                task.aria2_gids.add(leg_gid)

        headers: dict[str, str] = {}
        by_low: dict[str, str] = {}
        for source in (self.params.get("http_headers") or {}, info_dict.get("http_headers") or {}):
            for k, v in source.items():
                if v is None:
                    continue
                ks = str(k)
                low = ks.lower()
                if prev := by_low.get(low):
                    headers.pop(prev, None)
                by_low[low] = ks
                headers[ks] = str(v)
        cookie = ""
        with contextlib.suppress(Exception):
            cookie = self.ydl.cookiejar.get_cookie_header(url) or ""
        opts = build_http_options(
            settings,
            headers=headers,
            cookie=cookie,
            proxy=str(self.params.get("proxy") or ""),
            size=_media_size(info_dict),
            continuedl=bool(self.params.get("continuedl", True)),
        )
        apply_site_connection_cap(opts, settings, [url])
        opts["dir"] = os.path.dirname(abs_tmp)
        opts["out"] = os.path.basename(abs_tmp)
        opts["media"] = "file"

        dest = self.undo_temp_name(tmpfilename)
        started = time.time()

        def on_progress(prog: Progress) -> None:
            payload: dict[str, Any] = {
                "filename": dest,
                "tmpfilename": tmpfilename,
                "status": "downloading",
                "downloaded_bytes": prog.completed,
                "speed": prog.speed,
                "elapsed": time.time() - started,
            }
            if prog.total > 0:
                payload["total_bytes"] = prog.total
            self._hook_progress(payload, info_dict)

        try:
            outcome = aria2.download_leg_sync(
                gid=leg_gid,
                urls=[url],
                dest=abs_tmp,
                options=opts,
                settings=settings,
                cancel=task.cancel if task is not None else None,
                pause=(lambda: task.status == Status.PAUSED) if task is not None else None,
                on_progress=on_progress,
            )
        except DownloadCancelled:
            raise
        except Exception as exc:
            log.exception("aria2-next leg raised", error=str(exc))
            self.ydl.report_error(f"aria2-next download failed: {exc}")
            return 1
        finally:
            if task is not None:
                with task.lock:
                    task.aria2_gids.discard(leg_gid)

        if outcome.cancelled:
            raise DownloadCancelled("aborted by user")
        if not outcome.ok:
            self.ydl.report_error(f"aria2-next download failed: {outcome.error}")
            return 1
        if (
            outcome.path
            and os.path.abspath(outcome.path) != abs_tmp
            and os.path.exists(outcome.path)
        ):
            shutil.move(outcome.path, abs_tmp)
        for scratch in (f"{abs_tmp}.tmp", f"{abs_tmp}.inc"):
            with contextlib.suppress(OSError):
                os.remove(scratch)
        return 0


def register_downloader() -> None:
    ytdlp_external.Aria2NextDownloader = Aria2NextDownloader  # ty: ignore[missing-attribute]
    by_name = getattr(ytdlp_external, "_BY_NAME", None)
    if isinstance(by_name, dict):
        by_name["aria2_next"] = Aria2NextDownloader
        by_name["aria2-next"] = Aria2NextDownloader
        by_name["aria2next"] = Aria2NextDownloader


register_downloader()


# ---- format selection & params -----------------------------------------------


def _merge_audio(vsel: str) -> str:
    return f"{vsel}+{ORIG_AUDIO}/{vsel}+ba"


def format_selector(req: Any) -> str:
    if isinstance(req, PageRequest):
        q = req.quality
        h = q.height if q else None
        bw = q.bandwidth if q else None
        if req.repr_id:
            rid = f"{req.repr_id}[acodec!=none]/{_merge_audio(req.repr_id)}/{req.repr_id}"
            if h:
                return f"{rid}/b[height={h}]/{_merge_audio(f'bv*[height<={h}]')}/b[height<={h}]"
            if bw:
                k = max(1, bw // 1000)
                return f"{rid}/{_merge_audio(f'bv*[tbr<={k}]')}/b[tbr<={k}]"
            return rid
        if req.media == "file":
            return "b"
        if q and q.audio_only:
            return f"{ORIG_AUDIO}/ba/b"
        if h:
            return f"b[height={h}]/{_merge_audio(f'bv*[height<={h}]')}/b[height<={h}]"
        if bw:
            k = max(1, bw // 1000)
            return f"{_merge_audio(f'bv*[tbr<={k}]')}/b[tbr<={k}]"
    if isinstance(req, FileRequest) and req.media == "file":
        return "b"
    return f"{_merge_audio('bv*')}/b"


def build_download_params(
    task: Any,
    settings: AppSettings,
    config: AppConfig,
    aria2: Aria2Service,
    *,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    req = task.req
    if isinstance(req, PageRequest) and is_stream_format(
        {"url": req.probe_url or req.url, "media": req.media}
    ):
        raise ValueError("probe this manifest and choose its video and audio tracks first")
    headers: dict[str, str] = {"User-Agent": DEFAULT_UA, "Accept-Language": DEFAULT_ACCEPT_LANG}
    if req.referer:
        headers["Referer"] = req.referer
    replay_context_headers(headers, req.contexts, req.url, ua_from_ctx=True)

    verbatim = (
        output_name(req.filename or "", preserve_ext=True) if isinstance(req, FileRequest) else ""
    )
    hint = output_name(req.filename_hint or "")
    out_tmpl = (
        verbatim.replace("%", "%%")
        if verbatim
        else f"{hint.replace('%', '%%')}.%(ext)s"
        if hint
        else None
    )
    if isinstance(req, PlaylistDownloadRequest):
        folder = playlist_dir_name(req.playlist.title).replace("%", "%%")
        out_tmpl = f"{folder}/%(playlist_index)02d - %(title)s.%(ext)s"
    allow_pp = not (isinstance(req, FileRequest) and req.postprocess is False)
    if fallback is not None:
        fid = str(fallback.get("format_id") or "")
        selector = f"{fid}[acodec!=none]/{_merge_audio(fid)}/{fid}"
    else:
        selector = f"({format_selector(req)})[protocol!*=m3u8][protocol!*=dash]"

    tmp_dir = str(config.task_tmp_dir(task.gid))
    params: dict[str, Any] = {
        "format": selector,
        "outtmpl": out_tmpl or "%(title)s.%(ext)s",
        "paths": {
            "home": output_dir(config, settings, req.category),
            "temp": tmp_dir,
            "thumbnail": tmp_dir,
            "subtitle": tmp_dir,
        },
        "http_headers": headers,
        "continuedl": True,
        "overwrites": bool(req.overwrite),
        "restrictfilenames": False,
        "buffersize": 1024 * 1024,
        "concurrent_fragment_downloads": 8,
        "retries": settings.retries,
        "socket_timeout": settings.timeout_secs,
        "merge_output_format": settings.media_format or "mp4",
    }
    if ffmpeg := config.resolve_ffmpeg(settings.ffmpeg_path):
        params["ffmpeg_location"] = ffmpeg
    if settings.cookies_file and os.path.isfile(os.path.expanduser(settings.cookies_file)):
        params["cookiefile"] = os.path.expanduser(settings.cookies_file)
    apply_common_ydl_opts(params, settings.check_certificate, str(settings.player_client))

    pps: list[dict[str, Any]] = []
    if allow_pp:
        pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": settings.media_format or "mp4"})
        if settings.embed_subtitles:
            params["writesubtitles"] = True
            params["subtitleslangs"] = ["all", "-live_chat"]
            pps.append({"key": "FFmpegEmbedSubtitle"})
        if settings.embed_metadata:
            pps.append({"key": "FFmpegMetadata"})
        elif settings.embed_chapters:
            pps.append({"key": "FFmpegMetadata", "add_metadata": False})
        if settings.embed_thumbnail:
            params["writethumbnail"] = True
            pps.append(
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "post_process"}
            )
            pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    if pps:
        params["postprocessors"] = pps
    if isinstance(req, PlaylistDownloadRequest):
        spec = format_selection([it.index for it in req.playlist.items])
        if spec:
            params["playlist_items"] = spec
        elif req.playlist.items:
            raise ValueError("playlist items have no valid indices")
        params["download_archive"] = str(Path(tmp_dir) / "archive.txt")
        params["ignoreerrors"] = True
        params["allow_playlist_files"] = False

    binary = config.resolve_aria2(settings.aria2_next_path)
    if settings.downloader_engine == EngineKind.ARIA2_NEXT and binary is not None:
        Aria2NextDownloader.exe = binary
        params["external_downloader"] = {"http": "aria2_next", "https": "aria2_next"}
        params["_da_task"] = task
        params["_da_settings"] = settings
        params["_da_aria2"] = aria2
    else:
        params["http_chunk_size"] = _NATIVE_CHUNK_BYTES
    return params


# ---- postprocessors ----------------------------------------------------------


def sniff_image_ext(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            hdr = handle.read(16)
    except OSError:
        return None
    if hdr[:3] == b"\xff\xd8\xff":
        return "jpg"
    if hdr[:4] == b"\x89PNG":
        return "png"
    if hdr[:4] == b"GIF8":
        return "gif"
    if hdr[:4] == b"RIFF" and hdr[8:12] == b"WEBP":
        return "webp"
    if hdr[4:8] == b"ftyp":
        return "avif"
    return None


def _convert_avif_to_jpg(ffmpeg: str, path: str) -> bool:
    tmp = path + ".conv.jpg"
    try:
        subprocess.run(  # noqa: S603 — resolved ffmpeg binary
            [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-i",
                path,
                "-frames:v",
                "1",
                "-update",
                "1",
                "-bsf:v",
                "mjpeg2jpeg",
                tmp,
            ],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        os.replace(tmp, path)
    except OSError, subprocess.CalledProcessError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        return False
    else:
        return True


_AUDIO_EXT_SET = frozenset(ALL_AUDIO_EXTS)
_MP4_VIDEO_CODECS = frozenset({"h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2video", "mpeg1video"})
_MP4_AUDIO_CODECS = frozenset({"aac", "mp3", "ac3", "eac3", "alac", "opus", "flac", "mp2"})


def _can_remux(filename: str, info: dict[str, Any], target: str, ffmpeg: str | None) -> bool:
    ext = (str(info.get("ext") or "") or Path(filename).suffix.lstrip(".")).lower()
    dst = (target or "mp4").lower()
    if not ext or ext == dst:
        return False
    if ext in _AUDIO_EXT_SET or info.get("vcodec") == "none":
        return False
    if dst == "mp4" and ext == "webm":
        if not ffmpeg:
            return False
        ffprobe = shutil.which("ffprobe", path=str(Path(ffmpeg).parent)) or shutil.which("ffprobe")
        if not ffprobe:
            return False
        try:
            raw = subprocess.check_output(  # noqa: S603
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type,codec_name",
                    "-of",
                    "json",
                    filename,
                ],
                text=True,
                timeout=10,
            )
            streams = (orjson.loads(raw) or {}).get("streams") or []
        except OSError, subprocess.SubprocessError, ValueError:
            return False
        for s in streams:
            ctype = str(s.get("codec_type") or "").lower()
            cname = str(s.get("codec_name") or "").lower()
            if ctype == "video" and cname not in _MP4_VIDEO_CODECS:
                return False
            if ctype == "audio" and cname not in _MP4_AUDIO_CODECS:
                return False
    return True


def _fix_thumb_exts(info: dict[str, Any], ftm: dict[str, Any], ffmpeg: str | None) -> None:
    for thumb in info.get("thumbnails") or ():
        fp = thumb.get("filepath")
        if not fp:
            continue
        cur = os.path.splitext(fp)[1][1:].lower()
        real = sniff_image_ext(fp)
        if real is None:
            thumb["filepath"] = None
            ftm.pop(fp, None)
            continue
        if real == "avif":
            if ffmpeg and _convert_avif_to_jpg(ffmpeg, fp):
                if cur in ("jpg", "jpeg"):
                    continue
                real = "jpg"
            else:
                thumb["filepath"] = None
                ftm.pop(fp, None)
                continue
        elif real == (cur if cur != "jpeg" else "jpg"):
            continue
        new = os.path.splitext(fp)[0] + "." + real
        os.replace(fp, new)
        thumb["filepath"] = new
        dst = ftm.pop(fp, None)
        ftm[new] = new if dst in (None, fp) else os.path.splitext(dst)[0] + "." + real


class _PairSizePP(PostProcessor):
    def __init__(self, task: Any) -> None:
        super().__init__()
        self._task = task

    def run(self, information: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        sanitize_extension(information, force=True)
        pair = len(information.get("requested_formats") or ()) > 1
        size = information.get("filesize") or information.get("filesize_approx")
        if not size and "requested_formats" in information:
            size = sum(
                (f.get("filesize") or f.get("filesize_approx") or 0)
                for f in information.get("requested_formats") or ()
            )
        with self._task.lock:
            self._task.pair = self._task.pair or pair
            if size:
                self._task.total = max(self._task.total, int(size))
        return [], information


class _RequestMetadataPP(PostProcessor):
    def __init__(self, task: Any) -> None:
        super().__init__()
        self._task = task

    def run(self, information: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        req = self._task.req
        if not self._task.playlist_items:
            if req.title:
                information["title"] = req.title
            if isinstance(req, PageRequest) and req.page_url:
                information["webpage_url"] = req.page_url
            if not information.get("duration") and req.duration_secs:
                information["duration"] = float(req.duration_secs)
        return [], information


class _RequestThumbnailPP(PostProcessor):
    def __init__(self, task: Any, tmp_dir: Path) -> None:
        super().__init__()
        self._task = task
        self._tmp = tmp_dir

    def run(self, information: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if any(
            t.get("filepath") and os.path.exists(t["filepath"])
            for t in information.get("thumbnails") or ()
        ):
            return [], information
        url = self._task.req.thumbnail
        if not url or self._downloader is None:
            return [], information
        ext = determine_ext(url, "jpg").lower()
        if ext not in ("jpg", "jpeg", "png", "webp", "avif"):
            ext = "jpg"
        path = self._tmp / f"cover.{ext}"
        try:
            self._tmp.mkdir(parents=True, exist_ok=True)
            with self._downloader.urlopen(url) as resp:
                data = resp.read(MAX_COVER_BYTES + 1)
            if len(data) > MAX_COVER_BYTES:
                return [], information
            path.write_bytes(data)
            if sniff_image_ext(str(path)) is None:
                with contextlib.suppress(OSError):
                    path.unlink()
                return [], information
        except Exception as exc:
            self.report_warning(f"thumbnail fetch failed: {exc}")
            return [], information
        information["thumbnails"] = [{"url": url, "filepath": str(path)}]
        return [], information


# ---- hooks & execution -------------------------------------------------------


def _progress_hook(task: Any, db: Store) -> Callable[[dict[str, Any]], None]:
    last_update = 0.0
    last_key: tuple[str, int, int] | None = None
    last_status = ""
    playlist = bool(task.playlist_by_index)
    gen = task.gen

    def hook(d: dict[str, Any]) -> None:
        nonlocal last_update, last_key, last_status
        with task.control_lock:
            _check_cancelled(task, gen)
            status = d.get("status")
            persist: tuple[str, Status, int, int] | None = None
            due_notify = False
            item = (
                task.playlist_by_index.get((d.get("info_dict") or {}).get("playlist_index"))
                if playlist
                else None
            )
            with task.lock:
                task.dl_seen = True
                if status == "paused":
                    task.status = Status.PAUSED
                    task.speed = 0.0
                elif status == "downloading":
                    task.status = Status.ACTIVE
                    task.phase = ""
                    dl = int(d.get("downloaded_bytes") or 0)
                    task.downloaded = max(task.downloaded, task.done_bytes + dl)
                    if item is not None:
                        item["status"] = Status.ACTIVE
                        item["downloaded"] = item["done"] + dl
                        item["speed"] = float(d.get("speed") or 0.0)
                    if tb := int(d.get("total_bytes") or 0):
                        if item is not None:
                            item["total"] = max(item["total"], item["done"] + tb)
                        exact = task.done_bytes + tb
                        task.total = (
                            max(task.total, exact)
                            if (playlist or (task.pair and not task.done_bytes))
                            else exact
                        )
                        task.total = max(task.total, task.downloaded)
                    elif est := int(d.get("total_bytes_estimate") or 0):
                        task.total = max(task.total, task.done_bytes + est)
                        if item is not None:
                            item["total"] = max(item["total"], item["done"] + est)
                    task.speed = float(d.get("speed") or 0.0)
                    if not playlist and (fc := int(d.get("fragment_count") or 0)):
                        task.fragments = {
                            "done": min(int(d.get("fragment_index") or 0), fc),
                            "total": fc,
                        }
                elif status == "finished":
                    task.speed = 0.0
                    if not playlist and (fc := int(d.get("fragment_count") or 0)):
                        task.fragments = {"done": fc, "total": fc}
                    leg = int(d.get("total_bytes") or d.get("downloaded_bytes") or 0)
                    task.done_bytes += leg
                    task.downloaded = max(task.downloaded, task.done_bytes)
                    task.total = max(task.total, task.downloaded)
                    if item is not None:
                        item["done"] += leg
                        item["downloaded"] = item["done"]
                        item["total"] = max(item["total"], item["done"])
                        item["speed"] = 0.0
                if fn := d.get("filename"):
                    if playlist:
                        if item is not None:
                            item["filename"] = fn
                    else:
                        task.filename = fn
                now = time.monotonic()
                due = now - last_update >= UPDATE_INTERVAL
                if due:
                    last_update = now
                    due_notify = True
                key = (str(task.status), task.downloaded, task.total)
                if key != last_key and (due or str(task.status) != last_status):
                    last_key = key
                    last_status = str(task.status)
                    persist = (task.gid, task.status, task.downloaded, task.total)
            if persist:
                db.update_progress(*persist)
            if due_notify:
                task.changed()

    return hook


def _pp_hook(task: Any, db: Store) -> Callable[[dict[str, Any]], None]:
    playlist = bool(task.playlist_by_index)
    gen = task.gen

    def hook(d: dict[str, Any]) -> None:
        with task.control_lock:
            _check_cancelled(task, gen)
            st = d.get("status")
            if st == "started" and task.dl_seen:
                with task.lock:
                    entered = task.status != Status.POSTPROCESSING
                    task.status = Status.POSTPROCESSING
                    task.phase = "Processing"
                    task.speed = 0.0
                if entered:
                    db.update_status(task.gid, Status.POSTPROCESSING)
                task.changed()
            if st in ("started", "finished"):
                info = d.get("info_dict") or {}
                if fp := info.get("filepath"):
                    with task.lock:
                        if not playlist:
                            task.filename = fp
                        if fs := info.get("filesize"):
                            task.total = max(task.total, int(fs))
                        if (
                            st == "finished"
                            and playlist
                            and (item := task.playlist_by_index.get(info.get("playlist_index")))
                        ):
                            item["status"] = Status.COMPLETE
                            item["filename"] = fp
                            item["speed"] = 0.0
                    task.changed()

    return hook


def _apply_scoped_headers(info: dict[str, Any], req: Any) -> None:
    if not req.contexts or not isinstance(info, dict):
        return

    def headers_for(url: str) -> dict[str, str]:
        host = host_of(url)
        if not host:
            return {}
        out: dict[str, str] = {}
        for ctx in req.contexts:
            if not host_matches(host, host_of(ctx.url)):
                continue
            for pair in ctx.headers:
                low = pair.name.lower()
                if low.startswith("x-") or low in (
                    "authorization",
                    "origin",
                    "referer",
                    "user-agent",
                    "accept-language",
                ):
                    out[pair.name] = pair.value
        return out

    def visit(entry: dict[str, Any]) -> None:
        for fmt in entry.get("formats") or ():
            if isinstance(fmt, dict) and (scoped := headers_for(str(fmt.get("url") or ""))):
                fmt.setdefault("http_headers", {}).update(scoped)
        if scoped := headers_for(str(entry.get("url") or "")):
            entry.setdefault("http_headers", {}).update(scoped)
        for child in entry.get("entries") or ():
            if isinstance(child, dict):
                visit(child)

    visit(info)


def _inject_subtitles(info: dict[str, Any], req: Any) -> None:
    if not isinstance(req, PageRequest) or not req.subtitles:
        return
    subs = info.setdefault("subtitles", {})
    for track in req.subtitles:
        if not track.url:
            continue
        entries = subs.setdefault(track.lang or "und", [])
        if any(e.get("url") == track.url for e in entries):
            continue
        entry: dict[str, Any] = {"url": track.url}
        if track.name:
            entry["name"] = track.name
        entries.append(entry)


def _is_connect_failure(message: str) -> bool:
    low = message.lower()
    return any(marker in low for marker in _CONNECT_MARKERS)


def hls_fallback_format(task: Any, cache: ProbeCache) -> dict[str, Any] | None:
    info = cache.read_task(task.gid)
    if not info or not isinstance(task.req, PageRequest):
        return None
    q = task.req.quality
    if q and q.audio_only:
        return None
    formats = [f for f in info.get("formats") or () if isinstance(f, dict)]
    height = int(q.height or 0) if q else 0
    if not height and task.req.repr_id:
        chosen = next(
            (f for f in formats if str(f.get("format_id") or "") == task.req.repr_id), None
        )
        if chosen is None or chosen.get("vcodec") in (None, "none"):
            return None
        height = int(chosen.get("height") or 0)
    candidates = [
        f for f in formats if is_stream_format(f) and f.get("url") and not f.get("has_drm")
    ]
    if not candidates:
        return None
    ordered = order_stream_candidates(candidates)
    if height:
        exact = [f for f in ordered if int(f.get("height") or 0) == height]
        if not exact:
            above = [f for f in ordered if int(f.get("height") or 0) > height]
            if above:
                ceiling = min(int(f.get("height") or 0) for f in above)
                exact = [f for f in above if int(f.get("height") or 0) == ceiling]
        ordered = exact or ordered
    return ordered[0]


def _extract_opts(task: Any, settings: AppSettings, config: AppConfig) -> ExtractOptions:
    return msgspec.structs.replace(
        settings.to_extract_options(config.resolve_ffmpeg(settings.ffmpeg_path)),
        contexts=list(task.req.contexts),
    )


def _direct_file_info(task: Any, url: str) -> dict[str, Any]:
    raw_name = task.req.filename if isinstance(task.req, FileRequest) else ""
    name = output_name(raw_name or "", preserve_ext=True)
    ext = (
        Path(name).suffix.lstrip(".").lower()
        or Path(urlsplit(url).path.rstrip("/")).suffix.lstrip(".").lower()
        or "bin"
    )
    info: dict[str, Any] = {
        "_type": "video",
        "id": task.gid,
        "title": task.req.title or Path(name).stem or task.gid,
        "url": url,
        "ext": ext,
        "protocol": urlsplit(url).scheme,
        "webpage_url": url,
        "extractor": "DownloadAnything",
        "extractor_key": "DownloadAnything",
    }
    if task.req.expected_size:
        info["filesize"] = int(task.req.expected_size)
    return info


def _download_with_ydl(
    task: Any,
    settings: AppSettings,
    config: AppConfig,
    db: Store,
    cookies: CookieJarStore,
    cache: ProbeCache,
    params: dict[str, Any],
    url: str,
) -> Any:
    gen = task.gen
    params = {
        **params,
        "progress_hooks": [_progress_hook(task, db)],
        "postprocessor_hooks": [_pp_hook(task, db)],
    }
    with SanitizingYoutubeDL(params) as ydl:
        ydl.params["cookiefile"] = None
        cookies.copy_into(_extract_opts(task, settings, config), ydl)
        ydl.add_post_processor(_PairSizePP(task), when="before_dl")
        ydl.add_post_processor(_RequestMetadataPP(task), when="before_dl")

        deferred: list[tuple[Any, dict[str, Any], str, str | None]] = []
        write_subs = ydl._write_subtitles
        write_thumbs = ydl._write_thumbnails
        post_process = ydl.post_process
        ydl._write_subtitles = lambda i, f: deferred.append(("s", i, f, None)) or {}
        ydl._write_thumbnails = lambda label, i, f, b=None: deferred.append((label, i, f, b)) or {}
        allow_pp = not (isinstance(task.req, FileRequest) and task.req.postprocess is False)
        req_thumb = (
            _RequestThumbnailPP(task, config.task_tmp_dir(task.gid))
            if (allow_pp and settings.embed_thumbnail and task.req.thumbnail)
            else None
        )
        if req_thumb is not None:
            req_thumb.set_downloader(ydl)

        def deferred_pp(
            filename: str, info: dict[str, Any], files_to_move: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            def processing(phase: str) -> None:
                with task.control_lock:
                    _check_cancelled(task, gen)
                    with task.lock:
                        entered = task.status != Status.POSTPROCESSING
                        task.status = Status.POSTPROCESSING
                        task.phase = phase
                        task.speed = 0.0
                    if entered:
                        db.update_status(task.gid, Status.POSTPROCESSING)
                    task.changed()

            processing("Processing")
            ftm = files_to_move if files_to_move is not None else {}
            hooks = ydl._progress_hooks
            ydl._progress_hooks = [lambda _d: _check_cancelled(task, gen)]
            try:
                for label, item_info, fn, b in deferred:
                    processing("Downloading subtitles" if label == "s" else "Downloading cover")
                    if label != "s":
                        for t in item_info.get("thumbnails") or ():
                            with contextlib.suppress(_UnsafeExtensionError):
                                _UnsafeExtensionError.sanitize_extension(str(t.get("ext") or ""))
                                continue
                            t.pop("ext", None)
                    try:
                        if label == "s":
                            subs = item_info.get("requested_subtitles") or {}
                            if len(subs) <= 1:
                                ret = write_subs(item_info, fn) or []
                            else:
                                ret = []
                                for lang, sub in subs.items():
                                    ret.extend(
                                        write_subs(
                                            {**item_info, "requested_subtitles": {lang: sub}}, fn
                                        )
                                        or []
                                    )
                        else:
                            ret = write_thumbs(label, item_info, fn, b)
                    except _UnsafeExtensionError as exc:
                        log.warning(
                            "skipping thumbnail write — unsafe ext", gid=task.gid, error=str(exc)
                        )
                        continue
                    if ret:
                        ftm.update(dict(ret))
            finally:
                ydl._progress_hooks = hooks
            deferred.clear()
            processing("Processing")
            if req_thumb is not None:
                req_thumb.run(info)
            for t in info.get("thumbnails") or ():
                if (fp := t.get("filepath")) and fp not in ftm:
                    ftm[fp] = fp
            ffmpeg_bin = config.resolve_ffmpeg(settings.ffmpeg_path)
            _fix_thumb_exts(info, ftm, ffmpeg_bin)
            saved_pps = list(ydl._pps.get("post_process") or ())
            if saved_pps:
                target_fmt = settings.media_format or "mp4"
                ydl._pps["post_process"] = [
                    pp
                    for pp in saved_pps
                    if not isinstance(pp, FFmpegVideoRemuxerPP)
                    or _can_remux(filename, info, target_fmt, ffmpeg_bin)
                ]
            try:
                return post_process(filename, info, ftm)
            finally:
                if saved_pps:
                    ydl._pps["post_process"] = saved_pps

        ydl.post_process = deferred_pp
        if seeds := seeds_from_contexts(task.req.contexts):
            seed_cookies(ydl, seeds)

        # Direct file vs cached replay vs fresh extract.
        if isinstance(task.req, FileRequest) and task.req.media == "file":
            info = _direct_file_info(task, url)
            _apply_scoped_headers(info, task.req)
            return ydl.process_ie_result(info, download=True)

        opts = _extract_opts(task, settings, config)
        is_page = isinstance(task.req, PageRequest)
        extractor_name = (task.req.extractor or "").lower() if is_page else ""
        page_url = (task.req.page_url or "") if is_page else ""
        has_repr = bool(is_page and task.req.repr_id)
        source_url, ie = (
            (page_url, None)
            if (extractor_name in _REPROBE_EXTRACTORS and page_url and page_url != url)
            else (
                url,
                "Generic"
                if (is_media_url(url) or (extractor_name == "custom" and not has_repr))
                else None,
            )
        )

        def fresh() -> Any:
            info = ydl.extract_info(source_url, download=False, ie_key=ie)
            _apply_scoped_headers(info, task.req)
            _inject_subtitles(info, task.req)
            if not task.playlist_items and isinstance(info, dict):
                cache.write_task(task.gid, ydl.sanitize_info(info))
            return ydl.process_ie_result(info, download=True)

        cached = cache.read_task(task.gid)
        from_disk = cached is not None
        hit_opts, hit_url = opts, url
        if cached is None:
            is_pl = isinstance(task.req, PlaylistDownloadRequest)
            variants = (msgspec.structs.replace(opts, playlist=True), opts) if is_pl else (opts,)
            urls = [url]
            if is_page:
                for extra in (task.req.probe_url, task.req.page_url):
                    if extra and extra not in urls:
                        urls.append(extra)
            for cand_url in urls:
                for cand_opts in variants:
                    if hit := cache.get_info(cand_opts, cand_url):
                        cached, hit_opts, hit_url = hit, cand_opts, cand_url
                        break
                if cached is not None:
                    break
            if cached is not None:
                cache.write_task(task.gid, cached)
        if cached is None:
            return fresh()
        _apply_scoped_headers(cached, task.req)
        _inject_subtitles(cached, task.req)
        try:
            return ydl.process_ie_result(cached, download=True)
        except Exception as exc:
            msg = str(exc)
            if (
                task.cancel.is_set()
                or isinstance(exc, DownloadCancelled)
                or "Postprocessing:" in msg
            ):
                raise
            if "aria2-next download failed" in msg and _is_connect_failure(msg):
                raise
            log.warning("cached replay failed — re-extracting", gid=task.gid, error=clean_text(msg))
            with contextlib.suppress(OSError):
                cache.task_path(task.gid).unlink(missing_ok=True)
            if not from_disk:
                cache.drop_info(hit_opts, hit_url)
            return fresh()


def download_with_fallbacks(
    task: Any,
    settings: AppSettings,
    config: AppConfig,
    db: Store,
    cookies: CookieJarStore,
    cache: ProbeCache,
    aria2: Aria2Service,
    url: str,
) -> Any:
    """Download via aria2-next, falling back to native yt-dlp on 403 and HLS on dead CDN."""
    params = build_download_params(task, settings, config, aria2)
    try:
        return _download_with_ydl(task, settings, config, db, cookies, cache, params, url)
    except DownloadError as exc:
        msg = str(exc)
        if task.cancel.is_set() or "aria2-next download failed" not in msg:
            raise
        if "403" in msg:
            log.warning("aria2 leg 403 — retrying native yt-dlp", gid=task.gid)
            native = msgspec.structs.replace(settings, downloader_engine=EngineKind.YTDLP)
            native_params = build_download_params(task, native, config, aria2)
            return _download_with_ydl(task, native, config, db, cookies, cache, native_params, url)
        with task.lock:
            started = task.downloaded > 0
        fallback = (
            None if started or not _is_connect_failure(msg) else hls_fallback_format(task, cache)
        )
        if fallback is None:
            raise
        log.warning(
            "direct CDN unreachable — retrying via HLS rendition",
            gid=task.gid,
            format=fallback.get("format_id"),
        )
        fb_params = build_download_params(task, settings, config, aria2, fallback=fallback)
        return _download_with_ydl(task, settings, config, db, cookies, cache, fb_params, url)


def clean_download_error(exc: BaseException) -> str:
    return clean_error(exc)
