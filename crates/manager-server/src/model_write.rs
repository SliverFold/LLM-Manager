//! E.6 — the Model Card's two plain-file writes.
//!
//! * `POST /api/models/map/ignore` — app.py `map_ignore` (14953): toggle a
//!   path in `CONFIG_DIR/model-ignore.json` (`{"ignored": [sorted paths]}`,
//!   json.dump indent=2, NO trailing newline, tmp+replace). The scan side
//!   re-reads the file from disk on every scan, so a fresh write is the whole
//!   update — no live state to notify.
//! * `POST /api/models/scan-roots` — app.py `model_scan_roots` (14972): merge
//!   `load_platform_config()` (loaders/base.py:1400 — defaults updated from
//!   platform.json, and a *missing or corrupt* file re-created with the
//!   defaults, indent=4), toggle `scan_drive_mounts`, validate `path` against
//!   the same drive discovery the backend's scan uses
//!   (`discovered_drive_roots`, app.py:14921), maintain `drive_scan_exclude`,
//!   tmp+replace.
//!
//! What this file is careful about:
//!
//! * **Shared files, Python's byte shape.** model-ignore.json is
//!   `json.dump(..., indent=2)` (no newline at EOF); platform.json is
//!   `indent=4`. Both go through `write_json_atomic_style` with the matching
//!   style so a shell save and a Flask save of the same config are byte-same
//!   (the create-with-defaults path included — the defaults dict is the
//!   literal `DEFAULT_PLATFORM_CONFIG`, insertion order kept).
//! * **The 400s are the contract.** A relative or empty path is
//!   `{"success": false, "error": "absolute path required"}` (note: `error`,
//!   not `message`); an undetected drive mount is
//!   `{"success": false, "message": "not a discovered drive mount"}`.
//! * **Drive discovery must accept exactly what the backend accepts.** Same
//!   fstype whitelist, same `/home /snap /proc /sys /dev /tmp` prefix skips,
//!   same `_base_device` collapse, same loop-device and root-drive
//!   exclusions, same 20 GB floor, same shortest-path (tie: bigger-total)
//!   pick per device, sorted output. psutil's pseudo-fs exclusions can only
//!   ever drop mounts this whitelist rejects anyway, so on Linux the two
//!   accepted sets are identical; the backend's 60-second cache only softens
//!   its own view — a drive mounted seconds ago validates *more* here, never
//!   differently for stable mounts.
//! * **Windows stays relayed**: /proc/mounts does not exist and psutil on
//!   that machine knows its drives; only the ignore write is portable.
//!
//! Deliberate deviations from app.py (same policy as E.4): inputs that make
//! Python crash and whose exception TYPE depends on the value's shape —
//! a non-dict platform.json, `ignored` holding a bare string or non-string
//! entries — are answered as a JSON 500 or treated as absent, never as a
//! partial write. (Malformed BODY chains crash identically: the shell
//! replays app.py's global-handler envelope, `crash_envelope`.)
//! `float("1_0")` (Python allows underscores) answers
//! like an unparseable value instead: Python clamps `disk_min_gb`-style
//! numbers downstream, and no UI ever posts underscored numbers.

use axum::extract::State;
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};
use std::path::Path;

use crate::config_read;
use crate::config_write;
use crate::proxy;
use crate::service_cfg::py_truth;
use crate::wall;

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024;

/// `POST /api/models/map/ignore` (registered POST-only; anything else is
/// Flask's 405, which `fallback(api_any)` already replays).
pub async fn handle_map_ignore(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        // No config tree of our own: the backend owns this write.
        return config_write::relay_untouched(proxy, req).await;
    };
    let path = dir.join("model-ignore.json");
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| map_ignore(&b, &path)).await
}

/// `_load_model_ignore` (app.py:14897): any read or parse failure is an empty
/// set. Non-string entries are dropped (Python would keep them and then crash
/// sorting — see the header).
fn load_ignore(path: &Path) -> std::collections::BTreeSet<String> {
    let mut out = std::collections::BTreeSet::new();
    if let Ok(text) = std::fs::read_to_string(path) {
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            if let Some(Value::Array(items)) = v.get("ignored") {
                for it in items {
                    if let Value::String(s) = it {
                        out.insert(s.clone());
                    }
                }
            }
        }
    }
    out
}

fn map_ignore(body: &[u8], path: &Path) -> Response {
    // get_json(silent=True) or {}: an unparseable or absent body reads as {}.
    let data: Value = serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    // `(data.get('path') or '').strip()` is Python's first statement: a
    // truthy non-object body crashes there (AttributeError), falsy folds {}.
    if !data.is_object() && py_truth(&data) {
        return config_write::crash_envelope("AttributeError");
    }
    let p = match data.get("path") {
        Some(Value::String(s)) => s.trim().to_string(),
        // (non_str).strip(): a truthy non-string 'path' crashes the same way;
        // falsy ones (null, 0, "", [], false) fold to '' via Python's `or`.
        Some(v) if py_truth(v) => return config_write::crash_envelope("AttributeError"),
        _ => String::new(),
    };
    if p.is_empty() || !p.starts_with('/') {
        return config_read::json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "error": "absolute path required"}),
        );
    }
    let mut cur = load_ignore(path);
    // `if 'remove' in data and data['remove']: discard else add` — a
    // present-but-falsy remove falls to the else-branch and ADDS.
    let remove = data.get("remove").map(py_truth).unwrap_or(false);
    if remove {
        cur.remove(&p);
    } else {
        cur.insert(p.clone());
    }
    let ignored: Vec<String> = cur.into_iter().collect(); // BTreeSet iterates sorted
    // json.dump({'ignored': sorted(cur)}, f, indent=2): ensure_ascii default,
    // no trailing newline. _model_ignore_save mkdirs the parent.
    if let Err(e) = config_write::write_json_atomic_style(path, &json!({"ignored": ignored}), false, 2, true) {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": e}),
        );
    }
    config_read::json_response(json!({"success": true, "ignored": ignored}))
}

/// `POST /api/models/scan-roots`.
pub async fn handle_scan_roots(
    State(proxy): State<proxy::Proxy>,
    req: axum::extract::Request,
) -> Response {
    let Some(dir) = config_read::paths().config_dir.clone() else {
        return config_write::relay_untouched(proxy, req).await;
    };
    if !cfg!(unix) {
        // Drive discovery reads /proc/mounts; the backend's psutil is the
        // only thing that knows this machine's drives elsewhere.
        return config_write::relay_untouched(proxy, req).await;
    }
    let path = dir.join("platform.json");
    wall::serve_local_write(proxy, req, MAX_WRITE_BODY, move |b| scan_roots(&b, &path)).await
}

/// `DEFAULT_PLATFORM_CONFIG` (loaders/base.py:1371) — the literal, comments
/// left out, insertion order kept (a create re-emits exactly this).
fn default_platform() -> Map<String, Value> {
    let mut m = Map::new();
    m.insert("hf_cache".into(), json!("~/.cache/huggingface"));
    m.insert("gguf_dirs".into(), json!(["~/models/gguf"]));
    m.insert("vcc_auto_engine".into(), json!(""));
    m.insert("extra_model_dirs".into(), json!([]));
    m.insert("model_map_dirs".into(), json!([]));
    m.insert("scan_drive_mounts".into(), json!(true));
    m.insert("drive_scan_exclude".into(), json!([]));
    m.insert("media_gallery_dirs".into(), json!([]));
    m.insert("port_base".into(), json!(8000));
    m.insert("reserved_ports".into(), json!([3000, 9000, 11434, 45987, 8188]));
    m.insert("generated_scripts_dir".into(), json!("scripts/generated"));
    m
}

/// `load_platform_config` (loaders/base.py:1400): defaults `.update()`d by
/// the file (existing keys keep position, new keys append); a missing or
/// corrupt file re-creates the file with the defaults. A *parseable* non-dict
/// is a Python crash — answered as a JSON 500 with no write.
fn load_platform_config(path: &Path) -> Result<Map<String, Value>, String> {
    let text = match std::fs::read_to_string(path) {
        Ok(t) => t,
        Err(_) => {
            config_write::write_json_atomic_style(
                path,
                &Value::Object(default_platform()),
                false,
                4,
                true,
            )?;
            return Ok(default_platform());
        }
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(file)) => {
            let mut cfg = default_platform();
            for (k, v) in file {
                cfg.insert(k, v);
            }
            Ok(cfg)
        }
        Ok(_) => Err("platform.json is not a JSON object".into()),
        Err(_) => {
            config_write::write_json_atomic_style(
                path,
                &Value::Object(default_platform()),
                false,
                4,
                true,
            )?;
            Ok(default_platform())
        }
    }
}

/// `_base_device` (app.py:14909): mapper prefix off, basename, then
/// `nvme\d+n\d+p\d+` -> drop the partition, else `^[a-z]+\d+$` -> drop the
/// trailing digits.
fn base_device(dev: &str) -> String {
    let d = dev.replace("/dev/mapper/", "");
    let d = d.rsplit('/').next().unwrap_or("").to_string();
    if let Some(rest) = d.strip_prefix("nvme") {
        // ^nvme\d+n\d+p\d+$
        let bytes: Vec<char> = rest.chars().collect();
        let mut i = 0usize;
        let digits0 = take_while(&bytes, &mut i, |c| c.is_ascii_digit());
        let n_ok = i < bytes.len() && bytes[i] == 'n' && {
            i += 1;
            true
        };
        let digits1 = take_while(&bytes, &mut i, |c| c.is_ascii_digit());
        let p_ok = i < bytes.len() && bytes[i] == 'p' && {
            i += 1;
            true
        };
        let digits2 = take_while(&bytes, &mut i, |c| c.is_ascii_digit());
        if !digits0.is_empty() && n_ok && !digits1.is_empty() && p_ok && !digits2.is_empty() && i == bytes.len() {
            return format!("nvme{digits0}n{digits1}");
        }
    }
    // ^[a-z]+\d+$ -> strip the trailing digits
    let mut i = 0usize;
    let letters = take_while(&d.chars().collect::<Vec<char>>(), &mut i, |c| c.is_ascii_lowercase());
    let digits = take_while(&d.chars().collect::<Vec<char>>(), &mut i, |c| c.is_ascii_digit());
    if !letters.is_empty() && !digits.is_empty() && i == d.chars().count() {
        return letters;
    }
    d
}

fn take_while(chars: &[char], i: &mut usize, pred: impl Fn(char) -> bool) -> String {
    let mut s = String::new();
    while *i < chars.len() && pred(chars[*i]) {
        s.push(chars[*i]);
        *i += 1;
    }
    s
}

/// `discovered_drive_roots` (app.py:14921) — the mount paths the backend's
/// model scan treats as candidate drives.
pub(crate) fn discovered_roots() -> Vec<String> {
    const FSTS: &[&str] = &[
        "ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "zfs",
        "nilfs2",
    ];
    const SKIP_PREFIXES: &[&str] = &["/home", "/snap", "/proc", "/sys", "/dev", "/tmp"];
    let text = match std::fs::read_to_string("/proc/mounts") {
        Ok(t) => t,
        Err(_) => return Vec::new(),
    };
    let mounts: Vec<(String, String, String)> = text
        .lines()
        .filter_map(|l| {
            let f: Vec<&str> = l.split_whitespace().collect();
            if f.len() < 3 {
                return None;
            }
            // the mount field octal-escapes space, tab and backslash
            let mnt = f[1]
                .replace("\\040", " ")
                .replace("\\011", "\t")
                .replace("\\134", "\\");
            Some((f[0].to_string(), mnt, f[2].to_lowercase()))
        })
        .collect();
    let root_dev = mounts
        .iter()
        .find(|(_, m, _)| m == "/")
        .map(|(d, _, _)| base_device(d))
        .unwrap_or_default();
    // per-device best: shortest path, tie -> bigger total. NOTE the app.py
    // comparison bug we must reproduce for identical picks: the left side is
    // the new mount's raw BYTES and the right side is the stored `size_gb`
    // (a rounded GB number), so at equal path length the *later* mount always
    // replaces the earlier one (bytes always dwarf GB). min() keeps the FIRST
    // minimum, hence `<` and never `<=`.
    let mut best: Vec<(String, String, f64, f64)> = Vec::new(); // (base dev, mnt, total_bytes, size_gb)
    for (dev_raw, mnt, fst) in &mounts {
        if !FSTS.contains(&fst.as_str()) {
            continue;
        }
        if mnt == "/" || SKIP_PREFIXES.iter().any(|p| mnt.starts_with(p)) {
            continue;
        }
        let dev = base_device(dev_raw);
        if dev.is_empty() || dev.starts_with("loop") || dev == root_dev {
            continue;
        }
        let total = match statvfs_totals(mnt) {
            Some(t) => t,
            None => continue,
        };
        if total < 20.0 * 1024.0f64.powi(3) {
            continue;
        }
        match best.iter_mut().find(|(d, _, _, _)| *d == dev) {
            Some((_, cur_mnt, _, cur_gb)) => {
                if (mnt.chars().count(), -total) < (cur_mnt.chars().count(), -*cur_gb) {
                    *cur_mnt = mnt.clone();
                    *cur_gb = py_round(total / 1024.0f64.powi(3));
                }
            }
            None => best.push((dev, mnt.clone(), total, py_round(total / 1024.0f64.powi(3)))),
        }
    }
    let mut roots: Vec<String> = best.into_iter().map(|(_, m, _, _)| m).collect();
    roots.sort();
    roots
}

/// Python's `round()` — banker's rounding (half to even), not Rust's
/// half-away-from-zero `f64::round`. Totals are positive, so the floor-based
/// form is enough.
fn py_round(x: f64) -> f64 {
    let floor = x.floor();
    let frac = x - floor;
    if frac > 0.5 {
        floor + 1.0
    } else if frac < 0.5 {
        floor
    } else if floor as i64 % 2 != 0 {
        floor + 1.0
    } else {
        floor
    }
}

#[cfg(unix)]
fn statvfs_totals(mnt: &str) -> Option<f64> {
    use std::ffi::CString;
    let c = CString::new(mnt).ok()?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    if unsafe { libc::statvfs(c.as_ptr(), &mut stat) } != 0 {
        return None;
    }
    let fr = stat.f_frsize as f64;
    Some(stat.f_blocks as f64 * fr)
}

#[cfg(not(unix))]
fn statvfs_totals(_mnt: &str) -> Option<f64> {
    None
}

fn scan_roots(body: &[u8], path: &Path) -> Response {
    let data: Value = serde_json::from_slice(body).unwrap_or_else(|_| Value::Object(Map::new()));
    let mut cfg = match load_platform_config(path) {
        Ok(c) => c,
        Err(m) => {
            return config_read::json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": m}),
            )
        }
    };
    // app.py's statement order: load_platform_config() first (which may
    // re-create the file), then `if 'auto' in body` — a truthy non-object
    // body crashes HERE. bool/number: `in` itself raises TypeError. A string
    // containing "auto" (substring) or a list containing "auto" hits
    // body['auto'] subscripting — also TypeError. Every other truthy
    // non-object survives membership and dies later at body.get('path') —
    // AttributeError.
    if !data.is_object() && py_truth(&data) {
        let ty = match &data {
            Value::Bool(_) | Value::Number(_) => "TypeError",
            Value::String(s) if s.contains("auto") => "TypeError",
            Value::Array(items)
                if items.iter().any(|v| v.as_str() == Some("auto")) =>
            {
                "TypeError"
            }
            _ => "AttributeError",
        };
        return config_write::crash_envelope(ty);
    }
    if let Some(v) = data.get("auto") {
        // `if 'auto' in body: cfg['scan_drive_mounts'] = bool(body['auto'])`
        cfg.insert("scan_drive_mounts".into(), json!(py_truth(v)));
    }
    let p = match data.get("path") {
        Some(Value::String(s)) => s.trim().to_string(),
        // (non_str).strip(): truthy non-string 'path' crashes (AttributeError);
        // falsy folds to '' like Python's `or ''`.
        Some(v) if py_truth(v) => return config_write::crash_envelope("AttributeError"),
        _ => String::new(),
    };
    if !p.is_empty() {
        if !discovered_roots().iter().any(|r| *r == p) {
            return config_read::json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "not a discovered drive mount"}),
            );
        }
        let mut excl: Vec<Value> = cfg
            .get("drive_scan_exclude")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|v| v.as_str() != Some(p.as_str()))
            .collect();
        let scanned = match data.get("scanned") {
            Some(v) => py_truth(v),
            None => true,
        };
        if !scanned {
            excl.push(json!(p));
        }
        cfg.insert("drive_scan_exclude".into(), Value::Array(excl));
    }
    if let Err(e) = config_write::write_json_atomic_style(path, &Value::Object(cfg), false, 4, true) {
        return config_read::json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": e}),
        );
    }
    config_read::json_response(json!({"success": true}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    async fn body(r: Response) -> String {
        let bytes = axum::body::to_bytes(r.into_body(), usize::MAX)
            .await
            .expect("read body");
        String::from_utf8(bytes.to_vec()).expect("utf-8 body")
    }

    fn tmp_tree(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("llm-{tag}-e6-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    fn stray_tmps(dir: &Path) -> Vec<String> {
        std::fs::read_dir(dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.ends_with(".tmp"))
            .collect()
    }

    #[tokio::test]
    async fn map_ignore_round_trip_bytes_match_cpython() {
        let dir = tmp_tree("ignore");
        let path = dir.join("model-ignore.json");
        let r = map_ignore(br#"{"path": " /data/private/ "}"#, &path); // strip() trims ONLY whitespace
        assert_eq!(r.status(), StatusCode::OK, "{}", body(r).await);
        // json.dump({'ignored': [...]}, indent=2), NO trailing newline:
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "{\n  \"ignored\": [\n    \"/data/private/\"\n  ]\n}"
        );
        let r = map_ignore(br#"{"path": "/x"}"#, &path);
        let got: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(got, json!({"success": true, "ignored": ["/data/private/", "/x"]}));
        let r = map_ignore(br#"{"path": "/x", "remove": true}"#, &path);
        let got: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(got["ignored"], json!(["/data/private/"]));
        // remove on an absent path is a no-op, not an error
        let r = map_ignore(br#"{"path": "/gone", "remove": 1}"#, &path);
        assert_eq!(r.status(), StatusCode::OK);
        // a present-but-falsy remove falls to the else-branch: it ADDS
        let r = map_ignore(br#"{"path": "/falsy", "remove": 0}"#, &path);
        let got: Value = serde_json::from_str(&body(r).await).unwrap();
        assert!(got["ignored"]
            .as_array()
            .unwrap()
            .contains(&json!("/falsy")));
        assert!(stray_tmps(&dir).is_empty());
    }

    #[tokio::test]
    async fn map_ignore_validation_and_corrupt_file() {
        let dir = tmp_tree("valid");
        let path = dir.join("model-ignore.json");
        for b in [
            br#"{"path": "relative/dir"}"#.as_ref(),
            b"{}",
            b"{oops",
            br#"{"path": null}"#,
        ] {
            let r = map_ignore(b, &path);
            assert_eq!(r.status(), StatusCode::BAD_REQUEST, "{:?}", b);
            let got: Value = serde_json::from_str(&body(r).await).unwrap();
            assert_eq!(
                got,
                json!({"success": false, "error": "absolute path required"})
            );
        }
        assert!(!path.exists());
        // Truthy non-object bodies and truthy non-string 'path' crash the
        // same AttributeError in app.py -> the global handler's envelope.
        for b in [
            br#"{"path": 5}"#.as_ref(),
            br#"{"path": ["/x"]}"#,
            b"[1]",
            b"\"s\"",
            b"true",
        ] {
            let r = map_ignore(b, &path);
            assert_eq!(r.status(), StatusCode::INTERNAL_SERVER_ERROR, "{:?}", b);
            assert_eq!(
                body(r).await,
                "{\"message\":\"Internal error (AttributeError) \\u2014 details in the manager log and alerts\",\"success\":false}\n",
                "{:?}",
                b
            );
        }
        assert!(!path.exists());
        std::fs::write(&path, b"{not json").unwrap();
        // a corrupt file reads as the empty set; the next add replaces it whole
        let r = map_ignore(br#"{"path": "/keep"}"#, &path);
        let got: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(got["ignored"], json!(["/keep"]));
        assert!(stray_tmps(&dir).is_empty());
    }

    #[tokio::test]
    async fn scan_roots_creates_defaults_then_toggles_auto() {
        let dir = tmp_tree("roots");
        let path = dir.join("platform.json");
        let r = scan_roots(br#"{"auto": false}"#, &path);
        assert_eq!(r.status(), StatusCode::OK, "{}", body(r).await);
        // create-with-defaults happens FIRST (the Python side effect), then
        // the merged config replaces it — final bytes must equal CPython's
        // indent=4 dump of defaults+toggle:
        let mut expect = default_platform();
        expect.insert("scan_drive_mounts".into(), json!(false));
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            config_write::py_dump_opts(&Value::Object(expect), 4, true)
        );
        let r = scan_roots(br#"{"auto": true}"#, &path);
        assert_eq!(r.status(), StatusCode::OK);
        let v: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(v["scan_drive_mounts"], json!(true));
        assert_eq!(v["port_base"], json!(8000)); // defaults survived the merge
        // a file key the shell does not model survives in place
        let mut extra = default_platform();
        extra.insert("port_base".into(), json!(9999));
        extra.insert("brand_new_key".into(), json!(7));
        std::fs::write(&path, config_write::py_dump_opts(&Value::Object(extra), 4, true)).unwrap();
        scan_roots(br#"{}"#, &path);
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(raw.contains("\"brand_new_key\": 7"));
        assert!(raw.contains("\"port_base\": 9999"));
        assert!(stray_tmps(&dir).is_empty());
    }

    #[tokio::test]
    async fn scan_roots_rejects_paths_that_are_not_drive_mounts() {
        let dir = tmp_tree("reject");
        let path = dir.join("platform.json");
        let r = scan_roots(br#"{"path": "/definitely/not/a/mount"}"#, &path);
        assert_eq!(r.status(), StatusCode::BAD_REQUEST);
        let got: Value = serde_json::from_str(&body(r).await).unwrap();
        assert_eq!(got, json!({"success": false, "message": "not a discovered drive mount"}));
        // the load side effect still happened — Python does it before the
        // validation too
        assert!(path.exists());
        assert!(stray_tmps(&dir).is_empty());
    }

    #[test]
    fn corrupt_platform_is_a_json_500_not_a_write() {
        let dir = tmp_tree("corrupt");
        let path = dir.join("platform.json");
        std::fs::write(&path, b"[1,2,3]").unwrap();
        let r = scan_roots(br#"{"auto": true}"#, &path);
        assert_eq!(r.status(), StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(std::fs::read(&path).unwrap(), b"[1,2,3]");
    }

    #[test]
    fn base_device_collapses_like_py() {
        assert_eq!(base_device("/dev/sda2"), "sda");
        assert_eq!(base_device("/dev/nvme0n1p3"), "nvme0n1");
        assert_eq!(base_device("/dev/nvme0n1"), "nvme0n1");
        assert_eq!(base_device("/dev/nvme0n10p12"), "nvme0n10");
        assert_eq!(base_device("/dev/mapper/vg-lv"), "vg-lv");
        assert_eq!(base_device("/dev/loop0"), "loop");
        assert_eq!(base_device("/dev/sr0"), "sr");
        assert_eq!(base_device("/dev/dm-0"), "dm-0");
        assert_eq!(base_device("/dev/sda"), "sda");
        assert_eq!(base_device("/dev/nvme0n1p1p2"), "nvme0n1p1p2");
    }

    #[test]
    fn discovered_roots_obey_the_same_skips_as_py() {
        // Runs on this machine: the invariants app.py's function guarantees
        // must hold for the Rust scan too.
        let roots = discovered_roots();
        for r in &roots {
            assert_ne!(r, "/");
            for p in ["/home", "/snap", "/proc", "/sys", "/dev", "/tmp"] {
                assert!(!r.starts_with(p), "{r} under {p}");
            }
        }
        assert!(roots.windows(2).all(|w| w[0] <= w[1]));
    }
}
