//! Path confinement.
//!
//! Everything here is "resolve first, decide second": the root and the target
//! are both canonicalised, so `..`, symlinks and Windows prefixes cannot sneak
//! a path outside an allowed root. A path that fails a check is never opened;
//! see `files.rs` for the injected-reader test that proves it.

use std::path::{Component, Path, PathBuf, Prefix};

use crate::OpError;

/// Canonicalise the policy roots. Roots that do not exist, are not absolute or
/// cannot be resolved are dropped: a broken root narrows access, never widens
/// it. An empty result means every filesystem call is denied.
pub fn canonical_roots(raw: &[String]) -> Vec<PathBuf> {
    let mut out = Vec::new();
    for r in raw {
        let p = Path::new(r);
        if r.trim().is_empty() || !p.is_absolute() {
            continue;
        }
        if let Ok(c) = std::fs::canonicalize(p) {
            if !out.contains(&c) {
                out.push(c);
            }
        }
    }
    out
}

/// Is this a namespace a normal filesystem path can live in?
///
/// `C:\...` and the verbatim disk form `\\?\C:\...` are both ordinary absolute
/// paths - `std::fs::canonicalize` returns the verbatim form on Windows, so denying
/// it denies every absolute path the app itself just produced. That is what failed
/// four tests in Windows run 49035467715: every absolute path hit the "device or
/// verbatim prefix" arm before it was ever resolved.
///
/// A UNC share is a filesystem path too, and the canonical form of one is
/// `VerbatimUNC`. The device namespace is not: `\\.\COM1`, `\\.\pipe\...` and
/// `\\?\GLOBALROOT\...` reach hardware and pipes, not files, and they are what
/// made a canonical checks-before-open rule bypassable. Those stay denied.
fn filesystem_prefix(prefix: Prefix<'_>) -> bool {
    matches!(
        prefix,
        Prefix::Disk(_) | Prefix::VerbatimDisk(_) | Prefix::UNC(_, _) | Prefix::VerbatimUNC(_, _)
    )
}

fn check_shape(input: &str) -> Result<&Path, OpError> {
    if input.trim().is_empty() {
        return Err(OpError::bad_request("path is empty"));
    }
    if input.contains('\0') {
        return Err(OpError::bad_request("path contains a NUL byte"));
    }
    let p = Path::new(input);
    for c in p.components() {
        match c {
            Component::ParentDir => {
                return Err(OpError::denied_path(
                    "path must not contain a '..' component",
                ))
            }
            // `C:\...`, `\\?\C:\...` and UNC shares are filesystem paths and are
            // resolved (and root-checked) like any other. A device namespace is not.
            Component::Prefix(prefix) if !filesystem_prefix(prefix.kind()) => {
                return Err(OpError::denied_path(
                    "path must not use a Windows device namespace such as \\.\\pipe or \\?\\GLOBALROOT",
                ))
            }
            _ => {}
        }
    }
    Ok(p)
}

/// Resolve `input` to a canonical path inside one of `roots`.
///
/// Relative input is tried against each root in policy order. Absolute input
/// must already resolve inside a root. Anything else is `operator_denied_path`.
pub fn resolve(roots: &[PathBuf], input: &str) -> Result<PathBuf, OpError> {
    let p = check_shape(input)?;
    if roots.is_empty() {
        return Err(OpError::denied_path(
            "operator policy has no usable root, so no path is allowed",
        ));
    }

    let absolute = p.is_absolute();
    let candidates: Vec<(Option<&PathBuf>, PathBuf)> = if absolute {
        vec![(None, p.to_path_buf())]
    } else {
        roots.iter().map(|r| (Some(r), r.join(p))).collect()
    };

    let mut saw_outside = false;
    let mut last_err: Option<std::io::Error> = None;
    for (root, candidate) in candidates {
        let canon = match std::fs::canonicalize(&candidate) {
            Ok(c) => c,
            Err(e) => {
                last_err = Some(e);
                continue;
            }
        };
        let inside = match root {
            Some(root) => canon.starts_with(root),
            // Absolute input: it only has to be inside *some* root.
            None => roots.iter().any(|r| canon.starts_with(r)),
        };
        if inside {
            return Ok(canon);
        }
        saw_outside = true;
    }

    if saw_outside {
        return Err(OpError::denied_path(format!(
            "path resolves outside every allowed root: {input}"
        )));
    }
    let detail = last_err
        .map(|e| e.to_string())
        .unwrap_or_else(|| "no such path".to_string());
    Err(OpError::io(format!("path does not resolve: {input}: {detail}")))
}

/// Display a canonical path for an audit line or a result payload.
pub fn display(p: &Path) -> String {
    p.to_string_lossy().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn scratch(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "jop-paths-{tag}-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::canonicalize(&dir).unwrap()
    }

    #[test]
    fn relative_and_absolute_inside_a_root_resolve() {
        let dir = scratch("inside");
        fs::write(dir.join("a.txt"), "hi").unwrap();
        let roots = canonical_roots(&[dir.to_string_lossy().to_string()]);
        assert_eq!(roots.len(), 1);
        let rel = resolve(&roots, "a.txt").unwrap();
        assert_eq!(rel, dir.join("a.txt"));
        let abs = resolve(&roots, &dir.join("a.txt").to_string_lossy()).unwrap();
        assert_eq!(abs, rel);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn dotdot_traversal_is_denied_even_if_it_would_land_inside() {
        let dir = scratch("dotdot");
        fs::create_dir_all(dir.join("sub")).unwrap();
        fs::write(dir.join("a.txt"), "hi").unwrap();
        let roots = canonical_roots(&[dir.to_string_lossy().to_string()]);
        let err = resolve(&roots, "sub/../a.txt").unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
        assert!(err.reason.contains("'..'"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn absolute_path_outside_the_root_is_denied() {
        let inside = scratch("abs-in");
        let outside = scratch("abs-out");
        fs::write(outside.join("secret.txt"), "nope").unwrap();
        let roots = canonical_roots(&[inside.to_string_lossy().to_string()]);
        let err = resolve(&roots, &outside.join("secret.txt").to_string_lossy()).unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
        assert!(err.reason.contains("outside every allowed root"));
        let _ = fs::remove_dir_all(&inside);
        let _ = fs::remove_dir_all(&outside);
    }

    #[cfg(unix)]
    #[test]
    fn symlink_that_resolves_outside_the_root_is_denied() {
        let inside = scratch("sym-in");
        let outside = scratch("sym-out");
        fs::write(outside.join("secret.txt"), "nope").unwrap();
        std::os::unix::fs::symlink(outside.join("secret.txt"), inside.join("link.txt")).unwrap();
        std::os::unix::fs::symlink(&outside, inside.join("linkdir")).unwrap();
        let roots = canonical_roots(&[inside.to_string_lossy().to_string()]);
        let err = resolve(&roots, "link.txt").unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
        let err = resolve(&roots, "linkdir/secret.txt").unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
        let _ = fs::remove_dir_all(&inside);
        let _ = fs::remove_dir_all(&outside);
    }

    #[cfg(unix)]
    #[test]
    fn symlink_that_stays_inside_the_root_is_allowed() {
        let inside = scratch("sym-ok");
        fs::write(inside.join("a.txt"), "hi").unwrap();
        std::os::unix::fs::symlink(inside.join("a.txt"), inside.join("link.txt")).unwrap();
        let roots = canonical_roots(&[inside.to_string_lossy().to_string()]);
        let p = resolve(&roots, "link.txt").unwrap();
        assert!(p.starts_with(&inside));
        let _ = fs::remove_dir_all(&inside);
    }

    #[test]
    fn no_roots_means_no_paths() {
        let err = resolve(&[], "/etc/hostname").unwrap_err();
        assert_eq!(err.code, crate::DENIED_PATH);
        assert!(err.reason.contains("no usable root"));
    }

    #[test]
    fn missing_path_reports_io_not_a_permission() {
        let dir = scratch("missing");
        let roots = canonical_roots(&[dir.to_string_lossy().to_string()]);
        let err = resolve(&roots, "nope.txt").unwrap_err();
        assert_eq!(err.code, crate::IO);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_relative_root_is_ignored_rather_than_resolved_against_cwd() {
        let roots = canonical_roots(&["relative/root".to_string()]);
        assert!(roots.is_empty());
    }

    /// The Windows decision, pinned on every host.
    ///
    /// These variants can be built anywhere, so a Linux checkout proves the rule the
    /// Windows runner depends on. Before the fix every one of them was denied and four
    /// Windows tests failed; the exception for a plain drive letter is the fix.
    #[test]
    fn only_device_namespaces_are_refused_by_prefix() {
        let share = std::ffi::OsStr::new("server");
        let name = std::ffi::OsStr::new("share");
        let device = std::ffi::OsStr::new("GLOBALROOT");
        assert!(filesystem_prefix(Prefix::Disk(b'C')));
        assert!(filesystem_prefix(Prefix::VerbatimDisk(b'C')));
        assert!(filesystem_prefix(Prefix::UNC(share, name)));
        assert!(filesystem_prefix(Prefix::VerbatimUNC(share, name)));
        assert!(!filesystem_prefix(Prefix::DeviceNS(std::ffi::OsStr::new("pipe"))));
        assert!(!filesystem_prefix(Prefix::Verbatim(device)));
    }
}
