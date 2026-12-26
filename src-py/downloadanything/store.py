"""Persistent SQLite store for tasks, settings, and categories.

Clean schema with zero legacy migration code:
- `tasks`: one row per download (`status` carries `seeding` directly).
- `settings`: single JSON document (`version`, `doc`) owned by `AppSettings`.
- `categories`: named output folders enumerated by the UI.
"""

from __future__ import annotations

import secrets
import sqlite3
import string
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec
import orjson
import structlog

from .schema.taxonomy import TOKEN_LENGTH
from .schema.wire import (
    TERMINAL_STATUSES,
    AppSettings,
    Category,
    DownloadRequest,
    Status,
)

log = structlog.get_logger(__name__)

SETTINGS_VERSION = 2
_TOKEN_ALPHA = string.ascii_letters + string.digits

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    gid TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    req_json TEXT NOT NULL,
    status TEXT NOT NULL,
    total_length INTEGER NOT NULL DEFAULT 0,
    completed_length INTEGER NOT NULL DEFAULT 0,
    file_path TEXT,
    error_message TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC);
CREATE TABLE IF NOT EXISTS categories (
    name TEXT PRIMARY KEY,
    path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL,
    doc TEXT NOT NULL
);
"""

_EXPECTED_TABLES = {
    "tasks": {
        "gid",
        "url",
        "req_json",
        "status",
        "total_length",
        "completed_length",
        "file_path",
        "error_message",
        "created_at",
    },
    "settings": {"id", "version", "doc"},
    "categories": {"name", "path"},
}


def generate_token(length: int = TOKEN_LENGTH) -> str:
    """URL-safe token from OS entropy."""
    return "".join(secrets.choice(_TOKEN_ALPHA) for _ in range(length))


@dataclass(slots=True)
class StoredTask:
    gid: str
    req: DownloadRequest
    status: Status
    total_length: int
    completed_length: int
    file_path: str
    error_message: str
    created_at: int


class Store:
    """Thread-safe SQLite WAL store owned by one `AppRuntime`."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        self._lock = threading.Lock()
        self._closed = False
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA mmap_size=67108864")
            self._conn.execute("PRAGMA cache_size=-16384")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._reset_mismatched_tables()
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def _reset_mismatched_tables(self) -> None:
        """Drop any table from a prior incompatible schema — no migrations."""
        for table, expected in _EXPECTED_TABLES.items():
            cols = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if cols and cols != expected:
                log.warning("schema changed — recreating table", table=table, previous=sorted(cols))
                self._conn.execute(f"DROP TABLE {table}")

    def close(self) -> None:
        """Checkpoint WAL and close the connection. Idempotent."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                log.debug("wal checkpoint failed", error=exc)
            self._conn.close()

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            if self._closed:
                return 0
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.rowcount

    def _run(self, label: str, sql: str, params: tuple[Any, ...] = (), **fields: Any) -> int:
        try:
            return self._execute(sql, params)
        except sqlite3.Error as exc:
            log.warning(label, error=exc, **fields)
            return 0

    # ---- settings ------------------------------------------------------------

    def load_settings(self) -> AppSettings:
        """Load persisted settings + categories; mint a fresh API token if absent."""
        doc: dict[str, Any] = {}
        categories: list[Category] = []
        try:
            with self._lock:
                if not self._closed:
                    row = self._conn.execute(
                        "SELECT version, doc FROM settings WHERE id = 1"
                    ).fetchone()
                    if row and row[0] == SETTINGS_VERSION:
                        decoded = orjson.loads(row[1])
                        if isinstance(decoded, dict):
                            doc = decoded
                    elif row:
                        log.warning(
                            "settings version changed — resetting",
                            stored=row[0],
                            current=SETTINGS_VERSION,
                        )
                    cat_rows = self._conn.execute(
                        "SELECT name, path FROM categories ORDER BY rowid"
                    ).fetchall()
                    categories = [Category(name=str(n), path=str(p)) for n, p in cat_rows]
        except (sqlite3.Error, ValueError) as exc:
            log.warning("settings load failed — using defaults", error=exc)
        doc["categories"] = msgspec.to_builtins(categories)
        settings = patch_settings(AppSettings(), doc)
        if not settings.api_token:
            settings.api_token = generate_token()
        return settings

    def save_settings(self, settings: AppSettings) -> None:
        """Persist settings and categories atomically. Raises on sqlite error."""
        doc = msgspec.to_builtins(settings)
        doc.pop("categories", None)
        payload = msgspec.json.encode(doc).decode()
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO settings (id, version, doc) VALUES (1, ?, ?)",
                    (SETTINGS_VERSION, payload),
                )
                self._conn.execute("DELETE FROM categories")
                self._conn.executemany(
                    "INSERT INTO categories (name, path) VALUES (?, ?)",
                    [(c.name, c.path) for c in settings.categories],
                )
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                raise

    # ---- tasks ---------------------------------------------------------------

    def upsert_task(
        self,
        gid: str,
        req: DownloadRequest,
        status: Status,
        total_length: int,
        created_at: int,
    ) -> None:
        self._run(
            "task insert failed",
            """
            INSERT OR REPLACE INTO tasks (
                gid, url, req_json, status,
                total_length, completed_length, created_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (
                gid,
                req.url,
                msgspec.json.encode(req).decode(),
                str(status),
                int(total_length),
                int(created_at),
            ),
            gid=gid,
        )

    def update_progress(self, gid: str, status: Status, done: int, total: int) -> None:
        self._run(
            "progress update failed",
            """
            UPDATE tasks
            SET status = ?, completed_length = ?,
                total_length = CASE WHEN ? > 0 THEN ? ELSE total_length END
            WHERE gid = ?
            """,
            (str(status), int(done), int(total), int(total), gid),
            gid=gid,
        )

    def update_status(self, gid: str, status: Status) -> None:
        self._run(
            "status update failed",
            "UPDATE tasks SET status = ? WHERE gid = ?",
            (str(status), gid),
            gid=gid,
        )

    def mark_complete(self, gid: str, file_path: str, size: int) -> None:
        self._run(
            "mark complete failed",
            """
            UPDATE tasks
            SET status = ?, file_path = ?, total_length = ?,
                completed_length = ?, error_message = NULL
            WHERE gid = ?
            """,
            (str(Status.COMPLETE), file_path, int(size), int(size), gid),
            gid=gid,
        )

    def mark_seeding(self, gid: str, file_path: str, size: int) -> None:
        self._run(
            "mark seeding failed",
            """
            UPDATE tasks
            SET status = ?, file_path = ?, total_length = ?,
                completed_length = ?, error_message = NULL
            WHERE gid = ?
            """,
            (str(Status.SEEDING), file_path, int(size), int(size), gid),
            gid=gid,
        )

    def mark_error(self, gid: str, message: str) -> None:
        self._run(
            "mark error failed",
            "UPDATE tasks SET status = ?, error_message = ? WHERE gid = ?",
            (str(Status.ERROR), message, gid),
            gid=gid,
        )

    def delete_task(self, gid: str) -> None:
        self._run("delete task failed", "DELETE FROM tasks WHERE gid = ?", (gid,), gid=gid)

    def purge_finished(self) -> int:
        return self._run(
            "purge finished failed",
            "DELETE FROM tasks WHERE status IN (?, ?)",
            (str(Status.COMPLETE), str(Status.SEEDING)),
        )

    def task_gids(self) -> set[str]:
        with self._lock:
            if self._closed:
                return set()
            rows = self._conn.execute("SELECT gid FROM tasks").fetchall()
        return {str(row[0]) for row in rows}

    def load_tasks(self) -> list[StoredTask]:
        """Restore persisted tasks newest-first; unfinished active tasks become PAUSED."""
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT gid, req_json, status, total_length,
                       completed_length, file_path, error_message, created_at
                FROM tasks
                ORDER BY created_at DESC
                """
            ).fetchall()
        out: list[StoredTask] = []
        for gid, req_json, raw_status, total, done, file_path, error, created_at in rows:
            try:
                req = msgspec.json.decode(req_json, type=DownloadRequest)
            except msgspec.DecodeError as exc:
                log.warning("skipping unreadable task row", gid=gid, error=exc)
                continue
            try:
                status = Status(raw_status)
            except ValueError:
                status = Status.PAUSED
            if status not in TERMINAL_STATUSES and status != Status.SEEDING:
                status = Status.PAUSED
            out.append(
                StoredTask(
                    gid=str(gid),
                    req=req,
                    status=status,
                    total_length=int(total or 0),
                    completed_length=int(done or 0),
                    file_path=str(file_path or ""),
                    error_message=str(error or ""),
                    created_at=int(created_at or 0),
                )
            )
        return out


_SETTINGS_WIRE_FIELDS = frozenset(f.encode_name for f in msgspec.structs.fields(AppSettings))


def patch_settings(base: AppSettings, patch: dict[str, Any]) -> AppSettings:
    """Apply a camelCase partial patch onto `base`, ignoring unknown keys."""
    merged = msgspec.to_builtins(base)
    for key, value in patch.items():
        if key in _SETTINGS_WIRE_FIELDS:
            merged[key] = value
    result = msgspec.convert(merged, AppSettings)
    if not result.api_token:
        result.api_token = base.api_token or generate_token()
    return result
