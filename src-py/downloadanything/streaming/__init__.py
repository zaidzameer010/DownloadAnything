"""HLS/DASH manifest discovery, inventory caching, and in-process streaming downloads."""

from .inventory import (
    InventoryEntry,
    ResolvedSelection,
    StreamPlan,
    StreamService,
    merge_stream_items,
)
from .manifest import (
    EngineTrack,
    StreamFetchError,
    StreamingError,
    SubtitlePlan,
    UnsupportedStream,
)

__all__ = [
    "EngineTrack",
    "InventoryEntry",
    "ResolvedSelection",
    "StreamFetchError",
    "StreamPlan",
    "StreamService",
    "StreamingError",
    "SubtitlePlan",
    "UnsupportedStream",
    "merge_stream_items",
]
