//! One home-directory rule for the whole workspace: the shell (:3000) and the
//! shim's `--pidfile ~/...` default must resolve `~` exactly like the backend
//! (:9000) does, per OS.
//!
//! The rule is Python's `expanduser`, which is **different on each platform**,
//! and that divergence is the bug class this module exists to kill: a shell that
//! reads `$HOME` on Windows (where git-bash leftovers put one routinely) looks in
//! a folder the backend never opens, and answers "logs don't exist" or writes its
//! pidfile somewhere the stopper will not find.
//!
//! * posixpath.expanduser: `$HOME`, else `pwd.getpwuid(os.getuid()).pw_dir`.
//!   The passwd lookup is deliberately not replicated — a home the shell cannot
//!   see makes it relay instead of guessing, and the backend answers.
//! * ntpath.expanduser: `%USERPROFILE%`, else `%HOMEDRIVE%`+`%HOMEPATH%`, else no
//!   expansion at all. **HOME is not part of the Windows rule.**
//!
//! Empty values count as absent, a deliberate divergence: Python treats a
//! present-but-empty `USERPROFILE` as an empty string and glues the rest of the
//! path onto it ("/radiance/models"); the shell would rather relay than
//! reproduce that. Nothing real sets it empty.

use std::ffi::OsString;
use std::path::PathBuf;

/// Which expanduser's rules to follow. A parameter rather than a cfg block so
/// both rules are unit-testable on either OS — the divergence IS the bug.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum HomeRule {
    Posix,
    Nt,
}

/// The rule this process is under.
pub const CURRENT: HomeRule = if cfg!(windows) {
    HomeRule::Nt
} else {
    HomeRule::Posix
};

pub fn home_dir() -> Option<PathBuf> {
    home_from_env(CURRENT, |k| std::env::var_os(k))
}

pub fn home_from_env(
    rule: HomeRule,
    get: impl Fn(&str) -> Option<OsString>,
) -> Option<PathBuf> {
    let non_empty = |k: &str| get(k).filter(|v| !v.is_empty()).map(PathBuf::from);
    match rule {
        HomeRule::Posix => non_empty("HOME"),
        HomeRule::Nt => {
            if let Some(p) = non_empty("USERPROFILE") {
                return Some(p);
            }
            // ntpath.join(HOMEDRIVE, HOMEPATH). HOMEPATH always begins with a
            // separator, so the join is a concatenation, and it has to be built
            // with OsString: PathBuf::join uses the HOST's separator rules, which
            // on Linux would insert a '/' in front of '\Users\j'.
            let homepath = non_empty("HOMEPATH")?;
            let mut s = OsString::new();
            if let Some(drive) = get("HOMEDRIVE") {
                s.push(drive); // missing OR empty HOMEDRIVE is '' in Python
            }
            s.push(homepath);
            Some(PathBuf::from(s))
        }
    }
}

/// `os.path.expanduser(path)` for a path starting with `~`.
///
/// Both implementations end with a concatenation, not a join, and they differ in
/// one detail worth getting right: posixpath strips the separator off the end of
/// the home first (`userhome.rstrip('/') + path[i:]`), ntpath does not. When no
/// home resolves, both return the path unchanged — a literal `~/...`, which for
/// the shim's pidfile means a relative path next to the CWD, exactly what the
/// Python shim does.
pub fn expand_user(path: &str) -> String {
    expand_user_with(CURRENT, |k| std::env::var_os(k), path)
}

pub fn expand_user_with(
    rule: HomeRule,
    get: impl Fn(&str) -> Option<OsString>,
    path: &str,
) -> String {
    if !path.starts_with('~') {
        return path.to_string();
    }
    // ntpath scans for either separator; posixpath for '/'. On this workspace's
    // inputs ('~/x') both stop at index 1, and '~user' forms — which neither the
    // backend nor the shim ever passes — are left alone like posixpath's
    // failed pwd lookup does.
    let sep_at = path[1..].find(['/', '\\']);
    let i = match sep_at {
        Some(k) => k + 1,
        None => path.len(),
    };
    if i != 1 {
        return path.to_string(); // ~user: not a construct the manager uses
    }
    let Some(home) = home_from_env(rule, get) else {
        return path.to_string();
    };
    let mut s = OsString::from(home);
    if rule == HomeRule::Posix {
        // posixpath: userhome.rstrip('/') — no doubled separator for HOME='/x/'.
        // Byte-level, because a home path is not required to be UTF-8.
        #[cfg(unix)]
        {
            let mut bytes = std::os::unix::ffi::OsStringExt::into_vec(s);
            while bytes.last() == Some(&b'/') {
                bytes.pop();
            }
            s = std::os::unix::ffi::OsStringExt::from_vec(bytes);
        }
        #[cfg(not(unix))]
        {
            // The Posix rule only runs here under test (a Windows host is always
            // Nt), so a lossy round-trip is acceptable — with a non-UTF-8 home it
            // would be wrong, and nothing on Windows can have one.
            let mut t = s.to_string_lossy().into_owned();
            while t.ends_with('/') {
                t.pop();
            }
            s = OsString::from(t);
        }
    }
    // PathBuf::push would apply the host's separator rules; Python just
    // concatenates, keeping the path's own separator (C:\Users\j/LLM-Manager on
    // Windows is what ntpath produces, and Windows accepts it).
    s.push(&path[i..]);
    s.to_string_lossy().into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    // A table instead of set_var: the real functions read the process
    // environment, which cargo's tests share in one process and mutate in
    // parallel.
    fn table(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<OsString> {
        let owned: Vec<(String, String)> =
            pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        move |k: &str| owned.iter().find(|(name, _)| name == k).map(|(_, v)| OsString::from(v))
    }

    #[test]
    fn posix_takes_home_and_never_userprofile() {
        assert_eq!(
            home_from_env(HomeRule::Posix, table(&[("HOME", "/home/j"), ("USERPROFILE", "C:\\Users\\j")])),
            Some(PathBuf::from("/home/j"))
        );
        // posixpath falls back to pwd.getpwuid, which the shell does not read.
        // No answer means relay, not a guess — and no USERPROFILE substitute.
        assert_eq!(home_from_env(HomeRule::Posix, table(&[("USERPROFILE", "/elsewhere")])), None);
        assert_eq!(
            home_from_env(HomeRule::Posix, table(&[("HOME", ""), ("USERPROFILE", "/elsewhere")])),
            None,
            "an empty HOME is falsy in Python's os.environ check"
        );
    }

    #[test]
    fn nt_takes_userprofile_and_ignores_home() {
        // The bug this exists for: a Windows box with HOME in the environment
        // (git-bash leftovers) must not send the shell somewhere the backend
        // never looks.
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOME", "/c/Users/j"), ("USERPROFILE", "C:\\Users\\j")])),
            Some(PathBuf::from("C:\\Users\\j"))
        );
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOMEDRIVE", "C:"), ("HOMEPATH", "\\Users\\j")])),
            Some(PathBuf::from("C:\\Users\\j"))
        );
        assert_eq!(
            home_from_env(HomeRule::Nt, table(&[("HOMEDRIVE", ""), ("HOMEPATH", "\\Users\\j")])),
            Some(PathBuf::from("\\Users\\j")),
            "join('', x) is x in ntpath"
        );
        assert_eq!(home_from_env(HomeRule::Nt, table(&[("HOME", "/c/Users/j")])), None);
    }

    #[test]
    fn expand_user_matches_python_on_both_os() {
        // ntpath: userhome + path[i:], i.e. the path's own separator survives.
        assert_eq!(
            expand_user_with(
                HomeRule::Nt,
                table(&[("HOME", "/c/Users/j"), ("USERPROFILE", "C:\\Users\\j")]),
                "~/LLM-Manager/shim.pid"
            ),
            "C:\\Users\\j/LLM-Manager/shim.pid"
        );
        // posixpath: rstrip('/') then concatenate — no doubled separator.
        assert_eq!(
            expand_user_with(HomeRule::Posix, table(&[("HOME", "/home/j/")]), "~/logs/x.log"),
            "/home/j/logs/x.log"
        );
        // No home: unchanged, like both expandusers.
        assert_eq!(
            expand_user_with(HomeRule::Posix, table(&[("USERPROFILE", "/elsewhere")]), "~/x"),
            "~/x"
        );
        // Not a ~ path at all, and the ~user form, are left alone.
        assert_eq!(expand_user_with(HomeRule::Posix, table(&[("HOME", "/home/j")]), "/tmp/pid"), "/tmp/pid");
        assert_eq!(expand_user_with(HomeRule::Posix, table(&[("HOME", "/home/j")]), "~bob/x"), "~bob/x");
    }
}
