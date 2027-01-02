# Retiring `vllm-manager-backend.service` (Flask :9000) — plan of record

_Written 2027-01-01. Companion to `PORTING.md` (phase log) and `docs/replacement-map.md`
(end-state design, 2026-12-26). This file exists to answer one question: what is left
between "Flask answers :9000 and relays nothing" and "the unit is disabled"._

## 0. Naming, so we stop tripping over it

`vllm-manager-backend.service` is **this project's own Python backend** — LLM-Manager is the
fork of comwil's *vLLM Manager*, and the unit name is legacy. Measured this boot:

```
ExecStart=/home/j/LLM-Manager/.venv/bin/python /home/j/LLM-Manager/app.py   # Flask :9000
Restart=always  KillMode=process  IgnoreSIGPIPE=no
```

There is **no separate comwil deployment** on this rig: `/opt/vllm-manager` does not exist,
nothing listens on `:9080`/`:9081`, no unit references `comwil/vllm-manager`. The old frontend
unit (`vllm-manager-frontend.service`, Next.js :3000) is already `inactive (dead)` — the Rust
shell took :3000. So "deprecate the VLLM manager service" == **kill the Flask backend**, and
that == finishing the Rust port.

## 1. What the unit actually holds (measured, 2027-01-01 boot)

cgroup `…/app.slice/vllm-manager-backend.service`: anon 282 MiB, file 3,018 MiB (page cache —
reclaimable), **swap 1.38 GiB**, PSS of members 386 MiB.

| member | RSS | PSS | note |
|---|---|---|---|
| `python app.py` (the Flask server) | 107 MiB | 95 MiB | the actual service |
| `llmster` + 2 LM Studio node workers | 174 MiB | 151 MiB | supervised child; **no engine port (:1234/:1235 dark)** |
| `litellm` | 128 MiB | 122 MiB | in use (friends' LiteLLM on :4000) |
| prisma query engine (node) | 24 MiB | 18 MiB | python prisma client |
| `docker stats --no-stream` | — | — | transient samples from the watchdog loop |

Read that before promising RAM: the Flask *process* is ~95 MiB. The rest of what it "holds" is
(a) children that outlive it because of `KillMode=process` and stay charged to its cgroup, and
(b) 1.38 GiB already swapped out. What the port actually buys is: no Python interpreter + no
Flask thread pool at login, no import of ~34k lines of Python at boot, per-child cgroup caps
instead of one shared bucket, and one fewer `Restart=always` supervisor.

## 2. Already Rust-owned (as of this boot)

`manager shell` on :3000 (`llm-manager-rust.service`) with `BACKEND_ORIGIN=http://127.0.0.1:9000`:

* most reads (totals, processes, gpu, gallery, system_state, services, autostart, alerts,
  network, hermes cards, openviking, watchdog API, phone access, peers);
* **70 of 138** non-GET routes answered in the shell — `docs/route_ledger.md`
  (regenerate with `tools/gen_route_ledger.py`; the RELAY rows are the work queue);
* I.1 Model Map scan; **I.2a–I.2g** service regen + start/stop local for llama.cpp, vLLM,
  Paiton, LM Studio, Unsloth, Strata, Radiance. PORTING.md: *"Most-used relay closed by I.2g:
  radiance now answers local, Flask idles behind I.3+"*;
* **I.3** updater apply + rollback answered in the shell (`updater_write.rs`), including
  the detached self-restart primitive — the update path no longer needs Python at all.
* ownership drop-ins already on the Rust unit: `comfyui-owner`, `gallery-owner`,
  `launcher-owner`, `modelmap-owner`, `openviking-owner`, `watchdog-owner`.
* **J, M, N, O (2027-01-01/02)** — the write singletons that survived I.5 (auth tokens and
  the wall, stop-all / purge / restart, harness start/stop, model-access grants, friend
  links + `/api/fs` downloads, media/docker writes) and the whole `/api/cloud` card family
  (`add` / `remove` / `set` / `chat`, `cloud_write.rs`) answer in the shell. Every block
  carries its own Flask-oracle parity suite under `tests/`.
* **O.1's write-shape rule**: `config/cloud.json` is rewritten IN PLACE
  (`write_json_in_place_nl_io`), because app.py's `_cloud_save` truncates in place and the
  writer shape decides which failures the store can produce — an atomic temp+rename makes an
  unwritable *directory* fatal and an unwritable *file* harmless, the exact inverse.

## 3. Blockers to Flask death

| # | blocker | size / where | why it blocks |
|---|---|---|---|
| ~~I.3~~ **done 2027-01-01** | updater apply/rollback | `updater_write.rs` + `stack_backup.rs`; oracle parity in `tests/test_shell_parity_phase_i3.py` | the apply route restarts its own owner — solved with the ported detached-restart primitive + `MANAGER_RESTART_UNITS` (both engines read it) |
| I.4 | installer job engine | `installer.py` ~8k ln + `installer_worker.py` | install jobs are a thread with live progress state |
| I.5 | peers serving `/api/peer/*`, log-tail synthesis, long tail | route_ledger RELAY rows | anything still RELAY needs Flask |
| — | watchdog: **already shell-side** (F.2, `MANAGER_WATCHDOG_OWNER=shell` — the shell runs the 15 s crash supervisor / log janitor / low-disk alert). Flask keeps only `_watchdog_lite_loop` | `app.py` `_watchdog_lite_loop` (gateway-rail keepalive + OpenViking supervision) | those two rails must move before Flask can go |

The good news for I.3: the primitive already exists on the Python side and is battle-tested —
`_request_backend_restart()` (detached `systemctl --user restart *_unit_names('backend')`,
writes `CONFIG_DIR/last_restart.log`, reports only what is *observable*, `tests/
test_updater_restart_honesty.py`). Porting I.3 means porting that primitive, and the
retirement itself uses the same primitive to turn Flask off.

### 3.1 The 25 RELAY rows, sorted (measured 2027-01-02, after Q.1–Q.7)

`route_ledger.md` reads 138 routes · **113 SHELL / 25 RELAY**. The 25 are not one
block to grind through; they fall into groups, and two of them are not work at
all.

| group | rows | what it actually needs |
|---|---|---|
| **relay by design** | 2 | `/api/service/<key>/stop-harness`, `/api/gateway/routes-changed` — both reach state that lives *inside* the Flask process (chat-harness handles, gateway route state). They go to zero the day `:9000` is Rust; porting them before the flip is impossible, not merely unfinished |
| model pull jobs | 1 | ~~`vllm/lmstudio/llamacpp/ollama`-model~~ answered by the shell (Q.4: curated tables generated as `model_catalog_gen.rs`, `gguf_quant_tag`, the llama.cpp `dest` guards, shared jobs ledger). Only `unsloth-model` is left, and it waits on the live Unsloth catalog (`fetch_unsloth_gguf_files` + the token/force flags) rather than on the job shape |
| download jobs | 0 | ~~media/radiance/strata/comfyui/paiton downloads~~ answered by the shell (Q.5: the generator extended to the media/comfy/radiance/strata tables, `py_json_files` reproduces `json.dumps` argv, checkout resolution + per-kind scripts). Nothing left in this group |
| installs | 1 | ~~radiance, strata, paiton~~ answered by the shell (Q.6). Only `installer/media/adopt` — the reverse-shaped job that takes over a model already on disk |
| uninstalls | 3 | `installer/uninstall`, `radiance/uninstall`, `paiton/uninstall` — the reverse half; every probe is destructive, so parity has to come from unit tests and fixture checkouts, not live calls |
| services | 3 | `<key>/shim`, `<key>/remove`, `services/generate` |
| gateway + litellm | 1 | ~~`gateway/restart`, `gateway/name`~~ answered by the shell (Q.7, same owner flag as the key/friend/mint family). Only `litellm/router` — the regenerate entry point, whose machinery is app.py's debounced sync |
| model-access | 2 | `model-tools/<tool>/connect`, `model-access/db` |
| media backend | 2 | `media/backend/start` (85 ln), `media/backend/stop` |
| update-all | 2 | `update-all`, `update-all/cancel` — a job family the shell currently merges and relays cancels for |
| benchmarks | 2 | `benchmarks/run`, `basalt/bench` |
| model delete | 1 | `installer/model-delete` — resolves slugs against `PAITON_MODEL_DIRS` + the catalogs, then deletes; the curated table is the safety bound |
| updater/backup | 1 | `backup/restore` (91 ln) |
| diagnostics | 1 | `diagnostics/bundle` (117 ln) |
| hermes | 2 | `hermes/desktop/launch`, `hermes/webapp-access` (155 ln) |
| vllm | 1 | `vllm/estimate-max-context` (601 ln) — the single largest handler left |

Order that keeps risk flat: the destructive halves (uninstall, model delete —
unit-test parity only, never live on this box), then update-all/benchmarks (job
families the shell already has the shape of), then
services/gateway-litellm/model-access/media-backend/adopt, and leave
`estimate-max-context`, `webapp-access`, `diagnostics/bundle`, `backup/restore`
last: big, isolated, and none of them gate anything else.

## 4. Phase order

1. **I.3 updater apply/rollback + the self-restart primitive. ✅ done 2027-01-01** —
   `tests/test_shell_parity_phase_i3.py` (oracle = the Python handlers, same harness style as
   i2a–i2g) passes byte-equal on both responses and on the whole fixture state; the shell
   registers both POSTs (commit 29feacb2) but `:3000` still runs the I.2g build until the unit
   restarts, so treat them as UNDEPLOYED until `ExecMainStartTimestamp` moves. The live
   apply→restart→`/api/health` round-trip is deliberately NOT run against the real checkout
   (its `git pull` would move a working tree that carries uncommitted port work); the restart
   primitive is proven against a fixture checkout plus a throwaway systemd unit. At the flip,
   set `MANAGER_RESTART_UNITS=llm-manager-rust` and `MANAGER_UPDATE_BRANCH=rust-port` on the
   Rust unit.
2. **The two lite-loop rails** (gateway-rail keepalive, OpenViking supervision) move into the
   shell's supervisor. Then each supervised child gets a `MANAGER_*_OWNER` drop-in plus its own
   unit/cgroup cap instead of living in Flask's cgroup (§1).
3. **I.4 installer job engine.** Biggest single item. Gate: fixture-driven parity on the
   command queue + a *dry-run* install job answered by the shell (no network installs during
   the port). **Done for the install/update half (P.3, `MANAGER_JOBS_OWNER=shell`)** — the gate
   is met by `tests/test_shell_parity_phase_p3.py`, which runs the release shell over a temp
   repo whose `scripts/generated/*.sh` are the harness's own (a sleep, a success, a missing
   file). Remaining: the other job families (model downloads, benchmark runs, update-all,
   radiance pulls), which the shell currently merges into the job list and relays cancels for.
4. **I.5 peers serving + log tails + long tail.** Walk `route_ledger.md` RELAY rows to zero —
   the ledger line is the acceptance test.
5. **Flip.** Rust binds :9000 (client URLs — Hermes profiles, phone pairing, strata cards,
   `BACKEND_ORIGIN` consumers — stay stable); `systemctl --user disable --now
   vllm-manager-backend.service`; keep the drop-ins until the Rust unit's caps are proven.
   Rollback = re-enable the unit and restore one env line (`BACKEND_ORIGIN`).

**Keep the Python tree.** `loaders/`, `installer.py`, `platform_compat.py`, `app.py` stay on
disk as the *parity oracle* every `test_shell_parity_phase_*` imports. Retiring the *service*
≠ deleting the *code*: the oracle costs zero resident RAM and is what keeps byte-parity
regressions honest after the flip.

## 5. Defect found while trimming login (fixed 2027-01-01, port must not re-introduce it)

**A read-only LM Studio probe spawns a resident daemon.** `llmster` (LM Studio's app daemon,
~110 MiB RSS + two node workers ~77 MiB) had **no card autostart and no unit of its own** — it
appears in the Manager backend's cgroup at login because invoking `lms` auto-starts the daemon,
and `loaders/lmstudio.py`'s `lms ls` / `lms ps` lookups (and the old
`lmstudio-metrics-collector.service`, which runs `lms log stream --stats`) invoke `lms`. It then
lingers forever — `lms server status` answers "The server is not running", because the thing
left behind is the daemon, not a server. `KillMode=process` meant nothing could reap it.

Action taken: `pkill -x llmster`, and `systemctl --user disable --now
lmstudio-metrics-collector.service` (it only exists to feed LM Studio metrics; re-enable with
`systemctl --user enable --now lmstudio-metrics-collector.service`). Measured: swap 3.8 → 3.1
GiB, ~190 MiB of anon returned.

**Porting rule for I.2d's Rust twin:** an `lms` lookup that is not starting the card must either
run without auto-starting the daemon or stop the daemon after reading. Otherwise the Rust shell
inherits the same leak in its own cgroup. If LM Studio becomes fully on-demand, wire the
collector into the card's start/stop instead of `default.target`.

## 6. Explicitly out of scope for this plan

`platform_compat.py` (done, G.14), Windows parity (win-gate stays 0 warn), and the sub-apps
TrainCenter (:9120) / BenchCenter (:9121) — 52 routes that never enter the write ledger
because they are separate processes; they are a separate decision, not a Flask blocker.

## 7. Live RAM hazards found while porting I.3 (2027-01-01) — fix awaiting j's call

**Probing the LM Studio card charges LM Studio's daemon to the Manager's cgroup.**
The live card `lmstudio_qwen3_5_9b_q4_k_m_gguf` (loader `lmstudio`, port 45987) is
probed/listed with `lms ls --json`, and LM Studio's CLI auto-starts its daemon:
`llmster` 730 MB + two `~/.lmstudio/.internal/utils/node` workers ~190 MB. The daemon
double-forks (reparented to `systemd --user`) but **keeps the spawner's cgroup**, so it
was charged to `vllm-manager-backend.service`, whose `memory.peak` read **12 GB** against
a 6 GB `memory.max` (and `memory.swap.max = 0`). Both engines invoke it:
`loaders/lmstudio.py` (`detect`, `list_models`) and Rust (`model_loaders.rs:588`,
`hermes_card.rs:184`) — exactly the leak §5 warned the port would inherit.
Interim: killed the idle daemon (nothing was listening on :1234/:45987) — anon in the
Flask unit fell 855 MiB → 338 MiB.

Durable options (not applied — product decision):
1. **TCP-gate the passive probes** (skip `lms` unless the LM Studio server port is
   listening) and **scope-wrap** the calls that must run
   (`systemd-run --user --scope --unit=llmstudio-cli -p MemoryMax=…`) so a daemon the
   Manager provokes lives in its own capped transient unit;
2. scope-wrap every `lms` call only;
3. retire the card (the :45987 engine is llama.cpp now) — then nothing probes it.

**Second finding, same category:** the parity suite is itself a swap spike source. One
`pytest tests/ -q` process held **18.2 GB VmSwap** (matching the "swap went to like 17 GB"
report); when it ended, charged swap fell from ~35 GiB to ~3 GiB and `pswpout` for the
whole boot is only 6.6 GB — i.e. the spike is the suite, not a service leak. Future full
runs should take a capped transient scope (`systemd-run --user --scope -p MemoryMax=…
-p MemorySwapMax=0`) or run in shards; the culprit test is not yet identified.

## 8. Security defect found the day the shell took the front door (fixed 2027-01-01)

**The password wall's locality rule was inert in production, on both halves of the
stack.** `rust-live.sh verify` went red immediately after the flip: an unpaired caller
on the LAN got `200 /api/services` from the shell where Next had answered `403`. Two
independent causes, and the first was not the port's fault:

1. **Python (`app.py`) — waitress ate the header.** 0.5.626 decided locality from the
   socket and kept `X-Forwarded-For` for one direction only (a non-local entry may mark
   a caller REMOTE, never local). waitress ≥ 2.1.2 (3.0.2 here) *deletes*
   `X-Forwarded-For`/`-Proto` from the WSGI environ for any caller that is not a
   configured `trusted_proxy`, and the app configures none. Dev and the gate's own
   tests run on Flask's `app.run`, which keeps headers, so `tests/test_gate.py` had
   been green for weeks while every installed Manager treated LAN and tailnet callers
   as this machine's own browser — the "no network password set ⇒ localhost only"
   fallback enforced nothing. Fixed: `serve(app, **_wsgi_serve_kwargs(...))` with
   `clear_untrusted_proxy_headers=False` (option-gated, so an older waitress still
   boots). Deliberately **not** `trusted_proxy=`: that rebuilds `request.remote_addr`
   *from* the header and puts the writable header back in the position of socket truth.
   Pinned by `tests/test_gate.py::test_waitress_does_not_earn_the_gate_its_eyes`, which
   serves the real app through waitress instead of Flask's test client — the layer that
   hid the bug.
2. **Rust shell (`crates/manager-server`) — the relay never wrote the chain.** Next's
   rewrite appended its own socket peer to XFF; the Rust relay forwarded the caller's
   XFF and dropped its peer, so every call reached Flask as a bare loopback hop.
   Fixed in `proxy.rs::xff_for` (WSGI + websocket legs), and `wall.rs::gate_headers`
   now sends the same chain to `/api/authorize` so a route the shell answers **from its
   own state** cannot be more open than the same route relayed. Locally answered routes
   (`/api/services`, `/api/peers`, `/api/installer/status`, `/api/autostart`) now call
   `wall::gate_local_answer` before touching disk or state; backend down falls back to
   `deny_when_backend_down` (owner's machine may still see it, a remote caller may not).

Measured after both fixes, no network password on this box: loopback `:3000`
`/api/services` 200; LAN `:9000` refuses the connection (binds 127.0.0.1); LAN `:3000`
403 on `/api/services`, `/api/peers`, `/api/installer/status`, `/api/autostart`, with
`/api/auth/status` still 200 (the login screen reads it before anyone is paired);
Tailscale Serve shape: loopback peer 200, tailnet peer unpaired 403. Pinned in Rust by
`tests/test_shell_wall_xff.py` (10) plus `wall::tests` / `proxy::tests` (14).

**Consequence for j:** with no network password configured, the dashboard is now
genuinely localhost-only — a phone or tailnet browser must pair
(Settings → Phone access writes `HOST=0.0.0.0` + an `mk-` token into
`config/security.env`). That is 0.5.626's intended model; it had simply never been
enforced before this fix.

### 8.1 The same bug, everywhere (the day after, while finishing P.3)

The wall fix was one bug, not one mistake: **every** route the shell answers from
its own state has to *ask* the backend's gate, and most of them had been gated by
accident — relayed traffic passed Flask's `before_request` on the way. A scan of
registered handlers for any path to a `wall::serve_local*`/`gate*` call turned up
**seven GET routes and four writes** answered open: `/api/watchdog` (the whole
service table), `/api/models/map`, `/api/models/map/system`, `/api/models/scan`
(model paths), `/api/tailscale/status` (tailnet identity),
`/api/installer/searxng/engines`, `/api/installer/openviking/mode`, plus POSTs on
openviking mode/toggle/autostart, searxng toggle/engines and tailscale serve.
`/.shell/info` and `/.shell/probes/installer-status` — the shell's own
diagnostics, the second of which spawns subprocesses — were reachable from the
network as well; both are loopback-only now.

Fix shape: one helper, `wall::gate_shell_answer(proxy, headers, peer)` — front
walls, then the backend's own decision — so a route that used to be gated by
being relayed cannot become open by being fast. `tests/test_shell_wall_xff.py`
parametrizes **eleven** routes both ways (owner sees, remote refused): the
beginning of a surface test instead of an endpoint anecdote.

Rule for the phases still to come: flipping a route from relay to local is a
**security change**, not just a performance one. Before any ledger SHELL row
flips, grep its handler for the gate call.

---

## 9. What the flip actually changed (measured 2027-01-02)

:3000 is the Rust shell (`systemd`: `llm-manager-rust` + `llm-manager-frontend`);
:9000 is Flask, bound to loopback, kept as the data-source/owner process Flask
still holds. Two independent bugs, both found by the same page, both now fixed:

- **The wall** (§8/§8.1): the shell is the edge, so Next's
  `x-forwarded-for: $remote_addr` is written by `proxy.rs::xff_for` and the gate
  probe.
- **The export vs the runtime** (`frontend/build.sh`): the AppImage export build
  (`STATIC_EXPORT=1`) strips `frontend/app/api/[...path]/route.ts` because an
  export has no server, and `autostart` is an AppImage-only feature — but that
  file was the *implementation* of `/api/autostart` at runtime, so the shell's
  Settings autostart card posted to nothing (405 from the static file server) on
  every boot. Fixed forward: the shell serves `/api/autostart` itself (registered
  unconditionally; `MANAGER_AUTOSTART_OWNER=shell`); the exclusion now names what
  it protects (`frontend/app/api/README.md`). Lesson: an exclusion that hides a
  route from one build shape has to say which component answers it in the other.

Measured after both fixes: LAN `:3000` → `/api/autostart` 405 GET (parity with
app.py) and `{enable:true}` → `{"success":true,...}`; loopback `/api/installer/status`
200, `/api/phone-access` 200, `/` and `/login` 200 with hashed asset refs.

---

## 10. The sweep the first fix implied (same day)

§8.1 named the rule but checked it by hand. `tools/audit_gate_coverage.py` now
checks it mechanically: it parses every `.route(...)` registration in
`crates/manager-server/src/lib.rs`, then follows each handler's call graph
(through module-qualified and imported helpers, and through `return match` /
`if let` arms that a line-based grep reads as the end of a function) and reports
any route with **no path to a gate call**.

That sweep found **14 more** open handlers: the OpenViking mode/search/session
routes, SearXNG engines and serve status, Tailscale status and serve status,
`/api/models/scan` POST, ComfyUI start/stop, media start/stop, service stop,
`stop_all`, and alerts read/raise. Each now opens with
`wall::gate_shell_answer`, and their signatures grew a `ConnectInfo` so the peer
address survives to the stamp — a handler that takes `req: Request` without
`ConnectInfo` has already thrown the peer away by the time the probe runs.

The audit's one remaining hit is `ANY /api/{*rest}` — the relay catch-all, which
is correct: on the relay path app.py's `before_request` runs on the far side.

So the wall has two halves now, and the ledger has to keep both:
**every route the shell answers locally needs a path to a gate call, and every
route it relays must send the stamped chain forward.** That is the whole wall,
restated for a shell that no longer sits behind one.

