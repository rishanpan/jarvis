//! End-to-end tests for the operator: real files on disk, a recording byte
//! reader, and a controllable clock.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::Value;

use crate::*;

// ---- test kit ------------------------------------------------------------

static SEQ: AtomicUsize = AtomicUsize::new(0);

fn scratch(tag: &str) -> PathBuf {
    let n = SEQ.fetch_add(1, Ordering::SeqCst);
    let dir = std::env::temp_dir().join(format!(
        "jop-{tag}-{}-{n}-{:?}",
        std::process::id(),
        std::thread::current().id()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("scratch dir");
    std::fs::canonicalize(&dir).expect("canonical scratch dir")
}

fn policy_file(dir: &Path, json: &str) {
    std::fs::write(dir.join(policy::POLICY_FILE), json).expect("policy written");
}

fn consented(roots: &[&Path]) -> String {
    let roots: Vec<String> = roots
        .iter()
        .map(|r| r.to_string_lossy().replace('\\', "\\\\"))
        .collect();
    format!(
        r#"{{"consent": true, "roots": [{}], "commands": ["true"], "allow_pointer": true, "allow_input": true}}"#,
        roots
            .iter()
            .map(|r| format!("\"{r}\""))
            .collect::<Vec<_>>()
            .join(", ")
    )
}

#[derive(Default)]
struct Recorder {
    reads: AtomicUsize,
    opened: Mutex<Vec<PathBuf>>,
}

struct RecordingFs(Arc<Recorder>);

impl files::FileSource for RecordingFs {
    fn read(&self, path: &Path) -> std::io::Result<Vec<u8>> {
        self.0.reads.fetch_add(1, Ordering::SeqCst);
        self.0.opened.lock().unwrap().push(path.to_path_buf());
        std::fs::read(path)
    }

    fn len(&self, path: &Path) -> std::io::Result<u64> {
        Ok(std::fs::metadata(path)?.len())
    }
}

struct TestClock(Arc<AtomicU64>);

impl Clock for TestClock {
    fn now_unix_secs(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
}

struct Harness {
    dir: PathBuf,
    root: PathBuf,
    outside: PathBuf,
    recorder: Arc<Recorder>,
    clock: Arc<AtomicU64>,
    op: Operator,
}

impl Harness {
    fn new(tag: &str, consent: bool) -> Harness {
        let base = scratch(tag);
        let dir = base.join("appdata");
        let root = base.join("root");
        let outside = base.join("outside");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        let recorder = Arc::new(Recorder::default());
        let clock = Arc::new(AtomicU64::new(1_000_000));
        let op = Operator::with_parts(
            dir.clone(),
            Box::new(RecordingFs(recorder.clone())),
            Arc::new(TestClock(clock.clone())),
        );
        if consent {
            policy_file(&dir, &consented(&[&root]));
        }
        Harness {
            dir,
            root,
            outside,
            recorder,
            clock,
            op,
        }
    }

    fn with_policy(&self, json: &str) {
        policy_file(&self.dir, json);
    }

    fn reads(&self) -> usize {
        self.recorder.reads.load(Ordering::SeqCst)
    }

    fn opened(&self) -> Vec<PathBuf> {
        self.recorder.opened.lock().unwrap().clone()
    }

    fn audit(&self) -> Vec<Value> {
        audit::read_lines(&self.dir).unwrap()
    }

    fn audit_text(&self) -> String {
        std::fs::read_to_string(self.op.audit_path()).unwrap_or_default()
    }

    fn last_audit(&self) -> Value {
        self.audit().last().cloned().expect("an audit line")
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        let base = self.dir.parent().map(|p| p.to_path_buf());
        if let Some(base) = base {
            let _ = std::fs::remove_dir_all(base);
        }
    }
}

fn write(dir: &Path, name: &str, body: &str) {
    std::fs::write(dir.join(name), body).unwrap();
}

// ---- consent -------------------------------------------------------------

#[test]
fn no_policy_file_means_no_consent_and_no_side_effect() {
    let h = Harness::new("no-policy", false);
    write(&h.root, "a.txt", "hello");

    let err = h.op.fs_read("a.txt").unwrap_err();
    assert_eq!(err.code, APP_NOT_CONSENTED);
    assert!(err.reason.contains("no operator policy"));

    assert_eq!(h.op.fs_list(".").unwrap_err().code, APP_NOT_CONSENTED);
    assert_eq!(h.op.process_list().unwrap_err().code, APP_NOT_CONSENTED);
    assert_eq!(h.op.window_list().unwrap_err().code, APP_NOT_CONSENTED);
    assert_eq!(
        h.op.pointer_click(1, 1, "left", "x").unwrap_err().code,
        APP_NOT_CONSENTED
    );
    assert_eq!(h.op.key_type("hi", "x").unwrap_err().code, APP_NOT_CONSENTED);
    assert_eq!(
        h.op
            .process_launch("true", &[], None)
            .unwrap_err()
            .code,
        APP_NOT_CONSENTED
    );
    assert_eq!(
        h.op.approve("op_pointer_click", "1,1,left").unwrap_err().code,
        APP_NOT_CONSENTED
    );

    assert_eq!(h.reads(), 0, "no byte was read from any path");
    assert!(h.opened().is_empty());
    assert_eq!(h.audit().len(), 8, "every attempt is still audited");
    for line in h.audit() {
        assert_eq!(line["decision"], "deny");
        assert!(line["reason"].as_str().unwrap().contains("no operator policy"));
    }
}

#[test]
fn consent_false_does_nothing_and_says_so() {
    let h = Harness::new("consent-false", false);
    h.with_policy(&format!(
        r#"{{"consent": false, "roots": ["{}"], "allow_pointer": true, "allow_input": true}}"#,
        h.root.to_string_lossy().replace('\\', "\\\\")
    ));
    let err = h.op.fs_read("a.txt").unwrap_err();
    assert_eq!(err.code, APP_NOT_CONSENTED);
    assert!(err.reason.contains("consent=false"));
    assert_eq!(h.reads(), 0);
}

#[test]
fn an_invalid_policy_file_denies_everything() {
    let h = Harness::new("bad-policy", false);
    h.with_policy("{ this is not json");
    let err = h.op.process_list().unwrap_err();
    assert_eq!(err.code, APP_NOT_CONSENTED);
    assert!(err.reason.contains("invalid"));
}

#[test]
fn an_unwritable_audit_path_denies_before_acting() {
    let base = scratch("no-audit");
    let not_a_dir = base.join("appdata");
    write(&base, "appdata", "i am a file");
    let recorder = Arc::new(Recorder::default());
    let op = Operator::with_parts(
        not_a_dir,
        Box::new(RecordingFs(recorder.clone())),
        Arc::new(TestClock(Arc::new(AtomicU64::new(0)))),
    );
    let err = op.fs_read("anything").unwrap_err();
    assert_eq!(err.code, AUDIT_UNAVAILABLE);
    assert_eq!(recorder.reads.load(Ordering::SeqCst), 0);
    let _ = std::fs::remove_dir_all(&base);
}

// ---- filesystem: the happy path -----------------------------------------

#[test]
fn a_file_under_an_allowed_root_is_returned() {
    let h = Harness::new("read-ok", true);
    write(&h.root, "notes.txt", "coffee then circuits");
    let read = h.op.fs_read("notes.txt").unwrap();
    assert_eq!(read.content, "coffee then circuits");
    assert_eq!(read.bytes, "coffee then circuits".len());
    assert_eq!(h.reads(), 1);
    let line = h.last_audit();
    assert_eq!(line["command"], "op_fs_read");
    assert_eq!(line["decision"], "allow");
    assert_eq!(line["result"], "read 20 bytes");
    // The audit target is the resolved path, and the file body is not in it.
    assert!(line["target"].as_str().unwrap().ends_with("notes.txt"));
    assert!(!h.audit_text().contains("coffee then circuits"));
}

#[test]
fn an_absolute_path_inside_a_root_is_allowed() {
    let h = Harness::new("read-abs", true);
    write(&h.root, "a.txt", "x");
    let abs = h.root.join("a.txt").to_string_lossy().to_string();
    assert_eq!(h.op.fs_read(&abs).unwrap().content, "x");
}

#[test]
fn listing_a_directory_lists_its_entries() {
    let h = Harness::new("list-ok", true);
    write(&h.root, "b.txt", "22");
    write(&h.root, "a.txt", "1");
    std::fs::create_dir_all(h.root.join("sub")).unwrap();
    let listing = h.op.fs_list(".").unwrap();
    let names: Vec<String> = listing.entries.iter().map(|e| e.name.clone()).collect();
    assert_eq!(names, vec!["a.txt", "b.txt", "sub"]);
    assert_eq!(listing.entries[0].kind, "file");
    assert_eq!(listing.entries[2].kind, "dir");
    assert!(!listing.truncated);
    assert_eq!(h.reads(), 0, "listing reads no file contents");
}

// ---- filesystem: the denials -------------------------------------------

#[test]
fn traversal_out_of_the_root_is_denied_and_never_opened() {
    let h = Harness::new("traversal", true);
    write(&h.outside, "secret.txt", "do not read me");
    let err = h.op.fs_read("../outside/secret.txt").unwrap_err();
    assert_eq!(err.code, DENIED_PATH);
    assert!(err.reason.contains("'..'"));
    assert_eq!(h.reads(), 0, "denied path was never opened");
    assert!(h.opened().is_empty(), "reader never saw a path");
    let line = h.last_audit();
    assert_eq!(line["decision"], "deny");
    assert_eq!(line["result"], "no action taken");
    assert!(line["reason"].as_str().unwrap().contains("'..'"));
}

#[test]
fn an_absolute_path_outside_every_root_is_denied_and_never_opened() {
    let h = Harness::new("abs-outside", true);
    write(&h.outside, "secret.txt", "do not read me");
    let abs = h.outside.join("secret.txt").to_string_lossy().to_string();
    let err = h.op.fs_read(&abs).unwrap_err();
    assert_eq!(err.code, DENIED_PATH);
    assert!(err.reason.contains("outside every allowed root"));
    assert_eq!(h.reads(), 0);
    assert!(h.opened().is_empty());
    assert_eq!(h.last_audit()["decision"], "deny");
}

#[test]
fn a_sentinel_file_outside_the_root_survives_a_denied_read() {
    // The atime is not evidence (relatime/noatime). What is evidence: the byte
    // reader was never handed the path, and the audit line says deny.
    let h = Harness::new("sentinel", true);
    let sentinel = h.outside.join("sentinel.txt");
    write(&h.outside, "sentinel.txt", "untouched");
    let before = std::fs::metadata(&sentinel).unwrap().len();
    for attempt in ["../outside/sentinel.txt", "sentinel.txt", "/etc/shadow"] {
        let _ = h.op.fs_read(attempt);
    }
    assert_eq!(std::fs::metadata(&sentinel).unwrap().len(), before);
    assert_eq!(std::fs::read_to_string(&sentinel).unwrap(), "untouched");
    assert_eq!(h.reads(), 0);
    assert!(h.opened().is_empty());
    assert_eq!(h.audit().len(), 3);
    assert!(h.audit().iter().all(|l| l["decision"] == "deny"));
}

#[cfg(unix)]
#[test]
fn a_symlink_escaping_the_root_is_denied_and_never_opened() {
    let h = Harness::new("symlink", true);
    write(&h.outside, "secret.txt", "do not read me");
    std::os::unix::fs::symlink(h.outside.join("secret.txt"), h.root.join("link.txt")).unwrap();
    let err = h.op.fs_read("link.txt").unwrap_err();
    assert_eq!(err.code, DENIED_PATH);
    assert_eq!(h.reads(), 0);
    assert!(h.opened().is_empty());
}

#[test]
fn a_file_over_the_read_cap_is_denied_before_reading() {
    let h = Harness::new("cap", true);
    let big = vec![b'a'; (READ_CAP + 1) as usize];
    std::fs::write(h.root.join("big.txt"), &big).unwrap();
    let err = h.op.fs_read("big.txt").unwrap_err();
    assert_eq!(err.code, TOO_LARGE);
    assert!(err.reason.contains(&READ_CAP.to_string()));
    assert_eq!(h.reads(), 0, "the cap is checked from metadata, before reading");
}

#[test]
fn a_file_at_the_cap_is_allowed() {
    let h = Harness::new("cap-ok", true);
    let body = vec![b'a'; READ_CAP as usize];
    std::fs::write(h.root.join("edge.txt"), &body).unwrap();
    assert_eq!(h.op.fs_read("edge.txt").unwrap().bytes as u64, READ_CAP);
}

#[test]
fn binary_content_is_refused_as_not_utf8() {
    let h = Harness::new("binary", true);
    std::fs::write(h.root.join("blob.bin"), [0xff, 0xfe, 0x00, 0x01]).unwrap();
    let err = h.op.fs_read("blob.bin").unwrap_err();
    assert_eq!(err.code, NOT_UTF8);
    assert_eq!(h.reads(), 1, "the bytes were read, then rejected as text");
}

#[test]
fn a_directory_is_not_a_regular_file_for_read() {
    let h = Harness::new("read-dir", true);
    std::fs::create_dir_all(h.root.join("sub")).unwrap();
    let err = h.op.fs_read("sub").unwrap_err();
    assert_eq!(err.code, NOT_REGULAR);
    assert_eq!(h.reads(), 0);
}

#[test]
fn a_root_that_does_not_exist_denies_every_path() {
    let h = Harness::new("no-root", false);
    h.with_policy(&format!(
        r#"{{"consent": true, "roots": ["{}"]}}"#,
        h.outside.join("gone").to_string_lossy().replace('\\', "\\\\")
    ));
    let err = h.op.fs_read("a.txt").unwrap_err();
    assert_eq!(err.code, DENIED_PATH);
    assert!(err.reason.contains("no usable root"));
    assert_eq!(h.reads(), 0);
}

// ---- processes -----------------------------------------------------------

#[test]
fn process_list_returns_rows_when_consented() {
    let h = Harness::new("proc-list", true);
    let rows = h.op.process_list().unwrap();
    assert!(!rows.is_empty());
    assert_eq!(h.last_audit()["command"], "op_process_list");
    assert_eq!(h.last_audit()["decision"], "allow");
}

#[test]
fn launching_something_not_allowlisted_names_it_in_the_error_and_audit() {
    let h = Harness::new("proc-deny", true);
    let err = h
        .op
        .process_launch("definitely-not-allowed", &[], None)
        .unwrap_err();
    assert_eq!(err.code, DENIED_COMMAND);
    assert!(err.reason.contains("definitely-not-allowed"));
    let line = h.last_audit();
    assert_eq!(line["decision"], "deny");
    assert!(line["reason"]
        .as_str()
        .unwrap()
        .contains("definitely-not-allowed"));
}

#[cfg(unix)]
#[test]
fn launching_an_allowlisted_program_reports_its_pid() {
    let h = Harness::new("proc-ok", true);
    let out = h.op.process_launch("true", &[], None).unwrap();
    assert!(out.pid > 0);
    let line = h.last_audit();
    assert_eq!(line["decision"], "allow");
    assert_eq!(line["result"], format!("spawned pid {}", out.pid));
}

#[cfg(unix)]
#[test]
fn launching_with_a_cwd_outside_the_roots_is_denied() {
    let h = Harness::new("proc-cwd", true);
    let err = h.op.process_launch("true", &[], Some("/etc")).unwrap_err();
    assert_eq!(err.code, DENIED_PATH);
}

// ---- windows, pointer, keyboard -----------------------------------------

#[cfg(not(windows))]
#[test]
fn window_control_is_not_supported_here_and_no_pointer_leaks() {
    let h = Harness::new("windows", true);
    let err = h.op.window_list().unwrap_err();
    assert_eq!(err.code, NOT_SUPPORTED);
    assert!(err.reason.contains("Windows-only"));

    let approval = h.op.approve("op_pointer_click", "10,20,left").unwrap();
    assert_eq!(approval.expires_in_secs, 120);
    // Policy gate passes, approval passes, then the platform says no.
    let err = h
        .op
        .pointer_click(10, 20, "left", &approval.approval_id)
        .unwrap_err();
    assert_eq!(err.code, NOT_SUPPORTED);
    assert_eq!(h.last_audit()["command"], "op_pointer_click");
}

#[test]
fn a_pointer_click_without_allow_pointer_never_looks_at_the_approval() {
    let h = Harness::new("pointer-flag", false);
    h.with_policy(&format!(
        r#"{{"consent": true, "roots": ["{}"], "allow_pointer": false}}"#,
        h.root.to_string_lossy().replace('\\', "\\\\")
    ));
    let err = h.op.pointer_click(1, 2, "left", "made-up").unwrap_err();
    assert_eq!(err.code, DENIED_POINTER);
    assert!(err.reason.contains("allow_pointer=false"));
}

#[test]
fn a_pointer_click_needs_an_approval() {
    let h = Harness::new("pointer-approval", true);
    let err = h.op.pointer_click(1, 2, "left", "").unwrap_err();
    assert_eq!(err.code, APPROVAL_REQUIRED);
    let err = h.op.pointer_click(1, 2, "left", "not-a-token").unwrap_err();
    assert_eq!(err.code, APPROVAL_INVALID);
}

#[test]
fn typing_needs_allow_input_and_an_approval_for_that_exact_text() {
    let h = Harness::new("input-flag", false);
    h.with_policy(&format!(
        r#"{{"consent": true, "roots": ["{}"], "allow_input": false}}"#,
        h.root.to_string_lossy().replace('\\', "\\\\")
    ));
    let err = h.op.key_type("hello", "x").unwrap_err();
    assert_eq!(err.code, DENIED_INPUT);

    let h = Harness::new("input-approval", true);
    let id = h
        .op
        .approve("op_key_type", "the password is hunter2")
        .unwrap()
        .approval_id;
    // An approval for one text does not unlock another.
    let err = h.op.key_type("something else", &id).unwrap_err();
    assert_eq!(err.code, APPROVAL_INVALID);
}

#[test]
fn an_approval_expires_after_120_seconds() {
    let h = Harness::new("approval-expiry", true);
    let id = h.op.approve("op_pointer_click", "5,6,left").unwrap().approval_id;
    h.clock.store(1_000_000 + 119, Ordering::SeqCst);
    // Still valid one second before the deadline. What a valid token produces next
    // is platform-specific, and asserting one answer for both is what made
    // `cargo test` exit 101 on rishi-msi while the crate itself was fine: off
    // Windows the gate passes and the platform layer refuses, on Windows the click
    // is real and succeeds. The expiry half below is the part that must hold
    // everywhere, and it is unchanged.
    #[cfg(not(windows))]
    assert_eq!(
        h.op.pointer_click(5, 6, "left", &id).unwrap_err().code,
        NOT_SUPPORTED
    );
    #[cfg(windows)]
    {
        // Valid but bound to a different point: refused as a binding mismatch, not
        // as an expired token. `consume()` purges expired tokens before it looks at
        // the binding, so a surviving token is proof of life at t+119 without
        // synthesising real input during a test run. Expiry itself is covered
        // platform-independently in approval.rs.
        let err = h.op.pointer_click(5, 7, "left", &id).unwrap_err();
        assert_eq!(err.code, APPROVAL_INVALID);
        assert!(!err.reason.contains("expired"), "reason: {}", err.reason);
    }

    h.clock.store(1_000_500, Ordering::SeqCst);
    let id = h.op.approve("op_pointer_click", "5,6,left").unwrap().approval_id;
    h.clock.store(1_000_500 + 121, Ordering::SeqCst);
    let err = h.op.pointer_click(5, 6, "left", &id).unwrap_err();
    assert_eq!(err.code, APPROVAL_INVALID);
    assert!(err.reason.contains("expired"));
}

#[test]
fn only_input_commands_can_be_approved() {
    let h = Harness::new("approve-scope", true);
    let err = h.op.approve("op_fs_read", "/etc/passwd").unwrap_err();
    assert_eq!(err.code, BAD_REQUEST);
    assert!(err.reason.contains("op_fs_read"));
}

// ---- audit and redaction -------------------------------------------------

#[test]
fn every_attempt_writes_exactly_one_line_with_the_documented_keys() {
    let h = Harness::new("audit-shape", true);
    write(&h.root, "a.txt", "x");
    let before = h.audit().len();
    h.op.fs_read("a.txt").unwrap();
    h.op.fs_read("../nope").unwrap_err();
    let lines = h.audit();
    assert_eq!(lines.len(), before + 2);
    for line in &lines {
        for key in ["ts", "command", "target", "decision", "reason", "result"] {
            assert!(line.get(key).is_some(), "line missing {key}: {line}");
        }
        assert!(line["decision"] == "allow" || line["decision"] == "deny");
        let ts = line["ts"].as_str().unwrap();
        assert!(ts.ends_with('Z') && ts.len() == 24, "timestamp shape: {ts}");
    }
}

#[test]
fn typed_text_never_reaches_the_audit_log() {
    let h = Harness::new("redaction", true);
    let secret = "hunter2-is-my-password";
    let id = h.op.approve("op_key_type", secret).unwrap().approval_id;
    let _ = h.op.key_type(secret, &id);
    let text = h.audit_text();
    assert!(
        !text.contains("hunter2"),
        "typed text must not be logged: {text}"
    );
    assert!(text.contains(&format!("input:{} chars", secret.len())));
    // The approval line and the attempt line both carry the redacted target.
    let lines = h.audit();
    let approve_line = lines
        .iter()
        .find(|l| l["command"] == "op_approve")
        .expect("approval audited");
    assert_eq!(
        approve_line["target"],
        Value::String(format!("input:{} chars", secret.len()))
    );
    // The token id is not the text either.
    assert!(!text.contains("hunter2"));
}

#[test]
fn file_contents_never_reach_the_audit_log() {
    let h = Harness::new("redaction-fs", true);
    write(&h.root, "secret.txt", "TOP-SECRET-BODY");
    h.op.fs_read("secret.txt").unwrap();
    assert!(!h.audit_text().contains("TOP-SECRET-BODY"));
}

#[test]
fn the_error_format_is_code_then_reason() {
    let h = Harness::new("error-format", true);
    let err = h.op.fs_read("../nope").unwrap_err();
    let text = err.to_string();
    assert!(text.starts_with(DENIED_PATH));
    assert!(text.contains(": "));
}
