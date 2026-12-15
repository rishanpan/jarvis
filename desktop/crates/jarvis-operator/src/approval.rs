//! Per-call approvals for the two commands that synthesize input.
//!
//! A token is a one-shot capability: bound to one command and to one target,
//! consumed on use, and dead after `APPROVAL_TTL_SECS`. For `op_key_type` the
//! binding is a hash of the text, so a token for "ok" cannot type something
//! else, while the audit log still records only the character count.

use std::collections::HashMap;
use std::hash::{BuildHasher, Hash, Hasher};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;

use crate::OpError;

/// Tokens expire after two minutes.
pub const APPROVAL_TTL_SECS: u64 = 120;

/// Only these commands may be approved, because only these touch the user's
/// real mouse and keyboard.
pub const APPROVABLE: [&str; 2] = ["op_pointer_click", "op_key_type"];

#[derive(Debug, Clone)]
pub struct Pending {
    pub command: String,
    pub binding: String,
    pub expires_at: u64,
}

pub struct Approvals {
    inner: HashMap<String, Pending>,
    counter: AtomicU64,
}

impl Default for Approvals {
    fn default() -> Self {
        Self {
            inner: HashMap::new(),
            counter: AtomicU64::new(0),
        }
    }
}

/// A per-process salt so the stored binding cannot be pre-computed from a
/// guessed string. A token only ever lives for 120 s inside this process.
fn salt() -> u64 {
    static SALT: OnceLock<u64> = OnceLock::new();
    *SALT.get_or_init(|| {
        let mut h = std::collections::hash_map::RandomState::new().build_hasher();
        h.write_u32(std::process::id());
        h.finish()
    })
}

/// What an approval is bound to. Typed text is hashed, never stored.
pub fn binding_for(command: &str, target: &str) -> String {
    if command == "op_key_type" {
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        hasher.write_u64(salt());
        target.hash(&mut hasher);
        format!("text#{}@{:016x}", target.chars().count(), hasher.finish())
    } else {
        target.to_string()
    }
}

/// The audit/UI-safe rendering of a target: typed text becomes a length.
pub fn redact_target(command: &str, target: &str) -> String {
    if command == "op_key_type" {
        format!("input:{} chars", target.chars().count())
    } else {
        target.to_string()
    }
}

impl Approvals {
    /// Drop everything that has expired, then issue a token.
    pub fn issue(&mut self, command: &str, target: &str, now: u64) -> Result<String, OpError> {
        self.purge(now);
        if !APPROVABLE.contains(&command) {
            return Err(OpError::bad_request(format!(
                "command '{command}' cannot be approved; approvable commands are {}",
                APPROVABLE.join(", ")
            )));
        }
        let id = self.new_id(now);
        self.inner.insert(
            id.clone(),
            Pending {
                command: command.to_string(),
                binding: binding_for(command, target),
                expires_at: now.saturating_add(APPROVAL_TTL_SECS),
            },
        );
        Ok(id)
    }

    /// Validate and consume a token. One use, one command, one target.
    pub fn consume(&mut self, id: &str, command: &str, target: &str, now: u64) -> Result<(), OpError> {
        self.purge(now);
        if id.trim().is_empty() {
            return Err(OpError::approval_required(
                "no approval_id given; call op_approve first",
            ));
        }
        let pending = match self.inner.get(id) {
            Some(p) => p.clone(),
            None => {
                return Err(OpError::approval_invalid(
                    "approval_id is unknown, already used, or expired",
                ))
            }
        };
        if pending.command != command {
            return Err(OpError::approval_invalid(format!(
                "approval_id was issued for {}",
                pending.command
            )));
        }
        if pending.binding != binding_for(command, target) {
            return Err(OpError::approval_invalid(
                "approval_id was issued for a different target",
            ));
        }
        self.inner.remove(id);
        Ok(())
    }

    pub fn len(&self) -> usize {
        self.inner.len()
    }

    pub fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    fn purge(&mut self, now: u64) {
        self.inner.retain(|_, p| p.expires_at > now);
    }

    fn new_id(&self, now: u64) -> String {
        let n = self.counter.fetch_add(1, Ordering::SeqCst);
        // Two independent random states, so the id is 128 bits of entropy plus a
        // counter rather than one 64-bit hash. A guessed id still has to survive
        // the command/target binding below, so this is depth, not the only lock.
        let mut hi = std::collections::hash_map::RandomState::new().build_hasher();
        hi.write_u64(salt());
        hi.write_u64(now);
        hi.write_u64(n);
        hi.write_u32(std::process::id());
        let mut lo = std::collections::hash_map::RandomState::new().build_hasher();
        lo.write_usize(&self.inner as *const _ as usize);
        lo.write_u64(n);
        lo.write_u64(salt());
        format!("ap{:016x}{:016x}{:04x}", hi.finish(), lo.finish(), n & 0xffff)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_input_commands_can_be_approved() {
        let mut a = Approvals::default();
        assert!(a.issue("op_fs_read", "/etc/passwd", 100).is_err());
        assert!(a.issue("op_pointer_click", "1,2,left", 100).is_ok());
        assert!(a.issue("op_key_type", "hello", 100).is_ok());
    }

    #[test]
    fn a_token_expires_after_120_seconds() {
        let mut a = Approvals::default();
        let id = a.issue("op_pointer_click", "10,20,left", 1_000).unwrap();
        // Still good one second before the deadline.
        assert!(a
            .consume(&id, "op_pointer_click", "10,20,left", 1_119)
            .is_ok());

        let id = a.issue("op_pointer_click", "10,20,left", 1_000).unwrap();
        let err = a
            .consume(&id, "op_pointer_click", "10,20,left", 1_121)
            .unwrap_err();
        assert_eq!(err.code, crate::APPROVAL_INVALID);
        assert_eq!(a.len(), 0, "expired tokens are purged");
    }

    #[test]
    fn a_token_is_one_shot() {
        let mut a = Approvals::default();
        let id = a.issue("op_pointer_click", "1,1,left", 10).unwrap();
        assert!(a.consume(&id, "op_pointer_click", "1,1,left", 10).is_ok());
        assert!(a.consume(&id, "op_pointer_click", "1,1,left", 10).is_err());
    }

    #[test]
    fn a_token_is_bound_to_its_command_and_target() {
        let mut a = Approvals::default();
        let id = a.issue("op_pointer_click", "1,1,left", 10).unwrap();
        assert!(a.consume(&id, "op_key_type", "1,1,left", 10).is_err());
        let id = a.issue("op_pointer_click", "1,1,left", 10).unwrap();
        assert!(a.consume(&id, "op_pointer_click", "9,9,left", 10).is_err());
        let id = a.issue("op_key_type", "abc", 10).unwrap();
        assert!(a.consume(&id, "op_key_type", "xyz", 10).is_err());
        let id = a.issue("op_key_type", "abc", 10).unwrap();
        assert!(a.consume(&id, "op_key_type", "abc", 10).is_ok());
    }

    #[test]
    fn typed_text_is_not_kept_in_the_binding() {
        let b = binding_for("op_key_type", "correct horse");
        assert!(!b.contains("horse"));
        assert!(b.starts_with("text#13@"));
        assert_eq!(redact_target("op_key_type", "correct horse"), "input:13 chars");
        assert_eq!(redact_target("op_pointer_click", "1,2,left"), "1,2,left");
    }
}
