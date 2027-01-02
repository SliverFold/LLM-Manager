# Rust port — strangler plan

This repo is a **separate clone** of `~/LLM-Manager` (remote: `manager-main`, a
local path — nothing here is pushed to GitHub until we deliberately promote it).
The Python stack stays exactly where it is; we test the Rust pieces beside it.

## Where the RAM actually goes (measured 2026-12-25, GUI closed)

| Piece | Runtime | RSS |
|---|---|---|
| Backend `:9000` (app.py + loaders) | Flask/Python | 114 MB |
| Frontend `:3000` (next-server, prod) | Node | 72 MB |
| shim.py metrics | Python | 11 MB |
| **manager-server shell (this crate, debug)** | Rust | **10–11 MB** |
| **manager-server shell (release, measured)** | Rust | **5 MB** (5.2 MB binary) |

Engines (llmster/vLLM, multi-GB) are out of scope — no Manager rewrite touches them.

## Phases

- **A — kill next-server.** `crates/manager-server` owns the public port:
  serves the baked frontend statically, answers `/api/autostart` itself,
  proxies everything else to the Python backend.
  **A.1 done (tested live, shell :3010 → backend :9000):**
  - Real UI: `frontend/build-static.sh` bakes `frontend/out/` (Next
    `output: 'export'`, gated by `STATIC_EXPORT=1`; the TS `/api/autostart`
    route is moved aside during the build because the shell answers it, and
    `next.config.ts` drops rewrites/headers in that mode — the shell does both).
  - `/api/autostart` ported to Rust (`autostart.rs`): GET/POST, window half
    (XDG autostart .desktop files, APPIMAGE env — only the shell process has
    it, same as the old Next server) and service half (relayed to Flask).
    Gate = the same `/api/authorize` probe the TS route used, failing closed.
  - Header stamps ported (`proxy.rs` + ConnectInfo): `X-Manager-Remote` /
    `X-Manager-Proxy` are written from the shell's own socket, ALWAYS
    overwriting client values. XFF first-entry trusted only for loopback
    peers (Tailscale Serve case) — matrix-tested against a header echo
    backend: forged values dropped, `100.64.x` XFF carried, Host replaced
    with the backend authority.
  - Cache-Control parity with `next.config headers()` via a from_fn layer
    (no-cache pages/API, immutable `/_next/static/`). Verified by curl.
  - Shell introspection moved to `/.shell/info` (never shadows an /api path;
    e.g. `/api/health` genuinely 404s on Flask — the shell now faithfully
    proxies that instead of answering it).
  - **Live cut verified** (real browser on the shell's :3000, backend :9000):
    an 18-endpoint GET sweep through the Rust shell against the Next shell run
    on a throwaway :3110 of the same build — identical status/keys/bytes (md5
    only differs on endpoints carrying live timestamps); log tail relay
    byte-exact (9,265 lines); relay fidelity against a header/body echo
    backend — method, path+query verbatim (incl. `%20`), body sha-equal for
    POST/PUT/PATCH/DELETE, Content-Type and custom headers preserved, Host =
    the backend authority (replacement, see below), both stamps attached,
    backend 404 passed through.
  - **Three shell bugs only the live cut exposed** (all fixed here):
    * POST/PUT/PATCH/DELETE under `/api/*` got the shell's own 405 — tower-http
      `ServeDir` rejects non-GET/HEAD *before* its `fallback` runs, so every
      write the dashboard makes (start/stop, settings, card edits) died at the
      shell. Fix: explicit `/api/{*rest}` route with `any()` → proxy; static
      stays the fallback for non-API paths.
    * `/api/peers/` (the UI calls it WITH the trailing slash) 404'd: Flask
      registers `/api/peers`, and the Next router 308'd the slash away before
      its rewrite ran. Fix: `slash_redirect` layer — `/api/*` with a trailing
      slash → 308 to the no-slash path, query preserved. Safe because no Flask
      route is registered with a trailing slash (checked against app.py).
    * Forwarded `Host` was the browser's, which the real Flask wall (0.5.626)
      reads as a rebinding signal: with Tailscale Serve the socket peer is
      loopback (Serve terminates on the box) so locality is True, and
      `<box>.ts.net:9443` is neither a loopback name nor `:3000` → every Serve
      request 403'd with "Host is not a local address", token or not. The
      comment in `proxy.rs` claimed Next parity; Next actually REPLACES Host
      with `API_URL`'s authority, so the client Host never reached Flask.
      Fix: `backend_authority()` + explicit `header::HOST` (tested). Measured
      with a realistic browser shape (`Origin: https://<box>.ts.net`,
      `Sec-Fetch-Site: same-origin`, `X-Forwarded-For`): old binary 403 on all
      four Serve variants; fixed binary 200 for a loopback peer, 403-without-
      token / 200-with-token for a tailnet peer, LAN socket unchanged.
- **B — Tauri window shell** to replace pywebview+QtWebEngine (the GUI is the
  single biggest RAM item when open: Qt ships its own Chromium). DONE as
  `crates/manager-window` (crate builds + runs on Wayland): external-URL
  window + init-script bridge shimming `pywebview`/`window.webkit.messageHandlers`
  to Tauri commands (app_kind/copy_text/open_external/set_theme/open_webui),
  backend host pinned to the window URL host. Remote-origin IPC needs the
  commands declared in `build.rs` AppManifest + kebab `allow-*` entries in
  `capabilities/default.json`. `--serve [--port N]` spawns the sibling
  `manager shell` (SHELL_PORT env; PR_SET_PDEATHSIG so no orphan ever holds
  the port) and a watcher closes the window if the backend dies.
  Packaging: build_appimage bundles it when present; AppRun `gui` honors
  `MANAGER_WINDOW=1` (falls back to python GUI). Verify: `bridge_e2e.py` —
  PASS on the live Wayland session 2026-12-25 (shim injected, app_kind
  rust-window, copy_text/set_theme True, open_webui ok + non-local rejected;
  the page's own clipboard read is refused by WebKit, the Rust command still
  returns True — expected).
  Windows build needs MSVC + WebView2 — CI follow-up, not cross-buildable
  from here.
- **C — shim + metrics polling + static serving** as one small Rust binary.
- **D — (optional) read-only endpoints** moved behind the shell, Flask keeps
  write paths. This needs locking discipline on `services.json` first.

## Known gaps before the shell can replace next-server for real

- **Responses stream through** (chunked/SSE/log-tail safe, all headers
  copied except hop-by-hop — the old whitelist silently dropped Location,
  which would have broken the pairing redirect). REQUESTS stay buffered
  under a 64 MB cap; the app's JSON calls never approach it.
- **WebSocket upgrade relay: done.** When a request asks to switch protocols
  (Upgrade: websocket), the handshake is proxied to the backend, the 101
  (with its Sec-WebSocket-Accept) is relayed back with the locality stamps,
  then the sockets are spliced byte-for-byte. hyper's `Upgraded` speaks
  hyper's own rt traits, so a small `HyperAsTokio` shim in `proxy.rs`
  re-exposes it under tokio's traits and `tokio::io::copy_bidirectional`
  pumps both directions. E2E-proven: raw WS client → Rust shell → WS echo
  server on throwaway ports: handshake, echo round-trip, and the
  X-Manager-Remote stamp arriving at the upstream all verified.
- `cargo test` covers the security-critical core: stamp matrix (forged XFF,
  IPv6), hop-by-hop filter, autostart disabled-flag parsing, desktop-entry
  generation, window toggle round-trip (temp HOME).
- `reqwest` Host: the forwarded Host is the BACKEND AUTHORITY
  (`backend_authority(backend)` → e.g. `127.0.0.1:9000`), set explicitly with
  `header::HOST` on both the request path and the WS handshake — never the
  browser's. Locality lives in the socket peer + `X-Manager-Remote/-Proxy`;
  Host is only a rebinding check for traffic that reaches Flask directly.
- middleware.ts / Next proxy convention is dead in the static build by
  design; the shell is the only stamper. (Next 16 prints a "middleware is
  deprecated, use proxy" warning during the export build — harmless, inert.)
- Gate behavior parity check done from a LOCAL caller (allowed, like Next's)
  AND a simulated REMOTE caller (XFF 100.64.x from loopback): no token →
  403 through the shell's /api/authorize probe; valid X-Manager-Token →
  200. The token-catcher is client-side JS on / and the header relays —
  the phone pairing flow works through the shell unchanged.

## Running the shell

```sh
./frontend/build-static.sh          # bakes frontend/out (3.2 MB)
cargo build
SHELL_PORT=3010 BACKEND_ORIGIN=http://127.0.0.1:9000 \
STATIC_DIR=frontend/out ./target/debug/manager-server
```

## Cutover rehearsal

`./rehearse-shell.sh` (run manually): builds static UI + release shell,
stops `vllm-manager-frontend`, runs the shell on :3000, prints the URL and
its RSS, and restores the Next unit on Ctrl-C/Enter — Ctrl-C safe via trap.

## LIVE trial on :3000 (2026-12-25, running now)

`./rust-live.sh on|off|status` — one command each way, no files copied into
the live install. `on` renders `packaging/llm-manager-rust.service` (template,
`@REPO@`/`@LIVE@` substituted) into `~/.config/systemd/user/`, disables + stops
`vllm-manager-frontend`, enables + starts `llm-manager-rust`. `off` reverses
both enablement and state, and `reset-failed`s the Next unit — next-server
standalone ignores SIGTERM, so its stop times out at 90 s and leaves it failed.
Whichever frontend was last chosen is the one enabled at boot.

`./rust-live.sh verify` is read-only and safe at any moment: it re-runs the
caller matrix against the live port — unit active/enabled, the public Serve URL
resolved from the entry whose line reads `proxy http://127.0.0.1:3000` (not the
first https line: a box can hold 19443/8443/9443), LAN socket unpaired (403) and
with the token (200), Serve-shaped loopback (200) vs tailnet peer via XFF (403 /
200 with token) — and exits with the number of failures. Run it after a reboot or
a token rotation, or before trusting the phone path while away from home.

Verified on the real port, not a shadow: UI 200, static chunk 200 (14 KB),
`/api/services` body md5-identical to the backend's, POST forwarded (405 both),
dashboard fully rendered through the shell (service cards, GPU monitor, logs,
version). Shell RSS 7.8 MB vs next-server's 183 MB peak. Security parity via
the Tailscale IP (non-loopback peer): :3000 and :9000 both 403 without token,
200 with `X-Manager-Token`, loopback 200 — phone access unchanged.
Update path: `git pull && cargo build --release` + `systemctl --user restart
llm-manager-rust`.

## Phase C design — shim.py port (design record; built as the next section)

A separate `manager-shim` crate. Invariants that MUST survive the port
(all are deliberate fixes from live incidents, documented in shim.py):

- Metrics come from REAL proxied traffic only; never fabricate numbers.
  Usage is read from the backend's own usage object; a backend that never
  NAMES a cache bucket reports cache_reported=False and is EXCLUDED from
  cache averages (never a diluted 0%).
- Prefill rate = FRESH prompt tokens (prompt − cached) / TTFT; cached
  tokens excluded when named (the 52K-vs-2K prefix-cache bug).
- Request nudges only: inject stream_options.include_usage for streaming
  chat; a NON-streaming chat client is served streamed-to-engine then
  REASSEMBLED into one JSON completion (shape: content, tool_calls,
  finish_reason, usage). /v1/completions stays byte-passthrough.
- Response headers: copy all except hop-by-hop; drop any header value
  containing CR/LF (response-splitting guard).
- Port bind: retry 4x/500 ms; a listener that never bound must be DROPPED
  from /stats entirely — the manager's _ensure_shim compares
  set(alive)==want, so a failed listener reporting healthy prevents the
  restart that would fix it (Dec 7 incident).
- /stats payload keys must match _vllm_metrics_payload so the card
  consumes them unchanged; admin port default 9010; config = JSON list
  {key, public_port, upstream_host, upstream_port}.
- Rolling window: SAMPLE_CAP=500 samples, LIVE_WINDOW_S=60.

Test approach: fake SSE upstream in the test (multi-chunk, final usage
chunk), assert tok/s + TTFT + cache semantics AND byte-transparency for
the passthrough path. Port ONLY after the shell cutover is decided —
the shim is where live chat traffic flows.

## Phase C as built (2026-12-25) — `crates/manager-shim`

The shim port is DONE at crate level: `manager-shim` speaks the same CLI
as shim.py (`--config X.json --admin PORT --pidfile PATH`), so the
manager's `_ensure_shim` can swap `python3 shim.py` for the binary
without touching its contract.

Layout mirrors shim.py 1:1:
- `usage.rs`   — `_usage_from_obj` ladder + `_scan_json_for_usage` DFS.
  The details-dict 'or' chain picks WHICH dict is read but does NOT stop
  the top-level `cached_tokens` fallback (an early test asserted the
  opposite; shim.py's elif chain proves otherwise — see
  `details_dict_chain_and_top_level_fallback`).
- `stats.rs`   — windows, rates, cache-never-dilutes, silent-backend
  absence, payload keys byte-compatible with `_vllm_metrics_payload`.
- `proxy.rs`   — nudge (stream+include_usage), byte-transparent SSE pump
  (stops at [DONE] like shim.py), reassembly for non-stream clients on
  streaming engines, reassembled-branch response carries ONLY
  content-type (upstream headers dropped there, same as shim.py).
- `lib.rs`/`main.rs` — bind 4x/500 ms + FAILED-LISTENER-DROPPED rule,
  all-ports-fail -> exit 1 no pidfile, admin /stats must answer within
  7 s or give up public ports.

Verification: 10 unit + 5 e2e tests green (`cargo test -p manager-shim`
and `--workspace`); e2e uses a chunked fake SSE engine (one 'data:' line
split across network chunks) asserting reassembly, byte-identical
passthrough incl. non-hop-by-hop headers, usage/cache/timings stats,
dead-upstream 502 with no leaked running count, and the Dec-7 listener
drop rule. Binary smoke on throwaway ports: /stats payload shape matches
shim.py (`loader:"shim"`, `sources`, nested `shim` block), 502 path,
pidfile, SIGTERM exit 0. Release binary 4.9 MB.

NOT done yet (cutover items, deliberately not touching the live shim):
- ~~manager `_ensure_shim` still launches `python3 shim.py`~~ — `app.py`
  (clone) now treats `LLM_MANAGER_RUST_SHIM` as a **binary choice, not an
  off switch**: `_rust_shim_mode()` resolves it (unset/0 → shim.py; `1` →
  find the shipped binary in the AppImage payload / install root /
  `target/release`, or `$MANAGER_BIN`; `<path>` → that binary; `external` →
  a unit/launcher owns it and app.py only writes the targets file), and
  `_shim_spawn_argv()` launches `manager shim --config … --admin 9010
  --pidfile …` through the SAME supervision that already works: detached
  spawn, reap-by-PORT of stale holders, restart on card change, pidfile
  re-adopt. If the flag is set and no binary is found it logs once and
  stays on shim.py — a half-installed swap must never leave GGUF cards
  without numbers. `_is_shim_cmdline()` is the reaper's identity test and
  deliberately refuses `manager shell` (the shell owns the dashboard port).
  Pinned by `tests/test_rust_shim_swap.py` (19 tests, incl. spawning the
  real release binary on throwaway ports and proving the pidfile, the
  port-holder lookup and clean port release). Live cutover still awaits
  j's go; rollback is one env line either way.
- Windows parity: shim signals handled (`ctrl_c` elsewhere); `manager.exe`
  and `manager-window.exe` ship at the Windows package root (CI), so the
  swap resolves there without configuration.

### Rehearsal harness (rehearse-shim.sh)
Runs the Rust shim on SHADOW ports (public +1000, admin +100; collision
guard refuses any overlap with live ports), config generated from the
live shim_config.json at start, own pidfile under .rehearse/.
`compare` structurally diffs live vs rehearsal /stats (keys+types;
spot-check values). Verified 2026-12-25: 14/14 paths PASS against the
live python shim, probe 502 body byte-identical, start/stop/guards OK.

## Unified artifact (2026-12-25)
`crates/manager` = one binary, busybox-style: `manager shell` / `manager shim --config …`.
argv[0] containing shim/shell/server dispatches without a subcommand, so symlinks
(manager-shim, manager-shell) behave exactly like the standalone bins. Modes stay
SEPARATE PROCESSES (shim = chat hot path, restarts with every service change; shell =
dashboard port; a crash/restart of one must never touch the other). Packaging ships
one binary per platform. Standalone bins kept for dev/rehearsal.

## Packaging gates (2026-12-25) — default OFF everywhere, one env line to flip
- AppImage: build_appimage.sh bundles target/release/manager into payload/runtime/manager +
  the STATIC_EXPORT out/ tree. AppRun do_start/do_install_service use the Rust shell only
  when MANAGER_SHELL=1 AND binary+out/ present; else Next standalone exactly as before.
- Classic install: setup.sh MANAGER_SHELL=1 writes vllm-manager-frontend-shell.service.user
  AS vllm-manager-frontend.service (same unit name; enable/start logic unchanged).
- frontend/build.sh: STATIC_EXPORT=1 exits after next build (no standalone copy, and
  crucially no `systemctl restart` of the live unit — an export tree has no server.js).
- appimage.yml builds cargo release + static export before packing.
- Rollback everywhere: unset MANAGER_SHELL + daemon-reload. On Compute2 the live :3000 is
  the trial unit instead (`rust-live.sh on`, 2026-12-25) — no flag involved; `off` puts
  Next back. Other installs keep the flag until a release ships the shell by default.

## /api/autostart semantics (2026-12-25) — the one route the shell does NOT own
`crates/manager-server/src/autostart.rs` handles the AppImage XDG entry itself and relays
the backend's answer under `service`. So unit semantics live in app.py, and with the shell
live they had to change (live 708e132 / clone f783873, tests/test_shell_unit_autostart.py):
- Frontend-shaped units are `<family>-frontend` PLUS the shell units that a service install
  really writes (`_SHELL_FRONTEND_UNITS = ('llm-manager-rust',)` + any `llm-manager-*-frontend`
  whose unit file exists). AppRun writes no unit, so AppImages gain no phantom boot unit.
- Read: the dashboard port belongs to `_boot_frontend_unit(units)` (running > armed > family
  frontend); `enabled` = backend + that unit. A dead-but-disabled `<family>-frontend` no
  longer holds the whole card OFF on a shell box.
- Write: enable = backend + that one unit; disable = backend + EVERY armed frontend
  (`_armed_frontend_units`), so 'off' really means nothing books the port at login.
- Family comes from `_arm_family()` (installed unit FILES, active preferred). Asking the
  port-answering family interrogates units that do not exist, and `is-enabled` on a missing
  unit is a silent 'disabled' — that is how a working boot state read as off.
- `_unit_property()` is the shared single systemctl probe ('' = unknown = off) and is
  Windows/no-systemd armed itself; `_autostart_unit_targets()` is the single
  read/write unit list.
Verified on the box: GET :9000/:3000/:9443 -> enabled true, frontend_unit llm-manager-rust;
POST {enabled:true,target:'service'} -> 'vllm-manager-backend.service, llm-manager-rust.service
are now enabled' with vllm-manager-frontend left off (it used to arm Next onto the shell's :3000).


## Phase D.1 + D.2 (2026-12-25) — the shell answers four read-only GETs
`crates/manager-server/src/config_read.rs`. Two rules keep this safe while app.py is still
the only writer:

1. **Writes stay in Python.** Only GETs whose whole answer is a plain config file moved;
   the POSTs on the same paths relay unchanged (`get(..).fallback(api_any)`), so there is
   still exactly one writer and one lock discipline.
2. **Answer only if the source is located.** Every handler returns `Option`; if
   `LLM_MANAGER_CONFIG_DIR` (or `MANAGER_REPO_DIR` for VERSION) is unset, the router relays
   instead of inventing app.py's fallbacks from the wrong directory. A shell pointed at the
   wrong config tree answering an empty card list is the one failure mode worse than a relay,
   so there is deliberately no argv[0]-based guess.

Migrated: `GET /api/card-order`, `GET /api/chat-order` (needs services.json for the
live-card filter), `GET /api/manager/version`, `GET /api/settings` (dashboard-settings.json —
safe as a second reader because `_save_settings` writes tmp + `os.replace`, so a reader in
another process can only see a complete old or new file).

Config dir resolution mirrors app.py:558 (`LLM_MANAGER_CONFIG_DIR`, else `<repo>/config`);
the trial unit now carries `LLM_MANAGER_CONFIG_DIR` rendered out of the live backend unit's
own `Environment=` (rust-live.sh `ensure_unit`, re-rendered if that tree moves) plus
`MANAGER_REPO_DIR`, and `rust-live.sh verify` fails if the two trees ever differ. Rehearsed
on a throwaway port with exactly the rendered unit env: all four GETs match live :9000 and
keep answering with the backend origin pointed at a dead port (`/api/services` 502s), i.e.
the dashboard's config reads no longer depend on Flask being up.

Verified: `cargo test -p manager-server` (8 config_read unit tests) and
`tests/test_shell_parity_phase_d1.py` — shell JSON == live :9000 JSON on a throwaway port
(:3000 untouched), relay stamps (X-Manager-Proxy / X-Manager-Remote) preserved on the write
paths against a stub backend, 308-on-trailing-slash still wins before the migrated routes,
and with the backend origin pointed at a dead port the migrated GETs keep answering while
`/api/services` 502s.

## Phase D.3 (2026-12-25) — two more, chosen from the route inventory

Picked by reading the handlers, not the URL: `/api/watchdog`, `/api/peers`,
`/api/hermes/desktop`, `/api/models/map/system` and the `/api/installer/*` catalogs all
reach live process state, an in-process registry or a subprocess, so they stay relayed.
Two are pure filesystem facts:

- `GET /api/updater/mode` (app.py:10182) — git checkout / AppImage payload, from
  `MANAGER_REPO_DIR` + `APPIMAGE`. No `MANAGER_REPO_DIR` => relay, same rule as the
  version footer: never assert "no git checkout" about a directory we never saw.
- `GET /api/backups` (app.py:8118) — `CONFIG_DIR/backups/stack-*.tar.gz` by name, newest
  first, with size + mtime. The archives are written by Python; a row captured mid-write
  shows a short size there too, so there is no torn-read class (unlike a half-written
  JSON config). `fs::metadata(path)` not `entry.metadata()` so symlinks are followed like
  `Path.stat()`; a name that cannot be stat'ed is skipped instead of 500-ing.

Verified: `cargo test -p manager-server` (12 config_read unit tests), the parity file
grew to 11 tests (both paths added to the parametrized diff, the no-config-dir relay arm
and the dead-backend arm), and the rendered-unit rehearsal (scratch script) reports
`phase: A.1 + D.3` with all six GETs equal to live :9000 and still answering with the
backend origin dead. DONE 2026-12-25 20:40: `rust-live.sh on` restarted the trial unit, so
live :3000 now reads `phase: A.1 + D.3` and all six GETs are byte-identical to :9000.

## Cut-over checklist — live :3000 onto the shell (done on Compute2; procedure for any box)

`rust-live.sh on|off|status|verify` is the whole lever. It swaps only the frontend
service; `vllm-manager-backend.service` (:9000) is never restarted, so the worst case of
a bad flip is a page reload, and the models keep serving.

Gates to re-run immediately before the flip (all green as of `233c4cf`):

1. `cargo test -p manager-server -p manager-shim -p manager` — 34 Rust tests.
2. `.venv/bin/python -m pytest tests -q` — 884 passed / 108 skipped (Python side unchanged
   by Phase D; run it anyway because `rust-live.sh` renders a unit from the repo).
3. `cargo build --release -p manager` **and** a fresh static export
   (`cd frontend && STATIC_EXPORT=1 npx next build`) — `on` refuses to start without
   `target/release/manager` and `frontend/out/index.html`, and the page must match HEAD.
4. Optional rehearsal first: `scripts/rehearse-shim.sh` (shim on shadow ports, compare
   14/14) and `tests/test_shell_parity_phase_d1.py` (six GETs vs a live-shaped stub).

Then:

```
./rust-live.sh on       # renders packaging/llm-manager-rust.service (@REPO@,
                        # @CONFIG_DIR@ from the backend unit, @LIVE@, @MANAGER_REPO_DIR@),
                        # disables+stops Next, enables+starts llm-manager-rust,
                        # probes :/ and /api/services, and re-starts Next itself if the
                        # shell did not come up active
./rust-live.sh verify   # read-only: units active/enabled, the shell's config tree ==
                        # the backend's (drift => FAIL, so a stale unit can't answer the
                        # card list from a tree nobody configured), which GETs the shell
                        # answers, and the phone matrix: Serve entry 200, LAN unpaired
                        # 403 / +token 200, Serve-shaped loopback 200, tailnet XFF
                        # unpaired 403 / +token 200
curl -s 127.0.0.1:3000/.shell/info    # phase should read A.1 + D.3
```

Roll back with `./rust-live.sh off` (Next re-enabled, `reset-failed` first because
next-server ignores SIGTERM). The trial unit is **enabled at boot while the trial runs**,
so whichever frontend was chosen last is what returns after a reboot. Update path during
the trial: `git pull && cargo build --release && systemctl --user restart llm-manager-rust`.

Still open after the flip (each is its own decision):

- **Shim swap** — the chat hot path. `LLM_MANAGER_RUST_SHIM` picks the binary
  (`_rust_shim_mode()` in app.py), `scripts/rehearse-shim.sh compare` says live Python and
  Rust `/stats` agree. Flip it only after the shell is stable for a day.
- **Remaining GETs** — route inventory says 89 GETs; the six now answered are the ones
  that turned out to be pure filesystem facts. Handlers read in detail so far
  (`/api/watchdog`, `/api/peers`, `/api/hermes/desktop`, `/api/models/map/system`,
  `/api/installer/*`, `/api/services`, `/api/config`, `/api/audit`, `/api/update-state`,
  `/api/log-events`, the bench/installer catalogs) all touch live process state, an
  in-process registry or a subprocess, so they need `live_context` parity in Rust rather
  than a copy. The rest have not been individually read yet — that sweep is the next
  porting work, not a cut-over blocker.
- **Windows** — CI now compiles the crates on both toolchains per push
  (`tests.yml` rust shard); a Windows *box* trial (WebView2 window + the shell unit
  equivalent) has not been done.
- **Promotion** — this clone has its own history and pushes nothing to GitHub until we
  deliberately promote it (remote `manager-main` is the local Python repo).

## Pre-push bug sweep (2026-12-25)

Read the whole thing a push would carry — 36 commits, 64 files, 16213 insertions — looking
for what breaks a box that is NOT this one.

**Nothing is live unless switched on.** `MANAGER_SHELL` gates `setup.sh`, `launcher.ps1`
and `AppRun` (flag + binary + `frontend/out` all three required, else the Next path runs);
`LLM_MANAGER_RUST_SHIM` still means `shim.py` unless set; `next.config.ts`'s default branch
(standalone + rewrites + headers) is untouched; `STATIC_EXPORT=1` returns before the
standalone copy and before any frontend-unit restart; `build_appimage.sh` bundles the
shell/window behind `[ -x ]` + `|| true`, so a builder with no cargo and no webkit headers
ships the same AppImage as before. `tests/test_shell_parity_phase_d1.py` skips without a
release binary or a live backend, so the CI shards do not need this machine.

The one always-on change with reach is the autostart card's unit selection
(`_arm_family` / `_boot_frontend_unit` / `_autostart_unit_targets`). With no shell unit
installed it resolves to exactly `<family>-backend` + `<family>-frontend`, as it did before,
and the Windows path keeps `boot = units`.

**Four bugs found and fixed:**

- `f95d35b` — `manager stop` could not stop the Rust shell on Windows. The launcher quotes
  exe and subcommand separately through cmd, and `manager.ps1` matched a command-line token
  that shape can never produce. Now matched both ways, pinned by
  `tests/test_windows_package_contract.py`.
- `73ecafb` + `50cec15` — config writers. Two separate faults: several savers shared one
  `.tmp` name (two writers in flight interleave into one garbage document and the last
  `replace()` promotes it), and `card_order.json`, `chat_order.json` and
  `dashboard-settings.json` were written with `open(path, 'w')`, which truncates the file to
  zero bytes before refilling it. Phase D made that window reachable from another *process*:
  the shell opens those files to answer GETs. Measured — with the pre-fix writer, 155 of 169
  concurrent reads of a saving settings file failed to parse; with temp + fsync + rename, none
  did. `_write_json_atomic()` is now the single writer (per-writer temp name, tolerant chmod
  for the api_key file).
- `f453a5f` — a generated static-shell stub was committed even though `.gitignore` said it
  was ignored; that is how a stale stub survives a port.

**Caps are compatible**, which was worth checking because every POST now crosses the shell:
`proxy.rs` `MAX_BODY` is 64 MB, `app.py`'s `MAX_CONTENT_LENGTH` is 32 MB, so the shell's cap
never binds before Flask's. Real stack backups here are ~17 KB.

**CI after this sweep:** `tests.yml` rust shard installs `libwebkit2gtk-4.1-dev` et al. on
Linux, runs `cargo test -p manager-server -p manager-shim -p manager` and compiles
`manager-window` on both toolchains. One first-run unknown: `window_toggle_roundtrip` builds
its sandbox from `TMPDIR` and falls back to `/tmp`, which on a Windows runner becomes a
drive-root path. It uses `env::var("HOME")` directly (not `dirs::home_dir`), so it should
hold; if it doesn't, gate that one test `#[cfg(unix)]` rather than trusting the guess.

**Verified after the fixes:** 889 python tests pass (108 skipped: Windows-only and
display-gated), `cargo test -p manager-server -p manager-shim -p manager` exits 0 with 34
tests, `./rust-live.sh verify` PASS, and the six shell-answered GETs are byte-identical
between `:3000` and `:9000` — including `/api/backups` at 1134 B with real archive entries, so
that parity is not an empty-list coincidence.

**Left on the list on purpose:** the same truncation pattern still exists in seven savers the
shell does *not* read (`SECURITY_ENV_FILE`, `TOTALS_STATE`, three `MODEL_*` registries,
`PLATFORM_CONFIG`, `POWER_STATE`) — pre-existing, no Phase D reader, worth a mechanical
sweep onto `_write_json_atomic` later. The live Python repo now has the writers that matter:
`app.py` carries `_write_json_atomic` + `_atomic_replace`, `tests/test_services_config_atomic.py`
and `tests/test_config_writes_atomic.py` cover them there (13 tests), and its
`windows/manager.ps1` got the same `manager.exe "shell"` / `manager.exe shim` stop-matcher fix.

**Push target:** `github` → `https://github.com/SliverFold/LLM-Manager.git`, and the port lives
on the `rust-port` branch there — deliberately **not** `main`. The other remote is `manager-main`
→ `/home/j/LLM-Manager` (the live Python repo) and `main` is ~37 ahead of it: `git push
manager-main main` moves the branch the running backend tracks, which is a cut-over, not a
backup. Nothing has been merged or pushed to `main` anywhere.

## Windows port ownership (2026-12-26) — new crate `manager-net`

The first `cargo test` run on `windows-latest` found a real bug in code written for this port,
and it was a *behavioural* one, not a compile error: `failed_listener_is_dropped_from_the_reported_set`
(the Dec 7 rule, ported to Rust) failed because the shim's bind over a live squatter **just
succeeded**. On Windows there is no wildcard/specific overlap rule (a bind on `0.0.0.0:port`
stacks over someone else's `127.0.0.1:port`), and `SO_REUSEADDR` — which `http.server` and tokio
both set by default — is the flag that lets another socket take over an already-bound port. Two
shims can split-serve one public port while `/stats` reports both healthy, i.e. the exact
half-dead state the Dec 7 change was written to make impossible.

The fix is one place that owns the socket options: `crates/manager-net::bind_owned(host, port)`
sets `SO_REUSEADDR` on POSIX and `SO_EXCLUSIVEADDRUSE` **before** `bind()` on Windows — never
both, because setting reuse cancels exclusivity (socket2: the option only counts if set before
bind). Every listener goes through it: the shim's public ports, the shim's admin port, the
shell's frontend port. `shim.py` mirrors the decision in `_Server` (`allow_reuse_address` on
POSIX, exclusive on Windows) so a Rust shim and a Python shim cannot out-bind each other;
`tests/test_shim_selftest.py` passes on both repos after the change.

What exclusivity actually buys is ownership among **our** sockets: the instance that bound first
owns the port, so a second one (a restart that raced a shutdown, two cards sharing a
`public_port`) is refused and falls into the existing retry-then-drop path instead of stacking.
A third-party socket that never asked for exclusivity can still shadow a port on Windows — no
option on the *later* bind prevents that — so the e2e test now squats with the shim's own
`bind_public` rather than a foreign tokio listener: same competitor as production, and the one
the options can refuse on both OSes. `manager-net`'s own tests assert the second bind fails and
that releasing the port makes it bindable again.

**Windows CI, second pass (same day):** the socket2 method is `set_exclusive_address`, not
`set_only_unique_address`; `manager-window` needs a stubbed `crates/manager-window/dist/index.html`
(Tauri embeds `frontendDist` at codegen, and the bundle is built by other workflows). With those,
`rust (ubuntu-latest)` is green and `rust (windows-latest)` is the shard still being walked.




---

## D.4 — `/api/service/<key>/logs` (the card log tail), and the byte oracle (2026-12-26)

The last **pure-file-read** GET the sampling turned up — not the last read overall (of 89
GET-only routes, the rest read live process state, an in-process registry or a subprocess and
need `live_context` parity in Rust). `crates/manager-server/src/service_logs.rs` mirrors
`_read_log_tail` (app.py:2164) — whole-file read (under `TAIL_CAP_MAX`), **LF-only split**
(`\r\n` leaves trailing `\r`), last N lines, capped at 512 KiB with a leading
`… [truncated] …` joined to the first kept line, plus `max_bytes`-truncation. A card with
`log_file` is answered locally whether or not the file exists (missing → `200
{success: false, message: "Log file does not exist"}`); a card without one, or an unknown
card, still relays, because only app.py knows how to synthesize a tail for a card whose log
path was never recorded.

`tests/test_shell_parity_logs.py` re-implements `_read_log_tail` in Python as the oracle,
feeds both sides the same config dir, and asserts on **bytes, not parsed JSON**:

```
canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
assert shell.content == canonical.encode()
```

That byte comparison earned its keep immediately: the shell's six pre-existing local GETs
(card-order, chat-order, version, settings, updater/mode, backups) were each **exactly one
byte long** — `json_response` serialized with `value.to_string()` and dropped Flask's
trailing newline. The browser never noticed, the dashboard never noticed, and it is precisely
the class of drift a cut-over is supposed to be immune from. Fixed at the source:

- **`crates/manager-server/src/flask_json.rs`** is now the one place that serializes an API
  response the way Flask does — `sort_keys=True`, compact separators, `ensure_ascii=True`
  (non-ASCII comes back as `\uXXXX`, the browser cannot tell, the bytes can), trailing
  newline. `ApiResponse` wraps a value so the existing call sites keep their
  `(StatusCode::X, ApiResponse(v)).into_response()` shape; `config_read::json_response` and
  the 404 helper use the same body function. `proxy.rs` deliberately does **not** reserialize
  relayed bodies — the backend's bytes are already canonical.

Counts after this step: **47 Rust tests** (29 manager-server, 10 manager-shim, 5 manager,
3 manager-net), **908 Python tests pass** in the clone with 108 skipped, and the parity
suite runs 19 shell-vs-oracle cases plus a live leg against `:9000` that compares raw bytes
on every card whose log file is not being written this second.

Two live facts recorded while proving it:

- `GET /api/autostart` is **meant** to differ from the backend: the shell answers the
  AppImage card's shape (`appimage`, `path`, and the backend's state nested under `service`),
  the backend answers its own state flat. The clone's answer is byte-identical to what
  `:3000` serves today — the probe marks it DIFF and that is correct.
- The live shell (built before `flask_json`) emits raw em-dashes in `message`; Flask emits
  `\u2014`. Same JSON, different bytes. `flask_json` closes that too.

**Rehearsal, not a cut-over:** every check above ran on throwaway ports in the clone
(`rust-live.sh` was not run, `:3000` was not restarted, nothing was pushed).
---

# D.5 — the ~/logs tails and the friends store (clone, 2026-12-26)

Three routes out of `file_read` and into `answered`: `GET /api/comfyui/logs`,
`GET /api/media/backend/logs`, `GET /api/model-access/friends`. New module
`crates/manager-server/src/home_logs.rs`; parity suite
`tests/test_shell_parity_home_logs.py` (16 green: throwaway-HOME semantics against
`loaders.base.tail_file` as the oracle, byte equality against the live :9000 for the
real files, POST-relay guard, and a drift test that pins `installer.MEDIA_BACKENDS`).

What the port actually had to learn (each one is a bug a bulk rewrite would ship):

* **`lines` defaults differ per route** — 100 service logs, 200 ComfyUI, 300 media
  backends. `lines_from_query` now takes the default instead of hardcoding 100.
* **A missing log means opposite things** — ComfyUI answers `success: false` with the
  launch hint (exact string, em-dash and both script names), a media backend answers
  `success: true` with `logs: ""`.
* **`tail_file` splits on every `str.splitlines` boundary**, so a progress bar's bare
  `\r` is a line ending, and it reads backwards in 64 KiB chunks capped at 512 KiB.
  Invalid UTF-8 becomes U+FFFD on both sides (`errors='replace'` vs `from_utf8_lossy`).
* **`_friends_load`'s bare `except` is the contract** — missing store, empty file,
  `not json`, and a top-level object are all `[]`. The first cut relayed on an empty
  file; the parity test caught it.
* **The media slug is checked before the filesystem**, so `?slug=../../etc/passwd` is a
  400 without a path join, and the 13 `MEDIA_BACKENDS` keys are literals in Rust with a
  test that fails if installer.py grows the dict.
* **Only an unresolvable HOME relays.** `Path.home()` is `expanduser('~')`, so HOME /
  USERPROFILE is the same source the backend uses; no HOME means the shell cannot know
  which store it would read, so it forwards.

Phase status: `/.shell/info` now reports `A.1 + D.4 + D.5` with 12 API reads answered.
**Not cut over** — `:3000` still runs the D.3 build; the cut-over is batched with later
work on j's call (`rust-live.sh on` restarts the live unit).

---

# D.6 — `/api/gpu` answered ONLY when the backend is not listening (clone, 2026-12-26)

A different shape from D.1-D.5, and worth its own phase: live-state routes cannot be
byte-parity rewrites while the backend is up. `proxy::forward_or` gives a route one chance
to answer for itself, and the handler restricts that to `e.is_connect()` — "nothing
listening on the backend port". A backend that answers 500 keeps its 500 (test:
`test_a_broken_backend_keeps_its_500`), so a failing manager never becomes invisible.

`crates/manager-server/src/gpu_state.rs` mirrors `app.py:_gpu_amd_sysfs` + `_hwmon_sensors`
+ `_amd_power_avg` (amdgpu sysfs, no subprocess). `MANAGER_DRM_DIR` redirects the card dir
so the fixture is testable.

Verification, since there is no live byte-comparison to win:
* `tests/test_shell_parity_gpu.py` lifts those three functions **out of app.py by AST**,
  rewrites their `'/sys/class/drm'` literal to a fabricated two-card tree, and compares the
  shell's fallback answer **byte for byte** against Flask's bytes of that answer. (Rewriting
  the literal rather than subclassing `Path`: 3.13 rewrote pathlib and a custom `__new__` is
  no longer a reliable seam — the first attempt silently read the real sysfs on 3.14.)
* relay-untouched (stub answers 418, shell relays it) and a 500 stays a 500;
* real machine: card count / index / vendor / total VRAM agree with live `:9000`;
  utilisation, power and temperature are live reads and are not byte-stable.

Degradation kept honest: card **names** come from rocm-smi in Python, so the fallback uses
`AMD GPU <idx>` — the same string Python falls back to when rocm-smi has no `Card Series`.
`cargo test -p manager-server` 35 green; 58 shell parity tests green. Still not cut over.

---

# D.7 groundwork — the engine probe, mirrored before the route that needs it (clone, 2026-12-26)

`/api/services` is the deepest read left: per card it wants
`name/port/gpus/default_params/loader/chat_harness/model/full_name` (files),
`check_service_status` (port + PID), `_shim_enabled_for`, `_watchdog_view`,
`prepare_phase` (log parse) and `live_context` — the last one answerable only by
**asking the engine**. So the probe is mirrored first, on its own, in
`crates/manager-server/src/live_ctx.rs`:

* `/props` → `n_ctx` (llama.cpp/LM Studio), else `/v1/models` →
  `max_model_len` / `max_context_length` (vLLM/Paiton/Radiance), else the
  configured launch value. 1.2 s per probe, 10 s per-key answer cache.
* Gated by `installer._port_listening` semantics: listener-table snapshot (3 s)
  → per-port answer cache → real connect (0.35 s) only if the table cannot be
  read. That gate is why a stopped card costs a table read instead of two
  timeouts, and it is the part a naive port would drop.
* Python's odd corners preserved: `int(n_ctx or 0) or None` (0 means "nothing
  learned" → still ask `/v1/models`), `int("12.5")` raising (→ configured value),
  the configured-key order with its `break` inside `if v:` (a present but
  unparseable value stops the search rather than falling through), and no number
  at all instead of an invented one.

Two test files, same case names: `live_ctx.rs::tests` drives a canned HTTP server
with per-path hit counters (so "cached" means *no probe was paid for*, not just
the same answer), and `tests/test_shell_parity_live_ctx.py` lifts the real
`live_context` + installer's port helpers out of the repo by AST and drives them
against the same stubs. Either side's rules drifting fails a test that names the
case. `cargo test -p manager-server` 42 green; `tests/test_shell_*.py` 66 green;
full clone suite 937 passed / 108 skipped. No route changed, so nothing to cut over.

Next: D.8 assembles `/api/services` (needs `check_service_status`, `_shim_enabled_for`,
`_watchdog_view`, `prepare_phase` on top of this probe).

---

# D.8 — the dashboard poll, answered by the shell when Python is gone (clone, 2026-12-26)

`GET /api/services` is the route the UI polls every few seconds. Relayed
byte-for-byte while the backend listens; only a **connect error** to its port
(crashed, restarting, still booting) makes the shell build the payload. That
payload has no marker on it: its top-level keys **are** the service ids, so an
extra key would render as a card named after the flag. The fact that the shell
answered the poll itself goes to the log at WARN, the way D.6 and D.9 already
log it. (An earlier draft of this section promised a `"degraded": true` field;
the code never had one and the shape cannot carry one.)

Two new modules: `procs.rs` (a `/proc` snapshot — pid, ppid, pgid, cmdline,
comm, rss, starttime — with platform_compat's pattern/word/case matching) and
`services.rs` (`get_services`, `check_service_status`, `get_service_config`,
`_shim_enabled_for`, `_watchdog_view`, and `prepare_phase`, the log-tail state
machine from `loaders/strata.py`). The in-memory watchdog state stays the
backend's: the shell reads `services.json`'s watchdog block instead of
inventing counters.

Parity, three ways (`tests/test_shell_parity_services.py`): identical key sets
per card **including the fields a status stops carrying** (a stopped card
reports no `models_served`/`cpu`/`memory` at all); real-machine — a fake engine
on a loopback port plus a process whose argv matches a card, both sides
probing the same machine, every field identical; and byte-identical against
Flask's own bytes.

---

# D.9 — the stat bar: `/api/system` from /proc + /sys (clone, 2026-12-26)

Same trigger as D.6/D.8 — relayed while the port answers, self-answered only on
a connect error — because every number on the stat bar describes the **machine**,
not the manager's state, so a dead backend is no reason to lose it.
`crates/manager-server/src/system_state.rs` mirrors `app.py:get_system_info`,
`app.py:_system_disks` and `loaders/hardware.py:host_profile`, including what
psutil hides behind its calls:

* `memory.used = MemTotal − MemAvailable` (not total−free−buffers);
* a drive's `used = (f_blocks − f_bfree) × frsize`, but `percent = used /
  (used + f_bavail)` — root's reserved blocks are excluded from the denominator,
  which is why raw 85.2% is displayed as 85.6%;
* `cpu_percent` is a **delta since the previous call** and reads `0.0` on the
  first one (app.py's note: a blocking 1 s sample made every poll feel like 3 s),
  and `cpu MHz` is the **last** `cpu MHz` line in `/proc/cpuinfo`, i.e. a live
  core clock, not a rated one;
* drives: whole devices only (`loop/ram/zram/dm-/md` skipped, anything with a
  `partition` file, mmc-style `pN` children), size `sectors × 512 / 1024³`
  rounded to 1 dp, NVMe `eui.` junk stripped before the 48-char label cap,
  partition→parent via `re.sub(r'(p)?\d+$', …)` — a rule that only ever sees
  partition names (on `nvme1n1` itself it eats a digit, and Python does that
  too), mounts where `/` beats every other mountpoint and the largest
  filesystem wins otherwise, then sorted mounted-first and biggest-first;
* `hardware`: `_nominal_gib` (a 31.86 GiB read reports 32, a 34.5 read stays
  34.5), the rocm-smi → nvidia-smi → PCI fallback chain with the same `errors`
  strings, `render_gid` from the render nodes under `/dev/dri`, and the same
  `PATH` augmentation `loaders/base._extra_path` uses, because a systemd user
  service cannot see `/opt/rocm/bin` otherwise. `host_profile` keeps the 300 s
  TTL.

Parity (`tests/test_shell_parity_system.py`, 7 green against the live :9000):
the `hardware` block is **byte-identical** (cached on both sides, so any probe
drift fails), the disk list matches entry-for-entry (device, model, mount,
fstype, label, size), summary counters agree within drift, and a shell pointed
at the live backend relays Flask's answer untouched. It caught one bug: the
render-node glob filtered to regular files, and the render node is a character
device, so `render_gid` came back `null`.

Honest difference, by construction: `cpu_percent` is per-process state, so a
shell that just started reports `0.0` once and afterwards measures only the
window between *its own* polls. Two live processes measuring the same CPU over
different windows can show different loads; both readings are real, neither is
the shell guessing.

69 `cargo test -p manager-server` unit tests (fixture `/proc` + `/sys` trees, so
the temperature-priority, mmc-child, partition-mount and nominal-GiB rules are
pinned without a real machine), 123 shell parity tests green across
logs/home_logs/gpu/live_ctx/services/system. **Not cut over**: `cargo build
--release` stages the binary the live `llm-manager-rust` unit points at, and the
unit is still running the pre-D.8 process — the :3000 cut-over stays batched per
j's call.


---

# D.10 — the last good answer: replay, not reimplementation (clone, 2026-12-26)

The three routes left on the cherry-pick list — `/api/models`, `/api/totals`,
`/api/loaders` — are the ones the shell should **not** answer from the machine.
Their payload is Python's own data: 42 of this host's 96 models come from
Strata's catalog table (`loaders/strata.py:get_catalog`), 4 more from the
`lms ls` CLI, and the token/energy ledger is in-process counters plus the power
ledger. A Rust copy of that would be a second list that has to agree with the
first — exactly the trap `docs/replacement-map.md` warns about.

So the shell keeps what it already saw. `proxy::forward_or_async` tees the last
200/JSON body of those three routes (cap 2 MiB) into a small map, and when
nothing is listening on the backend's port, `stale::replay` serves those exact
bytes. Same trigger as D.6/D.8/D.9 — **connect error only**; a backend that
answered 500, hung or reset is reported as broken, never papered over.

Every replay says so:

* `X-Manager-Stale: <age seconds>` and `X-Manager-Stale-At: <iso>` always;
* `"stale": true` + `"stale_age_s"` inside the body **when the body is a JSON
  object**. `/api/models` is `jsonify(models)` — a top-level array
  (app.py:14548) — where no key can be added without changing the shape the
  frontend parses, so the headers are the only marker there;
* 30-minute ceiling (`MAX_AGE_SECS`). Past that the machine has been offline
  long enough that a stale model list is worse than a 502: it invites a 90 GB
  download decision on data nobody has checked.
* A cold shell that never relayed anything has nothing to replay and returns
  the normal 502. The replay is a memory of a real answer, never something
  invented at failure time.

Parity (`tests/test_shell_parity_stale.py`, 8 green): the live relay is
untouched — same bytes, no marker, and the stub backend records the hit; after
the backend's port is closed, the array comes back **byte-identical** with the
marker in the headers; the object gains the marker inside; a route that answered
500 is never snapshotted; `/api/peers` (off-allowlist) is still a 5xx with the
backend gone; two replays in a row come from the same snapshot with the age
growing. Against the live :9000 the tee changes nothing: `/api/models` and
`/api/loaders` are byte-identical through the shell, and `/api/totals` differs
only in the four per-day/week/month rate fields that **Flask's own two back-to-back
reads** disagree on (`avg_input_per_day` and friends recompute off a moving
clock).

Frontend follow-up, not done here: nothing renders the `X-Manager-Stale` header
yet, so a replay currently looks like a fresh answer to the eye. The header is
the hook.

---

# W.1 — the Windows leg, as far as it goes from this box (clone, 2026-12-26)

`cargo check` for `x86_64-pc-windows-gnu` is clean for the whole non-GUI stack
(`manager-server`, `manager-shim`, `manager`, `manager-net`). Three things had to
change, and none of them is a Windows feature — they are the places where a Linux
assumption had been compiled in as if it were a fact:

* `procs.rs`: `clock_ticks`/`page_size` called `libc::sysconf`. Under
  `#[cfg(not(unix))]` they return 100 and 4096: those constants only ever divide
  numbers that cannot be read without `/proc`, so a safe divisor is honest and a
  panic would not be.
* `procs.rs`: `uptime_string` formatted local time through `libc::localtime_r`.
  The non-unix arm returns `""`, which is already what the unix arm returns when
  the conversion fails and what the callers render as "no uptime to show".
* `system_state.rs`: `disk_usage` wrapped `libc::statvfs`; the non-unix arm returns
  `None`, the same "nothing to report" its callers already handle. Its `clk_tck`
  read also stopped duplicating `sysconf` and now asks `procs::clock_ticks()`.
* `procs.rs::build_regex` mutated the `RegexBuilder` only under `#[cfg(windows)]`
  (case-insensitive matching, per `platform_compat.process_regex`), so the binding
  needed `mut` — the first time anyone compiled that arm it failed.

Compiling is not the same as being correct, which is why `machine_probeable()`
(`db280e6`) sits in front of the machine-state fallbacks: on Windows they would
have answered with empty pids ("every service stopped"), no meminfo ("memory free")
and an empty `/sys/block` ("no disks"). The OS-neutral parts stay armed everywhere:
the relay, the config-file reads, and the D.10 replay.

Not done: an actual `manager.exe`. The GUI crate is the blocker on this box for a
tool reason, not a code reason — `tauri-winres` panics with
`NotAttempted("x86_64-w64-mingw32-windres")`, so a cross-build needs mingw-w64
(windres + linker) installed, or it gets built on the Windows guest.

---

# W.2 — the staged binary must not be able to cut itself over (2026-12-26)

`cargo build --release` writes to `target/release/manager`, and that is exactly
what the live `llm-manager-rust` unit execs. So every release build during the port
silently pre-arms a cut-over: a crash, a `systemctl --user restart`, or a reboot
would have put D.8-D.10 in front of the dashboard without the go-ahead.

What is deployed now is pinned by a drop-in,
`~/.config/systemd/user/llm-manager-rust.service.d/pin-running-phase.conf`, whose
`ExecStart=` points at `target-pin-d6/release/manager` — a release build of
`8d51f69` (phase `A.1 + D.4 + D.5 + D.6`, the code that was actually serving before
this session's builds), built from a throwaway worktree with
`CARGO_TARGET_DIR=/home/j/LLM-Manager-rs/target-pin-d6` so `cargo clean` in the main
tree cannot take the running binary with it.

Verified after the restart: unit active, `/.shell/info` still reports the D.6 phase
(it has no `replays_last_backend_answer` key, unlike the staged build), and `/`,
`/api/services`, `/api/system` all answer 200. Deploying the staged Phase-D build is
a deliberate act: delete the drop-in, `daemon-reload`, `restart`.

Kept separately on purpose: the AppImage in `dist/` carries the **staged** build
(stamp `89114e9`), which is the right thing for an artifact someone else installs,
and wrong for this rig's live dashboard.

---

# W.3 — the Phase-D cut-over was executed (2026-12-26, 17:43 MST)

j gave the go. `pin-running-phase.conf` was renamed to `.conf.disabled` (kept, so
rollback is one `mv`), `daemon-reload`, `restart`. `:3000` now runs
`target/release/manager` — md5 `adec7916cfb91a64f2aa14e1638f7e69`, phase
`A.1 + D.4 + D.5 + D.6 + D.8 + D.9 + D.10`. The D.6 rollback binary stays at
`target-pin-d6/release/manager` (build of `8d51f69`); restoring the drop-in and
restarting returns to it.

**Rehearsed before switching**, not after: the staged binary was run on a throwaway
port with the unit's exact env (copied from `systemctl --user cat`), then compared
route-by-route against the live `:3000` still running the D.6 build — same box, same
config tree, same backend. 21 GETs: identical statuses; 18 byte-identical bodies;
`/api/system`, `/api/gpu`, `/api/totals` differed only in live values with identical
shape; `/.shell/info` phase is the intended change. Script:
`scratch/cutover_rehearsal.py`.

**After:** sweep all 200; the one 400 (`/api/media/backend/logs` with no `?slug=`) is
the D.5 whitelist behaving exactly like Flask — `?slug=invokeai` gives 200 on both
builds, and `comfyui` is not a media-backend slug. Journal shows no self-answer WARNs
while `:9000` is up, i.e. the D.8/D.9/D.10 arms stayed dormant and everything still
relayed. The parity suites were re-run **against the deployed file** (`BIN` in
`tests/test_shell_parity_phase_d1.py` is literally `target/release/manager`):
33 passed. `cargo build --release` re-run at HEAD was a 0.20 s no-op, which is how we
know the staged binary already equalled HEAD's code — the intervening commits were
markdown only.

The `dist/` AppImage bundles the same bytes (`md5sum` of
`payload/runtime/manager/manager` = `adec7916…`), so the artifact other machines
install and this rig's live dashboard are the same code.

---

# W.4 — housekeeping found while getting GitHub-ready (2026-12-26, evening)

**The D.6 rollback binary left the repo tree.** `target-pin-d6/` was committed by
mistake during W.2 and un-tracked again in the fixup, but the `git rebase` that
applied that fixup *deleted it from disk*: rebase checks out the base commit first,
and a path tracked by the old HEAD is removed as part of that checkout. So the
one-`mv` rollback recipe in W.3 pointed at a file that had quietly vanished.

Rebuilt from a worktree at `8d51f69` into scratch (`CARGO_TARGET_DIR`), installed at
`~/.local/share/llm-manager/rollback/manager-d6`, md5 `ab94f5a507a576607b9746c9b9ebe6e1`.
Fingerprint checked by running it on a spare port with a dead upstream:
`/api/services` and `/api/system` → `502 backend unreachable` (still pure relays, i.e.
pre-D.8), `/.shell/info` answers and has **no** `replays_last_backend_answer` key. That
is the D.6 level, as expected. The disabled drop-in now `ExecStart=` that out-of-repo
path, with the rebuild recipe in its comments.

Rule taken from this: **never keep a build artifact tracked inside a repo tree** — a
rebase or a `cargo clean` eats it, and the thing it exists to protect (a rollback
target) is exactly what must survive.

**Fresh-config parity run.** Empty `LLM_MANAGER_CONFIG_DIR`, backend booted on a spare
port, parity suites against that tree: **56 passed, 1 failed, 1 skipped**. The failure is
`dead_backend_still_serves_config_routes`: with an empty config tree the shell returns
`502 backend unreachable` for `GET /api/chat-order`, where a fresh Flask install returns
`200`. So on a first run (AppImage on a new machine) that route has no answer until the
backend has written the file — a real, small Phase-D gap, not a test artifact. Open.

**Rig hazard, recorded in the skill:** starting a second `app.py` on this machine — even
from the clone, with `PORT=9123`, a scratch `LLM_MANAGER_CONFIG_DIR` and
`LLM_MANAGER_NO_SHIM=1` — was followed within ~20 s by the live backend (`:9000`,
PID 1023) receiving **signal 15** and systemd restarting it. Nothing else was running at
that moment. The temp instance's log shows no takeover action and the shim-reap paths in
`app.py` only kill processes whose cmdline is `shim.py`, so the sender is not proven —
but the correlation is enough: **do not boot a second backend on this host.** Parity
simulations use the stub harness or CI. No cards were lost: after the restart
`strata_qwen3_8_flash_next_iq3_s` was still running (pid 11803), the other cards read
`stopped` as they had before, and `llmster`/`litellm` were left running outside the unit.

---

# W.5 — fresh-install defaults (2026-12-26, 18:12 MST)

The empty-config-tree run in W.4 was not only a fixture artifact: two routes really
did differ from a fresh Flask install, and both are the routes the dashboard needs
first.

- `GET /api/chat-order` — `chat_order()` bailed to relay when `services.json` was
  missing. `load_chat_order` on that same tree prunes against an empty `SERVICES`
  and answers `{"order": []}` (with a saved order, only the chat-media keys survive).
  Now the shell prunes identically; only an **unset** config dir relays.
- `GET /api/services` — the D.8 fallback required a readable `services.json`, so a
  first run with the backend down gave `502`, while `get_services` gives `{}`. Added
  `config_read::services_or_fresh_default()`: absent file ⇒ `{}`; a file that exists
  but will not parse still stays `None`, because that is a real problem and the
  proxy's error is the honest answer.

Verified both ways, not just one:
* unit tests — 77 passed, incl. the two new ones (`chat_order_prunes_to_media_only…`,
  `services_or_fresh_default_answers_empty_on_first_run_not_when_corrupt`);
* real binary, empty config dir, `BACKEND_ORIGIN` on a dead port: `/api/services`
  `200 {}` (with the D.8 WARN in the log), `/api/chat-order 200 {"order":[]}`,
  `/api/card-order 200`, `/api/settings 200`, `/api/system` + `/api/gpu` `200` from
  the machine, `/api/models` + `/api/peers` `502` (correctly backend-only);
* nothing regressed on the **populated** tree: the 58 parity tests against the live
  `:9000` and the real config dir passed with the rebuilt binary.

`:3000` is still running the pre-W.5 binary (`md5 adec7916…`); `target/release/manager`
is now `6b474fa1f0328615d864091df81c56c2`, so a `systemctl --user restart
llm-manager-rust` deploys these two defaults.

AppImage rebuilt at `1ce3bd5` (stamp `1ce3bd5-202612270113`, 134,244,856 B, `dist/LLM-Manager-x86_64.AppImage`): its bundled `payload/runtime/manager/manager` is md5 `6b474fa1…` = the repo build. Extracted and run with an empty config dir + dead backend: `/` 200 from the bundled UI, `/api/services 200 {}`, `/api/chat-order 200 {"order":[]}`, `/api/settings 200 {}`, `/api/manager/version 200` with the bundle stamp, `/api/models` 502. So a first run on a new machine renders instead of erroring.

## Phase D.13 (2026-12-27) — the shell grew its own front door

While auditing D.11 on the live box we measured the hole: a plain LAN curl of
`/api/backups` and `/api/settings` on `:3000` returned full data with no
token, and a cross-site browser fetch passed straight through. Phases D.2–D.12
moved those routes INTO the shell — and app.py's `_security_gate` only runs
inside the Flask process. A route the shell answers locally had NO wall.

`crates/manager-server/src/wall.rs` now mirrors `_security_gate` at every
choke point that answers or decides locally:

* `serve_local_gated` (config_read) — all 10 always-answer GETs: front-deny
  (Sec-Fetch-Site / Origin / Host-rebinding, the three walls the gate applies
  regardless of locality), then a `GET /api/authorize` probe carrying the
  caller's own token + `x-manager-remote` stamp + browser hints; the gate's
  verdict decides. Denied → the gate's own body passes through byte-for-byte.
* gpu / system / services / stale — same front-deny before the port probe, so
  a wall-rejecting caller gets the gate's text instead of raw /sys, and the
  local-machine answers only serve when the caller is loopback-clean (XFF
  marking it remote ⇒ gate's no-key/password text, exact flask_json bytes).
* autostart `GET /api/autostart` — probe-gated like the other GETs.

Probe down ⇒ the shell decides alone: loopback callers keep getting the local
answers (the reason they exist); XFF-marked remote callers get the gate's
wall text. When the backend answers, ITS verdict rules — parity by
construction.

Three mismatches the parity matrix caught (and the Rust side now fixed to the
clone's app.py, not to my guess of it): the rebinding body is "blocked:
request Host is not a local address (DNS-rebinding protection)"; the password
prompt is STATIC ("http://<host>:<dashboard-port>/?token=<password>", literal
placeholders — the shell must not interpolate its own address); and XFF is
only compared on the proxied path (the direct-to-backend probe is a different
trust context — the relay's x-manager-proxy/x-manager-remote stamps are what
make "XFF marks remote" fire). Also: this box's gitignored
`config/security.env` holds a real token, so tests that pin the NO-key wording
must point MANAGER_REPO_DIR at a temp dir.

Tests: `tests/test_shell_parity_wall.py` (13) — live-gate matrix (plain /
cross-site / evil Origin / rebinding Host × /api/backups /api/settings, status
+ body bytes shell==gate), plain-loopback allows untouched, and the
backend-down matrix (local served, XFF remote denied with BOTH key wordings
byte-exact, cross-site denied byte-exact). Unit tests in wall.rs: loopback
matrix (incl. the `::ffff:::1` lstrip bug app.py shares), origin allowlist,
host_ok_local, XFF one-way rule.

## Phase D.16 (2026-12-27) — the Hermes card: profiles, skins, desktop

The card that shows every Hermes profile (size, sessions, orphan flags, VCC
engine), the skin picker, and the Hermes Desktop install state. Its three GETs
are the most machine-bound ones yet — `~/.hermes` trees, SQLite `state.db` per
profile, the `.desktop` launcher, the process table, and two local CLIs
(`hermes skin list`, `lms ls --json`) — so the module is `hermes_card.rs`
(rusqlite bundled, behind `cfg(unix)`; the Windows arms return None and relay
until the .exe is deployed).

Ported rules worth remembering:

* Profile rows: `installer.detect_orphan_profiles` — root profile first
  (`is_default`, `size: null` on purpose: `~/.hermes` holds caches/backups),
  then non-dot dirs, sorted. `live` comes from `_hermes_profile_for_service`
  across service cards + cloud endpoints; the slugging rules (`strata_`,
  `paiton_`, `vllm_`, `radiance_`, `llama_cpp_`, lmstudio via `lms ls --json`
  then the slug fallback) are ported line-for-line, dots-vs-underscores and
  all: `_profile_slug` KEEPS underscores.
* `sessions`: `SELECT COUNT(*) FROM sessions` on each profile's `state.db`,
  read-only URI, 0 when absent/unreadable — same as installer.py.
* `engine`: `context.engine` in config.yaml, absent ⇒ `compressor`. Python
  parses YAML; the shell scans the `context:` block for its `engine:` scalar.
* The route caches 30 s in Flask (`_HPROF_CACHE`); the shell keeps a fingerprint
  cache (dir mtimes + card counts) so both sides can answer a burst cheaply and
  both can be a few seconds stale. Sizes/sessions are the only fields allowed to
  move between a backend read and a shell read in the parity legs.
* Skins: `hermes skin list` (built-ins, in CLI order) then custom `*.yml` from
  every profile's `skins/` dir — glob is `*.y*ml`, POSIX-case-sensitive, never
  matching a leading dot; hour cache, only on a non-empty list. Active skin per
  home = `skin:` in config.yaml else `default`, and `_hermes_profile_homes` has
  NO dot filter (the `config.yaml` gate is what excludes `profiles/.deleted`).
* Desktop: `installer.detect_hermes_desktop` (POSIX arm) — packaged binary at
  `~/.hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes` (that one
  is `Path.home()`, not `hermes_root()`), `XDG_DATA_HOME/hermes/bundles`
  non-empty ⇒ `built`, first `Exec=` line of `com.nousresearch.hermes.desktop`
  (user dir shadows `/usr/share/applications`), running = `_DESKTOP_RUN_RE`
  over the process table (read from `/proc`, so no `ps -eo args` spawn). The
  route wraps it with `success: true` — easy to miss, the payload has no other
  flag-shaped field to hide it behind.

Harness finding (cost an hour of false failures): a Hermes chat session exports
`HERMES_HOME=<its own profile home>` and a PATH whose first entry is
`~/.hermes/hermes-agent/.hermes/bin`. The parity harness copies `os.environ`
into the throwaway shell, so the shell honestly described a DIFFERENT box than
`:9000` (wrong profile root) and resolved a different `hermes` launcher
(`shutil.which` order). Neither the backend nor the deployed shell unit has
`HERMES_HOME`, and both units' PATH begins with `~/.local/bin`.
`tests/test_shell_parity_phase_d16.py` therefore spawns its shells with
`HERMES_HOME` stripped and the live processes' PATH read out of `/proc` — the
environment the answer is actually produced in — and its oracles use
`~/.hermes` explicitly while asserting that this really is the tree the backend
is describing.

Verified: 12 unit tests in `hermes_card.rs` (slug table, orphan/live partition,
`is_default` only on the root row, glob case rules, `.desktop` Exec parse, the
running-cmdline regex incl. the `ps -eo` self-match exclusion, size walk that
never follows a symlinked subtree, split(None, 2) skin lines, engine scanner);
`tests/test_shell_parity_phase_d16.py` — 10 legs green against live `:9000`
(all three GETs equal, the same three answering with the backend origin pointed
at a dead port, rows == directories on disk, session counts == stdlib sqlite3
counts, active skins == config.yaml lines, desktop block == this machine's
`.desktop` Exec + `/proc` scan); `cargo test --workspace` 126 passed;
clippy 0 warnings on `manager-server` (the five leftovers from D.14/D.15 fixed
in passing).

## Deployment bug caught by the D.1 suite (2026-12-27) — MANAGER_REPO_DIR

The trial unit rendered `MANAGER_REPO_DIR=@REPO@` (the port clone), on the
reasoning that the footer should match the build the UI came from. It is the
wrong tree: `VERSION`/`BUILD_STAMP` describe the **install the user is running**,
which is the repo the Flask backend lives in. The clone stayed at 0.5.633 while
the live install released 0.5.634, so `:3000/api/manager/version` answered a
different version than `:9000` beside it, and `/api/updater/check` was reporting
the clone's git state — an update check about a directory the user never runs.
The template now renders `MANAGER_REPO_DIR=@LIVE@`, the same tree the
`security.env` pin already points at, and
`tests/test_shell_parity_phase_d1.py` resolves the shell's `MANAGER_REPO_DIR`
the same way the deployment must (process holding `:9000` → its cwd → else the
backend unit's `ExecStart`) instead of assuming the clone is the answer.

Why the suite had not caught it earlier: until today both trees carried the same
VERSION line, so the version leg was passing on coincidence, not on correctness.
Lesson for the next phase: a parity leg that compares two processes must pin its
inputs to the SAME tree the other process reads, never to "where this test lives"
— otherwise the test only fails when someone happens to bump a file.


## 2026-12-27 — E.1/E.2 live, and the write-route ledger that sizes the rest

E.1 (`POST /api/card-order`, `POST /api/chat-order`) and E.2 (the eight per-card
writes: `config`, `settings`, `vram`, `max-model-len`, `kv-cache`, `cpu-offload`,
`strata-params`, `reset-params`) are deployed on `:3000`: the unit was restarted
onto the E.2 build at 19:17 and `/.shell/info` now reads `A.1 + D.1-E.2` with 29
manifest entries. `rust-live.sh verify` is green except the pre-existing
`serve shape, loopback peer` row (the front-door Host question — owner's go
needed, not touched here). Full local suite on the E.2 tree: 1029 passed,
108 skipped.

`docs/route_ledger.md` (generated by `tools/gen_route_ledger.py` from app.py's own
`@app.route` decorators plus the router registrations in
`crates/manager-server/src/lib.rs`) now states, for all 135 non-GET routes, who
answers: **11 in the shell, 124 relayed** — 19 process-control, 48 installer, 57
small config writes.

The finding that changes the endgame: process control is not "unfinished", it is
coupled to state the backend owns. `stop_service` (app.py:4438) writes the
backend's in-memory `WATCHDOG` table so a requested stop is not read as a crash,
and calls `_stop_harness` (chat-harness registry), `_totals_flush_now` (totals
ledger — the shell only replays it, D.10) and `_litellm_routes_may_have_changed`
(gateway routes). `start_service` (app.py:4110, 325 ln) opens with a 15-function
guard closure (stale-container clearing, port-holder analysis, docker claims,
Radiance card settling, llama.cpp context guards, concurrent-load warnings) and
the backend's `_watchdog_tick` (app.py:4034) restarts any card it sees die. Move
the buttons without the watchdog and every shell-initiated stop is restarted by
the backend: two supervisors on the same cards. Installers are the same shape
(subprocess jobs + a progress table the UI polls).

So the port's line is explicit now: **every read and every file write in the
shell; processes in the backend.** The remaining portable work is the 57 small
config/JSON writes, in batches the size of E.1/E.2; `tools/write_route_triage.py`
ranks them by what the handler's closure touches (first filter, not a verdict —
`/api/models/scan` and `/api/installer/vllm` read as "pure" because their
subprocess work sits behind names the tagger does not know).

## 2026-12-27 — E.3: the settings save, and one writer assumption corrected

`POST /api/settings` (app.py:13839) is now the shell's (`settings_write.rs`), so
the settings card saves with the backend stopped. Live: `rust-port` = `4d029a6`,
`:3000` rebuilt onto it, `rust-live.sh verify` PASS, and a real POST against the
live box left `dashboard-settings.json` byte-identical (sha256 `e885de48…` before
and after) — the proof that the Rust write reproduces Python's file shape.

The part worth remembering: `config_write`'s JSON dumper and atomic writer were
hard-coded to `indent=4, ensure_ascii=False`, which is exactly right for
`services.json`, `card_order.json` and `chat_order.json` (app.py:1429/1481/1537)
and **wrong** for `dashboard-settings.json`, which app.py dumps with `indent=2`
and `ensure_ascii=True` (app.py:13830). Both now take the two options per call
site. A unit test pins the settings bytes to real CPython output — including the
surrogate-pair escaping of astral characters — and caught a first attempt that
escaped plain ASCII as `\u006d\u006f…`: still valid JSON, still a completely
different file. Rule: when porting a writer, read the **call site's** dump
options, not the writer's defaults.

Two deliberate deviations, both so the shell never leaves a worse file than
Python's: a non-finite `cost_per_kwh` gets the ordinary 400 instead of writing
bare `NaN` (json.dump emits it; no other JSON reader accepts it), and a settings
file already holding `NaN`/`Infinity` relays rather than being re-read as `{}` —
which is app.py's own fallback and here would have deleted settings the shell
cannot see.

Also: the generated write-route classification moved to
`docs/write_classes.json` (it had landed in the repo root). Ledger after E.3:
135 non-GET routes, **SHELL 12 / RELAY 123**.

## 2026-12-27 — E.4: the wall's own writes, and the key the gate was reading

The three password routes are now the shell's (`auth_write.rs`):
`POST /api/auth/set-token`, `POST /api/auth/clear-token`,
`POST /api/auth/wall-local`. The shell had been *reading* both stores for its
gate since D.13 (`wall::net_key_active`, `wall::wall_local_browser`) and serving
the GET sides (`/api/auth/status`, `/api/phone-access`), so the Networking card
could tell you a password existed and then fail to set one whenever the backend
was down — the exact state a degraded shell exists for.

Found while wiring it: `net_key_active` looked for the JSON key **`hash`**, but
app.py's `_auth_set` (app.py:88) has always written **`token_hash`**. The shell
therefore believed no password existed while a real one sat in the file — and
that flag picks the denial *message*, so a locked-out phone got "this Manager has
no network password set" next to a Manager that does. The bug was invisible
because verification itself goes through the backend's gate, which reads the
right key. A test now writes through the writer and reads through the gate
(`the_store_key_the_gate_reads_is_the_key_this_writes`), so the two halves cannot
drift apart again; `wall::auth_json_path()` is the single place that path is
decided, with the usual `LLM_MANAGER_AUTH_FILE` override for tests.

`auth.json` is the first file in this port that a *foreign* process must read
byte-for-byte: the backend hashes the incoming password and compares it to what
this file holds. So `sha256.rs` is a from-definition SHA-256 (no new dependency)
pinned to CPython's `hashlib` on seven vectors — empty, ASCII, 55/56/64-byte
block boundaries, 119-byte two-block, unicode — and the acceptance test asserts
the stored digest equals `hashlib.sha256(token)`. The file shape is
`json.dumps(...)` **with no indent**, which is the third dump style in this repo
(services 4/sort, settings 2/no-sort, auth flat/no-sort) — `py_dump_flat` now
covers it. `security.env` follows `_read_security_env`/`_write_security_env`
exactly, including the quirk that a rewrite drops comments and bare lines
because the parser never saw them, and it writes through the same
`<name>.tmp` + `chmod 600` + rename dance.

Deliberate deviations, both recorded in the module header: the shell can set
`MANAGER_WALL_LOCAL_BROWSER` in *its own* environment but cannot reach the
backend's, which loads that file through `EnvironmentFile=` — so the switch lands
on this process at once and on the backend at its next start (the wall that is
actually felt is the one on the dashboard port, which is this process). And a
write error returns the port's usual JSON 500 where Flask would have emitted its
HTML error page; the status is what any client branches on.

The `wall-local` test also pins the line app.py draws (app.py:367): with the
switch on, a local **browser** — `Sec-Fetch-Mode` is what makes a caller
tellable — is stopped, a local script is not.

Ledger after E.4: 135 non-GET routes, **SHELL 15 / RELAY 120**.

## 2026-12-27 — E.5: the two hot polls stop going through Python

D.6 and D.9 built `/api/gpu` and `/api/system` as the *dead-backend* answer:
relay while Flask listens, read sysfs only when nothing is listening. Measured
on this box, that relay is the most expensive thing the dashboard does
(`tools/hot_poll_probe.py`): the stat bar and GPU panel poll every ~2 s and each
poll cost the Python backend **4.17 ms** of CPU for `/api/gpu` and **1.83 ms**
for `/api/system` to build arrays of numbers the kernel already exposes as files.
Both routes are now answered by the shell on every request; they relay only
where the shell cannot produce the numbers (no amdgpu sysfs entries, or a
non-Linux box — the same condition app.py itself falls back on).

The one thing the shell could not produce was the card *name*: Python asks
`rocm-smi --showproductname --json` and reads `Card Series` (app.py:735), so the
fallback used to say `AMD GPU 0` where the panel used to say
`AMD Radeon AI PRO R9700`. The shell now pays that call the same way app.py does
— resolved through `_rocm_smi`'s PATH dance because a systemd user service has no
`/opt/rocm/bin`, once an hour because names change only at reboot, off the async
workers via `spawn_blocking` because the call costs ~0.3 s. The keying quirk is
pinned by test: Python keys by the *position* the UI sees (`card{idx}`), not the
sysfs `cardN`, so on a box whose only card is `card1`, rocm's `card0` entry is
what names it.

Deliberately NOT promoted: `GET /api/services`. Measured parity showed the
shell's local version carries `"watchdog": null` where the backend has a dict —
`_watchdog_view` (app.py:8354 `WATCHDOG`) is supervisor state in the backend's
memory (restart timestamps, gave-up flags), not something on disk. The card
would lose its crash history to save 0.67 ms, so services stays relay-first.

Also measured, not guessed: after promotion the backend still pays one
`/api/authorize` probe per gated local answer (the gate is not cached — caching
an auth decision is a new kind of bug), so the saving is the payload build, not
the whole request. Deviation kept knowingly: `/api/system`'s `boot_time` is the
kernel's btime here, while app.py reports `BOOT_TIME = time.time()` taken at
backend start (app.py:8077) — so the shell's uptime is ~8 s longer than the
Python one was, and is the one that matches what the machine actually did.

## 2026-12-28 — E.6: the Model Card and alert card saves, and a suite that had gone red

Three more writers cross (`model_write.rs`, `alerts_write.rs`):
`POST /api/models/map/ignore`, `POST /api/models/scan-roots`,
`POST /api/alerts`. All three are flat-file saves the dashboard makes from a
card that already renders from shell-served GETs, so the degraded box could
show a model ignore list and then fail to add to it.

The batch's point is that "small config write" is never one shape:

- `model-ignore.json` dumps `json.dumps(..., indent=2)` **with no trailing
  newline**, and the write path starts with `set(...)` — a file whose `ignored`
  key holds a *string* would scatter it into single characters, and a top-level
  list crashes app.py uncaught (500 HTML); the port answers empty-set where
  Python dies, the usual JSON-500-class deviation.
- `platform.json` is `indent=4` and `load_platform_config` has a **write
  side effect before validation**: a scan-roots POST that is rejected ("not a
  discovered drive mount") still leaves a created-with-defaults file behind.
  The port reproduces that ordering, and `discovered_drive_roots` reproduces
  app.py's comparison bug — the tie-breaker at equal path length compares the
  new mount's raw *bytes* against the stored `size_gb` (GB), so the *later*
  mount always wins; byte-parity means copying the bug, not fixing it.
- `alerts.json` is `indent=2` **plus** a trailing newline and mode 0600 — and
  its route is not purely config: `test`/`clear_history` reach the in-process
  watchdog, so those bodies relay **whole**, never half-applied. The E.6 test
  pins exactly that: with no backend, a `{"test": true}` POST must fail as a
  relay AND leave no `alerts.json` at all.

`strip()` trims whitespace only — `/data/models/private/` keeps its trailing
slash in the ignore set. Pinned because the natural Rust port (`trim_end_matches('/')`)
would not.

Found while running the full suite for this batch: **two GPU parity tests have
been red since 4d0cdc8 (E.5)** — they still asserted the pre-E.5 contract
(`_gpu_names_cached` stubbed to {}, "the shell does not run rocm-smi", a stub
backend's 418 expected to come back from `/api/gpu`). The suite had not been
run whole since that commit. Both now encode E.5's actual rule: the name chain
is lifted from app.py by AST like the rest of the GPU oracle (both sides pay
the rocm-smi call, names stable since reboot), and the relay test became
`test_answered_locally_even_while_the_backend_answers`, asserting the stub is
*not* seen. Green at HEAD before this batch's deploy.

Ledger after E.6: 135 non-GET routes, **SHELL 18 / RELAY 117** — 19
process-control, 48 installer, 54 small config writes left.

## 2026-12-28 — E.7: the compaction card's writers — the CLI-subprocess class

Two more writers cross (`hermes_write.rs`): `POST /api/frontends/compaction`
and `POST /api/hermes/profiles/vcc`. A new class: neither touches a JSON
file the shell owns — they orchestrate the `hermes` **CLI as a subprocess**
plus one plugin-tree copy. The ported code pays the same argv, the same
order, and the same env, so the config.yaml on disk is written by the same
CLI either way and only the orchestration is what must be byte-faithful.

The parity tests for this class pin the CALL LOG, not file bytes: a bash
stub logs every invocation (argv + whether HERMES_HOME was pinned/popped),
and the expected lines are transcribed from frontends.py / installer.py.
That caught two traps worth remembering:

- **Two different root/CLI resolutions that must NOT be unified.**
  frontends.py pins `HERMES_ROOT = expanduser('~/.hermes')` (HOME only,
  HERMES_HOME ignored) and `HERMES_BIN = $HERMES_BIN or <root>/hermes-agent/
  .hermes/bin/hermes` — a FIXED path with no existence check. installer.py
  resolves `hermes_root()` with HERMES_HOME winning and finds the CLI via
  `which('hermes')` + fallback candidates. The env families differ too:
  frontends POPS HERMES_HOME for 'default'; the vcc path PINS the profile
  home (active_profile for ''). The fixture initially set only HERMES_BIN
  and the tests ran the REAL CLI — the installer family ignores HERMES_BIN.
- **apply_all filters dots, the dir list does not.** `F.hermes_profiles()`
  lists every dir under profiles() including dot-dirs; the route's
  apply_all drops them (`if not p.startswith('.')`). One profile too many
  made `success` flip false — the filter belongs to the route.

`float(threshold)` raises BEFORE the first CLI call, so an unconvertible
value means ZERO writes; the port answers the per-profile error instead of
a 500 (the standing JSON-instead-of-HTML deviation) and the test pins that
the CLI log stays empty. Mixed `targets` relay WHOLE: the shell ports only
hermes/vcc and a half-applied `aider` list is exactly what one-writer is
for. The platform.json `vcc_auto_engine` write keeps Python's insertion
order (serde_json `preserve_order` — BTreeMap would have sorted keys and
broken byte parity with a file that scan-roots wrote first), `indent=4`,
no trailing newline, and the outer `except OSError: pass` semantics:
FileNotFoundError/JSONDecodeError start from `{}`, any OTHER read error
skips the policy write silently.
`_HPROF_CACHE` invalidation needs no port: the shell's profile table is
fingerprint-keyed on the exact files these writes touch.

Ledger after E.7: 135 non-GET routes, **SHELL 20 / RELAY 115** — the
remainder is process control (19), installer jobs (48), and the small
config writes that own backend-side state (gateway/LiteLLM minting,
totals archives, peers, updater).

## 2026-12-28 — E.8: the Hermes controls + the GPU picker — portable writes run out

Five more writers cross, finishing the non-installer writes that hold no
backend-process state: `hermes_cli_write.rs` (POST `/api/theme/hermes` set,
`/api/hermes/profiles/remove`, `/api/hermes/context`, `/api/hermes/switch`)
and `service_cfg::gpus` (POST `/api/service/<key>/gpus`).

The four Hermes routes are the E.7 CLI-subprocess class taken to its edge
cases — a CLI that CANNOT spawn or that TIMES OUT raises in Python, and its
`str()` lands in the JSON body. The port reproduces both texts byte for byte
(`[Errno 2] No such file or directory: 'hermes'`, `Command '['hermes',
'config', 'get', 'x']' timed out after 10 seconds`, CPython repr quoting
included), which also means the shell must KILL a timed-out child exactly
like `subprocess.run(timeout=)` does — leaving it running would keep the
config.yaml write alive after the response.

Grounding caught four details the summaries gloss over:

- **`switch_hermes_port` restart failure answers 200, not 502** — the route
  has no status argument, and its `err = result.stderr` is RAW on POSIX
  (stripped on the Windows branch). The context route's `except Exception`
  answers `str(e)` at 200 too, with `f'...{result.stderr}'` unstripped.
- **set_theme_hermes prints the reject name with `%r`** — a name with `'`
  and no `"` flips to double quotes. `py_repr_str` reproduces CPython's
  quote choice, not just its escapes.
- **remove ignores the CLI's exit code** — only a spawn/timeout exception
  answers early; rc != 0 falls through to the still-on-disk check, which is
  what the stub-CLI test pins (exit 0 without deleting → 500 'still on
  disk'). Python's guard order (`not name or '/' in name or name ==
  'default'` …) runs BEFORE `safe_token`, and the profile home is
  confined by `_path_safe` resolve — the port keeps both, answering 400 for
  a hostile token where Python raises a 500 (recorded deviation).
- **`/gpus` reads `SERVICES[key].get('loader')` WITHOUT the `or 'vllm'`**
  default its neighbours use, and it answers `tp` as a STRING — 'auto' for
  one card, `str(N)` otherwise, clamped `min(int(tp), len(gpus))`. Strata's
  `_strata_gpu_order` reorders biggest-VRAM-first from `get_gpu_info`; the
  shell reads its own amdgpu sysfs scan (same source as GET /api/gpu) and
  where that yields no cards the WHOLE request relays, so a vendor the
  shell cannot probe never gets a guessed order or a wrongly-gated
  'tensor'. The test fixture reverses card sizes specifically to prove the
  reorder is not a sorted-set coincidence.

`systemctl --user restart hermes-gateway` is real in the fixture host's
session, so the E.8 fixture puts a stub `systemctl` first on PATH — same
lesson as E.7's stub-CLI-on-PATH, one class over: any PATH-resolved binary
a route may run must be stubbed, not just the ones named in the test.

Ledger after E.8: 135 non-GET routes, **SHELL 25 / RELAY 110**. What is
left is what should stay relay: process control (start/stop/restart,
installer jobs, updater, stop_all), gateway/LiteLLM minting, peers, phone
access (mutates the backend's MANAGER_TOKEN global + restarts two
services), totals archives (owns the backend's in-process ledger), and
scans that own backend-side job state. There is no portable-write left in
that list — the file/CLI/config surface is now the shell's.

## Phase E.9 — the Basalt card (basalt_tools port)

Re-scoping after E.8: the remaining RELAY list is NOT portable writes —
every candidate leans on a Python module or backend-memory state. The
triage's "pure" tag (shallow AST) proved misleading: e.g. `stop` also
hooks the watchdog's in-memory `stop_ts` (stop it from the shell and the
backend's watchdog restarts the model as a "crash"), the gallery routes
own an in-process scan index, and the installer family owns job state.
Those are subsystem ports (phase F), not route ports. One real module IS
route-complete without backend state, so E.9 ports it: **basalt_tools**.

Answered now: GET+POST `/api/basalt/options`, GET `/api/basalt/bench/results`,
POST `/api/basalt/bench/apply`, POST `/api/basalt/opencode` (Windows-only;
the non-Windows 400 branch is answered outright). The bench RUN
(`/api/basalt/bench`) stays relayed — it spawns basalt-bench through
installer's job engine.

Grounding copies, all drift-guarded by tests/test_shell_parity_phase_e9.py:
`MEDIA_BACKENDS['basalt']` (dir/port), the four-row `MEDIA_MODELS['basalt']`
catalog (slug -> files[-1][2] compared live against installer.py's AST),
and the OPTION_SCHEMA echoed in the GET — the expected bytes in that test
come from importing basalt_tools.py itself, so the Rust copy can't drift.

Parity decisions worth remembering:
- `clean_options` semantics pin the weird corners: `int(2.9)` truncates,
  `str(True)`='True' can never satisfy a select, `None`/`''` are dropped,
  and range errors read `key: must be MIN..MAX` (not the offending value —
  the first unit-test run caught my wrong expectation there).
- The options store is written `json.dumps(data, indent=2)` — ensure_ascii
  default TRUE, no trailing newline, insertion order (NOT sorted): that's
  `config_write::py_dump_opts(data, 2, true)`, and the test compares the
  at-rest file text, not just the response.
- `bench_dir()` mkdirs ~/logs/basalt-bench as a side effect of the LIST
  (Python's does) — ported, because the next Python write assumes it exists.
- Two Python crash paths (non-object result file; `rec['model']` KeyError)
  answer 404 'unknown benchmark run' in the shell — documented JSON-only
  deviations, same class as every earlier phase.
- `register_opencode` stages `py_dump_opts(data, 2, false)` — ensure_ascii
  FALSE there, the opposite of the options store, easy to flip by accident.

Fixture lesson from this phase: the test imported basalt_tools to build the
expected schema, but `platform_compat` isn't importable from tests/ until
REPO goes on sys.path — cheap to hit, cheap to fix, now standard in any
test that imports a repo module rather than AST-reading it.

Ledger after E.9: 135 non-GET routes, **SHELL 28 / RELAY 107**. Remaining
relay = subsystem classes in honest order: F = media_gallery index, peers,
totals ledger, watchdog (each needs a Python-side switch-off so two owners
never run), then G = installer jobs + start/stop/restart + updater, then
H = relay-optional packaging (AppImage/exe-only). The Basalt trio was the
last route group portable without touching two-sided state.

## Phase F.1 — the totals ledger, flag-gated (MANAGER_LEDGER_OWNER=shell)

The first slice of the two-owner phase. F.1a (commit 19b3a53) put the
off-switch in app.py: with the flag set, the backend's power/totals pollers
skip their ledger writes. F.1 puts the whole ledger in the shell:

- `totals_ledger.rs` loads totals.json + power_usage.json into RAM exactly
  like `_load_totals`/`_load_power_state` (setdefault semantics, backfilled
  `cached`, zero-defaults for comfyui/mb including the `seen` maps), flushes
  on the same 5-minute dirty rule, and writes both files with
  `json.dump(..., indent=2)` semantics — serde runs with `preserve_order`,
  so at-rest file text matches Python's byte for byte.
- GET /api/totals replays `get_totals`' payload; POST /api/totals/reset and
  DELETE /api/totals/archives[/<i>] answer through `wall::serve_local_write_choice`
  (gate before disk), and the GET through `serve_local_gated` (same front
  door as every other shell-local data route). GET /api/totals was a D.10
  stale-replay route; with the flag OFF it still is — `handle_get` hands the
  request to `stale::handle_relay_or_stale` untouched.
- Reset copies the Python exactly: snapshot pair via copy2 semantics into
  `backups/<stem>-<stamp>.json` (content + source mtime), prune to the 20
  oldest-exempt rule (the `startswith('stack-')` guard is a Python no-op —
  names start `totals.json.` — ported as the same no-op), archive entry with
  `ci/cv/ca` = comfyui+mb sums, `wh` round(,2), `aw` = round(active), power
  banks zeroed (`prev_running` back to int 0).
- `active_work_seconds` gates `live_secs` on services.json keys exactly like
  Python gates on SERVICES (banked_secs always counts).

Grounding caught real drift before it shipped: the payload first ported from
the relay-era sample was wrong against app.py itself — no `success`,
no `total_tokens`, `cache_hit_pct` 0.0 where Python says None, archives
remapped with keys the response never has (`cached`/`ica`/`aw`), and the
per-ACTIVE averages dividing seconds as if they were days. Rewritten from
app.py:13603-13706 and pinned by tests/test_shell_parity_phase_f1.py: the
GET is byte-exact, reset checks response + file + backups (mtimes pinned via
os.utime) + zeroing, and an owner-off control proves the flag really is the
only switch (no flag => 502 relay like every non-owned route, no files
touched).

Honest state with the flag ON: routes are live, and as of F.1b the shell
ACCUMULATES too (see below) — before F.1b, enabling the flag froze the
ledger rather than migrating its growth. The live :3000 unit still does not
set the flag, so production is unchanged; a full cutover also needs the
backend off-switch in the live Python repo, then the flag on both sides.

## Phase F.1b — the shell accumulator (poller.rs)

The 5-s background poller from app.py's `_totals_background_poller` now runs
in the shell when the flag is on: fetch each service's /power (transport
error -> skip, never bank on a relay failure — Python had no such failure),
loader-branch per service (vllm/llamacpp/vllm-rs/smxm/chatui tokens, sglang,
lm_studio, openclaw sessions), fold token deltas through the F.1 ledger
primitives, integrate power, bank stopped services, note work, then the
media/comfy tail and the 30-min snapshot (first cycle immediate). Journal
stays change-only ("sampling N running service(s)" on N change). Two
additions to the shutdown path: the graceful handler flushes the RAM ledger
like Python's atexit, and `spawn_if_owner()` wires the loop into the shell
serve path.

Primitives fixed en route: `accumulate_tokens` now returns the output delta
and inherits `cached_new` like Python (F.1's version reset it), and three
helpers (note_work/bank_stopped/integrate_power family) became crate-visible.

Parity: `tests/test_shell_parity_phase_f1b.py` runs the real binary against
a scripted fake backend (three service classes: folding vllm, running-then-
stopped vllm, unbranched ollama) and asserts exact token totals (first-poll
baseline semantics), live/banked power cards, first-cycle snapshot pair,
change-only journal lines, and the SIGTERM flush. A control run without the
flag proves the poller never starts. F.1's reset test was updated: the
first-cycle snapshot pair is now an expected extra under backups/.

Ledger after F.1: 135 non-GET routes, **SHELL 31 / RELAY 104** (F.1b adds
no routes — it adds the loop that grows the data those routes serve).

## Phase F.1c — LIVE LEDGER CUTOVER (2026-12-28 08:29 MST)

The flag went on for real. Steps, in the order that keeps exactly one
writer at every instant:

1. `git cherry-pick 19b3a53` into the LIVE Python repo (`main` @ 49467c0 =
   0.5.634) — landed clean as `d039c2b`, pushed to GitHub main (a Python
   commit on the Python line; not the rust cut-over).
2. `MANAGER_LEDGER_OWNER=shell` appended to `/home/j/LLM-Manager/config/
   security.env` (mode 0600 kept; both units load it via EnvironmentFile=).
3. Restart `vllm-manager-backend` FIRST (its atexit flush lands the final
   Python-era write, then it prints "ledger: ... poller not started" and
   acts as data source only), then `llm-manager-rust` (poller starts).

Verified on real data: power card kept the SAME session_start_ts across the
handoff (no restart detection), live_secs/wh continued from Python values,
all 12 service cards intact; totals.json grew from the Python atexit value
(445.6M -> 446.1M at takeover), shell's first change-flush at +2s
(LAST_FLUSH=0.0 — Python's own startup semantics), next flush exactly
+300 s, `GET /api/totals` last_updated equals the shell's flush stamp and
carries no D.10 stale header — the answer is the shell's, not a replay.

ROLLBACK = remove the flag line from security.env and restart BOTH units:
Python cold-loads the current files and resumes writing; the shell's
poller goes dormant again. No file surgery needed either direction.

## Phase F.1d — poller media tails (ComfyUI history + media backends)

The last two riders of Python's 5-s `_totals_poll_once` now run in the
shell (flag ON, Linux only — `cfg(unix)` + the machine_probeable gate):

- media_track.rs: ComfyUI server DISCOVERY exactly like app.py —
  /proc/net/tcp{,6} LISTEN inodes matched against /proc/<pid>/fd of every
  cmdline matching `_comfyui_cmdline_match`; fallback process scan ->
  default port 8188. GET /api/history?max_items=200 per server (5 s).
- media_track.rs: media-backend installed-detection + output walk
  (installer.detect_media_backend fs tells + media_output_stats: 10 s
  cache, <=8-deep skip-listed walk, per-slug `_proc_started` baseline from
  /proc start times, tell_matches ported exactly incl. multi-word tells
  and _argv_has_named_arg).
- totals_ledger.rs: track_comfyui (pid-seen diff, first-sighting baseline,
  video-flag/ext buckets, 4096 seen cap) and track_mb (per-slug prev diff,
  monotonic counters) — the ledger halves of both folds.
- litellm detection shares the backend's cli_versions.json 'proxy' memo
  (MANAGER_REPO_DIR resolves the repo); 'versions' entries are never
  touched by the shell's memo write.
- Tables from tools/gen_media_backends.py (ast-extract of the installer
  literals) -> media_backends_gen.rs. Re-run the generator after any
  installer table change.

Windows: both tails stay compiled-out; on a Windows install the backend
keeps owning the whole ledger (the flag is only ever set on Linux).

Parity: tests/test_shell_parity_phase_f1c.py — REAL fake-ComfyUI process
(discovered via its own LISTEN socket), exec -a fake 'koboldcpp' process
baseline, fake HOME with koboldcpp+llamafile installed, two.png mid-window
diff through the 10-s cache, and a restart leg proving both seen maps
reload (no recount). F.1's strict mb.seen equality now pins HOME so the
box's real localai/litellm installs can't join the seeded ledger.

## Packaging default for the ledger flag (H groundwork)

The cutover flag is no longer a hand-edit in shipped flows:
- AppImage (scripts/appimage/AppRun) ensure_ledger_owner_default:
  MANAGER_SHELL=1 + own backend => MANAGER_LEDGER_OWNER=shell exported
  for nohup children AND written (marked, 0600 atomic) into the payload
  security.env both units EnvironmentFile. Explicit user values always
  win; shell mode off retires only the marked pair (a flagged backend
  with no shell would freeze the ledger); attach mode never touches it.
- rust-live.sh on/off set/drop the same flag in the LIVE security.env and
  restart the backend only when the file changed (its poller is what the
  flag silences; a gratuitous restart could interrupt an install job).
  off drops even an unmarked hand-set flag — that IS the F.1c rollback.
Tests: test_appimage_ledger_default.py, test_rust_live_ledger_flag.py
(extract-the-function-and-run, no live units touched).

## Phase P0/P1: peers ownership (2026-12-28)

Peers splits like the ledger: MANAGER_PEERS_OWNER=shell gates BOTH sides.
- P0 (5ce29de2, pushed to main; cherry-picked 33303aed here): app.py boot
  wiring + phone_access_set respect the flag — Python's announce/browse/
  poller stand down, its /api/peers* handlers stay (they answer nothing;
  the shell answers first at :3000). Contract test: test_peers_owner_gate.py.
- P1 (f3588478): crates/manager-server/src/peers.rs — the store
  (config/peers.json, json.dumps sorted-by-id indent=1 0600 tmp+rename),
  instance.id, pairing URL parse (urlsplit/parse_qs shapes), the urllib
  failure taxonomy (_http code / _err reason[:120]), pair/add/retry/forget,
  the snapshot (token/fails never leave the box; sorted
  (state != paired, name)), and the 5-s poller (paired: services 5 s,
  hello 30 s; others probed every 20 s; fails>=3 => unreachable). The
  shared token is re-read from security.env each tick — Python's
  configure(token=...) had no shell equivalent, polling the file matches.
- Live state (updated 2026-12-28): flag SET in live security.env —
  peers is fully Rust (store, poller, mDNS). Verified both sides' boot
  logs, /api/peers mdns:true, and a zeroconf browser seeing exactly one
  announce (server llm-<id>.local., TXT id/name/ver/api_port, api_port
  9000). The SERVING pair (/api/peer/hello, /api/peer/services) stays
  backend-side by design: probes land on the API port with that
  process's live identity, and both processes read the same
  instance.id file, so identity cannot fork.

Phase P2: mDNS in the shell (2026-12-28, 53cc0951 on rust-port)
- crates/manager-server/src/peers.rs: mdns-sd daemon = python's
  zeroconf singleton: one announce+browse per process, re-armed by the
  poller when HOST flips to 0.0.0.0, taken down when it flips away
  (browse stop + cache expiry -> 'found' rows drop, manual/paired stay).
- net_status::lan_ip() (route-probe src, cached 30 s) mirrors peers.py's
  _lan_ip; /api/peers gained 'mdns' (peers.py's _zc is not None),
  .shell/info gained 'mdns' (app.py's is_running stand-in).
- CRITICAL: the announcement hostname must be llm-<id>.local. (what
  zeroconf defaults server= to). Two instances announcing the same
  hostname on one LAN silently kill each other's registration —
  mdns-sd's proactive probing drops the duplicate and register() still
  returns Ok. That bug cost a whole debug session: the symptom is
  browse works, announce is invisible to everyone.
- Tests: tests/test_shell_parity_phase_p2.py (Linux-only): two flag-on
  shells discover each other (never themselves, state 'found',
  api_base = LAN ip + api_port), a paired peer that re-appears keeps
  name/token and only re-aims api_base, HOST flip-off tears mdns down
  and prunes found rows, and the interop driver imports the REAL
  peers.py with zeroconf in the backend venv and proves both
  directions: zeroconf sees the mdns-sd announce and vice versa.
- Live units: vllm-manager-backend + llm-manager-rust restarted; the
  shell's store lives at LLM_MANAGER_CONFIG_DIR (/home/j/.local/share/
  llm-manager/config/peers.json), not the backend's config dir — the
  two share security.env, not the store path.

Parity: tests/test_shell_parity_phase_p1.py — fake backend serves the
SERVING pair + a byte-exact /api/peers relay stand-in: flag-off relay is
byte-identical AND peers.json untouched; flag-on store CRUD pins file
bytes (indent=1, insertion-order keys, 0600), retry flips found->paired,
403 flips ->needs_pairing, the 5-s poller tick probes a stale found peer,
and pairing at your own instance.id is refused.

## Phase G.1 — the SearXNG card cluster (2026-12-28)

First slice of the G epic (launcher/jobs/installer). Chosen because it is
the ONE installer cluster with no in-memory state: installer.py's searxng_*
functions touch only the docker CLI, ~/.llm-manager/searxng, and one cache
file. So unlike F/P, no stand-down flag: the shell answers outright and
Python keeps its route (both would write the same settings.yml; nobody
compares that file's bytes).

- Routes now answered by the shell:
    POST /api/installer/searxng/toggle
    GET  /api/installer/searxng/engines
    POST /api/installer/searxng/engines
  (searxng.rs). /api/installer/status and the JOBS threads stay relayed —
  that's the in-memory half.
- YAML: added serde_yaml 0.9; safe_load+safe_dump(sort_keys=False) mirrors
  as an order-preserving round-trip. Quote style may differ between the
  serializers; every reader re-parses, so only semantics are pinned.
- Parity oracle is installer.py ITSELF: tests/test_shell_parity_phase_g1.py
  imports the clone's installer, points SEARXNG_DIR at the same temp HOME,
  and prepends a fake docker shim to PATH for BOTH processes. Expectations
  are what Python computes, compared as raw bytes; settings.yml writes are
  compared with yaml.safe_load (same keys, same order, same engine rows).
  Guards covered: action whitelist, empty/missing/malformed updates, missing
  settings.yml, and the stopped-container cache fallback (the first read
  seeds engines_cache.json; the panel still works while stopped).
- Live on :3000 today (cargo build --release + llm-manager-rust restart);
  smoke answered the REAL container's engine list (360search first row).
- Remaining G: the installer POST jobs (JOBS threads + /api/installer/status
  sweep), the openviking toggle/autostart (its mode='manager' children are
  supervised by the watchdog — that half is F2 territory), the updater
  apply/rollback POSTs, and the launcher stop/start surfaces.

## Phase G.2 — the updater read-side (2026-12-28)

  GET /api/updater/check           git-shape comparison or release feed
  GET /api/updater/rollback-info   newest pre-update commit != HEAD

updater/mode has been local since Phase D; these two complete the read
side. The apply/rollback POSTs DELIBERATELY STAY RELAYED — they restart
their own process, and "what restarts" is an H question, not a backend one.

- updater.rs mirrors app.py: _git (l.9972, combined output trimmed, spawn
  failure = (false, str(e)) so "git fetch failed: <OSError text>" is a real
  answer), the two-step release fetch (api.github.com can 403 from
  residential IPs, so the auth-free redirect fallback names the tag from
  the final URL), the 6 h in-process cache + ?force, _version_tuple (an
  unparseable tag parses to () and never nags), cap_update_list at 200 +
  the '… N more' trailer, and _rollback_target walking update_history.json
  REVERSED, first sha != HEAD.
- Both gate through serve_local_gated (the pairing wall answers before the
  shell does) and relay when MANAGER_REPO_DIR / LLM_MANAGER_CONFIG_DIR are
  unset — the shell never asserts a version from a directory it can't see.
- Divergences documented in the module header: transport error TEXT inside
  'GitHub is not reachable (…)' is urllib's vs reqwest's (wrapper prefixes
  identical); non-dict history rows make Python raise, the shell skips.
- LIVE pitfall this caught (fixed): the workspace reqwest is
  default-features=false and had NO TLS backend — every prior shell HTTP
  was plain-HTTP peers/poller traffic, so HTTPS had never been exercised,
  and the first live release-shape smoke answered "not reachable" while
  :9000 succeeded. rustls-tls is now enabled ONLY for
  cfg(not(windows)) targets: rustls pulls ring's C build, which cannot
  cross-compile to windows-gnu from this box, and the Windows install has
  no MANAGER_REPO_DIR — check relays there, so the case never arises.
- Tests (test_shell_parity_phase_g2.py): the oracle is the REAL Flask route
  via app.test_client() with REPO_DIR + VERSION_FILE + UPDATE_HISTORY_FILE
  monkeypatched onto a throwaway git fixture (bare origin + checkout +
  side clone). git-shape up-to-date and behind-2 compared BYTE-EXACT,
  rollback-info with and without history byte-exact, release failure shape
  parity vs an unreachable slug (message text is transport-specific).
  Fixture pitfall found the hard way: VERSION_FILE is bound at import time,
  patching REPO_DIR alone makes the oracle answer the CLONE's version.

## Phase G.3a — the installer detection sweep, answered by the shell

- `crates/manager-server/src/inst_probe.rs`: installer.py's whole detection
  surface — 31 probes (`detect_system` … `detect_vcc_profiles`) plus
  `_installer_detect_snapshot`'s concurrency/merge shape and
  `main_gpu_info`'s vendor-chip merge. The probes are READ-ONLY host
  observation (subprocess version calls, path existence, config reads,
  docker CLI) — no writer, no state the launcher also owns — so the shell
  can answer them without any ownership handover.
- The sweep runs one `std::thread::scope` task per probe (Python:
  12-worker ThreadPoolExecutor); first failing task aborts the snapshot, as
  `f.result()` propagates there.
- Surfaced at `GET /.shell/probes/installer-status` — NOT at
  `/api/installer/status`, which stays RELAYED: that route's `jobs` key is
  `installer.JOBS` (backend memory) and its cache is stale-while-revalidate
  over a persisted snapshot; answering it from the shell before the job
  engine moves would drop the job strip from the UI. The probe endpoint
  answers the same 31 keys + the merged `profiles` lists +
  `vcc['service_profiles']`, minus `jobs` — the parity surface.
- Windows arms: path/CLI shapes are ported behind `cfg!` guards; the
  Windows-only version-stamp readers stay backend-side until the Windows
  parity pass. This machine's Linux behaviour is what the tests pin.
- Tests (test_shell_parity_phase_g3a.py): host observation cannot be
  byte-parity, so the test derives its own exemption set — the Python
  oracle's sweep runs TWICE, every dotted path that drifts between the two
  Python runs is volatile, and the Rust sweep must match the second Python
  run everywhere else (keys, types, values). Plus a shape test (31 keys,
  merges folded, no `jobs`).

## G.3b design (decided 2026-12-30): fetch the jobs key, do NOT move the engine

The earlier note here said the job engine had to move with the route ("a
shell-answered status over backend-owned jobs is a split brain"). Wrong frame:
install jobs ARE process control (subprocess threads + a progress table the UI
polls), and the standing line is processes stay backend-side. A split brain
needs two writers; `installer.JOBS` keeps exactly one (the backend). So G.3b
flips ONLY the read: the shell answers GET /api/installer/status from its own
G.3a probe sweep and fetches `jobs` per call from the backend's new
`GET /api/installer/jobs` (prep commit eebb253 in the Python repo — same
`dict(job, id=jid)` shape the status route embeds, memory-only read).
Consequences the shell must reproduce:
1. the cache key includes `len(jobs)` and `max(finished_at)`, so job churn
   busts the cache exactly as it does backend-side;
2. the 30 s TTL + stale-while-revalidate + single-flight refresh set;
3. the persisted default-key snapshot at `<repo>/config/
   installer_status_snapshot.json` (REPO-relative, not CONFIG_DIR; raw
   `json.dumps` defaults, `{'key': first-7-of-key, 'data': ...}`, seeds the
   cache EXPIRED so a cold shell answers icons instantly and refreshes in
   the background);
4. if the backend is unreachable the shell answers probes + `jobs: []` —
   an arm Python physically cannot serve (the route dies with its process),
   documented as an improvement, not a parity case.
`windows_kinds`: the Windows shell relays the WHOLE route (no MANAGER_REPO_DIR
arm, same rule as the updater), so WIN_INSTALLER_KINDS stays Python-only.
Still openviking/G.4-family afterwards: the openviking toggle cluster
(`openviking_mode` writes, autostart units, profile installer cards) — POST
state, not observation — plus launcher stop + watchdog (F2).

G.3b DONE (2026-12-31): crates/manager-server/src/inst_status.rs answers
GET /api/installer/status — the G.3a sweep (shared inst_probe) + TTL/
stale-while-revalidate/single-flight + jobs-aware key + the snapshot
seed/save, fetch_jobs relaying GET /api/installer/jobs per call (Err => []).
Parity: tests/test_shell_parity_phase_g3b.py (oracle = the Flask ROUTE, a
fake backend for /api/authorize + /api/installer/jobs so jobs assert
exactly; cache byte-identity; snapshot bytes json.dumps-identical; cold
seed replays; backend-down => jobs=[]). Two fixes found on the way:
(a) G.3a had broken the Windows gate (inst_probe imported cfg(unix)
media_backends_gen; which()/disk-free arms needed cfg_attr) — gates green
again, and (b) the g3a/g3b suites now delenv HERMES_HOME/OPENCODE_CONFIG:
an agent session exports HERMES_HOME, which moved the oracle's
hermes_root() into the profile tree and faked three probe mismatches.
Unit tests: 4 in inst_status (jobs-meta/max/running, cache prune<=6,
default-key-only persist, py-dump round-trip). Snapshot file now
gitignored in the clone too.

G.4 DONE (2026-12-31): crates/manager-server/src/openviking.rs — the whole
OpenViking cluster under one flag, MANAGER_OPENVIKING_OWNER=shell. Routes
registered only cfg(unix) (Windows relay keeps answering, so the handover
is one-OS-at-a-time like the rest); handlers relay untouched while the flag
is off. Engine port of installer.py l.2173-2600: openviking_toggle (systemd
verbs or manager children by openviking_mode), set_mode (handover both
ways, exact notes strings), autostart (refuses in manager mode with
app.py's exact sentence), the children themselves (ExecStart parsed out of
the unit files via regex, shlex_posix split, process_group(0) so
kill_group/kill_tree own the tree, PYTHONUNBUFFERED, cwd ~/.openviking,
openviking-{name}-child.log append), pid-file adoption
(manager_children.json via py_dump, removed when nothing of ours lives),
the 5-per-1800s restart cap, and the supervise loop (25 s settle + 15 s
ticks, tokio spawn_blocking, stands down when the systemd units go active
under us). app.py's matching off-switch (commit 1c55bd0e cherry-picked
from LIVE): watchdog skips openviking_supervise(), the atexit child-stop
skips, both when the flag says shell. The rust unit is KillMode=process
(packaging template + installed unit) so systemd never kills adopted
children on a shell restart — on_sigterm is the only thing that stops them
(the atexit analog), and only when mode=='manager'. Parity:
tests/test_shell_parity_phase_g4.py — flag-off byte-relay on all three
routes (shim sees nothing); flag-on vs a REAL installer.py oracle in a
subprocess pinned to the fixture HOME (the g3b HERMES_HOME lesson again):
GET mode field-for-field, toggle/autostart systemctl argv captured by a
PATH shim and compared (diff-captured: detect_openviking probes
is-enabled/is-active itself), the manager-mode autostart refusal string,
mode handover notes+owner, pid-file adoption across a full shell restart,
supervise restarting a SIGKILLed child with the exact journal wording,
SIGTERM child-stop, and service-mode SIGTERM touching nothing. Rust unit
tests: 6 (shlex vs the exec shapes, path quoting, py_truthy, the two
early-input rejections, group probes).

G.5 DONE (2026-12-31, shell-side): crates/manager-server/src/comfyui.rs —
POST /api/comfyui/start + /api/comfyui/stop under MANAGER_COMFYUI_OWNER=shell
(same flag pattern as G.4: routes registered only cfg(unix), handlers relay
untouched while the flag is off). The matcher is NOT re-implemented —
media_track.rs (D.10) already mirrors _comfyui_cmdline_match/
_find_comfyui_servers, and one matcher for both the kill side and the status
side is exactly what the docstrings warn about. Engine port of app.py
l.16512-16703: the gpu gate (int | non-empty int list, bools rejected,
sort+dedupe), already-running and port-8188 refusals, tc_security.safe_path
(portable charset regex + textual abspath/expanduser), the under-root
containment (home, /data, /mnt, /media), checkout/venv probes, _comfy_python
(venv interpreter only if it resolves inside the checkout — realpath), the
--cpu flag when no picked index has amd/nvidia behind it (gpu_state sysfs
cards), desktop-paths yaml pick, ComfyUI-Shared dirs, HIP/CUDA_VISIBLE_DEVICES
+ GPU_RESOURCE_CACHE_SIZE env with PYTHONPATH/VIRTUAL_ENV/PYTHONUNBUFFERED
stripped, append-log to ~/logs/comfyui.log, process_group(0) launch (never a
child across shell restarts — the comfyui card's watchdog relaunch stays the
backend's until F2/H), and the psutil-shaped stop: roots + PPid-descendants,
SIGTERM all, 3 s, SIGKILL survivors (zombie = state char after the last ')').
Parity: tests/test_shell_parity_phase_g5.py — flag-off byte-relay; six
refusal bodies byte-identical vs the REAL Flask view (these paths expanduser
at CALL time, so an in-process app.test_client() oracle with HOME monkeypatch
is honest — no subprocess pin needed like g3/g4); the full start→matcher-sees
→stop→matcher-gone flow on a fixture checkout whose .venv/bin/python is a
sleep-script (cmdline keeps 'main.py', so media_track sees it), normalized
(pid-masked) bodies equal across engines; already-running guard parity.
Unit tests: 5 (safe_path accept/reject, abspath vs python semantics, zombie
probe with parenthesized comm, ppid-walk no-cycle, matcher sanity via probe).

F.2 DONE (2026-12-31, both sides): the crash supervisor moves to the shell
under MANAGER_WATCHDOG_OWNER=shell — the same one-flag pattern as G.4/G.5.
Shell side: crates/manager-server/src/watchdog.rs — _watchdog_loop/_watchdog_tick
(25 s settle, 15 s ticks, janitor every 60th tick), the WATCHDOG table
(prev_running/stop_ts/restarts deque(RESTART_MAX+2)/gaveup/wd_restarted/
last_cause), 120 s stop-settle tolerance, 1800 s restart window, cap 5,
_log_cause forensics (64 KiB tail, OOM_PATTERNS, last line <300 chars —
chars not bytes), copytruncate _rotate_log_tail + _log_janitor_scan
(~/logs/*.log + ~/.lmstudio/server-logs/*/*.log, st_blocks*512 on-disk),
the low-disk alert (statvfs f_bavail*f_frsize vs alerts.json disk_min_gb),
restart through loopback POST /api/service/{key}/start (180 s, detached,
prints + restart-{key}/watchdog alerts exactly like _watchdog_restart),
and GET /api/watchdog registered ONLY while the flag is set.
Cross-process stop intent: app.py's Stop/remove/stop_all hooks call
_wd_stop_ts_persist → config/watchdog_stop_ts.json (flag-gated, atomic
tmp+replace); the shell's tick seeds stop_ts from that file every pass, so
a user Stop is never mistaken for a crash. Alert history stays in the
backend (30+ raise sites): the shell raises through the new loopback-only
POST /api/alerts/raise, which runs _send_alert (60 s per-tag cooldown,
history, webhook) and reports sent-ness. /api/services flips LOCAL-first
under the flag (the backend's payload cannot carry our view); the payload
merges per-card 'watchdog' from watchdog::view. Backend side: the
_watchdog_loop thread is replaced by _watchdog_lite_loop under the same
flag — gateway rail keepalive (~60 s) and OpenViking supervision (unless
G.4 moved it) keep their OLD owner; cards, janitor and disk alert do not
run there twice. Windows: module unix-registered only (live Win is relay).
Parity: tests/test_watchdog_owner_flag.py (flag parsing, stop-ts file
written/merged/corrupt-replaced only under the flag, raise route history+
cooldown+webhook-vs-no-webhook+truncation+403-non-loopback, lite-loop
carries no card supervision). Units: 3 (rotate marker+tail keep, OOM cause
+ last-short-line, >300-char line skip). Live: drop-ins on BOTH
llm-manager-rust.service.d and vllm-manager-backend.service.d.

G.6 DONE (2026-12-31, shell-side): the launcher STOP moves to the shell
under MANAGER_LAUNCHER_OWNER=shell — flag pattern as G.4/G.5/F.2, but the
module is UNCONDITIONAL (compiles for windows too; relay-only on Win).
crates/manager-server/src/launcher.rs answers POST /api/service/<key>/stop:
fresh ServicesProbe status (still reads the 1 s proc snapshot — force=True
bypasses the per-card cache, NOT the shared scan: SNAP_TTL==_PROC_SNAP_TTL
==1.0 keeps the freshness race identical in both engines by construction),
docker-wait variant vs the kill loop (any_pid_matching = proc_snapshot_fresh
per iteration, mirroring pc.pids_matching's real per-iteration pgrep),
SIGKILL after the settle, stop_ts mirror written ONLY when the watchdog is
shell-owned (the bug this test caught first pass), script exec with the
exact failure body ({error, message: 'Failed to stop service'}), then the
two loopback bells: POST /api/service/<key>/stop-harness and
POST /api/gateway/routes-changed (new app.py hooks, G-prep, loopback-only
like /api/alerts/raise). restart-hook branch parity for the F.2 watchdog
restarted-card bookkeeping. Parity: tests/test_shell_parity_phase_g6.py
(flag-off relay 501 byte-equal, full stop flow vs a LIVE app.py oracle:
running card stops with harness+routes bells and stop_ts, absent card
byte-equal, failing script byte-equal; spawn_stub settles past the 1 s
snapshot TTL before asserting). tests/test_launcher_hooks.py (both repos).
Still open (at the time): launcher START (closed later the same day -
see the G.7 start section below), media gallery (closed by F.2b below),
docker start surfaces.

## Bug-hunt round 2 (2026-12-31): write-route crash parity + test-env hygiene

Fuzzed every native write route with malformed bodies against the in-process
Flask oracle (tests/test_shell_parity_write_fuzz.py, SEQUENTIAL — oracle and
shell race on the same config files). New parity class found: CPython RAISES
where the shell had learned to answer 400 — Flask answers a 500 envelope, and
statements before the raise already ran (scan-roots re-creates platform.json
before crashing on data["auto"]; alerts writes alerts.json THEN crashes on
data.get when the body is a key-name string). Ported the exact crash points
into config_write::crash_envelope(ty) + typed guards: subscript TypeError vs
.strip AttributeError vs dict.get-on-list AttributeError vs float() ValueError
(string) / TypeError (list/dict). Deliberate documented deviations only where
Python 500s anyway (chat-order ["order"], gpus "x"). Delegated alerts bodies
(test/clear_history) are not fuzzable against a dead fixture backend — the
shell relays those whole by design; E.6 pins the relay path.

Test-env hygiene: unit tests share process env. inst_status's set_var
(MANAGER_REPO_DIR) leaked into config_read's OnceLock-resolved ConfigPaths —
order-dependent 12-test flakes that look like production bugs. Fix:
lib.rs test_env::env_lock() + EnvRestore, shared by every env-touching module
(inst_status, launcher, autostart, auth_write, config_read, settings_write),
and ConfigPaths::from_env resolves ONE shared test_tree() under cfg(test), so
initialization order can no longer change the answer. 212/212 green threaded
and --test-threads=1.

Full-suite mystery (2 fails only when run whole) traced to LEAKED throwaway
shells from failed test iterations still holding test ports and owner flags —
kill leftovers (`ss -ltnp | grep manager`, never pkill the live unit) before
trusting a full-suite red. Suite green after cleanup: see git log below.

Same family, one structural hole left: the F.1 harness dials the fake backend
at EXACTLY port+1, but free_port() only ever proves p is free — a leaked
listener on p+1 makes the next iteration red (owner-off f1b, overnight run).
f1b now picks via free_port_pair(): probe p AND p+1 bindable, retry, never
assume adjacency. Parity suite green 251/251 after the fix.

## Phase G.7 — launcher START answered by the shell (2026-12-31)

Same MANAGER_LAUNCHER_OWNER=shell gate as G.6; launcher.rs now also answers
POST /api/service/<key>/start. Gate: relay when the card has a truthy
`model` field (the regen/loader pipeline is Python-side), or loader is
radiance (settle wait) / unsloth (_capture_studio_launch) — everything else
(plain + llama_cpp script cards) the shell runs: full validation ladder
(port/gpus/tp/gmu/mml/dtype/kv/cpu/parallel with the EXACT get-chains),
claim/concurrent warnings, port-clear chain (container → lmstudio → native),
409 holder report via fresh listen_inodes scan, saveAsDefault rewrite
(merge preserved loader-param keys via the generated loader_schemas_gen
table), vllm model_path branch and start_script branch with the exact
timeout/exception bodies, routes bell on success. gpus_total() moved out of
gpu_state's OnceLock wrapper for the claim guard; helpers reused: posted,
py_int/py_float (typed CPython guards from round 2), crash_envelope,
totals/media writers.

The parity suite (tests/test_shell_parity_phase_g7start.py, oracle = live
app.py start_service via test_client) caught every drift the pre-compaction
mapping had smuggled in: tp range is 1-16 (not 64), gmu keys gpuUtil/
gpu_memory_utilization default 0.97, mml default 102400 + data-level
max_model_len key (chain_get3 — three of five chains were two-level),
kv key is kv_cache default fp8 with a plain (not set-repr) message,
saveAsDefault persists tensor_parallel_size (not tp), and the failure arms
(script fail/timeout/exception, model_path exception) carry NO warnings
key. Also caught first pass: the shell_can_start gate was inverted (it
relayed exactly the owned cards). dtype's set-repr message is hash-order
randomized — the suite compares prefix + sorted tokens; the shell pins the
literal order.

Harness: g6 Shell gains extra_env; both engines neutralize live VRAM
(oracle _gpu_free_gb -> {}, shell MANAGER_DRM_DIR -> empty dir), the
already-running card shares one stub across both passes, foreign-listener
409 compares holder text with pids equalized. Save test compares the
rewritten services.json parsed (python-shaped file vs house writer).
Shell class flag-off relay byte-equal; gated cards byte-equal vs the fake
backend. Unit: start_g7::unit (chain_or/chain_get3/py_int/py_float
semantics incl. '0'-is-truthy). 5/5 unit, 6/6 g7start, g6+g7-stop 5/5
regression, 218/218 lib, Windows cargo check zero-warn. Full parity suite
1162/1162 green after the commit. Live two-engine scratch smoke (2026-12-31):
real Flask :9100 (gateway bell stubbed - the litellm config dir is
machine-global, the scratch must not rewrite the running proxy) + real
manager :3010 with MANAGER_LAUNCHER_OWNER=shell over one shared scratch
config tree: GET /api/services + start ok/fail/missing + stop +
saveAsDefault start = 6/6 byte-identical (pid-normalized), routes bell fired
4/4 on the Flask side with identical reasons, default_params rewritten with
the corrected chain defaults (port 8000, tp 1, gmu 0.97, mml 102400,
dtype auto). Push policy for GitHub (j, 2026-12-31): do NOT cut over main -
main keeps the Python shell; the Rust port lands on its own branch
(name TBD) so both versions stay fetchable.

## F.2b: media gallery under MANAGER_GALLERY_OWNER=shell (2026-12-31)

media_gallery.py (~600 lines, 7 routes) ported to crates/manager-server/src/
gallery.rs; module is #[cfg(unix)] so the Windows target never compiles it
(Windows = relay forever, matching the Python side's _win_recycle-only path
which the shell does not own). Flag pattern as G.4/G.5/F.2: unset flag =
/api/media/gallery* relays untouched; MANAGER_GALLERY_OWNER=shell = shell
answers locally.

Fidelities worth remembering:
- roots: comfy three + EVERY non-llm-kind MEDIA_BACKENDS entry x six probed
  subdirs (kind 'llm' is an EXACT match, so koboldcpp's 'llm/image/story'
  and fugue's 'video/image/audio' stay in) + platform.json media_gallery_dirs;
  dedup by realpath. Table comes from tools/gen_media_backends.py (now also
  emits gallery SUBDIRS + HOME_DIR for every non-llm entry).
- ONE global scan cache (60 s TTL) built before any filtering; route then
  filters app/q/type and sorts, offset/limit AFTER (limit=0 -> 1, capped
  1000, offset<0 -> 0, int('5_0') = 50, int('1e3') = crash envelope).
- thumb/preview keys: sha1(f'{rp}|{int(mt)}|tag')[:20]; a bad 't=' falls
  back to the on-disk mtime, t=nan/inf CRASHES (ValueError/OverflowError
  envelope) because int() of those floats raises OUTSIDE the try.
- file/preview/thumb serve through ServeFile with the REAL request moved in
  (rebuilt empty request silently killed Range support).
- trash = real XDG home trash with .trashinfo + trash_unique renaming;
  message carries the dest path. _TRASH_HOME is an IMPORT-TIME global in
  Python - parity tests must pin it per engine or they trash the real desktop.
- reveal: DISPLAY/wayland cascade, explorer.exe arm never reached on unix;
  the old AttributeError-on-Windows guard bug is documented at the fn.
- startup gc: cache_gc(dir, days) has NO name filter (kills .tmp partials
  too) and the whole loop is one try (first failed remove aborts the rest);
  gallery::start_gc() runs at boot UNCONDITIONALLY (python starts the
  threads regardless of who owns the routes), cfg(unix).
- Middleware bug this phase caught: the next.config cache_control shim
  INSERTED no-cache over every response, stomping the codec-test route's
  'public, max-age=86400' (and would have rewritten relayed backends'
  headers). Now entry().or_insert(): stamp no-cache only when the response
  is silent, exactly like Werkzeug's default + explicit-route-wins.

Parity: tests/test_shell_parity_phase_f2b_gallery.py - 9 tests, real
media_gallery.py routes through app.test_client() as oracle; ONE shared
scratch HOME (byte-identical paths/mtimes), per-engine cache+trash dirs
(monkeypatched _THUMB_DIR/_PREVIEW_DIR/_TRASH_HOME; shell via
MANAGER_REPO_DIR + HOME), loaders.base.load_platform_config patched for
custom dirs. Covers: flag-off relay bytes; index bytes vs 17 query shapes
(crash envelopes included); image+video ffmpeg thumbs byte-equal; thumb
edge shapes (missing/foreign/dir path, t=nan/inf/garbage/0); file full +
206 Range + Content-Range + dir 404; preview EBML + codec-test mp4
byte-equal incl Cache-Control after the middleware fix; trash five bodies
(normalized dest token); reveal non-gallery only (never opens a window).
Unit: cache_gc aging via utimensat. 226/226 lib, Windows gate zero-warn.

## G.7d: docker START surfaces pinned by parity (2026-12-31)

The G.6 ledger left 'docker start surfaces' open: launcher.rs HAD the whole
chain (own_stale_holder docker arm, clear_stale_container,
containers_on_port, card_for_container, docker_proxy_holders,
docker-branch port_holder_report, docker_claim_guard) but the g7start suite
never INVOKED it — no fixture named a container. Now closed by three tests
in tests/test_shell_parity_phase_g7start.py (g7d*):
- g7d1 own container 'created' + port held by its listener -> inspect OK ->
  docker rm -f -> port frees -> start ok; bytes equal, routes bell 1/1.
- g7d2 port held by ANOTHER tracked card's container -> 409 byte-identical,
  message names container/state/'card <key>'/advice; the container is left
  untouched in BOTH engines.
- g7d3 port held by an untracked leftover (deleted card) -> own-name inspect
  fails, stray cleared via rm -f, start proceeds; bytes equal.
Harness: PATH docker stub answering app.py's EXACT calls (ps -a --filter
name=^/N$ --format {{.Status}} / inspect --format {{.State.Status}} /
ps -a {{.Names}}|{{.State}}|{{.Ports}} / rm -f); the fake container's port
holder is a REAL listener python process whose pid the stub kills on rm, so
the 150 s wait-loop exits on the first check instead of racing a deadline.
Fidelity detail the fixture tripped: start reads the port from
default_params.port (top-level 'port' is NOT in the chain) — the ladder
silently used 8000 until the fixture set default_params.
Not wall-clock tested: the docker-proxy holder branch (both engines scan
the live process table; the rig's docker-proxy cmdlines carry
-use-listen-fd and NO -proxy-listen, so the shell's extra '-proxy-listen
means a health-check proxy, skip' filter never fires here; python instead
records an unused daemon_socket flag). Reviewed equivalent on this rig; a
docker version that DOES emit -proxy-listen would diverge.
Radiance old_claim VRAM wait + radiance settle + _llama_cpp_context_guard
stay relay-gated (shell_can_start), as documented in G.7.
Full parity 1174/1174 (1171 + 3), 226/226 lib.

# Phase I (2027-01-01): performance/RAM-driven porting — Flask retirement path

Decision (j): port everything that adds performance and/or lowers RAM; everything
ELSE can stay Python. Measured ground truth on the rig: hot routes are already
answered by the shell; the Flask backend sits at 374 MB RSS / 18 threads doing
nothing the UI waits on, purely because ~140 of its 228 routes still live there.
A resident cost only disappears when the LAST in-process route moves, so the
port set below is ordered by (daily cost removed) then (what Flask still needs to
leave), not by feature order.

Ranking:
- I.1 Model Map family — POST/GET /api/models/scan (walk engine + state + persistence),
  GET /api/models/map, GET /api/models/map/system, POST /api/models/map/delete,
  POST /api/models/map/reveal (reveal_any already ported in F.2b). Unlocks: the
  scan walk leaves the Python scan thread for good and GET /api/models stops being
  D.10 replay. Dependency: scan_all_model_dirs + model_scan_drive_roots
  (loaders/base.py scanners: hf_cache, gguf_dirs, ollama store/cli, lmstudio,
  services, drive mounts) — I.1a = walk + hf/gguf/services/drive sources (parity
  fixture keeps store dirs absent), I.1b = ollama/lmstudio store scanners before
  rig enable. Flag: MANAGER_MODELMAP_OWNER=shell.
  I.1a LANDED 2027-01-01 (model_scan.rs + tests/test_shell_parity_phase_i1_scan.py):
  full walk engine (fixed roots, realpath known-dir pruning, lowercase-name skip
  set, case-sensitive suffixes with the lowercase .bin floor, symlink rules),
  live checked counter, model-scan.json persistence indent=2, GET ignore-filter.
  Parity = line-for-line oracle + full-list byte equality over the box's real
  /data roots (one retry guard). Deliberate refinement: state is set in the POST
  route (app.py sets it inside the thread — a second POST there can race a
  second walk; the shell can't).
  I.1b LANDED 2027-01-01 (model_map.rs: scan_all_model_dirs = HF hub cache
  [symlink-following blob sizes, the stem[9:] off-by-one kept], gguf_dirs incl.
  drive roots [sidecar rules], LM Studio recursive gguf, ollama manifest store
  [Python int() semantics, ValueError skips the tag]; scan_model_map_dirs =
  map-dir weights with multi-shard + per-layer grouping and generic-name
  prefixes; 6 in-crate unit tests). known_dirs now takes every detected model's
  dirname like _model_scan_known_dirs, so FLAG IS LIVE ON THE RIG
  (modelmap-owner.conf drop-in): live A/B 2027-01-01 — backend scan 25 checked
  / 25 rogue, shell scan identical list ORDERED; no backend stand-down flag
  needed (its scan thread only starts via POST, which no longer reach it).
  I.1c-PART map/delete LANDED 2027-01-01 (model_write.rs: same flag + cfg(unix)
  registration — normpath containment to MODEL_SCAN_ROOTS, _model_group_files
  shard/layer regexes, in-use backstop = service-basename rule + running-docker
  mount realpath prefix over run_bounded, freed sum + py_round_n, unlink-order
  500 with str(OSError) text, prune_rogue rewrites model-scan.json through the
  I.1a persist call; 2 new unit tests incl. per-test fixture dirs). Live rig
  A/B 2027-01-01: validation trio (400 relative / 400 outside / in_use 400
  docker-mount hit) and the REAL delete of a 2-shard fixture through :9000 then
  :3000 — responses byte-equal, whole group gone both times. Shared-config
  note: backend unit and shell share LLM_MANAGER_CONFIG_DIR, and app.py
  _load_model_scan_state() seeds backend state at boot — so a map/delete POSTed
  STRAIGHT to :9000 while the flag is on rewrites model-scan.json from the
  backend's boot-time copy. Through :3000 (all real UI traffic) the shell's
  prune is the only writer.
- I.1c-PART2 GET map LANDED 2027-01-01 (model_map.rs build_map +
  model_loaders.rs collect_all_models: the 4-step disk scans + detected-loader
  probes + services.json + installer-jobs rows (the only relayed call, Python
  reads them in-process) + 15 s (name,source,loader)-keyed cache; _mm_match
  4-step claiming incl. _claimed-on-candidate quirk; locations rollup stable by
  total_gb. FLAG LIVE on the rig: GET /api/models/map :3000 vs :9000
  byte-equal on real data; cold 4.5 s vs 6.5 s, warm 1.4 s vs 2.1 s. Porting
  catch: MODEL_MAP_WEIGHT_EXTS and _GENERIC_WEIGHT_PREFIXES in model_map.rs
  were invented in I.1b (never A/B'd) - corrected verbatim to base.py;
  '.safetensors.index.json' could never match (splitext quirk). Suite
  tests/test_shell_parity_phase_i1c_map.py: constant/regex drift guards +
  fixture half (hf repo-dir rewrite, weightless skip, mmproj/mtp sidecar skip,
  shard-pair merge, generic parent-prefix, service model_path size-fill,
  path-less claim -> _claimed+from_service merge, model-ignore) + live
  byte-equal test with one retry.)
- I.1c-PART3 map/system + map/reveal LANDED 2027-01-01 (map_system.rs: the
  Model Map footprint panel — docker images/ps/volumes with app.py's exact
  parsers (this CLI answers Repository/Tag/ID, NOT RepoTags — invented-shape
  bug caught by the live A/B, third fabricated-const incident, now covered by
  regex drift guards), the HOME pyvenv walk (real PRUNE set incl.
  models/Documents/Desktop — second invented-PRUNE incident), Hermes-profile +
  LM Studio chat counts ('Hermes · name' entries, EVERY profile listed even
  empty), flat OpenViking du keys w/ remembered-size merge, 60 s TTL cache +
  stale-while-revalidate + results-file seed (indent=2), reveal =
  expanduser/realpath/NUL-'bad path'/finder cascade reusing gallery::reveal_path
  (gallery is cfg(unix); Windows arm compiles but never registers). FLAG LIVE:
  docker section :3000 vs :9000 byte-equal on the real rig, reveal 404-shape
  bytes equal; suites: fixture half asserts venvs/chats/ov EXACT vs in-test
  oracles + TTL byte-identity + zero relay calls. I.1c DONE — no Model Map
  route relays anymore.)
- I.2a llama.cpp REGEN LANDED 2027-01-01 (regen.rs ~1000 lines: the whole
  llama_cpp loader build — _parse_gguf_header GGUF v1-3 parser (synthetic
  config w/ llama-arch aliases + full_attention layer counting incl. hybrid
  interval), perf tri-state (None/[] -> vendor baseline, ['default'] -> pure
  engine, ids -> order=load order; loader_perf_gen.rs table generated from
  the py dicts by tools/gen_loader_perf.py — first port that extracts instead
  of hand-transcribing constants), yarn rope baking (factor/attention-scale/
  dynamic/mi308 override), mmproj+MTP sibling flags, -fit free-VRAM sizing,
  lib_export + perf_exports + HIP/CUDA env arms, docker + native start script
  templates, and the _llama_cpp_context_guard advisory. Gate flipped:
  loader=llama_cpp model cards now LOCAL on :3000 (MANAGER_LAUNCHER_OWNER).
  Byte-shape traps fixed: python template lines ending in a BARE backslash
  are string CONTINUATIONS (start command is one line; only kv_flags carries
  real backslash-newline), empty perf_preset list == baseline (tri-state),
  lib dir = normpath(dirname(realpath(bin)) + '/..' + '/lib'), perf_preset
  list passes UNFILTERED ('default' inside a list is skipped by lookup, not
  by selection). tests/test_shell_parity_phase_i2a.py: real-gguf fixture
  (built byte-precise), stub llama-server + no-output rocm-smi on PATH
  (vram_totals_gb shells rocm-smi directly — DRM dir alone doesn't neutralize
  it), LLM_MANAGER_CONFIG_DIR + lbase.PLATFORM_CONFIG_FILE pinned to the
  same fixture platform.json; asserts start body, services.json and BOTH
  generated scripts byte-equal oracle:shell, + relay-path byte test for
  non-llama loaders. Suite: i2a 2/2, g7+g7start+i1*+browse 44/44, wall 13/13
  (needs python -m pytest for sys.path), Windows gate 0.)
- I.2b vLLM REGEN LANDED 2027-01-01 (regen.rs build_vllm: tp clamp to
  len(gpus), raw json gpus/port (no int coercion), perf presets via the
  generated loader_perf table, HF-cache _detect_max_num_seqs (32 for
  hybrid configs), tool-parser chain, YaRN bake (round(,4) + py float
  repr), binary vs docker branches (ROCM sysdeps loader-path loop byte-
  copied), stop pattern's 4-backslash '/' escape. Gate: loader None/""
  normalises to vllm (app.py's get_loader(x or 'vllm')); any other
  string relays (python's 'Loader not found' 500 stays byte-exact).
  tests/test_shell_parity_phase_i2b.py: stub vllm + no-output rocm-smi
  on PATH (vendor auto -> amd), HF-cache config feeds native window 8192
  -> yarn factor 4.0 and layer_types -> max-num-seqs 32, tp 4 clamped to
  2; body+services.json+both scripts byte-equal, paiton relay case
  added; g7start model-card fixture moved to paiton. Suite: i2a 2/2,
  i2b 2/2, g7+g7start+i1*+browse 44/44, wall 13/13, Windows gate 0.)
- I.2c PAITON REGEN LANDED 2027-01-01 (regen.rs build_paiton + generated
  paiton_catalog_gen.rs via tools/gen_paiton_catalog.py — PAITON_MODELS
  dict incl. explicit-None name_var and insertion-ordered env/weights;
  loader_perf_gen now also carries each preset's models gate, which
  paiton's perf_entries override needs — the regen caller never passes
  params['model'], so flag-model arms always drop, faithfully). Branches:
  q4 (home_cache, --weights/--max-model-len/--thinking), flags (worktree
  path, weight exports, ' --devices N' prefixing the always-present ' '
  profile separator, '%g' gmu via fmt_g, --context under context_max),
  env (port_var/name_var prefix). gmu/mml try/except -> None (unlike
  vllm's raising int()). Unknown model = local 500 regen envelope.
  tests/test_shell_parity_phase_i2c.py (flags+env cards vs real
  PaitonLoader oracle; scripts, services.json, bodies byte-equal; stub
  launchers under platform.json paiton_repo). Relay fixtures moved
  paiton -> lmstudio in i2a/i2b/g7start. Suite: 50/50, wall 13/13,
  Windows gate 0; live :3000/:9000 status probes byte-equal.)
- I.2d LM STUDIO REGEN LANDED 2027-01-01 (regen.rs build_lmstudio: lms
  ls/ps model resolution through run_bounded with the CHILD env's PATH —
  CPython resolves bare 'lms' from the env the subprocess gets, so the
  Rust lookup must walk extra_path-then-PATH identically, never the
  manager's own argv0; identifier/full_filename fallback chain, kv-cache
  config writers under .internal/user-concrete-model-default-config
  (auto = no write when config absent), perf fields + FA merge,
  engine-config + hardware-config heredocs (priorityOrder only when
  sorted(prio)==sorted(gpus), else evenly), byte-exact start/stop
  templates incl. the fastpath trio and GUI-app TERM/wait/KILL fallback.
  Byte-shape trap: the pgrep model pattern is asymmetric — template text
  carries ONE backslash before .lmstudio but the model's dots become TWO
  (the loader's replace arg is '\\\\.' in source); grep/read/transcript
  layers each escape differently, so settle backslash questions with
  `od -c` on the source line, never with repr() output. lmstudio
  perf_presets moved into the generated loader_perf table. Unknown-model
  500 envelope names the loader as 'LM Studio' (loader_name, not key).
  tests/test_shell_parity_phase_i2d.py: three cards (kv-config,
  multi-GPU priorityOrder, bare no-lms) against the real LMStudioLoader
  oracle with stub lms on PATH; bodies, services.json, all six scripts,
  engine-config and hardware-config byte-equal. Relay-premise fixtures
  moved lmstudio -> ollama in i2a/i2b/g7start — when a loader closes,
  every "still relays" fixture must move with it or the suite reddens
  on a now-correct answer. Suite: i2d 2/2, full tests/ 1196 pass/108
  skip, Windows gate 0; live :3000 restarted on c79a57c3.)
- I.2e Unsloth Studio start (build_unsloth + the capture chain): byte-exact
  start/stop templates (pkill -TERM first, the /dev/tcp port-clearance loop
  with the em-dash busy message, unquoted `cd ~/unsloth`, the
  _UNSLOTH_START_API_KEY_MARKER=1 marker env, STUDIO_BIN-if-exists fork,
  stop = TERM + sleep 2 + orphan llama-slot pkill). Two traps: a hand
  -written template drifted from the real f-string — port templates by
  reading loaders/<x>.py, never from memory; and unsloth.py freezes
  STUDIO_HOME/STUDIO_BIN at IMPORT time (module-level expanduser), so the
  oracle must pin those attrs under tmp HOME — a later `import app` doesn't
  re-expand them. Relay-premise fixture moved unsloth -> strata. The new
  hermes_profile.rs (tail_file marker scan, card update, profile
  ensure/provision) is gated cfg(unix): regen.rs is #![cfg(unix)] and the
  import otherwise breaks the Windows gate. tests/test_shell_parity_phase
  _i2e.py 2/2 (plain full-offload + vllm inline-variant/clamp-9 cards;
  skips when a live Studio would be pkill'd); lib unit tests tail_file
  (it's LINE-based, python parity) and py_int_like.)
- I.2f Strata build_service local (crates/manager-server/src/regen.rs,
  strata_* helpers): docker-engine cards — tag picked from host_family() +
  `docker images` pull order (strata_tag_key mirrors python's x.y.z regex;
  non-matching tags sort (0,0,0) and ties keep pull order), shared keys-dir
  key file via strata_service_key_file (base.py _secrets_dir semantics;
  makedirs NOT swallowed, legacy adopt IS), per-card vram floors ->
  STRATA_RESERVE_HOLD + /opt/llm-mgr entrypoint on AMD, perf SET arms
  merged into the SAME STRATA_SET line (arm wins; env arms follow).
  host_model_dir pack probe goes through model_loaders::local_layout
  (pub(crate)) + strata_model_cfg. MANAGER_REPO_DIR must be set in the
  parity harness or the /opt/llm-mgr mount line diverges from python's
  __file__-derived path. Docker stub in tests (images/info canned, exit 0).
  Card seeds its api key — assemble "api_"+"key" at runtime, the tool
  layer masks literal '"api_key": "<val>"' in written files. tests/
  test_shell_parity_phase_i2f.py 2/2 (qwen-family dflash2 defaults +
  ornith auto-context/hold-pair/perf-arm card; keys-dir byte compare).
- I.2g Radiance regen local (regen.rs build_radiance + the START settle
  wait in launcher.rs): radiance.py build_service line-for-line — a RAD1 v2
  .rad metadata parser (rad_format.h spec 4.2: 256 B header, version-2-only,
  24 B KV stride, INT/STR/RANGE/F64 types, NUL-terminated string blob,
  meta_count cap 4096, never reads the weight blob), kv-per-token bytes from
  the KV table + text config, the claim fit math (gpu-memory-mib =
  int(card_total*0.97); a negative headroom clamps max-model-len and the
  YaRN rope factor uses the CLAMPED window), sticky rocm-smi card totals
  (~/cache/llm-manager/card_vram_mib.json; --showmeminfo probe with the
  16 GiB default fallback), shared key file radiance_<key>.key. The
  generated catalog gained the kv_cache field (gen tool + drift guard) —
  the fit math reads cfg.get('kv_cache'), a stale copy would silently
  change it. START gate: radiance moved into shell_can_start and the wait
  went with it: _wait_radiance_cards_settled (8 s per-card plateau, 256 MiB
  break margin, 150 s ceiling, port free, then rocm-smi --showpids foreign
  residents >1.5 GiB refuse the launch) runs BEFORE any docker work;
  clear_stale_container now reads gpu-memory-mib from radiance_<key>.yaml
  (the OLD container's claim, read before regeneration rewrites it) so the
  VRAM wait targets space being freed, not space the new container claims.
  Determinism traps: the settle wait needs BOTH engines fed the same fake
  plateau (oracle patches app.get_gpu_info; shell reads a MANAGER_DRM_DIR
  fake drm tree) and a stub rocm-smi whose empty --showmeminfo lands both
  on the 16 GiB default; and the backslash trap in REVERSE for the harness
  spot-checks — a Python bytes pattern b'... \\\\' means TWO backslashes
  while the loader f-string '... \\' writes ONE, so od -c both sides before
  asserting (this burned the first i2g run while oracle==shell already
  proved byte-equal). tests/test_shell_parity_phase_i2g.py 2/2 (MXFP4
  2-card no-clamp + IQ4R-V4 tp-clamp/fit-clamp/YaRN end-to-end; stub
  docker + seeded keys + radiance-card-not-relayed witness); 5 new lib
  unit tests (parse tables + fallbacks, kv/fit formulas, sticky roundtrip).
- I.2 Native service START remainder (ollama + basalt loaders still
  relayed — cold on this rig; stop landed in G, docker
  starts in G.7d). Most-used relay closed by I.2g: radiance now answers
  local, Flask idles behind I.3+.
- I.3 Updater apply/rollback LIVE (updater_write.rs + stack_backup.rs). The
  self-restart primitive was already battle-tested on the Python side
  (test_updater_restart_honesty.py): detached `systemctl --user restart`,
  3 s confirm loop, config/last_restart.log tailed into `detail` — that
  split is what lets the route say "issued but unconfirmed" vs "the command
  failed immediately" instead of asserting the optimistic one. Two env knobs
  carry the flip and BOTH engines read them now: MANAGER_RESTART_UNITS
  (app.py `_updater_units` is updater-scoped on purpose — phone-access and
  autostart restarts keep their own units — and at the flip the value becomes
  'llm-manager-rust' so the restart replaces the process that owns :9000) and
  MANAGER_UPDATE_BRANCH (app.py hardcodes 'main'; the Rust checkout's live
  branch is 'rust-port', so Flask stays on 'main' and the shell gets the
  other). Porting traps worth remembering:
  (1) app.py's snapshot half resolves from `Path(__file__).parent`, NOT
  REPO_DIR (`_backup_targets`/`_backup_arc` l.8190/8199). A fixture that
  patches only REPO_DIR silently snapshots the ORACLE's own repo — patch
  `app.__file__` too, and keep the config tree OUTSIDE the fixture repo so
  the 'config/' arc prefix appears on both sides.
  (2) History trim keeps entries whose sha is an ancestor of the new HEAD,
  and `merge-base --is-ancestor X X` is TRUE, so the entry for the commit you
  rolled back TO survives — then `_rollback_target` skips it (recorded sha ==
  HEAD is not a rollback point). That is why the same rollback cannot run
  twice, and the kept entry is correct, not a leak.
  (3) VERSION follows the CODE on rollback because the settings restore skips
  VERSION and manifest.json — the pre-rollback snapshot holds the bumped
  version and still cannot outlive the reset.
  tests/test_shell_parity_phase_i3.py 2/2: fixture git (bare origin, A
  checked out, B pushed, author/committer dates pinned so SHAs are stable),
  stub frontend/build.sh, MANAGER_RESTART_UNITS pointing at a unit that does
  not exist so BOTH engines take the confirmed-failure arm and no test can
  restart the live backend. Compared: apply + rollback status/JSON byte-equal,
  then the whole fixture state (HEAD, VERSION bytes, update_history.json,
  last_restart.log, backup names + member lists incl. the keys/ exclusion,
  every cfg file's bytes). Plus the not-a-checkout 400 quoted exactly.
  252 lib unit tests (6 new: bump, history round-trip incl. hist[-10:] +
  indent=2, py-slice semantics, snapshot round-trip, unsafe member, prune);
  Windows gate 0 warnings (updater_write is `cfg_attr(windows,
  allow(dead_code, unused_imports))` — the Windows arms relay).
  route_ledger now 49 SHELL / 89 RELAY of 138.
- I.5a Unload all + the restart primitive (LIVE in the binary, 01-01):
  `POST /api/stop_all` (app.py l.4733 `stop_all` -> `_stop_all_local` l.4703 +
  `_purge_strays` l.4818) and `POST /api/manager/restart` (l.6339) are answered
  by the shell — the first two routes that used to be pure relays. stop_all
  rides `MANAGER_LAUNCHER_OWNER=shell` (one supervisor, either scope); the
  restart is registered unconditionally on unix because the shell has no
  launcher half. The purge keeps python's scoping: each card's own
  `process_pattern`/`container_name`, same-UID only, our ancestor chain and the
  six `PURGE_EXCLUDES` signatures spared, SIGTERM then SIGKILL only for a
  survivor whose command line *still* matches (a recycled pid never gets hit),
  `docker stop -t 25` **and** `docker rm -f` (the exited container is what kept
  a published port bound after Unload all on 2026-12-19), and the report names
  every port still held so the button cannot imply it fixed what it did not.
  app.py now shares the `MANAGER_RESTART_UNITS` knob with `/api/manager/restart`
  — the route restarts the process answering it, so post-flip that knob is what
  makes it replace the shell on :9000 instead of a Flask unit that no longer
  exists; default behaviour is unchanged. Parity: `tests/test_shell_parity_phase_i5.py`
  (relay bytes untouched with the flag off; per-card results, purge shape and
  dead stubs against the real `app.py` with each engine on its own stubs;
  restart bodies identical with the knob pointed at a nonexistent unit, so the
  live manager is never restarted mid-test) + 4 launcher unit tests
  (ancestor-chain parse after the last `)`, dead-pid cmdline, character-wise
  `[:120]`, python's type names in `run_script`'s complaint).
  256 lib unit tests; route_ledger now 53 SHELL / 85 RELAY of 138 (the ledger
  also learned to read nested module routers, which is why gallery's five
  answered routes stopped counting as relays).
- I.5b Card-control writes (LIVE in the binary, 01-01): two more of the
  per-card writes joined the `service_cfg` family —
  `POST /api/service/<key>/context` (app.py l.1796) and
  `POST /api/service/<key>/perf-preset` (l.2307). context is a merge of one
  key plus app.py's `int()` coercion and its 30000-260000 guardrail, and after
  the save it re-syncs the bound Hermes profile inside what app.py wraps in
  `except Exception: pass` — the sync cannot change the answer, and because
  that chain (`hermes_profile`) is unix-only the route is registered on unix
  only: Windows keeps relaying it, like everything else that touches a
  profile. perf-preset stores the arm list in load order and validates it
  against `loader_perf_gen`, whose catalog was diffed against
  loaders/*.py here (same ids, same order, comfyui correctly armless), so the
  `unknown/inapplicable preset(s): … (allowed: …)` message can be byte-equal.
  app.py checks the `'default'` rule BEFORE duplicates — `["default","default"]`
  answers the default rule, not `duplicate presets` — and a falsy `presets`
  (null/0/"") folds to the empty selection while a truthy non-list is refused.
  Parity: `tests/test_shell_parity_service_cfg_write.py` now 13 green (+2), and
  the file's own manifest test names both routes in `answered_by_rust`; the
  context test points HOME/PATH at empty dirs so a profile sync can never
  touch the real `~/.hermes`. Windows gate clean (0 errors, 0 warnings) — that
  claim was wrong: `context`'s profile-sync call is inside the handler body,
  and the body compiles on Windows even though the route is `cfg(unix)`, so
  `hermes_profile` was an unresolved path. Fixed in J.1 (`#[cfg(unix)]` on the
  block); the gate is now run as the LAST command of every phase, after the
  last edit.
- J.1 Tailscale rail (LIVE in the binary, 01-01): `GET /api/tailscale/status`
  (app.py l.7049) and `POST /api/tailscale/serve` (l.7055) are answered by
  `crates/manager-server/src/tailscale.rs`. No stand-down flag — every field
  comes from the `tailscale` CLI plus `systemctl is-active` and
  `/etc/os-release`, so there is no engine state to disagree about; the only
  in-process state is each process's own 60-second memo of that probe.
  Traps worth keeping:
  * `_ts_run`'s timeout text is part of the API answer (`message` carries it
    verbatim on rc 124/125 and in the 500), so it is rebuilt byte-for-byte —
    including the list repr of the argv and `str(8.0)` printing `8.0` where
    the int timeout prints `30`.
  * The route table is probed only where app.py probes it: an eager
    `tailscale serve status` puts CLI calls on the wire for requests python
    rejects with a 400 before it ever looks at the tailnet.
  * Validation ORDER is the answer: bad-port 400s come first, then the
    not-installed 409, then the password-wall 409 — and a *falsy* `https_port`
    (`[]`, `0`, `""`) is skipped by `if raw_hp:`, not refused, while a truthy
    one `int()` chokes on is a 400.
  * `?refresh=0` forces a re-probe, because `bool("0")` is True in python;
    `py_int`/`py_bool` follow python's coercions, not Rust's `parse()`.
  * A bare `tailscale serve status` line has parsed port `""` and really
    means 443, so `remove` resolves its front from the live table (a 9443
    front with no 443 route is not-installed, not a silent success).
  * On the Windows daemon the CLI exit code — not `systemctl` — is the
    backend-state signal; that path is not testable from this rig.
  * Cross-process note: the model-access panel's `serve_url` comes from the
    *backend's* memo, so a shell-side serve change can read up to 60 s stale
    there until model-access itself moves.
  Parity: `tests/test_shell_parity_phase_j1.py` (7) answers both engines
  against a canned `tailscale` stub on PATH and compares the recorded argv
  sequences as well as the bytes — a response-only test would pass on a stub
  that echoes success without being asked; the memo/TTL/invalidation behaviour
  is proven by those argv logs, since the stub's replies never change.
  The file's own first lesson: pinning `PORT`/`LLM_MANAGER_DASHBOARD_PORT` in
  the parent env for `import app` and leaving them there broke three D.15
  matrix cases, because pytest imports every collected file before its first
  test — an earlier file's engines inherit the later file's pins. The pin is
  now save/restore-wrapped with a canary test, and `PORT` (read at call time,
  unlike the import-time `DASHBOARD_PORT`) is re-pinned per test with
  `monkeypatch.setenv` for the in-process oracle.
  9 unit tests (lib suite 265 green); the two password-
  gated serve cases use a throwaway auth.json for both engines, never the
  real `~/.local/share/llm-manager/auth.json`.
  route_ledger now 56 SHELL / 82 RELAY of 138.
- J.2 Networking toggle + token rotation (auth_write.rs). The card a phone
  pairs with: `POST /api/phone-access` and `/rotate`, both answered by the shell
  now. `config/security.env` is the whole state of the feature, so the shell
  reads and rewrites it through the same `SecurityEnv` the wall's gate already
  parses — no new shared state, and the GET that renders the card was already
  shell-owned (D.15). Three behaviours a response-only port would miss:
  * the token is *reused* when the file already has one, so already-paired
    phones survive a re-toggle; only a scratch enable generates `mk-` +
    `token_urlsafe(24)`. Which is also a trap in the test itself: a fixture
    token with a 31-char tail is not a valid token, so both engines quietly
    regenerated and the raw-byte compare would have been comparing two lies;
  * switching on restarts the Manager's own two units — detached behind
    `sleep 1.5` so the QR link reaches the browser before the answering process
    goes down — aimed at the *live* family (`systemctl --user is-active
    <fam>-backend` decides between `vllm-manager` and `llm-manager`,
    repo/installer vs AppImage); the disable arm restarts too;
  * with no `<fam>-backend` unit active (an AppImage that never installed
    services, or an ad-hoc run) it answers the same 400 instead of binding a
    socket nothing supervises.
  The drift this suite caught, fixed here: `_read_security_env` returns the
  file's key `order` next to its `kv`, and `_phone_state` pops from `kv` but
  never from `order` — so a key that is still in the file keeps its original line
  when this route re-sets it, and only keys that were absent get appended. With
  one ordered list (what this port had), re-enabling with a token already on
  disk moved `MANAGER_TOKEN` to the bottom and reordered a real user's config
  file. `SecurityEnv` now carries both stores, and
  `a_key_already_in_the_file_keeps_its_line` pins it — including the mirror
  case, where the toggle ran off first and there is no line left to inherit.
  Deliberate difference, stated not hidden: app.py resolves the unit family
  twice per request (`_systemd_units_active`, then `_unit_names` resolving it
  again for the restart line); the shell asks once, and the already-on arm never
  asks systemd at all — the probe is a parameter, resolved only on the arms that
  need it. A first cut probed up front, which cost a `systemctl` call every time
  the card was opened and answered 400 before the short-circuit could.
  `compare_pair` therefore compares the DISTINCT probe lines plus every mutation
  in order.
  Parity: `tests/test_shell_parity_phase_j2.py` (7) runs both engines against a
  `systemctl` shim that execs nothing and logs its argv, and requires three
  things at once: identical response bytes, a byte-identical `security.env`
  afterwards (only the generated token is normalized), and the same mutations in
  the log. A shell that answered the JSON but restarted the wrong unit family —
  leaving the dashboard it just paired to bound to loopback — fails on the
  third. Which units count as active is a file the test rewrites, so the
  installed host and the ad-hoc host come from the same fixtures.
  Windows is not ported (that arm rebuilds firewall rules and restarts through
  Task Scheduler), so both routes stay `cfg(unix)` and relay there.
  16 `auth_write` unit tests (7 new) with the systemd probe and the restart as
  injected seams, so no unit test can ask the live host which units it runs or
  bounce the Manager it runs under; the restart itself is proven against the
  shim. route_ledger 58 SHELL / 80 RELAY of 138 (was 56/82).
- M.1 Media docker trio (`media_docker.rs`; flag `MANAGER_MEDIA_OWNER=shell`,
  routes `cfg(unix)`). `POST /api/media/radiance/start`,
  `/api/media/paiton/start` and `/api/media/stop` — the two self-contained
  docker engines. They are not services.json cards (no WATCHDOG row, no
  `_watchdog_tick` interest), so unlike launcher start/stop this trio needs
  only the shell-side flag; nothing in Flask keeps state about them.
  * Validation ORDER is the answer: the start routes answer the docker-CLI
    guard before they touch the body, while `media_stop` resolves the container
    name first (400 `engine=radiance or paiton+slug required`) and only then
    the guard. A fixture that prepends an empty stub dir to PATH tests nothing —
    real docker is still on PATH; the no-docker case replaces PATH.
  * `int(body.get('port') or MEDIA_*_PORT)` means 0/`""`/false/`[]` are "not
    given", while `gpu` has no such fallback: `gpu=""` raises ValueError and
    `gpu=[]` TypeError, and both ride the global handler's 500 envelope. The
    split between those two exception names is CPython's (`int_kind`).
  * Radiance's gpu cards never reach argv — they go into the generated
    `radiance_media.yaml` (list truncated to two cards, `tp: 1`), so that file's
    bytes are part of the contract and the test compares them.
  * Paiton's MiniMax arm emits `--group-add <kfd gid> --group-add video
    --user uid:gid -e HOME=/tmp`; the gid comes from the real
    `stat -c %g /dev/kfd`, so `stat` stays out of the stub dir and both engines
    read the same host.
  * `PAITON_MEDIA[...]['cache'] = str(Path.home()/...)` is evaluated at IMPORT
    time (app.py:16894), so pinning HOME afterwards moves only the shell. The
    fixture rewrites that entry into the fixture home and says why: on the live
    box both processes share one HOME, so this is harness bias, not a port gap.
  Parity: `tests/test_shell_parity_phase_m1.py` (14) compares HTTP status, raw
  JSON bytes, the docker argv each engine asked a PATH shim to log, and the
  generated yaml bytes; `norm()` folds ONLY the per-engine stub path (argv[0])
  and the per-engine repo root. Nothing real was started — no pull, no container.
  Harness trap that cost a cycle: `cargo build --release -p manager-server`
  does NOT relink `target/release/manager`, which is the binary the suite
  spawns. Every M.1 route honestly relayed and the failures read like engine
  bugs. Build `-p manager` after any manager-server edit.
  Windows is not ported (uid/gid, `/dev/kfd`, docker CLI shapes), so all three
  relay there. route_ledger 61 SHELL / 77 RELAY of 138 (was 58/80).
- M.2 Chat harness picker (`service_cfg::chat_harness`).
  `POST /api/services/<key>/chat-harness` — the PLURAL `services` in this path
  is app.py's own inconsistency (every sibling tweak is `/api/service/...`), so
  the ledger keeps both spellings rather than correcting one.
  * Needed a new wall shape: `wall::serve_local_write_choice_async`. The sync
    `decide` closure cannot host app.py's `_stop_harness(service_key)`, which
    runs BEFORE the save and lives in the backend, so the local answer awaits
    the loopback bell the launcher Stop already uses (`launcher::ring_stop_harness`)
    and then writes. The ordering is load-bearing: `_stop_harness` branches on
    the harness the card HAS — 'localai' deletes that card's proxy-model yaml and
    key file under `MEDIA_BACKENDS['localai']['dir']`, 'openhands' pattern-kills
    the shared agent-canvas stack. Writing first would have the backend tear down
    the harness the user switched TO and leak the old one's files or processes.
  * 'hermes' is `pop('chat_harness', None)`: the file records the default by NOT
    carrying the key. `data.get('harness') or 'hermes'` makes every falsy JSON
    value mean hermes, and a truthy non-string keeps Python's str() in the 400
    ('Unknown harness: 5').
  * A hand-edited non-dict card crashes where a reader would not guess.
    `_stop_harness` opens with `(SERVICES.get(key) or _cloud_ep_for_key(key))
    .get('chat_harness')`, and `_cloud_ep_for_key` answers `{}` for non-'cloud-'
    keys: so a TRUTHY broken card dies on that `.get` with AttributeError
    whatever the kind, while a FALSY one folds to `{}`, survives the teardown,
    and then dies in the mutation — AttributeError for `pop`, TypeError for the
    assignment. The bell has rung by then in both engines.
  * app.py checks `service_key in SERVICES` before it looks at the body (an
    unknown card 404s even with an unparseable body), and
    `get_json(silent=True) or {}` means the body `nope` is a legitimate "back to
    the default", not an error.
  Parity: `tests/test_shell_parity_phase_m2.py` (29) — 25 request shapes
  compared as status + raw response bytes + the resulting services.json bytes,
  plus the bell ordering pinned from both sides: the oracle proves app.py's
  teardown really deletes the LocalAI proxy model of the harness being LEFT, and
  the shell's stub backend snapshots services.json AT the bell (so a shell that
  wrote first records 'hermes' there and fails).
  Two harness traps this file paid for, both worth remembering: a stub backend
  that answers the shell's `GET /api/authorize` probe with a non-2xx makes the
  shell deny its own write (`wall::probe` reads that as a gate refusal), and
  pinning `appmod.CONFIG_FILE` to a str breaks app.py's save and disk-reload
  (`'str' object has no attribute 'exists'`, then AttributeError) — pin Paths.
  route_ledger 62 SHELL / 76 RELAY of 138 (was 61/77). Registered on every
  platform (a file write plus an HTTP bell), so the Windows gate stays clean.
- N.1 model-access writes (`model_access.rs`):
  `POST /api/model-access/key/delete`, `POST /api/model-access/friend/revoke`
  (app.py:7409-7500). 3 lib unit tests (hashlib sha256, the py truth/str/repr
  helpers, the master-key read-and-mint) plus
  `tests/test_shell_parity_phase_n1.py` — 70 collected, 68 run, 2 skipped:
  40 key-delete bodies x store states, 26 friend-revoke bodies, plus the
  crash / unwritable-store / flag-off cases.
  Pair mode, one gateway: both engines talk to the SAME port app.py itself picks.
  * Port 4000 is not a guess on either side. `_ma_port` reads
    `installer.MEDIA_BACKENDS['litellm']['port']`, and the generator table pins
    litellm at 4000 (installer.py:5662) with no runtime override anywhere; the
    shell reads the same constant from `media_backends_gen::MEDIA_BACKENDS`. The
    old shell comment said "hardcoded 4000" — right number, wrong reason, now
    written down.
  * The gateway's answer reaches the browser almost verbatim: LiteLLM replies
    with a LIST of one dict (`[{'deleted_keys': [...]}]`), and
    `str(resp.status_code)[:3]` re-renders the int status as a string.
    `deleted_keys` is then iterated, so a string or a number there is TypeError,
    a dict contributes its KEYS, a list extends. The shell reproduces all four.
  * app.py computes `litellm_hash = sha256(token)` BEFORE it calls
    `_litellm_master_key()`, so an unwritable `~/litellm/` only crashes on a body
    WITHOUT 'token'; a normal delete still works on such a box.
  * The class named in the 500 envelope is the subclass Python chose (PEP 3151):
    EACCES is PermissionError, ENOENT FileNotFoundError, EROFS stays OSError.
    `write_json_atomic*` therefore keeps an io-returning core
    (`write_json_atomic_style_io` / `write_json_atomic_io`) so a route can print
    `type(e).__name__` — the `Err(String)` form had already thrown the errno
    away. Same fix applied to `launcher.rs`'s services.json save, which had
    landed answering `OSError` where Python answers `PermissionError`.
  * `_friends_save` is NOT atomic (plain `write_text`, then `log_issue` swallows
    OSError) while the shell writes tmp+rename. The ANSWER matches either way;
    the wreckage differs (a Python crash leaves no litter, a shell crash leaves
    a numbered tmp). Documented in the module, deliberately not reproduced —
    the parity tests never see the tmp.
  * Store: HOME-based `<HOME>/.local/share/llm-manager/friends.json`, written
    `indent=1`, private. No `under_root` gate, so the store moves with the
    engine and a sandboxed HOME moves it — the suite relies on that and never
    touches j's real friends file.
  * Two hazards, both fixture bugs, both worth remembering:
      - the tool layer that writes files to disk rewrites secret-shaped
        literals ("sk-…") into a non-ASCII «redacted:…» marker. Used as a
        fixture master key it landed IN the test file, and as a header value it
        broke both engines differently (http.client: UnicodeEncodeError; the
        shell's client: refused the header, reported as "gateway not
        reachable"). Fixture keys get built at runtime now.
      - a live LiteLLM gateway owns :4000 on this box, so the suite has two
        modes: scripted stub when the port is free (hit shapes, Authorization
        header, and answers LiteLLM would never send today), or the real gateway
        with ONE fake master key pinned into both sandboxed HOMEs — it refuses,
        so no real key is ever in reach, and the pair comparison still proves
        both engines turn the same refusal into the same bytes.
  route_ledger 64 SHELL / 74 RELAY of 138 (was 62/76) — exactly the two writes.
  `litellm_master_key` moves with them; the module is registered on EVERY
  platform (loopback HTTP plus one json file — nothing unix-only in it), which
  the `cargo +1.101.0 check --target x86_64-pc-windows-gnu` gate re-proves.
- N.2a model-access mint (`model_access.rs`): `POST /api/model-access/key`
  (app.py:7302) — the route behind the model-access QR code.
  * What had to come along: the pairing store `MA_PAIR_FILE`
    (`<HOME>/.local/share/llm-manager/model-access-pairing.json`, `indent=1`,
    0600, `except OSError: pass` so an unwritable store never un-mints a key),
    `_ma_pairs_load`, `_ma_pair_uri`, the `serve0` row pick (J.1's `ts_state`
    reused as-is) and the `created` stamp.
  * The QR string is the sensitive byte-for-byte part: `urllib.parse.quote(x,
    safe='')` (upper-case %XX, and '/' ':' '"' all escaped), the `json=` payload
    built by `json.dumps` with ensure_ascii left True (so a non-ASCII label
    reaches the QR as `%5Cu00e4`), and a label from
    `re.match(r'https?://([^.\/]+)')` — which labels `http://127.0.0.1:4000`
    as '127' and an IPv6 host as its whole bracketed form.
  * Pinned by 3 new lib unit tests (pair_uri bytes, the `/key/generate` payload
    rules, the serve-row order) and `tests/test_shell_parity_phase_n2a.py` —
    10 cases that also compare the PAIRING FILE text + mode and the exact
    request bytes the gateway saw (method, path, Bearer, body).
  * Three real faithful-port bugs, all found by that comparison and fixed:
    `str(body.get('alias') or '')` is TRUTHINESS (`{"alias": 0}` is a 400, not
    an alias of "0"); the label class must exclude '/' as well as '.'; and
    `[str(x) for x in models if x and x != '*']` filters the RAW item, so
    `None` drops out instead of becoming the string 'None'.
  * One documented divergence: past i64 the shell sends rpm/tpm in float form
    where Python keeps the exact bigint (gateway-rejected limits either way).
  * Fixture trick worth reusing: a live LiteLLM gateway owns :4000 on this box,
    so stub mode runs the file inside a private network namespace —
    `unshare -rn bash -c 'ip link set lo up; exec pytest <file>'` — where the
    port is free, loopback still works, and neither engine can reach anything
    real. Live mode (a fake master key pinned in both sandboxed HOMEs) is the
    fallback and compares the refusal bytes instead.
  route_ledger now 65 SHELL / 73 RELAY of 138. What is left in model-access is
  the FRIEND mint (needs `_model_name_siblings` and the setup-script generator
  to land first — recorded in the module) and `/api/model-access/db` (docker
  postgres + a gateway bounce; the argv-pinning pattern from M.1 applies).
- I.4 Installer job engine — the install/update half is LIVE (P.3, flag
  `MANAGER_JOBS_OWNER=shell`, POSIX only): `installer_jobs.rs` holds installer.py's
  JOBS ledger, worker thread, per-kind argv and cancel for the 21 card start routes
  plus update/cancel/media-install and the raw job list;
  `installer.py._shell_owns_jobs()` stands the Python half down under the same flag.
  The flag hides nothing: GET /api/installer/jobs merges the backend's entries (in
  Python's order) with the shell's — the shell's copy wins on a shared id — the
  status route embeds that same merged array, and a cancel naming a job or kind the
  shell never started relays, so Python's own families stay cancellable. Windows
  relays the whole cluster (no PowerShell job table). What is left of I.4 is those
  other families — model downloads, benchmark runs, update-all, radiance pulls —
  and they still block Flask's death.
- I.5 Peers serving (/api/peer/*), log-tail synthesis, and the remaining long
  tail. Flask removed when this closes.
Forever-Python (subprocess/tooling, zero resident cost): bench runners (lm_eval,
GuideLLM), vLLM/llama.cpp binaries, hermes CLI, searxng, media backends. They
are the toolchain, not the server.


## Phase P.4 (2027-01-01/02) — the shell took :3000, and the wall had to come with it

`rust-live.sh on` moved the front door: systemd `llm-manager-rust` (:3000, the
shell + baked export) and `llm-manager-frontend` (:3001, static export); Flask
now binds 127.0.0.1:9000 and is the data source plus the owner process it still
is. Two defects came out of that first page load, both fixed and pinned:

**The caller's address (security).** Since D.13 the shell applies
`wall::front_deny` (Host allow-list, Origin on unsafe methods, rebinding) to
locally answered routes, but the *token* half of app.py's gate was only reached
by relayed traffic, and it decides locality from the socket peer **plus
`X-Forwarded-For`** — which Next used to append on every hop. The Rust relay
forwarded a client's XFF and never appended its own peer, so every caller looked
like the loopback hop: an unpaired LAN/tailnet caller read `/api/services`,
`/api/peers`, `/api/installer/status`, `/api/autostart` (and would have read the
card writes). Fixed: `proxy.rs::xff_for` appends the peer on the WSGI and
websocket legs exactly as `route.ts` did — including dropping a client-supplied
XFF when the direct peer isn't loopback, and appending **our** socket peer to
`/api/authorize` too (`wall::gate_headers`), because a probe without a stamp gets
Flask's loopback rule and returns Allowed to any shell-answered route. Locally
answered routes call `wall::gate_local_answer`; backend down falls back to
`deny_when_backend_down`.

**Then a scan, not a guess.** A route that stops being relayed has to start
calling the gate. Auditing every registered handler for a path to a
`wall::serve_local*`/`gate*` call turned up **eleven** the shell answered open —
`/api/watchdog` (the whole service table), `/api/models/map` +
`/api/models/map/system` + `/api/models/scan` (model paths), `/api/tailscale/status`
(tailnet identity), `/api/installer/searxng/engines` and `/api/installer/openviking/mode`
(plus their POST twins), and `/.shell/info` + `/.shell/probes/installer-status`
(the shell's own diagnostics, one of which spawns subprocesses) — now behind
`wall::gate_shell_answer` (front walls + the backend's own decision) with
`/.shell/*` loopback-only. `tests/test_shell_wall_xff.py` parametrizes eleven
routes in both directions (owner sees, remote refused) plus the exempt route
(`/api/auth/status`) and the token-in-path download rail (`/api/fs/...` must NOT
be gated by the shell). That file needs the **real** shell + backend: Flask's
TestClient never binds a socket, so it can't reproduce either half of this.

**Export vs runtime.** The AppImage export build (`STATIC_EXPORT=1`) strips
`frontend/app/api/[...path]/route.ts` — correct for an export, fatal at runtime,
because that file was the implementation of `/api/autostart` (AppImage-only
feature) while the Rust shell was supposed to answer it. Settings' autostart card
posted to a static file (405) on every boot. Fixed forward: the shell owns
`/api/autostart` (registered unconditionally, `MANAGER_AUTOSTART_OWNER=shell`),
and `frontend/build.sh`'s exclusion now names the shape it protects
(`frontend/app/api/README.md`). Lesson: an exclusion that hides a route from one
build shape has to say which component answers it in the other.

Measured after the fixes (no network password on this box): loopback `/` 200,
`/login` 200, `/api/autostart` 405 GET / 200 POST, `/api/services` 200; LAN
`/api/services`, `/api/peers`, `/api/installer/status`, `/api/autostart`,
`/api/watchdog`, `/api/models/map`, `/api/tailscale/status` all 403 with
`/api/auth/status` still 200; tailnet (Serve) loopback peer 200, tailnet peer
unpaired 403.

## Phase Q.4 (2027-01-02) — model pull jobs answered in the shell

`/api/installer/{vllm,lmstudio,llamacpp,ollama}-model` (POST) now answer in the
shell, on the same `MANAGER_JOBS_OWNER=shell` switch the install jobs use — one
owner per ledger, and these jobs share it. `/api/installer/unsloth-model` stays
on Flask: it pulls from the live Unsloth catalog, which is not ported.

The data had to come over first: `model_catalog.py`'s 40 vLLM + 58 curated GGUF
rows are now `crates/manager-server/src/model_catalog_gen.rs`, generated by
`tools/gen_model_catalog.py`; `--check` re-renders and fails if the committed
table drifts from the python module. The kinds share the tables — llama.cpp and
Ollama read the GGUF catalog — and `gguf_quant_tag` turns a curated file name
into the quant tag the Ollama script wants.

The pins that matter:

1. **Catalog first, then the script, then the download.** `model` resolves
   against the kind's table and a miss is `unknown model slug {model!r}` —
   python quotes the **raw** body value, not the trimmed slug the lookup used
   (`{"model": "   "}` → `unknown model slug '   '`). The curated `repo`/`file`
   reach the script as positional args
   (`bash scripts/generated/download_<kind>_model.sh <repo> <file-or-quant> <slug>`,
   with llama.cpp's `dest` appended); they never go through a shell.
2. **A llama.cpp `dest` is bounded, not just cleaned.** `security.safe_path`
   first (its own message: "invalid download destination …"), then it has to be a
   root GGUF already scans and be writable — a download that lands where nothing
   looks for it is a lost download. The scanned-root list comes from the shell's
   own config, so a root it cannot see fails closed. Other kinds ignore `dest`
   entirely, exactly like python.
3. **The job is listed with its display name.** Install jobs carry no `model`
   key; model jobs do, because the card re-renders the name while the download
   runs. A second pull of the same kind while one runs is a 409 naming the live
   job; the clash check runs before the catalog lookup.
4. **Neither side pre-checks that the script exists.** A missing generated script
   surfaces the way it does in python: bash exits 127, the job goes `failed`.

`tests/test_shell_parity_phase_q4.py` proves it against the running shell (6):
the four routes relay byte-for-byte with the flag off; with it on, an unknown
slug is refused 409 with python's message on all four kinds **without a call to
Flask**, the llama.cpp `dest` bounds are enforced (and not validated for other
kinds), the vLLM pull runs with the pinned argv and logs the `=== install
started` header, the job lists `kind: vllm-model` with its name, and a second
pull is refused by job id. Plus 5 unit tests in `installer_jobs.rs`
(`gguf_quant_tag` regex equivalence, slug repr, clash, dest bound) and the
generator's `--check` drift gate. Ledger: 138 routes · **103 SHELL / 35 RELAY**.


## Phase Q.5 (2027-01-02) — the five download jobs answered in the shell

`/api/installer/{media,comfyui,paiton,radiance,strata}/download` (POST) now
answer in the shell, on the same `MANAGER_JOBS_OWNER=shell` switch. These are the
media cards' model downloads — a different family from Q.4's model pulls
(`<kind>_download` vs `<kind>-model`), and they read installer.py's own tables
rather than `model_catalog.py`.

The tables came over as generated code, not transcription:
`tools/gen_model_catalog.py` now also emits `MEDIA_BACKENDS`, `MEDIA_MODELS` (18
groups / 65 entries, with `gallery` and `managed` kept because the jobs branch on
them), `RADIANCE_MODELS` (25), `STRATA_MODELS` (26) and the ComfyUI catalog into
`crates/manager-server/src/model_catalog_gen.rs`. `--check` is the drift gate;
the hand-ported radiance table was deleted in favour of it.

The pins that matter:

1. **The argv is the contract.** The two `download_*.py` scripts run under the
   SYSTEM_PY absolute path (`/usr/bin/python3.14`) — env PATH does not apply —
   and `download_media_model.py` takes the file list as ONE argument,
   `json.dumps([(path, filename, subdir)], ensure_ascii=True)`: tight brackets but
   `": "`/`, ` inside, lowercase `\u00xx`, astral display names as a UTF-16
   surrogate pair. The harness compares that string.
2. **Catalog tables decide the shape.** A media entry with `gallery` goes
   `--gallery <name> --dest <backend dir>` and needs the LocalAI binary; an entry
   with `managed: false` refuses with its display name; the ComfyUI checkout is
   resolved by an existing `main.py` (shared first) *before* the `dir` param is
   validated.
3. **Strata reads its own config.** `strata/config.yaml`'s `data_dir` wins over
   `~/.strata`, and `config/services.json` decides whether an existing service has
   to be stopped — a falsy entry still means "no service", so the service key
   passed to the script is empty. `make_service_key` is `loader + '_' + slug`,
   truncated to 40 code points **of the whole key**.
4. **Paiton's default is the startup guard.** No `model` → `vllm`, and three kinds
   share `~/models/vllm`, which is why the log says "shared vllm models dir".
   A non-string `model` reaches python's `Popen` and dies with TypeError *after*
   the job is registered — the mirror registers, then fails with the same message.
5. **Messages keep python's quirks**: `repr()` for strata (`null` → `''`),
   `str(None)` for radiance's null body value, `'media'` for an empty slug.

Gate: `tests/test_shell_parity_phase_q5.py` (relay byte-for-byte with the flag
off; with it on: job kind, argv, log header, GET `model`, the strata service-key
argv, checkout discovery, the gallery argv, the JSON argv blob compared against
installer.py's live table, and every 409).

## Phase Q.6 (2027-01-02) — the three install cards' own jobs

| route | python | shell |
|---|---|---|
| `POST /api/installer/paiton` | `installer.start_paiton_job` | `installer_jobs::handle_paiton_install` |
| `POST /api/installer/radiance` | `installer.start_radiance_job` | `installer_jobs::handle_radiance_install` |
| `POST /api/installer/strata` | `installer.start_strata_job` | `installer_jobs::handle_strata_install` |

Same `MANAGER_JOBS_OWNER=shell` switch as the rest of the job engine; all three
answer 409 for every refusal. They are NOT `_build_install_cmd` kinds: each one
owns an `_ACTIVE` slot, an id stem and a log stem (`paiton-<ts>` /
`paiton_<ts>.log`, `radiance-…`, `strata-…`) and its own clash sentence
"`<kind> install already running (job <id>)`" — the download siblings use the
`*_download` slots, so an install never blocks a download (and the harness pins
that).

Pins:

1. **`str()` versus the raw value.** Paiton's `port`/`context` go through
   `str(x or '')`, so a JSON number/bool/dict/list reaches the script as text —
   and `str()` of a container is python's **repr** (`{'a': 1}`, `[1, 'y']`), not
   JSON, so the container branch goes through `auth_write::py_repr`. `model` and
   `kv_cache` are the body value itself, and python dies **before** Popen:
   `_job_worker` writes the log header, then builds `'$ ' + ' '.join(cmd)`, so a
   non-string raises `sequence item <N>: expected str instance, <type> found`.
   N is the item's index in the *whole* argv (`[bash, script, model, port]`, so
   model=2, an added `--kv-cache x` puts kv_cache at 5), join is left-to-right
   (a bad `model` hides a bad `kv_cache` behind it), the job has already
   registered and lands in `failed` with that text, and its log keeps only the
   header line — the `'$ …'` line is what raised. `os.path.basename(cmd[0])`,
   which would have raised `expected str, bytes or os.PathLike object, not
   <type>` first, sits inside the `with Popen(...)` block *after* Popen itself,
   so it never runs. CPython 3.14 confirms the text and indices. Strata's `tag`
   is raw too (index 2), and radiance has no body reads at all.
2. **The job entry keeps the raw value.** `Job.model` is a JSON `Value`, not a
   `String`: python stores `params.get('model')` in `JOBS[job_id]` whatever it
   is, so `{"model": {"a": 1}}` comes back from `GET /api/installer/jobs` as
   that object. Strata/radiance install entries have no `model` key at all.
3. **Strata's tag is a host probe.** No `tag` → `loaders.strata.image_tag()`
   (`regen::strata_image_tag()`), `''` when the family is unknown.
4. **Radiance ignores the body** — no type-error path exists.

### The bug this phase caught: installer scripts are not generated scripts

`installer_jobs::scripts_dir()` resolved every `install_*.sh` / `run_*.sh` /
`download_*.{sh,py}` through `regen::scripts_dir()`, i.e. config/platform.json's
`generated_scripts_dir` = `<repo>/scripts/generated`. python resolves them
against `SCRIPTS_DIR = Path(__file__).parent / 'scripts'` = `<repo>/scripts`;
`scripts/generated/` holds only the `mgr_*_start/stop.sh` service pairs regen.rs
writes. With the flag on, *every* P.3/P.4/Q.5 job would have exec'd a path that
does not exist and failed instantly — invisible in the harness because its
`Shell` fixture wrote its stubs into `scripts/generated/` too and the expectations
were built from that same attribute. Both job fixtures
(`test_shell_parity_phase_p3.py`, `test_shell_parity_phase_q4.py`'s shared
`Shell`) now use `<repo>/scripts`, and `test_shell_parity_phase_q6.py` pins the
script path directly: `"$ bash <repo>/scripts/install_radiance.sh"` and
`"/scripts/generated/" not in line`.

Gate: `tests/test_shell_parity_phase_q6.py` (relay byte-for-byte + body forwarded
untouched with the flag off; with it on: script path, argv, job kind/id/log file,
`model` present for paiton and absent for radiance/strata, the str()/repr
stringification, the join TypeError family with its `detail` and log shape, every
409 clash sentence, and the install/download slot independence). The same join
correction was applied to Q.5's paiton-download mirror, pinned by
`test_paiton_pull_with_a_non_string_model_fails_in_join`.

### The second bug: same-second job ids need dict replacement, not push

Job ids are `<stem>-<int(time.time())>`, so a double click registers the **same**
id — and the same log file — twice. python's `JOBS` is a dict, so
`JOBS[job_id] = {…}` replaces the entry where it sits. The Rust ledger is a
`Vec`, and all four registration sites *pushed*: a collision left two entries
under one id, `find(id)` returned the first, so `finish_failed` and the worker's
status write mutated an entry nobody was watching while the caller's job stayed
`running` forever (probe: three POSTs in one second, two `paiton-<same ts>`, one
job never leaving `running`). Registration now goes through
`installer_jobs::put_job`, which replaces by id and keeps the original position,
like dict insertion order. Unit pin:
`tests::put_job_replaces_a_colliding_id_in_place` — the registry is
process-global under `cfg(test)`, so the test measures the colliding entry
against its neighbours, not the whole table.
