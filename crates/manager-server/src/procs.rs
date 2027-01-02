//! Phase D.8 layer 1 — process facts, mirroring the psutil calls app.py's
//! `check_service_status` makes.
//!
//! Python's rules this reproduces (app.py:1088-1170 + 1267-1320):
//!
//! * One `/proc` cmdline snapshot serves every pattern lookup inside its TTL
//!   (`_proc_snapshot`, 1 s). A `/api/services` poll over 5 cards pays it once.
//! * `_find_pid_psutil` = `pgrep -f`: regex over that snapshot, **skipping our
//!   own pid**, lowest pid wins. A bad pattern is not an error, it is "no match"
//!   (`except re.error: return None`).
//! * `proc.cpu_percent(None)` is not "current CPU": it is the delta since this
//!   same process object's previous call, and the *first* call measures from
//!   process start. That is why Python keeps `_PROC_OBJECTS` alive between polls
//!   — a fresh object each poll would report a meaningless number. The map here
//!   is keyed by pid, which is the same thing (Python resets it when the pid
//!   changes).
//! * `memory_info().rss` is bytes; `create_time()` is `starttime/CLK_TCK +
//!   btime` — boot time from `/proc/stat`, not from wall-clock arithmetic.
//!
//! The numbers are only ever *displayed* (card CPU/RSS/uptime), so the parity
//! contract is "same shape, same units, drifting by at most the sampling
//! window" — asserted with tolerances in the tests, and against real psutil in
//! `procs_match_psutil` (skipped unless PROC_CHECK points at a fixture written
//! by tests/proc_fixture.py).

use std::collections::HashMap;
use std::sync::{Mutex, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

/// psutil's `process_iter` snapshot window (app.py `_PROC_SNAP_TTL`).
const SNAP_TTL: std::time::Duration = std::time::Duration::from_secs(1);

#[derive(Clone)]
struct Snapshot {
    taken: Instant,
    /// (pid, cmdline joined by single spaces) — empty cmdlines are skipped,
    /// which is how kernel threads disappear.
    entries: Vec<(u32, String)>,
}

fn snapshot_cache() -> &'static Mutex<Option<Snapshot>> {
    static C: OnceLock<Mutex<Option<Snapshot>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(None))
}

fn now_epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// CLK_TCK (`sysconf(_SC_CLK_TCK)`); 100 on every Linux we run on, but ask.
#[cfg(unix)]
pub(crate) fn clock_ticks() -> u64 {
    static T: OnceLock<u64> = OnceLock::new();
    *T.get_or_init(|| {
        let v = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
        if v > 0 { v as u64 } else { 100 }
    })
}

/// No `/proc`, no tick counts. The value only ever serves as a divisor for
/// numbers that cannot be read here, so a safe non-zero constant is honest.
#[cfg(not(unix))]
pub(crate) fn clock_ticks() -> u64 {
    100
}

#[cfg(unix)]
fn page_size() -> u64 {
    static P: OnceLock<u64> = OnceLock::new();
    *P.get_or_init(|| {
        let v = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
        if v > 0 { v as u64 } else { 4096 }
    })
}

#[cfg(not(unix))]
fn page_size() -> u64 {
    4096
}

/// `/proc/stat` btime — psutil's boot_time source, cached because it does not
/// move while we run.
fn boot_time() -> f64 {
    static B: OnceLock<f64> = OnceLock::new();
    *B.get_or_init(|| {
        std::fs::read_to_string("/proc/stat")
            .ok()
            .and_then(|s| {
                s.lines()
                    .find(|l| l.starts_with("btime "))
                    .and_then(|l| l.split_whitespace().nth(1))
                    .and_then(|v| v.parse::<f64>().ok())
            })
            .unwrap_or(0.0)
    })
}

/// `(pid, cmdline)` for every live process, rebuilt at most once per SNAP_TTL.
pub fn proc_snapshot() -> Vec<(u32, String)> {
    let now = Instant::now();
    let cache = snapshot_cache();
    if let Ok(g) = cache.lock() {
        if let Some(s) = g.as_ref() {
            if now.duration_since(s.taken) < SNAP_TTL {
                return s.entries.clone();
            }
        }
    }
    let entries = build_snapshot();
    if let Ok(mut g) = cache.lock() {
        *g = Some(Snapshot {
            taken: Instant::now(),
            entries: entries.clone(),
        });
    }
    entries
}

/// `_find_comfyui_pids` scans with a FRESH `psutil.process_iter` every call —
/// no TTL (that only covers status-side helpers). A launcher that just
/// spawned its child must see it on the very next stop, so the kill path
/// rebuilds instead of reading the cache.
pub fn proc_snapshot_fresh() -> Vec<(u32, String)> {
    let entries = build_snapshot();
    if let Ok(mut g) = snapshot_cache().lock() {
        *g = Some(Snapshot {
            taken: Instant::now(),
            entries: entries.clone(),
        });
    }
    entries
}

fn build_snapshot() -> Vec<(u32, String)> {
    let mut entries: Vec<(u32, String)> = Vec::new();
    if let Ok(rd) = std::fs::read_dir("/proc") {
        for ent in rd.flatten() {
            let Ok(pid) = ent.file_name().to_string_lossy().parse::<u32>() else {
                continue;
            };
            // cmdline is NUL-separated argv; psutil joins it with single spaces
            // and an empty cmdline (kernel threads) is skipped.
            let Ok(raw) = std::fs::read(ent.path().join("cmdline")) else {
                continue;
            };
            let cmd: String = raw
                .split(|b| *b == 0)
                .filter(|a| !a.is_empty())
                .map(|a| String::from_utf8_lossy(a).into_owned())
                .collect::<Vec<_>>()
                .join(" ");
            if cmd.is_empty() {
                continue;
            }
            entries.push((pid, cmd));
        }
    }
    // Lowest pid wins like pgrep's first line; /proc readdir order is not that.
    entries.sort_by_key(|(pid, _)| *pid);
    entries
}

/// `pgrep -f pattern`: regex search over the snapshot, our own pid excluded,
/// lowest pid wins. A pattern that will not compile is "no match" (app.py).
pub fn find_pid(pattern: &str) -> Option<u32> {
    let rx = build_regex(pattern)?;
    let me = std::process::id();
    proc_snapshot()
        .into_iter()
        .filter(|(pid, _)| *pid != me)
        .find(|(_, cmd)| rx.is_match(cmd))
        .map(|(pid, _)| pid)
}

fn build_regex(pattern: &str) -> Option<regex::Regex> {
    // platform_compat.process_regex: case-insensitive on Windows only, where
    // `llama-server.EXE` must still answer to `llama-server(?:\.exe)?`.
    #[allow(unused_mut)]
    let mut b = regex::RegexBuilder::new(pattern);
    #[cfg(windows)]
    b.case_insensitive(true);
    b.build().ok()
}

/// What `/proc/<pid>/stat` gives the card: RSS, CPU seconds, start time.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ProcStat {
    pub rss_bytes: u64,
    pub cpu_secs: f64,
    pub start_epoch: f64,
}

/// Parse `/proc/<pid>/stat`. comm (field 2) may contain spaces and parens, so
/// the split runs from the LAST ')' — everything after it starts at `state`.
pub fn proc_stat(pid: u32) -> Option<ProcStat> {
    let raw = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let close = raw.rfind(')')?;
    let fields: Vec<&str> = raw[close + 1..].split_whitespace().collect();
    // After the ')': state=0 ppid=1 pgrp=2 session=3 tty_nr=4 tpgid=5 flags=6
    // minflt=7 cminflt=8 majflt=9 cmajflt=10 utime=11 stime=12 cutime=13
    // cstime=14 priority=15 nice=16 num_threads=17 itrealvalue=18 starttime=19
    // vsize=20 rss=21 (pages). vsize is BYTES and huge — taking it for rss is
    // the classic off-by-one here and it overflows the page multiply.
    if fields.len() < 22 {
        return None;
    }
    let utime: u64 = fields[11].parse().ok()?;
    let stime: u64 = fields[12].parse().ok()?;
    let starttime: u64 = fields[19].parse().ok()?;
    let rss_pages: u64 = fields[21].parse().ok()?;
    let ticks = clock_ticks() as f64;
    Some(ProcStat {
        rss_bytes: rss_pages * page_size(),
        cpu_secs: (utime + stime) as f64 / ticks,
        start_epoch: boot_time() + starttime as f64 / ticks,
    })
}

/// The `_PROC_OBJECTS` equivalent: the previous (cpu_secs, wall epoch) per pid,
/// so the second call measures the window between calls.
fn cpu_windows() -> &'static Mutex<HashMap<u32, (f64, f64)>> {
    static C: OnceLock<Mutex<HashMap<u32, (f64, f64)>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(HashMap::new()))
}

/// `psutil.Process(pid).cpu_percent(None)` — delta since this pid's previous
/// call (first call: since process start). None means the process is gone,
/// which is Python's `psutil.NoSuchProcess` -> card reads 'stopped'.
pub fn cpu_percent(pid: u32) -> Option<f64> {
    let st = proc_stat(pid)?;
    let now = now_epoch();
    let prev = cpu_windows().lock().ok().and_then(|mut m| m.insert(pid, (st.cpu_secs, now)));
    let (from_secs, from_time) = match prev {
        Some(p) if st.cpu_secs >= p.0 && now > p.1 => p,
        // First call for this pid (or a counter that went backwards, i.e. the
        // pid was recycled): measure from process start, like a fresh object.
        _ => (0.0, st.start_epoch),
    };
    let interval = now - from_time;
    if interval <= 0.0 {
        return Some(0.0);
    }
    Some(100.0 * (st.cpu_secs - from_secs) / interval)
}

/// Python: `datetime.fromtimestamp(create_time()).strftime('%Y-%m-%d %H:%M:%S')`
/// — local time, no fractional part.
#[cfg(unix)]
pub fn uptime_string(start_epoch: f64) -> String {
    let secs = start_epoch as libc::time_t;
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    if unsafe { libc::localtime_r(&secs, &mut tm) }.is_null() {
        return String::new();
    }
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        tm.tm_year + 1900,
        tm.tm_mon + 1,
        tm.tm_mday,
        tm.tm_hour,
        tm.tm_min,
        tm.tm_sec,
    )
}

/// Local time needs a libc localtime_r. This is the same empty string the unix
/// path already returns when the conversion fails, which callers render as "no
/// uptime to show" -- and `live_ctx::machine_probeable()` keeps the whole
/// /proc-derived card off the wire on those OSes anyway.
#[cfg(not(unix))]
pub fn uptime_string(_start_epoch: f64) -> String {
    String::new()
}

/// `int(time.time() - create_time())` — note Python truncates toward zero with
/// `int()`, it does not round.
pub fn uptime_seconds(start_epoch: f64) -> i64 {
    (now_epoch() - start_epoch) as i64
}

#[cfg(test)]
mod tests {
    use super::*;

    // The process-owning half of this suite reads /proc and execs POSIX tools,
    // and the not(unix) `proc_snapshot` is honestly empty — the same reason
    // `live_ctx::machine_probeable()` keeps the /proc-derived card off the wire
    // on those OSes. Gating these tests to unix is what lets
    // `cargo test -p manager-server` pass on a Windows box instead of panicking
    // in `spawn("sleep")`; `a_pattern_that_cannot_compile...` (a stub answer) and
    // `procs_match_psutil` (self-skips without PROC_CHECK) stay portable.
    /// A process we own, with a cmdline no other process on the box has.
    #[cfg(unix)]
    struct Spawned(std::process::Child);
    #[cfg(unix)]
    impl Drop for Spawned {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
    #[cfg(unix)]
    fn spawn(tag: &str, args: &[&str]) -> Spawned {
        Spawned(
            std::process::Command::new(args[0])
                .args(&args[1..])
                .env("D8_PROC_TAG", tag)
                .spawn()
                .unwrap(),
        )
    }

    #[cfg(unix)]
    #[test]
    fn snapshot_skips_kernel_threads_and_owns_real_ones() {
        let s = spawn("t1", &["sleep", "31"]);
        let pid = s.0.id();
        // /proc is written as the child execs, and a loaded runner can sit past
        // a fixed 150 ms — poll instead of sleeping, and fail on the timeout.
        let mut found = None;
        for _ in 0..40 {
            found = proc_snapshot().into_iter().find(|(p, _)| *p == pid);
            if found.is_some() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        let (_, cmd) = found.expect("the sleep we started is in the snapshot");
        assert_eq!(cmd, "sleep 31", "cmdline is argv joined by single spaces");
    }

    #[test]
    fn a_pattern_that_cannot_compile_is_no_match_not_an_error() {
        // app.py: `except re.error: return None` — a card with a broken
        // process_pattern reads 'stopped', the poll does not fail.
        assert!(find_pid("vllm serve ([").is_none());
    }

    #[cfg(unix)]
    #[test]
    fn lowest_pid_wins_and_our_own_pid_never_does() {
        let a = spawn("t2a", &["sleep", "32"]);
        let b = spawn("t2b", &["sleep", "32"]);
        // `proc_snapshot` answers from a 1 s cache (SNAP_TTL, python's
        // _PROC_SNAP_TTL), and a test running on another thread can have filled
        // it moments before these two children existed — a fixed 150 ms sleep
        // then reads a snapshot that does not contain them. Poll instead: the
        // cache turns over inside the window, so a real failure is a timeout.
        let mut hit = find_pid(r"^sleep 32$");
        for _ in 0..40 {
            if hit.is_some() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
            hit = find_pid(r"^sleep 32$");
        }
        let hit = hit.expect("both sleeps match");
        assert!(
            hit == a.0.id() || hit == b.0.id(),
            "matched one of ours, not some unrelated process"
        );
        assert_eq!(
            hit,
            std::cmp::min(a.0.id(), b.0.id()),
            "lowest pid wins (pgrep's first line)"
        );

        // Our own cmdline must never be the match, even though it is in the
        // snapshot (the manager must not adopt itself as a service process).
        let self_cmd = std::env::current_exe().unwrap().display().to_string();
        assert!(find_pid(&regex::escape(&self_cmd)).is_none_or(|p| p != std::process::id()));
    }

    #[cfg(unix)]
    #[test]
    fn cpu_percent_measures_the_window_between_calls_not_since_boot() {
        let busy = spawn("t3", &["/bin/sh", "-c", "while :; do :; done"]);
        let pid = busy.0.id();
        // /proc reports CPU in CLK_TCK ticks (10 ms). Measured in the
        // microseconds after spawn the loop has burned zero ticks and the
        // figure is honestly 0, which is what made this test flaky on a busy
        // box — let it run long enough to have consumed at least one.
        std::thread::sleep(std::time::Duration::from_millis(200));
        // Prime the window (psutil's first call measures from process start,
        // which includes the shell's own startup, so it is never a clean 100).
        let first = cpu_percent(pid).expect("alive");
        assert!(first > 0.0, "a busy loop has burned something: {first}");
        std::thread::sleep(std::time::Duration::from_secs(1));
        let idle_first = {
            let sleeper = spawn("t4", &["sleep", "33"]);
            std::thread::sleep(std::time::Duration::from_millis(300));
            cpu_percent(sleeper.0.id()).expect("alive")
        };
        assert!(idle_first < 20.0, "a sleeper costs nothing: {idle_first}");
        // The window between two calls on a busy loop is ~one core. The box
        // may be busy (an earlier full-suite run under a -j4 compile measured
        // 56 on the first window), so take the best of up to three windows —
        // each is still a fresh between-calls measure, which is the contract.
        let mut second = cpu_percent(pid).expect("still alive");
        for _ in 0..2 {
            if second > 60.0 {
                break;
            }
            std::thread::sleep(std::time::Duration::from_secs(1));
            second = cpu_percent(pid).expect("still alive");
        }
        assert!(second > 60.0, "one second of window on a busy loop: {second}");

        // A dead pid is None, which is Python's NoSuchProcess -> 'stopped'.
        let gone = {
            let tmp = spawn("t5", &["sleep", "0.01"]);
            let p = tmp.0.id();
            drop(tmp); // killed and reaped
            std::thread::sleep(std::time::Duration::from_millis(200));
            p
        };
        assert!(cpu_percent(gone).is_none(), "gone is not 0, it is nothing");
    }

    #[cfg(unix)]
    #[test]
    fn rss_is_bytes_and_start_time_is_from_boot_not_from_wall_clock() {
        let s = spawn("t6", &["sleep", "34"]);
        let pid = s.0.id();
        std::thread::sleep(std::time::Duration::from_millis(200));
        let st = proc_stat(pid).expect("alive");
        assert!(st.rss_bytes > 100_000, "sleep has an RSS: {}", st.rss_bytes);
        assert!(st.rss_bytes < 50_000_000, "sleep is small: {}", st.rss_bytes);
        let now = now_epoch();
        assert!(
            st.start_epoch > now - 10.0 && st.start_epoch <= now + 1.0,
            "start came from btime+starttime: {}",
            st.start_epoch
        );
        assert!(uptime_seconds(st.start_epoch) >= 0);
        assert_eq!(uptime_string(st.start_epoch).len(), 19, "%Y-%m-%d %H:%M:%S");
    }

    /// Cross-check against real psutil: run
    /// `.venv/bin/python tests/proc_fixture.py /tmp/proccheck.json` first, then
    /// `PROC_CHECK=/tmp/proccheck.json cargo test -p manager-server procs_match_psutil -- --exact`
    /// (skipped in ordinary runs, so the unit suite stays self-contained).
    #[test]
    fn procs_match_psutil() {
        let path = match std::env::var("PROC_CHECK") {
            Ok(p) => p,
            Err(_) => {
                eprintln!("PROC_CHECK unset — skipping the psutil cross-check");
                return;
            }
        };
        let raw = std::fs::read_to_string(&path).expect("fixture missing");
        let doc: serde_json::Value = serde_json::from_str(&raw).unwrap();
        for ent in doc["processes"].as_array().unwrap() {
            let pid = ent["pid"].as_u64().unwrap() as u32;
            let st = proc_stat(pid).unwrap_or_else(|| panic!("pid {pid} gone"));
            // RSS: both sides read the same kernel counter; allow a page of
            // movement between the two reads.
            let py_rss = ent["rss_bytes"].as_u64().unwrap() as f64;
            assert!(
                (st.rss_bytes as f64 - py_rss).abs() <= 8192.0,
                "pid {pid}: rust {} vs psutil {}",
                st.rss_bytes,
                py_rss
            );
            // create_time: same btime + starttime/CLK_TCK arithmetic.
            let py_start = ent["create_time"].as_f64().unwrap();
            assert!(
                (st.start_epoch - py_start).abs() < 0.05,
                "pid {pid}: rust {start} vs psutil {py_start}",
                start = st.start_epoch
            );
            // CPU seconds since start: psutil's cpu_times().user + .system is
            // the same utime+stime counter divided by CLK_TCK. Rust runs later,
            // so the number can only have grown — by at most (elapsed x cores).
            let py_secs = ent["cpu_secs_total"].as_f64().unwrap();
            let sampled = ent["sampled_at"].as_f64().unwrap();
            let elapsed = now_epoch() - sampled;
            assert!(
                st.cpu_secs >= py_secs - 0.01,
                "pid {pid}: rust {} went BELOW psutil {py_secs}",
                st.cpu_secs
            );
            assert!(
                st.cpu_secs - py_secs <= elapsed * 4.0 + 0.05,
                "pid {pid}: rust {} vs psutil {py_secs} over {elapsed:.1}s — CLK_TCK math?",
                st.cpu_secs
            );
            assert!(st.cpu_secs < py_secs + 1e6);
        }
    }
}
