//! Silent startup update checks and the manual menu-triggered check.

use std::sync::{Mutex, PoisonError};

use tauri::Emitter;
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_updater::UpdaterExt;

use crate::{backend, logging::log};

static UPDATE_CHECK: tauri::async_runtime::Mutex<()> = tauri::async_runtime::Mutex::const_new(());
static INSTALLED_UPDATE: Mutex<Option<String>> = Mutex::new(None);

/// Check releases, download and install a newer build, and notify the webview.
pub async fn check_update(app: &tauri::AppHandle) -> Result<Option<String>, String> {
    let _guard = UPDATE_CHECK
        .try_lock()
        .map_err(|_| "an update check is already running".to_string())?;
    let Some(update) = app
        .updater()
        .map_err(|err| err.to_string())?
        .check()
        .await
        .map_err(|err| err.to_string())?
    else {
        return Ok(None);
    };
    let version = update.version.clone();
    {
        let installed = INSTALLED_UPDATE
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if installed.as_deref() == Some(version.as_str()) {
            return Ok(Some(version));
        }
    }
    update
        .download_and_install(|_, _| {}, || {})
        .await
        .map_err(|err| err.to_string())?;
    *INSTALLED_UPDATE
        .lock()
        .unwrap_or_else(PoisonError::into_inner) = Some(version.clone());
    log(&format!("downloadanything: update {version} installed"));
    let _ = app.emit(
        "downloadanything-update-ready",
        serde_json::json!({ "version": version }),
    );
    Ok(Some(version))
}

/// Run an interactive update check from the application menu.
pub async fn check_update_manual(app: tauri::AppHandle) {
    match check_update(&app).await {
        Ok(None) => {
            app.dialog()
                .message("DownloadAnything is up to date.")
                .title("Check for Updates")
                .kind(MessageDialogKind::Info)
                .buttons(MessageDialogButtons::Ok)
                .show(|_| {});
        }
        Ok(Some(version)) => {
            let handle = app.clone();
            app.dialog()
                .message(format!(
                    "DownloadAnything {version} has been installed. Restart to finish updating."
                ))
                .title("Update Installed")
                .kind(MessageDialogKind::Info)
                .buttons(MessageDialogButtons::OkCancelCustom(
                    "Restart Now".into(),
                    "Later".into(),
                ))
                .show(move |restart| {
                    if restart {
                        std::thread::spawn(move || {
                            backend::stop_running_backend();
                            handle.restart();
                        });
                    }
                });
        }
        Err(err) => {
            log(&format!(
                "downloadanything: manual update check failed: {err}"
            ));
            app.dialog()
                .message(format!("Could not check for updates: {err}"))
                .title("Update Check Failed")
                .kind(MessageDialogKind::Error)
                .buttons(MessageDialogButtons::Ok)
                .show(|_| {});
        }
    }
}
