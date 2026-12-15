# jarvis-operator

The native PC control surface: a small, dependency-light crate that owns every
policy, path, approval and audit rule, so all of it is testable without Tauri.

`src-tauri/src/operator.rs` is the thin `#[tauri::command]` shell over it.

## Policy file

`<app data>/operator-policy.json`, read on **every** call:

```json
{
  "consent": false,
  "roots": [],
  "commands": [],
  "windows": [],
  "allow_pointer": false,
  "allow_input": false
}
```

Those are the defaults. A missing file, a file that does not parse (including a
misspelled field), or `consent: false` makes every command return
`operator_not_consented: <reason>` and do nothing.

* `roots` are the only directories filesystem calls and process working
  directories may touch. Roots and targets are both canonicalised, so `..`,
  symlinks that resolve outside, and Windows device prefixes are refused.
* `commands` is the launch allowlist: a bare name (resolved on PATH) or an
  absolute path. Shells and script hosts are refused even if listed, and `-c` /
  `/c` arguments are refused, so no argv ever becomes a command string.
* `windows` is the list of **exact** window titles that may be focused,
  minimized or closed. A window id from `op_window_list` is accepted only if that
  window's title is in this list.

## Commands

| Command | Gate |
| --- | --- |
| `op_fs_list` | consent, path inside a root |
| `op_fs_read` | consent, inside a root, regular file, UTF-8, ≤ 1 MiB |
| `op_process_list` | consent |
| `op_process_launch` | consent, program in `commands`, not a shell, cwd inside a root |
| `op_window_list` | consent |
| `op_window_focus` | consent, exact title in `windows` |
| `op_approve` | consent, issues a one-shot token for `op_pointer_click` / `op_key_type` |
| `op_pointer_click` | `allow_pointer`, matching approval token |
| `op_key_type` | `allow_input`, approval token bound to the exact text |

Approval tokens are bound to one command and one target, are consumed on use, and
expire after 120 s. Typed text is bound by hash and is never written to the audit
log. An id is 128 bits from two independent random states plus a counter.

## Known limitation: check-then-open (TOCTOU)

`paths::resolve` canonicalises a path, checks the result is inside an allowed
root, and returns the `PathBuf`; the caller then opens it. Between those two
steps a directory component could be swapped for a symlink that points outside
the root. That is a real window, and it is not closed here.

The honest reason it is still open: closing it needs handle-relative opens
(`openat`/`O_NOFOLLOW` on Unix, `FILE_FLAG_OPEN_REPARSE_POINT` on Windows) so the
check and the open act on the same handle, which changes the crate's seam from
`PathBuf` to an opened file. It is queued, not pretended away. What the window
needs to be turned into a compromise is another process on the same machine able
to write inside an allowed root and racing the user's own click, so it is a
local-multi-process risk rather than a remote one.

## Audit

`<app data>/operator-audit.jsonl`, append-only, one JSON line per attempt:

```json
{"ts":"2026-02-01T10:00:00.000Z","command":"op_fs_read","target":"/home/me/notes.txt","decision":"allow","reason":"","result":"read 42 bytes"}
```

The log is opened *before* an action is attempted: an attempt that cannot be
audited does not happen. File contents and typed text never appear in it; typed
text is recorded as `input:<n> chars`. Writes take a process-wide lock, so two
overlapping tool calls cannot interleave a line; the app is single-instance, and
a second process writing the same file is out of scope (and would need `flock`).

## Platform

Filesystem, process and audit work on Linux and Windows. Window, pointer and
keyboard control are Windows-only; elsewhere they return
`operator_not_supported: …Windows-only…` after the policy gates have run. Clock
and byte reader are injectable, which is how approval expiry and "a denied path
is never opened" are tested.

```sh
cargo test --offline --manifest-path crates/jarvis-operator/Cargo.toml
cargo check --offline --target x86_64-pc-windows-msvc \
  --manifest-path crates/jarvis-operator/Cargo.toml
```
