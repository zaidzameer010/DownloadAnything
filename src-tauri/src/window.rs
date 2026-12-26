//! Main window activation when pushes or OS file opens hand work to the app.

use tauri::Manager;

/// Unhide, restore, and focus the main webview window.
pub fn raise_main_window(app: &tauri::AppHandle) {
    #[cfg(target_os = "macos")]
    {
        let _ = app.show();
        activate_app(app);
    }
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.show();
        let _ = win.unminimize();
        let _ = win.set_focus();
    }
}

#[cfg(target_os = "macos")]
fn activate_app(app: &tauri::AppHandle) {
    let _ = app.run_on_main_thread(move || {
        use objc2::MainThreadMarker;
        use objc2_app_kit::NSApplication;
        use objc2_foundation::NSProcessInfo;
        let Some(mtm) = MainThreadMarker::new() else {
            return;
        };
        let ns_app = NSApplication::sharedApplication(mtm);
        if NSProcessInfo::processInfo()
            .operatingSystemVersion()
            .majorVersion
            >= 14
        {
            ns_app.activate();
        } else {
            #[allow(deprecated)]
            ns_app.activateIgnoringOtherApps(true);
        }
    });
}
