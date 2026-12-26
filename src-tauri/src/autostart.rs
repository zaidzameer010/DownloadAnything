//! Login-item registration driven by the persisted `runOnStartup` setting.

use tauri::AppHandle;
use tauri_plugin_autostart::ManagerExt;

use crate::{config, logging::log};

/// Apply the persisted login-item preference; absent keys leave OS state untouched.
pub fn sync(app: &AppHandle) {
    let Some(enabled) = config::run_on_startup() else {
        return;
    };
    let manager = app.autolaunch();
    if enabled {
        if let Err(err) = manager.enable() {
            log(&format!("downloadanything: autostart sync failed: {err}"));
        }
        return;
    }
    match manager.is_enabled() {
        Ok(false) => {}
        Ok(true) => {
            if let Err(err) = manager.disable() {
                log(&format!("downloadanything: autostart sync failed: {err}"));
            }
        }
        Err(err) => log(&format!(
            "downloadanything: autostart state unavailable: {err}"
        )),
    }
}

/// Toggle the OS login item and return the resulting effective state.
pub fn set(app: &AppHandle, enabled: bool) -> Result<bool, String> {
    let manager = app.autolaunch();
    let result = if enabled {
        manager.enable()
    } else {
        manager.disable()
    };
    result.map_err(|err| err.to_string())?;
    manager.is_enabled().map_err(|err| err.to_string())
}
