//! Shell logging mirrored to stderr and `downloadanything.log`.

use std::fs::{OpenOptions, create_dir_all};
use std::io::Write;

use crate::config;

/// Emit a diagnostic line to stderr and append it to the shared log file.
pub(crate) fn log(message: &str) {
    eprintln!("{message}");
    let path = config::log_path();
    if let Some(dir) = path.parent() {
        let _ = create_dir_all(dir);
    }
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(file, "{message}");
    }
}
