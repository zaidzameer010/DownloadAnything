//! Spawning, reusing, and stopping the detached Python backend.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;
use tauri::Manager;

use crate::{config, logging::log};

const PROBE_TIMEOUT: Duration = Duration::from_millis(500);
const STOP_TIMEOUT: Duration = Duration::from_secs(15);
const MAX_HEALTH_BYTES: usize = 16 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct RunningBackend {
    pid: u32,
    port: u16,
}

fn venv_python(venv: &str) -> PathBuf {
    Path::new(venv).join(if cfg!(windows) {
        "Scripts/python.exe"
    } else {
        "bin/python"
    })
}

fn backend_paths(app: &tauri::AppHandle) -> Option<(PathBuf, PathBuf)> {
    let (python, cwd) = if cfg!(debug_assertions) {
        let src_py = Path::new(env!("CARGO_MANIFEST_DIR")).join("../src-py");
        (src_py.join(venv_python(".venv")), src_py)
    } else {
        let res = app.path().resource_dir().ok()?;
        let cwd = if cfg!(windows) {
            res.join("venv/Scripts")
        } else {
            res.join("backend")
        };
        (res.join(venv_python("venv")), cwd)
    };
    python.is_file().then_some((python, cwd))
}

fn aria2_sidecar() -> Option<PathBuf> {
    let name = if cfg!(windows) {
        "aria2-next.exe"
    } else {
        "aria2-next"
    };
    let path = std::env::current_exe().ok()?.parent()?.join(name);
    path.is_file().then_some(path)
}

fn port_open(port: u16) -> bool {
    TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], port)), PROBE_TIMEOUT).is_ok()
}

fn http_health(port: u16) -> Option<Value> {
    let mut stream =
        TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], port)), PROBE_TIMEOUT)
            .ok()?;
    stream.set_read_timeout(Some(PROBE_TIMEOUT)).ok()?;
    stream.set_write_timeout(Some(PROBE_TIMEOUT)).ok()?;
    write!(
        stream,
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    )
    .ok()?;
    let mut raw = Vec::new();
    let mut buf = [0u8; 1024];
    loop {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&buf[..n]);
                if raw.len() > MAX_HEALTH_BYTES {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    let text = String::from_utf8_lossy(&raw);
    let body = text.split("\r\n\r\n").nth(1)?;
    let value: Value = serde_json::from_str(body).ok()?;
    (value.get("app").and_then(Value::as_str) == Some("downloadanything")).then_some(value)
}

fn running_backend() -> Option<RunningBackend> {
    let raw = std::fs::read_to_string(config::pid_path()).ok()?;
    let value: Value = serde_json::from_str(&raw).ok()?;
    let pid = u32::try_from(value.get("pid")?.as_u64()?).ok()?;
    let port = u16::try_from(value.get("port")?.as_u64()?).ok()?;
    let instance = value.get("instance")?.as_str()?;
    let health = http_health(port)?;
    (health.get("instance").and_then(Value::as_str) == Some(instance))
        .then_some(RunningBackend { pid, port })
}

pub fn spawn_backend(app: &tauri::AppHandle) -> Option<Child> {
    let Some((python, cwd)) = backend_paths(app) else {
        log("downloadanything: backend not found — run `bun run backend:bundle` before building");
        return None;
    };
    let mut cmd = Command::new(&python);
    cmd.args(["-m", "downloadanything"])
        .current_dir(&cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    if !cfg!(debug_assertions)
        && let Ok(res) = app.path().resource_dir()
    {
        cmd.env("PYTHONHOME", res.join("python"))
            .env("PYTHONPATH", res.join("backend"))
            .env("VIRTUAL_ENV", res.join("venv"))
            .env("PYTHONDONTWRITEBYTECODE", "1");
    }
    if let Some(aria2) = aria2_sidecar() {
        cmd.env("ARIA2_NEXT_PATH", aria2);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }
    match cmd.spawn() {
        Ok(child) => {
            log(&format!(
                "downloadanything: python backend spawned (pid {})",
                child.id()
            ));
            Some(child)
        }
        Err(err) => {
            log(&format!(
                "downloadanything: python backend spawn failed: {err}"
            ));
            None
        }
    }
}

pub fn ensure_backend(app: &tauri::AppHandle) -> Option<Child> {
    let desired = config::backend_info().port;
    if let Some(run) = running_backend() {
        if run.port == desired {
            log(&format!(
                "downloadanything: reusing running backend on port {desired}"
            ));
            return None;
        }
        log(&format!(
            "downloadanything: backend port changed {} -> {desired} — restarting",
            run.port
        ));
        stop_running_backend();
    } else if port_open(desired) {
        log(&format!(
            "downloadanything: port {desired} is already in use — not spawning a second backend"
        ));
        return None;
    }
    spawn_backend(app)
}

pub fn wait_for_health(timeout: Duration) -> bool {
    let port = config::backend_info().port;
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if http_health(port).is_some() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    false
}

pub fn stop_running_backend() -> bool {
    let Some(run) = running_backend() else {
        let _ = std::fs::remove_file(config::pid_path());
        return false;
    };
    log(&format!(
        "downloadanything: stopping backend (pid {})",
        run.pid
    ));
    terminate_pid(run.pid);
    let deadline = Instant::now() + STOP_TIMEOUT;
    while Instant::now() < deadline {
        if http_health(run.port).is_none() {
            let _ = std::fs::remove_file(config::pid_path());
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    log("downloadanything: backend did not stop in time — killing");
    kill_pid(run.pid);
    let _ = std::fs::remove_file(config::pid_path());
    true
}

#[cfg(unix)]
fn signal_pid(pid: u32, signal: &str) -> bool {
    Command::new("kill")
        .args([signal, &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

#[cfg(unix)]
fn terminate_pid(pid: u32) -> bool {
    signal_pid(pid, "-TERM")
}

#[cfg(windows)]
fn terminate_pid(pid: u32) -> bool {
    Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

#[cfg(unix)]
fn kill_pid(pid: u32) -> bool {
    signal_pid(pid, "-KILL")
}

#[cfg(windows)]
fn kill_pid(pid: u32) -> bool {
    Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

fn wait_for_exit(child: &mut Child, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        match child.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => std::thread::sleep(Duration::from_millis(50)),
            Err(_) => return false,
        }
    }
    false
}

pub fn stop_backend(child: &mut Child) {
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }
    if terminate_pid(child.id()) && wait_for_exit(child, STOP_TIMEOUT) {
        return;
    }
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn health_probe_reads_the_backend_identity() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = stream.read(&mut buf);
            let body = r#"{"app":"downloadanything","pid":7,"instance":"abc","port":16801}"#;
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
        });
        let health = http_health(port).expect("health payload");
        assert_eq!(
            health.get("app").and_then(Value::as_str),
            Some("downloadanything")
        );
        assert_eq!(health.get("instance").and_then(Value::as_str), Some("abc"));
        server.join().unwrap();
    }

    #[test]
    fn health_probe_rejects_a_foreign_page() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = stream.read(&mut buf);
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: close\r\n\r\nnot ours!"
            );
        });
        assert!(http_health(port).is_none());
        server.join().unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn backend_shutdown_allows_signal_cleanup() {
        let mut child = Command::new("sh")
            .args([
                "-c",
                "trap 'exit 0' TERM; printf ready; while :; do sleep 0.1; done",
            ])
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut ready = [0; 5];
        child.stdout.take().unwrap().read_exact(&mut ready).unwrap();
        stop_backend(&mut child);
        assert_eq!(child.wait().unwrap().code(), Some(0));
    }
}
