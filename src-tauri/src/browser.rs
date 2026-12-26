//! Bundled browser-extension detection, launch, and extensions-page navigation.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde::Serialize;
use tauri::Manager;

use crate::logging::log;

#[derive(Debug, Clone, Copy)]
struct BrowserSpec {
    id: &'static str,
    name: &'static str,
    extensions_url: &'static str,
    supports_load_extension: bool,
    #[cfg(target_os = "macos")]
    mac_bundle: &'static str,
    #[cfg(target_os = "macos")]
    mac_exe: &'static str,
    #[cfg(target_os = "windows")]
    win_rel: &'static str,
}

const BROWSERS: &[BrowserSpec] = &[
    BrowserSpec {
        id: "chrome",
        name: "Google Chrome",
        extensions_url: "chrome://extensions",
        supports_load_extension: false,
        #[cfg(target_os = "macos")]
        mac_bundle: "Google Chrome.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Google Chrome",
        #[cfg(target_os = "windows")]
        win_rel: r"Google\Chrome\Application\chrome.exe",
    },
    BrowserSpec {
        id: "chrome-beta",
        name: "Google Chrome Beta",
        extensions_url: "chrome://extensions",
        supports_load_extension: false,
        #[cfg(target_os = "macos")]
        mac_bundle: "Google Chrome Beta.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Google Chrome Beta",
        #[cfg(target_os = "windows")]
        win_rel: r"Google\Chrome Beta\Application\chrome.exe",
    },
    BrowserSpec {
        id: "chrome-canary",
        name: "Google Chrome Canary",
        extensions_url: "chrome://extensions",
        supports_load_extension: false,
        #[cfg(target_os = "macos")]
        mac_bundle: "Google Chrome Canary.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Google Chrome Canary",
        #[cfg(target_os = "windows")]
        win_rel: r"Google\Chrome SxS\Application\chrome.exe",
    },
    BrowserSpec {
        id: "chromium",
        name: "Chromium",
        extensions_url: "chrome://extensions",
        supports_load_extension: true,
        #[cfg(target_os = "macos")]
        mac_bundle: "Chromium.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Chromium",
        #[cfg(target_os = "windows")]
        win_rel: r"Chromium\Application\chrome.exe",
    },
    BrowserSpec {
        id: "brave",
        name: "Brave Browser",
        extensions_url: "chrome://extensions",
        supports_load_extension: true,
        #[cfg(target_os = "macos")]
        mac_bundle: "Brave Browser.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Brave Browser",
        #[cfg(target_os = "windows")]
        win_rel: r"BraveSoftware\Brave-Browser\Application\brave.exe",
    },
    BrowserSpec {
        id: "edge",
        name: "Microsoft Edge",
        extensions_url: "edge://extensions",
        supports_load_extension: true,
        #[cfg(target_os = "macos")]
        mac_bundle: "Microsoft Edge.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Microsoft Edge",
        #[cfg(target_os = "windows")]
        win_rel: r"Microsoft\Edge\Application\msedge.exe",
    },
    BrowserSpec {
        id: "vivaldi",
        name: "Vivaldi",
        extensions_url: "vivaldi://extensions",
        supports_load_extension: true,
        #[cfg(target_os = "macos")]
        mac_bundle: "Vivaldi.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Vivaldi",
        #[cfg(target_os = "windows")]
        win_rel: r"Vivaldi\Application\vivaldi.exe",
    },
    BrowserSpec {
        id: "opera",
        name: "Opera",
        extensions_url: "opera://extensions",
        supports_load_extension: true,
        #[cfg(target_os = "macos")]
        mac_bundle: "Opera.app",
        #[cfg(target_os = "macos")]
        mac_exe: "Opera",
        #[cfg(target_os = "windows")]
        win_rel: r"Programs\Opera\opera.exe",
    },
];

fn spec_for(id: &str) -> Option<&'static BrowserSpec> {
    BROWSERS.iter().find(|spec| spec.id == id)
}

#[derive(Serialize)]
pub struct BrowserInfo {
    id: String,
    name: String,
    #[serde(skip_serializing)]
    path: PathBuf,
    running: bool,
}

#[derive(Serialize)]
pub struct ExtensionSetup {
    path: String,
    browsers: Vec<BrowserInfo>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InstallOutcome {
    session_load: bool,
    needs_restart: bool,
}

fn extension_path(app: &tauri::AppHandle) -> Option<PathBuf> {
    let path = if cfg!(debug_assertions) {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../ext")
    } else {
        app.path().resource_dir().ok()?.join("extension")
    };
    path.join("manifest.json").is_file().then_some(path)
}

fn find_browser(id: &str) -> Result<(&'static BrowserSpec, BrowserInfo), String> {
    let browser = detect_browsers()
        .into_iter()
        .find(|info| info.id == id)
        .ok_or_else(|| format!("browser not found: {id}"))?;
    let spec = spec_for(id).ok_or_else(|| format!("browser not supported: {id}"))?;
    Ok((spec, browser))
}

#[tauri::command(async)]
pub fn extension_setup(app: tauri::AppHandle) -> Result<ExtensionSetup, String> {
    let path =
        extension_path(&app).ok_or("bundled extension not found — run `bun run backend:bundle`")?;
    Ok(ExtensionSetup {
        path: path.to_string_lossy().into_owned(),
        browsers: detect_browsers(),
    })
}

#[tauri::command(async)]
pub fn install_extension(app: tauri::AppHandle, id: String) -> Result<InstallOutcome, String> {
    let path =
        extension_path(&app).ok_or("bundled extension not found — run `bun run backend:bundle`")?;
    let (spec, browser) = find_browser(&id)?;
    let session_load = spec.supports_load_extension;
    if session_load && browser.running {
        return Ok(InstallOutcome {
            session_load,
            needs_restart: true,
        });
    }
    reveal_path(&path)?;
    if session_load {
        launch_browser(spec, &browser.path, Some(&path))?;
    } else {
        launch_browser(spec, &browser.path, None)?;
    }
    if let Err(err) = open_extensions_page(spec) {
        log(&format!("downloadanything: {err}"));
    }
    Ok(InstallOutcome {
        session_load,
        needs_restart: false,
    })
}

#[tauri::command(async)]
pub fn restart_browser_with_extension(
    app: tauri::AppHandle,
    id: String,
) -> Result<InstallOutcome, String> {
    let path =
        extension_path(&app).ok_or("bundled extension not found — run `bun run backend:bundle`")?;
    let (spec, browser) = find_browser(&id)?;
    if !spec.supports_load_extension {
        return Err(format!(
            "{} does not allow the extension to be loaded automatically",
            spec.name
        ));
    }
    quit_browser(spec, &browser.path)?;
    if !wait_for_exit(&browser.path, 50) {
        return Err(format!(
            "could not close {} — quit it and try again",
            spec.name
        ));
    }
    launch_browser(spec, &browser.path, Some(&path))?;
    if let Err(err) = open_extensions_page(spec) {
        log(&format!("downloadanything: {err}"));
    }
    Ok(InstallOutcome {
        session_load: true,
        needs_restart: false,
    })
}

#[tauri::command]
pub fn reveal_extension(app: tauri::AppHandle) -> Result<(), String> {
    let path =
        extension_path(&app).ok_or("bundled extension not found — run `bun run backend:bundle`")?;
    reveal_path(&path)
}

fn launch_browser(spec: &BrowserSpec, exe: &Path, load_dir: Option<&Path>) -> Result<(), String> {
    let mut cmd = Command::new(exe);
    cmd.arg(spec.extensions_url);
    if let Some(dir) = load_dir {
        cmd.arg(format!("--load-extension={}", dir.display()));
    }
    cmd.spawn()
        .map(|_| ())
        .map_err(|err| format!("could not open {}: {err}", spec.name))
}

#[cfg(target_os = "macos")]
fn open_extensions_page(spec: &BrowserSpec) -> Result<(), String> {
    let script = format!(
        "tell application \"{}\" to open location \"{}\"",
        spec.name, spec.extensions_url
    );
    let status = Command::new("osascript")
        .args(["-e", &script])
        .status()
        .map_err(|err| format!("could not open the extensions page in {}: {err}", spec.name))?;
    status
        .success()
        .then_some(())
        .ok_or_else(|| format!("could not open the extensions page in {}", spec.name))
}

#[cfg(not(target_os = "macos"))]
fn open_extensions_page(_spec: &BrowserSpec) -> Result<(), String> {
    Ok(())
}

#[cfg(target_os = "macos")]
fn quit_browser(spec: &BrowserSpec, _exe: &Path) -> Result<(), String> {
    let script = format!("tell application \"{}\" to quit", spec.name);
    let status = Command::new("osascript")
        .args(["-e", &script])
        .status()
        .map_err(|err| format!("could not quit {}: {err}", spec.name))?;
    status
        .success()
        .then_some(())
        .ok_or_else(|| format!("could not quit {}", spec.name))
}

#[cfg(target_os = "windows")]
fn quit_browser(spec: &BrowserSpec, exe: &Path) -> Result<(), String> {
    let name = exe
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| format!("bad browser path: {}", exe.display()))?;
    Command::new("taskkill")
        .args(["/IM", name])
        .status()
        .map_err(|err| format!("could not quit {}: {err}", spec.name))?;
    Ok(())
}

#[cfg(not(any(target_os = "macos", target_os = "windows")))]
fn quit_browser(spec: &BrowserSpec, _exe: &Path) -> Result<(), String> {
    Err(format!(
        "quitting {} is not supported on this platform",
        spec.name
    ))
}

fn wait_for_exit(path: &Path, attempts: u32) -> bool {
    for _ in 0..attempts {
        if !is_browser_running(path) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    !is_browser_running(path)
}

fn reveal_path(path: &Path) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg("-R")
            .arg(path)
            .spawn()
            .map_err(|err| format!("could not reveal the extension folder: {err}"))?;
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer")
            .arg(format!("/select,{}", path.display()))
            .spawn()
            .map_err(|err| format!("could not reveal the extension folder: {err}"))?;
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let _ = path;
    Ok(())
}

#[cfg(target_os = "macos")]
fn is_browser_running(path: &Path) -> bool {
    Command::new("pgrep")
        .arg("-f")
        .arg(path)
        .output()
        .is_ok_and(|out| out.status.success())
}

#[cfg(target_os = "windows")]
fn is_browser_running(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return false;
    };
    Command::new("tasklist")
        .args(["/FI", &format!("IMAGENAME eq {name}"), "/NH"])
        .output()
        .is_ok_and(|out| {
            String::from_utf8_lossy(&out.stdout)
                .to_ascii_lowercase()
                .contains(&name.to_ascii_lowercase())
        })
}

#[cfg(not(any(target_os = "macos", target_os = "windows")))]
fn is_browser_running(_path: &Path) -> bool {
    false
}

#[cfg(target_os = "macos")]
fn detect_browsers() -> Vec<BrowserInfo> {
    let mut roots = vec![PathBuf::from("/Applications")];
    if let Some(home) = std::env::var_os("HOME") {
        roots.push(PathBuf::from(home).join("Applications"));
    }
    BROWSERS
        .iter()
        .filter_map(|spec| {
            let path = roots.iter().find_map(|root| {
                let exe = root
                    .join(spec.mac_bundle)
                    .join("Contents/MacOS")
                    .join(spec.mac_exe);
                exe.is_file().then_some(exe)
            })?;
            Some(BrowserInfo {
                id: spec.id.to_owned(),
                name: spec.name.to_owned(),
                running: is_browser_running(&path),
                path,
            })
        })
        .collect()
}

#[cfg(target_os = "windows")]
fn detect_browsers() -> Vec<BrowserInfo> {
    let roots: Vec<PathBuf> = ["PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"]
        .iter()
        .filter_map(std::env::var_os)
        .map(PathBuf::from)
        .collect();
    BROWSERS
        .iter()
        .filter_map(|spec| {
            let path = roots.iter().find_map(|root| {
                let exe = root.join(spec.win_rel);
                exe.is_file().then_some(exe)
            })?;
            Some(BrowserInfo {
                id: spec.id.to_owned(),
                name: spec.name.to_owned(),
                running: is_browser_running(&path),
                path,
            })
        })
        .collect()
}

#[cfg(not(any(target_os = "macos", target_os = "windows")))]
fn detect_browsers() -> Vec<BrowserInfo> {
    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detected_browsers_point_at_real_executables() {
        for browser in detect_browsers() {
            assert!(
                browser.path.is_file(),
                "{} points at {:?}",
                browser.name,
                browser.path
            );
        }
    }

    #[test]
    fn chrome_builds_need_a_manual_load() {
        for id in ["chrome", "chrome-beta", "chrome-canary"] {
            assert!(!spec_for(id).unwrap().supports_load_extension, "{id}");
        }
        for id in ["chromium", "brave", "edge", "vivaldi", "opera"] {
            assert!(spec_for(id).unwrap().supports_load_extension, "{id}");
        }
        assert_eq!(
            spec_for("edge").unwrap().extensions_url,
            "edge://extensions"
        );
        assert_eq!(
            spec_for("brave").unwrap().extensions_url,
            "chrome://extensions"
        );
    }
}
