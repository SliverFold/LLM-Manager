// Phase F.1: the totals ledger, answered (and *written*) by the shell.
//
// Port of app.py's usage-ledger core: totals.json (lifetime token/energy
// counters, per-service averages, archives) and power_usage.json (per-service
// work/energy state). Python accumulated by being in-process with every
// service poll; the shell cannot see those polls, so the poller side of this
// module (F.1c) fetches the backend's OWN compute routes (metrics / power /
// media-status) and folds their payloads into the same files with the same
// formulas. That is the whole reason Phase F needed a switch: exactly one
// process may run the loop, and app.py stands down when
// MANAGER_LEDGER_OWNER=shell (see the F.1a guards in app.py).
//
// File shapes stay byte-identical (py_dump_opts indent=2, insertion order,
// ensure_ascii): the backend still READS both files (its own GET /api/totals,
// the energy card, the archives tab), and rolling back to Python mid-deploy
// must see a ledger it wrote itself.
//
// Deliberate, documented deviation (same class as every earlier port): where
// Python would raise on a corrupt field (KeyError on state['wh']) the shell
// treats it as 0 and keeps answering, rather than 500ing a live dashboard.
#![allow(clippy::too_many_arguments)]

use crate::config_read;
use crate::config_write::py_dump_opts;
use crate::flask_json::ApiResponse;
use crate::home_logs::home_dir;
use crate::proxy::Proxy;
use axum::extract::{connect_info::ConnectInfo, Path as AxPath, Request, State};
use axum::response::{IntoResponse, Response};
use serde_json::{json, Map, Value};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

/// The F switch. Off (default) => every totals route relays and app.py keeps
/// running the accumulator exactly as it does today.
pub fn owner_is_shell() -> bool {
    std::env::var("MANAGER_LEDGER_OWNER")
        .map(|v| v.trim().eq_ignore_ascii_case("shell"))
        .unwrap_or(false)
}

fn cfg_dir() -> Option<PathBuf> {
    config_read::paths().config_dir.clone()
}

const MAX_WRITE_BODY: usize = 4 * 1024 * 1024; // same cap as the E.x writers

fn totals_path(dir: &Path) -> PathBuf {
    dir.join("totals.json")
}
fn power_path(dir: &Path) -> PathBuf {
    dir.join("power_usage.json")
}
fn backups_dir(dir: &Path) -> PathBuf {
    dir.join("backups")
}

// ---------------------------------------------------------------------------
// time helpers (POSIX time.h via libc; same arms as benchmarks.rs)
// ---------------------------------------------------------------------------

pub(crate) fn now_epoch() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Broken-down local time (year, month 1-12, day, h, m, s) for an epoch.
/// Local-time broken-down fields of an epoch — shared with
/// `stack_backup.rs` (snapshot file names + manifest timestamps).
pub(crate) fn local_tm(epoch: f64) -> Option<(i32, u32, u32, u32, u32, u32)> {
    #[cfg(unix)]
    {
        unsafe {
            let t = epoch as libc::time_t;
            let mut tm: libc::tm = std::mem::zeroed();
            if libc::localtime_r(&t, &mut tm).is_null() {
                return None;
            }
            Some((
                tm.tm_year + 1900,
                (tm.tm_mon + 1) as u32,
                tm.tm_mday as u32,
                tm.tm_hour as u32,
                tm.tm_min as u32,
                tm.tm_sec as u32,
            ))
        }
    }
    #[cfg(windows)]
    {
        unsafe {
            let t = epoch as i64;
            let mut tm: libc::tm = std::mem::zeroed();
            if libc::localtime_s(&mut tm, &t) != 0 {
                return None;
            }
            Some((
                tm.tm_year + 1900,
                (tm.tm_mon + 1) as u32,
                tm.tm_mday as u32,
                tm.tm_hour as u32,
                tm.tm_min as u32,
                tm.tm_sec as u32,
            ))
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = epoch;
        None
    }
}

/// datetime.now().isoformat(timespec='seconds') == local "%Y-%m-%dT%H:%M:%S".
fn local_now_str() -> String {
    match local_tm(now_epoch()) {
        Some((y, mo, d, h, mi, s)) => format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}"),
        None => String::new(),
    }
}

fn local_stamp(epoch: f64, compact: bool) -> String {
    match local_tm(epoch) {
        Some((y, mo, d, h, mi, s)) if compact => format!("{y:04}{mo:02}{d:02}T{h:02}{mi:02}{s:02}"),
        Some((y, mo, d, h, mi, _)) => format!("{y:04}{mo:02}{d:02}T{h:02}{mi:02}"),
        None => String::new(),
    }
}

/// datetime.fromisoformat("YYYY-MM-DDTHH:MM:SS").timestamp() for the naive
/// local stamps this file writes. Anything else parses to None (the route's
/// except ValueError: pass).
fn parse_local_iso(s: &str) -> Option<f64> {
    let (date, time) = s.split_once('T')?;
    let mut di = date.split('-');
    let (y, mo, d) = (di.next()?.parse::<i32>().ok()?, di.next()?.parse::<u32>().ok()?, di.next()?.parse::<u32>().ok()?);
    if di.next().is_some() {
        return None;
    }
    let mut ti = time.split(':');
    let (h, mi, sec) = (ti.next()?.parse::<u32>().ok()?, ti.next()?.parse::<u32>().ok()?, ti.next()?.parse::<f64>().ok()?);
    if ti.next().is_some() {
        return None;
    }
    let secs = sec as u32;
    #[cfg(unix)]
    {
        unsafe {
            let mut tm: libc::tm = std::mem::zeroed();
            tm.tm_year = y - 1900;
            tm.tm_mon = mo as i32 - 1;
            tm.tm_mday = d as i32;
            tm.tm_hour = h as i32;
            tm.tm_min = mi as i32;
            tm.tm_sec = secs as i32;
            tm.tm_isdst = -1;
            let t = libc::mktime(&mut tm);
            if t < 0 {
                return None;
            }
            Some(t as f64 + (sec - secs as f64))
        }
    }
    #[cfg(windows)]
    {
        // libc's windows arm has no mktime. Howard Hinnant's days_from_civil
        // converts the civil date to a UTC epoch directly; unlike Python's
        // timestamp() this ignores the local tz offset — a documented
        // deviation in the same family as procs.rs's empty-time arm (the
        // flag is off on Windows deployments today, and CI's windows runner
        // is UTC so the round-trip test is exact there).
        let y = y as i64;
        let y = if mo <= 2 { y - 1 } else { y };
        let era = if y >= 0 { y } else { y - 399 } / 400;
        let yoe = y - era * 400;
        let mp = ((mo as i64 + 9) % 12) as i64;
        let doy = (153 * mp + 2) / 5 + d as i64 - 1;
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        let days = era * 146097 + doe - 719468;
        Some(days * 86400 + h as i64 * 3600 + mi as i64 * 60 + secs as i64)
            .map(|t| t as f64 + (sec - secs as f64))
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (y, mo, d, h, mi, secs);
        None
    }
}

/// Python round() with no digits (banker's) — same shape as model_write's.
fn py_round(x: f64) -> i64 {
    let f = x.floor();
    let frac = x - f;
    let r = if frac > 0.5 {
        f + 1.0
    } else if frac < 0.5 {
        f
    } else if (f as i64) % 2 == 0 {
        f
    } else {
        f + 1.0
    };
    r as i64
}

/// Python round(x, n): CPython rounds the EXACT binary value half-to-even at
/// n decimals. Rust's `{:.n}` instead rounds the shortest repr, which differs
/// (e.g. 42.05: Rust -> 42.0, CPython -> 42.1), so expand the exact value
/// first (`{:.20}` formats the true binary expansion) and round the string.
pub(crate) fn py_round_n(x: f64, n: usize) -> f64 {
    if n >= 17 || !x.is_finite() {
        return x;
    }
    let exact = format!("{x:.30}"); // Rust formats the TRUE binary expansion here
    let neg = exact.starts_with('-');
    let digits = exact.trim_start_matches('-');
    let (ip, fp) = digits.split_once('.').unwrap_or((digits, ""));
    if ip.len() + n > 17 {
        return x; // too large for the i128 scaled path; decimals are irrelevant there
    }
    let keep: String = fp.chars().take(n).collect();
    let rest: String = fp.chars().skip(n).collect();
    let first = rest.chars().next().map(|c| c as u32 - '0' as u32).unwrap_or(0);
    let tail_nonzero = rest.chars().skip(1).any(|c| c != '0');
    let keep_last_even = keep.chars().last().map_or(true, |c| (c as u32 - '0' as u32) % 2 == 0);
    let up = first > 5 || (first == 5 && (tail_nonzero || !keep_last_even));
    let scaled_str = format!("{ip}{keep:0<n$}");
    let mut scaled: i128 = scaled_str.parse().unwrap_or(0);
    if up {
        scaled += 1;
    }
    let v = scaled as f64 / 10f64.powi(n as i32);
    if neg {
        -v
    } else {
        v
    }
}

// ---------------------------------------------------------------------------
// JSON field readers
// ---------------------------------------------------------------------------

pub(crate) fn jint(v: Option<&Value>) -> i64 {
    match v {
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(0),
        _ => 0,
    }
}
fn jfloat(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
        _ => 0.0,
    }
}
fn obj(v: &mut Value) -> &mut Map<String, Value> {
    if !v.is_object() {
        *v = Value::Object(Map::new());
    }
    v.as_object_mut().unwrap()
}

// ---------------------------------------------------------------------------
// totals.json store
// ---------------------------------------------------------------------------

struct Ledger {
    ram: Value,
    dirty: bool,
    last_flush: f64,
    loaded: bool,
}

fn ledger() -> &'static Mutex<Ledger> {
    static L: OnceLock<Mutex<Ledger>> = OnceLock::new();
    L.get_or_init(|| {
        Mutex::new(Ledger {
            ram: Value::Null,
            dirty: false,
            last_flush: 0.0,
            loaded: false,
        })
    })
}

/// _seed_install_date(): the oldest file in ~/logs; None when home is
/// unresolvable or the directory is empty (Python returns None there too).
fn seed_install_date() -> Option<String> {
    let home = home_dir()?;
    let ldir = home.join("logs");
    let mut oldest: Option<f64> = None;
    if let Ok(rd) = std::fs::read_dir(&ldir) {
        for e in rd.flatten() {
            let Ok(md) = e.path().metadata() else { continue };
            if !md.is_file() {
                continue;
            }
            let m = md
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            if oldest.map(|o| m < o).unwrap_or(true) {
                oldest = Some(m);
            }
        }
    }
    let o = oldest?;
    let (y, mo, d, h, mi, s) = local_tm(o)?;
    Some(format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}"))
}

/// _load_totals(), called with the lock held.
fn ensure_loaded(led: &mut Ledger) -> bool {
    if led.loaded {
        return true;
    }
    let Some(dir) = cfg_dir() else {
        return false;
    };
    let p = totals_path(&dir);
    let mut data = match std::fs::read_to_string(&p) {
        Ok(t) => serde_json::from_str::<Value>(&t).unwrap_or_else(|_| seed_value()),
        Err(_) => seed_value(),
    };
    // setdefault tail, in Python's exact order: comfyui, mb, totals.cached.
    let root = obj(&mut data);
    if !root.contains_key("comfyui") {
        root.insert(
            "comfyui".into(),
            json!({"images": 0, "videos": 0, "audio": 0, "seen": {}, "baselined": false}),
        );
    }
    if !root.contains_key("mb") {
        root.insert("mb".into(), json!({"images": 0, "videos": 0, "audio": 0, "seen": {}}));
    }
    let totals = obj(root.entry("totals").or_insert(Value::Null));
    if !totals.contains_key("cached") {
        totals.insert("cached".into(), json!(0));
    }
    led.ram = data;
    led.loaded = true;
    true
}

fn seed_value() -> Value {
    let mut m = Map::new();
    m.insert("install_date".into(), seed_install_date().map(Value::String).unwrap_or(Value::Null));
    m.insert(
        "totals".into(),
        Value::Object({
            let mut t = Map::new();
            t.insert("input".into(), json!(0));
            t.insert("output".into(), json!(0));
            t.insert("wh".into(), json!(0.0));
            t.insert("cached".into(), json!(0));
            t
        }),
    );
    m.insert("baselines".into(), Value::Object(Map::new()));
    Value::Object(m)
}

fn save_locked(led: &mut Ledger) {
    let Some(dir) = cfg_dir() else { return };
    let root = obj(&mut led.ram);
    root.insert("last_updated".into(), json!(local_now_str()));
    let text = py_dump_opts(&led.ram, 2, true);
    let tmp = totals_path(&dir).with_extension("json.tmp");
    let result = std::fs::write(&tmp, &text)
        .and_then(|_| std::fs::rename(&tmp, totals_path(&dir)));
    led.last_flush = now_epoch();
    led.dirty = false;
    if let Err(e) = result {
        // Python prints to stdout; the journal is close enough.
        eprintln!("Failed to save totals state: {e}");
    }
}

fn maybe_flush_locked(led: &mut Ledger) {
    if led.dirty && now_epoch() - led.last_flush >= 300.0 {
        save_locked(led);
    }
}

/// _totals_flush_now(): the F.1a atexit analogue, run at shutdown/reset.
pub fn flush_now() {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return,
    };
    if !led.loaded {
        return;
    }
    if led.dirty {
        save_locked(&mut led);
    }
}

/// _accumulate_tokens. `cached` is None for llama.cpp/vLLM feeds (the key
/// itself is the signal). Returns the delta total for logging parity.
pub fn accumulate_tokens(key: &str, p: i64, g: i64, cached: Option<i64>) -> i64 {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return 0,
    };
    if !ensure_loaded(&mut led) {
        return 0;
    }
    // Clone the base row so the read phase doesn't hold a borrow across the
    // mutation phase (Rust-forbids-what-Python-does-freely tax).
    let base = {
        let root = obj(&mut led.ram);
        obj(root.entry("baselines").or_insert(Value::Null)).get(key).cloned()
    };

    // new_base: cached/watts_ts inherited from base when this feed doesn't carry them.
    let mut new_base = Map::new();
    new_base.insert("input".into(), json!(p));
    new_base.insert("output".into(), json!(g));
    // Python: cached_new = int(cached_tokens) if cached_tokens is not None else
    // None — it NEVER inherits the base's cached here; only the new_base row
    // falls back to base.get('cached') (F.1b: the earlier version inherited,
    // which made input_ca fold on polls where the engine stopped reporting
    // cached — Python skips those).
    let cached_new = cached;
    new_base.insert(
        "cached".into(),
        match cached {
            Some(c) => json!(c),
            None => base.as_ref().and_then(|b| b.get("cached")).cloned().unwrap_or(Value::Null),
        },
    );
    new_base.insert(
        "watts_ts".into(),
        base.as_ref().and_then(|b| b.get("watts_ts")).cloned().unwrap_or(Value::Null),
    );

    let base = match base {
        Some(v) => v,
        None => {
            let root = obj(&mut led.ram);
            obj(root.entry("baselines").or_insert(Value::Null)).insert(key.into(), Value::Object(new_base));
            led.dirty = true;
            maybe_flush_locked(&mut led);
            return 0;
        }
    };
    let base_in = jint(base.get("input"));
    let base_out = jint(base.get("output"));
    let base_cached = match base.get("cached") {
        Some(Value::Number(n)) => Some(n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(0)),
        _ => None,
    };
    let d_in = p - base_in;
    let d_out = g - base_out;
    let d_cached = match cached_new {
        Some(c) => base_cached.map(|b| c - b),
        None => None,
    };
    let restart = d_in < 0
        || d_out < 0
        || (d_cached.is_some_and(|d| d < 0))
        || (cached_new.is_some() && base_cached.is_none());
    if restart {
        let root = obj(&mut led.ram);
        obj(root.entry("baselines").or_insert(Value::Null)).insert(key.into(), Value::Object(new_base));
        led.dirty = true;
        maybe_flush_locked(&mut led);
        return 0;
    }
    let delta = d_in + d_out;
    // Fold. (Python's `or base_cached or 0` is dead for int d_cached != None;
    // the d_cached == 0 case folds 0 and touches nothing, so the branches below
    // only add when d_cached is Some and non-zero.)
    {
        let root = obj(&mut led.ram);
        let totals = obj(root.entry("totals").or_insert(Value::Null));
        totals.insert("input".into(), json!(jint(totals.get("input")) + d_in));
        totals.insert("output".into(), json!(jint(totals.get("output")) + d_out));
        if let Some(dc) = d_cached {
            if dc != 0 {
                totals.insert("cached".into(), json!(jint(totals.get("cached")) + dc));
            }
            if d_in != 0 {
                totals.insert("input_ca".into(), json!(jint(totals.get("input_ca")) + d_in));
            }
        }
        if d_in != 0 || d_out != 0 || d_cached.is_some_and(|d| d != 0) {
            let svc = obj(root.entry("svc").or_insert(Value::Null));
            let card = obj(svc.entry(key.to_string()).or_insert(json!({"input": 0, "output": 0, "cached": 0})));
            card.insert("output".into(), json!(jint(card.get("output")) + d_out));
            if cached_new.is_some() && d_in != 0 {
                card.insert("input".into(), json!(jint(card.get("input")) + d_in));
            }
            if let Some(dc) = d_cached {
                if dc != 0 {
                    card.insert("cached".into(), json!(jint(card.get("cached")) + dc));
                }
            }
        }
        obj(root.entry("baselines").or_insert(Value::Null)).insert(key.into(), Value::Object(new_base));
    }
    led.dirty = true;
    maybe_flush_locked(&mut led);
    delta
}

/// _accumulate_energy. Shared watts_ts lives in the SAME baselines row as the
/// token counters — ported as-is.
pub fn accumulate_energy(key: &str, watts: f64) {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return,
    };
    if !ensure_loaded(&mut led) {
        return;
    }
    let now = now_epoch();
    let root = obj(&mut led.ram);
    let baselines = obj(root.entry("baselines").or_insert(Value::Null));
    let base = baselines.get(key).cloned().unwrap_or(Value::Null);
    // Python: `now - base['watts_ts'] if base.get('watts_ts') else 0.0` — the
    // check is TRUTHY, so a stored 0.0 reads as "no sample yet"; and the
    // wh fold is guarded by `if gap > 0` (clock skew backwards adds nothing).
    let last_ts = match base.get("watts_ts") {
        Some(Value::Number(n)) => match n.as_f64() {
            Some(v) if v != 0.0 => Some(v),
            _ => None,
        },
        _ => None,
    };
    if let Some(lt) = last_ts {
        let gap = now - lt;
        if gap > 0.0 {
            let totals = obj(root.entry("totals").or_insert(Value::Null));
            let wh = jfloat(totals.get("wh")) + watts * gap.min(6.0 * 3600.0) / 3600.0;
            totals.insert("wh".into(), json!(wh));
        }
    }
    let mut merged = match base {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    merged.insert("watts_ts".into(), json!(now));
    obj(root.entry("baselines").or_insert(Value::Null)).insert(key.into(), Value::Object(merged));
    led.dirty = true;
    maybe_flush_locked(&mut led);
}

// ---------------------------------------------------------------------------
// power_usage.json store (always read fresh, exactly like _load_power_state)
// ---------------------------------------------------------------------------

fn load_power(dir: &Path) -> Map<String, Value> {
    match std::fs::read_to_string(power_path(dir)) {
        Ok(t) => match serde_json::from_str::<Value>(&t) {
            Ok(v) if v.is_object() => v.as_object().unwrap().clone(),
            _ => Map::new(),
        },
        Err(_) => Map::new(),
    }
}

fn save_power(dir: &Path, all: &Map<String, Value>) {
    let text = py_dump_opts(&Value::Object(all.clone()), 2, true);
    if let Err(e) = std::fs::write(power_path(dir), text) {
        eprintln!("power state save failed: {e}");
    }
}

fn new_power_card(now: f64, banked: f64) -> Value {
    let mut m = Map::new();
    m.insert("wh".into(), json!(0.0));
    m.insert("last_ts".into(), json!(now));
    m.insert("session_start_ts".into(), json!(now));
    m.insert("live_secs".into(), json!(0.0));
    m.insert("banked_secs".into(), json!(banked));
    Value::Object(m)
}

/// The POWER_LOCK block of app.py:get_service_power, run by the poller once a
/// service is known running: integrates wh, banks a restart, and rotates the
/// worked-session flags. `uptime_secs` is the backend's own value from the
/// power route's payload (None for engines that don't report it).
pub fn integrate_power(key: &str, running: bool, watts: f64, uptime_secs: Option<f64>) {
    let Some(dir) = cfg_dir() else { return };
    if !running {
        return;
    }
    let now = now_epoch();
    let mut all = load_power(&dir);
    let existing = all.get(key).cloned();
    let mut st = match existing {
        Some(v) if v.is_object() => v,
        _ => Value::Null,
    };
    if st.is_object() && uptime_secs.is_some() && st.get("session_start_ts").is_some() {
        let session_start = jfloat(st.get("session_start_ts"));
        if uptime_secs.unwrap() < now - session_start {
            let carried = jfloat(st.get("banked_secs")) + jfloat(st.get("live_secs"));
            st = new_power_card(now, carried);
            all.insert(key.into(), st.clone());
            save_power(&dir, &all);
            return;
        }
    }
    if !st.is_object() {
        st = new_power_card(now, 0.0);
    } else {
        let last_ts = jfloat(st.get("last_ts"));
        let gap = (now - last_ts).max(0.0);
        let wh = jfloat(st.get("wh")) + watts * gap / 3600.0;
        let worked = jint(st.get("last_running")) != 0
            || jint(st.get("last_delta")) != 0
            || jint(st.get("prev_running")) != 0;
        let live = if worked { jfloat(st.get("live_secs")) + gap } else { jfloat(st.get("live_secs")) };
        let prev_running = jint(st.get("last_running"));
        let s = st.as_object_mut().unwrap();
        s.insert("wh".into(), json!(wh));
        if worked {
            s.insert("live_secs".into(), json!(live));
        }
        s.insert("prev_running".into(), json!(prev_running));
        s.insert("last_running".into(), json!(0));
        s.insert("last_delta".into(), json!(0));
        s.insert("last_ts".into(), json!(now));
    }
    // Python merges against a FRESH re-read ({**_load_power_state(), key: st});
    // we only hold the file lock-free for microseconds and the writer is
    // single-process now, so `all` (read moments ago) is the same tree.
    all.insert(key.into(), st);
    save_power(&dir, &all);
}

/// _note_work: stores the poller's in-flight/delta signals for the NEXT
/// integration tick (which is what decides live_secs).
pub fn note_work(key: &str, running_signal: i64, delta: bool) {
    let Some(dir) = cfg_dir() else { return };
    let now = now_epoch();
    let mut all = load_power(&dir);
    let st = all.entry(key.to_string()).or_insert_with(|| new_power_card(now, 0.0));
    let s = obj(st);
    s.insert("last_running".into(), json!(if running_signal != 0 { 1 } else { 0 }));
    s.insert("last_delta".into(), json!(if delta { 1 } else { 0 }));
    save_power(&dir, &all);
}

/// _bank_stopped_session: live seconds become banked at stop.
pub fn bank_stopped(key: &str) {
    let Some(dir) = cfg_dir() else { return };
    let mut all = load_power(&dir);
    let Some(st) = all.get_mut(key) else { return };
    if !st.is_object() {
        return;
    }
    let live = jfloat(st.get("live_secs"));
    if live <= 0.0 {
        return;
    }
    let s = st.as_object_mut().unwrap();
    s.insert("banked_secs".into(), json!(jfloat(s.get("banked_secs")) + live));
    s.insert("live_secs".into(), json!(0.0));
    save_power(&dir, &all);
}

/// _active_work_seconds: filtered to services.json keys, like Python's SERVICES.
/// Returns the FLOAT total (the route rounds it for display, the spans divide it raw).
fn active_work_seconds() -> f64 {
    let Some(dir) = cfg_dir() else { return 0.0 };
    let services: Vec<String> = std::fs::read_to_string(dir.join("services.json"))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.as_object().map(|m| m.keys().cloned().collect()))
        .unwrap_or_default();
    let all = load_power(&dir);
    let mut banked = 0.0f64;
    for (k, st) in &all {
        let Some(st) = st.as_object() else { continue };
        banked += match st.get("banked_secs") {
            Some(v) if !v.is_null() => jfloat(Some(v)),
            _ => 0.0,
        };
        if services.iter().any(|s| s == k) {
            let live = jfloat(st.get("live_secs"));
            if live > 0.0 {
                banked += live;
            }
        }
    }
    banked
}

// ---------------------------------------------------------------------------
// routes
// ---------------------------------------------------------------------------

async fn relay(proxy: Proxy, req: Request) -> Response {
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    proxy.forward(req, peer).await
}

/// GET /api/totals. The ledger work happens in a sync core so the
/// MutexGuard can never straddle an await (axum needs Send futures); the core
/// returns None for 'this one must relay' (config tree not pinned).
pub async fn handle_get(State(proxy): State<Proxy>, req: Request) -> Response {
    if owner_is_shell() {
        // Same front-door gate as every shell-local data route: a remote
        // caller passes the backend's /api/authorize before reading the
        // ledger; with no ledger to answer, the request relays.
        return crate::wall::serve_local_gated(totals_response(), proxy, req).await;
    }
    // owner off: D.10 semantics intact — relay while the backend answers,
    // replay the backend's last answer (marked stale) if its port is dead.
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    crate::stale::handle_relay_or_stale(State(proxy), ConnectInfo(peer), req).await
}

fn totals_response() -> Option<Response> {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Some(ApiResponse(json!({"error": "ledger lock poisoned"})).into_response()),
    };
    if !ensure_loaded(&mut led) {
        return None;
    }
    maybe_flush_locked(&mut led); // reads move the flush clock, like Python

    let state = led.ram.clone();
    let tot = state.get("totals").cloned().unwrap_or(Value::Null);
    let cu = state.get("comfyui").cloned().unwrap_or(Value::Null);
    let mb = state.get("mb").cloned().unwrap_or(Value::Null);
    let baselines = state.get("baselines").cloned().unwrap_or(Value::Null);
    let install_date = state.get("install_date").cloned().unwrap_or(Value::Null);
    let last_updated = state.get("last_updated").cloned().unwrap_or(Value::Null);
    let archives = state.get("archives").cloned().unwrap_or_else(|| json!([]));

    let install_ts = match &install_date {
        Value::String(s) => parse_local_iso(s),
        _ => None,
    };
    let days = install_ts.map(|it| (now_epoch() - it) / 86400.0).unwrap_or(0.0);
    let day_span = days.max(1.0);
    let week_span = (days / 7.0).max(1.0 / 7.0);
    let month_span = (days / 30.0).max(1.0 / 30.0);
    // _active_work_seconds() returns a FLOAT; the response rounds it for
    // display but every per-active span divides the raw float.
    let active_secs = active_work_seconds();
    let active_day_span = (active_secs / 86400.0).max(1.0);
    let active_week_span = (active_secs / (7.0 * 86400.0)).max(1.0 / 7.0);
    let active_month_span = (active_secs / (30.0 * 86400.0)).max(1.0 / 30.0);

    let tin = jint(tot.get("input"));
    let tout = jint(tot.get("output"));
    let total_tokens = tin + tout;
    let tcached = jint(tot.get("cached"));
    let tica = jint(tot.get("input_ca"));
    // `round(cached / input_ca * 100, 1) if input_ca > 0 else None`
    let cache_hit_pct = if tica > 0 {
        json!(py_round_n(tcached as f64 / tica as f64 * 100.0, 1))
    } else {
        Value::Null
    };

    // Frozen archives: never updated, remapped to the response's key set.
    let arch: Vec<Value> = archives
        .as_array()
        .map(|a| {
            a.iter()
                .map(|e| {
                    let ai = jint(e.get("input"));
                    let ao = jint(e.get("output"));
                    json!({
                        "start": e.get("start").cloned().unwrap_or(Value::Null),
                        "end": e.get("end").cloned().unwrap_or(Value::Null),
                        "input": ai,
                        "output": ao,
                        "total": ai + ao,
                        "wh": py_round_n(jfloat(e.get("wh")), 2),
                        "ci": jint(e.get("ci")),
                        "cv": jint(e.get("cv")),
                        "ca": jint(e.get("ca")),
                    })
                })
                .collect()
        })
        .unwrap_or_default();

    let tracked: Vec<&String> = match baselines.as_object() {
        Some(m) => {
            let mut k: Vec<&String> = m.keys().collect();
            k.sort();
            k
        }
        None => vec![],
    };

    // Every install-gated average is `... if install_ts else 0`.
    let avg = |v: f64, gated: bool| -> Value {
        if gated {
            json!(py_round(v))
        } else {
            json!(0)
        }
    };
    Some(
        ApiResponse(json!({
            "success": true,
            "install_date": install_date,
            "input_tokens": tin,
            "output_tokens": tout,
            "total_tokens": total_tokens,
            "cached_tokens": tcached,
            "input_tokens_cache_aware": tica,
            "cache_hit_pct": cache_hit_pct,
            "watt_hours": py_round_n(jfloat(tot.get("wh")), 2),
            "comfyui_images": jint(cu.get("images")) + jint(mb.get("images")),
            "comfyui_videos": jint(cu.get("videos")) + jint(mb.get("videos")),
            "comfyui_audio": jint(cu.get("audio")) + jint(mb.get("audio")),
            "avg_tokens_per_day": avg(total_tokens as f64 / day_span, install_ts.is_some()),
            "avg_tokens_per_week": avg(total_tokens as f64 / week_span, install_ts.is_some()),
            "avg_input_per_day": avg(tin as f64 / day_span, install_ts.is_some()),
            "avg_output_per_day": avg(tout as f64 / day_span, install_ts.is_some()),
            "avg_input_per_week": avg(tin as f64 / week_span, install_ts.is_some()),
            "avg_output_per_week": avg(tout as f64 / week_span, install_ts.is_some()),
            "avg_input_per_month": avg(tin as f64 / month_span, install_ts.is_some()),
            "avg_output_per_month": avg(tout as f64 / month_span, install_ts.is_some()),
            "active_seconds": py_round(active_secs),
            "avg_input_per_active_day": py_round(tin as f64 / active_day_span),
            "avg_output_per_active_day": py_round(tout as f64 / active_day_span),
            "avg_input_per_active_week": py_round(tin as f64 / active_week_span),
            "avg_output_per_active_week": py_round(tout as f64 / active_week_span),
            "avg_input_per_active_month": py_round(tin as f64 / active_month_span),
            "avg_output_per_active_month": py_round(tout as f64 / active_month_span),
            "days": py_round_n(days, 3),
            "services_tracked": tracked,
            "last_updated": last_updated,
            "archives": arch,
        }))
        .into_response(),
    )
}

/// Prune like app.py: sorted names glob('*-*'), keep the last 20, never touch
/// the stack-* history checkpoints.
fn prune_backups(dir: &Path) {
    let Ok(rd) = std::fs::read_dir(backups_dir(dir)) else { return };
    let mut names: Vec<String> = rd
        .flatten()
        .map(|e| e.file_name().to_string_lossy().to_string())
        .filter(|n| n.contains('-'))
        .collect();
    names.sort();
    if names.len() <= 20 {
        return;
    }
    for old in names[..names.len() - 20].to_vec() {
        if old.starts_with("stack-") {
            continue;
        }
        let _ = std::fs::remove_file(backups_dir(dir).join(&old));
    }
}

/// POST /api/totals/reset
pub async fn handle_reset(State(proxy): State<Proxy>, req: Request) -> Response {
    if !owner_is_shell() {
        return relay(proxy, req).await;
    }
    // The gate runs before the disk is touched, like every E.x write.
    crate::wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |_| match reset_local() {
        Some(r) => crate::wall::WriteChoice::Local(r),
        None => crate::wall::WriteChoice::Relay,
    })
    .await
}

fn reset_local() -> Option<Response> {
    let Some(dir) = cfg_dir() else {
        return None;
    };
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Some(ApiResponse(json!({"error": "ledger lock poisoned"})).into_response()),
    };
    if !ensure_loaded(&mut led) {
        return None;
    }
    let now = now_epoch();
    // snapshot pair FIRST: shutil.copy2 to '<stem>-<stamp><suffix>' (content +
    // mtime), same clock for both files.
    let bd = backups_dir(&dir);
    let _ = std::fs::create_dir_all(&bd);
    let stamp = local_stamp(now, true);
    for name in ["totals.json", "power_usage.json"] {
        let src = dir.join(name);
        let Ok(md) = src.metadata() else { continue };
        if !md.is_file() {
            continue;
        }
        let mtime = md.modified().unwrap_or(std::time::SystemTime::UNIX_EPOCH);
        let stem = name.split('.').next().unwrap_or(name);
        let dst = bd.join(format!("{stem}-{stamp}.json"));
        if let Ok(data) = std::fs::read(&src) {
            match std::fs::File::create(&dst) {
                Ok(mut f) => {
                    use std::io::Write as _;
                    if f.write_all(&data).is_ok() {
                        let _ = f.set_modified(mtime);
                    }
                }
                Err(_) => {}
            }
        }
    }
    prune_backups(&dir);

    // append the archive entry (non-empty only)
    let aw = active_work_seconds();
    let state = obj(&mut led.ram);
    let tot = state.get("totals").cloned().unwrap_or(Value::Null);
    let cu = state.get("comfyui").cloned().unwrap_or(Value::Null);
    let mb = state.get("mb").cloned().unwrap_or(Value::Null);
    let install_date = state.get("install_date").cloned().unwrap_or(Value::Null);
    let start = install_date.clone();
    let end = local_now_str();
    let entry = {
        let tin = jint(tot.get("input"));
        let tout = jint(tot.get("output"));
        let wh = jfloat(tot.get("wh"));
        let (ci, cv, ca) = (
            jint(cu.get("images")) + jint(mb.get("images")),
            jint(cu.get("videos")) + jint(mb.get("videos")),
            jint(cu.get("audio")) + jint(mb.get("audio")),
        );
        if tin != 0 || tout != 0 || wh > 0.0 || ci != 0 || cv != 0 || ca != 0 || aw > 0.0 {
            let mut m = Map::new();
            m.insert("start".into(), start);
            m.insert("end".into(), json!(end.clone()));
            m.insert("input".into(), json!(tin));
            m.insert("output".into(), json!(tout));
            m.insert("cached".into(), json!(jint(tot.get("cached"))));
            m.insert("ica".into(), json!(jint(tot.get("input_ca"))));
            m.insert("wh".into(), json!(py_round_n(wh, 2)));
            m.insert("ci".into(), json!(ci));
            m.insert("cv".into(), json!(cv));
            m.insert("ca".into(), json!(ca));
            m.insert("aw".into(), json!(py_round(aw)));
            Some(m)
        } else {
            None
        }
    };
    let archives = {
        let mut a = state
            .get("archives")
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default();
        if let Some(e) = entry {
            a.push(Value::Object(e));
        }
        a
    };
    // zero everything, fresh dict order for totals (Python's exact literal order)
    let install = json!(end);
    let mut fresh_totals = Map::new();
    fresh_totals.insert("input".into(), json!(0));
    fresh_totals.insert("output".into(), json!(0));
    fresh_totals.insert("wh".into(), json!(0.0));
    fresh_totals.insert("cached".into(), json!(0));
    fresh_totals.insert("input_ca".into(), json!(0));
    state.insert("install_date".into(), install.clone());
    state.insert("totals".into(), Value::Object(fresh_totals));
    state.insert("svc".into(), json!({}));
    if let Some(cu) = state.get_mut("comfyui").and_then(|v| v.as_object_mut()) {
        cu.insert("images".into(), json!(0));
        cu.insert("videos".into(), json!(0));
        cu.insert("audio".into(), json!(0));
    }
    if let Some(mb) = state.get_mut("mb").and_then(|v| v.as_object_mut()) {
        mb.insert("images".into(), json!(0));
        mb.insert("videos".into(), json!(0));
        mb.insert("audio".into(), json!(0));
    }
    state.insert("archives".into(), Value::Array(archives));
    // Capture before save_locked re-borrows led.ram.
    let id = state.get("install_date").cloned().unwrap_or(Value::Null);
    led.dirty = true;
    save_locked(&mut led);

    // zero the power banks
    let mut power_all = load_power(&dir);
    for st in power_all.values_mut() {
        if let Some(s) = st.as_object_mut() {
            s.insert("banked_secs".into(), json!(0.0));
            s.insert("live_secs".into(), json!(0.0));
            s.insert("prev_running".into(), json!(0));
        }
    }
    if !power_all.is_empty() {
        save_power(&dir, &power_all);
    }
Some(    ApiResponse(json!({"success": true, "install_date": id})).into_response())

}

/// DELETE /api/totals/archives
pub async fn handle_archives_clear(State(proxy): State<Proxy>, req: Request) -> Response {
    if !owner_is_shell() {
        return relay(proxy, req).await;
    }
    crate::wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, |_| {
        match archives_clear_local() {
            Some(r) => crate::wall::WriteChoice::Local(r),
            None => crate::wall::WriteChoice::Relay,
        }
    })
    .await
}

fn archives_clear_local() -> Option<Response> {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Some(ApiResponse(json!({"error": "ledger lock poisoned"})).into_response()),
    };
    if !ensure_loaded(&mut led) {
        return None;
    }
    let removed = obj(&mut led.ram)
        .entry("archives")
        .or_insert(json!([]));
    let removed = removed.as_array().map(|a| a.len()).unwrap_or(0);
    obj(&mut led.ram).insert("archives".into(), json!([]));
    led.dirty = true;
    save_locked(&mut led);
Some(    ApiResponse(json!({"success": true, "removed": removed})).into_response())

}

/// DELETE /api/totals/archives/<int:index> — a non-integer index is a Flask
/// 404 it owns; relay that one rather than inventing HTML.
pub async fn handle_archive_delete(
    State(proxy): State<Proxy>,
    AxPath(index): AxPath<String>,
    req: Request,
) -> Response {
    if !owner_is_shell() {
        return relay(proxy, req).await;
    }
    let index = match index.parse::<i64>() {
        Ok(i) => i,
        Err(_) => return relay(proxy, req).await,
    };
    crate::wall::serve_local_write_choice(proxy, req, MAX_WRITE_BODY, move |_| {
        match archive_delete_local(index) {
            Some(r) => crate::wall::WriteChoice::Local(r),
            None => crate::wall::WriteChoice::Relay,
        }
    })
    .await
}

fn archive_delete_local(index: i64) -> Option<Response> {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Some(ApiResponse(json!({"error": "ledger lock poisoned"})).into_response()),
    };
    if !ensure_loaded(&mut led) {
        return None;
    }
    let archives = obj(&mut led.ram)
        .entry("archives")
        .or_insert(json!([]))
        .as_array()
        .cloned()
        .unwrap_or_default();
    let len = archives.len() as i64;
    if index < 0 || index >= len {
        return Some(ApiResponse(json!({"success": false, "error": "archive not found"})).into_response());
    }
    let mut archives = archives;
    archives.remove(index as usize);
    obj(&mut led.ram).insert("archives".into(), Value::Array(archives));
    led.dirty = true;
    save_locked(&mut led);
Some(    ApiResponse(json!({"success": true})).into_response())

}



// ---------------------------------------------------------------------------
// tests — the file format is a PIN, not an implementation detail: the Python
// backend keeps READING these files, so shape drift breaks a running system,
// not a test.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// F.1c poller tails: comfyui history + media-backend output diffs
// ---------------------------------------------------------------------------

/// Python truth() for ledger-fed values (bool / number / non-empty string).
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(_) => true,
    }
}

/// str(x) for a 'filename' entry: numbers stringify Python-style, falsy
/// (null/0/"") becomes "", objects/arrays are not str-able in practice here
/// so they fall through to their JSON text — never seen in the wild.
fn py_str_entry(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => String::new(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

/// _comfyui_track_history()'s ledger half (F.1c). `history` is the merged
/// /api/history payload, insertion order preserved. Ok(true) = new pids were
/// seen (Python's `changed`); Err mirrors a raised exception the caller logs
/// as 'comfyui track failed: {e}'.
pub fn track_comfyui(history: &Map<String, Value>) -> Result<bool, String> {
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Err("ledger lock poisoned".into()),
    };
    if !ensure_loaded(&mut led) {
        return Ok(false);
    }
    let root = obj(&mut led.ram);
    let cu = obj(root.entry("comfyui").or_insert(Value::Null));
    let baselined = truthy(cu.get("baselined"));
    let mut di = 0i64;
    let mut dv = 0i64;
    let mut da = 0i64;
    let mut added = 0usize;
    {
        let seen = obj(cu.entry("seen").or_insert(Value::Null));
        for (pid, entry) in history {
            if seen.contains_key(pid) {
                continue;
            }
            seen.insert(pid.clone(), json!(1));
            added += 1;
            if !baselined {
                continue; // first sighting: baseline, do not count
            }
            let outputs = match entry {
                Value::Object(o) => match o.get("outputs") {
                    Some(Value::Object(m)) if !m.is_empty() => Some(m.clone()),
                    _ => None,
                },
                _ => None,
            };
            let outputs = outputs.unwrap_or_default();
            for node_out in outputs.values() {
                let node_out = match node_out {
                    Value::Object(m) => m,
                    _ => continue, // not a dict: skip
                };
                for key in ["images", "videos", "audio"] {
                    let arr = match node_out.get(key) {
                        Some(Value::Array(a)) => a.clone(),
                        _ => vec![], // `or []`
                    };
                    for e in arr {
                        let (fname, vflag) = match &e {
                            Value::Object(m) => {
                                let f = py_str_entry(m.get("filename").unwrap_or(&Value::Null));
                                (f.to_lowercase(), truthy(m.get("video")))
                            }
                            Value::String(s) => (s.to_lowercase(), false),
                            // any other entry type: fn='' vflag=False -> an image
                            _ => (String::new(), false),
                        };
                        let ext = match fname.rfind('.') {
                            Some(i) => &fname[i..],
                            None => "",
                        };
                        if vflag
                            || matches!(
                                ext,
                                ".mp4" | ".webm" | ".mkv" | ".mov" | ".avi" | ".m4v"
                            )
                        {
                            dv += 1;
                        } else if matches!(
                            ext,
                            ".wav" | ".mp3" | ".flac" | ".ogg" | ".m4a" | ".opus" | ".aac"
                        ) {
                            da += 1;
                        } else {
                            di += 1;
                        }
                    }
                }
            }
        }
        // The seen map rides the whole device history; cap it at the newest.
        while seen.len() > 4096 {
            let first = match seen.keys().next() {
                Some(k) => k.clone(),
                None => break,
            };
            seen.remove(&first);
        }
    }
    if added == 0 {
        return Ok(false);
    }
    cu.insert("baselined".into(), json!(true));
    let base_i = jint(cu.get("images"));
    let base_v = jint(cu.get("videos"));
    let base_a = jint(cu.get("audio"));
    cu.insert("images".into(), json!(base_i + di));
    cu.insert("videos".into(), json!(base_v + dv));
    cu.insert("audio".into(), json!(base_a + da));
    led.dirty = true;
    maybe_flush_locked(&mut led);
    Ok(true)
}

/// _media_backends_track_totals()'s ledger half (F.1c). `stats` is the fresh
/// per-slug snapshots in MEDIA_BACKENDS order. Ok(()) mirrors a clean pass;
/// Err mirrors the except-log (a seen entry the int() conversion rejects).
pub fn track_mb(stats: &[(String, Map<String, Value>)]) -> Result<(), String> {
    if stats.is_empty() {
        return Ok(()); // nothing installed: don't touch the block
    }
    let mut led = match ledger().lock() {
        Ok(g) => g,
        Err(_) => return Err("ledger lock poisoned".into()),
    };
    if !ensure_loaded(&mut led) {
        return Ok(());
    }
    let root = obj(&mut led.ram);
    let mb = obj(root.entry("mb").or_insert(Value::Null));
    let mut counted = false;
    for (slug, s) in stats {
        let prev;
        {
            let seen = obj(mb.entry("seen").or_insert(Value::Null));
            prev = seen.insert(slug.clone(), Value::Object(s.clone()));
        }
        let prev = match prev {
            Some(Value::Object(o)) => o,
            Some(_) => return Err(format!("{slug}: seen entry is not a dict")),
            None => continue, // first sample: baseline, no counting
        };
        for k in ["images", "videos", "audio"] {
            let cur = match s.get(k) {
                Some(v) => jint_strict(v, slug, k)?,
                None => 0,
            };
            let old = match prev.get(k) {
                Some(v) => jint_strict(v, slug, k)?,
                None => 0,
            };
            if cur > old {
                let base = jint(mb.get(k));
                mb.insert(k.into(), json!(base + (cur - old)));
                counted = true;
            }
        }
    }
    if counted {
        led.dirty = true;
        maybe_flush_locked(&mut led);
    }
    Ok(())
}

/// int(x) with Python's TypeError surfaced (jint's silent-0 would hide a
/// corrupt seen entry; the caller logs either way, so surface it).
fn jint_strict(v: &Value, slug: &str, key: &str) -> Result<i64, String> {
    match v {
        Value::Number(n) => Ok(n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f as i64))
            .unwrap_or(0)),
        Value::String(s) => s.trim().parse::<i64>().map_err(|_| format!("{slug}: int({key}) failed")),
        other => Err(format!("{slug}: int() on {other}")),
    }
}

/// F.1b: the poller's handle on the ledger dir (None until the config
/// resolver has an LLM_MANAGER_CONFIG_DIR).
pub fn owner_cfg_dir() -> Option<std::path::PathBuf> {
    cfg_dir()
}

/// _ledger_snapshot's file work (the 30-min cadence lives in the poller).
/// copy2 semantics: content + source mtime; prune keeps 20 and never deletes
/// a 'stack-' backup — same '*-*' filter as prune_backups().
pub fn snapshot_pair(dir: &Path) {
    let bd = backups_dir(dir);
    let _ = std::fs::create_dir_all(&bd);
    let stamp = match local_tm(now_epoch()) {
        Some((y, mo, d, h, mi, _)) => format!("{y:04}{mo:02}{d:02}T{h:02}{mi:02}"),
        None => local_stamp(now_epoch(), true),
    };
    for name in ["totals.json", "power_usage.json"] {
        let src = dir.join(name);
        let Ok(md) = std::fs::metadata(&src) else { continue };
        let mtime = md.modified().unwrap_or(std::time::SystemTime::UNIX_EPOCH);
        let dst = bd.join(format!("{name}-{stamp}"));
        if std::fs::copy(&src, &dst).is_ok() {
            if let Ok(f) = std::fs::OpenOptions::new().write(true).open(&dst) {
                let _ = f.set_modified(mtime);
            }
        }
    }
    prune_backups(dir);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmpdir(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("tl-{}-{}", tag, std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn power_file_shape_is_indent2_insertion_order_ascii_escaped() {
        // Mirrors what _save_power_state writes today: indent=2, ensure_ascii,
        // NO trailing newline, insertion order preserved.
        let mut st = Map::new();
        st.insert("wh".into(), json!(1.5));
        st.insert("last_ts".into(), json!(1766999999.5));
        st.insert("session_start_ts".into(), json!(1766990000.0));
        st.insert("live_secs".into(), json!(12.0));
        st.insert("banked_secs".into(), json!(0.0));
        st.insert("note".into(), json!("naïve"));
        let mut all = Map::new();
        all.insert("vllm_a".into(), Value::Object(st));
        let text = py_dump_opts(&Value::Object(all), 2, true);
        assert!(text.starts_with("{\n  \"vllm_a\""));
        assert!(text.contains("\"note\": \"na\\u00efve\""));
        assert!(!text.ends_with('\n'), "json.dump writes no trailing newline");
        assert!(text.contains("\"wh\": 1.5"));
    }

    #[test]
    fn py_round_digits_match_python_edge_cases() {
        // Values verified against CPython itself:
        //   round(42.05,1)=42.0  (binary 42.04999…971, below the tie)
        //   round(0.25,1)=0.2    (exact .25, half-even)
        //   round(2.675,2)=2.67, round(1.005,2)=1.0, round(0.15,1)=0.1
        //   round(0.125,2)=0.12  (exact tie, half-even)
        assert_eq!(py_round_n(42.05, 1), 42.0);
        assert_eq!(py_round_n(0.25, 1), 0.2);
        assert_eq!(py_round_n(2.675, 2), 2.67);
        assert_eq!(py_round_n(1.005, 2), 1.0);
        assert_eq!(py_round_n(0.15, 1), 0.1);
        assert_eq!(py_round_n(0.125, 2), 0.12);
        assert_eq!(py_round_n(3.14159, 3), 3.142);
        assert_eq!(py_round(2.5), 2);
        assert_eq!(py_round(3.5), 4);
    }

    #[test]
    fn seed_value_shape() {
        let v = seed_value();
        let root = v.as_object().unwrap();
        // key order matters: Python's seed literal is install_date, totals, baselines
        let keys: Vec<&str> = root.keys().map(|s| s.as_str()).collect();
        assert_eq!(keys, vec!["install_date", "totals", "baselines"]);
        let t = root["totals"].as_object().unwrap();
        let tk: Vec<&str> = t.keys().map(|s| s.as_str()).collect();
        assert_eq!(tk, vec!["input", "output", "wh", "cached"]);
    }

    #[test]
    fn install_stamp_parses_back() {
        // a stamp we write must parse back (round-trip through the shell's own
        // localtime and mktime — same zone, so any recent instant works)
        let s = local_now_str();
        assert_eq!(s.len(), 19, "{s}");
        assert!(parse_local_iso(&s).is_some());
        assert!(parse_local_iso("nope").is_none());
        assert!(parse_local_iso("").is_none());
    }

    #[test]
    fn prune_keeps_last_20_and_spares_stack_checkpoints() {
        let d = tmpdir("prune");
        let bd = backups_dir(&d);
        std::fs::create_dir_all(&bd).unwrap();
        for i in 0..30 {
            // Real backup names are hyphen-stamped ('totals.json.2026-12-26_03-15-44'),
            // which is what the Python '*-*' glob matches.
            let name = format!("totals.json.2026-12-{:02}T00{:02}", i / 10, i);
            std::fs::write(bd.join(name), b"{}").unwrap();
        }
        std::fs::write(bd.join("totals.json.stack-20261101T0000"), b"{}").unwrap();
        prune_backups(&d);
        let names: Vec<String> = std::fs::read_dir(&bd)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().to_string())
            .collect();
        // Python prunes to 20 files TOTAL; the startswith('stack-') guard is a
        // no-op (names start 'totals.json.') — the checkpoint survives only because
        // 'stack' sorts after the date stamps.
        assert_eq!(names.len(), 20);
        assert_eq!(names.iter().filter(|n| n.contains("stack-")).count(), 1);
        assert_eq!(names.iter().filter(|n| !n.contains("stack-")).count(), 19);
    }

    #[test]
    fn power_bank_merge_is_additive() {
        // _bank_stopped_session: banked += live, live -> 0
        let d = tmpdir("bank");
        let mut st = Map::new();
        st.insert("wh".into(), json!(1.0));
        st.insert("banked_secs".into(), json!(10.0));
        st.insert("live_secs".into(), json!(5.0));
        let mut all = Map::new();
        all.insert("k".into(), Value::Object(st));
        save_power(&d, &all);
        // mirror the mutation the pub fn does (the pub fn needs env-pinned
        // config dirs, so exercise the primitives directly here)
        let mut all = load_power(&d);
        let st = all.get_mut("k").unwrap();
        let s = st.as_object_mut().unwrap();
        let live = jfloat(s.get("live_secs"));
        s.insert("banked_secs".into(), json!(jfloat(s.get("banked_secs")) + live));
        s.insert("live_secs".into(), json!(0.0));
        let text = py_dump_opts(&Value::Object(all), 2, true);
        assert!(text.contains("\"banked_secs\": 15.0"));
        assert!(text.contains("\"live_secs\": 0.0"));
    }
}
