//! F.1b — the shell-owned accumulator.
//!
//! Port of app.py's `_totals_background_poller` (loop) + `_totals_poll_once`
//! (cycle). Runs ONLY when MANAGER_LEDGER_OWNER=shell: the backend's own
//! poller short-circuits via the F.1 off-switch (`_ledger_owner_is_shell`),
//! so exactly one process moves the ledger at a time.
//!
//! Architecture note: Python sampled by calling the metric/power functions
//! in-process. The shell cannot run those probes (engine auth, log parsing,
//! docker names), so the cycle treats the BACKEND ROUTES as its data source:
//! GET /api/service/<key>/power answers running/watts/uptime_seconds and
//! GET /api/service/<key>/metrics answers the token/work payload — both pure
//! reads once the off-switch is on. Everything that WRITES the ledger
//! (accumulate/integrate/bank/snapshot) is the shell's totals_ledger module.
//!
//! Not ported here: nothing left — F.1c added the ComfyUI history diff and
//! the media-backend output diff (media_track) on top of the service loop.

use crate::config_read;
#[cfg(unix)]
use crate::media_track;
use crate::totals_ledger::{self, now_epoch};
use serde_json::Value;
use std::time::Duration;

/// app.py TOTALS_POLL_INTERVAL
const TOTALS_POLL_INTERVAL: u64 = 5;
/// app.py LEDGER_SNAPSHOT_INTERVAL
const LEDGER_SNAPSHOT_INTERVAL: f64 = 1800.0;

/// Python's `_LEDGER_SNAPSHOT_NEXT` module global.
static SNAPSHOT_NEXT: std::sync::Mutex<f64> = std::sync::Mutex::new(0.0);

pub fn spawn_if_owner() {
    if !totals_ledger::owner_is_shell() {
        return;
    }
    tokio::spawn(async {
        eprintln!(
            "totals poller: sampling running services every {TOTALS_POLL_INTERVAL}s"
        );
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(10))
            .build()
            .unwrap_or_else(|_| reqwest::Client::new());
        let base = std::env::var("BACKEND_ORIGIN")
            .map(|v| v.trim_end_matches('/').to_string())
            .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string());
        // Python: `last_n, last_err = -1, None` — journal hygiene, log on
        // state change only (a 5-s loop is ~430k lines/month otherwise).
        let mut last_n: i64 = -1;
        let mut last_err: Option<String> = None;
        loop {
            match poll_once(&client, &base).await {
                Ok(n) => {
                    if n != last_n {
                        eprintln!("totals poller: sampling {n} running service(s)");
                        last_n = n;
                    }
                    last_err = None;
                }
                Err(e) => {
                    if last_err.as_deref() != Some(e.as_str()) {
                        eprintln!("totals poller: {e}");
                        last_err = Some(e);
                    }
                }
            }
            tokio::time::sleep(Duration::from_secs(TOTALS_POLL_INTERVAL)).await;
        }
    });
}

/// _totals_poll_once. Per-service failures are swallowed exactly like
/// Python's `except Exception: continue`; a service that IS sampled counts
/// toward the journal line.
async fn poll_once(client: &reqwest::Client, base: &str) -> Result<i64, String> {
    let services = match config_read::services_or_fresh_default() {
        Some(Value::Object(m)) => m,
        // services.json present but unparseable: Python would raise here and
        // the loop would log the exception. Same effect.
        _ => return Err("services.json unreadable".to_string()),
    };
    let mut n = 0i64;
    for (key, service) in &services {
        if try_service(client, base, key, service).await {
            n += 1;
        }
    }
    // Python diffs ComfyUI history + media-backend output here (F.1c).
    // Both need /proc discovery, so on Windows they stay frozen (the
    // machine_probeable gate pattern; the cutover flag is Linux-only too).
    #[cfg(unix)]
    {
        let servers = tokio::task::spawn_blocking(media_track::find_comfyui_servers)
            .await
            .unwrap_or_default();
        if !servers.is_empty() {
            let hist = media_track::fetch_history(client, &servers).await;
            if !hist.is_empty() {
                if let Err(e) = totals_ledger::track_comfyui(&hist) {
                    eprintln!("totals poller: comfyui track failed: {e}");
                }
            }
        }
        let stats = tokio::task::spawn_blocking(media_track::output_totals)
            .await
            .unwrap_or_default();
        if let Err(e) = totals_ledger::track_mb(&stats) {
            eprintln!("totals poller: media track failed: {e}");
        }
    }
    ledger_snapshot();
    Ok(n)
}

/// One service, one cycle. True = sampled (Python's `n += 1` paths).
async fn try_service(client: &reqwest::Client, base: &str, key: &str, service: &Value) -> bool {
    // `service.get('loader') or 'vllm'` — empty/None falls to vllm.
    let loader = service
        .get("loader")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("vllm")
        .to_string();
    // The /power payload's `running` is exactly
    // `check_service_status(key) and status['status'] == 'running'`
    // (app.py:13155 get_service_power). A relay failure is this cycle's
    // per-service `except: continue`.
    let power = match get_json(client, base, &format!("/api/service/{key}/power")).await {
        Ok(v) => v,
        Err(_) => return false,
    };
    if power.get("running").and_then(Value::as_bool) != Some(true) {
        totals_ledger::bank_stopped(key);
        return false;
    }
    let watts = power.get("watts").and_then(Value::as_f64).unwrap_or(0.0);
    let uptime = power.get("uptime_seconds").and_then(Value::as_f64);
    match loader.as_str() {
        "vllm" | "paiton" | "radiance" | "strata" => {
            let m = match get_json(client, base, &format!("/api/service/{key}/metrics")).await {
                Ok(v) => v,
                Err(_) => return false,
            };
            // vllm branch: `if err or payload is None: continue`; the route
            // encodes both as success:false. strata branch: an exception in
            // _strata_metrics continues — success:false covers that too.
            if m.get("success").and_then(Value::as_bool) != Some(true) {
                return false;
            }
            let p = or0(m.get("prompt_tokens"));
            let g = or0(m.get("generation_tokens"));
            let cached = match m.get("cached") {
                Some(v) if !v.is_null() => {
                    Some(v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)).unwrap_or(0))
                }
                _ => None,
            };
            let t_delta = totals_ledger::accumulate_tokens(key, p, g, cached);
            // Python: get_service_power(key) integrates energy (its payload
            // watts is the raw value, not rounded — app.py:13245).
            totals_ledger::integrate_power(key, true, watts, uptime);
            totals_ledger::accumulate_energy(key, watts);
            totals_ledger::note_work(key, or0(m.get("requests_running")), t_delta > 0);
            true
        }
        "lmstudio" | "llama_cpp" => {
            // No cumulative counters; the log/slot parse knows which slots
            // are busy. A metrics failure is Python's `except:
            // _note_work(key, 0, False)` — work stops, energy keeps banking.
            let rr = match get_json(client, base, &format!("/api/service/{key}/metrics")).await {
                Ok(m) if m.get("success").and_then(Value::as_bool) == Some(true) => {
                    or0(m.get("requests_running"))
                }
                _ => 0,
            };
            totals_ledger::note_work(key, rr, false);
            totals_ledger::integrate_power(key, true, watts, uptime);
            totals_ledger::accumulate_energy(key, watts);
            true
        }
        // ollama and anything else: no poller branch in Python.
        _ => false,
    }
}

/// _ledger_snapshot's timing half (the file work is totals_ledger's).
fn ledger_snapshot() {
    let now = now_epoch();
    let due = {
        let mut next = match SNAPSHOT_NEXT.lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        if now < *next {
            false
        } else {
            *next = now + LEDGER_SNAPSHOT_INTERVAL;
            true
        }
    };
    if due {
        if let Some(dir) = totals_ledger::owner_cfg_dir() {
            totals_ledger::snapshot_pair(&dir);
        }
    }
}

async fn get_json(client: &reqwest::Client, base: &str, path: &str) -> Result<Value, String> {
    let url = format!("{base}{path}");
    let resp = client
        .get(&url)
        .send()
        .await
        .map_err(|e| format!("GET {path}: {e}"))?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("GET {path} -> {status}"));
    }
    resp.json::<Value>().await.map_err(|e| format!("GET {path}: {e}"))
}

/// Python's `int(payload.get(k) or 0)`.
fn or0(v: Option<&Value>) -> i64 {
    match v {
        Some(Value::Number(n)) => n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f as i64))
            .unwrap_or(0),
        Some(Value::String(s)) => s.trim().parse().unwrap_or(0),
        _ => 0,
    }
}
