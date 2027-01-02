//! G.5: the ComfyUI launcher cluster answered by the shell
//! (`MANAGER_COMFYUI_OWNER=shell`).
//!
//! 1:1 port of app.py `start_comfyui` / `stop_comfyui` (l.16512-16703) plus
//! the matcher helpers they lean on. The matcher itself is not duplicated —
//! media_track.rs already mirrors `_comfyui_cmdline_match` /
//! `_find_comfyui_servers` byte-for-byte from the D.10 phase, and G.5
//! reuses it (one matcher to rule them all: a divergence between the stop
//! matcher and the status matcher is exactly the "answered 'killed' while
//! the server keeps listening" bug the docstrings warn about).
//!
//! Flag OFF or Windows => relay untouched (routes registered cfg(unix) in
//! lib.rs). The launch is detached (process_group(0)) exactly like the
//! OV children, so a shell restart never takes ComfyUI down — the Manager
//! never owns it across restarts, only within a session.

use std::collections::{BTreeSet, HashMap};
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use axum::extract::{ConnectInfo, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};

use crate::config_read::json_status;
use crate::config_write::relay_untouched;
use crate::gpu_state;
use crate::inst_probe::venv_python;
use crate::media_track::{comfyui_cmdline_match, listen_inodes, socket_inodes_of};
use crate::proxy;
use crate::procs;

pub const COMFY_PORT: u16 = 8188;

pub fn activated() -> bool {
    matches!(
        std::env::var("MANAGER_COMFYUI_OWNER").ok().as_deref(),
        Some(v) if v == "shell"
    )
}

// ------------------------------------------------------------------ engine

/// `_find_comfyui_pids` — union of listener-side pids and the plain
/// cmdline scan (NOT the servers() fallback: the pids route wants both).
pub(crate) fn find_comfyui_pids() -> Vec<u32> {
    let mut pids = BTreeSet::new();
    let listeners = listen_inodes();
    // Fresh scan: python's _find_comfyui_pids calls process_iter directly —
    // no snapshot window — so a child spawned moments ago IS visible on the
    // very next stop.
    let snap = procs::proc_snapshot_fresh();
    if !listeners.is_empty() {
        for (pid, cmd) in snap.iter() {
            if !comfyui_cmdline_match(cmd) {
                continue;
            }
            if socket_inodes_of(*pid)
                .iter()
                .any(|ino| listeners.contains_key(ino))
            {
                pids.insert(*pid);
            }
        }
    }
    for (pid, cmd) in snap.iter() {
        if comfyui_cmdline_match(cmd) {
            pids.insert(*pid);
        }
    }
    pids.into_iter().collect()
}

fn all_pids() -> Vec<u32> {
    let mut out = Vec::new();
    if let Ok(rd) = std::fs::read_dir("/proc") {
        for ent in rd.flatten() {
            if let Ok(pid) = ent.file_name().to_string_lossy().parse::<u32>() {
                out.push(pid);
            }
        }
    }
    out
}

/// Field 4 of /proc/<pid>/stat (PPid); state after the LAST ')' guard.
fn ppid_of(pid: u32) -> Option<u32> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let rest = stat.rsplit(')').next()?;
    rest.split_whitespace().nth(2)?.parse().ok()
}

/// psutil ' '.join(cmdline()): NUL-separated argv joined with spaces.
fn cmdline_of(pid: u32) -> Option<String> {
    let raw = std::fs::read(format!("/proc/{pid}/cmdline")).ok()?;
    if raw.is_empty() {
        return None;
    }
    let s: String = raw
        .split(|b| *b == 0)
        .filter(|a| !a.is_empty())
        .map(|a| String::from_utf8_lossy(a).into_owned())
        .collect::<Vec<_>>()
        .join(" ");
    Some(s)
}

/// psutil `Process(pid).children(recursive=True)`: every pid whose PPid
/// chain lands on any root. Scan once; the tree is walked over that map
/// (a process that execs mid-walk is the same failure mode psutil has).
fn descendants(roots: &[u32]) -> Vec<u32> {
    let mut kids: HashMap<u32, Vec<u32>> = HashMap::new();
    for pid in all_pids() {
        if let Some(ppid) = ppid_of(pid) {
            kids.entry(ppid).or_default().push(pid);
        }
    }
    let mut out = Vec::new();
    let mut stack: Vec<u32> = roots.to_vec();
    while let Some(pid) = stack.pop() {
        if let Some(children) = kids.get(&pid) {
            for c in children {
                if *c != pid {
                    out.push(*c);
                    stack.push(*c);
                }
            }
        }
    }
    out
}

/// psutil status == STATUS_ZOMBIE: field 3 of /proc/<pid>/stat.
fn zombie(pid: u32) -> bool {
    let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
        return true; // vanished counts as "nothing to kill"
    };
    // comm is parenthesized and can contain spaces/parens: state follows
    // the LAST ')'.
    match stat.rsplit(')').next() {
        Some(rest) => rest.trim_start().starts_with('Z'),
        None => false,
    }
}

fn sig(pid: u32, sig: i32) {
    #[cfg(unix)]
    unsafe {
        libc::kill(pid as i32, sig);
    }
    #[cfg(not(unix))]
    {
        let _ = (pid, sig);
    }
}

/// stop_comfyui: roots -> tree -> SIGTERM all -> 3 s -> SIGKILL survivors
/// (skip zombies). Answer is the sorted set of every pid touched.
async fn stop_body() -> Value {
    let roots = find_comfyui_pids();
    if roots.is_empty() {
        return json!({"ok": false, "error": "ComfyUI not running", "pids": []});
    }
    let mut pids: Vec<u32> = roots.clone();
    pids.extend(descendants(&roots));
    for pid in &pids {
        sig(*pid, libc::SIGTERM as i32);
    }
    tokio::time::sleep(Duration::from_secs(3)).await;
    for pid in &pids {
        if zombie(*pid) {
            continue;
        }
        sig(*pid, libc::SIGKILL as i32);
    }
    let killed: BTreeSet<u32> = pids.into_iter().collect();
    json!({"ok": true, "killed": killed.into_iter().collect::<Vec<_>>()})
}

/// tc_security.safe_path (posix arm): `~?[A-Za-z0-9+@._/-]{1,300}` fullmatch,
/// else UnsafeValue(f'invalid {field}: no spaces or shell metacharacters
/// allowed'). Returns the expanded+absolute path string.
/// security.safe_path — the same allow-list the model pull jobs use for a
/// request-supplied download dir. Shared rather than duplicated.
pub(crate) fn safe_path(value: &str, field: &str) -> Result<String, String> {
    let chars: Vec<char> = value.chars().collect();
    let ok_len = !chars.is_empty() && chars.len() <= 300;
    let ok_body = chars
        .iter()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '@' | '.' | '_' | '/' | '-'));
    let starts_tilde = chars.first() == Some(&'~');
    let body_ok = if starts_tilde {
        ok_len && chars[1..].iter().all(|c| {
            c.is_ascii_alphanumeric() || matches!(c, '+' | '@' | '.' | '_' | '/' | '-')
        })
    } else {
        ok_len && ok_body
    };
    if !body_ok {
        return Err(format!(
            "invalid {field}: no spaces or shell metacharacters allowed"
        ));
    }
    Ok(abspath(&expanduser(value)))
}

/// os.path.expanduser for the '~' / '~/...' forms the regex admits.
fn expanduser(p: &str) -> String {
    if p == "~" {
        return home().to_string_lossy().into_owned();
    }
    if let Some(rest) = p.strip_prefix("~/") {
        return format!("{}/{}", home().to_string_lossy(), rest);
    }
    p.to_string()
}

/// os.path.abspath: join cwd for relative, then normalize `.`/`..`
/// textually (no symlink resolution — same as Python).
fn abspath(p: &str) -> String {
    let path = Path::new(p);
    let joined = if path.is_relative() {
        std::env::current_dir()
            .unwrap_or_default()
            .join(path)
    } else {
        path.to_path_buf()
    };
    let mut out: Vec<&std::ffi::OsStr> = Vec::new();
    for comp in joined.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                if !out.is_empty() && out.last() != Some(&std::ffi::OsStr::new("/")) {
                    out.pop();
                }
            }
            Component::RootDir => out.push(std::ffi::OsStr::new("/")),
            Component::Normal(c) => out.push(c),
            Component::Prefix(_) => {}
        }
    }
    let abs = joined.is_absolute();
    let parts: Vec<String> = out
        .iter()
        .copied()
        .filter(|c| *c != std::ffi::OsStr::new("/"))
        .map(|c| c.to_string_lossy().into_owned())
        .collect();
    let s = parts.join("/");
    if abs {
        format!("/{s}")
    } else {
        s
    }
}

/// os.path.realpath, python-style: missing tails resolve TEXTUALLY (a
/// nonexistent '~/no-checkout' still sits under home). Canonicalize only
/// the deepest existing prefix, append the rest verbatim.
fn realpath(p: &Path) -> PathBuf {
    let mut cur = p.to_path_buf();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    let mut resolved = loop {
        if let Ok(r) = std::fs::canonicalize(&cur) {
            break r;
        }
        match (cur.file_name(), cur.parent()) {
            (Some(n), Some(par)) => {
                tail.push(n.to_os_string());
                cur = par.to_path_buf();
            }
            _ => break cur.clone(),
        }
    };
    for n in tail.into_iter().rev() {
        resolved.push(n);
    }
    resolved
}

/// tc_security.under_root: realpath(path).startswith(realpath(root) + sep).
fn under_root(path: &Path, root: &Path) -> bool {
    let rp = realpath(path);
    let rr = realpath(root);
    rp.starts_with(&rr) && rp != rr
}

fn home() -> PathBuf {
    std::env::var_os("HOME").map(PathBuf::from).unwrap_or_default()
}

/// app.py `_comfy_python`: the checkout venv's interpreter, but only if it
/// resolves inside the checkout.
fn comfy_python(comfy_dir: &Path) -> Option<String> {
    let prog = venv_python(&comfy_dir.join(".venv"));
    if !under_root(&prog, comfy_dir) {
        return None;
    }
    Some(prog.to_string_lossy().into_owned())
}

/// start_comfyui. Body: {gpu?: int | list[int], dir?: str}.
async fn start_body(body: Map<String, Value>) -> (StatusCode, Value) {
    // gpu gate (exact validation order and message).
    let gpu = body.get("gpu");
    let valid_idx = |v: &Value| v.as_i64().is_some_and(|i| i >= 0) && !v.is_boolean();
    let gpu_idx: Vec<i64> = match gpu {
        None => vec![],
        Some(v) if v.is_null() => vec![],
        Some(v) if valid_idx(v) => vec![v.as_i64().unwrap()],
        Some(Value::Array(list)) if list.is_empty() => vec![],
        Some(Value::Array(list))
            if !list.is_empty() && list.iter().all(|v| valid_idx(v)) =>
        {
            let mut s: Vec<i64> = list.iter().map(|v| v.as_i64().unwrap()).collect();
            s.sort();
            s.dedup();
            s
        }
        _ => {
            return (
                StatusCode::from_u16(400).unwrap(),
                json!({"success": false,
                       "message": "gpu must be a non-negative integer index, or a list of indices for both cards"}),
            );
        }
    };

    let pids = find_comfyui_pids();
    if !pids.is_empty() {
        return (
            StatusCode::from_u16(400).unwrap(),
            json!({"success": false,
                   "message": format!("ComfyUI is already running (pid {}) — stop it first", pids[0])}),
        );
    }

    // Port 8188 must be free (or already a ComfyUI the matcher missed —
    // which the previous gate just caught, so here: free or refuse).
    if let Some(holder) = listener_on_port(COMFY_PORT) {
        let cmd = cmdline_of(holder).unwrap_or_default();
        if !comfyui_cmdline_match(&cmd) {
            return (
                StatusCode::from_u16(400).unwrap(),
                json!({"success": false, "message": "Port 8188 is in use by another process"}),
            );
        }
    }

    let raw_dir = body
        .get("dir")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or("~/ComfyUI-plain");
    let comfy_dir_s = match safe_path(raw_dir, "dir") {
        Ok(s) => s,
        Err(msg) => {
            return (
                StatusCode::from_u16(400).unwrap(),
                json!({"success": false, "message": msg}),
            );
        }
    };
    let comfy_dir = PathBuf::from(&comfy_dir_s);
    let roots: Vec<PathBuf> =
        vec![home(), PathBuf::from("/data"), PathBuf::from("/mnt"), PathBuf::from("/media")];
    if !roots.iter().any(|r| under_root(&comfy_dir, r)) {
        return (
            StatusCode::from_u16(400).unwrap(),
            json!({"success": false,
                   "message": "dir must live under your home folder or a /data, /mnt, /media mount"}),
        );
    }
    if !comfy_dir.join("main.py").exists() {
        return (
            StatusCode::from_u16(400).unwrap(),
            json!({"success": false,
                   "message": format!("No ComfyUI checkout at {} — install it first", comfy_dir.display())}),
        );
    }
    if !venv_python(&comfy_dir.join(".venv")).exists() {
        return (
            StatusCode::from_u16(400).unwrap(),
            json!({"success": false,
                   "message": format!("No venv at {} — install ComfyUI first", comfy_dir.display())}),
        );
    }
    let comfy_py = match comfy_python(&comfy_dir) {
        Some(p) => p,
        None => {
            return (
                StatusCode::from_u16(400).unwrap(),
                json!({"success": false,
                       "message": "that ComfyUI venv does not live inside the checkout — refusing to launch it"}),
            );
        }
    };

    let mut cmd: Vec<String> = vec![
        comfy_py,
        "-s".into(),
        "-u".into(),
        "main.py".into(),
        "--disable-assets".into(),
        "--reserve-vram".into(),
        "3".into(),
    ];
    // cpu_only: no picked index has a real accelerator behind it.
    let card_vals = gpu_state::local_cards();
    let cards: HashMap<i64, &Value> = card_vals
        .iter()
        .filter_map(|g| g.get("index").and_then(|i| i.as_i64()).map(|i| (i, g)))
        .collect();
    let cpu_only = !gpu_idx
        .iter()
        .any(|i| cards.get(i).and_then(|g| g.get("vendor")).and_then(|v| v.as_str())
            .is_some_and(|v| v == "amd" || v == "nvidia"));
    if cpu_only {
        cmd.push("--cpu".into());
    }

    let desktop_paths = home().join(".local/share/comfyui-desktop-2/instance-model-paths");
    if desktop_paths.is_dir() {
        let mut yamls: Vec<PathBuf> = std::fs::read_dir(&desktop_paths)
            .map(|rd| {
                rd.filter_map(|e| e.ok())
                    .map(|e| e.path())
                    .filter(|p| p.extension().map(|x| x == "yaml").unwrap_or(false))
                    .collect()
            })
            .unwrap_or_default();
        yamls.sort();
        if let Some(last) = yamls.last() {
            cmd.push("--extra-model-paths-config".into());
            cmd.push(last.to_string_lossy().into_owned());
        }
    }
    let shared = home().join("ComfyUI-Shared");
    if shared.is_dir() {
        cmd.push("--input-directory".into());
        cmd.push(shared.join("input").to_string_lossy().into_owned());
        cmd.push("--output-directory".into());
        cmd.push(shared.join("output").to_string_lossy().into_owned());
    }

    // Launch: detached, own group, log append at ~/logs/comfyui.log, cwd =
    // checkout, GPU visibility env, no manager-python leakage.
    let log_dir = home().join("logs");
    let _ = std::fs::create_dir_all(&log_dir);
    let log_file = log_dir.join("comfyui.log");
    let lf = match std::fs::OpenOptions::new().append(true).create(true).open(&log_file) {
        Ok(f) => f,
        Err(e) => {
            return (
                StatusCode::from_u16(500).unwrap(),
                json!({"success": false,
                       "message": format!("Failed to launch ComfyUI: {e}")}),
            );
        }
    };
    let lf_err = match lf.try_clone() {
        Ok(f) => Ok(f),
        Err(_) => std::fs::OpenOptions::new()
            .append(true)
            .create(true)
            .open(&log_file),
    };
    let lf_err = match lf_err {
        Ok(f) => f,
        Err(e) => {
            return (
                StatusCode::from_u16(500).unwrap(),
                json!({"success": false,
                       "message": format!("Failed to launch ComfyUI: {e}")}),
            );
        }
    };
    let mut c = std::process::Command::new(&cmd[0]);
    c.args(&cmd[1..])
        .current_dir(&comfy_dir)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::from(lf))
        .stderr(std::process::Stdio::from(lf_err))
        .env("HIP_VISIBLE_DEVICES", gpu_idx.iter().map(|i| i.to_string()).collect::<Vec<_>>().join(","))
        .env("CUDA_VISIBLE_DEVICES", gpu_idx.iter().map(|i| i.to_string()).collect::<Vec<_>>().join(","))
        .env("GPU_RESOURCE_CACHE_SIZE", "0")
        .env_remove("PYTHONPATH")
        .env_remove("VIRTUAL_ENV")
        .env_remove("PYTHONUNBUFFERED");
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        c.process_group(0);
    }
    let spawned = match c.spawn() {
        Ok(p) => p,
        Err(e) => {
            let text = e.to_string();
            return (
                StatusCode::from_u16(500).unwrap(),
                json!({"success": false, "message": format!("Failed to launch ComfyUI: {text}")}),
            );
        }
    };
    let pid = spawned.id();

    let gpu_out: Option<Value> = if gpu_idx.len() == 1 {
        Some(json!(gpu_idx[0]))
    } else if gpu_idx.is_empty() {
        None
    } else {
        Some(json!(gpu_idx))
    };
    let where_s = if cpu_only {
        if gpu_idx.is_empty() {
            "CPU (this box reports no accelerator to select)".to_string()
        } else {
            format!("CPU (no accelerator behind device index {})", gpu_idx[0])
        }
    } else if gpu_idx.len() == 1 {
        format!("GPU {}", gpu_idx[0])
    } else {
        format!(
            "GPUs {}+{} (node device inputs pin sections to either card)",
            gpu_idx[0],
            gpu_idx[gpu_idx.len() - 1]
        )
    };
    (
        StatusCode::from_u16(200).unwrap(),
        json!({"success": true, "pid": pid, "gpu": gpu_out, "dir": comfy_dir_s,
               "message": format!("ComfyUI starting on {where_s} (pid {pid}) — the UI polls the server, give it ~10s")}),
    )
}

/// pid holding a TCP LISTEN on `port` (v4+v6), if any.
fn listener_on_port(port: u16) -> Option<u32> {
    let want: Vec<u64> = listen_inodes()
        .into_iter()
        .filter(|(_, p)| *p == port)
        .map(|(ino, _)| ino)
        .collect();
    if want.is_empty() {
        return None;
    }
    all_pids()
        .into_iter()
        .find(|pid| socket_inodes_of(*pid).iter().any(|i| want.contains(i)))
}

// ------------------------------------------------------------------ routes

async fn body_json(req: axum::extract::Request) -> Value {
    let bytes = match axum::body::to_bytes(req.into_body(), 1_000_000).await {
        Ok(b) => b,
        Err(_) => return Value::Null,
    };
    serde_json::from_slice(&bytes).unwrap_or(Value::Null)
}

pub async fn handle_stop(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    json_status(StatusCode::OK, stop_body().await)
}

pub async fn handle_start(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    // Answering this from the shell skips Flask's before_request, so the
    // wall has to run here: relayed traffic used to pass it on the way in.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    let data = body_json(req).await;
    let body = data.as_object().cloned().unwrap_or_default();
    let (code, payload) = start_body(body).await;
    json_status(code, payload)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn safe_path_accepts_and_rejects_like_python() {
        assert!(safe_path("~/ComfyUI-plain", "dir").is_ok());
        assert!(safe_path("/data/Comfy UI", "dir").is_err()); // space
        assert!(safe_path("/data/Comfy;rm", "dir").is_err()); // metachar
        assert!(safe_path("", "dir").is_err()); // empty (fullmatch {1,300})
        let s = safe_path("~/x/../y", "dir").unwrap();
        assert!(s.ends_with("/y") && !s.contains("..")); // abspath normalizes
    }

    #[test]
    fn abspath_matches_python_semantics() {
        assert_eq!(abspath("/a/./b/../c"), "/a/c");
        assert_eq!(abspath("/../x"), "/x"); // abspath keeps the root
    }

    #[test]
    fn zombie_probe_handles_parenthesized_comm() {
        // Our own process: state is R/S, never Z, and comm may contain ')'.
        assert!(!zombie(std::process::id()));
        assert!(zombie(u32::MAX)); // vanished -> nothing to kill
    }

    #[test]
    fn descendants_walks_ppid_chain_without_cycles() {
        let me = std::process::id();
        let d = descendants(&[me]);
        assert!(!d.contains(&me));
    }
}
