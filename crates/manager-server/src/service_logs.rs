//! Phase D.4: `GET /api/service/<key>/logs` answered by the shell.
//!
//! Why this one: the log viewer polls it continuously (the dashboard's log
//! panel and each card's "Logs" button), and its whole answer is the tail of a
//! plain append-only file. No registry, no subprocess, no cache that only the
//! backend refreshes — which is exactly the class Phase D allows (see
//! config_read.rs's two rules). Log files are appended to, never rewritten in
//! place, so there is no torn-read window to close first either.
//!
//! The semantics being mirrored are `app.py:get_logs` + `_resolve_log_file`
//! (app.py:10595) + `loaders/base.py:tail_file` (line 196), including the parts
//! that look incidental but are what the browser actually renders:
//!
//! * `lines` comes from `request.args.get('lines', 100, type=int)` — an
//!   unparseable value is NOT an error, it is the default; and `tail_file`
//!   forces `want = max(1, lines)`, so `?lines=0` still returns one line.
//! * `tail_file` reads **backwards in 64 KiB chunks** and stops as soon as the
//!   bytes in hand contain `want + 1` newlines, bounded by 512 KiB, so a 500 MB
//!   vLLM log costs the same as a small one. A forward read would be a silent
//!   performance regression on exactly the box with the biggest logs.
//! * "does not exist" is a **200** with `success: false`; the 404 is only for an
//!   unknown card key.
//! * `tail_file` returns `''` when the file cannot be read at all (permission,
//!   or it vanished between the existence check and the read) and the response
//!   is still `success: true` with empty logs, because that is what `get_logs`
//!   builds out of a `''` tail.
//!
//! Paths are passed in explicitly rather than read from the process-wide
//! `paths()` inside the pure functions, so tests can point at a throwaway tree
//! without fighting the router's `OnceLock` (config_read::tests documents it).

use axum::extract::{Path as AxPath, Request, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read::{json_response, paths, serve_local};
use crate::proxy;

/// loaders/base.py:_TAIL_CHUNK / TAIL_MAX_BYTES
const TAIL_CHUNK: usize = 64 * 1024;
const TAIL_MAX_BYTES: usize = 512 * 1024;

/// Python's `str.splitlines(keepends=True)` boundary set. Each returned slice
/// ends at (and includes) its boundary; a trailing fragment with no boundary is
/// its own final line — which is why callers join these instead of adding '\n'.
fn splitlines_keepends(text: &str) -> Vec<&str> {
    const BREAKS: [char; 10] = [
        '\n', '\r', '\u{000b}', '\u{000c}', '\u{001c}', '\u{001d}', '\u{001e}', '\u{0085}',
        '\u{2028}', '\u{2029}',
    ];
    let mut out: Vec<&str> = Vec::new();
    let bytes = text.as_bytes();
    let mut start = 0usize;
    let mut it = text.char_indices().peekable();
    while let Some((i, ch)) = it.next() {
        if !BREAKS.contains(&ch) {
            continue;
        }
        let mut boundary_end = i + ch.len_utf8();
        // "\r\n" is ONE boundary in Python, not two line breaks.
        if ch == '\r'
            && bytes.get(i + 1) == Some(&b'\n')
            && it.peek().map(|(j, _)| *j == i + 1).unwrap_or(false)
        {
            it.next();
            boundary_end = i + 2;
        }
        out.push(&text[start..boundary_end]);
        start = boundary_end;
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

/// loaders/base.py:tail_file — backwards chunked read, lossy decode, last
/// `want` lines with their endings. `''` for an unreadable file (the Python
/// side swallows OSError and hands back an empty string).
pub fn tail_file(path: &Path, lines: usize) -> String {
    let want = lines.max(1);
    let data = match read_tail_bytes(path, want) {
        Some(d) => d,
        None => return String::new(),
    };
    let mut text = String::from_utf8_lossy(&data).into_owned();
    if cfg!(windows) {
        text = text.replace("\r\n", "\n");
    }
    let all = splitlines_keepends(&text);
    let take = want.min(all.len());
    all[all.len() - take..].concat()
}

fn read_tail_bytes(path: &Path, want: usize) -> Option<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};
    let mut f = std::fs::File::open(path).ok()?;
    let size = f.seek(SeekFrom::End(0)).ok()? as usize;
    let mut pos = size;
    let mut buf: Vec<u8> = Vec::new();
    let mut newlines = 0usize;
    while pos > 0 && newlines < want.saturating_add(1) && buf.len() < TAIL_MAX_BYTES {
        let step = TAIL_CHUNK.min(TAIL_MAX_BYTES - buf.len()).min(pos);
        if step == 0 {
            break;
        }
        pos -= step;
        f.seek(SeekFrom::Start(pos as u64)).ok()?;
        let mut chunk = vec![0u8; step];
        f.read_exact(&mut chunk).ok()?;
        newlines += chunk.iter().filter(|b| **b == b'\n').count();
        chunk.extend_from_slice(&buf);
        buf = chunk;
    }
    Some(buf)
}

/// app.py:_resolve_log_file. `None` only when the card has no `log_file` at
/// all; a configured-but-missing path comes back `Some` so the caller can give
/// the same "Log file does not exist" answer the backend gives.
pub fn resolve_log_file(svc: &Value, home: &Path) -> Option<String> {
    let lf = svc.get("log_file").and_then(Value::as_str).unwrap_or("");
    if !lf.is_empty() && Path::new(lf).exists() {
        return Some(lf.to_string());
    }
    if svc.get("loader").and_then(Value::as_str).unwrap_or("") == "lmstudio" {
        // LM Studio (llmster) writes rolling date logs its configured log_file
        // never sees: ~/.lmstudio/server-logs/YYYY/*.log, newest by mtime.
        let root = home.join(".lmstudio").join("server-logs");
        let mut best: Option<(std::time::SystemTime, PathBuf)> = None;
        if let Ok(years) = std::fs::read_dir(&root) {
            for y in years.flatten() {
                let Ok(files) = std::fs::read_dir(y.path()) else {
                    continue;
                };
                for f in files.flatten() {
                    let p = f.path();
                    if p.extension().and_then(|e| e.to_str()) != Some("log") {
                        continue;
                    }
                    let Ok(md) = std::fs::metadata(&p) else {
                        continue;
                    };
                    let mt = md.modified().unwrap_or(std::time::UNIX_EPOCH);
                    if best.as_ref().map(|(b, _)| mt > *b).unwrap_or(true) {
                        best = Some((mt, p));
                    }
                }
            }
        }
        if let Some((_, p)) = best {
            return Some(p.to_string_lossy().into_owned());
        }
    }
    if lf.is_empty() {
        None
    } else {
        Some(lf.to_string())
    }
}

/// services.json — the file the backend loaded into SERVICES at import.
/// Missing, unreadable or non-object => `None`, which means RELAY, never an
/// empty table: the backend may still know cards this file no longer shows, and
/// answering "Service not found" out of the wrong tree is the one failure
/// Phase D exists to prevent.
pub fn read_services(dir: &Path) -> Option<Value> {
    let raw = std::fs::read(dir.join("services.json")).ok()?;
    let v: Value = serde_json::from_slice(&raw).ok()?;
    if v.is_object() {
        Some(v)
    } else {
        None
    }
}

/// The route answer for a known card. Callers must only call this once the key
/// is known to exist in the table (see handle_service_logs).
pub fn service_logs(services: &Value, key: &str, lines: usize, home: &Path) -> Response {
    let Some(svc) = services.get(key) else {
        return not_found_json();
    };
    let log_file = resolve_log_file(svc, home);
    match log_file {
        Some(p) if Path::new(&p).exists() => json_response(json!({
            "success": true,
            "logs": tail_file(Path::new(&p), lines),
        })),
        _ => json_response(json!({
            "success": false,
            "message": "Log file does not exist",
        })),
    }
}

/// `request.args.get('lines', 100, type=int)`: missing, empty or unparseable all
/// mean 100; a parseable value is used as-is (tail_file clamps to >= 1).
/// `request.args.get('lines', DEFAULT, type=int)` — DEFAULT differs per route
/// (100 for service logs, 200 for ComfyUI, 300 for media backends).
pub(crate) fn lines_from_query(query: Option<&str>, default: usize) -> usize {
    query
        .unwrap_or("")
        .split('&')
        .find_map(|pair| {
            let (k, v) = pair.split_once('=')?;
            if k != "lines" {
                return None;
            }
            // i128 because Flask's int() has no width limit: `?lines=99999999999`
            // is a real (if silly) request that must still mean "as much as the
            // cap allows", not "fall back to 100". Out of range clamps; "abc"
            // and "12.5" are what int() rejects, and those take the default.
            v.parse::<i128>()
                .ok()
                .map(|n| n.clamp(0, i64::MAX as i128) as usize)
        })
        .unwrap_or(default)
}

fn not_found_json() -> Response {
    (
        StatusCode::NOT_FOUND,
        crate::flask_json::ApiResponse(json!(
            { "success": false, "message": "Service not found" }
        )),
    )
        .into_response()
}

pub async fn handle_service_logs(
    State(proxy): State<proxy::Proxy>,
    AxPath(key): AxPath<String>,
    req: Request,
) -> Response {
    let query = req.uri().query().map(str::to_owned);
    let table = paths()
        .config_dir
        .as_ref()
        .and_then(|dir| read_services(dir));
    let home = crate::home_logs::home_dir().unwrap_or_else(|| PathBuf::from("/"));
    let local = table.as_ref().map(|t| {
        if t.get(&key).is_some() {
            service_logs(t, &key, lines_from_query(query.as_deref(), 100), &home)
        } else {
            not_found_json()
        }
    });
    serve_local(local, proxy, req).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Every expected string below was produced by the Python it mirrors —
    /// `loaders.base.tail_file` run against the same fixtures (2026-12-26), not
    /// written by hand. If Python's tail_file changes, these change with it.
    fn fixture(dir: &Path, name: &str, text: &str) -> std::path::PathBuf {
        let p = dir.join(name);
        std::fs::write(&p, text.as_bytes()).unwrap();
        p
    }

    #[test]
    fn tail_matches_python_oracle() {
        let dir = std::env::temp_dir().join(format!("mgr-tail-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let cases: Vec<(&str, &str)> = vec![
            ("empty.log", ""),
            ("no_final_nl.log", "alpha\nbeta\ngamma"),
            ("crlf.log", "one\r\ntwo\r\nthree\r\n"),
            ("cr_only.log", "one\rtwo\rthree\r"),
            ("progress.log", "50%\r75%\r100%\n"),
            ("unicode.log", "a\u{2028}b\u{2028}c\u{000b}d\n"),
            ("blank_tail.log", "x\ny\n\n\n"),
        ];
        // (lines, expected) straight from the oracle run.
        let table: Vec<(usize, Vec<&str>)> = vec![
            (
                0,
                vec!["", "gamma", "three\r\n", "three\r", "100%\n", "d\n", "\n"],
            ),
            (
                1,
                vec!["", "gamma", "three\r\n", "three\r", "100%\n", "d\n", "\n"],
            ),
            (
                3,
                vec![
                    "",
                    "alpha\nbeta\ngamma",
                    "one\r\ntwo\r\nthree\r\n",
                    "one\rtwo\rthree\r",
                    "50%\r75%\r100%\n",
                    "b\u{2028}c\u{000b}d\n",
                    "y\n\n\n",
                ],
            ),
            (
                5,
                vec![
                    "",
                    "alpha\nbeta\ngamma",
                    "one\r\ntwo\r\nthree\r\n",
                    "one\rtwo\rthree\r",
                    "50%\r75%\r100%\n",
                    "a\u{2028}b\u{2028}c\u{000b}d\n",
                    "x\ny\n\n\n",
                ],
            ),
        ];
        for (lines, expected) in &table {
            for ((name, text), want) in cases.iter().zip(expected.iter()) {
                let p = fixture(&dir, name, text);
                let got = tail_file(&p, *lines);
                // The table is the Linux oracle run. app.py reads the log in
                // binary but then does `if IS_WINDOWS: text = text.replace(
                // '\r\n', '\n')` before splitlines, so the same bytes tail
                // differently per OS — CRLF endings collapse there and only
                // there. A bare \r is a line break on both.
                let want = if cfg!(windows) {
                    want.replace("\r\n", "\n")
                } else {
                    want.to_string()
                };
                assert_eq!(got.as_str(), want.as_str(), "tail({name}, lines={lines})");
            }
        }
    }

    #[test]
    fn tail_of_a_big_file_reads_backwards_and_is_capped() {
        let dir = std::env::temp_dir().join(format!("mgr-tailbig-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("many.log");
        let mut body = String::new();
        for i in 1..=400 {
            body.push_str(&format!("line {i:04}\n"));
        }
        std::fs::write(&p, &body).unwrap();
        assert_eq!(tail_file(&p, 3), "line 0398\nline 0399\nline 0400\n");
        assert_eq!(tail_file(&p, 0), "line 0400\n");
        // lines=100 must land on line 0301, which sits in the 4th chunk back:
        let l100 = tail_file(&p, 100);
        assert!(l100.starts_with("line 0301\n"));
        assert!(l100.ends_with("line 0400\n"));

        // 5 MB, ask for everything: Python caps at 512 KiB and keeps the
        // leading fragment, so the answer is 524288 bytes starting mid-line.
        let big = dir.join("big.log");
        let mut f = std::fs::File::create(&big).unwrap();
        use std::io::Write;
        for i in 0..120_000 {
            writeln!(f, "{i:06} {}", "x".repeat(40)).unwrap();
        }
        drop(f);
        let got = tail_file(&big, usize::MAX);
        assert_eq!(
            got.len(),
            524_288,
            "the 512 KiB cap is what the backend sends"
        );
        assert!(
            got.starts_with('x'),
            "leading partial line is kept, like [-want:]"
        );
        assert!(got.ends_with('\n'), "oracle: ends='xxxxxxxxxxxxxxxxxxx\\n'");
    }

    #[test]
    fn unreadable_file_is_an_empty_tail_not_an_error() {
        let missing = std::path::Path::new("/definitely/not/here.log");
        assert_eq!(tail_file(missing, 10), "");
    }

    #[test]
    fn splitlines_treats_crlf_as_one_break() {
        assert_eq!(splitlines_keepends("a\r\nb\r\n"), vec!["a\r\n", "b\r\n"]);
        assert_eq!(splitlines_keepends("a\r\nb"), vec!["a\r\n", "b"]);
        assert_eq!(splitlines_keepends("a\n\rb"), vec!["a\n", "\r", "b"]);
        assert!(splitlines_keepends("").is_empty());
    }

    #[test]
    fn lines_param_follows_flask_arg_semantics() {
        assert_eq!(lines_from_query(None, 100), 100);
        assert_eq!(lines_from_query(Some(""), 100), 100);
        assert_eq!(lines_from_query(Some("lines=25"), 100), 25);
        assert_eq!(lines_from_query(Some("other=1&lines=7"), 100), 7);
        assert_eq!(lines_from_query(Some("lines=abc"), 100), 100);
        assert_eq!(lines_from_query(Some("lines=12.5"), 100), 100);
        assert_eq!(lines_from_query(Some("lines="), 100), 100);
        // Flask's int() has no width limit, so a silly-big count must not
        // silently become 100 lines; a negative one is clamped by tail_file.
        assert_eq!(lines_from_query(Some("lines=99999999999"), 100), 99_999_999_999);
        assert_eq!(lines_from_query(Some("lines=-4"), 100), 0);
        // ...and the default is per route: ComfyUI 200, media backends 300.
        assert_eq!(lines_from_query(None, 200), 200);
        assert_eq!(lines_from_query(Some("lines=abc"), 300), 300);
    }

    #[test]
    fn resolve_log_file_prefers_an_existing_path_then_lmstudio_rolling_logs() {
        let home = std::env::temp_dir().join(format!("mgr-home-{}", std::process::id()));
        let dir = std::env::temp_dir().join(format!("mgr-lf-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let real = fixture(&dir, "real.log", "here\n");

        let svc = json!({"log_file": real.to_string_lossy()});
        assert_eq!(
            resolve_log_file(&svc, &home).as_deref(),
            Some(real.to_string_lossy().as_ref())
        );

        // configured but gone, and no rolling tree: answer the same path so the
        // caller can say "Log file does not exist".
        let gone = json!({"log_file": dir.join("gone.log").to_string_lossy(), "loader": "vllm"});
        assert_eq!(
            resolve_log_file(&gone, &home).as_deref(),
            Some(dir.join("gone.log").to_string_lossy().as_ref())
        );

        // lmstudio: its configured log_file never sees llmster's rolling logs.
        let roll = home.join(".lmstudio").join("server-logs").join("2026");
        std::fs::create_dir_all(&roll).unwrap();
        let old = roll.join("2026-12-25T00-00-00.log");
        let new = roll.join("2026-12-26T00-00-00.log");
        std::fs::write(&old, "old\n").unwrap();
        std::fs::write(&new, "new\n").unwrap();
        // make the newer one newest by mtime (writes in this order usually are)
        let svc = json!({"log_file": dir.join("gone.log").to_string_lossy(), "loader": "lmstudio"});
        let got = resolve_log_file(&svc, &home).unwrap();
        assert!(got.ends_with(".log") && std::path::Path::new(&got).exists());

        // no log_file at all and no rolling tree => None (Flask's `if lf:` path)
        let none = json!({"loader": "vllm"});
        assert_eq!(
            resolve_log_file(&none, &std::path::PathBuf::from("/nonexistent-home")),
            None
        );
    }

    #[test]
    fn a_missing_or_broken_services_json_is_not_an_empty_table() {
        let dir = std::env::temp_dir().join(format!("mgr-svc-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        assert!(read_services(&dir).is_none(), "missing file => relay");
        std::fs::write(dir.join("services.json"), b"{ not json").unwrap();
        assert!(read_services(&dir).is_none(), "torn or bad json => relay");
        std::fs::write(dir.join("services.json"), b"[]").unwrap();
        assert!(
            read_services(&dir).is_none(),
            "a list is not the card table"
        );
        std::fs::write(dir.join("services.json"), br#"{"big":{"name":"big"}}"#).unwrap();
        assert!(read_services(&dir).unwrap().get("big").is_some());
    }

    #[test]
    fn route_answers_match_the_flask_shapes() {
        let dir = std::env::temp_dir().join(format!("mgr-route-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let log = fixture(&dir, "big.log", "l1\nl2\nl3\n");
        let home = std::path::PathBuf::from("/nonexistent-home");
        let table = json!({
            "big": {"name": "big", "log_file": log.to_string_lossy()},
            "nologic": {"name": "nologic", "loader": "vllm"},
        });
        // known card with a log => success + tail (200)
        let r = service_logs(&table, "big", 2, &home);
        assert_eq!(r.status(), StatusCode::OK);
        // known card without a log => 200 success:false, NOT a 404
        let r2 = service_logs(&table, "nologic", 100, &home);
        assert_eq!(r2.status(), StatusCode::OK);
        // unknown card => 404
        assert_eq!(
            service_logs(&table, "nope", 100, &home).status(),
            StatusCode::NOT_FOUND
        );
    }
}
