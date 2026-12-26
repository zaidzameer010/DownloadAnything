"""Injectable runtime paths and binary resolution.

Zero import-time filesystem side effects. `DOWNLOADANYTHING_DATA_DIR` isolates
tests and dev runs without touching the user's real application data directory.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path


def default_data_dir() -> Path:
    if override := os.environ.get("DOWNLOADANYTHING_DATA_DIR"):
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DownloadAnything"
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "DownloadAnything"
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "DownloadAnything"


@dataclass(slots=True)
class AppConfig:
    """All filesystem locations owned by one backend instance."""

    data_dir: Path
    downloads_dir: Path | None = None
    _ffmpeg_cache: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls) -> AppConfig:
        return cls(data_dir=default_data_dir())

    @property
    def db_path(self) -> Path:
        return self.data_dir / "downloadanything.db"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "downloadanything.log"

    @property
    def pid_path(self) -> Path:
        return self.data_dir / "downloadanything.pid"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "downloadanything.lock"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def aria2_state_dir(self) -> Path:
        return self.data_dir / "aria2-next"

    def task_tmp_dir(self, gid: str) -> Path:
        return self.tmp_dir / gid

    def clean_task_tmp(self, gid: str) -> None:
        shutil.rmtree(self.task_tmp_dir(gid), ignore_errors=True)

    def default_downloads_dir(self) -> Path:
        return self.downloads_dir if self.downloads_dir is not None else Path.home() / "Downloads"

    def resolve_ffmpeg(self, configured: str = "") -> str | None:
        """Resolve ffmpeg from setting, PATH, or macOS Homebrew; misses stay uncached."""
        if hit := self._ffmpeg_cache.get(configured):
            if Path(hit).is_file():
                return hit
            self._ffmpeg_cache.pop(configured, None)
        found: str | None = None
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file():
                found = str(candidate)
        if found is None:
            found = shutil.which("ffmpeg")
        if found is None:
            for path in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
                if Path(path).is_file():
                    found = path
                    break
        if found is not None:
            self._ffmpeg_cache[configured] = found
        return found

    @staticmethod
    def resolve_aria2(configured: str = "") -> str | None:
        """Resolve aria2-next strictly from explicit setting or ARIA2_NEXT_PATH."""
        raw = configured or os.environ.get("ARIA2_NEXT_PATH", "")
        if not raw:
            return None
        path = Path(raw).expanduser()
        if not path.is_file():
            return None
        if os.name != "nt" and not os.access(path, os.X_OK):
            try:
                path.chmod(path.stat().st_mode | 0o755)
            except OSError:
                return None
        return str(path) if os.access(path, os.X_OK) else None
