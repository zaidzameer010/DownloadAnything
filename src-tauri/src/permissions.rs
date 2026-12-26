//! macOS Full Disk Access prompt so browser cookie stores can be read.

use std::path::Path;
use std::process::Command;

use crate::logging::log;

fn has_full_disk_access() -> bool {
    std::fs::File::open("/Library/Application Support/com.apple.TCC/TCC.db").is_ok()
        || std::env::var_os("HOME")
            .is_some_and(|home| std::fs::read_dir(Path::new(&home).join("Library/Safari")).is_ok())
}

fn fda_pane_url(major: u32) -> &'static str {
    if major >= 13 {
        "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles"
    } else {
        "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
    }
}

fn open_full_disk_access_settings() {
    let major = Command::new("/usr/bin/sw_vers")
        .arg("-productVersion")
        .output()
        .ok()
        .and_then(|out| String::from_utf8(out.stdout).ok())
        .and_then(|ver| ver.trim().split('.').next()?.parse::<u32>().ok())
        .unwrap_or(13);
    if let Err(err) = Command::new("/usr/bin/open")
        .arg(fda_pane_url(major))
        .status()
    {
        log(&format!(
            "downloadanything: opening Full Disk Access settings failed: {err}"
        ));
    }
}

/// Show an explanatory alert when Full Disk Access has not been granted yet.
pub fn prompt_full_disk_access() {
    if has_full_disk_access() {
        return;
    }
    use objc2::MainThreadMarker;
    use objc2_app_kit::{NSAlert, NSWorkspace};
    use objc2_foundation::NSString;
    let Some(mtm) = MainThreadMarker::new() else {
        log("downloadanything: Full Disk Access prompt skipped off main thread");
        return;
    };
    let alert = NSAlert::new(mtm);
    alert.setMessageText(&NSString::from_str("Full Disk Access Required"));
    alert.setInformativeText(&NSString::from_str(
        "DownloadAnything reads browser cookies for private or age-gated downloads.\n\n\
         Enable DownloadAnything in Privacy & Security -> Full Disk Access, then relaunch.",
    ));
    let icon = NSWorkspace::sharedWorkspace().iconForFile(&NSString::from_str("/"));
    // SAFETY: `icon` is a valid retained NSImage that outlives `setIcon`.
    unsafe { alert.setIcon(Some(&icon)) };
    alert.addButtonWithTitle(&NSString::from_str("Open Settings"));
    alert.runModal();
    open_full_disk_access_settings();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fda_pane_url_switches_at_ventura() {
        assert!(fda_pane_url(12).contains("com.apple.preference.security"));
        assert!(fda_pane_url(13).contains("com.apple.settings.PrivacySecurity.extension"));
        assert!(fda_pane_url(26).contains("com.apple.settings.PrivacySecurity.extension"));
    }
}
