//! Phase G.4: the OpenViking cluster, answered by the shell.
//!
//! `MANAGER_OPENVIKING_OWNER=shell` hands the whole cluster — the power
//! toggle, the mode handover, the autostart verbs, the manager-mode children,
//! and the supervision loop — to this process. app.py stands both of its
//! hands off under the same flag (watchdog `openviking_supervise()` skipped,
//! its atexit child-stop skipped), so exactly ONE process restarts or stops
//! the children. Without the flag every route relays untouched and this
//! module is dormant — byte-identical to the pre-G.4 shell.
//!
//! The detection side (the card's state) already lives here since G.3a
//! (inst_probe::detect_openviking); this file is the write/supervise side:
//! a port of installer.py's openviking_* engine (l.2173-2600) with the
//! exact strings the card compares.
//!
//! Windows: never registered — the generic relay answers, exactly like the
//! ledger/peers routes pre-flag. The module is cfg(unix) so the Windows
//! cross-check never sees a POSIX process-management call.

#![cfg(unix)]

use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::extract::{ConnectInfo, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde_json::{json, Map, Value};

use crate::config_read::json_status;
use crate::config_write::{py_dump, relay_untouched};
use crate::inst_probe::{
    detect_openviking, home, local_iso, openviking_mode, openviking_owner,
    openviking_units_installed, py_trunc, run_cmd, which,
};
use crate::proxy;

// installer.py constants (l.2181-2190), verbatim values.
const UNITS: [&str; 2] = ["openviking-server.service", "openviking-embed.service"];
const ORDER: [&str; 2] = ["embed", "server"]; // embedder first: the server calls it
const RESTART_WINDOW_S: f64 = 1800.0;
const RESTART_MAX: usize = 5;

/// MANAGER_OPENVIKING_OWNER=shell (read once, at startup — changing it
/// means a restart of both processes, the same rule as the F.1/P0 flags).
pub(crate) fn owner_flag() -> bool {
    std::env::var("MANAGER_OPENVIKING_OWNER")
        .map(|v| v.trim().to_lowercase() == "shell")
        .unwrap_or(false)
}

// ------------------------------------------------------------------ state

fn children() -> &'static Mutex<BTreeMap<String, Child>> {
    static C: OnceLock<Mutex<BTreeMap<String, Child>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(BTreeMap::new()))
}

fn restarts() -> &'static Mutex<Vec<f64>> {
    static R: OnceLock<Mutex<Vec<f64>>> = OnceLock::new();
    R.get_or_init(|| Mutex::new(Vec::new()))
}

fn state_file() -> PathBuf {
    home().join(".openviking").join("manager_mode.json")
}

fn pid_file() -> PathBuf {
    home().join(".openviking").join("manager_children.json")
}

fn unit_path(unit: &str) -> PathBuf {
    home().join(".config").join("systemd").join("user").join(unit)
}

fn now_epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn pid_alive(pid: u32) -> bool {
    // Same shape as platform_compat.pid_alive: the pid counts unless its
    // status reads Z (a stopped-but-unreaped leader is not 'running').
    let stat = match std::fs::read(format!("/proc/{pid}/stat")) {
        Ok(b) => b,
        Err(_) => return false,
    };
    let s = String::from_utf8_lossy(&stat);
    match s.rfind(')') {
        Some(i) => !s[i + 1..].trim_start().starts_with('Z'),
        None => true,
    }
}

fn zombie(pid: u32) -> bool {
    let stat = match std::fs::read(format!("/proc/{pid}/stat")) {
        Ok(b) => b,
        Err(_) => return false,
    };
    let s = String::from_utf8_lossy(&stat);
    match s.rfind(')') {
        Some(i) => s[i + 1..].trim_start().starts_with('Z'),
        None => false,
    }
}

// --------------------------------------------------- process-group control
// platform_compat.kill_group / kill_tree, POSIX branches. Our long-running
// children start with process_group(0), so the pid IS the group.

fn group_alive(pgid: u32) -> bool {
    if unsafe { libc::getpgid(pgid as libc::pid_t) } == -1 {
        return false;
    }
    if !zombie(pgid) {
        return true;
    }
    // Zombie leader (we spawned it and have not reaped it): the group is
    // alive only if some member of it still is. _group_has_live_member.
    let entries = match std::fs::read_dir("/proc") {
        Ok(e) => e,
        Err(_) => return false,
    };
    for e in entries.flatten() {
        let pid: u32 = match e.file_name().to_string_lossy().parse() {
            Ok(p) => p,
            Err(_) => continue,
        };
        if pid == pgid {
            continue;
        }
        if unsafe { libc::getpgid(pid as libc::pid_t) } == pgid as libc::pid_t && !zombie(pid) {
            return true;
        }
    }
    false
}

fn kill_group(pgid: u32, grace: f64) -> bool {
    let rc = unsafe { libc::killpg(pgid as libc::pid_t, libc::SIGTERM) };
    if rc == -1 {
        // ProcessLookupError / PermissionError equivalent.
        return false;
    }
    if grace <= 0.0 {
        return true;
    }
    let deadline = Instant::now() + Duration::from_secs_f64(grace);
    while Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(100));
        if !group_alive(pgid) {
            return true;
        }
    }
    unsafe {
        libc::killpg(pgid as libc::pid_t, libc::SIGKILL);
    }
    true
}

pub(crate) fn kill_tree(pid: u32) -> bool {
    if !group_alive(pid) {
        return false;
    }
    kill_group(pid, 5.0);
    true
}

// --------------------------------------------------------------- commands

/// installer._ov_path_arg: quote a path for the command strings (a home
/// with a space in it is exec material, not just display material).
fn ov_path_arg(p: &Path) -> String {
    let s = p.to_string_lossy();
    if s.contains(' ') {
        format!("\"{s}\"")
    } else {
        s.into_owned()
    }
}

/// shlex.split(cmd) — the POSIX lexer, enough for exec material: words,
/// single/double quotes, backslash escapes. (Python raises on an unbalanced
/// quote; the unit ExecStart lines this parses are machine-written, and a
/// hand edit that unbalances a quote produces a literal in the last word
/// rather than a crash — noted, not chased.)
pub(crate) fn shlex_posix(s: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut has = false;
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '\'' => {
                has = true;
                while let Some(c) = chars.next() {
                    if c == '\'' {
                        break;
                    }
                    cur.push(c);
                }
            }
            '"' => {
                has = true;
                while let Some(c) = chars.next() {
                    if c == '"' {
                        break;
                    }
                    if c == '\\' {
                        match chars.peek() {
                            Some(n) if matches!(n, '"' | '\\' | '$' | '`') => {
                                cur.push(*n);
                                chars.next();
                            }
                            _ => cur.push('\\'),
                        }
                    } else {
                        cur.push(c);
                    }
                }
            }
            '\\' => {
                has = true;
                if let Some(n) = chars.next() {
                    cur.push(n);
                }
            }
            c if c.is_whitespace() => {
                if has {
                    out.push(std::mem::take(&mut cur));
                    has = false;
                }
            }
            c => {
                has = true;
                cur.push(c);
            }
        }
    }
    if has {
        out.push(cur);
    }
    out
}

fn venv_python(venv_dir: &Path) -> PathBuf {
    venv_dir.join("bin").join("python")
}

fn venv_bin(venv_dir: &Path, base: &str) -> PathBuf {
    venv_dir.join("bin").join(base)
}

/// installer.openviking_cmds (l.2264): what to exec to run Viking
/// ourselves, read from the unit files (a hand-edited ExecStart is what we
/// run, exactly like systemd would), falling back to the installer's paths.
fn cmds() -> Option<BTreeMap<String, String>> {
    let re = regex::Regex::new(r"(?m)^ExecStart=(.+)$").ok()?;
    let mut out = BTreeMap::new();
    for (name, unit) in [("embed", UNITS[1]), ("server", UNITS[0])] {
        let txt = std::fs::read_to_string(unit_path(unit)).unwrap_or_default();
        if let Some(m) = re.captures(&txt).and_then(|c| c.get(1)) {
            out.insert(name.into(), m.as_str().to_string());
        }
    }
    let ov = home().join(".openviking");
    let py = venv_python(&ov.join("venv"));
    if !out.contains_key("embed") && ov.join("embed_server.py").exists() && py.exists() {
        out.insert(
            "embed".into(),
            format!(
                "{} {}",
                ov_path_arg(&py),
                ov_path_arg(&ov.join("embed_server.py"))
            ),
        );
    }
    let srv = venv_bin(&ov.join("venv"), "openviking-server");
    if !out.contains_key("server") && ov.join("ov.conf").exists() && srv.exists() {
        out.insert(
            "server".into(),
            format!("{} --config {}", ov_path_arg(&srv), ov_path_arg(&ov.join("ov.conf"))),
        );
    }
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

// ------------------------------------------------------------ pid file

fn pidfile_read() -> BTreeMap<String, u32> {
    match serde_json::from_str::<Value>(&std::fs::read_to_string(pid_file()).unwrap_or_default()) {
        Ok(Value::Object(m)) => m
            .iter()
            .filter_map(|(k, v)| v.as_u64().map(|p| (k.clone(), p as u32)))
            .collect(),
        _ => BTreeMap::new(),
    }
}

fn pidfile_write() {
    // json.dumps of {name: pid} for the children we still hold AND that are
    // still running — same defaults (', ' / ': ') as py_dump.
    let mut pids = Map::new();
    if let Ok(mut kids) = children().lock() {
        for (name, kid) in kids.iter_mut() {
            if kid.try_wait().ok().flatten().is_none() {
                pids.insert(name.clone(), json!(kid.id()));
            }
        }
    }
    let _ = std::fs::create_dir_all(pid_file().parent().unwrap_or(Path::new("/")));
    let _ = std::fs::write(pid_file(), py_dump(&Value::Object(pids)));
}

// ------------------------------------------------------- children start/stop

fn warn(msg: &str) {
    // installer._ov_warn: journal line in app.py's WARNING[tag] form.
    println!("WARNING[openviking]: {msg}");
    let _ = std::io::stdout().flush();
}

fn embed_ready() -> bool {
    // urllib.request.urlopen('http://127.0.0.1:8091/health', timeout=2)
    // + json.loads(...).get('ready') truthy.
    let addr: std::net::SocketAddr = ([127, 0, 0, 1], 8091).into();
    let mut sock = match TcpStream::connect_timeout(&addr, Duration::from_secs(2)) {
        Ok(s) => s,
        Err(_) => return false,
    };
    let _ = sock.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = sock.set_write_timeout(Some(Duration::from_secs(2)));
    if sock
        .write_all(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:8091\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return false;
    }
    let mut body = String::new();
    let _ = sock.read_to_string(&mut body);
    match body.find('{').and_then(|i| serde_json::from_str::<Value>(&body[i..]).ok()) {
        Some(v) => match v.get("ready") {
            Some(Value::Bool(b)) => *b,
            Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(false),
            Some(Value::String(s)) => !s.is_empty(),
            Some(Value::Array(a)) => !a.is_empty(),
            Some(Value::Object(o)) => !o.is_empty(),
            _ => false,
        },
        None => false,
    }
}

/// installer.openviking_children_start (l.2396). reason 'restart' skips the
/// embedder health wait; `only` names one process, for a supervised restart.
fn children_start(reason: &str, only: Option<&str>) -> Result<(), String> {
    let cmds = match cmds() {
        Some(c) => c,
        None => {
            return Err("nothing to run: no OpenViking unit files and no \
                        ~/.openviking venv to start from"
                .into())
        }
    };
    let log_dir = home().join("logs");
    std::fs::create_dir_all(&log_dir)
        .map_err(|e| format!("could not create the log directory: {e}"))?;
    let mut notes: Vec<String> = Vec::new();
    let mut failed: Vec<String> = Vec::new();
    let mut order: Vec<&str> = Vec::new();
    for name in ORDER {
        if cmds.contains_key(name) && only.map_or(true, |o| o == name) {
            order.push(name);
        }
    }
    {
        let kids = children();
        let mut kids = kids.lock().map_err(|_| "children lock".to_string())?;
        for name in &order {
            if let Some(kid) = kids.get_mut(*name) {
                if kid.try_wait().ok().flatten().is_none() {
                    notes.push(format!("{name} already running"));
                    continue;
                }
            }
            let argv = shlex_posix(&cmds[*name]);
            if argv.is_empty() {
                failed.push(format!("{name}: args must not be empty"));
                continue;
            }
            let logf = log_dir.join(format!("openviking-{name}-child.log"));
            // stdout=lf, stderr=STDOUT: two append handles on the same file
            // are what a single lf gives in Python.
            let f_out = match std::fs::OpenOptions::new()
                .append(true)
                .create(true)
                .open(&logf)
            {
                Ok(f) => f,
                Err(e) => {
                    failed.push(format!("{name}: {e}"));
                    continue;
                }
            };
            let f_err = match std::fs::OpenOptions::new()
                .append(true)
                .create(true)
                .open(&logf)
            {
                Ok(f) => f,
                Err(e) => {
                    failed.push(format!("{name}: {e}"));
                    continue;
                }
            };
            let mut cmd = Command::new(&argv[0]);
            cmd.args(&argv[1..]);
            cmd.env("PYTHONUNBUFFERED", "1");
            cmd.current_dir(home().join(".openviking"));
            cmd.stdout(Stdio::from(f_out));
            cmd.stderr(Stdio::from(f_err));
            use std::os::unix::process::CommandExt;
            // pc.detached_kwargs(): start_new_session — the pid becomes the
            // group leader, which is what kill_group/kill_tree address.
            cmd.process_group(0);
            match cmd.spawn() {
                Ok(kid) => {
                    notes.push(format!("{name} started (pid {})", kid.id()));
                    kids.insert((*name).to_string(), kid);
                }
                Err(e) => failed.push(format!("{name}: {e}")),
            }
        }
    }
    if !failed.is_empty() && !notes.iter().any(|n| n.ends_with(')')) {
        return Err(py_trunc(&failed.join("; "), 300));
    }
    if !failed.is_empty() {
        warn(&format!("partial manager-mode start: {}", failed.join("; ")));
    }
    pidfile_write();
    // The embedder needs a moment before the server's first call to it.
    if order.contains(&"server") && reason != "restart" {
        for _ in 0..30 {
            if embed_ready() {
                break;
            }
            std::thread::sleep(Duration::from_secs(1));
        }
    }
    Ok(())
}

/// installer.openviking_children_stop (l.2442). Returns
/// (ok, error, stopped) — adopted pid-file pids first, then our handles.
fn children_stop() -> (bool, Option<String>, Vec<String>) {
    let adopted = pidfile_read();
    let mut stopped: Vec<String> = Vec::new();
    let mut failed: Vec<String> = Vec::new();
    for name in ["server", "embed"] {
        let pid = match adopted.get(name) {
            Some(p) => *p,
            None => continue,
        };
        if let Ok(kids) = children().lock() {
            if kids.contains_key(name) {
                continue; // we hold the handle; the handle path stops it
            }
        }
        if !pid_alive(pid) {
            continue;
        }
        kill_tree(pid);
        if pid_alive(pid) {
            failed.push(format!("{name}: pid {pid} survived the stop"));
        } else {
            stopped.push(format!("{name} (adopted)"));
        }
    }
    for name in ["server", "embed"] {
        let mut kid = match children().lock() {
            Ok(mut kids) => kids.remove(name),
            Err(_) => None,
        };
        let kid = match kid.take() {
            Some(k) => k,
            None => continue,
        };
        let mut kid = kid;
        if kid.try_wait().ok().flatten().is_some() {
            continue;
        }
        // proc.terminate() / proc.kill(): polite first, hard after the grace.
        unsafe {
            libc::kill(kid.id() as libc::pid_t, libc::SIGTERM);
        }
        for _ in 0..20 {
            if kid.try_wait().ok().flatten().is_some() {
                break;
            }
            std::thread::sleep(Duration::from_millis(500));
        }
        if kid.try_wait().ok().flatten().is_none() {
            let _ = kid.kill();
        }
        let _ = kid.wait();
        stopped.push(name.to_string());
    }
    pidfile_write();
    // Nothing of ours is running: the file goes too, so owner detection is
    // honest about what it sees.
    let any_alive = children()
        .lock()
        .map(|mut kids| kids.values_mut().any(|k| k.try_wait().ok().flatten().is_none()))
        .unwrap_or(false);
    if !any_alive {
        let _ = std::fs::remove_file(pid_file());
    }
    (
        failed.is_empty(),
        if failed.is_empty() {
            None
        } else {
            Some(py_trunc(&failed.join("; "), 300))
        },
        stopped,
    )
}

// ---------------------------------------------------- tracked / supervise

fn tracked_children() -> BTreeSet<String> {
    let mut names: BTreeSet<String> = BTreeSet::new();
    if let Ok(kids) = children().lock() {
        names.extend(kids.keys().cloned());
    }
    names.extend(pidfile_read().keys().cloned());
    names
}

fn children_alive() -> BTreeMap<String, bool> {
    let mut alive = BTreeMap::new();
    if let Ok(mut kids) = children().lock() {
        for (name, kid) in kids.iter_mut() {
            alive.insert(name.clone(), kid.try_wait().ok().flatten().is_none());
        }
    }
    for (name, pid) in pidfile_read() {
        alive.entry(name).or_insert_with(|| pid_alive(pid));
    }
    alive
}

/// installer.openviking_supervise (l.2551), called on the 15 s tick.
/// Returns the notes it journaled (the backend ALSO pushes those into the
/// alert bell; the shell's copy lives in its journal — see PORTING notes).
fn supervise() -> Vec<String> {
    let mut notes: Vec<String> = Vec::new();
    if openviking_mode() != "manager" {
        return notes;
    }
    // units_active: systemctl is-active, never remembered.
    if let Some(systemctl) = which("systemctl") {
        let argv: Vec<&str> = std::iter::once(systemctl.to_str().unwrap_or(""))
            .chain(["--user", "is-active"].into_iter())
            .chain(UNITS.into_iter())
            .collect();
        let (_rc, txt) = run_cmd(&argv, 10);
        if txt.split_whitespace().any(|w| w == "active") {
            // Someone gave the units to systemd underneath us. Two owners is
            // the failure this whole module exists to prevent: stand down.
            let holds = children()
                .lock()
                .map(|kids| !kids.is_empty())
                .unwrap_or(false);
            if holds {
                children_stop();
                let msg = "the systemd units are active, so the Manager released its own \
                           OpenViking children (one owner rule)"
                    .to_string();
                warn(&msg);
                notes.push(msg);
            }
            return notes;
        }
    }
    let alive = children_alive();
    let now = now_epoch();
    // Cap against a window, not a total: five tries per half hour, then the
    // Manager stops trying and the card carries the answer.
    if let Ok(mut r) = restarts().lock() {
        r.retain(|ts| now - ts < RESTART_WINDOW_S);
    }
    let tracked = tracked_children();
    for name in ORDER {
        if !tracked.contains(name) {
            continue;
        }
        if alive.get(name).copied().unwrap_or(false) {
            continue;
        }
        let count = match restarts().lock() {
            Ok(mut r) => {
                if r.len() >= RESTART_MAX {
                    continue;
                }
                r.push(now);
                r.len()
            }
            Err(_) => continue,
        };
        // openviking_children_start's return is not checked in Python either;
        // the note reports the attempt, the next tick sees the outcome.
        let _ = children_start("restart", Some(name));
        let msg = format!(
            "OpenViking {name} died; restarted by the Manager ({count}/{RESTART_MAX} in this window)"
        );
        warn(&msg);
        notes.push(msg);
    }
    notes
}

/// Boot the supervision loop when the flag says this process owns Viking.
/// Mirrors app.py's watchdog loop cadence: 25 s settle, then 15 s ticks.
pub(crate) fn spawn_if_owner() {
    if !owner_flag() {
        return;
    }
    tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(25)).await;
        loop {
            // Blocking (systemctl calls, kills with grace waits, health
            // probes): off the runtime threads.
            let _ = tokio::task::spawn_blocking(supervise).await;
            tokio::time::sleep(Duration::from_secs(15)).await;
        }
    });
}

/// The atexit analog: app.py's _openviking_child_care_shutdown stands down
/// under the same flag; this process stops the children it owns on its own
/// way out (systemd's KillMode=process leaves them to us).
pub(crate) fn on_sigterm() {
    if !owner_flag() {
        return;
    }
    if openviking_mode() != "manager" {
        return;
    }
    let (_ok, err, stopped) = children_stop();
    if !stopped.is_empty() {
        println!(
            "openviking: stopped Manager-owned children on shutdown: {}",
            stopped.join(", ")
        );
        let _ = std::io::stdout().flush();
    }
    if let Some(e) = err {
        warn(&format!("child shutdown: {e}"));
    }
}

// ------------------------------------------------------------- routes

fn activated() -> bool {
    owner_flag()
}

async fn body_json(req: axum::extract::Request) -> Value {
    let bytes = axum::body::to_bytes(req.into_body(), 1_048_576)
        .await
        .unwrap_or_default();
    // request.get_json(silent=True) or {}
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(v @ Value::Object(_)) => v,
        _ => Value::Object(Map::new()),
    }
}

fn detect_merged() -> Value {
    let mut resp = Map::new();
    resp.insert("success".into(), json!(true));
    if let Value::Object(d) = detect_openviking("") {
        for (k, v) in d {
            resp.insert(k, v);
        }
    }
    Value::Object(resp)
}

/// POST /api/installer/openviking/toggle — installer.openviking_toggle.
pub async fn handle_toggle(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let data = body_json(req).await;
    let action = data
        .get("action")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    match toggle(&action) {
        Err(msg) => json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        ),
        Ok(()) => json_status(StatusCode::OK, detect_merged()),
    }
}

fn toggle(action: &str) -> Result<(), String> {
    if action != "start" && action != "stop" {
        return Err("action must be start or stop".into());
    }
    if openviking_mode() == "manager" {
        if action == "start" {
            return children_start("", None).map(|_| ());
        }
        let (ok, err, _stopped) = children_stop();
        return if ok {
            Ok(())
        } else {
            Err(err.unwrap_or_else(|| "stop failed".into()))
        };
    }
    let Some(systemctl) = which("systemctl") else {
        return Err("no systemd units to start or stop here -- run OpenViking with \
                    the Manager instead (the card has that button)"
            .into());
    };
    // Unit order: start embedder first (server wants it up), stop server
    // first (so nothing calls the embedder mid-teardown).
    let units: Vec<&str> = if action == "start" {
        UNITS.iter().rev().copied().collect()
    } else {
        UNITS.to_vec()
    };
    let mut argv: Vec<&str> = vec![systemctl.to_str().unwrap_or(""), "--user", action];
    argv.extend(units);
    let (rc, txt) = run_cmd(&argv, 60);
    if rc != 0 {
        let msg = if txt.trim().is_empty() {
            format!("systemctl --user {action} failed")
        } else {
            txt.trim().to_string()
        };
        return Err(py_trunc(&msg, 300));
    }
    Ok(())
}

/// GET /api/installer/openviking/mode — the card's owner question.
pub async fn handle_mode_get(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return relay_untouched(proxy, req).await;
    }
    // Relayed, this path passed Flask's gate; answered here it must ask too.
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    json_status(
        StatusCode::OK,
        json!({
            "mode": openviking_mode(),
            "owner": openviking_owner(),
            "service_available": openviking_units_installed(),
            "cmds": cmds().is_some(),
        }),
    )
}

/// POST /api/installer/openviking/mode — installer.openviking_set_mode:
/// hand ownership to systemd or to the Manager, never both, in either
/// direction. The losing side is stopped AND un-enabled first.
pub async fn handle_mode_post(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return relay_untouched(proxy.clone(), req).await;
    }
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let data = body_json(req).await;
    let mode = data
        .get("mode")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    match set_mode(&mode) {
        Err((err, notes)) => {
            // log_issue('openviking', f'set mode {mode!r} failed: {err}')
            warn(&format!("set mode {mode:?} failed: {err}"));
            json_status(
                StatusCode::BAD_REQUEST,
                json!({"ok": false, "error": err, "notes": notes}),
            )
        }
        Ok(notes) => json_status(
            StatusCode::OK,
            json!({"ok": true, "mode": mode, "notes": notes, "owner": openviking_owner()}),
        ),
    }
}

fn set_mode(mode: &str) -> Result<Vec<String>, (String, Vec<String>)> {
    if mode != "service" && mode != "manager" {
        return Err((
            "mode must be \"service\" or \"manager\"".into(),
            Vec::new(),
        ));
    }
    let mut notes: Vec<String> = Vec::new();
    if mode == "manager" {
        if which("systemctl").is_some() && openviking_units_installed() {
            let systemctl = which("systemctl").unwrap();
            let mut argv: Vec<&str> =
                vec![systemctl.to_str().unwrap_or(""), "--user", "disable", "--now"];
            argv.extend(UNITS);
            let (rc, txt) = run_cmd(&argv, 60);
            if rc != 0 {
                let t = if txt.trim().is_empty() {
                    "systemctl failed".to_string()
                } else {
                    txt.trim().to_string()
                };
                return Err((
                    format!("could not hand the units over: {}", py_trunc(&t, 260)),
                    notes,
                ));
            }
            notes.push("systemd units stopped and un-enabled".into());
        }
        let (_ok, _err, stopped) = children_stop();
        if !stopped.is_empty() {
            notes.push(format!(
                "stopped leftover Manager children: {}",
                stopped.join(", ")
            ));
        }
        if let Err(err) = children_start("set-mode", None) {
            return Err((err, notes));
        }
        notes.push("running as children of the Manager".into());
    } else {
        if !openviking_units_installed() {
            return Err((
                "no OpenViking systemd units on this host -- install OpenViking first"
                    .into(),
                notes,
            ));
        }
        let (_ok, _err, stopped) = children_stop();
        if !stopped.is_empty() {
            notes.push(format!("stopped Manager children: {}", stopped.join(", ")));
        }
        let systemctl = which("systemctl").unwrap_or_default();
        let mut argv: Vec<&str> =
            vec![systemctl.to_str().unwrap_or(""), "--user", "enable", "--now"];
        argv.extend(UNITS);
        let (rc, txt) = run_cmd(&argv, 120);
        if rc != 0 {
            return Err((
                format!(
                    "systemctl --user enable --now failed: {}",
                    py_trunc(txt.trim(), 260)
                ),
                notes,
            ));
        }
        notes.push("systemd units enabled and started".into());
    }
    // _openviking_write_mode: write_text of {'mode', 'set_at': iso seconds}
    let f = state_file();
    let _ = std::fs::create_dir_all(f.parent().unwrap_or(Path::new("/")));
    let payload = json!({
        "mode": mode,
        "set_at": local_iso(SystemTime::now().duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs() as i64).unwrap_or(0)),
    });
    match std::fs::write(&f, py_dump(&payload)) {
        Ok(()) => Ok(notes),
        Err(e) => Err((format!("could not save the OpenViking mode: {e}"), notes)),
    }
}

/// POST /api/installer/openviking/autostart — installer.openviking_autostart.
pub async fn handle_autostart(
    State(proxy): State<proxy::Proxy>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    req: axum::extract::Request,
) -> Response {
    if !activated() {
        return relay_untouched(proxy.clone(), req).await;
    }
    let headers = req.headers().clone();
    if let Some(deny) = crate::wall::gate_shell_answer(&proxy, &headers, peer).await {
        return deny;
    }
    let data = body_json(req).await;
    let enabled = data.get("enabled").map(py_truthy).unwrap_or(false);
    match autostart(enabled) {
        Err(msg) => json_status(
            StatusCode::BAD_REQUEST,
            json!({"success": false, "message": msg}),
        ),
        Ok(()) => json_status(StatusCode::OK, detect_merged()),
    }
}

/// Python bool(x) on a JSON value.
fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn autostart(enabled: bool) -> Result<(), String> {
    if openviking_mode() == "manager" {
        return Err("the Manager runs OpenViking, so it starts whenever the \
                    Manager does -- to have it answer even when the Manager is \
                    closed, switch OpenViking to Run as a service first"
            .into());
    }
    let Some(systemctl) = which("systemctl") else {
        return Err("systemctl is not available".into());
    };
    let verb = if enabled { "enable" } else { "disable" };
    let mut argv: Vec<&str> = vec![systemctl.to_str().unwrap_or(""), "--user", verb];
    argv.extend(UNITS);
    let (rc, txt) = run_cmd(&argv, 30);
    if rc != 0 {
        let msg = if txt.trim().is_empty() {
            format!("systemctl --user {verb} failed")
        } else {
            txt.trim().to_string()
        };
        return Err(py_trunc(&msg, 300));
    }
    Ok(())
}

// ------------------------------------------------------------------ tests

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shlex_matches_the_exec_material_shapes() {
        assert_eq!(shlex_posix("a b\tc"), vec!["a", "b", "c"]);
        assert_eq!(shlex_posix("\"C:\\Users\\Some One\"/x y"), vec!["C:\\Users\\Some One/x", "y"]);
        assert_eq!(shlex_posix("'it''s' fine"), vec!["its", "fine"]);
        assert_eq!(shlex_posix("python -m uvicorn app:app --port 8091"),
                   vec!["python", "-m", "uvicorn", "app:app", "--port", "8091"]);
        assert_eq!(shlex_posix("\"quoted \\\" inner\" rest"),
                   vec!["quoted \" inner", "rest"]);
    }

    #[test]
    fn path_arg_quotes_only_spaces() {
        assert_eq!(ov_path_arg(Path::new("/home/j/x")), "/home/j/x");
        assert_eq!(ov_path_arg(Path::new("/home/a b/x")), "\"/home/a b/x\"");
    }

    #[test]
    fn py_truthy_matches_python_bool() {
        assert!(!py_truthy(&json!(null)));
        assert!(!py_truthy(&json!(false)));
        assert!(!py_truthy(&json!(0)));
        assert!(!py_truthy(&json!("")));
        assert!(!py_truthy(&json!([])));
        assert!(py_truthy(&json!("0")));
        assert!(py_truthy(&json!({"a": 1})));
    }

    #[test]
    fn toggle_rejects_unknown_actions_before_touching_anything() {
        assert_eq!(toggle("restart").unwrap_err(), "action must be start or stop");
        assert_eq!(toggle("").unwrap_err(), "action must be start or stop");
    }

    #[test]
    fn set_mode_rejects_unknown_modes_without_side_effects() {
        let (err, notes) = set_mode("hybrid").unwrap_err();
        assert_eq!(err, "mode must be \"service\" or \"manager\"");
        assert!(notes.is_empty());
    }

    #[test]
    fn group_probe_is_sane_on_our_own_leader() {
        // This test process is its own group leader's member: getpgid works.
        let pgid = unsafe { libc::getpgid(0) } as u32;
        assert!(group_alive(pgid));
        // A pid nobody has: not alive.
        assert!(!group_alive(4_000_000));
        assert!(!pid_alive(4_000_000));
    }
}
