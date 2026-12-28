//! Phase D.17: `GET /api/models/browse` — the manual model picker's directory
//! listing (app.py:browse_models, `?dir=<abs path>`).
//!
//! Why this one is a Phase-D route: the answer is one `listdir` plus a `stat`
//! per model file. No cache, no subprocess, no registry — and the picker is the
//! one card whose whole job is to reach directories the automatic scan missed,
//! so it keeps working while the backend is mid-restart.
//!
//! Mirrored from app.py exactly, including the parts a rewrite usually flattens:
//!
//! * **No containment.** The route deliberately has no path whitelist ("it must
//!   reach any drive the auto-scan missed"), so the shell does not add one
//!   either — the only checks are the sanity ones: `len(d) > 4096` (code points,
//!   not bytes) or any control character (`ord < 32` or `0x7f`) is a 400.
//! * **Order of operations.** `request.args.get('dir') or expanduser('~')`, then
//!   `expanduser(d.strip())` — so an empty `?dir=` is home, and `~/x` expands
//!   *after* stripping. Then the validator, then `isdir`, and only then the
//!   filesystem is touched.
//! * **`parent` is `os.path.dirname(d)`, not a Path parent**, and it is `null`
//!   only when `d` equals `expanduser('~')` exactly — a trailing slash
//!   (`~/logs/`) is a *different string*, so that request does get a parent.
//!   `py_dirname` below reproduces posixpath/ntpath's rule, including the
//!   all-separator head (`/`, `//`) that posixpath keeps verbatim.
//! * **Only three suffixes** count as models (`.gguf`, `.safetensors`, `.bin`),
//!   case-sensitive, and a directory whose name ends in one of them is listed
//!   under `dirs` instead — `os.path.isdir` follows symlinks, so a symlinked
//!   directory is a directory here too.
//! * **`size_gb` is `round(size / 1024**3, 2)`** — a Python decimal round
//!   (ties-to-even), not `x as f64` truncated, and 1 byte is `0.0`, not `0`.
//! * **A `listdir` failure is a 400 carrying the OSError text** ("[Errno 13]
//!   Permission denied: '/path'"), because app.py's `except Exception as e:
//!   return jsonify(...str(e)...), 400` catches it. That string is what the
//!   picker shows, so it is reproduced rather than replaced.
//! * `os.path.getsize` failing (`except OSError` — a symlink that died between
//!   the listing and the stat) is `size = 0`, not an error, and a non-model file
//!   whose stat fails is skipped entirely, because the append is inside the
//!   `elif`.
//!
//! Deliberate divergences, all of them "relay instead of guess":
//!
//! * `~user` — Python resolves that through passwd; the shell has no passwd
//!   table, so such a request relays and the backend answers it.
//! * HOME/USERPROFILE unresolvable **and** no `dir` given — same: relay.
//! * A filename that is not valid UTF-8 — Python keeps it as a lone surrogate
//!   and its own `jsonify` then raises (a 500); the shell lists U+FFFD. Only
//!   reachable with a deliberately corrupt filesystem, and the parity suite
//!   never feeds it one.
//! * On Windows only: a path that starts with two *different* separators
//!   (`/\a`) is a self-contained root for ntpath, whose `dirname` is the path
//!   itself; the shell gives `/\`. Nothing in the UI or in the parity suite can
//!   produce that spelling — every other drive, UNC and root case was checked
//!   against CPython's `ntpath` (see `parent_follows_dirname_not_path_parent`).
//! * Relative `?dir=` is resolved against the shell's own CWD, which is not
//!   necessarily the backend's. Pass absolute paths (the UI does).

use axum::extract::{Request, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::path::Path;

use crate::config_read::json_response;
use crate::home_logs::{home_dir, query_pairs};
use crate::proxy;

/// app.py's `len(d) > 4096`.
const MAX_DIR_LEN: usize = 4096;

/// app.py's `name.endswith(('.gguf', '.safetensors', '.bin'))`.
const MODEL_SUFFIXES: [&str; 3] = [".gguf", ".safetensors", ".bin"];

/// Python's `str.isspace()`, which is what `str.strip()` uses: the Unicode
/// space categories plus `\t\n\v\f\r`, `\x1c`-`\x1f` and `\x85`. Rust's
/// `char::is_whitespace` leaves out the last two groups, and those are also
/// control characters the validator rejects — so the difference decides
/// 400-vs-200, not merely which path is listed.
fn py_isspace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) || c == '\u{85}'
}

fn py_strip(s: &str) -> &str {
    let start = s.find(|c: char| !py_isspace(c)).unwrap_or(s.len());
    let end = match s.char_indices().rfind(|(_, c)| !py_isspace(*c)) {
        Some((i, c)) => i + c.len_utf8(),
        None => 0,
    };
    if start >= end {
        ""
    } else {
        &s[start..end]
    }
}

/// posixpath/ntpath `dirname`: the head up to and including the last separator,
/// stripped of trailing separators — unless the head is *only* separators, which
/// both keep verbatim (`dirname('/') == '/'`, `dirname('//') == '//'`).
/// `Path::parent` gets several of these wrong (`/home` -> `/` is fine, but
/// `parent` is `None` for `/`), which is why this is spelled out.
///
/// The Windows shape is not the same function: ntpath splits the drive/UNC
/// prefix off first, which is what makes `dirname('C:\a') == 'C:\'` (not `'C:'`)
/// and `dirname('\\srv\share\x') == '\\srv\share\'`. Every expectation in
/// `windows_dirname_matches_ntpath` below was read off CPython's `ntpath` on
/// this box, not remembered.
fn py_dirname(p: &str) -> String {
    #[cfg(windows)]
    let is_sep = |c: char| c == '/' || c == '\\';
    #[cfg(not(windows))]
    let is_sep = |c: char| c == '/';

    let (drive, rest) = split_drive(p);
    let i = match rest.rfind(is_sep) {
        Some(i) => i,
        // No separator in the rest: the tail is the whole thing, so the head is
        // just the drive ('C:' -> 'C:', 'a/b' with no drive -> 'a/…' below).
        None => return drive.to_string(),
    };
    let head = &rest[..=i];
    let stripped = head.trim_end_matches(is_sep);
    if stripped.is_empty() {
        // The head was only separators: posixpath and ntpath return it verbatim.
        return format!("{drive}{head}");
    }
    format!("{drive}{stripped}")
}

/// `os.path.splitdrive`. On POSIX the drive is always empty. On Windows it is
/// `X:` or a UNC `\\server\share` prefix, and taking it off first is the whole
/// difference in `dirname`.
#[cfg(not(windows))]
fn split_drive(p: &str) -> (&str, &str) {
    ("", p)
}

#[cfg(windows)]
fn split_drive(p: &str) -> (&str, &str) {
    let b = p.as_bytes();
    if b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':' {
        return (&p[..2], &p[2..]);
    }
    if b.len() >= 4 && (b[0] == b'\\' || b[0] == b'/') && b[0] == b[1] {
        // `\\server\share`: walk the two component names, not the separators.
        let is = |i: usize| b[i] == b'\\' || b[i] == b'/';
        let mut pos = 2;
        while pos < b.len() && !is(pos) {
            pos += 1;
        }
        if pos == 2 {
            return ("", p); // `\\` + nothing
        }
        if pos == b.len() {
            return (p, ""); // `\\server` is itself the drive
        }
        let share_start = pos + 1;
        let mut q = share_start;
        while q < b.len() && !is(q) {
            q += 1;
        }
        if q == share_start {
            // `\\server\` with no share name: ntpath's drive stops at `\\server`.
            return (&p[..pos], &p[pos..]);
        }
        // The share belongs to the drive even when nothing follows it.
        return (&p[..q], &p[q..]);
    }
    ("", p)
}


/// `os.path.join(d, name)` as a string operation — the JSON carries these
/// strings, so they must be spelled the way Python spells them (no doubled
/// separator, and a bare `''` directory means the name alone).
fn py_join(dir: &str, name: &str) -> String {
    #[cfg(windows)]
    let ends_sep = dir.ends_with('/') || dir.ends_with('\\');
    #[cfg(not(windows))]
    let ends_sep = dir.ends_with('/');
    #[cfg(windows)]
    let sep = '\\';
    #[cfg(not(windows))]
    let sep = '/';

    if dir.is_empty() {
        name.to_string()
    } else if ends_sep {
        format!("{dir}{name}")
    } else {
        #[cfg(windows)]
        // A bare drive is relative to that drive's CWD, so ntpath joins
        // `'C:' + 'b'` with no separator at all (`C:b`), while a UNC share does
        // get one (`\\srv\share\x`). Verified against ntpath, not remembered.
        if dir.len() == 2 && dir.as_bytes()[1] == b':' {
            return format!("{dir}{name}");
        }
        format!("{dir}{sep}{name}")
    }
}

/// `os.path.expanduser` for the two forms that need no passwd lookup: `~` and
/// `~/...` (on Windows ntpath also accepts `~\...`). `None` means "this shell
/// cannot know": no HOME to expand into, or a `~user` form. Callers relay then,
/// rather than inventing a path.
fn expand_user(s: &str, home: Option<&str>) -> Option<String> {
    if !s.starts_with('~') {
        return Some(s.to_string());
    }
    let rest = &s[1..];
    if rest.is_empty() {
        return home.map(str::to_string);
    }
    let b = rest.as_bytes()[0];
    if b == b'/' || (cfg!(windows) && b == b'\\') {
        home.map(|h| format!("{h}{rest}"))
    } else {
        None // `~user`: Python asks passwd.
    }
}

/// Werkzeug decodes a query value with `%XX` and treats `+` as a space; the
/// raw URI bytes are still encoded when the handler sees them. Invalid UTF-8 in
/// a query is lossy here and surrogate-shaped in Python — documented above.
fn percent_decode(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => match u8::from_str_radix(&raw[i + 1..i + 3], 16) {
                Ok(v) => {
                    out.push(v);
                    i += 3;
                }
                Err(_) => {
                    out.push(b'%');
                    i += 1;
                }
            },
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `[Errno n] strerror: 'path'` — the shape of Python's OSError text, because
/// app.py returns `str(e)` to the browser. Python's repr of the filename uses
/// double quotes only when the name contains `'` and no `"`.
fn oserror_text(e: &std::io::Error, path: &str) -> String {
    let errno = e.raw_os_error().unwrap_or(0);
    #[cfg(unix)]
    let (label, cstr) = (
        format!("Errno {errno}"),
        if errno != 0 {
            // Safe: strerror returns a static/allocated message for a known
            // errno, and NULL for an unknown one, which the map below covers.
            unsafe {
                std::ffi::CStr::from_ptr(libc::strerror(errno))
                    .to_string_lossy()
                    .into_owned()
            }
        } else {
            e.to_string()
        },
    );
    #[cfg(windows)]
    let (label, cstr) = {
        // Python says `[WinError 5] Access is denied: 'C:\…'` on this branch,
        // not `[Errno n]`: the number is a Win32 code and the wording comes from
        // FormatMessage. std's io::Error Display carries the same FormatMessage
        // text plus `(os error N)`, so the code is split back out and the
        // trailing period CPython's errmap drops is trimmed. The exact
        // punctuation is the one thing here the Linux suite cannot prove — it is
        // on the Windows VM trial list.
        let text = e.to_string();
        let code = errno as u32;
        let tail = format!("(os error {code})");
        let msg = text
            .strip_suffix(tail.as_str())
            .unwrap_or(&text)
            .trim_end()
            .trim_end_matches('.')
            .to_string();
        (format!("WinError {code}"), msg)
    };
    let quoted = if path.contains('\'') && !path.contains('"') {
        format!("\"{}\"", path.replace('\\', "\\\\"))
    } else {
        format!("'{}'", path.replace('\\', "\\\\"))
    };
    format!("[{label}] {cstr}: {quoted}")
}

/// The handler's body, pure so the unit tests can call it with a fixture tree.
/// `None` means "the shell must not answer this" and the caller relays.
pub fn browse(home: Option<&str>, dir_param: Option<&str>) -> Option<Response> {
    // app.py: `d = request.args.get('dir') or os.path.expanduser('~')` — an
    // empty value is falsy, so it is home too.
    let d_raw = match dir_param {
        Some(v) if !v.is_empty() => v.to_string(),
        _ => home?.to_string(),
    };
    let stripped = py_strip(&d_raw);
    let d = expand_user(stripped, home)?;

    if d.chars().count() > MAX_DIR_LEN || d.chars().any(|c| c < '\u{20}' || c == '\u{7f}') {
        return Some(bad_request("Invalid directory."));
    }
    if !Path::new(&d).is_dir() {
        return Some(bad_request(&format!("Not a directory: {d}")));
    }

    // os.listdir first (it raises), then sorted() — Python sorts the whole list
    // before the loop, so a mid-directory error is the OSError, not a partial
    // listing.
    let mut names: Vec<String> = match std::fs::read_dir(&d) {
        Ok(rd) => {
            let mut v = Vec::new();
            for entry in rd {
                match entry {
                    Ok(e) => v.push(e.file_name().to_string_lossy().into_owned()),
                    Err(e) => return Some(bad_request(&oserror_text(&e, &d))),
                }
            }
            v
        }
        Err(e) => return Some(bad_request(&oserror_text(&e, &d))),
    };
    // UTF-8 byte order is code-point order, which is what Python's sort of str
    // compares.
    names.sort();

    let mut files = Vec::new();
    let mut dirs = Vec::new();
    for name in names {
        let p = py_join(&d, &name);
        if Path::new(&p).is_dir() {
            dirs.push(json!({ "name": name, "path": p }));
        } else if MODEL_SUFFIXES.iter().any(|suf| name.ends_with(suf)) {
            // os.path.getsize: follows links, and an OSError means 0 here.
            let size = std::fs::metadata(&p).map(|m| m.len()).unwrap_or(0);
            files.push(json!({
                "name": name,
                "path": p,
                "size_gb": round2(size as f64 / (1024f64 * 1024.0 * 1024.0)),
            }));
        }
    }

    let parent = if Some(d.clone()) == home.map(str::to_string) {
        Value::Null
    } else {
        json!(py_dirname(&d))
    };
    Some(json_response(json!({
        "success": true,
        "dir": d,
        "parent": parent,
        "files": files,
        "dirs": dirs,
    })))
}

/// Python's `round(x, 2)`: correct decimal rounding (ties-to-even), and the
/// result re-enters JSON through Python's shortest repr, so `0.0` stays `0.0`.
fn round2(x: f64) -> f64 {
    format!("{x:.2}").parse::<f64>().unwrap_or(x)
}

fn bad_request(message: &str) -> Response {
    (
        StatusCode::BAD_REQUEST,
        crate::flask_json::ApiResponse(json!({ "success": false, "message": message })),
    )
        .into_response()
}

pub async fn handle(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let dir_param = query_pairs(&req)
        .into_iter()
        .find(|(k, _)| k == "dir")
        .map(|(_, v)| percent_decode(&v));
    let home = home_dir();
    let local = browse(
        home.as_ref().and_then(|p| p.to_str()),
        dir_param.as_deref(),
    );
    crate::config_read::serve_local(local, proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;
    use std::fs;

    /// Byte-exact body, the house helper (config_read::tests::body style) — the
    /// whole Phase-D promise is the bytes, so parsing alone would hide key
    /// order and the trailing newline.
    fn body(r: Response) -> String {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let bytes = rt
            .block_on(axum::body::to_bytes(r.into_body(), 1 << 20))
            .unwrap();
        String::from_utf8(bytes.to_vec()).unwrap()
    }

    fn value_of(r: Response) -> Value {
        serde_json::from_str(&body(r)).unwrap()
    }

    /// How a JSON string literal escapes the path. On Linux this is a no-op and
    /// the byte test below looks like it proves nothing about separators; on
    /// Windows it is the whole difference: json.dumps turns C:\Users\x into
    /// "C:\\Users\\x", and the shell must write the same bytes or the two
    /// answers are not interchangeable (they decode to the same string, but the
    /// Phase-D promise is the bytes).
    fn jstr(path: &str) -> String {
        path.replace('\\', "\\\\")
    }

    fn fixture_tree() -> std::path::PathBuf {
        // Unique per test: these run in parallel in one process and each one
        // deletes its tree at the end.
        static N: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let n = N.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let root = std::env::temp_dir().join(format!("browse-{}-{}", std::process::id(), n));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("models/sub")).unwrap();
        fs::create_dir_all(root.join("not.a.model.dir")).unwrap();
        fs::write(root.join("notes.txt"), "ignore me").unwrap();
        fs::write(root.join("model.gguf"), "x".repeat(1024)).unwrap();
        fs::write(root.join("big.gguf"), "y".repeat(1024 * 4)).unwrap();
        fs::write(root.join("weights.bin"), "z".repeat(2 * 1024)).unwrap();
        fs::write(root.join("models/sub/one.safetensors"), "w".repeat(1024)).unwrap();
        fs::File::create(root.join("empty.gguf")).unwrap();
        root
    }

    #[test]
    fn the_body_is_byte_for_byte_what_jsonify_would_send() {
        let root = fixture_tree();
        let r = root.to_str().unwrap();
        let got = body(browse(None, Some(r)).unwrap());
        // Python: json.dumps({...}, sort_keys=True, separators=(",", ":")) +
        // "\n" — dirs before files alphabetically inside their own lists,
        // every model file with a size_gb, and nothing but the three suffixes.
        let want = format!(
            "{{\"dir\":\"{}\",\"dirs\":[{{\"name\":\"models\",\"path\":\"{}\"}},\
             {{\"name\":\"not.a.model.dir\",\"path\":\"{}\"}}],\
             \"files\":[{{\"name\":\"big.gguf\",\"path\":\"{}\",\"size_gb\":0.0}},\
             {{\"name\":\"empty.gguf\",\"path\":\"{}\",\"size_gb\":0.0}},\
             {{\"name\":\"model.gguf\",\"path\":\"{}\",\"size_gb\":0.0}},\
             {{\"name\":\"weights.bin\",\"path\":\"{}\",\"size_gb\":0.0}}],\
             \"parent\":\"{}\",\"success\":true}}\n",
            &jstr(r),
            &jstr(&py_join(r, "models")),
            &jstr(&py_join(r, "not.a.model.dir")),
            &jstr(&py_join(r, "big.gguf")),
            &jstr(&py_join(r, "empty.gguf")),
            &jstr(&py_join(r, "model.gguf")),
            &jstr(&py_join(r, "weights.bin")),
            &jstr(&py_dirname(r)),
        );
        assert_eq!(got, want);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn a_directory_that_looks_like_a_model_is_a_directory() {
        let root = fixture_tree();
        let v = value_of(browse(None, Some(root.to_str().unwrap())).unwrap());
        let files: Vec<&str> = v["files"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f["name"].as_str().unwrap())
            .collect();
        let dirs: Vec<&str> = v["dirs"]
            .as_array()
            .unwrap()
            .iter()
            .map(|d| d["name"].as_str().unwrap())
            .collect();
        assert_eq!(files, ["big.gguf", "empty.gguf", "model.gguf", "weights.bin"]);
        assert_eq!(dirs, ["models", "not.a.model.dir"]);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn size_gb_is_a_python_decimal_round_not_a_truncation() {
        // Nothing in the fixture tree reaches 0.01 GiB, which is the point: a
        // KiB-sized file is 0.0 (Python's repr keeps the `.0`), and an empty
        // file is 0.0 rather than 0, null or missing.
        let root = fixture_tree();
        let v = value_of(browse(None, Some(root.to_str().unwrap())).unwrap());
        for f in v["files"].as_array().unwrap() {
            assert_eq!(f["size_gb"].as_f64(), Some(0.0), "{}", f["name"]);
        }
        assert!(body(browse(None, Some(root.to_str().unwrap())).unwrap()).contains("\"size_gb\":0.0"));
        assert_eq!(round2(2.625), 2.62, "ties-to-even like Python's round");
        assert_eq!(round2(0.125), 0.12, "and 0.125 is an exact binary tie");
        assert_eq!(round2(1.5e9 / 1024f64.powi(3)), 1.4);
        assert_eq!(round2(1.0), 1.0);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn parent_follows_dirname_not_path_parent() {
        assert_eq!(py_dirname("/home/j/logs"), "/home/j");
        assert_eq!(py_dirname("/home/j/logs/"), "/home/j/logs");
        assert_eq!(py_dirname("/"), "/");
        assert_eq!(py_dirname("//"), "//", "posixpath keeps an all-separator head");
        assert_eq!(py_dirname("/a//b"), "/a");
        assert_eq!(py_dirname("sub"), "");
        assert_eq!(py_join("/a/b/", "c"), "/a/b/c");
        assert_eq!(py_join("", "c"), "c");
        #[cfg(unix)]
        assert_eq!(py_join("/a", "c"), "/a/c");
    }

    /// These expectations were printed from CPython's `ntpath` on this box
    /// (`python3 -c "import ntpath; …"` runs on Linux too), not recalled:
    /// the drive/UNC prefix comes off before the last-separator search, which is
    /// why `C:\a` keeps its root slash and a bare `C:` joins without one.
    #[cfg(windows)]
    #[test]
    fn windows_dirname_and_join_match_ntpath() {
        assert_eq!(py_dirname("C:\\a"), "C:\\");
        assert_eq!(py_dirname("C:\\a\\b"), "C:\\a");
        assert_eq!(py_dirname("C:\\a\\b\\"), "C:\\a\\b");
        assert_eq!(py_dirname("C:"), "C:");
        assert_eq!(py_dirname("C:\\"), "C:\\");
        assert_eq!(py_dirname("\\\\srv\\share"), "\\\\srv\\share");
        assert_eq!(py_dirname("\\\\srv\\share\\x"), "\\\\srv\\share\\");
        assert_eq!(py_dirname("\\\\?\\C:\\a\\b"), "\\\\?\\C:\\a");
        assert_eq!(py_join("C:", "b"), "C:b");
        assert_eq!(py_join("C:\\a", "b"), "C:\\a\\b");
        assert_eq!(py_join("\\\\srv\\share", "x"), "\\\\srv\\share\\x");
    }

    #[test]
    fn trailing_slash_changes_whether_parent_is_null() {
        let home = fixture_tree();
        let h = home.to_str().unwrap();
        assert_eq!(value_of(browse(Some(h), None).unwrap())["parent"], Value::Null);
        assert_eq!(
            value_of(browse(Some(h), Some(&format!("{h}/"))).unwrap())["parent"],
            h,
            "a trailing slash is a different string than expanduser('~')"
        );
        let _ = fs::remove_dir_all(&home);
    }

    #[test]
    fn tilde_expands_after_stripping() {
        let home = fixture_tree();
        let h = home.to_str().unwrap();
        let v = value_of(browse(Some(h), Some("  ~/models  ")).unwrap());
        assert_eq!(v["dir"], format!("{h}/models"));
        assert_eq!(v["parent"], h);
        let _ = fs::remove_dir_all(&home);
    }

    #[test]
    fn what_the_shell_refuses_to_guess_relays() {
        assert!(browse(Some("/home/j"), Some("~root")).is_none(), "~user needs passwd");
        assert!(browse(None, None).is_none(), "no dir and no HOME");
        assert!(browse(None, Some("~/x")).is_none(), "~ with no HOME");
    }

    #[test]
    fn validation_rejects_control_characters_and_length_not_paths() {
        let v = value_of(browse(None, Some(&"a".repeat(4097))).unwrap());
        assert_eq!(v["message"], "Invalid directory.");
        assert_eq!(
            value_of(browse(None, Some("/home/j\u{1}x")).unwrap())["message"],
            "Invalid directory."
        );
        assert_eq!(
            value_of(browse(None, Some("/home/j\u{7f}x")).unwrap())["message"],
            "Invalid directory.",
            "DEL is the one control character strip() does not remove"
        );
        // `..` and escapes are deliberately allowed: this route has no
        // containment by design.
        let root = fixture_tree();
        let v = value_of(browse(None, Some(&format!("{}/../", root.display()))).unwrap());
        assert_eq!(v["success"], true);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn a_missing_directory_says_so_in_pythons_words() {
        let v = value_of(browse(None, Some("/nope/not-here")).unwrap());
        assert_eq!(v["success"], false);
        assert_eq!(v["message"], "Not a directory: /nope/not-here");
        let r = browse(None, Some("/nope/not-here")).unwrap();
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
    }

    #[cfg(unix)]
    #[test]
    fn an_unreadable_directory_is_a_400_carrying_the_oserror_text() {
        use std::os::unix::fs::PermissionsExt;
        // app.py's `except Exception as e: jsonify(...str(e)...), 400` hands the
        // browser the OSError line, so the shell reproduces its shape rather
        // than inventing one.
        let root = fixture_tree();
        let locked = root.join("models/sub");
        fs::set_permissions(&locked, fs::Permissions::from_mode(0o000)).unwrap();
        let got = std::panic::catch_unwind(|| {
            body(browse(None, Some(locked.to_str().unwrap())).unwrap())
        });
        fs::set_permissions(&locked, fs::Permissions::from_mode(0o755)).unwrap();
        let text = got.expect("the listing must not panic");
        assert!(
            text.starts_with("{\"message\":\"[Errno 13] Permission denied: '"),
            "got {text}"
        );
        assert!(text.contains("models/sub"), "quotes the path: {text}");
        assert!(text.contains("\"success\":false"));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn query_percent_decoding_matches_werkzeug() {
        assert_eq!(percent_decode("/home/j/My%20Models"), "/home/j/My Models");
        assert_eq!(percent_decode("/home/j/My+Models"), "/home/j/My Models");
        assert_eq!(percent_decode("100%25"), "100%");
        assert_eq!(percent_decode("bad%zz"), "bad%zz", "an invalid escape is literal");
        assert_eq!(percent_decode("tail%2"), "tail%2", "a truncated escape is literal");
    }

    #[test]
    fn python_isspace_covers_the_separators_rust_omits() {
        for c in ['\u{1c}', '\u{1d}', '\u{1e}', '\u{1f}', '\u{85}', ' ', '\t', '\n'] {
            assert!(py_isspace(c), "{c:?} must strip");
        }
        assert_eq!(py_strip("\u{1f}/home/j\u{85}"), "/home/j");
        assert_eq!(py_strip("   "), "");
        assert_eq!(py_strip(""), "");
    }
}
