//! The operator policy: the only place that says what Jarvis may do.
//!
//! Defaults deny everything. A missing file, a file that does not parse, or
//! `consent: false` all end up as `operator_not_consented` with a reason, and
//! no caller may perform a side effect in that state.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::OpError;

/// File name inside the app data dir.
pub const POLICY_FILE: &str = "operator-policy.json";

/// The on-disk shape. `deny_unknown_fields` is deliberate: a typo in a field
/// name must fail closed (invalid policy => no consent) instead of being
/// silently ignored while the rest of the file looks fine.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    #[serde(default)]
    pub consent: bool,
    /// Directories filesystem and process working directories are confined to.
    #[serde(default)]
    pub roots: Vec<String>,
    /// Programs `op_process_launch` may start. A bare name (no separator) is
    /// resolved on PATH; anything with a separator must be an absolute path.
    #[serde(default)]
    pub commands: Vec<String>,
    /// Exact window titles Jarvis may focus/minimize/close.
    #[serde(default)]
    pub windows: Vec<String>,
    #[serde(default)]
    pub allow_pointer: bool,
    #[serde(default)]
    pub allow_input: bool,
}

impl Policy {
    /// Parse policy text. Split out from `load` so tests can exercise the
    /// parser without touching a disk.
    pub fn parse(text: &str) -> Result<Policy, String> {
        serde_json::from_str::<Policy>(text).map_err(|e| e.to_string())
    }

    /// Read and parse `dir/operator-policy.json`.
    ///
    /// Every failure mode collapses into `operator_not_consented`, because the
    /// caller must not be able to tell "no policy" from "bad policy" in a way
    /// that would tempt it to proceed.
    pub fn load(dir: &Path) -> Result<Policy, OpError> {
        let path = dir.join(POLICY_FILE);
        let text = match std::fs::read_to_string(&path) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return Err(OpError::not_consented(format!(
                    "no operator policy at {}",
                    path.display()
                )))
            }
            Err(e) => {
                return Err(OpError::not_consented(format!(
                    "operator policy at {} could not be read: {e}",
                    path.display()
                )))
            }
        };
        let policy = Policy::parse(&text).map_err(|e| {
            OpError::not_consented(format!(
                "operator policy at {} is invalid: {e}",
                path.display()
            ))
        })?;
        if !policy.consent {
            return Err(OpError::not_consented(format!(
                "operator policy at {} has consent=false",
                path.display()
            )));
        }
        Ok(policy)
    }

    /// True when `program` is in the command allowlist. Matching is exact, or
    /// by file name when the entry carries no path separator.
    pub fn allows_command(&self, program: &str) -> bool {
        let wanted_name = file_name(program);
        self.commands.iter().any(|entry| {
            if file_name(entry).is_empty() {
                return false;
            }
            if entry == program {
                return true;
            }
            if !has_separator(entry) && entry.eq_ignore_ascii_case(&wanted_name) {
                return true;
            }
            false
        })
    }

    /// True when `title` is exactly one of the allowlisted window titles.
    /// No substring or case-insensitive matching: that is how you focus the
    /// wrong window.
    pub fn allows_window_title(&self, title: &str) -> bool {
        !title.is_empty() && self.windows.iter().any(|w| w == title)
    }

    pub fn path(&self, dir: &Path) -> PathBuf {
        dir.join(POLICY_FILE)
    }
}

pub fn has_separator(s: &str) -> bool {
    s.contains('/') || s.contains('\\')
}

/// Last path element, splitting on both separators so a Windows path is read
/// the same way on any host (the policy is authored on a PC, tests run here).
pub fn file_name(s: &str) -> String {
    s.rsplit(['/', '\\']).next().unwrap_or_default().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_deny_everything() {
        let p = Policy::parse("{}").expect("empty object parses");
        assert!(!p.consent);
        assert!(p.roots.is_empty());
        assert!(p.commands.is_empty());
        assert!(!p.allow_pointer);
        assert!(!p.allow_input);
        assert!(!p.allows_command("notepad.exe"));
        assert!(!p.allows_window_title(""));
    }

    #[test]
    fn a_typo_in_a_field_name_fails_closed() {
        // "Allow_pointer" would otherwise be ignored and the file still look
        // valid, so consent is on but the flag silently reads false. We refuse
        // the whole file instead.
        assert!(Policy::parse(r#"{"consent":true,"Allow_pointer":true}"#).is_err());
    }

    #[test]
    fn missing_policy_is_not_consented() {
        let dir = std::env::temp_dir().join(format!("jop-policy-missing-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let err = Policy::load(&dir).expect_err("no file => no consent");
        assert_eq!(err.code, crate::APP_NOT_CONSENTED);
        assert!(err.reason.contains("no operator policy"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn invalid_policy_is_not_consented() {
        let dir = std::env::temp_dir().join(format!("jop-policy-bad-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        std::fs::write(dir.join(POLICY_FILE), "{ nope").unwrap();
        let err = Policy::load(&dir).expect_err("bad json => no consent");
        assert_eq!(err.code, crate::APP_NOT_CONSENTED);
        assert!(err.reason.contains("invalid"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn consent_false_is_not_consented() {
        let dir = std::env::temp_dir().join(format!("jop-policy-noconsent-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        std::fs::write(dir.join(POLICY_FILE), r#"{"consent":false}"#).unwrap();
        let err = Policy::load(&dir).expect_err("consent false => no consent");
        assert_eq!(err.code, crate::APP_NOT_CONSENTED);
        assert!(err.reason.contains("consent=false"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn command_allowlist_matches_names_and_full_paths_only() {
        let p = Policy::parse(
            r#"{"consent":true,"commands":["notepad.exe","C:\\Tools\\helper.exe"]}"#,
        )
        .unwrap();
        assert!(p.allows_command("notepad.exe"));
        assert!(p.allows_command("C:\\Windows\\notepad.exe"));
        assert!(p.allows_command("C:\\Tools\\helper.exe"));
        // Substring of the path is not a match.
        assert!(!p.allows_command("helper.exe"));
        assert!(!p.allows_command("notepad2.exe"));
    }

    #[test]
    fn window_titles_need_an_exact_match() {
        let p = Policy::parse(r#"{"consent":true,"windows":["Calculator"]}"#).unwrap();
        assert!(p.allows_window_title("Calculator"));
        assert!(!p.allows_window_title("calculator"));
        assert!(!p.allows_window_title("Calculator and 3 more tabs"));
    }
}
