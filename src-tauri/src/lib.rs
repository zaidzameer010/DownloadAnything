//! Tauri desktop shell — owns the detached Python engine lifecycle and native UI hooks.

mod autostart;
mod backend;
mod browser;
mod commands;
pub mod config;
mod logging;
#[cfg(target_os = "macos")]
mod permissions;
mod updater;
mod window;

use std::process::Child;
use std::sync::{Mutex, PoisonError};
use std::time::Duration;

#[cfg(target_os = "macos")]
use tauri::menu::AboutMetadata;
use tauri::menu::{MenuBuilder, MenuItemBuilder, SubmenuBuilder};
use tauri::{Emitter, Manager, State};

use crate::logging::log;

pub struct ShellState {
    pub backend: Mutex<Option<Child>>,
    pub pending_torrents: Mutex<Vec<String>>,
    pub background: bool,
}

#[cfg(target_os = "macos")]
fn queue_torrent_paths(app: &tauri::AppHandle, paths: Vec<String>) {
    if paths.is_empty() {
        return;
    }
    let state: State<'_, ShellState> = app.state();
    state
        .pending_torrents
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .extend(paths);
    let _ = app.emit("downloadanything-torrent-files", ());
    window::raise_main_window(app);
}

fn build_menu<R: tauri::Runtime>(app: &tauri::App<R>) -> tauri::Result<tauri::menu::Menu<R>> {
    let check_updates =
        MenuItemBuilder::with_id("check-updates", "Check for Updates…").build(app)?;
    #[cfg(target_os = "macos")]
    let menu = {
        let info = app.package_info();
        let about = AboutMetadata {
            name: Some(info.name.clone()),
            version: Some(info.version.to_string()),
            ..Default::default()
        };
        MenuBuilder::new(app)
            .item(
                &SubmenuBuilder::new(app, info.name.clone())
                    .about(Some(about))
                    .separator()
                    .item(&check_updates)
                    .separator()
                    .services()
                    .separator()
                    .hide()
                    .hide_others()
                    .show_all()
                    .separator()
                    .quit()
                    .build()?,
            )
            .item(
                &SubmenuBuilder::new(app, "Edit")
                    .undo()
                    .redo()
                    .separator()
                    .cut()
                    .copy()
                    .paste()
                    .select_all()
                    .build()?,
            )
            .item(&SubmenuBuilder::new(app, "View").fullscreen().build()?)
            .item(
                &SubmenuBuilder::new(app, "Window")
                    .minimize()
                    .maximize()
                    .separator()
                    .close_window()
                    .build()?,
            )
            .build()?
    };
    #[cfg(not(target_os = "macos"))]
    let menu = MenuBuilder::new(app)
        .item(
            &SubmenuBuilder::new(app, "File")
                .quit_with_text("Exit")
                .build()?,
        )
        .item(
            &SubmenuBuilder::new(app, "Help")
                .item(&check_updates)
                .build()?,
        )
        .build()?;
    Ok(menu)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    if let Err(err) = fix_path_env::fix() {
        log(&format!("downloadanything: PATH fix failed: {err}"));
    }
    let background = std::env::args().any(|arg| arg == "--background");
    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec!["--background"]),
        ))
        .manage(ShellState {
            backend: Mutex::new(None),
            pending_torrents: Mutex::new(
                std::env::args()
                    .skip(1)
                    .filter(|arg| commands::is_torrent_path(arg))
                    .collect(),
            ),
            background,
        })
        .setup(move |app| {
            let child = backend::ensure_backend(app.handle());
            let state: State<'_, ShellState> = app.state();
            *state.backend.lock().unwrap_or_else(PoisonError::into_inner) = child;
            autostart::sync(app.handle());
            if background {
                if !backend::wait_for_health(Duration::from_secs(10)) {
                    log("downloadanything: background engine did not become healthy");
                }
                app.handle().exit(0);
                return Ok(());
            }
            let _ = app.set_menu(build_menu(app)?)?;
            app.on_menu_event(|app, event| {
                if event.id() == "check-updates" {
                    tauri::async_runtime::spawn(updater::check_update_manual(app.clone()));
                }
            });
            #[cfg(target_os = "macos")]
            permissions::prompt_full_disk_access();
            if !cfg!(debug_assertions) {
                let handle = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    if let Err(err) = updater::check_update(&handle).await {
                        log(&format!("downloadanything: update check failed: {err}"));
                    }
                });
            }
            window::raise_main_window(app.handle());
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            commands::backend_info,
            commands::restart_app,
            commands::set_autostart,
            commands::focus_window,
            commands::take_pending_torrents,
            commands::read_torrent_file,
            commands::set_speed_indicator,
            browser::extension_setup,
            browser::install_extension,
            browser::restart_browser_with_extension,
            browser::reveal_extension
        ])
        .on_window_event(|window, event| {
            #[cfg(target_os = "macos")]
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        });
    let app = match builder.build(tauri::generate_context!()) {
        Ok(app) => app,
        Err(err) => {
            log(&format!(
                "downloadanything: failed to build tauri app: {err}"
            ));
            return;
        }
    };
    app.run(|app, event| {
        #[cfg(target_os = "macos")]
        if let tauri::RunEvent::Opened { urls } = &event {
            let paths = urls
                .iter()
                .filter(|url| url.scheme() == "file")
                .filter_map(|url| url.to_file_path().ok())
                .map(|path| path.to_string_lossy().into_owned())
                .filter(|path| commands::is_torrent_path(path))
                .collect();
            queue_torrent_paths(app, paths);
        }
        #[cfg(target_os = "macos")]
        if let tauri::RunEvent::Reopen { .. } = event {
            window::raise_main_window(app);
        }
        if let tauri::RunEvent::Exit = event {
            let state: State<'_, ShellState> = app.state();
            // Release builds detach the engine so background downloads survive window close.
            if !state.background && cfg!(debug_assertions) {
                let mut guard = state.backend.lock().unwrap_or_else(PoisonError::into_inner);
                if let Some(child) = guard.as_mut() {
                    backend::stop_backend(child);
                }
                drop(guard);
                backend::stop_running_backend();
            }
        }
    });
}
