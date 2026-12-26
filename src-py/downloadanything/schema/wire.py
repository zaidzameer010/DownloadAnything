"""Typed wire contract and domain models — uniform camelCase JSON everywhere.

Every request, response, snapshot, setting, event, and error shared across
Python, the React UI, and the Chrome extension is declared here once.
`tools/codegen.py` emits `ui/src/wire.ts` directly from these definitions.
"""

from __future__ import annotations

from enum import StrEnum

import msgspec
from msgspec import Struct, field

from .taxonomy import DEFAULT_API_PORT, DEFAULT_RPC_PORT, MAX_CONCURRENT_TASKS

# ---- enums -------------------------------------------------------------------


class Status(StrEnum):
    """Task lifecycle state stored in SQLite and pushed in snapshots."""

    WAITING = "waiting"
    ACTIVE = "active"
    POSTPROCESSING = "postprocessing"
    SEEDING = "seeding"
    SELECTING = "selecting"
    PAUSED = "paused"
    COMPLETE = "complete"
    ERROR = "error"
    REMOVED = "removed"


RUNNING_STATUSES = frozenset({Status.ACTIVE, Status.POSTPROCESSING})
PAUSABLE_STATUSES = RUNNING_STATUSES | {Status.WAITING, Status.SEEDING}
TERMINAL_STATUSES = frozenset({Status.COMPLETE, Status.ERROR, Status.REMOVED})


class Action(StrEnum):
    """Download-control verbs sent over RPC."""

    PAUSE = "pause"
    PAUSE_ALL = "pauseAll"
    RESUME = "resume"
    UNPAUSE_ALL = "unpauseAll"
    RETRY = "retry"
    SHOW_FILE = "showFile"
    REMOVE = "remove"
    PURGE = "purge"


GLOBAL_ACTIONS = frozenset({Action.PAUSE_ALL, Action.UNPAUSE_ALL, Action.PURGE})


class ErrorCode(StrEnum):
    BAD_REQUEST = "bad_request"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    UNAVAILABLE = "unavailable"
    INTERNAL = "internal"


class EngineKind(StrEnum):
    ARIA2_NEXT = "aria2_next"
    YTDLP = "ytdlp"


class FileAllocation(StrEnum):
    NONE = "none"
    PREALLOC = "prealloc"
    FALLOC = "falloc"
    TRUNC = "trunc"


class MinTlsVersion(StrEnum):
    TLS11 = "TLSv1.1"
    TLS12 = "TLSv1.2"
    TLS13 = "TLSv1.3"


class BtEncryption(StrEnum):
    PREFERRED = "preferred"
    REQUIRED = "required"
    DISABLED = "disabled"


class BtTransport(StrEnum):
    TCP = "tcp"
    UTP = "utp"
    BOTH = "both"


class PlayerClient(StrEnum):
    DEFAULT = "default"
    WEB = "web"
    WEB_SAFARI = "web_safari"
    WEB_EMBEDDED = "web_embedded"
    ANDROID = "android"
    ANDROID_VR = "android_vr"
    IOS = "ios"
    VISIONOS = "visionos"
    TV = "tv"
    TV_SAMSUNG = "tv_samsung"
    TV_SIMPLY = "tv_simply"
    MWEB = "mweb"


class MediaKind(StrEnum):
    PROGRESSIVE = "progressive"
    STREAM = "stream"
    AUDIO = "audio"


class StreamProtocol(StrEnum):
    HLS = "hls"
    DASH = "dash"


class TrackKind(StrEnum):
    VIDEO = "video"
    AUDIO = "audio"
    SUBTITLE = "subtitle"


class Protection(StrEnum):
    CLEAR = "clear"
    AES_128 = "aes-128"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class Availability(StrEnum):
    LISTED = "listed"
    VERIFIED = "verified"
    INACCESSIBLE = "inaccessible"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class StreamPhase(StrEnum):
    RESOLVE = "resolve"
    DOWNLOAD = "download"
    CACHE = "cache"
    POSTPROCESS = "postprocess"
    COMPLETE = "complete"


class CodecPriority(StrEnum):
    EFFICIENCY = "efficiency"
    COMPATIBILITY = "compatibility"


class RenditionPriority(StrEnum):
    CODEC = "codec"
    BITRATE = "bitrate"


# ---- errors ------------------------------------------------------------------


class ErrorBody(Struct, rename="camel"):
    code: str
    message: str


class RpcError(Exception):
    """Request-level failure carrying the machine-readable code for the client."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def error_body(code: ErrorCode, message: str) -> ErrorBody:
    return ErrorBody(code=code, message=message)


_EXCEPTION_CODES: tuple[tuple[type[BaseException], ErrorCode], ...] = (
    (msgspec.ValidationError, ErrorCode.BAD_REQUEST),
    (ValueError, ErrorCode.BAD_REQUEST),
    (TypeError, ErrorCode.BAD_REQUEST),
    (KeyError, ErrorCode.BAD_REQUEST),
    (RuntimeError, ErrorCode.UNAVAILABLE),
)


def code_for(exc: BaseException) -> ErrorCode:
    for kind, code in _EXCEPTION_CODES:
        if isinstance(exc, kind):
            return code
    return ErrorCode.INTERNAL


# ---- shared value types ------------------------------------------------------


class HeaderPair(Struct, rename="camel"):
    name: str = ""
    value: str = ""


class RequestContext(Struct, rename="camel"):
    """Per-origin captured headers and optional extension media classification."""

    url: str = ""
    headers: list[HeaderPair] = field(default_factory=list)
    kind: str | None = None
    protocol: str | None = None
    stream_role: str | None = None
    mime: str | None = None
    label: str | None = None
    height: int | None = None
    width: int | None = None
    codecs: str | None = None


class SubtitleTrack(Struct, rename="camel"):
    url: str = ""
    lang: str | None = None
    name: str | None = None


class QualitySelection(Struct, rename="camel"):
    height: int | None = None
    bandwidth: int | None = None
    audio_only: bool | None = None


class StreamSelection(Struct, rename="camel"):
    source_id: str = ""
    inventory_revision: str = ""
    video_track_id: str | None = None
    audio_track_ids: list[str] = field(default_factory=list)
    subtitle_track_ids: list[str] = field(default_factory=list)


class PlaylistItem(Struct, rename="camel"):
    index: int = 0
    id: str = ""
    url: str = ""
    title: str = ""
    ie_key: str = ""
    thumbnail: str | None = None
    duration_secs: float | None = None


class PlaylistRequest(Struct, rename="camel"):
    title: str = ""
    url: str = ""
    count: int = 0
    items: list[PlaylistItem] = field(default_factory=list)


# ---- settings ----------------------------------------------------------------


class Category(Struct, rename="camel"):
    name: str = ""
    path: str = ""


class SiteRule(Struct, rename="camel"):
    enabled: bool = True
    host_pattern: str = ""
    max_connection_per_server: int = 1


class AppSettings(Struct, rename="camel"):
    """Persisted app configuration (`settings.doc` JSON + `categories` table)."""

    categories: list[Category] = field(default_factory=list)
    api_port: int = DEFAULT_API_PORT
    api_token: str = ""
    run_on_startup: bool = False
    max_concurrent_downloads: int = 4
    downloader_engine: EngineKind = EngineKind.ARIA2_NEXT
    player_client: PlayerClient = PlayerClient.DEFAULT
    ffmpeg_path: str = ""
    aria2_next_path: str = ""
    aria2_rpc_port: int = DEFAULT_RPC_PORT
    aria2_split: int = 64
    aria2_max_connection_per_server: int = 64
    aria2_min_split_size: str = "1M"
    aria2_file_allocation: FileAllocation = FileAllocation.NONE
    aria2_min_tls_version: MinTlsVersion = MinTlsVersion.TLS12
    aria2_max_overall_download_limit: str = "0"
    aria2_max_download_limit: str = "0"
    aria2_max_overall_upload_limit: str = "0"
    aria2_max_upload_limit: str = "0"
    aria2_lowest_speed_limit: str = "0"
    aria2_retry_wait: int = 0
    aria2_state_save_interval: int = 10
    site_rules: list[SiteRule] = field(default_factory=list)
    bt_seed_ratio: float = 1.0
    bt_seed_time: int = 0
    bt_max_peers: int = 100
    bt_max_connections: int = 500
    bt_max_uploads: int = 20
    bt_max_uploads_per_torrent: int = 4
    bt_listen_port: int = 6881
    bt_enable_dht: bool = True
    bt_enable_pex: bool = True
    bt_enable_lpd: bool = True
    bt_port_mapping: bool = True
    bt_encryption: BtEncryption = BtEncryption.PREFERRED
    bt_transport: BtTransport = BtTransport.BOTH
    bt_seed_unverified: bool = False
    bt_super_seeding: bool = False
    bt_detach_share_only: bool = False
    bt_external_ip: str = ""
    bt_external_port: int = 0
    bt_rate_limit_overhead: bool = False
    bt_sequential: bool = False
    bt_trackers: str = ""
    media_format: str = ""
    embed_thumbnail: bool = True
    embed_subtitles: bool = True
    embed_chapters: bool = True
    embed_metadata: bool = True
    check_certificate: bool = True
    cookies_file: str = ""
    cookies_browser: str = "off"
    timeout_secs: int = 30
    retries: int = 3

    def __post_init__(self) -> None:
        self.api_port = max(1024, min(65535, int(self.api_port)))
        self.aria2_rpc_port = max(1024, min(65535, int(self.aria2_rpc_port)))
        self.max_concurrent_downloads = max(
            1, min(MAX_CONCURRENT_TASKS, int(self.max_concurrent_downloads))
        )

    def to_extract_options(self, ffmpeg_path: str | None = None) -> ExtractOptions:
        return ExtractOptions(
            cookies_file=self.cookies_file or None,
            cookies_browser=(
                self.cookies_browser
                if self.cookies_browser and self.cookies_browser != "off"
                else None
            ),
            timeout_secs=self.timeout_secs,
            retries=self.retries,
            player_client=(
                str(self.player_client) if self.player_client != PlayerClient.DEFAULT else None
            ),
            check_certificate=self.check_certificate,
            ffmpeg_path=ffmpeg_path,
        )


# ---- extraction & probe ------------------------------------------------------


class ExtractOptions(Struct, rename="camel"):
    contexts: list[RequestContext] = field(default_factory=list)
    max_items: int | None = None
    cookies_file: str | None = None
    cookies_browser: str | None = None
    referer: str | None = None
    title: str | None = None
    thumbnail: str | None = None
    user_agent: str | None = None
    proxy: str | None = None
    timeout_secs: int | None = None
    retries: int | None = None
    rate_limit_rps: float | None = None
    extract_concurrency: int | None = None
    player_client: str | None = None
    check_certificate: bool | None = None
    ffmpeg_path: str | None = None
    playlist: bool | None = None


class ProbeFilterOptions(Struct, rename="camel"):
    codec_priority: CodecPriority = CodecPriority.EFFICIENCY
    rendition_priority: RenditionPriority = RenditionPriority.CODEC
    min_height: int = 360
    dedupe_renditions: bool = True
    include_unknown_resolution: bool = True

    def __post_init__(self) -> None:
        if not 0 <= self.min_height <= 4320:
            raise ValueError("minHeight must be between 0 and 4320")


class Quality(Struct, rename="camel", omit_defaults=True):
    height: int | None = None
    width: int | None = None
    bandwidth: int | None = None
    label: str | None = None
    fps: float | None = None
    hdr: str | None = None
    channels: int | None = None
    sample_rate: int | None = None


class LinkHeaders(Struct, rename="camel", omit_defaults=True):
    referer: str | None = None


class MediaLink(Struct, rename="camel", omit_defaults=True):
    url: str
    kind: MediaKind
    quality: Quality | None = None
    container: str | None = None
    codecs: str | None = None
    protocol: str | None = None
    headers: LinkHeaders | None = None
    expires_at: int | None = None
    repr_id: str | None = None
    page_url: str | None = None
    probed_size: int | None = None


class StreamTrack(Struct, rename="camel", omit_defaults=True):
    id: str
    kind: TrackKind
    codecs: str | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    dynamic_range: str | None = None
    language: str | None = None
    name: str | None = None
    role: str | None = None
    channels: int | None = None
    sample_rate: int | None = None
    bandwidth: int | None = None
    average_bandwidth: int | None = None
    default: bool = False
    forced: bool = False
    group: str | None = None
    protection: str = Protection.UNKNOWN
    availability: str = Availability.LISTED
    segmented: bool = False
    segments: int | None = None
    muxed: bool = False
    video_only: bool = False
    iframe: bool = False
    note: str | None = None


class StreamInventory(Struct, rename="camel", omit_defaults=True):
    source_id: str = ""
    revision: str = ""
    protocol: str = ""
    title: str | None = None
    duration_secs: float | None = None
    tracks: list[StreamTrack] = field(default_factory=list)
    source_tracks: list[StreamTrack] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    live: bool | None = None
    protection: str = Protection.UNKNOWN
    support: str | None = None

    def track(self, track_id: str) -> StreamTrack | None:
        return next((t for t in self.tracks if t.id == track_id), None)

    def source_track(self, track_id: str) -> StreamTrack | None:
        return next((t for t in self.source_tracks if t.id == track_id), None)


class MediaItem(Struct, rename="camel", omit_defaults=True):
    id: str
    page_url: str
    title: str | None = None
    duration_secs: float | None = None
    expected_size: int | None = None
    thumbnail: str | None = None
    description: str | None = None
    uploader: str | None = None
    published_at: int | None = None
    width: int | None = None
    height: int | None = None
    subtitles: list[SubtitleTrack] = field(default_factory=list)
    formats: list[MediaLink] = field(default_factory=list)
    source_formats: list[MediaLink] = field(default_factory=list)
    stream: StreamInventory | None = None


class PlaylistEntry(Struct, rename="camel", omit_defaults=True):
    index: int
    url: str
    id: str | None = None
    ie_key: str | None = None
    title: str | None = None
    duration_secs: float | None = None
    thumbnail: str | None = None


class PlaylistInfo(Struct, rename="camel", omit_defaults=True):
    id: str | None = None
    title: str | None = None
    url: str | None = None
    count: int | None = None
    entries: list[PlaylistEntry] = field(default_factory=list)


class PageResult(Struct, rename="camel", omit_defaults=True):
    input: str
    final_url: str | None = None
    extractor: str | None = None
    items: list[MediaItem] = field(default_factory=list)
    title: str | None = None
    thumbnail: str | None = None
    duration_secs: float | None = None
    playlist: PlaylistInfo | None = None
    error: str | None = None
    error_code: int | None = None


# ---- download requests (tagged union) ----------------------------------------


class RequestBase(Struct, rename="camel"):
    url: str = ""
    created_at: int | None = None
    title: str | None = None
    duration_secs: float | None = None
    description: str | None = None
    uploader: str | None = None
    published_at: int | None = None
    width: int | None = None
    height: int | None = None
    filename_hint: str | None = None
    referer: str | None = None
    thumbnail: str | None = None
    category: str | None = None
    expected_size: int | None = None
    overwrite: bool | None = None
    contexts: list[RequestContext] = field(default_factory=list)


class FileRequest(RequestBase, tag="file", tag_field="kind"):
    filename: str | None = None
    media: str | None = None
    postprocess: bool | None = None


class PageRequest(RequestBase, tag="page", tag_field="kind"):
    media: str | None = None
    repr_id: str | None = None
    page_url: str | None = None
    probe_url: str | None = None
    extractor: str | None = None
    quality: QualitySelection | None = None
    subtitles: list[SubtitleTrack] = field(default_factory=list)


class StreamRequest(RequestBase, tag="stream", tag_field="kind"):
    stream: StreamSelection = field(default_factory=StreamSelection)
    page_url: str | None = None


class TorrentRequest(RequestBase, tag="torrent", tag_field="kind"):
    torrent: str | None = None
    select_files: str | None = None


class PlaylistDownloadRequest(RequestBase, tag="playlist", tag_field="kind"):
    playlist: PlaylistRequest = field(default_factory=PlaylistRequest)


DownloadRequest = (
    FileRequest | PageRequest | StreamRequest | TorrentRequest | PlaylistDownloadRequest
)


# ---- torrents ----------------------------------------------------------------


class TorrentFileEntry(Struct, rename="camel"):
    index: str
    path: str
    length: str


class TorrentPreview(Struct, rename="camel", omit_defaults=True):
    name: str
    torrent: str
    files: list[TorrentFileEntry] = field(default_factory=list)
    mode: str | None = None
    info_hash_v1: str | None = None
    info_hash_v2: str | None = None
    total_length: str | None = None


class TorrentInfo(Struct, rename="camel", omit_defaults=True):
    info_hash: str | None = None
    name: str | None = None
    mode: str | None = None
    state: str | None = None
    file_selection_state: str | None = None
    num_peers: str | None = None
    num_seeds: str | None = None
    upload_speed: str | None = None
    progress: str | None = None
    availability: str | None = None
    seeding_time: str | None = None


# ---- task snapshots & status -------------------------------------------------


class DownloadFile(Struct, rename="camel", omit_defaults=True):
    path: str
    index: str | None = None
    length: str | None = None
    completed_length: str | None = None
    selected: str | None = None


class Fragments(Struct, rename="camel"):
    done: int = 0
    total: int = 0


class PlaylistItemState(Struct, rename="camel", omit_defaults=True):
    index: int
    status: Status
    downloaded: int = 0
    total: int = 0
    url: str | None = None
    title: str | None = None
    duration_secs: float | None = None
    filename: str | None = None
    error: str | None = None


class PlaylistTaskState(Struct, rename="camel", omit_defaults=True):
    title: str = ""
    url: str = ""
    count: int = 0
    items: list[PlaylistItemState] = field(default_factory=list)


class StreamTrackProgress(Struct, rename="camel", omit_defaults=True):
    id: str
    kind: TrackKind
    status: str = Status.WAITING
    downloaded: int = 0
    speed: float = 0.0
    label: str | None = None
    total: int | None = None
    total_source: str | None = None
    frags_done: int = 0
    frags_total: int | None = None


class StreamActionRequired(Struct, rename="camel"):
    code: str
    message: str
    choices: list[str] = field(default_factory=list)


class StreamTaskInfo(Struct, rename="camel", omit_defaults=True):
    phase: str = StreamPhase.RESOLVE
    protocol: str | None = None
    tracks: list[StreamTrackProgress] = field(default_factory=list)
    action_required: StreamActionRequired | None = None
    warnings: list[str] = field(default_factory=list)
    source_id: str | None = None
    revision: str | None = None
    video_track_id: str | None = None
    audio_track_ids: list[str] = field(default_factory=list)
    subtitle_track_ids: list[str] = field(default_factory=list)


class TaskMeta(Struct, rename="camel", omit_defaults=True):
    url: str = ""
    filename_hint: str | None = None
    filename: str | None = None
    title: str | None = None
    duration_secs: float | None = None
    description: str | None = None
    uploader: str | None = None
    published_at: int | None = None
    width: int | None = None
    height: int | None = None
    quality: QualitySelection | None = None
    repr_id: str | None = None
    page_url: str | None = None
    thumbnail: str | None = None
    referer: str | None = None
    media: str | None = None
    created_at: int | None = None


class DownloadInfo(Struct, rename="camel", omit_defaults=True):
    gid: str
    status: Status
    phase: str = ""
    total_length: str = "0"
    completed_length: str = "0"
    download_speed: str = "0"
    dir: str = ""
    created_at: int = 0
    files: list[DownloadFile] = field(default_factory=list)
    error_message: str = ""
    fragments: Fragments | None = None
    bittorrent: TorrentInfo | None = None
    playlist: PlaylistTaskState | None = None
    stream: StreamTaskInfo | None = None
    downloadanything: TaskMeta | None = None


class GlobalStat(Struct, rename="camel"):
    download_speed: str = "0"
    num_active: str = "0"


class DownloadsSnapshot(Struct, rename="camel"):
    stat: GlobalStat
    active: list[DownloadInfo] = field(default_factory=list)
    waiting: list[DownloadInfo] = field(default_factory=list)
    stopped: list[DownloadInfo] = field(default_factory=list)
    error: str | None = None


class NameCheck(Struct, rename="camel", omit_defaults=True):
    conflict: bool
    dir: str | None = None
    suggested: str | None = None


class EngineStatus(Struct, rename="camel", omit_defaults=True):
    running: bool
    version: str | None = None
    error: str | None = None


class YtDlpInfo(Struct, rename="camel", omit_defaults=True):
    ffmpeg_available: bool
    ytdlp_path: str | None = None
    ffmpeg_path: str | None = None
    aria2_next_available: bool = False
    aria2_next_running: bool = False
    aria2_next_path: str | None = None
    aria2_next_version: str | None = None
    aria2_next_rpc_port: int | None = None


# ---- extension push ----------------------------------------------------------


class ChromeDownloadMeta(Struct, rename="camel", omit_defaults=True):
    url: str
    id: int | None = None
    final_url: str | None = None
    referrer: str | None = None
    name: str | None = None
    ext: str | None = None
    mime: str | None = None
    file_size: int | None = None
    total_bytes: int | None = None
    start_time: str | None = None
    danger: str | None = None
    incognito: bool | None = None


class PushPayload(Struct, rename="camel", omit_defaults=True):
    url: str
    referer: str | None = None
    title: str | None = None
    thumbnail: str | None = None
    contexts: list[RequestContext] = field(default_factory=list)
    download: ChromeDownloadMeta | None = None
