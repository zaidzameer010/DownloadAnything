//! IPC commands exposed to the webview.

use std::path::Path;
use std::sync::PoisonError;

use serde::Serialize;
use tauri::{Manager, State};

use crate::{ShellState, autostart, backend, config, window};

/// Largest `.torrent` file the shell will read from disk.
const MAX_TORRENT_FILE_BYTES: u64 = 8 * 1024 * 1024;

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct BackendCredentials {
    token: String,
    port: u16,
    thumb_token: String,
}

#[must_use]
pub(crate) fn is_torrent_path(path: &str) -> bool {
    path.to_ascii_lowercase().ends_with(".torrent")
}

#[tauri::command(async)]
pub(crate) fn backend_info() -> BackendCredentials {
    let info = config::backend_info();
    BackendCredentials {
        token: info.token,
        port: info.port,
        thumb_token: info.thumb_token,
    }
}

#[tauri::command(async)]
pub(crate) fn restart_app(app: tauri::AppHandle) {
    backend::stop_running_backend();
    app.restart();
}

#[tauri::command]
pub(crate) fn set_autostart(app: tauri::AppHandle, enabled: bool) -> Result<bool, String> {
    autostart::set(&app, enabled)
}

#[tauri::command]
pub(crate) fn focus_window(app: tauri::AppHandle) {
    window::raise_main_window(&app);
}

#[tauri::command]
pub(crate) fn take_pending_torrents(state: State<'_, ShellState>) -> Vec<String> {
    let mut pending = state
        .pending_torrents
        .lock()
        .unwrap_or_else(PoisonError::into_inner);
    std::mem::take(&mut *pending)
}

#[tauri::command(async)]
pub(crate) fn read_torrent_file(path: String) -> Result<Vec<u8>, String> {
    if !is_torrent_path(&path) {
        return Err("not a .torrent file".into());
    }
    let meta = std::fs::metadata(Path::new(&path))
        .map_err(|err| format!("could not read {path}: {err}"))?;
    if meta.len() > MAX_TORRENT_FILE_BYTES {
        return Err("torrent file too large".into());
    }
    std::fs::read(&path).map_err(|err| format!("could not read {path}: {err}"))
}

#[tauri::command]
pub(crate) fn set_speed_indicator(
    app: tauri::AppHandle,
    badge: Option<String>,
    icon: Option<Vec<u8>>,
    width: u32,
    height: u32,
) {
    let _ = (&badge, &icon, width, height);
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        #[cfg(target_os = "macos")]
        if let Some(win) = handle.get_webview_window("main") {
            let _ = win.set_badge_label(badge);
        }
        #[cfg(target_os = "windows")]
        if let Some(win) = handle.get_webview_window("main") {
            let image = icon
                .filter(|rgba| !rgba.is_empty())
                .map(|rgba| tauri::image::Image::new_owned(rgba, width, height));
            let _ = win.set_overlay_icon(image);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uppercase_torrent_paths_can_be_read() {
        let path = std::env::temp_dir().join(format!("{}.TORRENT", uuid::Uuid::new_v4()));
        std::fs::write(&path, b"torrent fixture").unwrap();
        let result = read_torrent_file(path.to_string_lossy().into_owned());
        std::fs::remove_file(&path).unwrap();
        assert_eq!(result.unwrap(), b"torrent fixture");
    }

    #[test]
    fn torrent_paths_are_recognized_case_insensitively() {
        assert!(is_torrent_path("/tmp/a.torrent"));
        assert!(is_torrent_path("/tmp/a.TORRENT"));
        assert!(!is_torrent_path("/tmp/a.torrent.part"));
        assert!(!is_torrent_path("/tmp/a.mp4"));
    }
}
