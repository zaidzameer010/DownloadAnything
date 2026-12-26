"""Unified extraction pipeline: yt-dlp, custom HTML/API discovery, and sniffed fallback."""

from .cache import ProbeCache
from .meta import MediaProber, filename_title, looks_like_filename
from .service import ExtractorService, refilter_probe
from .ytdlp import (
    YtdlpExtractor,
    apply_common_ydl_opts,
    build_probe_params,
    clean_error,
    scoped_ydl,
)

__all__ = [
    "ExtractorService",
    "MediaProber",
    "ProbeCache",
    "YtdlpExtractor",
    "apply_common_ydl_opts",
    "build_probe_params",
    "clean_error",
    "filename_title",
    "looks_like_filename",
    "refilter_probe",
    "scoped_ydl",
]
