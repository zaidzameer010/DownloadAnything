//! Shared runtime paths and live backend credential reads from SQLite.

use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::time::Duration;

use hmac::{Hmac, Mac};
use rusqlite::{Connection, OpenFlags};
use serde::Deserialize;
use sha2::Sha256;

pub const DEFAULT_API_PORT: u16 = 16801;
const BUSY_TIMEOUT: Duration = Duration::from_millis(750);

/// WebSocket and `/thumb` credentials owned by the Python backend in SQLite.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BackendInfo {
    pub token: String,
    pub port: u16,
    /// Read-only HMAC token for `/thumb`, matching Python's `thumb_token`.
    pub thumb_token: String,
}

impl Default for BackendInfo {
    fn default() -> Self {
        Self {
            token: String::new(),
            port: DEFAULT_API_PORT,
            thumb_token: String::new(),
        }
    }
}

/// Derive the hex HMAC-SHA256 thumbnail token for `api_token`.
#[must_use]
pub fn thumb_token(api_token: &str) -> String {
    let Ok(mut mac) = Hmac::<Sha256>::new_from_slice(api_token.as_bytes()) else {
        return String::new();
    };
    mac.update(b"thumb");
    let digest = mac.finalize().into_bytes();
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(out, "{byte:02x}");
    }
    out
}

/// Application data directory, honoring `DOWNLOADANYTHING_DATA_DIR`.
#[must_use]
pub fn data_dir() -> PathBuf {
    if let Some(override_dir) = std::env::var_os("DOWNLOADANYTHING_DATA_DIR")
        && !override_dir.is_empty()
    {
        return PathBuf::from(override_dir);
    }
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map_or_else(|| PathBuf::from("."), PathBuf::from);
    #[cfg(target_os = "macos")]
    {
        home.join("Library/Application Support/DownloadAnything")
    }
    #[cfg(windows)]
    {
        std::env::var_os("APPDATA")
            .map_or_else(|| home.join("AppData/Roaming"), PathBuf::from)
            .join("DownloadAnything")
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        std::env::var_os("XDG_DATA_HOME")
            .map_or_else(|| home.join(".local/share"), PathBuf::from)
            .join("DownloadAnything")
    }
}

#[must_use]
pub fn db_path() -> PathBuf {
    data_dir().join("downloadanything.db")
}

#[must_use]
pub fn log_path() -> PathBuf {
    data_dir().join("downloadanything.log")
}

#[must_use]
pub fn pid_path() -> PathBuf {
    data_dir().join("downloadanything.pid")
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct SettingsDoc {
    api_token: Option<String>,
    api_port: Option<u16>,
    run_on_startup: Option<bool>,
}

fn read_settings_doc(path: &Path) -> Option<SettingsDoc> {
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    // Backend writes progress on its own WAL connection; tolerate brief locks.
    let _ = conn.busy_timeout(BUSY_TIMEOUT);
    let doc: String = conn
        .query_row("SELECT doc FROM settings WHERE id = 1", [], |row| {
            row.get(0)
        })
        .ok()?;
    serde_json::from_str(&doc).ok()
}

fn read_backend_info(path: &Path) -> Option<BackendInfo> {
    let doc = read_settings_doc(path)?;
    let token = doc.api_token.unwrap_or_default();
    Some(BackendInfo {
        thumb_token: thumb_token(&token),
        token,
        port: doc.api_port.unwrap_or(DEFAULT_API_PORT),
    })
}

#[must_use]
pub fn backend_info() -> BackendInfo {
    read_backend_info(&db_path()).unwrap_or_default()
}

fn read_run_on_startup(path: &Path) -> Option<bool> {
    read_settings_doc(path)?.run_on_startup
}

#[must_use]
pub fn run_on_startup() -> Option<bool> {
    read_run_on_startup(&db_path())
}

#[cfg(test)]
mod tests {
    use super::*;
    use uuid::Uuid;

    fn temp_db(doc: Option<&str>) -> (PathBuf, PathBuf) {
        let dir = std::env::temp_dir().join(format!("downloadanything-cfg-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("downloadanything.db");
        let conn = Connection::open(&path).unwrap();
        conn.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id = 1), \
             version INTEGER NOT NULL, doc TEXT NOT NULL)",
            [],
        )
        .unwrap();
        if let Some(doc) = doc {
            conn.execute(
                "INSERT INTO settings (id, version, doc) VALUES (1, 2, ?1)",
                [doc],
            )
            .unwrap();
        }
        (dir, path)
    }

    #[test]
    fn backend_info_defaults_without_db() {
        assert!(read_backend_info(Path::new("/nonexistent/downloadanything.db")).is_none());
    }

    #[test]
    fn backend_info_reads_settings_document() {
        let (dir, path) = temp_db(Some(
            r#"{"apiPort":17777,"apiToken":"tok-abc","runOnStartup":false}"#,
        ));
        let info = read_backend_info(&path).unwrap();
        assert_eq!(info.token, "tok-abc");
        assert_eq!(info.port, 17777);
        assert_eq!(info.thumb_token.len(), 64);
        assert_ne!(info.thumb_token, info.token);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn backend_info_defaults_for_missing_keys() {
        let (dir, path) = temp_db(Some(r#"{"maxConcurrentDownloads":4}"#));
        let info = read_backend_info(&path).unwrap();
        assert_eq!(info.token, "");
        assert_eq!(info.port, DEFAULT_API_PORT);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn backend_info_ignores_unreadable_document() {
        let (dir, path) = temp_db(Some("not json"));
        assert!(read_backend_info(&path).is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn run_on_startup_reads_the_document() {
        let (dir, path) = temp_db(Some(r#"{"runOnStartup":true}"#));
        assert_eq!(read_run_on_startup(&path), Some(true));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn run_on_startup_absent_key_is_unknown() {
        let (dir, path) = temp_db(Some(r#"{"apiPort":16801}"#));
        assert_eq!(read_run_on_startup(&path), None);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
