//! Append-only audit trail: `<app data>/operator-audit.jsonl`.
//!
//! One line per attempt, written *before* the returned value leaves the crate,
//! and the file is opened before any action is taken so a run that cannot be
//! audited does not happen. File contents and typed text never reach a line:
//! callers pass an already-redacted target, and for `op_key_type` the target is
//! `input:<n> chars`.

use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use serde_json::{json, Value};

pub const AUDIT_FILE: &str = "operator-audit.jsonl";

/// One writer at a time inside this process.
///
/// The app is single-instance, but tool calls can overlap on Tauri's pool, and
/// two `write_all`s on the same append handle can interleave a JSON line with
/// another. The OS append is atomic per write on the platforms we ship, and a
/// line is far below any pipe buffer, but "usually atomic" is not a property an
/// audit log should lean on. The lock costs nothing at these rates.
static AUDIT_LOCK: Mutex<()> = Mutex::new(());

/// Open (creating if needed) the audit log for appending.
pub fn open(dir: &Path) -> io::Result<File> {
    std::fs::create_dir_all(dir)?;
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(audit_path(dir))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        // Best effort: the log names paths the user touched.
        let _ = file.set_permissions(std::fs::Permissions::from_mode(0o600));
    }
    Ok(file)
}

pub fn audit_path(dir: &Path) -> PathBuf {
    dir.join(AUDIT_FILE)
}

/// Append exactly one JSON line.
pub fn write_line(
    file: &mut File,
    command: &str,
    target: &str,
    decision: &str,
    reason: &str,
    result: &str,
) -> io::Result<()> {
    let line = json!({
        "ts": timestamp_utc_now(),
        "command": command,
        "target": target,
        "decision": decision,
        "reason": reason,
        "result": result,
    });
    let mut text = serde_json::to_string(&line).unwrap_or_else(|_| "{\"error\":\"encode\"}".into());
    text.push('\n');
    let _guard = AUDIT_LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    file.write_all(text.as_bytes())?;
    file.flush()
}

/// Read every line back, for tests and for a future "show me the log" view.
pub fn read_lines(dir: &Path) -> io::Result<Vec<Value>> {
    let text = match std::fs::read_to_string(audit_path(dir)) {
        Ok(t) => t,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(e),
    };
    Ok(text
        .lines()
        .filter(|l| !l.trim().is_empty())
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .collect())
}

pub fn timestamp_utc_now() -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    rfc3339_utc(now.as_secs(), now.subsec_millis())
}

/// RFC 3339 UTC without a date crate. `secs` is seconds since the epoch.
pub fn rfc3339_utc(secs: u64, millis: u32) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    let (y, m, d) = civil_from_days(days);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}.{millis:03}Z",
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60
    )
}

/// Howard Hinnant's civil_from_days: days since 1970-01-01 to (y, m, d).
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps_are_real_utc() {
        assert_eq!(rfc3339_utc(0, 0), "1970-01-01T00:00:00.000Z");
        assert_eq!(rfc3339_utc(1_700_000_000, 7), "2023-11-14T22:13:20.007Z");
        assert_eq!(rfc3339_utc(1_709_164_800, 0), "2024-02-29T00:00:00.000Z");
        let now = timestamp_utc_now();
        assert_eq!(now.len(), 24);
        assert!(now.ends_with('Z'));
    }

    #[test]
    fn a_line_has_the_documented_shape() {
        let dir = std::env::temp_dir().join(format!("jop-audit-shape-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let mut f = open(&dir).unwrap();
        write_line(&mut f, "op_fs_read", "/root/a.txt", "deny", "outside root", "no action taken")
            .unwrap();
        let lines = read_lines(&dir).unwrap();
        assert_eq!(lines.len(), 1);
        let v = &lines[0];
        for key in ["ts", "command", "target", "decision", "reason", "result"] {
            assert!(v.get(key).is_some(), "missing {key}");
        }
        assert_eq!(v["decision"], "deny");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
