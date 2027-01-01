//! Phase I.3: the updater's WRITE side, answered by the shell.
//!
//!   POST /api/updater/apply      git pull --ff-only + version bump + frontend
//!                                rebuild + detached service restart
//!   POST /api/updater/rollback   git reset --hard to the recorded pre-update
//!                                commit, settings restored from the snapshot
//!
//! G.2 relayed these two ("they restart their own process"). This phase is the
//! Flask retirement's keystone: while the shell answers them, the update no
//! longer needs a Python process at all. The read side (check, rollback-info)
//! stays in `updater.rs`.
//!
//! Mirrored semantics, each against app.py (line numbers at write time):
//! * `updater_apply` (l.10517): not-a-git-checkout => 400 with the
//!   install-script message (l.10521 explains the WinError-2 shape this
//!   guard exists to prevent); record HEAD in update_history.json; take a
//!   `pre-update` stack snapshot; `git checkout -- VERSION` so a local bump
//!   cannot conflict; `git pull --ff-only --quiet origin main` (120 s) =>
//!   400 on failure with the first 300 chars; bump VERSION; rebuild the
//!   dashboard; restart detached; report the split honestly.
//! * `updater_rollback` (l.10727): four validation gates in order, each with
//!   its own 400; a `pre-rollback` snapshot taken BEFORE the reset;
//!   `reset --hard` (60 s); settings restored from that snapshot (VERSION and
//!   manifest excluded, so the footer matches the rolled-back code); history
//!   trimmed to commits strictly older than the target; same rebuild/restart.
//! * `_bump_version` (l.10214): patch +1, non-numeric patch leaves it alone,
//!   VERSION becomes "<new>\n<today>\n".
//! * `_rebuild_frontend` (l.10573): the exit code is the whole point — the
//!   l.10577 comment is the reason both routes used to lie.
//! * `_request_backend_restart` (l.10609): detached because the restart kills
//!   the answering process; the 3 s confirm loop separates "issued but
//!   unconfirmed" from "the command failed immediately", with the helper's
//!   own log (`config/last_restart.log`) tailed into `detail`.
//! * `_unit_names` (l.6404): the live unit family, installer family as
//!   fallback. `MANAGER_RESTART_UNITS` (shell-side, same idea as the
//!   MANAGER_*_OWNER flags) overrides the whole list — at the flip it becomes
//!   `llm-manager-rust` so apply/rollback replace the process that owns
//!   :9000 instead of a Flask unit that no longer exists.
//! * `MANAGER_UPDATE_BRANCH` (shell-side, default `main`): post-flip the
//!   checkout being updated is the Rust one, whose live branch is
//!   `rust-port`; app.py's constant stays `main`.
//!
//! Windows: the handlers relay, exactly as they did before this phase — the
//! Python side keeps the manager.ps1 arms until the Windows install moves to
//! the shell (docs/flask-retirement-plan.md keeps that boundary honest).
#![cfg_attr(windows, allow(dead_code, unused_imports))]

use axum::extract::{Request, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

use crate::config_read::{json_status, paths, serve_local};
use crate::proxy;
use crate::stack_backup;
use crate::totals_ledger::{local_tm, now_epoch};
use crate::updater;

const RESTART_CONFIRM_SECS: f64 = 3.0; // app.py l.10606
pub(crate) const UNIT_FAMILIES: [&str; 2] = ["vllm-manager", "llm-manager"]; // app.py l.6382

/// app.py `_active_unit_family` (l.6391): which family actually has a live
/// `-backend` unit; None when neither does (an ad-hoc run, no service install).
/// Shared with the Networking toggle (auth_write), which aims at
/// `<fam>-backend <fam>-frontend` and must see the same family the updater
/// would restart.
#[cfg(unix)]
pub(crate) fn active_unit_family() -> Option<&'static str> {
    for candidate in UNIT_FAMILIES {
        let unit = format!("{candidate}-backend");
        let out = std::process::Command::new("systemctl")
            .args(["--user", "is-active", &unit])
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
        // Python swallows any failure here (missing systemctl, timeout) and
        // keeps looking.
        if out.as_deref() == Some("active") {
            return Some(candidate);
        }
    }
    None
}

/// Python `s[:n]` — character count, not bytes.
fn py_head(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// Python `s[-n:]`.
fn py_tail(s: &str, n: usize) -> String {
    let chars: Vec<char> = s.chars().collect();
    let start = chars.len().saturating_sub(n);
    chars[start..].iter().collect()
}

/// datetime.now().isoformat(timespec='seconds') in local time.
fn iso_now() -> String {
    match local_tm(now_epoch()) {
        Some((y, mo, d, h, mi, s)) => format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}"),
        None => String::new(),
    }
}

/// date.today().isoformat()
fn today() -> String {
    match local_tm(now_epoch()) {
        Some((y, mo, d, _, _, _)) => format!("{y:04}-{mo:02}-{d:02}"),
        None => String::new(),
    }
}

/// app.py `_is_git_checkout` (l.10699) — a real checkout AND a runnable git.
fn is_git_checkout(repo: &Path) -> bool {
    let (ok, out) = updater::git(repo, &["rev-parse", "--git-dir"], 30);
    ok && !out.trim().is_empty()
}

/// app.py `_bump_version` (l.10214).
fn bump_version(repo: &Path) -> String {
    let current = updater::version_local(repo);
    let parts: Vec<&str> = current.split('.').collect();
    let last = match parts.last() {
        Some(p) => p,
        None => return current,
    };
    let bumped = match last.trim().parse::<i64>() {
        Ok(v) => v + 1,
        Err(_) => return current, // ValueError arm: hand back the version unchanged
    };
    let mut new_parts: Vec<String> = parts.iter().map(|p| p.to_string()).collect();
    if let Some(tail) = new_parts.last_mut() {
        *tail = bumped.to_string();
    }
    let new = new_parts.join(".");
    // app.py swallows a write failure here and still reports the new version.
    let _ = std::fs::write(repo.join("VERSION"), format!("{new}\n{}\n", today()));
    new
}

fn history_file() -> Option<PathBuf> {
    Some(paths().config_dir.as_ref()?.join("update_history.json"))
}

/// app.py `_load_update_history` (l.10674): any error means no history.
fn load_history() -> Vec<Value> {
    let Some(f) = history_file() else { return Vec::new() };
    match std::fs::read_to_string(&f) {
        Ok(raw) => match serde_json::from_str::<Value>(&raw) {
            Ok(Value::Array(items)) => items,
            _ => Vec::new(),
        },
        Err(_) => Vec::new(),
    }
}

/// app.py `_save_update_history` (l.10681): keep the newest 10, indent=2.
fn save_history(hist: &[Value]) -> Result<(), String> {
    let f = history_file().ok_or_else(|| "no config dir".to_string())?;
    if let Some(parent) = f.parent() {
        std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let keep = &hist[hist.len().saturating_sub(10)..];
    let text = serde_json::to_string_pretty(keep).map_err(|e| e.to_string())?;
    std::fs::write(&f, text).map_err(|e| e.to_string())
}

/// app.py `_rollback_target` (l.10688): newest recorded pre-update commit
/// that is not the current HEAD.
fn rollback_target(repo: &Path) -> Option<Value> {
    let (ok, head) = updater::git(repo, &["rev-parse", "HEAD"], 30);
    if !ok {
        return None;
    }
    load_history()
        .iter()
        .rev()
        .find(|h| {
            let sha = h.get("sha").and_then(|v| v.as_str()).unwrap_or("");
            !sha.is_empty() && sha != head
        })
        .cloned()
}

/// app.py `_rebuild_frontend` (l.10573). On Windows the whole route relays,
/// so only the POSIX arm is compiled.
#[cfg(unix)]
fn rebuild_frontend(repo: &Path) -> (bool, String) {
    use std::process::{Command, Stdio};
    let dir = repo.join("frontend");
    let mut cmd = Command::new("bash");
    cmd.arg("build.sh")
        .current_dir(&dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let out = match spawn_collect(cmd, 600) {
        Some((rc, text)) => (rc == 0, text),
        // subprocess.run's timeout arm: Python raises TimeoutExpired and the
        // route's except reports str(e); the caller only shows the tail.
        None => (false, "build.sh timed out after 600s".into()),
    };
    out
}

/// Shared subprocess collector with a deadline: Python's
/// subprocess.run(capture_output, text=True, timeout=N) — combined
/// stdout+stderr, trimmed, and a launch failure reported as the exception
/// text (which is what the WinError-2 surface in app.py's comments is).
#[cfg(unix)]
fn spawn_collect(mut cmd: std::process::Command, timeout_s: u64) -> Option<(i32, String)> {
    use std::io::Read;
    use std::process::Stdio;
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return Some((127, e.to_string())),
    };
    let out_h = child.stdout.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let err_h = child.stderr.take().map(|mut p| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            let _ = p.read_to_end(&mut buf);
            buf
        })
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let rc = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s.code().unwrap_or(-1),
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => break -1,
        }
    };
    let stdout = out_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let stderr = err_h.map(|h| h.join().unwrap_or_default()).unwrap_or_default();
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&stdout),
        String::from_utf8_lossy(&stderr)
    );
    Some((rc, text.trim().to_string()))
}

/// app.py `_unit_names('backend')` (l.6404) plus the shell-side
/// `MANAGER_RESTART_UNITS` override (see the module doc).
#[cfg(unix)]
fn restart_units() -> Vec<String> {
    if let Ok(v) = std::env::var("MANAGER_RESTART_UNITS") {
        let units: Vec<String> = v.split_whitespace().map(|s| s.to_string()).collect();
        if !units.is_empty() {
            return units;
        }
    }
    let fam = active_unit_family().unwrap_or(UNIT_FAMILIES[0]);
    vec![format!("{fam}-backend")]
}

/// app.py `_request_backend_restart` (l.10609).
#[cfg(unix)]
fn request_backend_restart() -> Value {
    use std::process::{Command, Stdio};
    let Some(cfg) = paths().config_dir.clone() else {
        return json!({"requested": false, "failed": true, "command": "", "detail": "no config dir"});
    };
    let log = cfg.join("last_restart.log");
    let units = restart_units();
    let command = format!("systemctl --user restart {}", units.join(" "));
    let file = match std::fs::File::create(&log) {
        Ok(f) => f,
        Err(e) => {
            return json!({"requested": false, "failed": true, "command": command,
                          "detail": py_head(&format!("could not launch: {e}"), 200)})
        }
    };
    let err_handle = match file.try_clone() {
        Ok(f) => f,
        Err(e) => {
            return json!({"requested": false, "failed": true, "command": command,
                          "detail": py_head(&format!("could not launch: {e}"), 200)})
        }
    };
    let mut cmd = Command::new("systemctl");
    cmd.args(["--user", "restart"]).args(&units)
        .stdin(Stdio::null())
        .stdout(Stdio::from(file))
        .stderr(Stdio::from(err_handle));
    // pc.detached_kwargs(): start_new_session — the restart must survive the
    // process it replaces.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return json!({"requested": false, "failed": true, "command": command,
                          "detail": py_head(&format!("could not launch: {e}"), 200)})
        }
    };
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(RESTART_CONFIRM_SECS);
    loop {
        std::thread::sleep(std::time::Duration::from_millis(400));
        match child.try_wait() {
            Ok(Some(status)) => {
                let rc = status.code().unwrap_or(-1);
                let out = std::fs::read_to_string(&log).unwrap_or_default();
                let out = py_tail(&out.replace('\0', ""), 400).trim().to_string();
                if rc == 0 {
                    return json!({"requested": true, "failed": false, "command": command,
                                  "detail": "restart command finished cleanly"});
                }
                return json!({"requested": false, "failed": true, "command": command,
                              "detail": format!("exit {rc} {}", out.as_str())
                                  .trim().to_string()});
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    return json!({"requested": true, "failed": false, "command": command,
                                  "detail": format!(
                                      "still running after {}s: the restart was issued, not confirmed",
                                      RESTART_CONFIRM_SECS as i64)});
                }
            }
            Err(_) => {
                return json!({"requested": false, "failed": true, "command": command,
                              "detail": "the restart helper returned no process"});
            }
        }
    }
}

/// app.py `_build_warning` (l.10597).
fn build_warning(kind: &str, build_out: &str) -> String {
    format!(
        "{kind}, but the dashboard build failed — the code is updated and the service \
         restarted, while the UI may still show the previous version or a blank page. \
         Re-run frontend/build (it needs frontend/node_modules) to finish the update. \
         Last build output: {}",
        py_tail(build_out, 300)
    )
}

/// app.py `_restart_warning` (l.10658).
fn restart_warning(base: &str, restart: &Value) -> String {
    format!(
        "{base} The BACKEND RESTART FAILED: {}. The code on disk changed while the running \
         service did not, so the dashboard will keep showing the old build until it is \
         restarted by hand ({}).",
        restart.get("detail").and_then(|v| v.as_str()).unwrap_or(""),
        restart.get("command").and_then(|v| v.as_str()).unwrap_or("")
    )
}

#[cfg(unix)]
fn update_branch() -> String {
    match std::env::var("MANAGER_UPDATE_BRANCH") {
        Ok(v) if !v.trim().is_empty() => v.trim().to_string(),
        _ => "main".to_string(), // app.py l.10554 hardcodes 'main'
    }
}

#[cfg(unix)]
fn apply_local(repo: &Path) -> Response {
    if !is_git_checkout(repo) {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false,
                   "message": "This install is not a git checkout, so there is no update to \
                               pull. Update it by re-running install-manager.ps1 (Windows) or \
                               install.sh (Linux) instead."}),
        );
    }
    // Record the commit currently running as the rollback point.
    let (ok_head, head_sha) = updater::git(repo, &["rev-parse", "HEAD"], 30);
    if ok_head && !head_sha.is_empty() {
        let mut hist = load_history();
        hist.push(json!({"sha": head_sha.clone(),
                         "version": updater::version_local(repo),
                         "date": iso_now()}));
        let _ = save_history(&hist); // app.py: log_issue('update', ...) on failure
    }
    let _ = stack_backup::make_stack_backup("pre-update", &updater::version_local(repo));
    let _ = stack_backup::prune_stack_backups();
    // Discard any local (uncommitted) version bump so the pull cannot conflict.
    updater::git(repo, &["checkout", "--", "VERSION"], 30);
    let branch = update_branch();
    let (ok, out) = updater::git(
        repo,
        &["pull", "--ff-only", "--quiet", "origin", &branch],
        120,
    );
    if !ok {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false,
                   "message": format!("git pull failed (fast-forward only): {}", py_head(&out, 300))}),
        );
    }
    let version = bump_version(repo);
    let (build_ok, build_out) = rebuild_frontend(repo);
    let restart = request_backend_restart();
    let mut message = if build_ok {
        "Update applied — the UI is reloading.".to_string()
    } else {
        build_warning(&format!("Update applied to {version}"), &build_out)
    };
    if restart.get("failed").and_then(|v| v.as_bool()) == Some(true) {
        message = restart_warning(&message, &restart);
    }
    json_status(
        StatusCode::OK,
        json!({"success": true,
               "message": message,
               "version": version,
               "build": py_tail(&build_out, 500),
               "build_failed": !build_ok,
               "restart": restart}),
    )
}

#[cfg(unix)]
fn rollback_local(repo: &Path) -> Response {
    if !is_git_checkout(repo) {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false,
                   "message": "This install is not a git checkout, so there is nothing to roll \
                               back. Update it by re-running install-manager.ps1 (Windows) or \
                               install.sh (Linux) instead."}),
        );
    }
    let target = match rollback_target(repo) {
        Some(t) => t,
        None => {
            return json_status(
                StatusCode::BAD_REQUEST,
                json!({"success": false, "message": "No recorded pre-update commit to roll back to."}),
            )
        }
    };
    let sha = target.get("sha").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let (ok, _) = updater::git(repo, &["cat-file", "-e", &format!("{sha}^{{commit}}")], 30);
    if !ok {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "The recorded commit is no longer in this checkout."}),
        );
    }
    let (ok, _) = updater::git(repo, &["merge-base", "--is-ancestor", &sha, "HEAD"], 30);
    if !ok {
        return json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": "The recorded commit is not an ancestor of HEAD."}),
        );
    }
    let snap = match stack_backup::make_stack_backup("pre-rollback", &updater::version_local(repo)) {
        Ok(p) => p,
        Err(e) => {
            return json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false, "message": format!("Could not snapshot settings first: {e}")}),
            )
        }
    };
    let (ok, out) = updater::git(repo, &["reset", "--hard", &sha], 60);
    if !ok {
        return json_status(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({"success": false, "message": format!("git reset failed: {}", py_head(&out, 300))}),
        );
    }
    // reset --hard also reverted runtime state under config/ — put the current
    // settings back from the snapshot taken a second ago.
    let _ = stack_backup::restore_settings_from_snapshot(&snap, repo);
    // Trim history to points strictly older than the new HEAD.
    let trimmed: Vec<Value> = load_history()
        .into_iter()
        .filter(|h| {
            let h_sha = h.get("sha").and_then(|v| v.as_str()).unwrap_or("");
            updater::git(repo, &["merge-base", "--is-ancestor", h_sha, &sha], 30).0
        })
        .collect();
    let _ = save_history(&trimmed);
    let (build_ok, build_out) = rebuild_frontend(repo);
    let restart = request_backend_restart();
    let sha8 = py_head(&sha, 8);
    let mut message = if build_ok {
        "Rolled back — the UI is reloading.".to_string()
    } else {
        build_warning(&format!("Rolled back to {sha8}"), &build_out)
    };
    if restart.get("failed").and_then(|v| v.as_bool()) == Some(true) {
        message = restart_warning(&message, &restart);
    }
    json_status(
        StatusCode::OK,
        json!({"success": true,
               "message": message,
               "to_version": target.get("version").cloned().unwrap_or(Value::Null),
               "to_commit": sha8,
               "build": py_tail(&build_out, 500),
               "build_failed": !build_ok,
               "restart": restart}),
    )
}

pub async fn handle_apply(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    #[cfg(unix)]
    {
        // git pull (120 s) + frontend build (600 s) + the 3 s restart confirm
        // loop: all blocking, so off the worker task.
        let local = match paths().repo_dir.clone() {
            Some(repo) => match tokio::task::spawn_blocking(move || apply_local(&repo)).await {
                Ok(resp) => Some(resp),
                Err(_) => Some(json_status(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    json!({"success": false, "message": "update task failed"}),
                )),
            },
            None => None, // no checkout to update => the backend answers
        };
        serve_local(local, proxy, req).await
    }
    #[cfg(not(unix))]
    {
        // Windows keeps relaying: app.py owns manager.ps1's restart arms until
        // the Windows install runs on the shell.
        serve_local(None, proxy, req).await
    }
}

pub async fn handle_rollback(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    #[cfg(unix)]
    {
        let local = match paths().repo_dir.clone() {
            Some(repo) => match tokio::task::spawn_blocking(move || rollback_local(&repo)).await {
                Ok(resp) => Some(resp),
                Err(_) => Some(json_status(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    json!({"success": false, "message": "rollback task failed"}),
                )),
            },
            None => None,
        };
        serve_local(local, proxy, req).await
    }
    #[cfg(not(unix))]
    {
        serve_local(None, proxy, req).await
    }
}

/// POST /api/manager/restart (app.py l.6339 `restart_manager`) — "reload the
/// config without me having to touch a terminal". The dashboard edits
/// services.json on disk and this is what makes the backend notice.
///
/// Unlike the updater's restart (`_request_backend_restart`, l.10609) this one
/// has no log file and no confirm loop: a bare detached `systemctl --user
/// restart <backend units>`, and the answer is sent BEFORE the restart can
/// reach the answering process. Post-flip `MANAGER_RESTART_UNITS` makes it
/// replace the shell that owns :9000 instead of a Flask unit.
///
/// The only failure python can hit here is the spawn itself, and its message
/// names the exception class — FileNotFoundError when systemctl is missing,
/// PermissionError when the user unit socket is not reachable.
#[cfg(unix)]
fn restart_manager_local() -> Response {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};

    let units = restart_units();
    let mut cmd = Command::new("systemctl");
    cmd.args(["--user", "restart"])
        .args(&units)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // pc.detached_kwargs(): start_new_session, so the restart survives the
    // process it is replacing.
    cmd.process_group(0);
    match cmd.spawn() {
        Ok(_) => json_status(
            StatusCode::OK,
            json!({"success": true,
                   "message": "Manager backend restarting. The UI will reconnect in a few seconds."}),
        ),
        Err(e) => {
            let ty = match e.kind() {
                std::io::ErrorKind::NotFound => "FileNotFoundError",
                std::io::ErrorKind::PermissionDenied => "PermissionError",
                _ => "OSError",
            };
            json_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"success": false,
                       "message": format!("Failed to restart manager ({ty}); see Manager log")}),
            )
        }
    }
}

pub async fn handle_restart_manager(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    #[cfg(unix)]
    {
        serve_local(Some(restart_manager_local()), proxy, req).await
    }
    #[cfg(not(unix))]
    {
        // Windows relays: app.py's restart_manager_windows('backend') owns it.
        serve_local(None, proxy, req).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_bump_matches_bump_version() {
        let tree = crate::config_read::test_tree().to_path_buf();
        std::fs::create_dir_all(&tree).unwrap();
        std::fs::write(tree.join("VERSION"), "0.5.633\n2026-12-24\n").unwrap();
        assert_eq!(bump_version(&tree), "0.5.634");
        let written = std::fs::read_to_string(tree.join("VERSION")).unwrap();
        let lines: Vec<&str> = written.lines().collect();
        assert_eq!(lines[0], "0.5.634");
        assert_eq!(lines[1], today());
        // Non-numeric patch: app.py's ValueError arm returns it unchanged.
        std::fs::write(tree.join("VERSION"), "0.5.633-rc1\n").unwrap();
        assert_eq!(bump_version(&tree), "0.5.633-rc1");
    }

    #[test]
    fn py_slices_are_character_wise() {
        assert_eq!(py_head("héllo wörld", 3), "hél");
        assert_eq!(py_tail("abcdefgh", 3), "fgh");
        assert_eq!(py_tail("ab", 500), "ab");
    }

    #[test]
    fn history_round_trip_keeps_ten() {
        let tree = crate::config_read::test_tree();
        std::fs::create_dir_all(tree).unwrap();
        let hist: Vec<Value> = (0..13)
            .map(|i| json!({"sha": format!("sha{i}"), "version": "0.5.1", "date": "2027-01-01T00:00:00"}))
            .collect();
        save_history(&hist).unwrap();
        let back = load_history();
        assert_eq!(back.len(), 10);
        assert_eq!(back[0]["sha"], "sha3"); // hist[-10:]
        let raw = std::fs::read_to_string(tree.join("update_history.json")).unwrap();
        assert!(raw.starts_with("[\n  {\n    \"sha\": \"sha3\","), "{raw}");
    }
}
