//! Phase D.18: `GET /api/installer/radiance/models` answered by the shell.
//!
//! The Radiance card's model-download selector. app.py's
//! `installer.radiance_models` does two things: it walks the catalog dict
//! (`installer.RADIANCE_MODELS`) in insertion order and projects eight fields
//! plus a `downloaded` flag, and the flag is one `Path.exists()` per model
//! under `~/radiance/models`. There is no cache, no subprocess, no network —
//! the shell can answer this completely, and does.
//!
//! Mirrored from app.py `radiance_models` + installer.py `RADIANCE_MODELS`:
//!
//! * The catalog itself is generated into `radiance_catalog.rs` by
//!   tools/gen_radiance_catalog.py, and the parity test compares the shell's
//!   answer against the live Python dict, so an unregenerated copy fails CI
//!   instead of quietly serving a stale model list.
//! * `url` is built as `f"https://huggingface.co/{repo}"` — the repo field is
//!   not already a URL and nothing strips a trailing slash.
//! * `family` is `cfg.get('family', '')`: an absent family is the empty string,
//!   and the key is always present (the card reads it unconditionally). No entry
//!   in the current catalog omits it, but the key is never conditional.
//! * Two display names share one file (FLUX.3 [klein] IQ8R / Flux 3 Klein IQ8R,
//!   and the two Breeze TTS entries), so the flag is per entry, not per file.
//! * `size` is a string ('43 GiB', '~5 GiB'), never a number.
//! * `downloaded` is `exists()`, not `is_file()` — a directory named like a
//!   model counts as downloaded, and so does a dangling symlink's parent...
//!   no: `exists()` follows the link, so a broken symlink is False.
//! * `models_dir` is `Path.home() / 'radiance' / 'models'`, so a target with no
//!   resolvable home cannot answer and relays.
//! * There are no query parameters and no error branches: this route always
//!   returns `{'success': True, 'models': [...]}`.

use axum::extract::{Request, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Value};

use crate::home_logs::home_dir;
use crate::proxy;
use crate::radiance_catalog::RADIANCE_MODELS;

/// The projected list, in catalog order. `home` is None when the platform has
/// no resolvable home directory (Python would raise inside Path.home()).
pub fn models(home: Option<&str>) -> Option<Vec<Value>> {
    let home = home?;
    let models_dir = std::path::Path::new(home).join("radiance").join("models");
    let out = RADIANCE_MODELS
        .iter()
        .map(|m| {
            json!({
                "name": m.name,
                "repo": m.repo,
                "url": format!("https://huggingface.co/{}", m.repo),
                "file": m.file,
                "size": m.size,
                "tp": m.tp,
                "kind": m.kind,
                "family": m.family,
                "downloaded": models_dir.join(m.file).exists(),
            })
        })
        .collect();
    Some(out)
}

pub fn answer(home: Option<&str>) -> Option<Response> {
    let list = models(home)?;
    Some(
        crate::flask_json::ApiResponse(json!({ "success": true, "models": list })).into_response(),
    )
}

pub async fn handle(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    crate::config_read::serve_local(answer(home_dir().as_ref().and_then(|p| p.to_str())), proxy, req)
        .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn body(r: Response) -> String {
        // Byte-exact body: the Phase-D promise is the bytes, so parsing alone
        // would hide key order and the trailing newline.
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let bytes = rt
            .block_on(axum::body::to_bytes(r.into_body(), 1 << 20))
            .unwrap();
        String::from_utf8(bytes.to_vec()).unwrap()
    }

    #[test]
    fn the_catalog_is_the_generated_copy_and_keeps_its_order() {
        // A hand-edited or truncated copy shows up here as well as in the
        // Python-side parity test.
        assert_eq!(RADIANCE_MODELS.len(), 86);
        assert_eq!(RADIANCE_MODELS[0].name, "Qwen4-35B-A3B IQ4R-V4");
        assert_eq!(
            RADIANCE_MODELS[RADIANCE_MODELS.len() - 1].file,
            "minimax-music3-bf16.rad"
        );
        // Repos repeat across entries (several quants of one upload), so the
        // projection must key on the entry, never on the repo.
        let mut repos: Vec<&str> = RADIANCE_MODELS.iter().map(|m| m.repo).collect();
        repos.sort_unstable();
        let unique = {
            let mut r = repos.clone();
            r.dedup();
            r.len()
        };
        assert!(unique < repos.len(), "expected repeated repos in the catalog");
        // File names are NOT unique, and that is a fact about the card, not a
        // bug in the copy: 'FLUX.3 [klein] IQ8R' and 'Flux 3 Klein IQ8R' name
        // the same flux-3-klein-iq8r.rad, as do the two Breeze TTS entries.
        // Two rows therefore share one downloaded flag, which is exactly what
        // app.py sends — so the projection must stay per-entry, never per-file.
        let mut files: Vec<&str> = RADIANCE_MODELS.iter().map(|m| m.file).collect();
        files.sort_unstable();
        let unique_files = {
            let mut f = files.clone();
            f.dedup();
            f.len()
        };
        assert_eq!(files.len(), unique_files + 2, "two file names are shared by two entries");
    }

    #[test]
    fn projection_shape_url_and_family_default() {
        let home = std::env::temp_dir().join(format!("mgr-rad-shape-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        fs::create_dir_all(home.join("radiance/models")).unwrap();

        let list = models(home.to_str()).unwrap();
        assert_eq!(list.len(), RADIANCE_MODELS.len());
        for (row, m) in list.iter().zip(RADIANCE_MODELS.iter()) {
            let keys: Vec<&str> = row.as_object().unwrap().keys().map(String::as_str).collect();
            // Insertion order, which is the order Python builds the entry in
            // (`preserve_order`); `flask_json` sorts keys on the wire, so the
            // response stays byte-identical either way. The real check is that
            // nothing is missing or extra.
            assert_eq!(
                keys,
                [
                    "name", "repo", "url", "file", "size", "tp", "kind", "family", "downloaded"
                ],
                "{}",
                m.name
            );
            assert_eq!(row["url"], format!("https://huggingface.co/{}", m.repo));
            assert_eq!(row["name"], m.name);
            assert!(row["size"].is_string(), "size is a string in Python");
            assert!(row["family"].is_string(), "family always has a value");
            assert_eq!(row["downloaded"], false, "nothing is downloaded here");
        }
        // Every entry has a family today, so the `cfg.get('family', '')` default
        // in app.py is dead code on this catalog — kept in the projection because
        // the next entry may not carry one, and a missing key would then be a
        // schema difference rather than an empty string.
        assert!(RADIANCE_MODELS.iter().all(|m| !m.family.is_empty()));
        fs::remove_dir_all(&home).ok();
    }

    #[test]
    fn downloaded_is_a_plain_exists_on_the_models_dir() {
        let home = std::env::temp_dir().join(format!("mgr-rad-dl-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        let dir = home.join("radiance/models");
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("qwen3.8-27b-mxfp4.rad"), b"x").unwrap();
        // A directory named like a model counts: app.py calls exists().
        fs::create_dir_all(dir.join("minicpm5-2b-fp8.rad")).unwrap();
        // A dangling symlink does not.
        #[cfg(unix)]
        std::os::unix::fs::symlink(dir.join("gone.rad"), dir.join("flux-3-klein-iq8r.rad")).ok();

        let list = models(home.to_str()).unwrap();
        let flag = |file: &str| {
            list.iter()
                .find(|r| r["file"] == file)
                .unwrap()["downloaded"]
                .as_bool()
                .unwrap()
        };
        assert!(flag("qwen3.8-27b-mxfp4.rad"));
        assert!(flag("minicpm5-2b-fp8.rad"), "exists(), not is_file()");
        assert!(!flag("flux-3-klein-iq8r.rad"), "a broken symlink is False");
        assert_eq!(list.iter().filter(|r| r["downloaded"].as_bool() == Some(true)).count(), 2);

        // And the body is the exact bytes Flask would send.
        let text = body(answer(home.to_str()).unwrap());
        assert!(text.starts_with("{\"models\":[{"), "keys sort: models before success\n{text}");
        assert!(text.contains(",\"success\":true}\n"), "trailing newline: {text}");
        fs::remove_dir_all(&home).ok();
    }

    #[test]
    fn no_home_means_no_answer() {
        assert!(models(None).is_none());
        assert!(answer(None).is_none());
    }
}
