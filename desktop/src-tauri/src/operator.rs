//! The native PC control surface exposed to the UI.
//!
//! This file is deliberately dull: every command forwards to `jarvis-operator`,
//! which owns the policy, path, approval and audit rules. Keeping the logic
//! there means it is covered by plain `cargo test --offline` without Tauri.
//!
//! Files the app uses, both inside the OS app data dir:
//!   * `operator-policy.json`   the user's consent file, read on every call
//!   * `operator-audit.jsonl`   append-only log, one line per attempt

use jarvis_operator::{
    ApprovalOut, FsListing, FsRead, KeyTyped, LaunchOut, Operator, ProcessRow, WindowInfo, WindowOut,
};
use std::sync::OnceLock;
use tauri::Manager;

/// One operator for the process lifetime: approval tokens live in memory and
/// must still exist when the action command arrives.
static OPERATOR: OnceLock<Operator> = OnceLock::new();

fn op(app: &tauri::AppHandle) -> Result<&'static Operator, String> {
    if let Some(operator) = OPERATOR.get() {
        return Ok(operator);
    }
    let dir = operator_dir(app)?;
    // A failed set means another thread won the race; the get below returns it.
    let _ = OPERATOR.set(Operator::new(dir));
    OPERATOR
        .get()
        .ok_or_else(|| format!("{}: operator state is unavailable", jarvis_operator::AUDIT_UNAVAILABLE))
}

/// Where the policy and the audit log live.
///
/// `JARVIS_QA_OPERATOR_DIR` is a test seam, and it is named for the harness the way
/// `JARVIS_QA_SCALE` and `JARVIS_UPDATE_ENDPOINT` are: the acceptance suite drives a
/// real policy, a real denial and the real audit log, and it must do that without
/// overwriting the consent file of the person using the machine. The variable only
/// takes an absolute path, and an empty or relative value is ignored, so a stray export
/// cannot move the operator somewhere surprising. The workflow sets it for the runner;
/// a normal launch never has it.
fn operator_dir(app: &tauri::AppHandle) -> Result<std::path::PathBuf, String> {
    if let Ok(raw) = std::env::var("JARVIS_QA_OPERATOR_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let path = std::path::PathBuf::from(trimmed);
            if path.is_absolute() {
                return Ok(path);
            }
        }
    }
    app.path()
        .app_data_dir()
        .map_err(|e| format!("{}: cannot resolve the app data dir: {e}", jarvis_operator::AUDIT_UNAVAILABLE))
}

fn fail(e: jarvis_operator::OpError) -> String {
    e.to_string()
}

#[tauri::command]
pub async fn op_fs_list(app: tauri::AppHandle, path: String) -> Result<FsListing, String> {
    op(&app)?.fs_list(&path).map_err(fail)
}

#[tauri::command]
pub async fn op_fs_read(app: tauri::AppHandle, path: String) -> Result<FsRead, String> {
    op(&app)?.fs_read(&path).map_err(fail)
}

#[tauri::command]
pub async fn op_process_list(app: tauri::AppHandle) -> Result<Vec<ProcessRow>, String> {
    op(&app)?.process_list().map_err(fail)
}

#[tauri::command]
pub async fn op_process_launch(
    app: tauri::AppHandle,
    program: String,
    args: Option<Vec<String>>,
    cwd: Option<String>,
) -> Result<LaunchOut, String> {
    let args = args.unwrap_or_default();
    op(&app)?
        .process_launch(&program, &args, cwd.as_deref())
        .map_err(fail)
}

#[tauri::command]
pub async fn op_window_list(app: tauri::AppHandle) -> Result<Vec<WindowInfo>, String> {
    op(&app)?.window_list().map_err(fail)
}

/// `action` is one of `focus` (default), `minimize`, `close`. Give either the
/// `id` from `op_window_list` or the window's exact `title`.
#[tauri::command]
pub async fn op_window_focus(
    app: tauri::AppHandle,
    id: Option<u64>,
    title: Option<String>,
    action: Option<String>,
) -> Result<WindowOut, String> {
    let action = action.unwrap_or_else(|| "focus".to_string());
    op(&app)?
        .window_action(id, title.as_deref(), &action)
        .map_err(fail)
}

/// Issue the one-shot approval that `op_pointer_click` / `op_key_type` require.
/// For `op_key_type`, pass the exact text that will be typed as `target`; it is
/// hashed, never written to the audit log.
#[tauri::command]
pub async fn op_approve(
    app: tauri::AppHandle,
    command: String,
    target: String,
) -> Result<ApprovalOut, String> {
    op(&app)?.approve(&command, &target).map_err(fail)
}

#[tauri::command]
pub async fn op_pointer_click(
    app: tauri::AppHandle,
    x: i32,
    y: i32,
    button: Option<String>,
    approval_id: String,
) -> Result<(), String> {
    let button = button.unwrap_or_else(|| "left".to_string());
    op(&app)?
        .pointer_click(x, y, &button, &approval_id)
        .map_err(fail)
}

#[tauri::command]
pub async fn op_key_type(
    app: tauri::AppHandle,
    text: String,
    approval_id: String,
) -> Result<KeyTyped, String> {
    op(&app)?.key_type(&text, &approval_id).map_err(fail)
}
