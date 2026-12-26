"""In-process streaming task runner (no subprocess worker).

aria2-next downloads and assembles the selected HLS/DASH tracks into the task
temp directory; a single in-process yt-dlp postprocessing pass embeds metadata,
chapters, and optional thumbnail, then moves the file atomically into the
output directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from pathlib import Path
from typing import Any

import structlog
from yt_dlp import YoutubeDL
from yt_dlp.postprocessor.embedthumbnail import EmbedThumbnailPP
from yt_dlp.postprocessor.ffmpeg import FFmpegMetadataPP
from yt_dlp.utils import DownloadCancelled

from ..aria2.daemon import Progress, media_leg_gid
from ..aria2.service import Aria2Service
from ..download.naming import unique_output_path
from ..log import YDL_LOGGER, clean_text
from ..net import fetch_thumbnail
from ..schema.taxonomy import MAX_COVER_BYTES
from ..schema.wire import (
    AppSettings,
    Status,
    StreamRequest,
    StreamTrackProgress,
    TrackKind,
)
from ..store import Store
from .inventory import StreamPlan, StreamService
from .manifest import StreamingError

log = structlog.get_logger(__name__)


def init_task_stream(req: StreamRequest) -> dict[str, Any]:
    sel = req.stream
    tracks: list[StreamTrackProgress] = []
    if sel.video_track_id:
        tracks.append(StreamTrackProgress(id=sel.video_track_id, kind=TrackKind.VIDEO))
    tracks.extend(StreamTrackProgress(id=tid, kind=TrackKind.AUDIO) for tid in sel.audio_track_ids)
    tracks.extend(
        StreamTrackProgress(id=tid, kind=TrackKind.SUBTITLE) for tid in sel.subtitle_track_ids
    )
    return {
        "phase": "resolve",
        "tracks": tracks,
        "warnings": [],
        "sourceId": sel.source_id or None,
        "revision": sel.inventory_revision or None,
        "videoTrackId": sel.video_track_id,
        "audioTrackIds": list(sel.audio_track_ids),
        "subtitleTrackIds": list(sel.subtitle_track_ids),
    }


def _as_num(value: Any) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except TypeError, ValueError:
        return 0.0


def _media_bytes_and_total(prog: Progress, expected_bw: int, current_total: int) -> tuple[int, int]:
    """Derive `(downloaded_bytes, total_bytes)` from aria2-next `media` fields."""
    media = prog.media or {}
    downloaded = max(prog.completed, int(_as_num(media.get("downloadedLength"))))
    if prog.total > 0:
        return downloaded, prog.total
    frac = _as_num(media.get("progress"))
    dur_ms = _as_num(media.get("duration"))
    if frac <= 0.0 and dur_ms > 0.0:
        done_ms = _as_num(media.get("completedDuration"))
        if done_ms > 0.0:
            frac = done_ms / dur_ms
    if 0.005 <= frac <= 1.0 and downloaded > 0:
        return downloaded, max(downloaded, int(downloaded / frac))
    if current_total <= 0 and expected_bw > 0 and dur_ms > 0.0:
        return downloaded, max(downloaded, int(expected_bw * (dur_ms / 1000.0) / 8))
    return downloaded, current_total


def _expected_spec(plan: StreamPlan) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    raw_video = plan.expected.get("video") if plan.expected else None
    video: dict[str, Any] | None = raw_video if isinstance(raw_video, dict) else None
    raw_audios = plan.expected.get("audios") if plan.expected else None
    audios: list[dict[str, Any]] = list(raw_audios) if isinstance(raw_audios, list) else []
    if video is None and plan.video_track_id:
        video = {"trackId": plan.video_track_id}
    if not audios and plan.audio_track_ids:
        audios = [{"trackId": tid} for tid in plan.audio_track_ids]
    return video, audios


def _postprocess_in_process(
    plan: StreamPlan,
    assembled: Path,
    cancel: Any,
) -> Path:
    """Apply metadata/chapters/thumbnail embedding in-process and move to output dir."""
    if cancel.is_set():
        raise DownloadCancelled("aborted by user")
    tmp_dir = Path(plan.temp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(plan.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(plan.filename).stem
    ext = plan.container
    final = unique_output_path(out_dir, stem, ext, overwrite=plan.overwrite)

    working = assembled
    if plan.ffmpeg and (plan.embed_metadata or plan.embed_chapters or plan.embed_thumbnail):
        opts: dict[str, Any] = {
            "quiet": True,
            "noprogress": True,
            "logger": YDL_LOGGER,
            "ffmpeg_location": plan.ffmpeg,
        }
        info: dict[str, Any] = {
            "title": plan.title,
            "webpage_url": plan.page_url or plan.manifest_url,
            "filepath": str(working),
            "ext": ext,
        }
        if plan.thumbnail and plan.embed_thumbnail:
            try:
                body, ct = fetch_thumbnail(
                    plan.thumbnail,
                    plan.page_url or plan.manifest_url,
                    verify=plan.check_certificate,
                )
                if len(body) <= MAX_COVER_BYTES:
                    thumb_ext = {"image/png": "png", "image/webp": "webp"}.get(ct, "jpg")
                    thumb_path = tmp_dir / f"cover.{thumb_ext}"
                    thumb_path.write_bytes(body)
                    info["thumbnails"] = [{"filepath": str(thumb_path)}]
            except Exception as exc:
                log.debug("stream thumbnail fetch skipped", error=clean_text(str(exc)))
        if cancel.is_set():
            raise DownloadCancelled("aborted by user")
        with YoutubeDL(opts) as ydl:
            if plan.embed_metadata or plan.embed_chapters:
                pp_meta = FFmpegMetadataPP(
                    ydl, add_chapters=plan.embed_chapters, add_metadata=plan.embed_metadata
                )
                _, info = pp_meta.run(info)
            if plan.embed_thumbnail and info.get("thumbnails"):
                pp_thumb = EmbedThumbnailPP(ydl, already_have_thumbnail=False)
                with contextlib.suppress(Exception):
                    _, info = pp_thumb.run(info)
            if fp := info.get("filepath"):
                working = Path(str(fp))

    if cancel.is_set():
        raise DownloadCancelled("aborted by user")
    try:
        os.replace(working, final)
    except OSError:
        shutil.move(str(working), str(final))
    return final


async def run_stream_task(
    task: Any,
    settings: AppSettings,
    db: Store,
    stream_service: StreamService,
    aria2: Aria2Service,
    gen: int,
) -> None:
    """Resolve plan -> fetch via aria2-next media leg -> postprocess in-process."""
    req: StreamRequest = task.req
    with task.lock:
        task.phase = "Probing"
        if task.stream is not None:
            task.stream["phase"] = "resolve"
    task.changed()

    plan_err = ""
    plan: StreamPlan | None = None
    action_req = None
    entry = None
    try:
        plan, action_req, entry = await asyncio.to_thread(
            stream_service.resolve_task_plan, task.gid, gen, req, settings
        )
    except StreamingError as exc:
        plan_err = clean_text(str(exc))
    if plan_err:
        with task.lock:
            if task.gen == gen and not task.cancel.is_set():
                task.status = Status.ERROR
                task.error = plan_err
            else:
                return
        db.mark_error(task.gid, plan_err)
        log.error("stream plan failed", gid=task.gid, url=req.url, error=plan_err)
        task.changed()
        return

    if action_req is not None or plan is None:
        with task.lock:
            if task.gen == gen:
                task.status = Status.PAUSED
                task.phase = ""
                if task.stream is not None and action_req is not None:
                    task.stream["actionRequired"] = action_req
        db.update_status(task.gid, Status.PAUSED)
        task.changed()
        return

    expected_bw = 0
    if entry is not None:
        inv = entry.inventory
        vt = inv.track(plan.video_track_id) if plan.video_track_id else None
        expected_v = (
            {
                "width": vt.width,
                "height": vt.height,
                "bandwidth": vt.bandwidth or vt.average_bandwidth,
                "language": vt.language,
            }
            if vt is not None
            else None
        )
        expected_a: list[dict[str, Any]] = [
            {"bandwidth": at.bandwidth or at.average_bandwidth, "language": at.language}
            for aid in plan.audio_track_ids
            if (at := inv.track(aid))
        ]
        plan.expected = {"video": expected_v, "audios": expected_a}
        expected_bw = int((expected_v or {}).get("bandwidth") or 0) + sum(
            int(a.get("bandwidth") or 0) for a in expected_a
        )
        if plan.duration_secs and expected_bw > 0:
            with task.lock:
                if task.gen == gen and task.downloaded <= 0:
                    task.total = int(expected_bw * float(plan.duration_secs) / 8)

    leg_gid = media_leg_gid(
        task.gid,
        plan.video_track_id,
        plan.audio_track_ids,
        list(req.stream.subtitle_track_ids),
        plan.container,
    )
    with task.lock:
        task.aria2_gid = leg_gid
        task.aria2_gids.add(leg_gid)
        task.phase = "Downloading"
        if task.stream is not None:
            task.stream["phase"] = "download"
            task.stream["protocol"] = plan.protocol
    task.changed()

    def on_progress(prog: Progress) -> None:
        with task.lock:
            if task.gen != gen:
                return
            downloaded, total = _media_bytes_and_total(prog, expected_bw, task.total)
            if downloaded > 0 or prog.completed > 0:
                task.downloaded = downloaded
            if total > 0:
                task.total = total
            task.speed = prog.speed
            if media := prog.media:
                frags_done = int(
                    media.get("segmentsCompleted") or media.get("downloadedSegments") or 0
                )
                frags_total = int(media.get("segmentsTotal") or media.get("totalSegments") or 0)
                if frags_total > 0:
                    task.fragments = {"done": frags_done, "total": frags_total}
        task.changed()

    expected_video, expected_audios = _expected_spec(plan)
    os.makedirs(plan.temp_dir, exist_ok=True)
    outcome = await aria2.download_media_leg(
        gid=leg_gid,
        manifest_url=plan.manifest_url,
        headers=plan.http_headers,
        cookies=plan.cookies,
        captured=plan.request_contexts,
        out_dir=plan.temp_dir,
        out_name=plan.filename,
        settings=settings,
        expected_video=expected_video,
        expected_audios=expected_audios,
        proxy=plan.proxy or "",
        container=plan.container,
        check_certificate=plan.check_certificate,
        cancel=task.cancel,
        pause=lambda: task.status == Status.PAUSED,
        on_progress=on_progress,
    )
    with task.lock:
        task.aria2_gids.discard(leg_gid)

    if outcome.cancelled or task.cancel.is_set() or task.gen != gen:
        return
    if not outcome.ok:
        with task.lock:
            task.status = Status.ERROR
            task.error = clean_text(outcome.error or "stream download failed")
            task.speed = 0.0
            err = task.error
        db.mark_error(task.gid, err)
        log.error("stream download failed", gid=task.gid, url=plan.manifest_url, error=err)
        task.changed()
        return

    with task.lock:
        task.status = Status.POSTPROCESSING
        task.phase = "Processing"
        task.speed = 0.0
        if task.stream is not None:
            task.stream["phase"] = "postprocess"
    db.update_status(task.gid, Status.POSTPROCESSING)
    task.changed()

    try:
        final = await asyncio.to_thread(
            _postprocess_in_process, plan, Path(outcome.path), task.cancel
        )
    except DownloadCancelled:
        return
    except Exception as exc:
        with task.lock:
            if task.gen == gen and not task.cancel.is_set():
                task.status = Status.ERROR
                task.error = clean_text(str(exc))
                err = task.error
            else:
                return
        db.mark_error(task.gid, err)
        log.exception("stream postprocess failed", gid=task.gid, error=err)
        task.changed()
        return

    size = final.stat().st_size if final.is_file() else task.downloaded
    with task.lock:
        if task.gen != gen:
            return
        task.status = Status.COMPLETE
        task.phase = ""
        task.filename = str(final)
        task.error = ""
        task.total = size
        task.downloaded = size
        if task.stream is not None:
            task.stream["phase"] = "complete"
    db.mark_complete(task.gid, str(final), size)
    task.changed()
