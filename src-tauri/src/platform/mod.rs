//! Platform capabilities — the seam between the portable core and the OS.
//!
//! The desktop app assumes a POSIX home directory, a `PATH`, and child
//! processes. Those assumptions break on iOS in three different ways:
//!
//! 1. A **sandboxed** iOS app sees only its own container as "home" and
//!    cannot stat paths outside it, spawn processes, or see `/var/jb`.
//! 2. A **jailbroken, unsandboxed** app (the Dopamine / dopamine-roothide
//!    `.deb` form, iOS 15–16.x) runs as the `mobile` user with the real
//!    home at `/var/mobile`, a rootless bootstrap under `/var/jb`
//!    (roothide randomizes that prefix), and Procursus binaries in
//!    `<bootstrap>/usr/bin`.
//! 3. Desktop (macOS/Linux/Windows) behaves as it always has.
//!
//! [`DeviceInfo::detect`] reports which world we are in; the
//! [`real_home_dir`] / [`binary_dirs`] / [`resolve_binary`] helpers are
//! what the agent tool executor (and later, the iOS install layer) use
//! instead of reaching for `dirs::home_dir()` or `$PATH` directly.
//!
//! Jailbreak detection is intentionally best-effort: it can only see the
//! marker paths when the process is *not* sandboxed, which is exactly
//! the population that can act on the answer. A sandboxed build reports
//! "not jailbroken" and the agent simply runs without shell access.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// Marker paths whose presence identifies a jailbroken bootstrap.
/// Order matters only for the reported `kind`: roothide and rootless
/// are both Dopamine-family bootstraps on iOS 16.x.
const JAILBREAK_MARKERS: &[(&str, &str)] = &[
    ("/.roothide", "roothide"),
    ("/var/jb", "rootless"),
    ("/Library/MobileSubstrate/MobileSubstrate.dylib", "rootful"),
    ("/Applications/Sileo.app", "rootful"),
    ("/var/jb/Applications/Sileo.app", "rootless"),
];

/// Everything the UI / agent layer needs to know about the host device.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeviceInfo {
    /// `std::env::consts::OS` — "macos", "linux", "windows", "ios", ...
    pub target_os: String,
    /// A jailbreak bootstrap appears visible to this process.
    pub is_jailbroken: bool,
    /// Bootstrap flavour when detected: "roothide" | "rootless" | "rootful".
    pub jailbreak_kind: Option<String>,
    /// A `sh` binary is resolvable in [`binary_dirs`] — the agent's
    /// `run_command` tool is enabled only when this is true.
    pub shell_available: bool,
    /// Directories searched for tool binaries, in order.
    pub binary_dirs: Vec<PathBuf>,
    /// The home directory tools should resolve `~/...` against: the real
    /// `/var/mobile` on a jailbroken iOS build, the OS home elsewhere.
    pub real_home: Option<PathBuf>,
}

impl DeviceInfo {
    #[must_use]
    pub fn detect() -> Self {
        let jb_kind = jailbreak_kind();
        let dirs = binary_dirs();
        DeviceInfo {
            target_os: std::env::consts::OS.to_string(),
            is_jailbroken: jb_kind.is_some(),
            jailbreak_kind: jb_kind,
            shell_available: resolve_binary("sh").is_some(),
            binary_dirs: dirs,
            real_home: real_home_dir(),
        }
    }
}

/// Detect a jailbreak bootstrap flavour from its on-disk markers.
#[must_use]
pub fn jailbreak_kind() -> Option<String> {
    JAILBREAK_MARKERS
        .iter()
        .find(|(path, _)| Path::new(path).exists())
        .map(|(_, kind)| (*kind).to_string())
}

/// True when running on iOS with a visible jailbreak bootstrap.
#[must_use]
pub fn is_jailbroken_ios() -> bool {
    cfg!(target_os = "ios") && jailbreak_kind().is_some()
}

/// The home directory agent file tools should treat as `~`.
///
/// - Jailbroken iOS (unsandboxed `.deb`): the real `/var/mobile`.
/// - Everything else: `dirs::home_dir()` (on sandboxed iOS this is the
///   app container, which is the only home the process may touch).
#[must_use]
pub fn real_home_dir() -> Option<PathBuf> {
    #[cfg(target_os = "ios")]
    {
        if is_jailbroken_ios() {
            let mobile = PathBuf::from("/var/mobile");
            if mobile.exists() {
                return Some(mobile);
            }
        }
    }
    dirs::home_dir()
}

/// Ordered directories searched for executable tool binaries.
///
/// - iOS: Procursus locations for rootless/roothide bootstraps first,
///   then the stock system dirs (stock dirs only ever hit on
///   jailbroken builds — a sandboxed app cannot execute them anyway).
/// - Desktop: the process `PATH`.
#[must_use]
pub fn binary_dirs() -> Vec<PathBuf> {
    #[cfg(target_os = "ios")]
    {
        let mut dirs: Vec<PathBuf> = [
            "/var/jb/usr/local/bin",
            "/var/jb/usr/bin",
            "/var/jb/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        .iter()
        .map(PathBuf::from)
        .collect();
        // Roothide randomizes the bootstrap prefix; the randomized
        // prefix is discoverable via any resolved symlink under
        // `/var/jb`'s roothide counterpart. When `/var/jb` is a
        // symlink (rootless via roothide compat), canonicalizing it
        // reveals the real prefix.
        if let Ok(real) = Path::new("/var/jb").canonicalize() {
            for tail in ["usr/local/bin", "usr/bin", "bin"] {
                let candidate = real.join(tail);
                if candidate.exists() && !dirs.contains(&candidate) {
                    dirs.insert(0, candidate);
                }
            }
        }
        dirs.retain(|d| d.exists());
        if !dirs.is_empty() {
            return dirs;
        }
    }
    match std::env::var_os("PATH") {
        Some(path) => std::env::split_paths(&path).collect(),
        None => Vec::new(),
    }
}

/// A tool name must be a bare binary name — no path separators, no
/// `.`/`..`, never empty. The agent's `run_command` tool contract:
/// the model names a program, we resolve it against known dirs;
/// it never supplies a path of its own.
pub fn is_bare_binary_name(name: &str) -> bool {
    !name.is_empty()
        && name != "."
        && name != ".."
        && !name.contains('/')
        && !name.contains('\\')
        && !name.contains('\0')
}

/// Find `name` (bare) inside `dirs`. On Unix the entry must also have
/// an execute bit; elsewhere existence as a file is enough.
#[must_use]
pub fn resolve_binary_in(name: &str, dirs: &[PathBuf]) -> Option<PathBuf> {
    if !is_bare_binary_name(name) {
        return None;
    }
    dirs.iter().map(|d| d.join(name)).find(|candidate| {
        if !candidate.is_file() {
            return false;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            candidate
                .metadata()
                .map(|m| m.permissions().mode() & 0o111 != 0)
                .unwrap_or(false)
        }
        #[cfg(not(unix))]
        {
            true
        }
    })
}

/// Resolve a bare binary name in the platform [`binary_dirs`].
#[must_use]
pub fn resolve_binary(name: &str) -> Option<PathBuf> {
    resolve_binary_in(name, &binary_dirs())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bare_names_only() {
        assert!(is_bare_binary_name("sh"));
        assert!(is_bare_binary_name("git"));
        assert!(!is_bare_binary_name(""));
        assert!(!is_bare_binary_name("."));
        assert!(!is_bare_binary_name(".."));
        assert!(!is_bare_binary_name("/bin/sh"));
        assert!(!is_bare_binary_name("../sh"));
        assert!(!is_bare_binary_name("a/b"));
        assert!(!is_bare_binary_name("a\\b"));
    }

    #[test]
    fn resolve_finds_executable_in_dirs() {
        let dir = tempfile::tempdir().expect("tempdir");
        let bin = dir.path().join("mytool");
        std::fs::write(&bin, b"#!/bin/sh\n").expect("write stub");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mut perms = std::fs::metadata(&bin).expect("meta").permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&bin, perms).expect("chmod");
        }
        assert_eq!(
            resolve_binary_in("mytool", &[dir.path().to_path_buf()]),
            Some(bin)
        );
        // Path-shaped names never resolve, even if the file exists.
        assert_eq!(resolve_binary_in("a/mytool", &[dir.path().to_path_buf()]), None);
        // Missing name → None.
        assert_eq!(resolve_binary_in("nope", &[dir.path().to_path_buf()]), None);
    }

    #[test]
    fn detect_is_total() {
        // detect() must never panic on any platform, including CI hosts
        // that happen to have a stray /var/jb.
        let info = DeviceInfo::detect();
        assert!(!info.target_os.is_empty());
        if info.is_jailbroken {
            assert!(info.jailbreak_kind.is_some());
        }
    }
}
