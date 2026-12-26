"""Filesystem-safe output naming, playlist paths, archive IDs, and range specs."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

from ..config import AppConfig
from ..schema.taxonomy import MAX_PLAYLIST_NAME_CHARS
from ..schema.wire import AppSettings

_NAME_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_OUTPUT_NAME = 150
_PL_DIR_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_PL_DIR_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def output_dir(config: AppConfig, settings: AppSettings, category: str | None = None) -> str:
    """Resolve the destination folder for a task category, else the default Downloads dir."""
    if category:
        for cat in settings.categories:
            if cat.name == category and cat.path:
                return os.path.expanduser(cat.path)
    return str(config.default_downloads_dir())


def output_name(name: str, *, preserve_ext: bool = False) -> str:
    """Sanitize an untrusted filename or stem."""
    cleaned = re.sub(r"\s+", " ", _NAME_BAD.sub(" ", name or "")).strip(" .")
    if len(cleaned) <= _MAX_OUTPUT_NAME:
        return cleaned
    stem, ext = os.path.splitext(cleaned)
    if preserve_ext and 1 < len(ext) <= 12 and ext[1:].isalnum():
        return f"{stem[: _MAX_OUTPUT_NAME - len(ext)].rstrip(' .')}{ext}"
    return cleaned[:_MAX_OUTPUT_NAME].strip(" .")


def playlist_dir_name(title: str | None) -> str:
    name = re.sub(r"\s+", " ", _PL_DIR_BAD.sub(" ", title or "")).strip(" .")[
        :MAX_PLAYLIST_NAME_CHARS
    ]
    if name.upper() in _PL_DIR_RESERVED:
        name = f"_{name}"
    return name or "Playlist"


def playlist_folder(
    config: AppConfig, settings: AppSettings, category: str | None, title: str | None
) -> str:
    return str(Path(output_dir(config, settings, category)) / playlist_dir_name(title))


def numbered_item_file(index: int, folder: Path) -> Path | None:
    hit = next(folder.glob(f"{index:02d} - *"), None)
    return hit if hit and hit.is_file() else None


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def unique_output_path(directory: Path, stem: str, ext: str, *, overwrite: bool) -> Path:
    """Return final target path; increment `(2)`, `(3)`... when overwrite is False."""
    target = directory / f"{stem}.{ext}"
    if overwrite or not target.exists():
        return target
    for idx in range(2, 1000):
        candidate = directory / f"{stem} ({idx}).{ext}"
        if not candidate.exists():
            return candidate
    raise OSError(f"could not find free output filename for {stem}.{ext}")


def format_selection(indices: list[int]) -> str:
    """Convert 1-based indices to compact range syntax (`"1-3,5"`)."""
    nums = sorted({int(i) for i in indices if int(i) > 0})
    parts: list[str] = []
    start = prev = 0
    for n in nums:
        if start == 0:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            parts.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = n
    if start:
        parts.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(parts)


def archived_ids(config: AppConfig, gid: str) -> set[str]:
    """Read yt-dlp download archive IDs recorded for a playlist task."""
    try:
        lines = (config.task_tmp_dir(gid) / "archive.txt").read_text().splitlines()
    except OSError:
        return set()
    return {line.partition(" ")[2].strip() for line in lines if " " in line}
