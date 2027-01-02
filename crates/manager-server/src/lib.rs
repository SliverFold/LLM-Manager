//! Strangler shell (Phase A of the Rust port) as a library so both the
//! standalone bin and the unified `manager` dispatcher can run it.
//!
//! Shape: this process owns the public port. It serves the baked Next.js
//! frontend statically, answers /api/autostart itself (APPIMAGE lives in THIS
//! process env, like the old Next server), and proxies everything else under
//! /api/* to the Python backend. It stamps X-Manager-Remote / X-Manager-Proxy
//! from the real socket (ConnectInfo) exactly like manager-server.js +
//! middleware.ts did — clients cannot forge either.
//!
//! Shell introspection lives at /.shell/info so it never shadows a backend
//! endpoint (the dashboard's /api/health must reach Flask untouched).

use std::convert::Infallible;
use std::net::SocketAddr;
use std::path::PathBuf;

use axum::extract::connect_info::ConnectInfo;
use axum::extract::{Query, Request, State};
use axum::http::header::HeaderValue;
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use serde_json::json;
use tower::ServiceExt;
use tower_http::services::ServeDir;

pub mod alerts_bell;
pub mod alerts_write;
pub mod auth_write;
pub mod autostart;
pub mod basalt;
pub mod benchmarks;
pub mod cloud_write;
#[cfg(unix)]
pub mod comfyui;
pub mod config_read;
pub mod config_write;
pub mod flask_json;
#[cfg(unix)]
pub mod gallery;
mod gpu_state;
pub mod hermes_card;
pub mod hermes_cli_write;
#[cfg(unix)] // regen + POSIX side effects only; the python backend owns this on Windows
pub mod hermes_profile;
pub mod hermes_write;
pub mod home_logs;
pub mod installer_logs;
#[cfg(unix)]
pub mod installer_jobs;
// Phase G.3a: the installer-status sweep (helpers + detect_system); see the
// module docs. installer_status.rs builds on it for the route itself.
pub mod inst_probe;
// Phase G.3b: GET /api/installer/status — sweep answered locally, jobs key
// fetched from the backend, or read in-process once P.3's
// MANAGER_JOBS_OWNER=shell engine owns the ledger.
pub mod inst_status;
// Phase D.17: the model picker’s directory listing (/api/models/browse) —
// read what is on disk and answer now, so the picker works mid-restart.
pub mod model_browse;
pub mod model_scan;
// Model Map scanners (I.1b): only reachable through model_scan (unix-gated)
// and the I.1b-2 map routes — relay-only allowance on Windows.
#[cfg_attr(windows, allow(dead_code))]
pub mod model_map;
// I.1c part 2: the loader-probe chain; routes register only under the
// MANAGER_MODELMAP_OWNER=shell gate (unix), so Windows keeps this compiled
// for the gate but never called.
#[cfg_attr(windows, allow(dead_code))]
mod model_loaders;
// Phase I.1c part 3: the map page's system scan + reveal; same registration
// rules as the other map routes (unix flag, compiled-but-uncalled on Windows).
#[cfg_attr(windows, allow(dead_code))]
mod map_system;
pub mod model_write;
// Phase D.18: the Radiance card's model list (/api/installer/radiance/models) —
// a generated copy of installer.RADIANCE_MODELS plus one exists() per model, so
// the selector fills in without a backend.
/// The engine context probe (`app.py:live_context`) — D.7 groundwork, not yet
/// wired into a route; see the module docs.
pub mod live_ctx;
#[cfg(unix)]
pub mod media_backends_gen;
pub mod media_docker;
// Q.11: the media cards' Stop. Unix-only like the /proc tell scan it needs and
// the cfg(unix) route group it is registered in; Windows keeps relaying.
#[cfg(unix)]
pub mod media_run;
pub mod radiance;
pub mod radiance_catalog;
pub mod searxng;
// Phase N.1: the model-access revokes (the LiteLLM admin-API client lives
// here; the mints and the gateway's own lifecycle do not).
pub mod friend_scripts;
// Phase Q.7: naming a card and restarting the gateway (MANAGER_MODEL_ACCESS_OWNER).
pub mod gateway_routes;
pub mod launcher;
pub mod loader_perf_gen;
#[cfg(unix)]
pub mod loader_schemas_gen;
#[cfg(unix)]
pub mod media_track;
pub mod model_access;
pub mod model_catalog_gen;
pub mod net_status;
pub mod paiton_catalog_gen;
pub mod litellm;
pub mod peers;
pub mod py_yaml;
pub mod poller;
pub mod procs;
mod regen;
// Phase G.4: the OpenViking cluster under MANAGER_OPENVIKING_OWNER=shell.
// POSIX-only module: on Windows the routes are never registered and the
// generic relay answers, like the ledger/peers routes pre-flag.
#[cfg(unix)]
pub mod openviking;
pub mod proxy;
pub mod service_cfg;
pub mod service_logs;
pub mod services;
pub mod settings_write;
pub mod sha256;
pub mod stack_backup;
pub mod stale;
pub mod system_state;
pub mod tailscale;
pub mod totals_ledger;
pub mod updater;
pub mod updater_write;
// Phase Q.14: the Update All cluster (catalog, scan, sweep) under
// MANAGER_UPDATE_ALL_OWNER=shell. Tables come from installer.py. cfg(unix)
// like installer_jobs: the sweep runs POSIX installers, file modes and POSIX
// signals, so a Windows shell keeps relaying the five routes whole.
#[cfg(unix)]
pub mod update_all;
#[cfg(unix)]
pub mod update_all_gen;
pub mod wall;
pub mod watchdog;

/// Shared serialization for unit tests that mutate PROCESS env (HOME,
/// MANAGER_REPO_DIR, APPIMAGE, owner flags...). env is process-global, so
/// per-module mutexes let one module's set_var leak into another's read —
/// order-dependent flakes (seen: config_read tests panicking after
/// inst_status pinned MANAGER_REPO_DIR elsewhere). Any test that writes env
/// OR calls code whose path resolution reads env (expanduser, ConfigPaths)
/// must hold env_lock() and restore keys via EnvRestore on drop.
#[cfg(test)]
pub mod test_env {
    use std::ffi::OsString;

    pub fn env_lock() -> std::sync::MutexGuard<'static, ()> {
        static L: std::sync::Mutex<()> = std::sync::Mutex::new(());
        L.lock().unwrap_or_else(|e| e.into_inner())
    }

    #[must_use = "restores the env only while alive"]
    pub struct EnvRestore {
        saved: Vec<(&'static str, Option<OsString>)>,
    }

    impl EnvRestore {
        pub fn new(keys: &'static [&'static str]) -> Self {
            Self {
                saved: keys.iter().map(|k| (*k, std::env::var_os(k))).collect(),
            }
        }
    }

    impl Drop for EnvRestore {
        fn drop(&mut self) {
            for (k, v) in self.saved.drain(..) {
                match v {
                    Some(v) => std::env::set_var(k, v),
                    None => std::env::remove_var(k),
                }
            }
        }
    }
}

#[derive(Debug)]
pub struct Config {
    /// Public port this shell listens on (default 3000, the old Next port).
    pub port: u16,
    /// Bind address (default 127.0.0.1; SHELL_HOST=0.0.0.0 for LAN, the
    /// same switch the Next unit's HOSTNAME env gave).
    pub host: String,
    /// Python backend origin to proxy /api/* to until endpoints move over.
    pub backend: String,
    /// Directory holding the baked frontend (STATIC_EXPORT=1 next build -> out/).
    pub static_dir: PathBuf,
}

impl Config {
    pub fn from_env() -> Self {
        Self {
            port: std::env::var("SHELL_PORT")
                .ok()
                .and_then(|p| p.parse().ok())
                .unwrap_or(3000),
            host: std::env::var("SHELL_HOST").unwrap_or_else(|_| "127.0.0.1".to_string()),
            backend: std::env::var("BACKEND_ORIGIN")
                .unwrap_or_else(|_| "http://127.0.0.1:9000".to_string()),
            static_dir: std::env::var("STATIC_DIR")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("frontend/out")),
        }
    }
}

/// /.shell/* is the shell's own namespace — the backend has nothing there, so
/// a caller that isn't this machine gets what python would have handed them:
/// 404. The sweep in particular runs subprocesses for a remote stranger
/// otherwise.
async fn shell_info_gated(
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
) -> Response {
    if !peer.ip().is_loopback() {
        return axum::http::StatusCode::NOT_FOUND.into_response();
    }
    shell_info().await.into_response()
}

async fn shell_probes_gated(
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    Query(q): Query<std::collections::BTreeMap<String, String>>,
) -> Response {
    if !peer.ip().is_loopback() {
        return axum::http::StatusCode::NOT_FOUND.into_response();
    }
    shell_probes_installer_status(Query(q)).await.into_response()
}

async fn shell_info() -> impl IntoResponse {
    Json(json!({
        "ok": true,
        "shell": "manager-server",
        // The label lags the work (it still read 'D.10' three phases later);
        // the honest source of truth is answered_by_rust below, so name the
        // range and say so rather than maintaining a second list.
        "phase": "A.1 + D.1-E.2 (see answered_by_rust)",
        "answered_by_rust": [
            "GET /",
            "/_next/*",
            "/api/autostart",
            "/.shell/info",
            "GET /.shell/probes/installer-status (G.3a: the whole 31-probe detection sweep answered by the shell — kept as the raw-sweep parity surface; /api/installer/status itself flipped in G.3b)",
            "308 /api/* -> no-slash",
            "GET /api/card-order",
            "GET /api/chat-order",
            "POST /api/card-order + POST /api/chat-order (validated, written through app.py's atomic rule)",
            "POST /api/service/<key>/{config,settings,vram,gpus,max-model-len,kv-cache,cpu-offload,strata-params,reset-params,context,perf-preset} (services.json rewritten with app.py's merge rules; the gate runs before the disk; perf-preset validates against the loader's own perf_presets catalog; context also re-syncs the bound Hermes profile and swallows that failure the way app.py does, which makes it unix-only — Windows relays it)",
            "POST /api/services/<key>/chat-harness (the Chat-button harness picker; same services.json edit, but it rings the backend's loopback stop-harness bell BEFORE the write because app.py's teardown branches on the harness the card HAD — 'hermes' means the key is removed, not set)",
            "POST /api/cloud/{add,remove,set,chat} (O.1: the Cloud card's writes — config/cloud.json exactly as _cloud_save writes it (indent=2, ensure_ascii, one trailing newline, mode 0600, insertion order, id = 'c'+8 hex), the 12-endpoint ceiling on records that survive _cloud_load's filter, preset base_url/label fill and provider id store, the models/ prefix strip after the [:120] cut, character-not-byte truncation everywhere, the routes-changed bell after add/remove saves and the cloud-<eid> stop-harness bell BEFORE a set save, the bound Hermes chat profile deleted best-effort (30 s, every failure swallowed) on remove, and /chat as a 90 s server-side proxy with the last-32-messages / 16k-char trim, 1..=8192 max_tokens clamp and provider failures spelled the way urllib spells them; the GET list and the model probe stay relayed)",
            "GET /api/manager/version",
            "GET /api settings + POST /api/settings (five known dashboard keys merged into dashboard-settings.json with app.py coercion rules and its indent=2 dump; a file holding NaN/Infinity relays)",
            "POST /api/models/map/ignore + POST /api/models/scan-roots (model-ignore.json indent=2 and platform.json indent=4 written with app.py's merge/create rules; scan-roots validates paths against the same /proc/mounts drive discovery the backend scan uses)",
            "POST /api/models/scan + GET /api/models/scan (I.1a: under MANAGER_MODELMAP_OWNER=shell the shell runs the rogue-model walk itself — fixed roots home+/data+/mnt+/media, realpath known-dir pruning (platform.json roots + drive mounts + services model_path + every dir the I.1b model_map store scanners detect), app.py's skip set/suffixes/1 KiB + 0.5 GiB gates, live checked counter, model-scan.json persisted indent=2; unset flag = relay untouched; Windows = never registered)",
            "POST /api/models/map/delete (I.1c: same flag — normpath containment to the scan roots, shard/layer group collection, service-basename + running-docker-mount in-use backstop, dry_run reports the whole group, unlink removes links only, rogue cache pruned + model-scan.json rewritten in place)",
            "GET /api/models/map (I.1c: same flag — the shell composes the map locally: unified scan x loader list_models (detect gates: which()/docker tags/lms ls/ollama API/Strata fingerprint maps + host capacity), services.json entries, _models_cached TTL 15 s keyed on the relayed installer-job key, then app.py's _mm_match A-D cascade resolves store/service refs onto physical files and groups by nearest root)",
            "GET /api/models/map/system + POST /api/models/map/reveal (I.1c part 3: same flag — the map page's own footprint scan runs in the shell: du -sb with the deadline'd walk fallback, the docker images/ps/volumes trio with app.py's parsers, the HOME pyvenv.cfg walk with depth-4 stop and the prune set, Hermes profile session counts, OpenViking du with remembered sizes, 60 s TTL cache with stale-while-revalidate and the config/model-map-system.json indent=2 round trip; reveal = expanduser/realpath/exists + the gallery's finder cascade; unset flag = relay untouched; Windows = never registered)",
            "POST /api/alerts (alerts.json four-key save normalized like _alerts_cfg, indent=2+newline mode 0600; test/clear_history requests relay whole so the watchdog history has one owner)",
            "POST /api/alerts/raise (the alert bell every internal writer rings: 60s per-tag cooldown, 30-entry newest-first history, exact-host Slack/Discord JSON payloads so a look-alike hook host gets plain text, loopback-only)",
            "GET /api/updater/mode",
            "GET /api/updater/check + GET /api/updater/rollback-info (git-shape comparison in MANAGER_REPO_DIR or the GitHub release feed, 6 h cache + ?force)",
            "POST /api/updater/apply + POST /api/updater/rollback (I.3: the write side answered in the shell — update_history.json recorded, stack-*-pre-update / -pre-rollback snapshot (config JSON + generated scripts + VERSION, manifest.json inside), git checkout -- VERSION + pull --ff-only (MANAGER_UPDATE_BRANCH, default main), VERSION patch bump + today's date, frontend/build.sh, then the detached systemctl --user restart (MANAGER_RESTART_UNITS overrides the unit list; at the flip it points at llm-manager-rust) with app.py's 3 s confirm loop and config/last_restart.log tail; Windows relays)",
            "GET /api/backups",
            "GET /api/service/<key>/logs",
            "GET /api/comfyui/logs",
            "GET /api/media/backend/logs",
            "POST /api/media/backend/stop (Q.11: under MANAGER_MEDIA_OWNER=shell the shell finds the backend's pids the way the status card does — a tell in argv[0], or the executable name plus adjacent argv elements, plus the arg-tell that keeps a hand-started Basalt invisible — SIGTERMs them, waits out the port, and names the pids in the message; unknown slug and 'not running' are 400s. The litellm slug relays even with the flag on: Stop sets the keepalive suppression flag and the rail still runs in Flask. Windows never registers it)",
            "POST /api/media/backend/start (Q.12: under MANAGER_MEDIA_OWNER=shell the shell builds the launch line the card has always used — per-slug argv, the catalog model resolved by the same download rules, the venv/PYTHONPATH guards, ~/logs/<slug>.log, detached with setsid — then records LAUNCHED_MEDIA_PIDS/MEDIA_RUN_SINCE so Stop and the output totals see the run. Not installed, no model, port in use and DiffRhythm are 400s with the python messages; a failed exec is the 500. The litellm slug relays even with the flag on: its Start writes the router file and re-arms the keepalive rail, both inside Flask. Windows never registers it)",
            "GET /api/model-access/friends",
            "GET /api/service/<key>/config",
            "GET /api/installer/last-logs",
            "GET /api/benchmarks/results",
            "GET /api/benchmarks/scores (archives + benchcenter JSON store + bench_reference.json)",
            "GET /api/models/browse",
            "GET /api/installer/radiance/models",
            "GET /api/installer/status (G.3b: the 31-probe sweep answered by the shell + the 'jobs' key fetched per call from the backend's GET /api/installer/jobs — the job engine relays until MANAGER_JOBS_OWNER=shell; Windows relays whole)",
            "GET+POST /api/installer/searxng/engines + POST /api/installer/searxng/toggle (G.1: settings.yml read/rewrite through serde_yaml's order-preserving round-trip — same file, same semantics as PyYAML safe_load/safe_dump(sort_keys=False); the docker-CLI side of the toggle relays whole)",
            "POST /api/installer/openviking/toggle + GET+POST /api/installer/openviking/mode + POST /api/installer/openviking/autostart + the 25 s-settle/15 s supervise loop (G.4: under MANAGER_OPENVIKING_OWNER=shell the shell also runs the manager-mode children — unit ExecStart parsed, process_group(0) so kill_group owns the tree, pid-file adoption across restarts, five-restarts-per-half-hour cap, SIGTERM child-stop — while app.py stands its supervise/atexit hands off under the same flag; unset flag = relay untouched, Windows = never registered)",
            "POST /api/comfyui/start + /api/comfyui/stop (G.5: under MANAGER_COMFYUI_OWNER=shell the shell launches detached into its own group with the exact gpu/safe_path/venv-containment gates and kills the whole tree like psutil does; the matcher is media_track's, shared with the status side; unset flag = relay untouched, Windows = never registered)",
            "GET /api/media/gallery + /thumb + /file + /preview + /codec-test.mp4 + POST /trash + /reveal (F.2b: under MANAGER_GALLERY_OWNER=shell the shell scans the same roots (comfy three + every non-llm-kind backend x six probed subdirs + platform.json custom dirs), keeps the same single global 60 s scan cache that the route filters and sorts after, writes thumbs/previews into the repo's media-thumbs|media-previews caches with the same sha1 keys, serves file/preview Range'd, moves to the real XDG trash with trashinfo, and picks the reveal finder with the same DISPLAY/wayland cascade; unset flag = relay untouched, Windows = never registered)",
            "GET /api/auth/status (gate-exempt like app.py: header walls only)",
            "POST /api/auth/{set-token,clear-token} (auth.json rewritten as app.py's _auth_set dumps it: flat separators, call-order keys, 0600, only sha256(token) on disk; 8\u{2013}128 printable characters, 409 while MANAGER_TOKEN owns the password)",
            "POST /api/auth/wall-local (config/security.env rewritten in _read/_write_security_env's order, comments and bare lines dropped like Python drops them; refused with a 409 until a password exists)",
            "GET /api/phone-access",
            "GET /api/network-info",
            "GET /api/gpu (amdgpu sysfs + rocm-smi card names, hourly cache — E.5 answered always, not just when the backend is down)",
            "GET /api/system (/proc + /sys: cpu, memory, drives, hardware — E.5 answered always)",
            "GET /api/hermes/profiles",
            "GET /api/theme/hermes",
            "GET /api/hermes/desktop",
            "POST /api/hermes/desktop/launch (Q.10: the Launch button — the user's own desktop-entry Exec line with field codes dropped, else `hermes desktop --skip-build`; DISPLAY/WAYLAND_DISPLAY/… filled in from `systemctl --user show-environment` (fill-only, 4 s ceiling); spawned in its own session with stdout+stderr appended to ~/logs/hermes-desktop-launch.log; a child that died at once is explained from that log's tail, 409 with the reason. The Windows MSIX branch relays)",
            "POST /api/frontends/compaction (hermes/vcc setters only — same `hermes config set/unset` subprocesses, frontends.py env pinning (pops HERMES_HOME for default); other targets relay whole)",
            "POST /api/hermes/profiles/vcc (installer.py semantics: VCC plugin copy between profile trees + `hermes config set context.engine`; platform.json vcc_auto_engine written as json.dump(indent=4) with no trailing newline)",
            "POST /api/hermes/profiles/remove + POST /api/hermes/context + POST /api/hermes/switch + POST /api/theme/hermes set (E.8: the `hermes` CLI subprocess family — guarded profile delete, model.context_length with read-back verify, model.base_url + systemctl gateway restart, per-profile display.skin; spawn/timeout failures reproduce Python's exception text byte for byte)",
            "POST /api/service/<key>/gpus (E.8: the GPU picker — sorted-set, Strata's biggest-card-first order read from the same amdgpu sysfs scan as GET /api/gpu; no probeable cards means the whole request relays)",
            "GET /api/totals, POST /api/totals/reset, DELETE /api/totals/archives[/<i>] (F.1: ONLY when MANAGER_LEDGER_OWNER=shell — the shell owns totals.json/power_usage.json and answers from its own loaded ledger; flag unset => exactly the old behavior (GET = D.10 stale-replay, rest relay). F.1b: with the flag on, the shell's ACCUMULATOR poller samples every 5s and grows the ledger; the backend runs as data source only. F.1d: the same poller also diffs ComfyUI history (comfyui.*) and media-backend output (mb.*) on Linux; Windows keeps those frozen behind the machine_probeable gate)",
            "GET /api/peers + POST /api/peers/pair, /api/peers/add, /api/peers/<id>/forget, /api/peers/<id>/retry (P1: ONLY when MANAGER_PEERS_OWNER=shell — the shell owns config/peers.json and runs the outbound probe loop (paired: services every 5s, hello every 30s; others probed every 20s); flag unset => all five relay. Serving (/api/peer/hello, /api/peer/services) stays backend-side by design; mDNS announce/browse is P2, so snapshot reports mdns:false until it lands)",
        ],
        // Relay-first routes the shell answers for itself ONLY if the backend
        // is not listening at all (crashed / restarting). A backend that
        // answers badly keeps its own error.
        "fallback_when_backend_unreachable": [
            "GET /api/services (services.json + our own process/port probes; relay-first while the backend owns the watchdog view, LOCAL-first under MANAGER_WATCHDOG_OWNER=shell where our payload carries our own supervisor view)",
        ],
        // D.10: routes whose payload is Python's own data (a catalog, a
        // ledger), which the shell must not duplicate. It keeps the last answer
        // the backend really gave and replays it, marked stale, for up to 30
        // minutes after the port stops answering.
        "replays_last_backend_answer": [
            "GET /api/models",
            "GET /api/totals (only while MANAGER_LEDGER_OWNER is unset — F.1 makes it a local ledger answer when the flag is on)",
            "GET /api/loaders",
        ],
    }))
}

/// Trailing-slash parity with the Next router, which answers `/api/peers/`
/// with `308 -> /api/peers?qs` BEFORE the proxy rewrite runs. The UI calls a
/// handful of endpoints with the slash while Flask registers none with one
/// (verified against app.py), so without this the same call that worked under
/// Next 404s straight through the shell. Scoped to /api/ so static directory
/// semantics (ServeDir's index.html) stay untouched.
async fn slash_redirect(req: Request, next: axum::middleware::Next) -> Response {
    let uri = req.uri();
    let path = uri.path();
    if path.len() > 1 && path.starts_with("/api/") && path.ends_with('/') {
        let target = path.trim_end_matches('/');
        let loc = match uri.query() {
            Some(q) => format!("{target}?{q}"),
            None => target.to_string(),
        };
        return axum::http::Response::builder()
            .status(axum::http::StatusCode::PERMANENT_REDIRECT)
            .header(axum::http::header::LOCATION, loc)
            .body(axum::body::Body::empty())
            .unwrap_or_else(|_| axum::http::StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }
    next.run(req).await
}

/// Header parity with next.config headers(): no-cache on pages and API,
/// one-year immutable on the content-hashed asset tree.
async fn cache_control(req: Request, next: axum::middleware::Next) -> Response {
    let immutable = req.uri().path().starts_with("/_next/static/");
    let mut res = next.run(req).await;
    if immutable {
        res.headers_mut().insert(
            axum::http::header::CACHE_CONTROL,
            HeaderValue::from_static("public, max-age=31536000, immutable"),
        );
    } else {
        // Werkzeug stamps no-cache on EVERY response, but a route that sets
        // its own Cache-Control (the gallery codec-test clip: public,
        // max-age=86400) wins — and relayed backend responses already carry
        // the backend's value. So stamp only when the response is silent.
        res.headers_mut()
            .entry(axum::http::header::CACHE_CONTROL)
            .or_insert(HeaderValue::from_static("no-cache"));
    }
    res
}

/// Every /api/* request, for EVERY method, goes to the backend here — before
/// the static service ever sees it. tower-http's ServeDir answers
/// 405 Method Not Allowed for non-GET/HEAD on its own (its `fallback` only
/// runs on not-found), so leaving POST/PUT/PATCH/DELETE to the fallback chain
/// silently breaks every write the dashboard makes (start/stop, settings,
/// card edits). The Next shell had no such problem: its rewrites matched
/// /api/* for all methods.
// FromRequestParts extractors first, the consuming Request last (axum's rule).
async fn api_any(State(proxy): State<proxy::Proxy>, req: Request) -> Response {
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
    proxy.forward(req, peer).await
}

pub async fn run() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info,tower_http=warn".into()),
        )
        .init();

    let cfg = Config::from_env();
    // media_gallery.py's two startup gc threads (30 d thumbs, 14 d
    // previews) — started unconditionally, exactly like the Python app,
    // whether or not this process owns the gallery routes.
    #[cfg(unix)]
    gallery::start_gc();
    tracing::info!(
        port = cfg.port,
        backend = %cfg.backend,
        static_dir = %cfg.static_dir.display(),
        "manager-server shell starting"
    );

    let proxy = proxy::Proxy::new(&cfg.backend);

    // Static first; anything the baked frontend doesn't have goes to the
    // backend with our socket stamp attached (ConnectInfo was added by the
    // make-service below and survives into this chain).
    let p2 = proxy.clone();
    let static_dir = cfg.static_dir.clone();
    let static_then_api =
        ServeDir::new(&static_dir).fallback(tower::service_fn(move |req: Request| {
            let proxy = p2.clone();
            async move {
                let peer = req
                    .extensions()
                    .get::<ConnectInfo<SocketAddr>>()
                    .map(|ci| ci.0)
                    .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
                Ok::<_, Infallible>(proxy.forward(req, peer).await)
            }
        }));

    let app = Router::new()
        .route("/.shell/info", get(shell_info_gated))
        .route(
            "/.shell/probes/installer-status",
            get(shell_probes_gated),
        )
        .route(
            "/api/autostart",
            get(autostart::handle_get).post(autostart::handle_post),
        )
        // Phase D.1: read-only GETs the shell answers from the shared config
        // tree. Phase E.1: so are their two POSTs — a validated write through
        // the same atomic rule app.py uses. Any other method still relays.
        .route(
            "/api/card-order",
            get(config_read::handle_card_order)
                .post(config_write::handle_set_card_order)
                .fallback(api_any),
        )
        .route(
            "/api/chat-order",
            get(config_read::handle_chat_order)
                .post(config_write::handle_set_chat_order)
                .fallback(api_any),
        )
        .route(
            "/api/manager/version",
            get(config_read::handle_manager_version).fallback(api_any),
        )
        .route(
            "/api/settings",
            get(config_read::handle_settings)
                .post(settings_write::handle_update)
                .fallback(api_any),
        )
        // Phase E.6: the Model Card's and alert card's plain-file writes.
        // POST-only — every other method keeps relaying, and an alerts
        // request carrying test/clear_history relays whole (WriteChoice).
        .route(
            "/api/models/map/ignore",
            post(model_write::handle_map_ignore).fallback(api_any),
        )
        .route(
            "/api/models/scan-roots",
            post(model_write::handle_scan_roots).fallback(api_any),
        )
        .route(
            "/api/alerts",
            get(alerts_bell::handle_get)
                .post(alerts_write::handle_set)
                .fallback(api_any),
        )
        // The alert bell (app.py's raise_alert_from_shell). Every internal
        // writer rings it, so once the backend is the shell this has to answer
        // here; it keeps ONE cooldown clock and ONE history, exactly like
        // _send_alert, and stays loopback-only.
        .route(
            "/api/alerts/raise",
            post(alerts_bell::handle_raise).fallback(api_any),
        )
        .route(
            "/api/updater/mode",
            get(config_read::handle_updater_mode).fallback(api_any),
        )
        // Phase G.2: the updater read-side (see updater.rs). Phase I.3: the
        // apply/rollback POSTs are answered here as well (updater_write.rs) —
        // the Flask retirement's keystone, because an update of this install no
        // longer needs a Python process to pull, rebuild and restart itself.
        .route(
            "/api/updater/check",
            get(updater::handle_check).fallback(api_any),
        )
        .route(
            "/api/updater/rollback-info",
            get(updater::handle_rollback_info).fallback(api_any),
        )
        .route(
            "/api/updater/apply",
            post(updater_write::handle_apply).fallback(api_any),
        )
        .route(
            "/api/updater/rollback",
            post(updater_write::handle_rollback).fallback(api_any),
        )
        .route(
            "/api/backups",
            get(config_read::handle_backups).fallback(api_any),
        )
        // Phase E.9: the Basalt card. Options store, benchmark list/apply and
        // the Windows-only OpenCode registration are pure filesystem work on
        // ~/basalt + ~/logs/basalt-bench, so the shell answers them; the bench
        // RUN (spawns basalt-bench through installer's job engine) stays
        // relayed, and home-unresolvable relays like every D-phase route.
        .route(
            "/api/basalt/options",
            get(basalt::handle_options_get).post(basalt::handle_options_post),
        )
        .route(
            "/api/basalt/bench/results",
            get(basalt::handle_bench_results),
        )
        .route("/api/basalt/bench/apply", post(basalt::handle_bench_apply))
        .route("/api/basalt/opencode", post(basalt::handle_opencode_post))
        // Phase D.4: the log tails. Same rule as above — GET only; any other
        // method on the same path relays, so there is still exactly one writer.
        .route(
            "/api/service/{key}/logs",
            get(service_logs::handle_service_logs).fallback(api_any),
        )
        // Phase D.5: the two ~/logs tails and the friends store. Same rule —
        // GET only, everything else relays, so the backend stays the only
        // writer of friends.json.
        .route(
            "/api/comfyui/logs",
            get(home_logs::handle_comfyui_logs).fallback(api_any),
        )
        .route(
            "/api/media/backend/logs",
            get(home_logs::handle_media_backend_logs).fallback(api_any),
        )
        .route(
            "/api/model-access/friends",
            get(home_logs::handle_friends).fallback(api_any),
        )
        // Phase D.14: three more pure-file GETs — a service card's config
        // dialog (services.json), the installer "last run" map (~/logs), and
        // the benchmark history (~/logs/benchmarks). The installer LOG
        // DIALOG endpoint (/api/installer/logs/<kind>) deliberately stays
        // relayed: both of its branches include list_installer_logs, which
        // flags the job currently running in the backend's memory
        // (installer_logs.rs docs).
        .route(
            "/api/service/{key}/config",
            get(config_read::handle_service_config)
                // Phase E.2: the card's 'Save' writes default_params here.
                .post(service_cfg::card_config)
                .fallback(api_any),
        )
        // Phase E.2: the rest of the card's config writes. All eight edit one
        // card inside services.json and rewrite the file through app.py's
        // atomic rule (0600 — the file holds every card's api_key); the gate
        // runs before the disk is touched, and every other method still relays.
        .route(
            "/api/service/{key}/settings",
            axum::routing::post(service_cfg::settings).fallback(api_any),
        )
        .route(
            "/api/service/{key}/vram",
            axum::routing::post(service_cfg::vram).fallback(api_any),
        )
        .route(
            "/api/service/{key}/gpus",
            axum::routing::post(service_cfg::gpus).fallback(api_any),
        )
        .route(
            "/api/service/{key}/max-model-len",
            axum::routing::post(service_cfg::max_model_len).fallback(api_any),
        )
        .route(
            "/api/service/{key}/kv-cache",
            axum::routing::post(service_cfg::kv_cache).fallback(api_any),
        )
        .route(
            "/api/service/{key}/cpu-offload",
            axum::routing::post(service_cfg::cpu_offload).fallback(api_any),
        )
        .route(
            "/api/service/{key}/strata-params",
            axum::routing::post(service_cfg::strata_params).fallback(api_any),
        )
        .route(
            "/api/service/{key}/reset-params",
            axum::routing::post(service_cfg::reset_params).fallback(api_any),
        )
        .route(
            "/api/service/{key}/perf-preset",
            axum::routing::post(service_cfg::perf_preset).fallback(api_any),
        )
        // Q.13: the throughput card's shim toggle. The write is one more
        // services.json edit, but the shim PROCESS is app.py's (it reaps the
        // listener by port and honours NO_SHIM / RUST_SHIM=external), so the
        // shell saves and then rings /api/shim/ensure-from-shell — AFTER the
        // save, because the bell's whole job is to re-read what was just written.
        .route(
            "/api/service/{key}/shim",
            axum::routing::post(service_cfg::shim_toggle).fallback(api_any),
        )
        // M.2: the Chat-button harness picker. Same services.json edit as the
        // family above, but app.py tears the OLD harness down before it saves
        // and that teardown lives in the backend's process, so this route rings
        // the launcher's loopback bell first (service_cfg::chat_harness).
        .route(
            "/api/services/{key}/chat-harness",
            axum::routing::post(service_cfg::chat_harness).fallback(api_any),
        )
        // O.1: the Cloud card's writes. An endpoint is one record in
        // config/cloud.json plus a proxied HTTPS call, so the whole family is
        // shell-side with no owner flag; the GET list and the probe stay
        // relayed until the shell answers the read side too (cloud_write).
        .route(
            "/api/cloud/add",
            axum::routing::post(cloud_write::handle_add).fallback(api_any),
        )
        .route(
            "/api/cloud/remove",
            axum::routing::post(cloud_write::handle_remove).fallback(api_any),
        )
        .route(
            "/api/cloud/set",
            axum::routing::post(cloud_write::handle_set).fallback(api_any),
        )
        .route(
            "/api/cloud/chat",
            axum::routing::post(cloud_write::handle_chat).fallback(api_any),
        )
        .route(
            "/api/installer/last-logs",
            get(installer_logs::handle_last_logs),
        )
        // Phase G.1: the SearXNG card. The one installer cluster with no
        // in-memory state — docker CLI, ~/.llm-manager/searxng, one cache
        // file — so the shell answers it outright, no stand-down flag. The
        // install JOBS threads and /api/installer/status stay relayed.
        .route(
            "/api/installer/searxng/engines",
            get(searxng::handle_engines_get)
                .post(searxng::handle_engines_post)
                .fallback(api_any),
        )
        .route(
            "/api/installer/searxng/toggle",
            axum::routing::post(searxng::handle_toggle).fallback(api_any),
        )
        .route("/api/benchmarks/results", get(benchmarks::handle_results))
        // Phase D.19: the scorecard. Same archive directory and the same
        // Benchmark Center JSON store the backend reads; the only thing the
        // shell cannot know is bench_reference.json, which is why the route
        // relays when the config tree is not pinned.
        .route("/api/benchmarks/scores", get(benchmarks::handle_scores))
        // Phase F.1: the usage ledger. With MANAGER_LEDGER_OWNER=shell the
        // shell is the sole writer of totals.json / power_usage.json (app.py
        // stood down via its F.1a guards) and answers these four routes from
        // its own store + poller; with the flag off every one of them relays,
        // and the D.10 replay wrapper still covers the GET.
        .route(
            "/api/totals",
            get(totals_ledger::handle_get).fallback(api_any),
        )
        .route(
            "/api/totals/reset",
            axum::routing::post(totals_ledger::handle_reset).fallback(api_any),
        )
        .route(
            "/api/totals/archives",
            axum::routing::delete(totals_ledger::handle_archives_clear).fallback(api_any),
        )
        .route(
            "/api/totals/archives/{index}",
            axum::routing::delete(totals_ledger::handle_archive_delete).fallback(api_any),
        )
        // Phase P1: peer Managers. With MANAGER_PEERS_OWNER=shell the shell
        // owns config/peers.json + the outbound probe loop (app.py stood its
        // peers module down via the P0 gate) and answers these five routes
        // itself; with the flag off every one relays, byte-identical to
        // before. The SERVING pair (/api/peer/hello, /api/peer/services)
        // deliberately stays on the backend: inbound probes land on the API
        // port and answer from that process's live identity + service rows.
        // mDNS announce/browse is P2.
        .route("/api/peers", get(peers::handle_peers).fallback(api_any))
        .route(
            "/api/peers/pair",
            axum::routing::post(peers::handle_pair).fallback(api_any),
        )
        .route(
            "/api/peers/add",
            axum::routing::post(peers::handle_add).fallback(api_any),
        )
        .route(
            "/api/peers/{pid}/forget",
            axum::routing::post(peers::handle_forget).fallback(api_any),
        )
        .route(
            "/api/peers/{pid}/retry",
            axum::routing::post(peers::handle_retry).fallback(api_any),
        )
        // Phase D.17: the manual model picker walks one directory and stats the
        // model files in it. app.py deliberately has no path containment here, so
        // neither does the shell; the relay fallback covers what it cannot know
        // (a ~user home, or a filesystem it cannot read).
        .route("/api/models/browse", get(model_browse::handle))
        // Phase D.18: the Radiance selector. The catalog is a generated copy of
        // installer.RADIANCE_MODELS (tools/gen_radiance_catalog.py) and the
        // parity test diffs the shell's answer against the live Python dict, so
        // the copy cannot go stale unnoticed.
        .route("/api/installer/radiance/models", get(radiance::handle))
        .route("/api/installer/status", get(inst_status::handle))
        // Phase D.15: the Networking card reads this box's own files and
        // sockets (security.env, getifaddrs, ufw/firewalld, ~/.hermes configs),
        // so the shell answers it from the same inputs Python reads.
        // auth/status is gate-EXEMPT in app.py: booleans only, answered
        // behind the header walls without the token probe. phone-access POST
        // and the Windows firewall branches stay relayed.
        .route("/api/auth/status", get(net_status::handle_auth_status))
        // Phase E.4: the three writes on that same wall. The shell has read
        // auth.json and security.env for its gate since D.13; these are the
        // writes that make the Networking card work with the backend stopped.
        // Local callers only (wall::serve_local_write), like app.py.
        .route(
            "/api/auth/set-token",
            axum::routing::post(auth_write::handle_set_token).fallback(api_any),
        )
        .route(
            "/api/auth/clear-token",
            axum::routing::post(auth_write::handle_clear_token).fallback(api_any),
        )
        .route(
            "/api/auth/wall-local",
            axum::routing::post(auth_write::handle_wall_local).fallback(api_any),
        )
        .route(
            "/api/phone-access",
            get(net_status::handle_phone_access)
                .post(auth_write::handle_phone_access_set)
                .fallback(api_any),
        )
        // Phase J.2: the Networking toggle and the token rotation. All their
        // state is the same config/security.env the E.4 writes above own, and
        // the shell's gate already reads that file per request — which is what
        // made app.py's "the token is live immediately" true. On Windows both
        // POSTs relay (systemd restart, `netsh` firewall note); the handlers
        // there are thin relay stubs so the route table stays one table.
        .route(
            "/api/phone-access/rotate",
            post(auth_write::handle_phone_access_rotate).fallback(api_any),
        )
        .route(
            "/api/network-info",
            get(net_status::handle_network_info).fallback(api_any),
        )
        // Phase J.1: the Tailscale rail. Every field is a CLI probe
        // (`tailscale status --json`, `tailscale serve status`, `systemctl
        // is-active`) plus /etc/os-release, and the only in-process state is
        // each process's own 60 s memo of that probe — so the shell answers
        // both routes outright, no stand-down flag. The POST is what the
        // panel's toggle calls; before this it relayed to Flask, which also
        // means the model-access panel's serve_url can now lag a shell-side
        // serve change by up to that memo's TTL until model-access moves too.
        .route(
            "/api/tailscale/status",
            get(tailscale::handle_status).fallback(api_any),
        )
        .route(
            "/api/tailscale/serve",
            post(tailscale::handle_serve_post).fallback(api_any),
        )
        // Phase D.16: the Hermes card. Its three GETs read this box's
        // ~/.hermes trees, the .desktop launcher, the process table and two
        // local CLIs (`hermes skin list`, `lms ls --json`) — the same inputs
        // installer.py / app.py read, so the shell answers them directly.
        // Phase E.7 promoted the VCC control's POST: /api/hermes/profiles/vcc
        // drives the `hermes config set` CLI and a plugin-tree copy — no
        // in-process backend state — so the shell runs the same subprocesses.
        .route(
            "/api/hermes/profiles",
            get(hermes_card::handle_profiles).fallback(api_any),
        )
        .route(
            "/api/hermes/profiles/vcc",
            post(hermes_write::handle_profiles_vcc).fallback(api_any),
        )
        // Q.2: the same engine switch for ONE profile (the card's dropdown),
        // where the route above sweeps every profile. One `hermes config set`
        // subprocess, no in-process state, so the shell answers it.
        .route(
            "/api/installer/vcc/engine",
            post(hermes_write::handle_vcc_engine).fallback(api_any),
        )
        // Phase E.7: the compaction card's save. The shell ports the two
        // setters the card sends (hermes, vcc); a payload naming any other
        // target relays WHOLE so one writer owns the request.
        .route(
            "/api/frontends/compaction",
            post(hermes_write::handle_compaction).fallback(api_any),
        )
        .route(
            "/api/theme/hermes",
            get(hermes_card::handle_theme)
                .post(hermes_cli_write::handle_theme_set)
                .fallback(api_any),
        )
        // Phase E.8: the rest of the Hermes controls whose work is a `hermes`
        // CLI subprocess — profile delete, context-length slider, port switch.
        // No in-process backend state, so the shell runs the same commands.
        .route(
            "/api/hermes/profiles/remove",
            post(hermes_cli_write::handle_profiles_remove).fallback(api_any),
        )
        .route(
            "/api/hermes/context",
            post(hermes_cli_write::handle_context).fallback(api_any),
        )
        .route(
            "/api/hermes/switch",
            post(hermes_cli_write::handle_switch).fallback(api_any),
        )
        .route(
            "/api/hermes/desktop",
            get(hermes_card::handle_desktop).fallback(api_any),
        )
        // Phase Q.10: the card's Launch button. No backend state involved —
        // probe, spawn detached, and let the launch log explain a fast death.
        .route(
            "/api/hermes/desktop/launch",
            post(hermes_write::handle_desktop_launch).fallback(api_any),
        )
        // Phase D.6 built this as the dead-backend answer; Phase E.6 promoted
        // it: the shell reads amdgpu sysfs itself on EVERY poll, because the
        // dashboard asks every 2 s and the backend spent ~5 ms of CPU per poll
        // producing the same numbers. It still relays where sysfs has no answers
        // (no amdgpu files, or a non-Linux box), and the gate runs either way.
        .route("/api/gpu", get(gpu_state::handle_sysfs_or_relay))
        // Phase D.8: the dashboard poll. Relay while the backend is up; answer
        // it ourselves from services.json + our own probes only when nothing is
        // listening on the backend port at all.
        .route("/api/services", get(services::handle_relay_or_local))
        // Phase D.9 built this as the dead-backend answer; Phase E.6 promoted
        // it for the same reason as /api/gpu — the stat bar polls it, and
        // /proc + /sys already hold the numbers.
        .route("/api/system", get(system_state::handle_local_or_relay))
        // Phase D.10: routes whose payload only Python can produce. Relayed
        // byte-for-byte while the backend answers; when nothing is listening on
        // its port, the shell replays the last answer that backend really gave
        // (headers + body marked stale) instead of blanking the card.
        .route("/api/models", get(stale::handle_relay_or_stale))
        // F.1: GET /api/totals moved to totals_ledger::handle_get, which is
        // stale::handle_relay_or_stale while the ledger flag is off and the
        // shell's own ledger when the flag says so.
        .route("/api/loaders", get(stale::handle_relay_or_stale));
    // Phase P.3: the install/update job engine (installer_jobs.rs) — the 22 card
    // start routes, /api/installer/update, /api/installer/cancel, the media-backend
    // install job, and the raw job list the status route embeds. Gated on
    // MANAGER_JOBS_OWNER=shell: with the flag off every one of them relays whole,
    // so Python's JOBS stays the single ledger; with it on the shell runs the jobs
    // AND answers the list, because a job started here is invisible to a Python
    // GET /api/installer/jobs and half a ledger is worse than a relayed one.
    // Windows never registers them (the PowerShell job table is not ported).
    #[cfg(unix)]
    let app = app
    .route("/api/installer/jobs", get(installer_jobs::handle_jobs))
    .route("/api/installer/cancel", axum::routing::post(installer_jobs::handle_cancel).fallback(api_any))
    .route("/api/installer/update", axum::routing::post(installer_jobs::handle_update).fallback(api_any))
    // Q.8: the uninstall job family — the same engine, the same
    // MANAGER_JOBS_OWNER=shell switch, its own command table
    // (build_uninstall_cmd: one uninstall_media.sh for the media slugs, and
    // uninstall_intel.sh where install runs install_intel_venv.sh).
    .route("/api/installer/uninstall", axum::routing::post(installer_jobs::handle_uninstall).fallback(api_any))
    .route("/api/installer/media/install", axum::routing::post(installer_jobs::handle_media_install).fallback(api_any))
    .route("/api/installer/vllm-model", axum::routing::post(installer_jobs::handle_vllm_model).fallback(api_any))
    .route("/api/installer/lmstudio-model", axum::routing::post(installer_jobs::handle_lmstudio_model).fallback(api_any))
    .route("/api/installer/llamacpp-model", axum::routing::post(installer_jobs::handle_llamacpp_model).fallback(api_any))
    .route("/api/installer/ollama-model", axum::routing::post(installer_jobs::handle_ollama_model).fallback(api_any))
    .route("/api/installer/paiton-download", axum::routing::post(installer_jobs::handle_paiton_download).fallback(api_any))
    .route("/api/installer/radiance/download", axum::routing::post(installer_jobs::handle_radiance_download).fallback(api_any))
    .route("/api/installer/strata/download", axum::routing::post(installer_jobs::handle_strata_download).fallback(api_any))
    .route("/api/installer/comfyui/download", axum::routing::post(installer_jobs::handle_comfy_download).fallback(api_any))
    .route("/api/installer/media/download", axum::routing::post(installer_jobs::handle_media_download).fallback(api_any))
    // Q.6: the three install cards that start their own job family (not
    // _build_install_cmd): Paiton's install, Radiance's image pull, Strata's
    // family-tag pull. Same MANAGER_JOBS_OWNER=shell switch as every other job.
    .route("/api/installer/paiton", axum::routing::post(installer_jobs::handle_paiton_install).fallback(api_any))
    .route("/api/installer/radiance", axum::routing::post(installer_jobs::handle_radiance_install).fallback(api_any))
    .route("/api/installer/strata", axum::routing::post(installer_jobs::handle_strata_install).fallback(api_any))
    .route("/api/installer/vllm", axum::routing::post(installer_jobs::handle_vllm).fallback(api_any))
    .route("/api/installer/hermes", axum::routing::post(installer_jobs::handle_hermes).fallback(api_any))
    .route("/api/installer/hermes-desktop", axum::routing::post(installer_jobs::handle_hermes_desktop).fallback(api_any))
    .route("/api/installer/comfyui", axum::routing::post(installer_jobs::handle_comfyui).fallback(api_any))
    .route("/api/installer/unsloth", axum::routing::post(installer_jobs::handle_unsloth).fallback(api_any))
    .route("/api/installer/llamafactory", axum::routing::post(installer_jobs::handle_llamafactory).fallback(api_any))
    .route("/api/installer/lmstudio", axum::routing::post(installer_jobs::handle_lmstudio).fallback(api_any))
    .route("/api/installer/guidellm", axum::routing::post(installer_jobs::handle_guidellm).fallback(api_any))
    .route("/api/installer/intel", axum::routing::post(installer_jobs::handle_intel).fallback(api_any))
    .route("/api/installer/openviking", axum::routing::post(installer_jobs::handle_openviking).fallback(api_any))
    .route("/api/installer/searxng", axum::routing::post(installer_jobs::handle_searxng).fallback(api_any))
    .route("/api/installer/docker", axum::routing::post(installer_jobs::handle_docker).fallback(api_any))
    .route("/api/installer/qwen", axum::routing::post(installer_jobs::handle_qwen).fallback(api_any))
    .route("/api/installer/codex", axum::routing::post(installer_jobs::handle_codex).fallback(api_any))
    .route("/api/installer/aider", axum::routing::post(installer_jobs::handle_aider).fallback(api_any))
    .route("/api/installer/opencode", axum::routing::post(installer_jobs::handle_opencode).fallback(api_any))
    .route("/api/installer/openclaw", axum::routing::post(installer_jobs::handle_openclaw).fallback(api_any))
    .route("/api/installer/openhands", axum::routing::post(installer_jobs::handle_openhands).fallback(api_any))
    .route("/api/installer/vcc", axum::routing::post(installer_jobs::handle_vcc).fallback(api_any))
    .route("/api/installer/llamacpp", axum::routing::post(installer_jobs::handle_llamacpp).fallback(api_any))
    .route("/api/installer/ollama", axum::routing::post(installer_jobs::handle_ollama).fallback(api_any));
    // Phase G.4: the OpenViking cluster. Handlers relay untouched unless
    // MANAGER_OPENVIKING_OWNER=shell, so registering these is behavior-neutral
    // while the flag is off; on Windows the routes do not exist at all and
    // the catch-all below answers, exactly like before this phase.
    #[cfg(unix)]
    let app = app
        .route(
            "/api/installer/openviking/toggle",
            axum::routing::post(openviking::handle_toggle).fallback(api_any),
        )
        .route(
            "/api/installer/openviking/mode",
            axum::routing::get(openviking::handle_mode_get)
                .post(openviking::handle_mode_post)
                .fallback(api_any),
        )
        .route(
            "/api/installer/openviking/autostart",
            axum::routing::post(openviking::handle_autostart).fallback(api_any),
        );
    // F.2: the crash supervisor. Only registered while MANAGER_WATCHDOG_OWNER
    // =shell (app.py's _watchdog_loop thread stays off under the same flag);
    // otherwise the catch-all relays it like every other route.
    #[cfg(unix)]
    let app = if watchdog::owner_is_shell() {
        app.route(
            "/api/watchdog",
            axum::routing::get(watchdog::handle_state).fallback(api_any),
        )
    } else {
        app
    };
    // Phase I.1a: the Model Map scan walk. Relay untouched unless
    // MANAGER_MODELMAP_OWNER=shell; Windows never registers it (drive
    // discovery reads /proc/mounts).
    #[cfg(unix)]
    let app = if model_scan::owner_flag() {
        app.route(
            "/api/models/scan",
            axum::routing::get(model_scan::handle_status)
                .post(model_scan::handle_start)
                .fallback(api_any),
        )
        // Phase I.1c: map/delete rides the same ownership — pruning the
        // cached rogue state only makes sense where the scan state lives.
        .route(
            "/api/models/map/delete",
            axum::routing::post(model_write::handle_map_delete).fallback(api_any),
        )
        // Phase I.1c part 2: GET /api/models/map composes locally (scans x
        // loader probes + _mm_match); any other method keeps relaying.
        .route(
            "/api/models/map",
            axum::routing::get(model_map::handle_map_get).fallback(api_any),
        )
        // Phase I.1c part 3: GET /api/models/map/system answers the map
        // page's footprint scan locally (docker/venvs/chats/OpenViking with
        // the 60 s cache), POST /api/models/map/reveal opens a folder via the
        // gallery's finder cascade; other methods keep relaying.
        .route(
            "/api/models/map/system",
            axum::routing::get(map_system::handle_system_get).fallback(api_any),
        )
        .route(
            "/api/models/map/reveal",
            axum::routing::post(map_system::handle_map_reveal).fallback(api_any),
        )
    } else {
        app
    };
    // Phase G.5: the ComfyUI launcher. Same rules as G.4: relay untouched
    // unless MANAGER_COMFYUI_OWNER=shell; Windows never registers them.
    #[cfg(unix)]
    let app = app
        .route(
            "/api/comfyui/start",
            axum::routing::post(comfyui::handle_start).fallback(api_any),
        )
        .route(
            "/api/comfyui/stop",
            axum::routing::post(comfyui::handle_stop).fallback(api_any),
        );
    // Phase M.1: the Docker media engines (Radiance + Paiton start, media
    // stop). Relay untouched unless MANAGER_MEDIA_OWNER=shell; Windows never
    // registers them (the engines cannot run there — that is what the guard
    // text says on the Python side).
    #[cfg(unix)]
    let app = app
        .route(
            "/api/media/radiance/start",
            axum::routing::post(media_docker::handle_radiance_start).fallback(api_any),
        )
        .route(
            "/api/media/paiton/start",
            axum::routing::post(media_docker::handle_paiton_start).fallback(api_any),
        )
        .route(
            "/api/media/stop",
            axum::routing::post(media_docker::handle_media_stop).fallback(api_any),
        )
        // Q.1: the Paiton card's Stop / Restart buttons. Same owner flag as the
        // media halves above (they touch the same containers), so registering
        // them changes nothing until MANAGER_MEDIA_OWNER=shell is set.
        .route(
            "/api/installer/paiton/stop",
            axum::routing::post(media_docker::handle_paiton_stop).fallback(api_any),
        )
        .route(
            "/api/installer/paiton/restart",
            axum::routing::post(media_docker::handle_paiton_restart).fallback(api_any),
        )
        .route(
            "/api/installer/paiton/update",
            axum::routing::post(media_docker::handle_paiton_update).fallback(api_any),
        )
        // Q.9: the Paiton and Radiance cards' Uninstall buttons. Same flag as
        // the routes above — these tear down the same containers/images/volumes
        // those routes started, plus the Paiton repo clone and its ~/.cache
        // weight caches. Synchronous (no installer JOBS entry), so they do NOT
        // sit behind MANAGER_JOBS_OWNER like /api/installer/uninstall does.
        .route(
            "/api/installer/paiton/uninstall",
            axum::routing::post(media_docker::handle_paiton_uninstall).fallback(api_any),
        )
        .route(
            "/api/installer/radiance/uninstall",
            axum::routing::post(media_docker::handle_radiance_uninstall).fallback(api_any),
        )
        // Q.11: the media-card Stop for the 13 web-UI backends. Same owner flag
        // (MANAGER_MEDIA_OWNER=shell). The litellm slug relays EVEN with the
        // flag on — the Stop sets the poller rail's suppression flag, and that
        // rail still runs inside Flask (media_run.rs, MEDIA_STOP_RELAY_SLUG).
        .route(
            "/api/media/backend/stop",
            axum::routing::post(media_run::handle_media_backend_stop).fallback(api_any),
        )
        // Q.12: the other half of that card. Same owner flag. The litellm slug
        // relays EVEN with the flag on: its Start regenerates the router file and
        // re-arms the poller rail, both of which live inside Flask
        // (media_run.rs, MEDIA_START_RELAY_SLUG).
        .route(
            "/api/media/backend/start",
            axum::routing::post(media_run::handle_media_backend_start).fallback(api_any),
        );
    // Phase N.1: the two model-access revokes. Relay untouched unless
    // MANAGER_MODEL_ACCESS_OWNER=shell. Registered on every platform, unlike
    // the media trio: both routes are loopback HTTP against the gateway plus
    // one json file, with nothing unix-only in them, so a Windows shell can
    // answer them too. The gateway's own lifecycle (`/api/model-access/db`)
    // and the two mints are NOT here yet — model_access.rs records why.
    let app = if model_access::owner_flag() {
        app.route(
            "/api/model-access/key/delete",
            axum::routing::post(model_access::handle_key_delete).fallback(api_any),
        )
        .route(
            "/api/model-access/friend/revoke",
            axum::routing::post(model_access::handle_friend_revoke).fallback(api_any),
        )
    } else {
        app
    };
    // Phase N.2a: the key mint, same owner flag and the same platform reach
    // (loopback HTTP, one json file under HOME, the tailscale state helper).
    // Only the FRIEND mint is still waiting — it expands its `models` through
    // `_model_name_siblings`, which is not local yet.
    let app = if model_access::owner_flag() {
        app.route(
            "/api/model-access/key",
            axum::routing::post(model_access::handle_key_mint).fallback(api_any),
        )
    } else {
        app
    };
    // Phase N.2b: the friend mint and the two ways its script is handed out —
    // the panel's GET (which also mints a download token for old rows) and the
    // typed one-liner under /api/fs. All three need `_litellm_router_config`
    // (live cards + engine /v1/models probes), which is why they waited for it;
    // `model_access::router_knowable()` still relays when the config tree is
    // unknown to this shell.
    let app = if model_access::owner_flag() {
        app.route(
            "/api/model-access/friend",
            axum::routing::post(model_access::handle_friend_mint).fallback(api_any),
        )
        .route(
            "/api/model-access/friend/script",
            get(model_access::handle_friend_script).fallback(api_any),
        )
    } else {
        app
    };
    // Phase Q.7: the gateway's last two model-access routes — the readable name
    // a card is published under, and the gateway restart. Same owner flag as the
    // keys, friends and mints: whoever speaks for the route table also names the
    // cards that build it. The table SYNC stays app.py's (this rings its
    // debounced bell and keeps the verdict, which is what `bounce` answers); see
    // `gateway_routes.rs` for the two crash shapes a hand-edited services.json
    // reaches, and for why a non-JSON request body relays instead of answering.
    let app = if gateway_routes::activated() {
        app.route(
            "/api/gateway/name",
            axum::routing::post(gateway_routes::handle_gateway_name).fallback(api_any),
        )
        .route(
            "/api/installer/gateway/restart",
            axum::routing::post(gateway_routes::handle_gateway_restart).fallback(api_any),
        )
    } else {
        app
    };
    // `/api/fs/<slug>/<token>.<ext>` is the bearer-URL route: app.py:334 returns
    // from the gate BEFORE the Manager token check, because the friend fetching
    // it has no token by design — the unguessable path token is the credential.
    // So the handler runs only the front door (cross-site + rebinding) itself.
    let app = if model_access::owner_flag() {
        app.route(
            "/api/fs/{slug}/{spec}",
            get(model_access::handle_fs_fetch).fallback(api_any),
        )
    } else {
        app
    };
    // Phase G (launcher stop): the card Stop engine. Start joined as G.7:
    // the shell answers the mechanical arms; cards with a `model` field and
    // loaders whose machinery still lives in Python (llama_cpp, radiance,
    // unsloth) relay untouched. Windows never registers either.
    #[cfg(unix)]
    let app = app.route(
        "/api/service/{key}/stop",
        axum::routing::post(launcher::handle_stop).fallback(api_any),
    );
    #[cfg(unix)]
    let app = app.route(
        "/api/service/{key}/start",
        axum::routing::post(launcher::handle_start).fallback(api_any),
    );
    // I.5b: POST /api/service/<key>/context (app.py l.1796). The merge itself
    // is platform-neutral, but the route ends by re-syncing the bound Hermes
    // profile, and that chain (`hermes_profile`) is unix-only, so Windows
    // keeps relaying this one like every other route that touches a profile.
    #[cfg(unix)]
    let app = app.route(
        "/api/service/{key}/context",
        axum::routing::post(service_cfg::context).fallback(api_any),
    );
    // I.5a: the "Unload all" button (app.py l.4733 `stop_all` ->
    // `_stop_all_local` + `_purge_strays`). Same launcher flag as the per-card
    // Stop: the shell already owns that, so the fleet stop and the strays
    // purge come with it — one supervisor, either scope. Windows never
    // registers it, so the Python backend keeps answering there.
    #[cfg(unix)]
    let app = app.route(
        "/api/stop_all",
        axum::routing::post(launcher::handle_stop_all).fallback(api_any),
    );
    // I.5a: POST /api/manager/restart (app.py l.6339). The detached
    // `systemctl --user restart` primitive arrived with the updater's write
    // side (I.3); this route is the same command without the log file or the
    // confirm loop, and the answer goes out before the restart can reach the
    // process that sent it.
    #[cfg(unix)]
    let app = app.route(
        "/api/manager/restart",
        axum::routing::post(updater_write::handle_restart_manager).fallback(api_any),
    );
    // F.2b: the media gallery. Only registered while MANAGER_GALLERY_OWNER
    // =shell — the scan cache, thumb/preview ffmpeg calls, the Range'd
    // file serving, the XDG trash move and the reveal finder all move
    // shell-side under that flag; unset flag = relay untouched, Windows =
    // never registered.
    #[cfg(unix)]
    let app = if gallery::activated() {
        app.nest("/api/media/gallery", gallery::routes().fallback(api_any))
    } else {
        app
    };
    let app = app
        .route("/api/{*rest}", any(api_any))
        .with_state(proxy)
        .fallback(move |req: Request| {
            let svc = static_then_api.clone();
            async move {
                svc.oneshot(req)
                    .await
                    .unwrap_or_else(|never| match never {})
            }
        })
        .layer(axum::middleware::from_fn(slash_redirect))
        .layer(axum::middleware::from_fn(cache_control))
        .layer(tower_http::trace::TraceLayer::new_for_http());

    // F.1b: when the shell owns the ledger (MANAGER_LEDGER_OWNER=shell), it
    // also owns the 5-s accumulator — the backend's poller is switched off
    // by the same flag. No-op otherwise.
    poller::spawn_if_owner();
    // P1: same ownership model for the peers store + probe loop. No-op
    // unless MANAGER_PEERS_OWNER=shell (and MANAGER_REPO_DIR is set).
    peers::spawn_if_owner();
    // G.4: same ownership model for the OpenViking supervision loop (the
    // watchdog cadence app.py skips under the same flag). No-op otherwise.
    #[cfg(unix)]
    openviking::spawn_if_owner();
    // F.2: same ownership model for the crash supervisor (card restarts,
    // log rotation, low-disk alert). Alerts HISTORY and the gateway rail
    // stay backend-side; alerts are raised through loopback.
    #[cfg(unix)]
    watchdog::spawn_if_owner();

    let listener = manager_net::bind_owned(&cfg.host, cfg.port).unwrap_or_else(|e| {
        panic!(
            "bind shell port {}:{}: {e} — another instance still owns it?",
            cfg.host, cfg.port
        )
    });
    tracing::info!("listening on http://{}:{}", cfg.host, cfg.port);
    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await
    .expect("server");
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
    // F.1b: the ledger is RAM-first — put the last (<= flush budget) of
    // accumulation on disk before exiting, like Python's atexit flush.
    totals_ledger::flush_now();
    // G.4: the atexit analog for the OpenViking children — stands down
    // unless the flag says this process owns them (app.py's child-stop
    // skips under the same flag).
    #[cfg(unix)]
    openviking::on_sigterm();
}

/// Phase G.3a: the installer's detection sweep answered by the shell.
///
/// Lives under /.shell/ so it never shadows the backend's
/// /api/installer/status — that route still owns the 'jobs' ledger (in
/// backend memory until G.3b moves the job engine) and its cache. This
/// endpoint answers the SAME 31 probes + merged profile lists, so the
/// parity test can compare the two sweeps on one host.
async fn shell_probes_installer_status(
    Query(q): Query<std::collections::BTreeMap<String, String>>,
) -> impl IntoResponse {
    // Same defaults as get_installer_status (the probes expanduser these).
    // guidellm/intel venvs are FIXED: the route removed those request params
    // (CodeQL 116/117 — a caller path once reached a subprocess PROGRAM slot).
    let venv = q.get("venv").cloned().unwrap_or_default();
    let comfy_dir = q.get("comfy_dir").cloned().unwrap_or_default();
    let tools_venv = q.get("tools_venv").cloned().unwrap_or_default();
    let vcc_profile = q.get("vcc_profile").cloned().unwrap_or_default();
    let ov_profile = q.get("ov_profile").cloned().unwrap_or_default();
    // The sweep spawns subprocesses: keep it off the async workers.
    let data = tokio::task::spawn_blocking(move || {
        inst_probe::installer_status_snapshot(
            &venv,
            &comfy_dir,
            &tools_venv,
            &vcc_profile,
            &ov_profile,
            "~/guidellm-venv",
            "~/.eval-venv",
        )
    })
    .await
    .unwrap_or_else(|_| serde_json::json!({"error": "probe sweep failed"}));
    Json(data)
}
