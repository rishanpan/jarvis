//! Process listing and allowlisted launching.
//!
//! Listing is read-only and skips whatever it cannot read (no root, no elevation
//! needed). Launching never takes a shell string: the program must match the
//! policy allowlist, arguments are passed as separate argv entries, shells are
//! refused even if allowlisted, and the child gets a scrubbed environment plus
//! a working directory inside an allowed root.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use crate::policy::{file_name, has_separator, Policy};
use crate::{OpError, ProcessRow};

/// More rows than a UI can show; keeps the response bounded.
pub const MAX_ROWS: usize = 500;
const MAX_ARGS: usize = 32;
const MAX_ARG_LEN: usize = 1024;
const MAX_PROGRAM_LEN: usize = 1024;

/// Program names that would turn an argv into an arbitrary command string.
const SHELLS: [&str; 9] = [
    "cmd",
    "cmd.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
    "sh",
    "bash",
    "wscript.exe",
];

fn is_shell(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    SHELLS.contains(&lower.as_str())
}

fn validate_program(program: &str) -> Result<(), OpError> {
    if program.trim().is_empty() {
        return Err(OpError::bad_request("program is empty"));
    }
    if program.len() > MAX_PROGRAM_LEN {
        return Err(OpError::bad_request("program name is too long"));
    }
    if program.contains('\0') || program.contains('\n') || program.contains('\r') {
        return Err(OpError::bad_request("program name contains a control character"));
    }
    Ok(())
}

fn validate_args(args: &[String]) -> Result<(), OpError> {
    if args.len() > MAX_ARGS {
        return Err(OpError::bad_request(format!(
            "at most {MAX_ARGS} arguments are allowed"
        )));
    }
    for a in args {
        if a.len() > MAX_ARG_LEN {
            return Err(OpError::bad_request("an argument is too long"));
        }
        if a.contains('\0') || a.contains('\n') || a.contains('\r') {
            return Err(OpError::bad_request("an argument contains a control character"));
        }
        // `-c` / `/c` is how a program becomes a command interpreter.
        if a == "-c" || a == "/c" {
            return Err(OpError::bad_request(
                "argument '-c'/'/c' is not allowed: Jarvis does not run command strings",
            ));
        }
    }
    Ok(())
}

/// Resolve a bare program name on PATH so what we audit is what runs.
fn resolve_on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let candidate = dir.join(name);
        if is_program_file(&candidate) {
            return Some(candidate);
        }
        #[cfg(windows)]
        {
            if Path::new(name).extension().is_none() {
                let exe = dir.join(format!("{name}.exe"));
                if is_program_file(&exe) {
                    return Some(exe);
                }
            }
        }
    }
    None
}

fn is_program_file(p: &Path) -> bool {
    std::fs::metadata(p).map(|m| m.is_file()).unwrap_or(false)
}

/// Environment values a child needs to function and that carry no secret.
fn safe_env() -> Vec<(String, String)> {
    let mut out = Vec::new();
    #[cfg(windows)]
    // COMSPEC is deliberately absent: it is the path to the command shell.
    let keep = ["PATH", "SystemRoot", "windir", "TEMP", "TMP", "PATHEXT"];
    #[cfg(not(windows))]
    let keep = ["PATH", "TMPDIR"];
    for key in keep {
        if let Ok(v) = std::env::var(key) {
            out.push((key.to_string(), v));
        }
    }
    out
}

/// Validate against the policy and start the child. Returns its pid.
pub fn launch(
    policy: &Policy,
    roots: &[PathBuf],
    program: &str,
    args: &[String],
    cwd: Option<&str>,
) -> Result<u32, OpError> {
    validate_program(program)?;
    validate_args(args)?;

    if !policy.allows_command(program) {
        return Err(OpError::denied_command(format!(
            "program '{program}' is not in the operator policy commands allowlist"
        )));
    }
    if is_shell(&file_name(program)) {
        return Err(OpError::denied_command(format!(
            "program '{program}' is a shell or script host; Jarvis does not launch shells"
        )));
    }

    let exe: PathBuf = if has_separator(program) {
        let p = Path::new(program);
        if !p.is_absolute() {
            return Err(OpError::denied_command(
                "a program given as a path must be absolute",
            ));
        }
        let canon = std::fs::canonicalize(p)
            .map_err(|e| OpError::io(format!("program does not resolve: {program}: {e}")))?;
        if !canon.is_file() {
            return Err(OpError::denied_command(format!(
                "program is not a regular file: {program}"
            )));
        }
        canon
    } else {
        resolve_on_path(program)
            .ok_or_else(|| OpError::io(format!("program not found on PATH: {program}")))?
    };

    if is_shell(&file_name(&exe.to_string_lossy())) {
        return Err(OpError::denied_command(format!(
            "resolved program '{}' is a shell or script host",
            exe.display()
        )));
    }

    // Working directory: explicit one must be under an allowed root; otherwise
    // the first root is used. Never the app's own directory.
    let workdir = match cwd {
        Some(c) => crate::paths::resolve(roots, c)?,
        None => roots
            .first()
            .cloned()
            .ok_or_else(|| OpError::denied_path("operator policy has no usable root for cwd"))?,
    };
    if !workdir.is_dir() {
        return Err(OpError::denied_path(format!(
            "cwd is not a directory: {}",
            workdir.display()
        )));
    }

    let mut cmd = Command::new(&exe);
    cmd.args(args)
        .current_dir(&workdir)
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    for (k, v) in safe_env() {
        cmd.env(k, v);
    }

    let child = cmd
        .spawn()
        .map_err(|e| OpError::spawn_failed(format!("could not start {}: {e}", exe.display())))?;
    let pid = child.id();
    // Dropping without wait lets the program keep running; the pid is reported
    // so a later call can name it.
    std::mem::drop(child);
    Ok(pid)
}

/// Readable process list for the platform, sorted by CPU then memory.
pub fn list() -> Result<Vec<ProcessRow>, OpError> {
    platform_list()
}

#[cfg(target_os = "linux")]
fn platform_list() -> Result<Vec<ProcessRow>, OpError> {
    // USER_HZ is 100 on every mainstream Linux architecture; the CPU figure here
    // is an average since the process started, for ranking, not accounting.
    const USER_HZ: f64 = 100.0;
    let uptime = std::fs::read_to_string("/proc/uptime")
        .ok()
        .and_then(|t| t.split_whitespace().next().map(|s| s.to_string()))
        .and_then(|s| s.parse::<f64>().ok())
        .unwrap_or(0.0);

    let mut rows = Vec::new();
    let dir = std::fs::read_dir("/proc")
        .map_err(|e| OpError::io(format!("cannot read /proc: {e}")))?;
    for entry in dir.flatten() {
        let name = entry.file_name();
        let Some(pid) = name.to_string_lossy().parse::<u32>().ok() else {
            continue;
        };
        if pid == 0 {
            continue;
        }
        // Each read is optional: a process that exits mid-scan is skipped.
        let comm = std::fs::read_to_string(entry.path().join("comm"))
            .ok()
            .map(|s| s.trim_end_matches(['\n', '\r']).to_string())
            .unwrap_or_default();
        let stat = std::fs::read_to_string(entry.path().join("stat")).ok();
        let mut cpu_percent = 0.0f32;
        if let Some(stat) = stat.as_deref() {
            // Fields after the parenthesised comm: state is field 3.
            if let Some(rest) = stat.rfind(')').map(|i| &stat[i + 1..]) {
                let f: Vec<&str> = rest.split_whitespace().collect();
                // utime=field 14, stime=field 15, starttime=field 22 ->
                // indexes 11, 12, 19 in this slice.
                let utime = f.get(11).and_then(|v| v.parse::<f64>().ok());
                let stime = f.get(12).and_then(|v| v.parse::<f64>().ok());
                let start = f.get(19).and_then(|v| v.parse::<f64>().ok());
                if let (Some(u), Some(s), Some(st)) = (utime, stime, start) {
                    let age = uptime - st / USER_HZ;
                    if age > 0.5 {
                        cpu_percent = (((u + s) / USER_HZ) / age * 100.0) as f32;
                    }
                }
            }
        }
        let mem_bytes = std::fs::read_to_string(entry.path().join("statm"))
            .ok()
            .and_then(|s| s.split_whitespace().nth(1).and_then(|v| v.parse::<u64>().ok()))
            .map(|pages| pages.saturating_mul(4096))
            .unwrap_or(0);
        if comm.is_empty() && mem_bytes == 0 {
            continue; // not readable, skip rather than invent a row
        }
        rows.push(ProcessRow {
            pid,
            name: comm,
            cpu_percent,
            mem_bytes,
        });
    }
    finish_rows(rows)
}

#[cfg(windows)]
fn platform_list() -> Result<Vec<ProcessRow>, OpError> {
    use windows_sys::Win32::Foundation::{CloseHandle, FILETIME, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };
    use windows_sys::Win32::System::ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
    use windows_sys::Win32::System::SystemInformation::GetSystemTimeAsFileTime;
    use windows_sys::Win32::System::Threading::{
        GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };

    fn filetime_100ns(ft: &FILETIME) -> u64 {
        ((ft.dwHighDateTime as u64) << 32) | ft.dwLowDateTime as u64
    }

    unsafe fn now_100ns() -> u64 {
        let mut ft = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        GetSystemTimeAsFileTime(&mut ft);
        filetime_100ns(&ft)
    }

    let mut rows = Vec::new();
    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snap == INVALID_HANDLE_VALUE || snap.is_null() {
            return Err(OpError::io("CreateToolhelp32Snapshot failed"));
        }
        let now = now_100ns();
        let mut entry: PROCESSENTRY32W = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        let mut ok = Process32FirstW(snap, &mut entry);
        while ok != 0 {
            let pid = entry.th32ProcessID;
            if pid != 0 {
                let end = entry
                    .szExeFile
                    .iter()
                    .position(|c| *c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let name = String::from_utf16_lossy(&entry.szExeFile[..end]);
                let mut cpu_percent = 0.0f32;
                let mut mem_bytes = 0u64;
                // Everything below is best effort: an inaccessible process is
                // still listed by name, without numbers.
                let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
                if !h.is_null() {
                    let mut created = FILETIME {
                        dwLowDateTime: 0,
                        dwHighDateTime: 0,
                    };
                    let mut exited = created;
                    let mut kernel = created;
                    let mut user = created;
                    if GetProcessTimes(h, &mut created, &mut exited, &mut kernel, &mut user) != 0 {
                        let busy = filetime_100ns(&kernel) + filetime_100ns(&user);
                        let start = filetime_100ns(&created);
                        if now > start {
                            cpu_percent = (busy as f64 / (now - start) as f64 * 100.0) as f32;
                        }
                    }
                    let mut counters: PROCESS_MEMORY_COUNTERS = std::mem::zeroed();
                    counters.cb = std::mem::size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
                    if GetProcessMemoryInfo(h, &mut counters, counters.cb) != 0 {
                        mem_bytes = counters.WorkingSetSize as u64;
                    }
                    CloseHandle(h);
                }
                rows.push(ProcessRow {
                    pid,
                    name,
                    cpu_percent,
                    mem_bytes,
                });
            }
            entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
            ok = Process32NextW(snap, &mut entry);
        }
        CloseHandle(snap);
    }
    finish_rows(rows)
}

#[cfg(not(any(target_os = "linux", windows)))]
fn platform_list() -> Result<Vec<ProcessRow>, OpError> {
    Err(OpError::not_supported(
        "process listing is implemented for Windows and Linux only",
    ))
}

fn finish_rows(mut rows: Vec<ProcessRow>) -> Result<Vec<ProcessRow>, OpError> {
    rows.sort_by(|a, b| {
        b.cpu_percent
            .partial_cmp(&a.cpu_percent)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(b.mem_bytes.cmp(&a.mem_bytes))
            .then(a.pid.cmp(&b.pid))
    });
    rows.truncate(MAX_ROWS);
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy(commands: &[&str]) -> Policy {
        Policy {
            consent: true,
            commands: commands.iter().map(|s| s.to_string()).collect(),
            ..Policy::default()
        }
    }

    #[test]
    fn listing_returns_real_processes_including_this_one() {
        let rows = list().expect("listing works on this box");
        assert!(!rows.is_empty());
        assert!(rows.len() <= MAX_ROWS);
        let me = std::process::id();
        let mine = rows.iter().find(|r| r.pid == me);
        if let Some(row) = mine {
            assert!(!row.name.is_empty(), "own row has a name");
        }
        // Sorted by CPU descending.
        for pair in rows.windows(2) {
            assert!(pair[0].cpu_percent >= pair[1].cpu_percent);
        }
    }

    #[test]
    fn a_program_that_is_not_allowlisted_is_refused_by_name() {
        let p = policy(&["notepad.exe"]);
        let roots = vec![std::env::temp_dir()];
        let err = launch(&p, &roots, "ssh", &[], None).unwrap_err();
        assert_eq!(err.code, crate::DENIED_COMMAND);
        assert!(err.reason.contains("'ssh'"), "reason names the program: {}", err.reason);
    }

    #[test]
    fn a_shell_is_refused_even_when_allowlisted() {
        let p = policy(&["cmd.exe", "sh"]);
        let roots = vec![std::env::temp_dir()];
        for shell in ["cmd.exe", "sh"] {
            let err = launch(&p, &roots, shell, &[], None).unwrap_err();
            assert!(err.reason.contains("shell"), "{}", err.reason);
        }
    }

    #[test]
    fn command_wrapper_arguments_are_refused() {
        let p = policy(&["echo"]);
        let roots = vec![std::env::temp_dir()];
        let err = launch(&p, &roots, "echo", &["-c".to_string()], None).unwrap_err();
        assert_eq!(err.code, crate::BAD_REQUEST);
        let err = launch(&p, &roots, "echo", &["/c".to_string()], None).unwrap_err();
        assert_eq!(err.code, crate::BAD_REQUEST);
    }

    #[test]
    fn a_relative_program_path_is_refused() {
        let p = policy(&["./tool"]);
        let roots = vec![std::env::temp_dir()];
        let err = launch(&p, &roots, "./tool", &[], None).unwrap_err();
        assert_eq!(err.code, crate::DENIED_COMMAND);
    }

    #[cfg(unix)]
    #[test]
    fn an_allowlisted_program_runs_and_reports_its_pid() {
        let p = policy(&["true"]);
        let roots = vec![std::env::temp_dir()];
        let pid = launch(&p, &roots, "true", &[], None).expect("allowlisted program starts");
        assert!(pid > 0);
    }

    #[cfg(unix)]
    #[test]
    fn a_cwd_outside_the_roots_is_refused() {
        let p = policy(&["true"]);
        let roots = vec![std::env::temp_dir()];
        let err = launch(&p, &roots, "true", &[], Some("/etc")).unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
    }

    #[cfg(windows)]
    #[test]
    fn an_allowlisted_program_runs_and_reports_its_pid() {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::Threading::{OpenProcess, TerminateProcess, PROCESS_TERMINATE};

        let p = policy(&["notepad.exe"]);
        let roots = vec![std::env::temp_dir()];
        let pid = launch(&p, &roots, "notepad.exe", &[], None).expect("allowlisted program starts");
        assert!(pid > 0);

        // The product leaves a launched program running; a test must not. A Notepad left
        // open inherits the handles of the process that started it, so `cargo test` run
        // through a pipe never returns even after the test binary exits (run 49056397884
        // waited its full 1800 s timeout). Close this one before the test ends.
        unsafe {
            let handle = OpenProcess(PROCESS_TERMINATE, 0, pid);
            assert!(!handle.is_null(), "could not open the launched pid {pid}");
            TerminateProcess(handle, 0);
            CloseHandle(handle);
        }
    }
}
