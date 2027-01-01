//! Phase I.3a: the whole-stack config snapshot the updater needs before it
//! pulls or resets anything. Port of app.py:8189 `_backup_targets`, :8199
//! `_backup_arc`, :8206 `_backup_manifest`, :8218 `make_stack_backup`, :8247
//! `_prune_stack_backups` and :10457 `restore_settings_from_snapshot`.
//!
//! Byte-level note: Python writes these with `tarfile` (PAX format, gzip
//! compresslevel 9). The `tar` crate writes ustar headers and adds no PAX
//! extension records, so the *container* bytes differ while the member names,
//! sizes, modes (0o644), mtimes and contents match. CPython reads either
//! format, and `/api/backup/restore` (still the Flask side) reads what this
//! writes; the I.3 parity gate therefore compares members, not tar bytes.
//!
//! Unlike the git/reset/restart halves of I.3, this module is pure file I/O,
//! so it builds and works on Windows too — no `windows` gate here.

use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use flate2::Compression;
use std::io::Write;
use std::path::{Path, PathBuf};

use crate::config_read::paths;
use crate::totals_ledger::{local_tm, now_epoch};

/// app.py:79 BACKUP_KEEP_AUTO — rolling snapshots kept.
pub const BACKUP_KEEP_AUTO: usize = 14;
/// app.py:8245 — pre-update snapshots kept (the rollback budget).
const PRE_UPDATE_KEEP: usize = 5;

fn cfg_dir() -> Option<PathBuf> {
    paths().config_dir.clone()
}

fn repo_dir() -> Option<PathBuf> {
    paths().repo_dir.clone()
}

/// app.py:8222 — snapshots live in the shared config tree.
pub fn backup_dir() -> Result<PathBuf, String> {
    let c = cfg_dir().ok_or_else(|| "no config dir (LLM_MANAGER_CONFIG_DIR unset)".to_string())?;
    Ok(c.join("backups"))
}

/// app.py:8189 — every JSON the Manager owns (minus the shim's test config)
/// plus the generated control scripts and VERSION. The card config is the
/// stack: the running models are reproducible by pressing Start, the tokens
/// and cards are not.
fn backup_targets() -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();
    if let Some(c) = cfg_dir() {
        let mut jsons: Vec<PathBuf> = Vec::new();
        if let Ok(rd) = std::fs::read_dir(&c) {
            for e in rd.flatten() {
                let p = e.path();
                let is_json = p.is_file()
                    && p.extension().map(|x| x == "json").unwrap_or(false)
                    && p.file_name().map(|x| x != "shim_test_config.json").unwrap_or(false);
                if is_json {
                    jsons.push(p);
                }
            }
        }
        jsons.sort();
        out.extend(jsons);
    }
    if let Some(r) = repo_dir() {
        let gen = r.join("scripts").join("generated");
        let mut scripts: Vec<PathBuf> = Vec::new();
        if let Ok(rd) = std::fs::read_dir(&gen) {
            for e in rd.flatten() {
                if e.path().is_file() {
                    scripts.push(e.path());
                }
            }
        }
        scripts.sort();
        out.extend(scripts);
        let version = r.join("VERSION");
        if version.is_file() {
            out.push(version);
        }
    }
    out
}

/// app.py:8199 — repo-root-relative when the file lives under the repo,
/// `config/<name>` when it lives in the shared config tree (so config and
/// code never collide in the archive), else just the file name.
fn backup_arc(p: &Path, root: &Path, config_dir: &Path) -> String {
    let fwd = |x: &Path| x.to_string_lossy().replace('\\', "/");
    if let Ok(rel) = p.strip_prefix(root) {
        return fwd(rel);
    }
    if let Ok(rel) = p.strip_prefix(config_dir) {
        return format!("config/{}", fwd(rel));
    }
    p.file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// os.uname().nodename — absent on Windows, where app.py's `hasattr(os,
/// 'uname')` guard leaves the host empty.
fn host_name() -> String {
    #[cfg(unix)]
    {
        unsafe {
            let mut buf = [0i8; 256];
            if libc::gethostname(buf.as_mut_ptr(), buf.len()) != 0 {
                return String::new();
            }
            let bytes: Vec<u8> = buf
                .iter()
                .take_while(|b| **b != 0)
                .map(|b| *b as u8)
                .collect();
            String::from_utf8_lossy(&bytes).into_owned()
        }
    }
    #[cfg(not(unix))]
    {
        String::new()
    }
}

/// app.py:8206 — json.dumps(..., indent=1), key order created/tag/host/
/// version/files, ensure_ascii escaping (crate::flask_json::write_string).
fn backup_manifest(tag: &str, names: &[String], version: &str, created: &str) -> Vec<u8> {
    let esc = |s: &str| {
        let mut out = String::new();
        crate::flask_json::write_string(&mut out, s);
        out
    };
    let mut s = String::from("{\n \"created\": ");
    s += &esc(created);
    s += ",\n \"tag\": ";
    s += &esc(tag);
    s += ",\n \"host\": ";
    s += &esc(&host_name());
    s += ",\n \"version\": ";
    s += &esc(version);
    s += ",\n \"files\": [";
    if !names.is_empty() {
        for n in names {
            s += "\n  ";
            s += &esc(n);
            s += ",";
        }
        s.truncate(s.len() - 1);
        s += "\n ]";
    }
    s += "\n}";
    s.into_bytes()
}

fn local_stamp(epoch: f64) -> String {
    match local_tm(epoch) {
        Some((y, mo, d, h, mi, s)) => format!("{y:04}{mo:02}{d:02}T{h:02}{mi:02}{s:02}"),
        None => String::new(),
    }
}

fn iso_seconds(epoch: f64) -> String {
    match local_tm(epoch) {
        Some((y, mo, d, h, mi, s)) => format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}"),
        None => String::new(),
    }
}

fn file_mtime(p: &Path) -> u64 {
    std::fs::metadata(p)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn write_tar_gz(out: &Path, members: &[(String, Vec<u8>, u64)], manifest: &[u8]) -> Result<(), String> {
    // gzip level 9 like tarfile's w:gz.
    let gz = GzEncoder::new(Vec::new(), Compression::new(9));
    let mut ar = tar::Builder::new(gz);
    for (arc, bytes, mtime) in members {
        let mut h = tar::Header::new_ustar();
        h.set_entry_type(tar::EntryType::Regular);
        h.set_mode(0o644);
        h.set_mtime(*mtime);
        h.set_size(bytes.len() as u64);
        h.set_path(arc).map_err(|e| format!("archive path {arc}: {e}"))?;
        h.set_cksum();
        ar.append(&h, &bytes[..]).map_err(|e| format!("archive {arc}: {e}"))?;
    }
    // The manifest entry carries no mtime, exactly like a bare
    // tarfile.TarInfo('manifest.json').
    let mut h = tar::Header::new_ustar();
    h.set_entry_type(tar::EntryType::Regular);
    h.set_mode(0o644);
    h.set_mtime(0);
    h.set_size(manifest.len() as u64);
    h.set_path("manifest.json").map_err(|e| e.to_string())?;
    h.set_cksum();
    ar.append(&h, manifest).map_err(|e| e.to_string())?;
    let builder = ar.into_inner().map_err(|e| e.to_string())?;
    let gz_bytes = builder.finish().map_err(|e| e.to_string())?;
    let mut f = std::fs::File::create(out).map_err(|e| e.to_string())?;
    f.write_all(&gz_bytes).map_err(|e| e.to_string())?;
    f.flush().ok();
    Ok(())
}

/// app.py:8218 — snapshot the WHOLE stack: every JSON in the shared config
/// tree, the generated control scripts and VERSION. Returns the file path.
pub fn make_stack_backup(tag: &str, version: &str) -> Result<PathBuf, String> {
    let dir = backup_dir()?;
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let ts = local_stamp(now_epoch());
    let mut name = format!("stack-{ts}-{tag}.tar.gz");
    let mut n = 2;
    while dir.join(&name).exists() {
        name = format!("stack-{ts}-{tag}-{n}.tar.gz");
        n += 1;
    }
    let out = dir.join(&name);

    let root = repo_dir().unwrap_or_else(|| PathBuf::from("/"));
    let cfg = cfg_dir().unwrap_or_else(|| PathBuf::from("/"));
    // Every member is read into memory before the archive opens: a snapshot
    // must never mix a half-written config with the rest of the stack.
    let mut members: Vec<(String, Vec<u8>, u64)> = Vec::new();
    for p in backup_targets() {
        if let Ok(bytes) = std::fs::read(&p) {
            members.push((backup_arc(&p, &root, &cfg), bytes, file_mtime(&p)));
        }
    }
    let names: Vec<String> = members.iter().map(|m| m.0.clone()).collect();
    let manifest = backup_manifest(tag, &names, version, &iso_seconds(now_epoch()));
    write_tar_gz(&out, &members, &manifest)?;
    prune_stack_backups()?;
    Ok(out)
}

/// app.py:8247 — keep the newest BACKUP_KEEP_AUTO rolling snapshots and the
/// newest 5 pre-update ones (that set is the rollback budget); the rest go.
pub fn prune_stack_backups() -> Result<(), String> {
    let dir = backup_dir()?;
    for (suffix, keep) in [("-auto.tar.gz", BACKUP_KEEP_AUTO), ("-pre-update.tar.gz", PRE_UPDATE_KEEP)] {
        let mut files: Vec<PathBuf> = Vec::new();
        if let Ok(rd) = std::fs::read_dir(&dir) {
            for e in rd.flatten() {
                let p = e.path();
                let nm = p.file_name().map(|x| x.to_string_lossy().into_owned()).unwrap_or_default();
                if p.is_file() && nm.starts_with("stack-") && nm.ends_with(suffix) {
                    files.push(p);
                }
            }
        }
        files.sort();
        if files.len() > keep {
            for p in &files[..files.len() - keep] {
                std::fs::remove_file(p).ok();
            }
        }
    }
    Ok(())
}

/// A member name is safe to extract when it is relative and never climbs out
/// of the repo — the same bar as Python's `filter='data'`.
fn safe_rel(name: &str) -> bool {
    let rel = name.trim_start_matches("./");
    if rel.is_empty() || rel.starts_with('/') {
        return false;
    }
    #[cfg(windows)]
    {
        let drive = rel.as_bytes();
        if drive.len() > 1 && drive[1] == b':' {
            return false;
        }
    }
    !rel.split(['/', '\\']).any(|c| c == "..")
}

/// app.py:10457 — restore the settings from a snapshot. Members are filtered
/// *before* extraction (the oracle builds `members = [m for m in getmembers()
/// if m.name not in ('manifest.json', 'VERSION')]`), so the manifest and the
/// version marker never land in the working tree — the reset already set the
/// code side.
pub fn restore_settings_from_snapshot(snap: &Path, root: &Path) -> Result<(), String> {
    let f = std::fs::File::open(snap).map_err(|e| e.to_string())?;
    let gz = GzDecoder::new(f);
    let mut ar = tar::Archive::new(gz);
    for entry in ar.entries().map_err(|e| e.to_string())? {
        let mut entry = entry.map_err(|e| e.to_string())?;
        let raw = entry.path().map(|p| p.to_string_lossy().into_owned()).unwrap_or_default();
        let rel = raw.trim_start_matches("./").to_string();
        if rel == "manifest.json" || rel == "VERSION" || rel.is_empty() {
            continue;
        }
        if !safe_rel(&raw) {
            // Python's data filter raises here, which the route's except
            // turns into a failed rollback.
            return Err(format!("unsafe member in snapshot: {raw}"));
        }
        let dest = root.join(&rel);
        if let Some(parent) = dest.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        entry.unpack(&dest).map_err(|e| format!("extract {rel}: {e}"))?;
    }
    Ok(())
}

/// app.py:10513 — a pre-update snapshot is only a settings source if it holds
/// something besides nothing: `any(m.name in ('manifest.json', 'VERSION') for
/// m in getmembers())` is what decides whether rollback offers to restore
/// settings at all.
pub fn snapshot_has_settings(snap: &Path) -> bool {
    let Ok(f) = std::fs::File::open(snap) else { return false };
    let gz = GzDecoder::new(f);
    let mut ar = tar::Archive::new(gz);
    match ar.entries() {
        Ok(entries) => entries.flatten().any(|e| {
            let n = e.path().map(|p| p.to_string_lossy().into_owned()).unwrap_or_default();
            let n = n.trim_start_matches("./").to_string();
            n == "manifest.json" || n == "VERSION"
        }),
        Err(_) => false,
    }
}

/// The newest matching snapshots by name (the time-ordered stamp makes that
/// the same order app.py's rollback_target uses).
pub fn recent_snapshots(suffix: &str) -> Vec<PathBuf> {
    let Ok(dir) = backup_dir() else { return Vec::new() };
    let mut files: Vec<PathBuf> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(&dir) {
        for e in rd.flatten() {
            let p = e.path();
            let nm = p.file_name().map(|x| x.to_string_lossy().into_owned()).unwrap_or_default();
            if p.is_file() && nm.starts_with("stack-") && nm.ends_with(suffix) {
                files.push(p);
            }
        }
    }
    files.sort();
    files
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_round_trip_and_prune() {
        let tree = crate::config_read::test_tree(); // paths() resolves both dirs here under cfg(test)
        let gen = tree.join("scripts").join("generated");
        std::fs::create_dir_all(&gen).unwrap();
        std::fs::write(tree.join("services.json"), b"{\"a\": 1}").unwrap();
        std::fs::write(tree.join("chat_order.json"), b"[]").unwrap();
        std::fs::write(tree.join("shim_test_config.json"), b"{}").unwrap();
        std::fs::write(gen.join("mgr_demo_start.sh"), b"#!/bin/sh\n").unwrap();
        std::fs::write(tree.join("VERSION"), b"9.9.9\n").unwrap();

        let snap = make_stack_backup("pre-update", "9.9.9").unwrap();
        assert!(snap.exists());
        let gz = GzDecoder::new(std::fs::File::open(&snap).unwrap());
        let mut ar = tar::Archive::new(gz);
        let mut seen: Vec<(String, usize)> = Vec::new();
        let mut manifest = String::new();
        for e in ar.entries().unwrap() {
            let mut e = e.unwrap();
            let name = e.path().unwrap().to_string_lossy().into_owned();
            let mut buf = Vec::new();
            std::io::Read::read_to_end(&mut e, &mut buf).unwrap();
            if name == "manifest.json" {
                manifest = String::from_utf8(buf).unwrap();
            } else {
                seen.push((name, buf.len()));
            }
        }
        let names: Vec<&str> = seen.iter().map(|s| s.0.as_str()).collect();
        // The shim's test config stays out. Under cfg(test) config_dir and
        // repo_dir collapse to one tree, so the repo rule wins and the config
        // files land at their bare names; backup_arc's own test below pins the
        // production case where the two trees differ.
        assert!(names.contains(&"services.json"), "{names:?}");
        assert!(names.contains(&"chat_order.json"), "{names:?}");
        assert!(names.contains(&"scripts/generated/mgr_demo_start.sh"), "{names:?}");
        assert!(names.contains(&"VERSION"), "{names:?}");
        assert!(!names.iter().any(|n| n.contains("shim_test_config")), "{names:?}");
        assert!(manifest.starts_with("{\n \"created\": \""), "{manifest}");
        assert!(manifest.contains("\"tag\": \"pre-update\""), "{manifest}");
        assert!(manifest.contains("services.json"), "{manifest}");

        // Restore into a scratch root: settings come back, VERSION does not.
        let out = tree.join("restore-target");
        std::fs::create_dir_all(&out).unwrap();
        restore_settings_from_snapshot(&snap, &out).unwrap();
        assert!(out.join("services.json").exists());
        assert!(!out.join("VERSION").exists());
        assert!(snapshot_has_settings(&snap));

        // Prune: 20 rolling snapshots leave the newest BACKUP_KEEP_AUTO.
        let dir = backup_dir().unwrap();
        for i in 0..20 {
            std::fs::write(dir.join(format!("stack-202612{i:02}T000000-auto.tar.gz")), b"x").unwrap();
        }
        prune_stack_backups().unwrap();
        assert_eq!(recent_snapshots("-auto.tar.gz").len(), BACKUP_KEEP_AUTO);
        assert!(recent_snapshots("-auto.tar.gz").last().unwrap().to_string_lossy().contains("stack-20261219T000000"));
    }

    #[test]
    fn archive_paths_match_app_py() {
        // app.py:8199 order: repo-root-relative first, then config/<name>,
        // then the bare name. Production has separate trees, so a config file
        // is namespaced and a generated script is not.
        let repo = Path::new("/home/j/LLM-Manager");
        let cfg = Path::new("/home/j/.local/share/llm-manager/config");
        assert_eq!(
            backup_arc(Path::new("/home/j/LLM-Manager/scripts/generated/mgr_x_start.sh"), repo, cfg),
            "scripts/generated/mgr_x_start.sh"
        );
        assert_eq!(
            backup_arc(Path::new("/home/j/.local/share/llm-manager/config/services.json"), repo, cfg),
            "config/services.json"
        );
        assert_eq!(
            backup_arc(Path::new("/home/j/.local/share/llm-manager/config/backups/stack-x.tar.gz"), repo, cfg),
            "config/backups/stack-x.tar.gz"
        );
        assert_eq!(backup_arc(Path::new("/elsewhere/thing.json"), repo, cfg), "thing.json");
    }

    #[test]
    fn unsafe_member_is_refused() {
        let tree = crate::config_read::test_tree();
        for name in ["../escape.json", "/etc/passwd", "config/../../x.json", "./ok.json"] {
            assert_eq!(safe_rel(name), name == "./ok.json", "{name}");
        }
        let _ = tree;
    }
}
