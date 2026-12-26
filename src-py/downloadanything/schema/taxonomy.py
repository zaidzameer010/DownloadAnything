"""Single source of truth for media vocabulary, defaults, and shared caps.

`tools/codegen.py` generates `ui/src/taxonomy.ts` and `ext/taxonomy.js` from
this module so Python, TypeScript, and the MV3 extension can never drift.
"""

from __future__ import annotations

# Active containers offered to users.
VIDEO_EXTS: tuple[str, ...] = ("mp4", "webm", "mkv", "mov", "m4v", "ts")
AUDIO_EXTS: tuple[str, ...] = ("mp3", "m4a", "aac", "opus", "flac", "wav")

# Recognized as media during URL classification, never steered to users.
RETIRED_VIDEO_EXTS: tuple[str, ...] = (
    "avi",
    "3gp",
    "wmv",
    "flv",
    "mpg",
    "mpeg",
    "m2ts",
    "m2v",
    "vob",
    "asf",
    "f4v",
    "3g2",
    "ogv",
)
RETIRED_AUDIO_EXTS: tuple[str, ...] = ("ogg", "oga", "wma", "aiff", "alac")
RETIRED_EXTS: tuple[str, ...] = (*RETIRED_VIDEO_EXTS, *RETIRED_AUDIO_EXTS)

ALL_VIDEO_EXTS: frozenset[str] = frozenset((*VIDEO_EXTS, *RETIRED_VIDEO_EXTS))
ALL_AUDIO_EXTS: frozenset[str] = frozenset((*AUDIO_EXTS, *RETIRED_AUDIO_EXTS))

HLS_EXTS: tuple[str, ...] = ("m3u8", "m3u")
DASH_EXTS: tuple[str, ...] = ("mpd",)
PLAYLIST_EXTS: tuple[str, ...] = ("pls", "xspf", "asx", "smil")
IMAGE_EXTS: tuple[str, ...] = (
    "jpg",
    "jpeg",
    "png",
    "webp",
    "gif",
    "avif",
    "bmp",
    "svg",
    "ico",
    "tif",
    "tiff",
    "heic",
    "heif",
    "jxl",
    "apng",
)
SCRIPT_EXTS: tuple[str, ...] = ("php", "asp", "aspx", "jsp", "cgi", "pl")
TRANSPORT_EXTS: tuple[str, ...] = ("ts", "m4s")

MASTER_STEMS: tuple[str, ...] = ("master", "manifest", "multivariant", "multi", "playlist")
SEGMENT_STEMS_TRANSPORT: tuple[str, ...] = (
    "seg",
    "segment",
    "chunk",
    "init",
    "frag",
    "part",
    "range",
    "piece",
)

MIME_CONTAINERS: dict[str, str] = {
    "mp4": "mp4",
    "x-m4v": "mp4",
    "webm": "webm",
    "x-matroska": "mkv",
    "matroska": "mkv",
    "quicktime": "mov",
    "mp2t": "ts",
    "aac": "aac",
    "opus": "opus",
    "flac": "flac",
    "x-flac": "flac",
    "wav": "wav",
    "x-wav": "wav",
}

MEDIA_EXTS: frozenset[str] = (
    ALL_VIDEO_EXTS
    | ALL_AUDIO_EXTS
    | frozenset(HLS_EXTS)
    | frozenset(DASH_EXTS)
    | frozenset(PLAYLIST_EXTS)
)

MEDIA_SIGNAL_TOKENS: frozenset[str] = frozenset(
    {
        "audio",
        "clip",
        "dash",
        "download",
        "embed",
        "file",
        "format",
        "hls",
        "manifest",
        "media",
        "movie",
        "play",
        "player",
        "source",
        "stream",
        "video",
        "watch",
    }
)

ORIG_AUDIO = "ba[format_note*=original]"
LOW_TITLE_SOURCES: frozenset[str] = frozenset({"document_title", "h1", "filename", "hint"})

# ---- extraction result codes -------------------------------------------------
CODE_FAIL = 1
CODE_NO_MEDIA = 3
CODE_DRM = 4

# ---- install defaults --------------------------------------------------------
DEFAULT_API_PORT = 16801
DEFAULT_RPC_PORT = 16802
TOKEN_LENGTH = 24
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)
DEFAULT_ACCEPT_LANG = "en-US,en;q=0.9"
IMPERSONATE = "chrome"

# ---- timings (seconds) -------------------------------------------------------
UPDATE_INTERVAL = 0.5
SEED_SAMPLE_SECS = 2.0
WORKER_JOIN_TIMEOUT = 30.0
SHUTDOWN_JOIN_TIMEOUT = 5.0
SEND_TIMEOUT_SECS = 5.0
RPC_TIMEOUT_SECS = 15.0
RPC_CONNECT_TIMEOUT_SECS = 5.0
RPC_CLOSE_TIMEOUT_SECS = 2.0
RPC_PING_INTERVAL_SECS = 20.0
DAEMON_START_TIMEOUT_SECS = 6.0

# ---- resource bounds ---------------------------------------------------------
MAX_CONCURRENT_TASKS = 16
MAX_WS_REQUESTS = 64
MAX_GLOBAL_DOWNLOADS = 250
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_TRACKS = 512
MAX_MANIFEST_SEGMENTS = 20_000
MAX_MANIFEST_WARNINGS = 32
MAX_XML_NODES = 50_000
MAX_XML_DEPTH = 64
MAX_XML_ATTRIBUTES = 100_000
MAX_XML_TEXT = 4096
STREAM_INVENTORY_TTL = 1800
STREAM_INVENTORY_CACHE = 256
MAX_PROBE_WORKERS = 8
MAX_PURGE_WORKERS = 8
MAX_THUMB_URL_CHARS = 4096
MAX_THUMB_BYTES = 8 * 1024 * 1024
MAX_COVER_BYTES = 32 * 1024 * 1024
MAX_TORRENT_BYTES = 20 * 1024 * 1024
MAX_PLAYLIST_NAME_CHARS = 120
MAX_CONFLICT_RENAMES = 1000
MIN_PIECE_BYTES = 1024 * 1024
MAX_PIECE_BYTES = 8 * 1024 * 1024
RPC_MAX_MESSAGE_BYTES = 64 * 1024 * 1024
