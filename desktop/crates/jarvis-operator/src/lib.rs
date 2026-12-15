//! jarvis-operator: everything Jarvis may do to the user's PC, and nothing else.
//!
//! No Tauri types in here on purpose, so the policy, path, approval and audit
//! rules are testable with plain `cargo test --offline`. `src-tauri/src/operator.rs`
//! is a thin `#[tauri::command]` shell over this crate.
//!
//! The rules that hold for every command:
//!
//! * The policy file is read on every call. Missing, unparseable or
//!   `consent: false` all return `operator_not_consented` and do nothing.
//! * The audit log is opened *before* anything is attempted, so an action that
//!   cannot be audited does not happen.
//! * One audit line per attempt: timestamp, command, redacted target, decision,
//!   reason, result. Never file contents, never typed text.
//! * Inputs are validated before any side effect, and no `unwrap` touches input.
//! * `op_pointer_click` and `op_key_type` need a per-call approval token that
//!   matches the command *and* the target and expires after 120 s.

pub mod approval;
pub mod audit;
pub mod files;
pub mod paths;
pub mod platform;
pub mod policy;
pub mod process;

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize};

use files::{FileSource, RealFs};
use policy::Policy;

// Error codes. Every command returns `Err(OpError)`; the Tauri layer formats it
// as `"<code>: <reason>"`, matching the app's existing `Result<T, String>` style.
pub const APP_NOT_CONSENTED: &str = "operator_not_consented";
pub const DENIED_PATH: &str = "operator_denied_path";
pub const DENIED_COMMAND: &str = "operator_denied_command";
pub const DENIED_WINDOW: &str = "operator_denied_window";
pub const DENIED_POINTER: &str = "operator_denied_pointer";
pub const DENIED_INPUT: &str = "operator_denied_input";
pub const BAD_REQUEST: &str = "operator_bad_request";
pub const TOO_LARGE: &str = "operator_too_large";
pub const NOT_UTF8: &str = "operator_not_utf8";
pub const NOT_REGULAR: &str = "operator_not_regular";
pub const NOT_SUPPORTED: &str = "operator_not_supported";
pub const IO: &str = "operator_io";
pub const SPAWN_FAILED: &str = "operator_spawn_failed";
pub const APPROVAL_REQUIRED: &str = "operator_approval_required";
pub const APPROVAL_INVALID: &str = "operator_approval_invalid";
pub const AUDIT_UNAVAILABLE: &str = "operator_audit_unavailable";

/// Largest file `op_fs_read` will return.
pub const READ_CAP: u64 = 1024 * 1024;

/// Largest directory listing `op_fs_list` will return.
pub const MAX_LIST_ENTRIES: usize = 2000;

/// A typed error with a stable code for the UI to switch on.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OpError {
    pub code: String,
    pub reason: String,
}

impl OpError {
    pub fn new(code: &'static str, reason: impl Into<String>) -> Self {
        Self {
            code: code.to_string(),
            reason: reason.into(),
        }
    }

    pub fn not_consented(reason: impl Into<String>) -> Self {
        Self::new(APP_NOT_CONSENTED, reason)
    }
    pub fn denied_path(reason: impl Into<String>) -> Self {
        Self::new(DENIED_PATH, reason)
    }
    pub fn denied_command(reason: impl Into<String>) -> Self {
        Self::new(DENIED_COMMAND, reason)
    }
    pub fn denied_window(reason: impl Into<String>) -> Self {
        Self::new(DENIED_WINDOW, reason)
    }
    pub fn denied_pointer(reason: impl Into<String>) -> Self {
        Self::new(DENIED_POINTER, reason)
    }
    pub fn denied_input(reason: impl Into<String>) -> Self {
        Self::new(DENIED_INPUT, reason)
    }
    pub fn bad_request(reason: impl Into<String>) -> Self {
        Self::new(BAD_REQUEST, reason)
    }
    pub fn too_large(reason: impl Into<String>) -> Self {
        Self::new(TOO_LARGE, reason)
    }
    pub fn not_utf8(reason: impl Into<String>) -> Self {
        Self::new(NOT_UTF8, reason)
    }
    pub fn not_regular(reason: impl Into<String>) -> Self {
        Self::new(NOT_REGULAR, reason)
    }
    pub fn not_supported(reason: impl Into<String>) -> Self {
        Self::new(NOT_SUPPORTED, reason)
    }
    pub fn io(reason: impl Into<String>) -> Self {
        Self::new(IO, reason)
    }
    pub fn spawn_failed(reason: impl Into<String>) -> Self {
        Self::new(SPAWN_FAILED, reason)
    }
    pub fn approval_required(reason: impl Into<String>) -> Self {
        Self::new(APPROVAL_REQUIRED, reason)
    }
    pub fn approval_invalid(reason: impl Into<String>) -> Self {
        Self::new(APPROVAL_INVALID, reason)
    }
    pub fn audit_unavailable(reason: impl Into<String>) -> Self {
        Self::new(AUDIT_UNAVAILABLE, reason)
    }
}

impl fmt::Display for OpError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.reason)
    }
}

impl std::error::Error for OpError {}

/// Wall clock, injectable so approval expiry is testable.
pub trait Clock: Send + Sync + 'static {
    fn now_unix_secs(&self) -> u64;
}

pub struct SystemClock;

impl Clock for SystemClock {
    fn now_unix_secs(&self) -> u64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FsEntry {
    pub name: String,
    /// "file", "dir", "symlink" or "other".
    pub kind: String,
    pub size: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FsListing {
    pub path: String,
    pub entries: Vec<FsEntry>,
    pub truncated: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FsRead {
    pub path: String,
    pub content: String,
    pub bytes: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProcessRow {
    pub pid: u32,
    pub name: String,
    pub cpu_percent: f32,
    pub mem_bytes: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LaunchOut {
    pub pid: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WindowInfo {
    pub id: u64,
    pub title: String,
    pub pid: u32,
    pub visible: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WindowOut {
    pub id: u64,
    pub title: String,
    pub action: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ApprovalOut {
    pub approval_id: String,
    pub command: String,
    /// Redacted: typed text becomes `input:<n> chars`.
    pub target: String,
    pub expires_in_secs: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct KeyTyped {
    pub chars: usize,
}

/// The operator. One instance per app process, because approval tokens live in
/// memory and must survive between the `op_approve` call and the action.
pub struct Operator {
    app_data: PathBuf,
    fs: Box<dyn FileSource>,
    clock: Arc<dyn Clock>,
    approvals: Mutex<approval::Approvals>,
}

impl Operator {
    pub fn new(app_data: impl Into<PathBuf>) -> Operator {
        Operator {
            app_data: app_data.into(),
            fs: Box::new(RealFs),
            clock: Arc::new(SystemClock),
            approvals: Mutex::new(approval::Approvals::default()),
        }
    }

    /// Test seam: substitute the byte reader and the clock.
    pub fn with_parts(
        app_data: impl Into<PathBuf>,
        fs: Box<dyn FileSource>,
        clock: Arc<dyn Clock>,
    ) -> Operator {
        Operator {
            app_data: app_data.into(),
            fs,
            clock,
            approvals: Mutex::new(approval::Approvals::default()),
        }
    }

    pub fn app_data_dir(&self) -> &Path {
        &self.app_data
    }

    pub fn policy_path(&self) -> PathBuf {
        self.app_data.join(policy::POLICY_FILE)
    }

    pub fn audit_path(&self) -> PathBuf {
        audit::audit_path(&self.app_data)
    }

    fn now(&self) -> u64 {
        self.clock.now_unix_secs()
    }

    fn approvals(&self) -> std::sync::MutexGuard<'_, approval::Approvals> {
        // A poisoned lock means a previous panic while holding it; the map is
        // still a plain HashMap, so recover rather than panic on the user's turn.
        self.approvals
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// The one path every command goes through: audit first, policy second,
    /// action third, one audit line out.
    fn attempt<T>(
        &self,
        command: &str,
        target: &str,
        f: impl FnOnce(&Policy, &[PathBuf]) -> Result<(T, String), OpError>,
    ) -> Result<T, OpError> {
        let mut file = audit::open(&self.app_data).map_err(|e| {
            OpError::audit_unavailable(format!(
                "cannot open audit log {}: {e}",
                self.audit_path().display()
            ))
        })?;

        let policy = match Policy::load(&self.app_data) {
            Ok(p) => p,
            Err(e) => {
                let _ = audit::write_line(
                    &mut file,
                    command,
                    target,
                    "deny",
                    &e.reason,
                    "no action taken",
                );
                return Err(e);
            }
        };
        let roots = paths::canonical_roots(&policy.roots);

        match f(&policy, &roots) {
            Ok((value, result)) => {
                if let Err(e) =
                    audit::write_line(&mut file, command, target, "allow", "", &result)
                {
                    // The action already happened; say so plainly instead of
                    // pretending it did not.
                    return Err(OpError::audit_unavailable(format!(
                        "action completed but the audit line could not be written: {e}"
                    )));
                }
                Ok(value)
            }
            Err(e) => {
                let _ = audit::write_line(
                    &mut file,
                    command,
                    target,
                    "deny",
                    &e.reason,
                    "no action taken",
                );
                Err(e)
            }
        }
    }

    // ---- filesystem -------------------------------------------------------

    pub fn fs_list(&self, path: &str) -> Result<FsListing, OpError> {
        self.attempt("op_fs_list", path, |_policy, roots| {
            let dir = paths::resolve(roots, path)?;
            let meta = std::fs::metadata(&dir)
                .map_err(|e| OpError::io(format!("cannot stat {}: {e}", dir.display())))?;
            if !meta.is_dir() {
                return Err(OpError::not_regular(format!(
                    "not a directory: {}",
                    dir.display()
                )));
            }
            let read_dir = std::fs::read_dir(&dir)
                .map_err(|e| OpError::io(format!("cannot list {}: {e}", dir.display())))?;
            let mut entries = Vec::new();
            let mut truncated = false;
            for item in read_dir {
                let item = match item {
                    Ok(i) => i,
                    Err(_) => continue, // unreadable entry: skip, do not invent
                };
                if entries.len() >= MAX_LIST_ENTRIES {
                    truncated = true;
                    break;
                }
                let name = item.file_name().to_string_lossy().to_string();
                let (kind, size) = match item.file_type() {
                    Ok(t) if t.is_dir() => ("dir".to_string(), 0),
                    Ok(t) if t.is_symlink() => {
                        let size = item.metadata().map(|m| m.len()).unwrap_or(0);
                        ("symlink".to_string(), size)
                    }
                    Ok(t) if t.is_file() => {
                        let size = item.metadata().map(|m| m.len()).unwrap_or(0);
                        ("file".to_string(), size)
                    }
                    _ => ("other".to_string(), 0),
                };
                entries.push(FsEntry { name, kind, size });
            }
            entries.sort_by(|a, b| a.name.cmp(&b.name));
            let count = entries.len();
            Ok((
                FsListing {
                    path: paths::display(&dir),
                    entries,
                    truncated,
                },
                format!("{count} entries"),
            ))
        })
    }

    pub fn fs_read(&self, path: &str) -> Result<FsRead, OpError> {
        self.attempt("op_fs_read", path, |_policy, roots| {
            // Resolve and validate everything first. Nothing below this line
            // opens a path that failed a check.
            let file = paths::resolve(roots, path)?;
            // `resolve` returns the canonical target, so a symlink here means the
            // path changed between resolving and reading. Refuse rather than
            // follow it somewhere we never checked.
            let leaf = std::fs::symlink_metadata(&file)
                .map_err(|e| OpError::io(format!("cannot stat {}: {e}", file.display())))?;
            if leaf.file_type().is_symlink() {
                return Err(OpError::denied_path(format!(
                    "{} changed into a symlink while being read",
                    file.display()
                )));
            }
            let meta = std::fs::metadata(&file)
                .map_err(|e| OpError::io(format!("cannot stat {}: {e}", file.display())))?;
            if !meta.is_file() {
                return Err(OpError::not_regular(format!(
                    "not a regular file: {}",
                    file.display()
                )));
            }
            let len = self
                .fs
                .len(&file)
                .map_err(|e| OpError::io(format!("cannot stat {}: {e}", file.display())))?;
            if len > READ_CAP {
                return Err(OpError::too_large(format!(
                    "{} is {len} bytes; the read cap is {READ_CAP}",
                    file.display()
                )));
            }
            let bytes = self
                .fs
                .read(&file)
                .map_err(|e| OpError::io(format!("cannot read {}: {e}", file.display())))?;
            // Re-check after the read: the file can grow in between.
            if bytes.len() as u64 > READ_CAP {
                return Err(OpError::too_large(format!(
                    "{} grew past the {READ_CAP} byte cap while reading",
                    file.display()
                )));
            }
            let content = String::from_utf8(bytes).map_err(|_| {
                OpError::not_utf8(format!("{} is not valid UTF-8 text", file.display()))
            })?;
            let rendered = paths::display(&file);
            let bytes_read = content.len();
            Ok((
                FsRead {
                    path: rendered,
                    bytes: bytes_read,
                    content,
                },
                format!("read {bytes_read} bytes"),
            ))
        })
    }

    // ---- processes -------------------------------------------------------

    pub fn process_list(&self) -> Result<Vec<ProcessRow>, OpError> {
        self.attempt("op_process_list", "", |_policy, _roots| {
            let rows = process::list()?;
            let count = rows.len();
            Ok((rows, format!("{count} processes")))
        })
    }

    pub fn process_launch(
        &self,
        program: &str,
        args: &[String],
        cwd: Option<&str>,
    ) -> Result<LaunchOut, OpError> {
        let target = if args.is_empty() {
            program.to_string()
        } else {
            format!("{program} {}", args.join(" "))
        };
        self.attempt("op_process_launch", &target, |policy, roots| {
            let pid = process::launch(policy, roots, program, args, cwd)?;
            Ok((LaunchOut { pid }, format!("spawned pid {pid}")))
        })
    }

    // ---- windows ---------------------------------------------------------

    pub fn window_list(&self) -> Result<Vec<WindowInfo>, OpError> {
        self.attempt("op_window_list", "", |_policy, _roots| {
            let rows = platform::list_windows()?;
            let count = rows.len();
            Ok((rows, format!("{count} windows")))
        })
    }

    /// Focus, minimize or close one window.
    ///
    /// The window is matched by id from `op_window_list` or by exact title, and
    /// either way its title must be one of the policy's exact `windows` entries.
    pub fn window_action(
        &self,
        id: Option<u64>,
        title: Option<&str>,
        action: &str,
    ) -> Result<WindowOut, OpError> {
        let target = match (id, title) {
            (Some(id), None) => format!("id:{id}"),
            (None, Some(t)) => format!("title:{t}"),
            _ => "invalid".to_string(),
        };
        self.attempt("op_window_focus", &target, |policy, _roots| {
            let action = platform::WindowAction::parse(action)?;
            let windows = platform::list_windows()?;
            let chosen = match (id, title) {
                (Some(id), None) => windows
                    .iter()
                    .find(|w| w.id == id)
                    .cloned()
                    .ok_or_else(|| {
                        OpError::denied_window(format!("no open window has id {id}"))
                    })?,
                (None, Some(t)) => {
                    let matches: Vec<&WindowInfo> =
                        windows.iter().filter(|w| w.title == t).collect();
                    match matches.len() {
                        0 => {
                            return Err(OpError::denied_window(format!(
                                "no open window is titled exactly '{t}'"
                            )))
                        }
                        1 => matches[0].clone(),
                        _ => {
                            return Err(OpError::denied_window(format!(
                                "{} windows are titled exactly '{t}'; refusing to guess",
                                matches.len()
                            )))
                        }
                    }
                }
                _ => {
                    return Err(OpError::bad_request(
                        "give exactly one of window id or exact title",
                    ))
                }
            };
            if !policy.allows_window_title(&chosen.title) {
                return Err(OpError::denied_window(format!(
                    "window title '{}' is not in the policy windows allowlist",
                    chosen.title
                )));
            }
            platform::window_action(chosen.id, action)?;
            Ok((
                WindowOut {
                    id: chosen.id,
                    title: chosen.title,
                    action: action.as_str().to_string(),
                },
                format!("{} ok", action.as_str()),
            ))
        })
    }

    // ---- pointer and keyboard -------------------------------------------

    /// Issue a one-shot approval for `op_pointer_click` or `op_key_type`.
    pub fn approve(&self, command: &str, target: &str) -> Result<ApprovalOut, OpError> {
        let shown = approval::redact_target(command, target);
        self.attempt("op_approve", &shown, |_policy, _roots| {
            let id = self.approvals().issue(command, target, self.now())?;
            let short: String = id.chars().take(8).collect();
            Ok((
                ApprovalOut {
                    approval_id: id,
                    command: command.to_string(),
                    target: shown.clone(),
                    expires_in_secs: approval::APPROVAL_TTL_SECS,
                },
                format!("approval {short} issued"),
            ))
        })
    }

    pub fn pointer_click(
        &self,
        x: i32,
        y: i32,
        button: &str,
        approval_id: &str,
    ) -> Result<(), OpError> {
        let button = platform::MouseButton::parse(button)?;
        platform::check_click_point(x, y)?;
        let target = format!("{x},{y},{}", button.as_str());
        self.attempt("op_pointer_click", &target, |policy, _roots| {
            if !policy.allow_pointer {
                return Err(OpError::denied_pointer(
                    "the operator policy has allow_pointer=false",
                ));
            }
            self.approvals()
                .consume(approval_id, "op_pointer_click", &target, self.now())?;
            platform::pointer_click(x, y, button)?;
            Ok(((), format!("clicked {target}")))
        })
    }

    pub fn key_type(&self, text: &str, approval_id: &str) -> Result<KeyTyped, OpError> {
        platform::check_text(text)?;
        let chars = text.chars().count();
        // Only the length is ever shown or logged.
        let target = approval::redact_target("op_key_type", text);
        self.attempt("op_key_type", &target, |policy, _roots| {
            if !policy.allow_input {
                return Err(OpError::denied_input(
                    "the operator policy has allow_input=false",
                ));
            }
            self.approvals()
                .consume(approval_id, "op_key_type", text, self.now())?;
            platform::key_type(text)?;
            Ok((KeyTyped { chars }, format!("typed {chars} chars")))
        })
    }
}

#[cfg(test)]
mod tests;
