# Changelog

Notable changes to LLM-Manager. Newest first.

# [0.5.637] - 2027-01-02

**Update All started from zero every time, updated one tool at a time, and lost its answer if the browser was closed.**

Nothing was known about what was installed until the button was pressed, so the card opened empty; installed tools were updated strictly **in series**, so a sweep cost the sum of every `uv pip install` / `git pull`; and closing the tab mid-sweep orphaned the result — the window had to stay open to learn anything at all.

Fixed: one catalog (`config/update_all.json`) is the source of truth for all **32** entries — 19 CLIs plus 13 media backends — with installed, version, verdict and timestamp. It loads on boot, so the card renders full before anything has run, and every sweep or check writes into the same structure the card reads. Detection runs in a 6-thread pool with a **memoised version probe** (`config/cli_versions.json`): measured on this host, 2.2 s of probes sequential → **0.5 s** for the whole 32-row scan, **0.000 s** per status poll. A sweep now updates every installed tool **concurrently** (media backends stop first and restart once at the end), the worker holds no lock across subprocess calls so polling and cancel stay responsive, and the sweep is no longer tied to the browser: reopening the card shows updated / up to date / failed per row with version and timestamp, plus one toast naming the tools that finished. **Check installed** detects without touching anything; **Stop** waits for the tools already running instead of orphaning them; a failed probe keeps the last known state instead of reporting an installed tool as missing; a sweep whose catalog was cleared re-scans itself. The `GET /api/installer/update-all` payload carries that catalog in `tools` plus `finished_at` (the one-shot summary toast), and a new `POST /api/installer/update-all/scan` detects without updating; strings in all 10 locales; `config/update_all.json` is gitignored runtime state. 15 tests in `tests/test_update_all.py` (catalog survives a backend restart, a 6-tool sweep peaks at 3 concurrent, detect-only scan, stale catalog re-scans itself on read, cancelled sweep keeps partial results, finish toast fires once and is dropped when stale, failed probe keeps the tool installed).

# [0.5.636] - 2026-12-31

**The disk-sync from 0.5.635 went invisible on Windows: a rewrite landing in the same clock tick read as 'unchanged'.**

`test_services_disk_sync` turned Windows CI red from day one of 0.5.635: the runner resolves file times coarsely enough that two writes inside one tick keep `st_mtime_ns`, and the payloads that prove the feature (`[2000, 1400] → [3000, 1400]`) preserve **byte length**, so `(mtime_ns, size)` saw nothing and the sync no-oped — the exact stale-card bug 0.5.635 was supposed to kill, surviving on Windows only. Linux's ns-resolution mtime hid it.

Fixed: a shared `_stat_sig()` adds the **file id** (`st_ino`: POSIX inode; the Windows file-id since Python 3.8; `0` where the platform has none, degrading to the old signature) to all four stat signatures — services sync, `security.env` cache, chat-password cache, GGUF parse cache. An atomic replace always moves the file id, no matter how the clock lands. Regression pinned (`mtime` pinned + size-preserving payload); suite green on both runners.

Also: Dependabot group bumps in — huggingface-hub 2.8.0 (#36), eslint 10.17.0 (#33), and the frontend minor/patch group (#37's nine updates — radix dialog/progress/separator, framer-motion, lucide-react, next + eslint-config-next 16.5.3, tw-animate-css — reapplied verbatim after that branch conflicted with #33 and Dependabot's branch API left no way to regenerate it); `tsc --noEmit` and `next build` clean.

# [0.5.635] - 2026-12-30

**Card params never reached the card: every Set wrote the file, and the process that restarts cards read its own boot-time copy instead.**

The promoted Rust-shell write routes (config / settings / vram / gpus / max-model-len / kv-cache / cpu-offload / strata-params / reset-params) made `services.json` a **two-writer file** — the shell's half was byte-verified, but the backend never *re-reads* it: `SERVICES` was built once at import, forever. Start/Stop still belong to Python (process control moves in F.2), so every Start regenerated the container script from the cache as it stood at backend boot: the per-card **VRAM floors** the card was set to landed on disk, Set answered success — and Start baked the stale values anyway. On this machine the 32 GB card's floor sat frozen at 2000 MiB (base 1400 + 600 hold from the boot-time list) while the 16 GB card's floor happened to equal the base, which is what made it look like one card misbehaving. And the relayed `GET /api/services` echoes that same cache, so the card's inputs snapped back to the old numbers right after a successful Set.

Fixed: `sync_services_with_disk()` — one `stat()` guarded by `(st_mtime_ns, st_size)`, run before every `/api/` request and every watchdog tick. On a mismatch the file is re-read into the **same** `SERVICES` object (clear+update, so threads holding the dict see the fresh cards) and a load failure keeps the live cache rather than letting a half-written file blank the dashboard. `save_services_config()` restamps after its own atomic write, so self-writes stay a cheap stat. This is the mirror of 0.5.634's `_write_json_atomic`: that made the file safe for the shell to *read*; this makes the backend notice the shell *wrote*. 5 new tests (external write seen on next sync, unchanged-file no-op, self-save restamp, corrupt write keeps cache, route-level Set→GET visible without a backend restart); full suite green.

# [0.5.634] - 2026-12-27

**Backfilled with 0.5.635 — the release commit bumped only VERSION, so this entry is written now.** Three fixes about what other processes can read, and who owns a port.

`_write_json_atomic` (temp + fsync + `os.replace`, owner-only, no temp left behind): the Rust shell now reads `services.json` and friends from its own process, and the old writer truncated the file to zero before refilling it — a shell read landing in that window got empty or half-written JSON. The listener that bound a port owns it: Windows has no wildcard/specific bind-overlap rule and `SO_REUSEADDR` — the default `http.server` sets — *allows* another socket to take a bound port, so a Rust shim and a Python shim (or a restart racing a shutdown) could split-serve one public port while `/stats` called both healthy; `SO_EXCLUSIVEADDRUSE` before bind mirrors `manager-net::bind_owned`. `manager stop` could never match the Rust shell `launcher.ps1` started (cmd leaves both quotes in the child's command line, and the stop token missed that shape — stop reported success while the shell kept the dashboard port); tokens carry the subcommand and match both quoting shapes. And the boot autostart toggle armed the Next frontend instead of the shell holding the port.

# [0.5.633] - 2026-12-24

**The Manager was starting LM Studio on its own. A stopped card could not stay stopped.**

Any `lms` command — even `lms ps --json`, the metrics probe — auto-starts LM Studio's daemon when it's down. And the polls were status-blind: the dashboard metrics endpoint, and the background work-timer that calls `_lmstudio_metrics()` for every lmstudio card regardless of state. So `lms daemon down` (or a Stop's cleanup) was undone about 20 seconds later by the backend itself: llmster reborn inside the backend's own cgroup, silently — no watchdog print, no `lmstudio.log` write, no journal line — ~1 GiB of daemon and node backends on a host where nobody had opened LM Studio in weeks.

The gate: `_lmstudio_daemon_present()` asks psutil — llmster, or the GUI binary standing in for it — before any `lms` argv is built; a daemon that isn't there is never probed with the CLI. `_lmstudio_metrics` then falls back to the port check, which honestly says no. Windows keeps its existing probe untouched; if the process walk itself fails the gate falls open, so metrics go back to the old CLI probe rather than go dark. The card's own start script still brings the daemon up (`lms daemon up` → server → load), so on-demand launch is untouched.

# [0.5.632] - 2026-12-24

**A machine with no systemd got a 500 where the autostart toggle should have said "no systemd here". Two tests also stopped reading the host they ran on.**

`_autostart_units()` asked `systemctl --user is-enabled …` before asking whether `systemctl` exists at all. On a host with no service manager — a container, WSL1, any non-systemd image — the OS answered `FileNotFoundError`, and `GET /api/autostart` returned a 500 instead of the honest `platform: 'none'` message the very same function writes a few lines later.

The test that claims to pin that answer (`test_a_host_without_systemd_cannot_answer_the_question`) was green for the wrong reason: it patches `shutil.which` to return nothing, but on a Linux runner a real `systemctl` still sits on the PATH, so nothing raised. The first environment where the seam showed up was the Windows runner — `FileNotFoundError: [WinError 2]` — and the two neighbouring tests, which never pinned `IS_WINDOWS`, silently took the task-scheduler branch and asserted systemd unit files (`families: []` where two families were faked).

That is red on `4d9b345` (0.5.630), which sat unpushed until today: it added the file, so today was its first Windows run. Fixed in `7638e78`:

- the unit read is guarded by `shutil.which('systemctl')` and answers with nothing — which is what makes `platform: 'none'` reachable instead of unreachable-but-claimed;
- every systemd-path test pins `pc.IS_WINDOWS` rather than inheriting it from the runner, the same red-and-green class as 0.5.627's clock test;
- a new test fails outright if anything asks a service manager that is not installed.

Windows behaviour is unchanged for users: the Windows branch returned before the POSIX call, so nobody's Settings page was broken — this was a Linux-host defect wearing a Windows CI costume. 839 tests pass locally; `backend (ubuntu)`, `backend (windows)` and `frontend` green on `7638e78`.

# [0.5.631] - 2026-12-24

**A snapshot member name could write anywhere the backend user could write. Reported through private disclosure by @Cherry7593 — confirmed, fixed, credited.**

The restore allowlist (`_check_backup_members`) asked one question of a `config/` member: does the name contain `..`? An absolute remainder contains none. And the write path was `dest = (CONFIG_DIR / m.name[len('config/')])` — in `pathlib`, `Path('/a/b') / '/etc'` **drops the left side**: the destination becomes `/etc`. So one member named `config/<absolute path>` wrote that file wherever the manager backend — the user running it — had write permission. It is not an anonymous remote entry: it needs someone who can already call restore, which is why it scores medium. But it does turn "restore a snapshot" into "write anywhere".

Reproduced against the real route in a sandbox (config dir in a temp tree, victim path outside it) on 0.5.630 before the fix:

```
route status : 200   {'success': True, 'message': 'Stack restored...'}
victim exists: True   'PWNED by a tar member name'
config dir   : only the pre-restore snapshot — the payload never landed inside it
```

Windows has the same shape one step earlier: a member like `config/C:/Users/…/Start-Programs/x.json`. `Path('/config') / 'C:/x'` resets on Windows the way `Path('/config') / '/x'` resets on POSIX, so the `..` screen misses both.

Config members are now resolved against the config root and refused unless the resolved destination stays inside it — `abspath` + `normpath`, then a `realpath` pass, so an escape cannot ride a symlink that already lives in the config tree either. The guard rejects the whole archive **before anything is written** (a partially applied restore is a half-broken config), and the write loop re-checks each destination as a second net. The manifest half is deliberately unchanged: manifest members stay name-checked, because their contents are parsed as JSON and never written to disk.

6 new tests in `tests/test_restore_config_member_escape.py`: the guard refuses an absolute remainder and a `..` remainder; the route answers 400 and leaves nothing outside the config dir; drive-absolute, `config//…` and `config` itself refused; writing through a symlink in the config tree refused; and the half that must keep working — genuine snapshots, nested config dirs plus the old Windows backslash member names from 0.5.598 guests — still restore, with a byte-for-byte round-trip of a real `make_stack_backup` archive as the check, because a backup that cannot be restored is theatre.

Also: the earlier private report from @ucsurf (0.5.584 and earlier: one `X-Forwarded-For` header walked the `MANAGER_TOKEN` wall, GHSA-7vq4-xc35-48cg, CVSS 8.8) was re-checked against the current code and was already closed by 0.5.626 — locality comes from sockets, not headers. Its advisory now carries patched-version 0.5.626 and the reporter's credit.

# [0.5.630] - 2026-12-24

**Backfilled with 0.5.635 — the work was squashed into the release commit, so this entry is written now: one switch decides how the Manager starts at boot, on both OSes.** One Settings toggle drives `GET/POST /api/autostart` and writes the real boot units — systemd user units on Linux, Task Scheduler on Windows — so "start at login" is decided by the Manager instead of half-inherited from whatever the desktop happened to launch; the AppImage `AppRun` also stopped leaking a foreign instance's venv/config into a desktop-launched Manager. `tests/test_boot_autostart.py` (340 lines) pins both OS shapes.

# [0.5.629] - 2026-12-23

**Media Curation showed the thumbnail, and pressing play did nothing — the codec probe trusted the engine's own answer, and the engine was lying.**

Reported from the desktop AppImage (PyQt6 QtWebEngine) and reproduced in a second engine on this box. The server side was innocent, measured first: `206` with correct `Content-Range` for leading, **suffix** (`bytes=-1024` — the shape Chromium uses when the moov sits at EOF) and middle ranges, correct MIME on `:9000` and through the `:3000` wrapper, and `/api/media/gallery/preview` producing a valid VP8/Opus WebM in 26 ms. The failure was in the window: `canPlayType('video/mp4; codecs="avc1.42E01E"')` answers `'probably'` on builds whose media pipeline then **cannot decode the file at all** — the `<video>` element sits at `readyState 0` forever, fires **neither `loadeddata` nor `error`**, and since the 0.5.619 mp4→WebM fallback chain advances on `onError`, a silent stall advances nothing. No message, no play, exactly "I click play and nothing happens."

A `canPlayType` string is a self-report; the only honest signal is a decoded frame. The backend now generates a **0.3 s black H.264/AAC clip** once (`config/media-previews/codec-test.mp4`, baseline profile, `+faststart` so the load needs no seeks) and serves `/api/media/gallery/codec-test.mp4`; when the heuristic says *yes*, the card decodes that clip and demands `loadeddata` within 3 s — and a **4 s stall watchdog** in the lightbox covers the case the probe cannot: an engine that decodes a 32×32 baseline clip but wedges on a real 1440p high-profile file (hardware-decode-path gaps). The watchdog walks the source chain with no event at all, and even promotes a file-only chain to the WebM copy once (`forcePreview`). 404 on the clip (no ffmpeg on the host) leaves the old heuristic, which is what existed before. Both paths land on the same `preview_for` WebM that already plays in QtWebEngine. 3 new tests (probe clip absent without ffmpeg, generated exactly once and cached, route registered as the card hard-codes it).

Also riding this release (landed as `9ced89e`): the dashboard's ComfyUI tracker had been tracking **only the first instance** it found, so a dual-GPU render — one ComfyUI per card — showed the second card as doing nothing, and looked like the multi-GPU setup had broken. `_find_comfyui_servers()` now feeds per-instance status and stats across every instance. And gallery tiles were labelled by the **output key** (`images`) instead of the artifact that actually landed, which is why tonight's videos announced themselves as images.

# [0.5.628] - 2026-12-23

**The Diagnostics Bundle was hollow on Windows: no launcher lines, no memory numbers, and a per-service summary of three nulls.**

Downloaded the bundle from the VM guest to check something else: the endpoint itself is fine there (2.4 KB zip, every member present, secrets redacted, meta stamped `1e01bb9-202612231820`). Then the contents were read.

`config/generated-scripts.txt` said `(none)` on a machine whose only card has `mgr_llama_cpp_ivonnet_0_8b_q4_k_m_gguf_start.ps1` and `..._stop.ps1` sitting in `scripts/generated` right now — `loaders/base.py` names the generated scripts `ext = '.ps1' if IS_WINDOWS else '.sh'`, and the bundle globbed `*.sh` and nothing else. The generated command lines are the single most useful thing a Windows report can carry, and every Windows report had been shipping without them.

Two more of the same shape in that one function: `system/meminfo.txt` was read out of `/proc/meminfo` inside a bare `except: pass`, so on Windows the member quietly vanished — a report about an out-of-memory story with no RAM numbers — and `meta.json`'s service summary printed `kind`/`state`/`port`, keys a generated card does not carry (`loader`, `default_params.port`, runtime state live elsewhere), so each entry came out as three nulls even while the card was up.

Now the glob takes `.sh` **and** `.ps1` on any OS, still leaving the generated `.key` and `.pid` siblings out — that directory holds key material; memory text comes from a `_diag_memory_text()` helper that reads `/proc/meminfo` when it exists and falls back to `psutil` (already a dependency) when it does not, rather than an `if IS_WINDOWS` block that would have written a duplicate `system/meminfo.txt` entry on any box with both paths live; and the summary reports `loader`, `port`, `model` plus `status`/`pid` from the same `check_service_status()` the dashboard cards use. `meta.json` also carries `executable` and `prefix`: on the uv-created Windows venv the interpreter the scheduled task launches is a trampoline, and the process that actually owns `:9000` is its base-Python child — worth stating in the report, because that is exactly the thing a remote diagnosis gets wrong.

5 new tests: `.ps1` scripts reach the bundle while `.key` contents do not, `/proc` preferred when present, psutil shape when absent, the bundle carries a non-empty memory member, and a card's summary carries real values. Green locally (813 pass); the same fetch on the guest is the check after it takes this release.

# [0.5.627] - 2026-12-23

**One test timed itself with wall clocks and compared two durations, so a loaded Windows runner could — and did — fail a route that was behaving.**

Pushing `v0.5.626` fired two `Tests` runs (the branch push and the tag push). `#454`'s `backend (windows-latest)` job came back red on `test_stale_snapshot_serves_immediately_and_refreshes` → *stale hit should not wait on the sweep*; `#455`, same commit, same minute, went green on both operating systems. Nothing in the product differed between them.

The assert was `stale_ms < first_ms / 2`, with `first_ms` measured around a fake sweep that sleeps 0.5 s. On an idle machine that ratio is ~500:1 and unlosable. On a runner sharing cores with the rest of the suite, the stale request — which spawns a thread and returns the cached copy — can be descheduled and cost a few hundred ms, and the assert fails while the route does exactly what it should. Same shape as the two quiet-machine tests fixed in 0.5.621; this one had just been passing on luck.

The rewrite asserts **order** instead of duration. The fake sweep now blocks on an event the test holds: the stale request runs on its own worker thread, `join(timeout=5)` returns while the sweep is still parked inside the fake, and `assert not worker.is_alive()` is the proof the request did not wait on it. A route that refreshed inline would sit in that fake until the test released it, so the failure mode is deterministic rather than a coin flip — confirmed with a throwaway negative control that patches the refresh to run inline and watches the worker stay parked. The test still asserts the sweep actually ran and that a second trigger does not stack while one is in flight. The 0.5 s sleeps are gone, so the file dropped from ~2.7 s to ~1.5 s.

Verified on the Windows guest while cutting this, since it was three releases behind: `install-manager.ps1` off the release page took it **0.5.617 → 0.5.626** in place (stamp `1e01bb9-202612231820`, both scheduled-task services back with `:9000` and `:3000` listening), and the 0.5.626 locality wall re-probed there answers **403** to every header-bought shape from the LAN — bare, `X-Forwarded-For: 127.0.0.1`, `XFF + X-Manager-Proxy + X-Manager-Remote` forgery, a proxy chain, `X-Forwarded-Host` — on both ports, while **200** stays true for a token header, `?token=` pairing, gate-exempt `api/auth/status`, and every loopback path inside the guest. The 0.5.602 local-browser switch flips both ways there too: ON gives `:3000` API 403 / page nav 200 / `:9000` still exempt / token unlocks; OFF returns `:3000` to 200.

No new tests; 808 pass.

# [0.5.626] - 2026-12-23

**The password wall had a door that opened on one header: `X-Forwarded-For: 127.0.0.1` from the LAN handed over the whole API with no pairing.**

This came out of the CodeQL triage rather than the scan. The audit had six open alerts and none of them were this; reading the wall to decide which alerts were real, I probed the live dashboard port on this box — phone access ON, `HOST=0.0.0.0`, no pairing — with read-only `GET /api/services`:

| request to `:3000` (dashboard port) | before | after |
|---|---|---|
| LAN, no headers | 403 | 403 |
| **LAN, `X-Forwarded-For: 127.0.0.1`** | **200 + full service list** | 403 |
| **LAN, that XFF *plus* forged `X-Manager-Proxy/Remote`** | **200** | 403 |
| LAN, `XFF: 127.0.0.1, 192.168.1.170` | 403 | 403 |
| LAN, `XFF: 8.8.8.8` / tailnet-shaped | 403 | 403 |
| LAN → `:9000` direct with forged stamps | 403 | 403 |
| owner's browser → `:3000`, loopback | 200 | 200 |
| LAN → `:3000` **with the real token** | 200 | 200 |

The reply body was the real payload (`{"success": true, "services": [...gpu_memory_utilization...]}`), not a landing page — and `:3000` is the *public* face of everything (`tailscale serve` points at it), so this was not a dev-port curiosity.

**Two layers each asked "who is behind me?" by reading a header the client writes.** `manager-server.js` stamped `x-manager-remote = first(XFF) || socket peer` — a client-supplied value preferred over the one fact the kernel knows. And the gate in `app.py` took `XFF[0]` as *evidence of locality* whenever the socket was loopback. Because the Next rewrite proxies to the backend on a **loopback socket**, the socket never distinguishes "my browser" from "a device on my LAN" — the header was the only separator, and the header is whatever the caller typed. The `X-Manager-Proxy: 1` marker didn't save it either: that too is a header anyone can send.

**The fix makes locality come from sockets only.** X-Forwarded-For is now read in **one direction — to mark a caller remote, never to mark one local** — and every entry counts, not just the first, so a chain like `127.0.0.1, 192.168.1.9` (what a real proxy appends to a forged first hop) reads as remote. The wrapper stamps the peer of **its own socket** and ignores client XFF *unless the socket that connected to it is itself loopback*, which is the single case where an upstream hop writes XFF authoritatively. The wrapper overwrites the stamp, so a forged `X-Manager-Remote` is inert — no shared secret between the two processes was needed, and none was added. `_clean_ip` / `_loopback` replace four hand-rolled parse blocks; 127/8 and `::1` are now the same answer in all of them (the old code only knew `127.0.0.1` and `::1` literally, so `127.0.0.53` and a plain `::ffff:127.0.0.1` disagreed between layers).

**Tailscale is the path that had to keep working, and it does.** Serve connects on loopback and stamps the tailnet peer; that stamp now marks the caller **remote** (as before) so it pairs with the token — verified: `compute2.tail641563.ts.net:9443` still answers 403 unpaired, and the owner's browser arriving through the proxy keeps its exemption, with and without the XFF entry Next appends itself. Measured after deploy: both forged shapes that were 200 are now 403, while loopback `:9000`, the owner's dashboard through `:3000`, the tokened LAN call and the `?token=` pairing page all still return 200.

**6 new gate tests** pin the whole matrix, including the two regressions this fix must *not* cause (owner's browser through the proxy, and a local script hitting `:9000` with loopback XFF noise), plus a source pin on the wrapper: if it ever goes back to `xff || socket peer`, the suite fails. `tests/test_gate.py` is 39 tests.

**Same release, CodeQL #349 finished properly.** `get_hermes_webapp_link` and `_webapp_profile_from_args` called `safe_token(profile)` and **threw the result away**, then put the raw request string into `hermes webapp -p <profile>` argv. A validator whose output is discarded is not a boundary; both sites now bind the validated name (`profile = safe_token(...)`), which also ends the taint flow the analyzer was tracking. `tests/test_profile_argv_bound.py` (17 tests) pins that the argv carries the validated value, not the request value.

**Triage of the remaining alerts** (the gallery ones were already answered in code, the finding is in `media_gallery.serve_media_file`'s comment): `py/path-injection` #350–#353 sit on `send_file` / `thumb_for` behind the serve-path guard added in 0.5.619 — a path must resolve under a curated root, so the taint is stopped upstream of the sink; #354 (`py/command-line-injection`, ffmpeg preview) is an argv **list** with no shell anywhere, and its input is that same guarded path. Dismissing those with the guard named is honest; the one that was genuinely open was #349, and the header-locality hole that the scan never saw.

**Deploy note:** the wrapper half lives in `frontend/.next/standalone/server.js`, which `frontend/build.sh` installs from `frontend/manager-server.js`. On this box it was copied and both services restarted. An AppImage or packaged install only gets it when its frontend is rebuilt — the backend half (XFF cannot buy locality) is in `app.py` and protects a stale wrapper as long as the wrapper stamps *something*, so an old frontend degrades to "LAN blocked, owner's own browser asked to pair" rather than to the bypass.

**808 passed, 108 skipped.**

# [0.5.625] - 2026-12-21

**The LiteLLM gateway was load-bearing for everyone except the person running it, so nobody was watching it — and it was never the RAM hog it was blamed for.**

The question that opened this was a boot footprint of ~8.5 GB on a CachyOS desktop, with the proxy as the obvious suspect. It isn't: measured on this box, the LiteLLM proxy is **797 MB in one process** — beside the model engine's **33 GB** (`strata --serve`, plus 1.2 GB of OpenViking and 0.7 GB of llmster), the proxy is a rounding error. What *was* real is a seam nobody had to notice. The dashboard's Model access card answers fine with the gateway stopped (`success: true, gateway_running: false, keys: []`, route table empty), and every locally bound Hermes profile dials its engine directly — `strata` and the default profile both sit on `127.0.0.1:8000`. **Nothing on the box cares whether :4000 is up.** The people who do care are a paired phone and a friend's Hermes, whose only model endpoint is the tailnet rail, which proxies straight to that port with no fallback. So a reboot left the box looking perfectly healthy while every chat that isn't this machine got a bare 502, and no alert ever fired because nothing local failed.

That was partly by design: 0.5.569 decided route refresh must never conjure a stopped proxy ("*written: routes saved, proxy stopped — nothing to bounce*"), which is right for a solo operator paying 797 MB for nothing. The correction is to make that choice depend on whether someone is dialing:

- **Demand decides it.** `_gateway_demand()` counts friends and paired devices — the rail's whole audience. No demand: the gateway stays down and keeps its RAM, and the Model access card says so ("*no friends or paired devices dial this rail*"). Demand: the proxy is kept up at backend start, on the existing watchdog's own tick (~60 s), and after any route refresh, so a crash or a reboot self-heals instead of waiting for someone to open the LiteLLM card and press Start.
- **Intent still wins.** A manual **Stop** is honoured for the rest of the session (`suppressed`) — seamless must not mean unkillable — and the next backend start re-arms it. The card explains which state it is in ("*kept down because you stopped it by hand*") so the watchdog is never invisible magic.
- **A failure is named, once.** A proxy that will not come up gets a 120 s launch cooldown and one alert bell (at the 1st, 10th and 50th failure), not a launch loop and not a silent 502. `/api/model-access/status` now carries `keepalive: {demand, reason, suppressed, fails, attempts, cooldown_s, listening}` — the answer to "do I even need this?" without an experiment.
- **Not automated on purpose:** the Tailscale *serve* rule. If the rail was never published, a running proxy changes nothing for a friend — but auto-publishing a port is a network exposure the user should choose, so the card keeps its Publish button and the watchdog leaves it alone.

**A test that could only pass in isolation, caught by its own pollution.** Adding the keepalive tests, the file went green alone and red in the full suite. The cause was 0.5.569's debounce thread: `test_debounce_collapses_a_burst` spawns it with a 5 s delay, the test finishes, monkeypatch undoes the stubs, and the thread then wakes into the **real** `_litellm_sync_routes` and the real keepalive — mutating the launch recorder and cooldown clock of whichever test happened to run next. It also meant a test run on this machine could have launched a real proxy. The helper now shrinks the debounce to 0.05 s so the thread finishes inside its own test, pins `friends.json` / `model-access-pairing.json` to the test's temp dir, stubs the keepalive by default (with one symbol to un-stub for the tests that want the real decision), and an autouse fixture drains any surviving `litellm-routes` thread. Same class of bug as 0.5.620/0.5.621: a green run that only held because of what else wasn't running.

7 new tests (21 in that file now) cover: no demand never launches, a friend or a paired device does, a running gateway is left alone, cooldown stops a launch loop, a manual Stop holds and only a Stop on *this* backend sets it, and the status payload explains the decision. **785 passed, 108 skipped.**

# [0.5.624] - 2026-12-21

**The model catalog was sized to one machine — the machine that builds it — and that is the wrong reference for a tool other people run.**

It started as "add Gemma 4 to every backend card, add Mistral's December release, and check what else is current." What came back was a policy problem: the catalog carried no DeepSeek at all, no Mistral 5 *Flash*, no Nemotron Labs Cascade 3, and its biggest GGUF entries were the ones a 32 GB card could hold. The correction, stated in the file's own comments and now enforced by tests: **list the newest releases at every quant rung their repo publishes, label each row with the repo's measured bytes, leave `vram` unset when a model is multi-card or host-RAM territory, and let the person using the Manager decide.**

Sizes come from the HF tree API, and the probe had to follow the tree's **pagination**: a recursive listing stops after the first page, which silently undercounts a 48-shard MoE across quant subdirectories — the same class of miss that let a row advertise `~20 GB` for a 32.6 GB payload. Per-directory sums are what the labels now match, verified row by row against the live repos.

- **Gemma 4** reaches every card that can serve its file type: each GGUF row lands on the KoboldCpp, llamafile and LocalAI cards, each safetensors row on SGLang and TensorRT-LLM (the media rails are *derived* from the two hand-written lists, so a family should never need a third list). The 31B got one row per card size — 16 / 24 / 32 / 48 GB — and the old row's size label was corrected to its real payload.
- **Mistral 5 Flash (NemoChonk 422B-A24B, Dec 18)**: the big sibling of the Nano already in the catalog, ungated, published pre-quantised — vLLM 258 GB, ggml-org GGUFs at MXFP4 233 GB and Q2_K 192 GB, with the `mmproj` vision projector and `mtp` speculative head noted as sidecars that are not auto-fetched.
- **DeepSeek V4.1 Flash 1214 (Dec 14, MIT, 763B-parameter vision MoE)**: the first DeepSeek row in the product. Its official checkpoint is already ~0.67 bytes/param, so the official repo *is* the cheap rung (510 GB), and Unsloth's four rungs follow at 507 / 395 / 335 / 233 GB — sharded inside per-quant subdirectories, so the globs carry a leading `*` like the Inkling 2 Small rows. The row comment records that this repo's advertised parameter count and its file sizes disagree (its `Q4_K_XL` and `Q8_K_XL` directories weigh the same), so the label is a measured download size, never a bits-per-weight claim.
- **NVIDIA Nemotron Labs Cascade 3 30B-A3B (Dec 19, Mamba2/MoE hybrid, 3B active)**: NVIDIA ships BF16 only (63 GB), so the 4-bit rungs came from the community ladder — IQ4_NL 18 GB, Q4_K_XL 23 GB, Q5_K_M 26 GB — and those three do reach the KoboldCpp, llamafile and LocalAI cards, which is what a 3B-active MoE should get.
- **nvidia/Qwen4-35B-A3B-NVFP4 (Dec 17)**: NVIDIA's own 47 GB NVFP4 build, added beside RadixArk's rather than replacing it, so an install already keyed to the old slug keeps its bytes.

Deliberately left out: hubs, fine-tunes and re-quant aggregators with no first-party repo and no established quant mirror behind them — those belong in the hub browser, not a curated card.

Two guard files came with it. `tests/test_gemma4_catalog_coverage.py` pins both halves of the derivation (rails carry the family; size labels stay inside the card class they claim) and the 31B ladder. `tests/test_big_moe_catalog_coverage.py` pins the new rule from the other side: a big release must keep **multiple** quant rungs, must not claim a card class it cannot fill, and a small sibling like Cascade 3 must never be quietly dropped from the rails by a size gate. Known boundary, stated rather than hidden: the rails cap at 40 GB (GGUF) and 64 GB (safetensors) and skip sharded globs, so the 200–500 GB MoEs are served from the llama.cpp and vLLM cards, not from KoboldCpp.

8 new tests; 776 pass.

# [0.5.623] - 2026-12-21

**The search wiring shipped hours ago and broke extraction on every profile it wired — and the card stayed green, because search was the half that worked.**

0.5.622 writes `SEARXNG_URL` and `web.search_backend: searxng` into a new profile. Hermes resolves
**extract** separately: with no `web.extract_backend` pin it autodetects, and the ladder in
`tools/web_tools.py::_autodetect_backend` walks keyed vendors, then the managed gateway, then
`SEARXNG_URL` — a **search-only** provider — *before* the keyless free tier. So the keyless rung
was never reached and `web_extract` answered "SearXNG is a search-only backend and cannot extract
URL content" for every URL. It is a typed config error raised before any call, which is exactly why
Hermes' keyless rescue never fired, and why the card stayed green: search was fine.

It surfaced by doing the work: a price-research question needed four paywall-free analyst pages, and
every extract failed while `web_search` was returning 14 results in 765 ms through the same
container. Pinning `web.extract_backend: keenable` on the affected profile (keyless tier, no API
key; the ring is keenable → exa → parallel → firecrawl) returned the URL that had just refused —
7,058 characters clean — and file tools cannot write Hermes config, so the pin goes in through
`hermes config set`.

`_apply_searxng_auto` now writes that pin next to the search pin, **only when nothing else could
serve extract**: `_searxng_extract_pin_needed` reads the passed environment and the profile's own
`.env` for the vendor keys that sit *above* searxng in that ladder (tavily, perplexity, exa,
parallel, keenable, firecrawl) and stays out of the way when any is set — pinning keenable over a
keyed vendor would downgrade a better choice. The one rung nothing outside Hermes can see is the
managed Nous Tool Gateway: a profile on that route gets a needless pin, and `hermes config set
web.extract_backend` clears it. Surveyed this box afterwards: 5 profiles, exactly 1 had
`SEARXNG_URL`, and it is pinned and re-verified live.

3 new tests (keyed-vendor suppression from both the process environment and the profile `.env`,
and the missing/empty-`.env` cases that must still get the pin); 770 pass.

# [0.5.622] - 2026-12-21

**The SearXNG card deployed green while search stayed broken, and its engine list was a guess.**
Both gaps surfaced by following one query end to end: raw SearXNG JSON → what the harness's own
formatter shows → the profile's real `web_search` call.

Nothing ever connected the card to the chats the Manager creates. `_ensure_hermes_profile` and its
three siblings auto-wire VCC and OpenViking on creation, and had no search wiring at all, so
`SEARXNG_URL` and `web.search_backend` never reached a generated profile's `.env` / `config.yaml`,
and every harness chat searched through Hermes' keyless scraping fallback — the same path that gets
it rate-limited. `_apply_searxng_auto` now sits beside the other two auto-wires and fires only when
`detect_searxng()` reports installed **and** running **and** `api_ok`, so a half-up container never
points a chat at a dead backend; it runs on creation only, so a search provider picked by hand is
never overwritten, and a detection exception is swallowed, because chat must not fail over search
plumbing. Measured after pinning one profile by hand: **14 raw results in 765 ms, zero API cost,
every URL direct**.

The deploy template enabled `bing`, `brave` and `yahoo` and left the image's other ~80 engines on.
An isolation probe (one engine per request with `format=json`, so attribution cannot leak between
engines) found: bing 10 results / 0 unusable URLs; yahoo 7 / 0; **brave 25 results, 20 of them
`http:///go/v1/<token>`** — scraped Brave hands back relative redirect paths, and with no
`server.base_url` SearXNG filled the host with nothing; duckduckgo and qwant answered 403 *unusual
traffic*; google cse answered *No API key*. The template now enables bing and yahoo and disables
those four, each with the reason written next to it.

`general.contact_url` was never set, and this build refuses to register **wikipedia and wikidata** —
both default-enabled — without it, logging `engine setup was not successful` for each on every
start. With it, startup errors fall to just `ahmia` and `torch` (Tor-only engines, expected without
Tor), enabled engines go 80 → 77, and a plain query answers **17 results in 789 ms with 0 unusable
URLs and no unresponsive engines**.

The install smoke test stopped asking only *is there a `results` key?* It now reports what the sample
query actually returned — engines answering, result URLs total, how many arrived with an empty host,
and a `WARN` pointing at the engine panel when that count is not zero. A metasearch engine that
answers with unusable links is worse than no search at all, and liveness had been standing in for
quality.

`tests/test_searxng_search_wiring.py` (6 tests): wires when the container is fully up, no-ops when
it is absent or half-up, survives a `detect_searxng` explosion, asserts that **all four**
profile-creation helpers wire search next to their other auto-wires, and pins the template's engine
set plus `base_url` and `contact_url` — the last one caught a real miss while the test was being
written, since the `contact_url` fix had been made live and never back into the script. Full suite:
**767 passed, 108 skipped**. No Windows behaviour changed: SearXNG is Docker-only and the Windows
media backend list has no card for it.

# [0.5.621] - 2026-12-20

**A restart test that could only fail on a loaded runner.** The `Tests` run on v0.5.620 went
red on the tag and green on `main` — same commit, same tree — with exactly one failure:
`test_a_fast_restart_failure_is_reported_not_swallowed`, on `backend (windows-latest)`,
reading `assert (False is True)`. No product code was involved. The test stands in for
`restart_manager_windows` with a child process that dies immediately, then asks
`_request_backend_restart` to notice — and it shrank the notice window to **1.0 s**, polled
every 0.4 s, against the 3.0 s production actually uses. Process creation on a runner already
busy with 844 other tests can exceed a second, so the child had not exited by the time the wait
loop gave up; the code answered its honest third arm, *"still running after 1s: the restart was
issued, not confirmed"*, and the test's claim that it had failed died. Three sibling tests had
the same shape, and all four launched their child through `sh`, which on `windows-latest` means
Git's `sh.exe` rather than anything the OS guarantees. The child is now the test's own
interpreter (`sys.executable -c`), present on both shards with no shell in `PATH`, and the
window in these tests is 10 s: the loop returns on the first poll after the child exits, so the
room costs a fraction of a second when things work and removes the race when they don't. The
production 3.0 s stays where it is — for a restart that genuinely is still running, "issued,
not confirmed" is the correct answer, and it was only the tests that asserted they could see
the child dead. The same lesson was sitting in the peers tripwire: `test_real_peer_store_never_touched`
tolerates a changed `config/peers.json` mtime when a live Manager owns the write, and it asked
`/api/system` — a route that walks processes, GPUs and endpoints — with a **1.5 s** client
timeout. On a box already running 760 tests that answer can arrive late, "no Manager" is
assumed, and a legitimate live write reads as a test writing to the real store. The probe now
takes 6 s and tries three times before answering for the port; with nothing listening it still
fails all three and keeps its teeth on CI. Nothing user-facing changed.

**Pass 16 of the Windows parity plan**, with the timings Pass 15 asked for: on the guest,
`hermes webapp --no-open --skip-build` mints in **2.6 s** warm and **16.7 s** after the `:9120`
listener is killed, and the Manager's own `/api/hermes/webapp-link` answers **200 in 2.5 s** —
against a 60 s ceiling, so the ceiling was never what blocked the Chat button, and Pass 15's
plan to choose between a longer timeout and 0.5.616-style cold-start handling has nothing to
choose between. It also corrects Pass 15: "a 15-file renderer" counted `dist-webapp`'s
*top-level entries*; the renderer is **619 files / 33.5 MB**, built on the guest by the very
`--build-only` command 0.5.618 points the user at (193 s), and a finished CLI build cleans up
`node_modules` and `.next` behind itself, so their absence means "already done", not "never
built". What is left for Chat on Windows is a product decision about the **first** build, not a
timeout.

---

# [0.5.620] - 2026-12-20

**A preview test that could only pass on a box with ffmpeg.** The `Tests` run on v0.5.619
failed on both shards while its AppImage and Windows package built clean, because
`test_encode_fails_cleanly` asked what a failed encode leaves behind and answered by reading
the cache directory. `preview_for` returns *before* it creates that directory when there is
no encoder to try, and the runners have none — so the assertion only ever ran on a dev box
like this one. The fallback behaved the same everywhere; the test was the part that couldn't
see it. It now supplies its own `ffmpeg`, so the failed-encode path is exercised on a runner
that has no encoder: 5 passed / 3 skipped with none, 8 passed with one. And the Linux shard
now installs ffmpeg, so the real VP8/Opus encode, the cache-hit and the single-flight tests
run on every push instead of skipping on every runner. No product code changed, and
v0.5.619's AppImage and zip were never wrong — only unverified by that test.

---

# [0.5.619] - 2026-12-20

**Every video tile in Media Curation read as a dead poster, and inside the Manager's own
window nothing would have played even if it had started.** Two independent causes, both in
the lightbox. The first is the autoplay policy: no browser begins a media element that has
sound, Firefox and Brave block it outright, and Chrome allows it only when the element is
created inside the user gesture — which React never is, it creates the element in the render
*after* the click. So `autoPlay` on an audible `<video>` leaves it paused on frame 0. The
element now starts `muted` with `playsInline` (the same rule on iOS) and a `key` that gives
each open a fresh element; **Unmute** lives outside the player and flips the live element
inside the click, because a re-render alone sits outside the gesture and is exactly what
browsers refuse. The choice is remembered per browser.

The second cause was the window itself. The desktop build's view is QtWebEngine, and that
wheel ships without proprietary codecs: `canPlayType('video/mp4; codecs="avc1.42E01E"')`
answers `''` there, so an MP4 lightbox is a black frame plus `MEDIA_ERR_SRC_NOT_SUPPORTED` —
while the same file plays in Chrome, Firefox, Edge and on a phone. The card now **probes the
engine** and only asks for a copy when that engine cannot decode what the file actually is;
`/api/media/gallery/preview` (`media_gallery.preview_for`) makes a cached WebM — VP8 + Opus
are always in that build — at 720p-class CRF 32, one pass per source at a time, refusing
sources over 600 MB and encoding calls over 180 s, cached under `config/media-previews/` and
swept with the thumbnails after 14 days. A real browser never costs a transcode. The player
tries the copy then the original, and says which happened: **converted for this window**, or
**this window can't play that file — open it from the folder**, with **Show in folder** still
working either way. `tests/test_media_preview.py` pins the cache, the refusal reasons, the
single-flight lock and the GC.

**Update All stopped calling a no-op a reinstall, and its list stopped flickering.** The
backend's `done` — the updater ran but printed no change marker, in practice the tool was
already current — rendered as **Reinstalled**, which described something Update All tries not
to do. It now reads **Up to date**, matching an explicit `current`, in all nine locales. The
list itself flickered several times a second above the badges: the scrollbar gutter appeared,
narrowed the rows, let a long install-log note unwrap a line, the list fit, the gutter went
away. `scrollbar-gutter: stable` reserves the slot either way; measured in the payload's own
QtWebEngine 6.14 / Chromium 140 the gutter now holds a single value (15 px) whether the list
fits, sits at the overflow boundary, or overflows, where the old CSS alternated 0/15.

---

# [0.5.618] - 2026-12-20

**Eighty routes swept on the Windows guest; one answered wrong, and it was the Hermes
Chat button.** The guest had been asleep since Pass 13 (0.5.603) while thirteen releases
went past it, so it was taken to 0.5.617 through the shipped `install-manager.ps1 -Tag`
path and every GET surface was called against the installed backend: 79 routes answered,
11 returned a non-200, and comparing that list against the 0.5.597 sweep left exactly one
drift — `/api/hermes/webapp-link` had gone **400 → 500** once Hermes itself was installed.
The reason was Windows-only and invisible from Linux. The Chat button asks the CLI for a
one-time link with `hermes webapp --no-open --skip-build`, and `--skip-build` refuses
outright when there is no built Webapp renderer: `scripts/install_hermes.sh` runs
`hermes webapp --build-only` during a Linux install, while the Windows Hermes box came from
`install.ps1`, which never builds one. So the CLI's refusal text became this route's 500
body — a crash-shaped answer to a state that has a fix. `installer.hermes_webapp_renderer()`
now answers whether that renderer exists (missing, or present-but-empty), and the route
returns **503** with `needs_build: true` and the command that fixes it
(`hermes webapp --build-only`, Node required) instead of spawning a CLI it knows will
refuse. Next to it sat the same mistake this repo has been closing since 0.5.614:
`_hermes_win_built()` probed `Path.home()/.hermes/hermes-agent/...`, and a real Windows
install keeps its home at `%LOCALAPPDATA%\hermes`, so a box with Hermes Desktop built
reported `built: false`. Both probes now go through `hermes_root()` via the new
`hermes_install_tree()` seam. `tests/test_windows_hermes_webapp.py` pins the renderer
lookup in a Windows-shaped home, the empty-directory case, the desktop-build probe at the
`%LOCALAPPDATA%` layout, and both halves of the route: 503 + `needs_build` with **no CLI
spawned** when the renderer is missing, and the ordinary launch ticket when it is there.
Proved on the guest by overlaying the two patched files into the installed tree, restarting
the backend with `manager.ps1 restart -Component backend`: the identical request that
returned 500 at 0.5.617 now returns 503 with `hermes webapp --build-only` in the body.
`docs/windows-parity-plan.md` also caught up: it had stopped at Pass 14 (0.5.604), two of
its sections were both numbered Pass 10, and 0.5.606 → 0.5.617 lived only in commit
messages — now a Pass 14b backfill, with the duplicate renumbered Pass 12b.

---

# [0.5.617] - 2026-12-20

**The front page still told Windows users that long-term memory was not for them.**
OpenViking left the "not on Windows yet" list at 0.5.575: the card's Install button
drives `scripts/windows/install_openviking.ps1`, `tests/test_openviking_windows.py`
pins `openviking in WIN_INSTALLER_KINDS` and asserts it carries **no**
`WINDOWS_UNPORTED_WHY` entry, and the parity plan's Passes 8/9/11 witnessed a real
install on the Windows test VM — job green end-to-end, `openviking-server.exe`
spawned and supervised by the Manager itself, `ov find` scoring 0.765–0.846, and the
server still listening after a full guest reboot. The dashboard had caught up; the
README had not, and it was the one surface a stranger reads: three passages still
named OpenViking as unported, one of them inside the "Not on Windows yet" block that
also explained why. The Training Center is now the only entry there — Unsloth Studio
and LLaMA-Factory pre-seed a full torch trio from vendor indexes with no verified
Windows build — and OpenViking moves onto the list of what runs natively there, with
the honest qualifier that it is proved on a test VM, not yet on a GPU desktop. No
code changed: this is the docs matching a gate the tests already enforce.

---

# [0.5.616] - 2026-12-20

**Hermes Chat would not open from the dashboard, and the cause was 18 seconds of
boot ordering.** The Manager backend is a systemd user unit; on this boot it started at
16:44:20 and Plasma exported the session environment at 16:44:38. The desktop the
**Launch** button spawns inherits the backend's environment, so that environment carried
`DBUS_SESSION_BUS_ADDRESS` but no `DISPLAY`, `WAYLAND_DISPLAY` or `XAUTHORITY` — Electron
died at `Missing X server or $DISPLAY`, its output went to `DEVNULL`, and
`GET /api/hermes/desktop` still answered `built: true`, so the card looked healthy while
the spawn could never work. An A/B probe said it exactly: the CLI launch line with no
display variables dies in 2 s, the same line plus the session variables reaches
`another Hermes Desktop instance holds the single-instance lock; exiting` — which is a
*success*, because it means the window focused.

Three layers shipped, because a silent GUI spawn is the bug worth closing rather than the
one timer that happened to lose today. `installer._session_environment` completes the
child env from `systemctl --user show-environment` — an allow-list of the seven session
variables, filled only where missing (an intentional blank stays blank), cached, and never
raising; it asks nothing on Windows, where desktop launch goes through
`explorer.exe appid:…`. The child's stdout/stderr now go to
`logs/hermes-desktop-launch.log` next to the job logs, and the launch is **confirmed**:
the process is watched for 1.5 s, and a death is read back out of that log —
`Missing X server or $DISPLAY` comes back as *"Hermes Desktop could not open a display —
restart the Manager backend while logged in: systemctl --user restart
vllm-manager-backend"*, a missing command names itself, and the single-instance line is
explicitly not an error. Detection was already filesystem-only, which is why the card
could look fine; the launch is the only thing that can answer whether a window appeared.

**The other half of the incident was a cold `hermes` CLI, and it was lying about the
webapp.** While a Hermes source update is owed, the first CLI call runs the whole repair —
Node dependencies, the packaged-app build, skills sync — measured **23 s** here before it
printed a word. The Chat panel's reads were capped at 15/20/30 s, so on the first minutes
of a boot the panel's status call timed out inside that repair, the route 500'd, and the
card reported a webapp that was simply not running. Reads now get 45 s and writes 60 s
(the webapp bind keeps its 180 s), a status read that cannot be answered is a read of
nothing instead of an exception that aborts the whole status build, and a timed-out CLI is
named as its own state: `cli_cold: true` with *"the Hermes CLI is busy finishing an update
it owes"* rather than a launch failure. The repair is now paid at backend start in a
background thread (`hermes config get model.default`) — deliberately read-only:
`hermes update` restarts gateways, which ends live Hermes sessions, and the Manager has no
business doing that to someone's chat.

Eight new tests (session-env completion, its allow-list, no-override and
never-raise paths, the four death signatures, a launch that must hand the child a display
and its own log, and the cold-CLI status answer); 747 pass, `tsc --noEmit` clean. Live on
the box that could not launch: the restarted backend carries `DISPLAY=:0
WAYLAND_DISPLAY=wayland-1`, `POST /api/hermes/desktop/launch` returned a pid, and the new
log captured the real child output including the single-instance line.

# [0.5.615] - 2026-12-20

**The CodeQL sweep went from 66 open alerts to 0, and the last part of it is a
measurement, not a fix.** Two barrier attempts on the Hermes profile-name seam, each
pushed and re-scanned: putting `werkzeug.utils.secure_filename` on the seam closed all
12 `app.py` path-injection flows and **zero** of the 20 in `installer.py`; adding
resolve-and-parent containment on top closed nothing new and got flagged on its own
line. So the guard is real and the query just does not model it in that module — the
remaining 22 path-injection alerts are dismissed as false positives with the guard
named in the comment, alongside the 7 `py/stack-trace-exposure` alerts this repo has
always treated as its diagnostic channel (84 earlier dismissals of the same rule).
Both families are reversible if that verdict ever wants revisiting.

What the code did gain: `installer._hermes_profile_home` now resolves the profile
directory and proves its parent is the profiles root, which is the check that actually
backs the helper's own docstring — a profile dir symlinked outside `profiles/` is
refused rather than followed. Profile ids and job kinds also go through the
framework's own filename sanitizer after the allow-list; `secure_filename` is a no-op
on every id and kind used here, asserted in tests.

**Windows installs: say how to start the script.** `install-manager.ps1` now opens
with "right-click → Run with PowerShell" and the README says it too, because
double-clicking a `.ps1` opens Notepad and a hand-downloaded install then looks like it
did nothing. The note also covers the two follow-on confusions: a window that opens and
closes at once is the execution policy (use the one-line command, which bypasses it for
that process), and a refused download needs Properties → Unblock.

# [0.5.614] - 2026-12-20

**GitHub's new CodeQL sweep found one shape, not sixty-six shapes.** The `codeql.yml`
workflow went live 2026-12-19 and landed 66 open alerts across the two shards. Under
twenty-seven of them — 12 paths in `installer.py`, 15 in `app.py`, and 25 of the
`py/path-injection` family — sits the same seam: a Hermes profile name arriving off a
route body (a profile id, a service key, the `hermes_profile` a saved cloud endpoint
carries) and going straight into `<hermes home>/profiles/<name>`, after which every
`config.yaml`, `.env`, marker file and CLI call below it inherited the taint. That seam
had been allow-listed before — and bypassed: the token class allows dots, so a bare `..`
matched it and resolved out of `profiles/` into the default home (0.5.571's fix for the
launch route). Checking the charset is not enough on its own and never has been.

Two seams do the checking now. `installer._hermes_profile_home` allow-lists the id before
any install, update, uninstall, gateway or OpenViking wiring touches disk, and
`app._hermes_profile_dir` does both halves for the read and delete routes — allow-listed
name **and** the resolved directory has to sit directly under the profiles root, with an
opt-in `must_exist` for the routes that have no create path (four callers use the seam to
decide whether to create the profile, so demanding a directory would break first use).
Job kinds get the same treatment via `installer._job_kind`, because `kind` builds
`install_<kind>.sh` and a value carrying a separator picks an arbitrary file. The
OpenViking wiring also stopped creating the profile `.env` in the clear: it appended
the `OPENVIKING_API_KEY` entry with `open(path, 'a')`, which makes a missing file at
the umask mode (0644 on a typical box) — the key was world-readable
from the first write until the next boot's repair sweep. `_append_env_private` now creates
it `0600`, tightens a file an older build left open, and keeps a `.env` that ends mid-line
from gluing the new entry onto it. Eight new tests, seven of which fail against the code
before this change; 739 pass.

What was **not** changed: the alerts whose sink is code already confined by an on-disk
allow-list rather than a string check — `media_gallery.under_root()` matches a requested
path against the *configured gallery roots* (`~/galleries` plus anything in Settings → Media
Gallery) and returns `None` outside them, which a regex sanitizer cannot express without
breaking the real gallery names that contain spaces — and the status strings CodeQL reads as
stack traces (`str(exc)` off a `ValueError` from our own validators, a one-line `docker logs`
failure, the first-party CLI status lines the cards render). Those are marked with reasons on
the alert side, because the fix would be prose and the guard is already load-bearing.

# [0.5.613] - 2026-12-20

**The Docker tests asserted the Linux shard's machine, and Windows CI had been saying so since 0.5.608.** Five failures in `tests/test_docker_support.py` on `windows-latest`, every Linux and local run green — the Docker work shipped on a suite that was quietly lying about half the estate. Three assumed a box with no Docker: GitHub's Windows runners ship Docker Desktop with an answering engine, so the probe found a real install and said `nothing to do`, while the test was still demanding the sentence for a box that had none. The four-state test stood its fake CLI up as a POSIX script, which Windows PATH resolution will not launch. The `--check` test ran the Linux script under Git Bash, where it looks for a package manager, finds none, and asks `wsl.exe` for advice about distributions. Another handed `bash -n` a Windows path to parse. Each now names the shard it belongs to and controls the environment it depends on: `docker_bin_dirs()` answers `[]` on POSIX the way its own docstring always claimed, the CRLF bytes that would genuinely break `install_docker.sh` for a Windows reader are checked as bytes instead of through a shell that isn't there, and the `-Check` test asserts whichever of `would run:` or `nothing to do.` the reported engine implies. Same guarantee, true on both shards instead of one.

And the byte check found something real the moment it ran there: GitHub's Windows images set `core.autocrlf=true` system-wide, so **every `scripts/*.sh` was arriving in a Windows checkout with CRLF** — an `install_docker.sh` handed to Git Bash or WSL that dies with *syntax error near unexpected token* several lines after the line at fault. `.gitattributes` now pins shell scripts to LF on every shard, verified by forcing a CRLF checkout: the `.sh` files stay LF while README and `.ps1` convert as before.

# [0.5.612] - 2026-12-20

**The Docker card now says why the engine matters, not only what detection reports.** 0.5.611
gave Docker a card of its own, and its description explained what the backend checks — client,
engine, version — which is not the reason anyone needs Docker. Most AI backends (vLLM, Ollama,
LocalAI, text-generation-webui) ship as containers, so with no answering engine they never load
a model at all; a reader who has never hit that wall had no way to tell from the card that a
missing Docker costs an afternoon rather than nothing. The description now says so, in the ten
locales that carry installer strings. Nothing else moved.

# [0.5.611] - 2026-12-20

**Docker has a card of its own in Backend Installers.** Docker has been detectable and
installable on both systems since 0.5.608, but its state only ever surfaced as a badge on
the Paiton and Strata cards — and a machine that never installed Paiton has no Paiton card.
So the dashboard had nowhere to answer the question that 0.5.601's phantom-container fix
and every Docker-based service depend on: is Docker here at all, and is anything answering
it? The Backend Installers picker now lists **Docker (container engine)**. Its card states
the three things the backend already knows separately — client present, engine answering,
and the server version — and an installed CLI with a dead engine reads as *Docker
installed, no engine answering* rather than the generic *Not installed*, which is the
state that produced half the reports. **Install Docker** runs the real install on either
system (`scripts/install_docker.sh` through the distro's package manager,
`scripts/windows/install_docker.ps1` through winget plus the WSL2 feature), and the job log
button opens what was executed. Copy added in the ten locales that carry installer strings.

# [0.5.610] - 2026-12-20

**A Windows prerequisite was decided from text that could never match.** The follow-up
run of `install_docker.ps1 -Check` on the test guest printed `The Windows Subsystem
for Linux is not installed` — and stayed silent about the WSL2 warning attached to
it, because the check for it was `-match 'not installed'` and that returned false.
`wsl.exe` writes UTF-16LE; PowerShell 5.1 decodes native output through the console
codepage, so the captured string has a NUL between every character. The characters
are invisible in a terminal, they turn the state block into control characters in
the job log the dashboard renders, and no substring match against readable text can
ever succeed. `Invoke-NativeProbe` now strips NULs from every probe result, and WSL2
presence is read from `wsl --status`'s exit code (`prereq: wsl (rc=N) ...`) rather
than from its wording. Same lesson the winget branch already carried: a native
command's exit code is the evidence, its prose is for the human.

# [0.5.609] - 2026-12-20

**The Docker state script wrote its own diagnosis as PowerShell noise.** Run on the
test guest, `install_docker.ps1 -Check` reported the one thing that would have
blocked a Docker Desktop install there — WSL2 not installed — inside a wall of
`+ CategoryInfo : NotSpecified ... NativeCommandError`, because PowerShell 5.1
merges a native command's stderr into ErrorRecord objects and `2>&1 | Out-String`
prints the decoration along with the message. The probe now unwraps each record to
its message, so the daemon-down and no-WSL2 lines read the way the card shows them,
and a missing WSL2 is called out on the check/dry-run line and before the install
as a step that costs a sign-out (sometimes a reboot) before the engine answers.
Verified on the guest at this version; the read-only check there also confirmed the
Manager's probe says `Docker Desktop is not installed` rather than the old
`docker not found`, and that `docker_bin_dirs` points at the three folders a Desktop
install could be in.

# [0.5.608] - 2026-12-20

**Docker could be demanded but not installed, and on Windows it could not even be
seen.** The Paiton and Strata cards carried a red `Docker required` badge with
nothing behind it, and the SearXNG and radiance handlers refused with the same
sentence. That sentence — `docker client present, daemon not reachable` — was also
doing the work of four different diagnoses: nothing installed, CLI present but no
daemon answering, socket this account cannot write, and (before this release,
only on Windows) an install the probe could not find at all. Each has a different
fix, so one string sent people to the wrong place. `detect_docker` now says which
of them it found: `docker not found` / `docker CLI present, no daemon answering` /
`daemon up but this account cannot open the socket — add yourself to the docker
group` / `server <version>`, and on Windows the missing-client sentence names
Docker Desktop instead.

**The Windows miss was a PATH-only lookup, and it reached past detection.** Docker
Desktop writes `docker.exe` into `%PROGRAMFILES%\Docker\Docker\resources\bin` and
adds that folder to `PATH` only when its desktop app is first run, for the account
that ran it. A Manager that starts as a service before that — or under another
account, or over SSH — got `docker not found` from `shutil.which` on a machine
running Docker fine, which is what painted the Paiton badge red. Because the CLI is
called **by name** from roughly forty places (the loaders, service control, the
installers), fixing every call site would drift, so `platform_compat.ensure_docker_on_path`
puts the folder on the process `PATH` once at import — which also reaches the job
scripts this process spawns — and `docker_cli_path` stays for callers that need the
absolute path. POSIX is untouched: the package manager keeps docker on `PATH`, and
`docker_bin_dirs` returns nothing there.

**Install, both shards.** `scripts/install_docker.sh` uses the distro's own package
(`docker` on Arch/CachyOS, `docker.io`/`docker-ce` where that is what the repos
carry), never the upstream `curl | sudo tee` repo step, because that step is where
the RPM path dies on keyring issues that are not Docker's problem. It enables the
WSL2 distro's systemd unit when it finds one, and prints the docker-group step for
anyone not already a member. `scripts/windows/install_docker.ps1` installs
`Docker.DockerDesktop` through winget, checks the virtualization/WSL prereqs first
so a guest VM gets a readable sentence instead of a winget error three steps later,
and says plainly that a session with no desktop cannot answer the UAC prompt. Both
have a read-only `--check` / `-Check` that prints engine, service and group state
and writes nothing, and both print the exact elevated commands when there is no TTY
to elevate from — a dashboard job has none — because the commands are then the
result, not a hang waiting for a password. The `docker` kind left
`windows_install_note`'s refusal list, and the two cards now share a `DockerGate`
that shows the badge, the probe's reason, and an Install button that opens the job
log. Tests in `tests/test_docker_support.py`.

# [0.5.607] - 2026-12-20

**Installing the Manager into a second folder stole the first install's autostart,
and could leave the machine booting into nothing.** The two scheduled tasks are
named `LLM-Manager Backend` and `LLM-Manager Frontend` no matter which directory the
install lives in, and `windows\setup.ps1` registered them with `-Force`, so
`install-manager.ps1 -To <other dir>` rewrote the task actions to run the new
copy's `launcher.ps1` — silently. If that run also passed `-NoAutostart`, setup then
disabled the task it had just moved. Witnessed on the test guest: both tasks left
pointing at `C:\Manager-preq\windows\launcher.ps1` with state `Disabled`, while the
primary install kept answering on `:9000` only because it was already in memory —
the next reboot would have started nothing at all. The task names are shared
precisely because the ports are shared, and two installs cannot both serve
9000/3000, so a second install now states the conflict instead of creating it, and
moves the tasks only when asked with `-TakeoverTasks`. Same honesty pass on the
status line: `manager.ps1 status` decided `listening` from the port alone, so a
component that had not started printed `pid: -` beside `port 9000: listening` while
a *different* install held it; the verdict is now tied to the owning pid and says
`in use by pid N - not this install`. The shared names leaked the other way as
well: `manager.ps1` looked tasks up **by name**, so run from the second install,
`start` started the first install, `stop` stopped it, and `status` printed the other
install's state as `task: Ready` under its own `pid: -`. A task is now identified by
whose launcher it runs: a foreign one is named (`not ours: runs <dir>`) and never
touched. Verified on the guest — from the second install, status reads
`task: not ours: runs C:\Users\mgrtest\AppData\Local\Programs\llm-manager` plus
`port 9000: in use by pid 956 - not this install`, and `stop backend` there left the
primary completely alone (same pid 956, same `Ready`, API still answering on
`:9000`). `-WithPrereqs` also reports what it found
instead of going silent when the prerequisites are already on PATH.

# [0.5.606] - 2026-12-20

**A stopped engine could stay on the dashboard as `Running` indefinitely, and Stop
would spend its whole grace waiting for something already dead.** Not a Windows
problem — it is the mirror image of one. The app starts long-running jobs with
`subprocess.Popen` and never waits on them, so on POSIX the process it started
lingers in the pid table as a **zombie** once it is killed: nothing runs there, no
memory, no port, but `psutil.pid_exists` answers True and `os.getpgid` still
resolves it, so both liveness probes reported it alive and the card repeated that.
Measured here: after `kill_group`, the group leader was a zombie, `pid_alive` True,
`group_alive` True. Bench runs had the same hole through a `create_time` compare, so
a bench that had already finished kept status `running` and never got reconciled.
Both probes now discount zombies, and `group_alive` falls back to asking whether any
*member* of the group is live — a launcher that died while its children keep working
still reads as running, which is the other half of the same mistake. NT has no
zombie state, which is exactly why the Windows build never met it; the Windows kill
path it was discovered under (`kill_group`, the entry point the Training Center uses)
is now proven there as well — three levels deep, 6 pids once the venv redirector and
the base interpreter it re-execs are counted, port released, and an already-dead or
non-pid argument answered `False` instead of raising. That probe became
`tests/test_kill_group_tree.py`, which runs on both CI shards;
`test_a_zombie_launcher_does_not_read_as_alive` pins both halves of the zombie rule.

# [0.5.605] - 2026-12-20

**The Training Center no longer shows up on Windows.** The dashboard already hid the
installer cards Windows cannot install, by filtering against a list the backend sends
for exactly that purpose — but the Training Center is a *section*, not one of the cards
in that picker, so nothing ever filtered it: a Windows dashboard still carried a
"Training Center · Experimental · Not installed" card with an **Install** row for
Unsloth Studio and LLaMA-Factory, a dataset picker and a *Start training* button.
None of it can work there — both engines pre-seed torch's CUDA/ROCm extras from
indexes with no Windows build we have verified, and a training run is built as a POSIX
command line — so the section was a dead end in plain sight, and its own backend said
so (`runs.py` refuses when the engine is missing, the install job refuses with a
reason). The gate now follows the same derived rule as the picker: the section is
hidden while neither engine kind appears in `windows_kinds`. That keeps one authority
instead of naming Windows twice — port an engine, add it to the installable list, and
the section comes back by itself. `tests/test_windows_refusals.py` pins that coupling
and pins the two refusal sentences to name their real blocker, for the paths that can
still reach them (a paired peer's dashboard, an old bookmark).

# [0.5.604] - 2026-12-20

**Tools installed through npm are now found where Windows puts them.** Codex, Qwen Code
and the npm-backed chat harnesses were detected by asking the command PATH and then
looking in `~/.npm-global/bin` — a directory that exists on Linux and never on Windows —
so a CLI the Manager installed itself could sit on disk while its card still read *not
installed*, and its version came back empty because the Windows package root was never
checked. What Windows actually does was measured on the test machine rather than guessed:
npm's global folder there is `%APPDATA%\npm` (it is on PATH even before npm creates it),
its launchers are `.cmd` batch files, and running one by its full path works with no
command-shell wrapper. The failure is the bare command name: Windows refuses to execute a
name without a file extension even after the PATH lookup found it. Detection now resolves
an absolute path — PATH first, then `%APPDATA%\npm` on Windows and `~/.npm-global/bin`
here — and every launch uses that path, so the same helper answers both systems. When a
package is present but its launcher is nowhere to run, the card says so and names the
directories it searched instead of pointing at one hardcoded path.

# [0.5.603] - 2026-12-20

**An update reports what it did to the running process.** Rolling back the UI moved the
code on disk and answered *"Rolled back — the UI is reloading."* while the Manager process
behind the dashboard stayed exactly the same for a full minute: the restart was launched
with its output thrown away and any failure swallowed, so a restart that died instantly was
indistinguishable from one that worked, and the message asserted the optimistic reading
either way. The apply path had the same gap in miniature — it checked nothing and always
reported success, while the rollback path at least looked at the dashboard build. A restart
is now confirmed or refused: the launcher's exit is waited for and its output captured to
`config/last_restart.log`, exit 0 is reported as confirmed, a non-zero exit carries its
code and output, and a command still alive at the deadline is reported as *issued, not
confirmed* rather than as a success; the dashboard warns when the build failed or the
restart failed, instead of promising a reload. On the Windows machine this was taken all
the way through: an update from the release ran against the installed service and the
process listening on the Manager's port was genuinely replaced (new process, new build
stamp reported by the running API), with settings, the environment and the autostart
tasks unchanged.

# [0.5.602] - 2026-12-19

**The wall over the network now has a switch for this machine's own dashboard.**
Turning Networking on asks every device but this one for the network password,
which reads fine on the personal workstation it was written for and wrong on any
box more than one person can sit at: whoever reaches an unlocked screen can
start, stop and read the whole stack without ever being asked for anything.
Settings → Networking now carries that decision next to the password itself —
*Desktop dashboards must unlock too*. On, this machine's browsers (the desktop
dashboard and the AppImage window included) unlock once with the network
password or the Hermes chat sign-in password, exactly like a phone; local
scripts and the CLI stay free on purpose, because a process running as your user
can already read `config/security.env` — the line sits at the screen, not at the
shell. The setting takes effect on the next request with no restart, lives in
`config/security.env` as `MANAGER_WALL_LOCAL_BROWSER=1` beside the token, is
reported by `/api/auth/status`, and applies under a Tailscale Serve hop as well,
where the Manager's own Node proxy forwards with a loopback peer and
`X-Manager-Remote` is the only word for where the request really came from. If
it locks the desktop out, deleting that one line on the machine and restarting
clears it, and the sign-in card says so on the screen it is blocking.
`tests/test_gate.py` pins both settings against every caller class, including
the Serve hop that must never be allowed to pass itself as local.

# [0.5.601] - 2026-12-19

**A port conflict names who holds it, and Unload all really releases the port.**
Stopping the Strata card stopped the container cleanly, but the engine port stayed
reserved, and every later Start answered `Port 8080 is already in use — stop whatever
holds it` with nothing named and nothing in the log — Unload all reported success and
only a reboot cleared it, because the holder was root's `docker-proxy`: the daemon runs
with `-use-listen-fd`, so the listening socket belongs to dockerd and a process list
owned by the Manager's own user reports no pid for it. A refused start is now an answer
instead of a dead end. The message names the container that still publishes the port
(`docker ps -a`, matched on the host side of the mapping so a container's internal port
is never mistaken for a published one), identifies the proxy process from its
world-readable command line, and when the socket is the daemon's says to restart Docker
rather than naming a process nobody can kill. A container that publishes the port and
belongs to no card — the leftover of a deleted one — is removed on the spot; another
card's container is still a real conflict and gets named. Unload all now removes each
container it stops, because an exited container keeps its published port reserved, and
then re-checks every card port: anything still held comes back as `ports_still_held`
and the dashboard warns instead of reporting a clean purge. Every port refusal also
lands in the Manager log, which previously held no trace of the whole incident.

# [0.5.600] - 2026-12-19

**The media curation tab renders on a paired phone.** Every thumbnail in the
gallery is an `<img>` load, and a browser cannot attach the
`X-Manager-Token` header to an image, video, audio, or download URL — only
the patched `fetch()` carries it. On the machine itself the security gate
exempts localhost, so the desktop tab looked healthy; over Tailscale every
load arrives remote, and the gate 403'd all forty thumbnails into a grid of
blank boxes. Pairing now drops the same token into a `SameSite=Strict`
cookie (`mgr_wall`) that the browser attaches to every same-site load, and
the gate accepts it for admission — but never counts it as a wrong-token
guess, because after a password rotation forty stale-cookie thumbnail loads
would otherwise trip the owner's own browser into the 403→429 throttle.
Browsers paired before this release pick the cookie up on their next load;
no re-pairing.

# [0.5.599] - 2026-12-19

**Stack backups taken on Windows can be restored again, and the Windows
supervisor survives being killed.** `tar` members were written with `os.sep`
— a stack snapshot archived on Windows stored `Services\...` while the
archive reader expects `Services/...`, so the backup list showed everything
and the restore refused everything; members now use `/` on both platforms,
and the reader still normalizes the old backslash archives taken before the
fix. And the Windows launcher waited on its child with `Start-Process
-Wait`, which on PowerShell 5.1 can hang forever in a tree wait after an
external kill — the supervisor then never respawned the backend it was
watching; it polls `HasExited` instead. Both proven on the VM: a
backup→restore→restart round-trip with the OpenViking card intact, and the
backend back up within ten seconds of a force-kill. First Windows
self-update also ran end-to-end — 0.5.598 → 0.5.599 through
`install-manager.ps1 -Tag`, config, backups and memory state surviving.

# [0.5.598] - 2026-12-19

**OpenViking installs, starts, and searches on Windows.** The first real
Windows install brought the server exe, auth, and Web Studio up and then died
in storage init behind a RuntimeError the structured logger swallowed whole.
The cause was three bytes: the installer had written ov.conf with PowerShell's
`-Encoding UTF8`, which carries a byte-order mark, and the RAGFS Rust
binding's config parser refuses a leading U+FEFF -- every stage BEFORE
storage passes, so it looked like a server bug. Both configs are now written
with `[IO.File]::WriteAllText` (no BOM), and a re-run strips the mark from
any config an older script left behind. Two tests pin the write style and the
`embed_api_base -> -EmbedApiBase` mapping, which on Windows is the ONLY way
an embedding endpoint reaches the job (llama-cpp-python ships no win wheel,
so there is no local embedder to build). With both in place the VM closed the
whole loop: stop/start toggles, `server: true` at :1934, and `ov
add-resource` -> embedding -> VLM summary -> `ov find` scored 0.875 and `ov
read` returned the stored text.

# [0.5.597] - 2026-12-19

**The last direct HTTP probes now ask the listener table too.** Four sites
still connected first: `_port_health` (2 s, run per port-bearing card on
every `/api/services` poll), Ollama's `/api/ps` + `/api/version` (3 s x 2
per metrics refresh of a stopped card), LM Studio's `/v1/models` fallback
(3 s), and llama.cpp's `/metrics` (1.5 s per refresh even when the card is
stopped or runs without `--metrics`). On Linux a closed port is refused at
once, so the cost was invisible; on Windows every one of those connects
waits out its full timeout. Each now consults the shared listener-table
answer (`ttl=3.0`, same grace `live_context` uses), and a test fires an
exploding `urlopen` behind the table to pin that no connect happens when
the table says nothing is listening.

# [0.5.596] - 2026-12-19

**A poll cycle now really pays for one listener-table read.** 0.5.594's shared
snapshot lived 1 s — and on Windows one media poll can outrun that: the
port-less backends are answered by scanning every process (`psutil.process_iter`
with cmdline — 1-2 s on a Windows runner against 22 ms on Linux), so the first
port question after that scan re-read the whole table. windows-latest CI caught
it exactly: `2 table reads for 11 ports`. The snapshot now lives the same 3 s
as the per-port answers it feeds; `ttl=0` still means "ask now" for the
start/stop wait loops. Same fix from the other side: `live_context`'s 0.5.595
table gate ran at `ttl=0`, so every uncached card in `/api/services` forced its
own full read — it now takes the answer the build already paid for. A new test
pins the whole agreement: two stopped cards plus the media fan-out, one read.

# [0.5.595] - 2026-12-19

**Two more Windows waits removed, and one endpoint stopped answering with a
stack trace.** `live_context` asks a running engine what context window it
actually loaded (`/props`, then `/v1/models`). For a STOPPED service it paid both
connect timeouts anyway — **2.475 s** measured on the Windows test VM per stopped
service, re-paid on every expiry of its 10 s cache, inside the `/api/services`
poll the dashboard runs every 5 s. That is why one `/api/services` call in four
measured 2.6 s while the others took 20 ms. It now asks the listener table first
(0.5.594's cheap transport) and only sends HTTP when something is actually
listening; a stopped service reports its configured context window, which is the
answer the probes would have fallen back to anyway. Second: on a Windows machine
with no `nvidia-smi`, the card list comes from WMI, which costs a whole PowerShell
spawn — **1.358 s** measured — and it was cached for 10 s, so `/api/gpu` and the
perf presets re-paid it constantly (perf-presets: 1.453 s). Card names and
`AdapterRAM` change only at a driver install or a reboot, and both restart the
Manager, so that cache window is 300 s now. Third: `GET /api/media/logs?engine=radiance`
answered **500** on any machine without docker — `Popen` raised `FileNotFoundError`
(WinError 2), a traceback in the log for what is really "not installed here". Same
class already fixed for container state, just missed at this route: it now answers
200 with `success: false` and "docker is not installed on this machine", and a
docker that exists but has no such container, or one that hangs, answers with a
message instead of a 500 or a 15 s wait.

# [0.5.594] - 2026-12-19

**Two dashboard endpoints stopped waiting on ports that were never going to
answer.** Asking 'is this port open?' was done by connecting to it. On Linux a
closed loopback port refuses instantly; on Windows it does not — the connect
sits out its whole timeout. The media card asks about 11 backend ports per poll,
which measured **3.91 s of pure waiting** on the test VM (11 × 0.35 s), and
`/api/services` paid another 2.4 s across the harness ports (× 0.4 s). Every
media poll re-paid it, because the snapshot that was supposed to cover it
recorded its timestamp when the request *started*: a 4 s build against a 3 s TTL
means the entry is already expired when the next poll arrives, so the cache
never served and both pollers (media card 4 s, sidebar 5 s) rebuilt the world
every cycle. Port questions are now answered from one read of the listener
table — ~0 ms for all of them, the same transport the LAN checks already use —
and caches stamp when the work *finishes*. Two behaviour notes, both deliberate:
a port listening on any interface counts as listening (the connect only asked
about 127.0.0.1, so a backend bound to the LAN adapter alone now reads as
running, which is what 'is it up' means here), and a process that cannot read
the table — `psutil.AccessDenied` on an unprivileged Windows service — falls
back to real connects rather than calling every service down.

# [0.5.593] - 2026-12-19

**Windows Networking diagnostics stopped spending ten seconds answering one
question.** On the test VM, `GET /api/phone-access` took 10.4 s: 9.1 s in
`Get-NetFirewallProfile … Get-NetFirewallRule` and another 5.2 s in the
program-Block scan, so Settings → Networking sat on 'checking' every time it
opened and the endpoint sweep that first caught it logged a 46 s worst case on a
cold service. `netsh advfirewall` answers the same questions in 0.05–0.34 s, so
the Windows path asks netsh first and only falls back to the cmdlets when the
output is not in a vocabulary it can read — a localized install, or a foreign
rule that happens to share our display name. Guessing instead of falling back was
the worse bug waiting to happen: a German `Aktiviert: Ja` read as 'Enabled: Yes'
would call a broken firewall healthy. While measuring it, the verdicts got
sharper: a rule that exists but is switched off, or opens every port, or is
missing a port we added since it was written, used to all report 'ok'; a conflict
dialog said 'the firewall has a Block rule' with no way to tell which program.
The Windows package also starts carrying BUILD_STAMP — it is a `git archive` with
no .git inside, so until now 'which build is this box on?' was unanswerable from
anywhere but the machine itself.

# [0.5.592] - 2026-12-19

**The installer catalogs gained December's releases, and the class of model
4-bit only just made usable.** Sweeping Hugging Face for what shipped since the
last catalog pass, the interesting movement is at the cheap end. Meta's
**Muse Glimmer 1.5** (30B dense, multimodal, Apache 2.0) comes in INT4 at ~16 GB
of weights — a 30B model that reads images and video on a 16/24 GB card — and
NVIDIA's **Nemotron 3 Nano 30B-A3B** (sparse MoE, 3B active) at ~18 GB IQ4_XS /
~19 GB NVFP4, which is the fastest thing in the catalog per GB of card. The
~100 GB tier moved as well: **Mistral 5 Nano** (NemoChonk 95B-A7B, published
already 4-bit as MXFP4 experts, ~63 GB) and **Mistral Small 4 119B** cannot sit
on one consumer card at a honest 4-bit (~53 GB and ~67 GB), so their single-card
rows are Unsloth's dynamic low-bit quants — 27-43 GB, labelled IQ2_XXS / IQ3_XXS
rather than dressed up as 4-bit — and the 48 GB rows assume a two-card rig.
Nemotron 3 Super 120B-A12B NVFP4 (~80 GB) is there for multi-card rigs.

Twenty-one new entries (8 vLLM, 13 LM Studio), each one checked against the HF
tree API rather than estimated: the repo resolves, the **exact filename**
resolves, and the printed size is the repo's own byte count. Two traps written
into the catalog docstring so the next pass does not re-learn them: the newest
archs (Muse Glimmer, Mistral 5, Nemotron 3.5) need a **current** llama.cpp / LM
Studio build — an engine older than the release refuses the file — and
mistralai's own repos are gated behind licence acceptance on HF, so the Mistral
GGUF rows point at unsloth's ungated quants, which is also where the multi-shard
downloads live.

# [0.5.591] - 2026-12-19

**The dashboard's own autostart route is no longer an open door.** Sweeping the
*dashboard* port on the Windows guest, not just the backend, showed
`/api/autostart` answering 200 to an unpaired LAN caller while every proxied API
route correctly answered 403. It is not proxied: the Next server answers that path
itself, so the Flask security gate never sees the caller. On an AppImage that meant
any device on the network could read the AppImage path and write or delete the
owner's login-autostart entry with no credential at all — the row is hidden in the
UI on other installs, but the route answered anyway. The backend now publishes
`/api/authorize`, a no-op probe that only answers when the gate would let the
caller through, and the route asks it with the browser's pairing token plus the
proxy's real-client stamp. One decision for both servers, and the probe sits behind
the gate too, so a LAN caller cannot use it to promote itself. Checked against the
running stack: unpaired LAN → 403, a backend that has no probe → 403 (fails closed
rather than passing), local owner → would proceed; gate tests pin the passes.

# [0.5.590] - 2026-12-19

**A missing Hermes CLI is an answer now, not a crash.** Swept every read-only API
route on the Windows test machine — 85 endpoints, exactly two failed, both 500:
`/api/hermes/webapp-access` (Settings' phone sign-in panel) and
`/api/hermes/webapp-link` (the Chat sign-in button). Both shell out to the Hermes
CLI, that box has no Hermes Agent installed, and Popen's `FileNotFoundError` came
back as "Internal error (FileNotFoundError); see Manager log" — the same class as
the Docker-less 500s (0.5.580). The routes now ask whether the CLI exists before
running it: the status read answers `{cli: "missing"}` plus a sentence about
installing Hermes, and the sign-in link and Apply buttons refuse with 400s saying
the same instead of half-running. Where the CLI is found it is now passed as a
resolved path. Tests no longer depend on whether the machine running them happens
to have Hermes installed. Also fixed the panel that was supposed to show last
release's firewall warning: Settings → Networking rendered the backend's `message`
only when the platform was *unsupported*, so on Windows — where the warning
exists — it was invisible.

# [0.5.589] - 2026-12-19

**Windows: Networking now says when the firewall disagrees with it.** Two related
holes, both found by uninstalling and reinstalling the test machine.

1. Uninstall removed the scheduled tasks but left the inbound allow rule the
   Networking toggle creates (`LLM-Manager-LAN`, TCP 3000/9000, LocalSubnet). A
   machine with no Manager on it kept those ports open to the LAN forever, since
   the only code that ever removes that rule is the toggle being switched off on a
   machine that is still installed. Uninstall now removes it by name and by group,
   and if it lacks administrator it finishes anyway and prints the command to
   paste.
2. That rule is only ever (re)created when the toggle is POSTed, so anything else
   that takes it away left three things agreeing to lie: `security.env` said
   `HOST=0.0.0.0`, Settings showed Networking on, `/api/phone-access` answered
   `enabled: true` — and a LAN client got a bare connect failure, not even the
   auth wall's 403. The GET now reads the rule instead of trusting the config
   (present, enabled, ports, scope, and any Block rule for the Manager's own
   interpreter, which outranks the allow) and puts the plain-language note in the
   `message` the panel already displays. Switching Networking off and on again
   rewrites the rule, as it always did; now you learn you need to.

# [0.5.588] - 2026-12-19

**Windows: turning the Manager's autostart off now reports as off.** The state
probe read only each scheduled task's `State`, and a *disabled* task whose
process is still running keeps `State='Running'` indefinitely — measured on the
test machine: `Disable-ScheduledTask` succeeded, Task Scheduler's own
"Scheduled Task State" column flipped to `Disabled`, and `State` never moved.
`.Enabled` and `.Definition.Settings.Enabled` on the task object both read empty,
so there was no second reading to catch it. Consequence: `/api/autostart` answered
`enabled: true` for a Manager the user had just switched off, and the OpenViking
card — which asks precisely that question to decide whether to promise "the
Manager brings Viking back after a reboot" — kept making that promise about a box
that would not come back. The flag now comes from Task Scheduler's export XML
(`<enabled>false</enabled>`, machine-format and never localized) and the folding
happens in Python where a test can see it. Verified on the real box through a
Running → Disabled → Running cycle with the service untouched: same pid, port
still listening.

# [0.5.587] - 2026-12-19

**0.5.586's Windows setup script would not parse; install 0.5.587.** The
autostart fix added one status line, `"  $name: starting it with nobody signed
in…"`. PowerShell does not read that as text — `$name:` is a drive/scope-qualified
variable reference, so the file failed *at parse time*: `install-manager.ps1`
downloaded the package, stopped the running install, replaced the files, ran
`windows\setup.ps1`, got a `ParserError`, and registered no scheduled tasks at
all. A fresh Windows install of 0.5.586 therefore starts once and never comes
back. This was caught by running the documented installer on a real Windows
machine minutes after the tag, and the repo's own `test_ps1_parses` — whose
docstring documents this exact trap from an earlier release — failed both CI
shards. 0.5.586 is pulled out of `releases/latest` so nobody installs it.

# [0.5.586] - 2026-12-19 — superseded, do not install

**A Windows box that nobody logs into now runs the Manager.** Both scheduled
tasks were registered `-AtLogOn` with an `Interactive` principal — the desktop
shape. On a machine reboot that means the services stay down until someone
walks up and signs in, which is the wrong shape for a second box parked to
serve models to the LAN. Registration now passes two triggers (machine start
plus this user's logon) and asks for the `S4U` logon type: Task Scheduler's
"run whether the user is logged on or not", with no password stored. `S4U`
needs the "Log on as a batch job" right — every member of `Administrators` has
it, a standard account may not, and this installer promises to need no
administrator rights. So `S4U` is attempted first and the previous interactive
shape stays as the fallback, printing why in one sentence a user can act on
rather than failing an install that used to work. `-NoBootStart` returns to
logon-only on purpose; the redundant logon trigger is harmless because both
tasks are `MultipleInstances IgnoreNew`.

**Access panel: the Windows firewall line stopped saying 'unknown'.** It was
hardcoded `status='unknown'` for every Windows install — the one platform where
the firewall is what actually breaks LAN access, and the panel a user reads when
a phone cannot connect (`37c6395`, found while chasing the 0.5.584/0.5.585 rule
fixes on the test VM). `Get-NetFirewallProfile`'s Enabled flags need no
elevation, so it now reports 'on' when any profile filters inbound traffic (one
enabled profile is enough to drop a LAN SYN), 'off' when none do, and reserves
'unknown' for a probe that genuinely failed instead of guessing a posture from a
read it never made.

# [0.5.585] - 2026-12-19

**A Block rule for `python.exe` was outranking the Allow rule we create.** The
0.5.584 fix was real but not the whole story: with the corrected rule in place,
the Windows guest still answered nothing on `:9000` from the LAN while `:3000`
(node) answered fine. `Get-NetFirewallRule` showed why — enabled inbound **Block**
rules with no port scope, two of them naming
`C:\Users\mgrtest\AppData\Local\Programs\Python\Python312\python.exe` on the
*Public* profile. That is the shape Windows writes when a firewall prompt is
dismissed: "Allow access on private networks only" leaves a Public-profile block
covering every port for that program (the same box had two more for
`koboldcpp-nocuda.exe`). A Block outranks an Allow regardless of which is more
specific. Flipping only those two rules took the host's request to
`10.66.0.45:9000` from a timeout to `403` — the Manager's own pairing gate
answering. That also settles the second-machine test 0.5.584 said it owed: those
SYNs were being dropped, on the guest, by a rule that looked nothing like the
Manager.

The toggle now looks for that conflict and says so inside its own success
message — program, profile, the rule name and the `Set-NetFirewallRule` command
that clears it — rather than promising LAN access the firewall is refusing. It
does not clear the rule itself: that block records a decision a user made.

Two Windows details, either one of which alone would have hidden the fault:

* the program lives on a rule's *application filter*, not on the rule object.
  `$_.Program` is null for anything not program-scoped, and calling `ToLower()`
  on it aborts the `Where-Object` pipeline mid-run — the first version of the
  query reported a clean firewall on the machine that had the bug.
* a Windows venv `python.exe` is a stub that re-execs its **base** interpreter.
  The process image is the base `python.exe` — what Windows matches program rules
  against — while `sys.executable` reports the `.venv` path. Watching only
  `sys.executable` found nothing here, so `watched_interpreters()` covers
  `sys.executable`, `sys._base_executable` and the real path.

Networking diagnostics also stopped printing the loose `netsh` lines, which
opened each port to every remote address instead of `LocalSubnet`; it now prints
the same subnet-scoped rule the toggle creates (3000, 9000, 9120), the conflict
command when one exists, and the subnet-scoped mDNS rule. Verified end to end on
the guest: with a synthetic Block for the base interpreter in place the toggle
answers *"…But Windows is also BLOCKING …\Python312\python.exe on Public
networks… Run: powershell -Command "Set-NetFirewallRule -Name 'TEST-PYBLOCK'
-Action Allow""* while the host still times out; delete that rule and the same
request stays quiet while the host gets `403` on `:9000` and `200` on `:3000`.

# [0.5.584] - 2026-12-19

**Networking on Windows never opened the firewall, and blamed the wrong thing.**
`set_lan_firewall_rules` built its rule as
`New-NetFirewallRule ... -DisplayGroup 'LLM Manager'`. That parameter does not
exist: `New-NetFirewallRule` takes `-Group`, and `-DisplayGroup` is only a filter
on Get/Set/Remove. `_powershell()` runs `powershell.exe` — Windows PowerShell
5.1, the one every install has — where the call fails at parameter binding,
before the firewall is touched. So on every Windows machine and every toggle:
Networking reports success, the launcher binds `0.0.0.0:9000` and `:3000`, the
pairing URL looks correct, and the phone or second machine times out forever.
The message that came back read "Could not open the Windows Firewall (needs
administrator once)" whatever had failed, which pointed at elevation — the one
thing that was never the problem.

The rule now has an id (`-Name 'LLM-Manager-LAN'`) so the off switch removes
exactly what the on switch created, and `-Group 'LLM Manager'` so the group sweep
still clears rules older builds may have left. *Needs administrator* is said only
when Windows said access was denied; any other failure prints its real text next
to the elevated command to paste. `tests/test_windows_firewall_rules.py` checks
the emitted command against the parameter names that exist on 5.1 — read off
`Get-Command` on the Windows 11 guest rather than from memory — and pins the
access-denied / anything-else split, plus that turning Networking off removes the
rule by name.

Verified on the Windows 11 guest: the corrected string creates the rule
(`LLM Manager dashboard (LAN)`, `group=LLM Manager`, ports `9000,3000`,
`remote=LocalSubnet`, Inbound Allow) and the remove string takes it away again;
the guest's own request to its LAN address comes back 403 from the pairing gate
instead of timing out, which is what a paired browser should see. A true
second-machine test is still owed: from the Linux host only ports 22 and 3000
reach `10.66.0.45`, and with Windows firewall logging on not one of those SYNs
appears in its log — a host-side filter on this VM's network, not the Manager's.

# [0.5.583] - 2026-12-19

**Windows kept answering Linux questions in Linux terms.** Two findings from
driving the live Windows install, both of them shapes a code path invented
rather than observed.

*The update UI offered a command that cannot work there.* A Manager installed
with `install-manager.ps1` is a `git archive` zip: no `.git`, and git is not a
dependency of the install. But `/api/updater/check` reported every new release as
`type: "git"`, so the Update button promised `git pull && python app.py`, and
`/api/updater/rollback-info` reported the current commit as git's *error text* —
`commit: "[WinError 2] The system cannot find the file specified: 'git'"`, which
the UI would have rendered as a seven-character hash. `is_git_checkout()` now
probes `git rev-parse --git-dir` instead of assuming the install shape (5s
budget, plus a PATH fallback because the installed venv's `pythonw.exe` is not
guaranteed to find `git.exe` the way the dev venv does); a release-shaped check
answers from GitHub's published releases instead — `shape: "release"`, the newest
tag and its assets with sizes — so the button names the file to re-run instead of
offering a `git pull` in a directory that has no git, and rollback refuses in
those same words. The updater's repo fetches are gated by
the same probe, so an unreachable or half-installed repo reports itself instead
of claiming the install sits at whatever commit git's error message looked like.
`_manager_version()`/`/api/manager/version` return line 1 of `VERSION` alone —
line 2 is the release date, so a Windows Manager was announcing `0.5.581\r` to
Linux peers whose protocol reads line 1, which makes one build look like two.

*Every "not installable on Windows" refusal now says why and what to do.*
Clicking a Linux-only card answered `vllm: not available on Windows yet.` and
stopped there. vLLM and Strata now cite upstream's own position — vLLM's install
docs state it "does not support Windows natively" and point Windows users at
WSL2 or a community fork — and tell you to run it under WSL2 and add a service
card for its port; the benchmark runners (Speed/GuideLLM, intelligence bench)
say their runners drive a Linux venv through bash. A kind with no researched
reason gets a true one instead of nothing: the name of the Linux script the job
would have run. `tests/test_windows_refusals.py` forbids bare refusals, pins the
WSL2 guidance for the engines that need it, and fails on a reason entry that no
longer matches a dispatched kind — it found two orphans (`sglang`, `tensorrt`)
the moment it was written.

Verified on the Windows 11 guest (Manager 0.5.581 + HEAD files overlaid):
`rollback-info` returns `commit: null, git_checkout: false`, the rollback POST
answers 400 with `install-manager.ps1` in the sentence, and no traceback appears
in the manager log for any of them.

# [0.5.582] - 2026-12-18

**Phone access on Windows gave you a dashboard you could only look at.** Every
mutating action — install a backend, start a service, stop one — answered `403
browser Origin is not the Manager dashboard`, and the UI's response was to throw
the sign-in card back in your face. Four Windows-only layers, all found by
driving the live install over the LAN rather than by reading the code.

*The machine did not know its own IP address.* `_local_addrs()` enumerated
interfaces by shelling out to `ip -4 -o addr` — a Linux command. On Windows it
raised, a bare `except` swallowed it, and the address set came back **empty**, so
`_origin_ok` — which admits a browser Origin naming any address of this box —
refused every non-loopback Origin. Browsers send `Origin` on POST but **not** on
same-origin GET, which is exactly why the dashboard looked healthy (cards filled,
models listed, GPU meters moved) and then refused to do anything at all.
Interface enumeration now goes through `psutil` everywhere (`_iface_v4()`), with
the `ip` parse kept as a fallback; the same table feeds `_lan_ip()`, which address
to tell a phone, and `_lan_subnet()`, both of which had been silently dropping to
a socket guess and a hardcoded /24 on Windows. `tests/test_gate.py` pins a fake
Windows interface table — no `ip` binary, `Ethernet` + `vEthernet (WSL)` +
`Tailscale` adapters — and asserts the address set, the chosen LAN IP (the WSL NAT
adapter and the /32 tailnet endpoint excluded), the /24, that a paired browser at
that address gets **past** the gate (405, not 403) and that an `evil.example`
Origin from the same socket is still refused.

*The Windows frontend never got the gateway wrapper.* `frontend/build.ps1` shipped
stock Next `server.js`, while Linux's `build.sh` swaps in `manager-server.js`, the
only thing that stamps `X-Manager-Remote` from the real socket peer. Without it the
backend could not tell the Manager's own browser from a LAN device: switching
Networking on made every `/api` call 403, `?token=` seeded nothing, and the local
dashboard was locked out of itself.

*Networking settings never reached the running process.* `windows/launcher.ps1`
forwarded `HOST`/`PORT` from the frozen scheduled-task argument only, so the
`0.0.0.0` bind that Settings writes stayed in `config/security.env` and never
happened — the dashboard was unreachable from the LAN whatever the card said — and
`MANAGER_TOKEN` was missing, which made the gate treat **every** LAN caller as a
local browser. Measured on the guest: an unauthenticated browser on the network
pulled live system stats from `/api/system`. The launcher now re-imports the pair
each supervised iteration and drops what the toggle removed, so Networking off
cannot leave a token or an open bind in the child environment. The update path
shows the same split: a fresh 0.5.581 install over a box whose `security.env`
already said `HOST=0.0.0.0` came back with both halves bound to `127.0.0.1` —
phone access off while the card still read on — where the same install with this
launcher answers `0.0.0.0`, `200` from the LAN with the token, `403` without.

*The firewall rule reported a success that only exists when elevated.* A
non-admin scheduled task got `netsh`'s rule-not-found error back verbatim and the
route swallowed it; now the exact elevated command is surfaced as `fw_note`, and
the rule covers the dashboard port as well as the API.

After the four, from the LAN on a real Windows 11 guest: no token 403, right token
200, wrong token 403, forged `X-Manager-Remote: 127.0.0.1` 403; from loopback both
200; and the llama.cpp backend installer ran end-to-end from the paired browser.

*The Docker media engines crashed instead of declining.* Radiance and Paiton run
as Linux/ROCm Docker containers (`--device /dev/kfd`, host networking,
`os.getuid`), and both start routes called `subprocess.run(['docker', …])` bare.
On a box with no `docker` CLI — every Windows install, and any Linux that never
installed Docker — that raised `FileNotFoundError`, and the global error handler
turned an ordinary missing prerequisite into `500 Internal error
(FileNotFoundError)`, a traceback in the manager log and an alert entry; measured
on the Windows guest against `/api/media/paiton/start` with a valid slug. The
dashboard does not offer those engines on a box that cannot run them (the engine
dropdown gates on the install flags), so what was broken is the API surface —
anything else talking to a Windows Manager hits it directly. Start and Stop now
answer `400` with the reason in words and what to use instead,
`/api/media/status` carries `docker.available` with the same message so the UI
can say so rather than offer a Start button, and
`tests/test_media_docker_guard.py` fails if any docker call is reachable before
the check.

# [0.5.581] - 2026-12-18

**The Windows upgrade one-liner was killing the install it was upgrading.** Run
it on a box that already had LLM Manager and it fetched the new package, stopped
the working install, then died clearing Mark-of-the-Web flags — leaving nothing
running and no dashboard. Found by running the published command on the stock
Windows 11 guest, twice: the first run died, the second finished and exposed
what the first one's output had been hiding.

*The Mark-of-the-Web sweep walked the previous install.* After unpacking, the
bootstrap unblocked **every file in the install directory**, including the old
`frontend\node_modules`. On `LongPathsEnabled=0` — the Windows default — one path
in there sits past MAX_PATH, `Unblock-File` answers `FileNotFound`, and with
`$ErrorActionPreference='Stop'` that is fatal. The guest died at
`specifierNameMatches.d.ts`, five folders deep, three lines after it had stopped
the running Manager. The sweep now covers only the extracted payload, which is
also the only tree that can carry a zone marker — npm's own output never did —
and one unreadable file is a note in the log, not an abandoned install.

*A failed setup no longer leaves the machine dark.* The bootstrap stops a working
install before replacing its files, so a setup that fails used to end with the
user's dashboard gone and the upgrade indistinguishable from a deletion. It now
restarts what it stopped before reporting the real failure.

*The final readout stopped calling a starting backend dead.* Setup waited for the
**frontend** only — usually still running from the install being upgraded — and
then printed `manager.ps1 status`, which said `port 9000: closed` for a backend
still importing on a perfectly healthy install. It waits for both now, gives the
backend its own budget, and if the backend never binds, says so and names its log
instead of printing a green summary over a dead one.

# [0.5.580] - 2026-12-18

**The first clean Windows install got to step 2, and four different things lied
about why it couldn't get further.** All of them were silent-failure bugs, and
none of them were Windows-specific in the way they looked. They were found by
actually running the shipped package on a stock Windows 11 guest instead of
reading the scripts.

*Lie one: "npm install failed".* It hadn't. `Invoke-Native` returned its exit
code as the function's return value, but in PowerShell a function's return value
IS its whole output stream, so the exit code arrived appended to the command's
stdout — and the callers compared that with `-ne 0`, which on an array *filters*
rather than compares. Any step that printed anything "failed" no matter what it
returned. npm prints a summary line, so setup reported
`npm install failed (exit  up to date in 469ms 0)` for an install that had just
succeeded, and stopped; the steps that passed were the ones that happened to
print nothing. The exit code now leaves out of band in `$script:NATIVE_RC`.

*Lie two: "missing python" — and then "python found".* Both wrong. On a stock
image `python` resolves to the Microsoft Store app-execution alias: a stub that
prints "Python was not found" and exits 9009. `Get-Command` says it exists, so
`-WithPrereqs` skipped Python and the install died two steps later at
`python -m venv failed`. The new probe in `windows/prereqs.ps1` rejects anything
under `Microsoft\WindowsApps` and actually runs the interpreter, while accepting
the python.org `py` launcher as a valid Python. The same probe stopped *running*
`node` and `npm` to test them, which had invented a "missing npm" on a box with a
working npm 11.21.3. `install-manager.ps1` carries its own copy — the bootstrap
runs before the package is unpacked, so it cannot dot-source the file — and a
contract test now fails if the two copies drift.

*Lie three: a dashboard that asked for a password it never had.* The Windows
install ships no Docker, and `_docker_container_state` called
`subprocess.run(['docker', …])` with no guard, so every media-card poll raised
`FileNotFoundError` (WinError 2), `/api/media/status` answered **500**, and the
frontend's error boundary unmounted the whole page. Then `global-error.tsx` — which
is supposed to show the sign-in card *when a gate 403 caused the crash* — showed it
unconditionally. A perfectly healthy backend was being debugged as an auth problem
because a card couldn't find Docker. Missing CLI and a refusing daemon now both
read as "no containers here", and the password card only appears when an `/api/`
call genuinely answered 403. Worth noting: this 500 would have hit **any**
Docker-less machine; Windows was just the first one to have no Docker and no
patience.

*Lie four: the error boundary itself.* Its advice ("check the Manager backend on
the host machine") was fine; the fact that it triggered at all was the bug, and it
swallowed the real 500 behind a login prompt. A crash should show the crash.

Tests: `tests/test_media_status_installed.py` (no docker / daemon down / idle
container), `tests/test_windows_hardening.py` (native exit codes reach the
caller), `tests/test_windows_package_contract.py` (the two prereq probes stay
identical).

# [0.5.579] - 2026-12-18

*Two silent failures, no crashes.*

* The Strata card's **Picture reading** toggle meant something other than what it
  displayed. `build_service` dropped `-e VISION` when the card's value equalled
  the card's own default (`on`) — but the image's unset default is an *auto*
  rule whose GPU reader wants a ≥24 GB card, so on a 16+32 GB split it resolved
  to **off** while the card kept saying **on**. Every explicit value now travels;
  only an explicit `auto` defers to the image (`tests/test_strata_vision_env.py`).
* The Windows install one-liner was unrunnable on a stock image:
  `iwr https://… | iex` dies because Windows PowerShell's `Invoke-WebRequest`
  renders through the Internet Explorer COM engine, and IE is gone. The README,
  the parity plan, the in-app panel copy and `install-manager.ps1`'s own header
  now say `iex (irm …)`, and that is what the downloadable asset carries.

# [0.5.578] - 2026-12-18

**0.5.577 shipped half a release; this one ships whole.** The AppImage job died
in `npm ci`: `eslint-config-next@16.5.1` states a peer of
`typescript >=4.8.4 <6.1.0`, and 0.5.577 had merged typescript 7.0.2 -- the
native compiler -- a few minutes earlier. `npm ci` on the release runner refused
to resolve the tree, so the job failed before the frontend ever compiled and the
release came out with the Windows zip and `install-manager.ps1` and **no
AppImage**. The Windows package job never touches npm, which is exactly why that
half got through.

*The pin.* typescript goes to `^6.0.3`: still an upgrade from the 5.9 line, and
inside the ceiling `eslint-config-next` publishes. Upstream has to lift that
ceiling before TypeScript 7 can load -- the same lag already holds ESLint 10
back, and for the same reason.

*The actual fix.* `Tests` now has a **frontend job**: `npm ci`, then
`npx tsc --noEmit`, then `npm run build`. It runs on **Node 20 to match
`appimage.yml`** rather than whatever a given laptop happens to run, because
npm's peer-dependency resolver differs across majors and that is how a lockfile
one generation accepts another rejects -- this machine is on Node 26 / npm 12,
which quietly nested a second TypeScript for the config, so `npm ci` succeeded
here and failed there. Until now the frontend had never been compiled on a push
or a pull request at all; the eleven dependabot upgrades merged earlier today
were green without ever building the thing they changed.

# [0.5.577] - 2026-12-18

**The toolchain underneath got dragged current, one dependency at a time.**
Twelve dependabot pull requests, each merged only after it was built, and not
one of them changes what the Manager does.

*Frontend, which the AppImage then inherits.* `next` 16.4.5 → 16.5.1,
`react`/`react-dom` 19.2.3 → 19.3.1, `lucide-react` 0.562 → 1.91,
`framer-motion` 12.43 → 15.0.2, `@types/node` 20 → 26.6.12, `typescript`
5.9 → 7.0.2 (the native compiler), plus the seven other members of the frontend
minor group. Nothing in CI compiles the frontend -- `Tests` runs only
`backend (ubuntu-latest)` and `backend (windows-latest)`, and the frontend is
built only in `appimage.yml` on a version tag -- so dependabot's green checks on
those PRs meant the Python still imported, nothing more. Each branch was
therefore checked on its own in a throwaway worktree off current `main`:
`npm ci`, `tsc --noEmit`, `next build`. All green separately, and green again as
the merged union, because separately-green says nothing about the combination.
`lucide-react` crossing 1.0 was the one with real risk: icons are static named
imports, so a removed export fails the build rather than the lockfile, and the
build said nothing.

*Held back on purpose.* ESLint 9.39.5 → 10.17.0 breaks its own tooling:
`eslint .` dies inside `eslint-plugin-react`'s `getReactVersionFromContext`,
which `eslint-config-next@16.1.4` bundles, because v10 removed the internal the
plugin reads the React version through. On 9 the same command runs and reports
206 problems (169 errors, 37 warnings) that nothing enforces. The PR stays open
until the config supports v10 -- the upgrade buys nothing and costs the linter.

*CI and Python.* `actions/checkout` 4 → 7, `setup-node` 4 → 7,
`upload-artifact` 4 → 7, `setup-python` 5 → 7, `softprops/action-gh-release`
2 → 3, `pytest` to `>=9.2.0,<10`, and the Windows-only `huggingface_hub` pin
2.6 → 2.7. `checkout@v7` landed conflicting with the bumps stacked beside it in
the same workflow lines; the fix was a merge on dependabot's own branch, not a
force-push, with the lockfile re-resolved per package instead of hand-merged.
The six frontend PRs also conflicted with *each other* in
`package.json`/`package-lock.json`, so each one was re-based on the `main` the
previous one had just moved. `setup-python@v7` and `checkout@v7` were exercised
by the very run that followed them. Three of these (`setup-node`,
`upload-artifact`, `action-gh-release`) appear only in the release workflows, so
this release is their first real run.

# [0.5.576] - 2026-12-17

**Four Windows decisions stopped being guesses, and memory asks where its
embeddings come from.** All four came off the parity plan's own fragile list
(docs/windows-parity-plan.md section 10): places where a script read a signal
that lies, and the failure only shows up on a desktop.

*Start at logon registers under the account Windows actually logged us into.* The
task's principal came from `$env:USERNAME`, which on a Microsoft-account or
Azure-AD desktop is a truncated or mapped form of the name. `Register-ScheduledTask`
accepts it, the task reads as ready, and it never fires: the silent version of
start-at-login failing, on exactly the locked-down machine where the rest of the
install already struggles. It now reads
`[Security.Principal.WindowsIdentity]::GetCurrent().Name`.

*Long paths are called out before they fail.* `frontend\node_modules` passes 260
characters, and the CreateFile error that results never mentions the limit. The
setting is an administrator's, so the setup script does not touch the machine --
it prints the setting, the command, and where to run it before the build starts.

*winget's answer is read instead of inferred from its exit code.*
`winget list --id X --exact` can exit 0 while printing "No installed package
found", and that one boolean chose install, upgrade or "already there".

*Basalt downloads are verified on both platforms.* Upstream publishes
`release.json` with a sha256 per asset, plus `.minisig`; nothing consumed them.
A size floor catches an error page but not a truncated or swapped archive, which
unpacks cleanly and fails at launch. Both installers now pin the digest for the
exact asset and refuse when it is missing or mismatched, the rule the LocalAI
card already followed; the extractor was run against the real v0.8.0 manifest.

*Memory on Windows no longer bakes in a dead embedding address.* The installer
defaulted the embedding endpoint to `http://127.0.0.1:8091/v1`, a port nothing
listens on there, because llama-cpp-python publishes **no Windows wheel** --
source only, wanting CMake and a C++ toolchain. The install finished and the
first memory write failed somewhere the log never looked. The endpoint is now
stated: the card gained an "Embeddings endpoint" field and a "build one on this
PC" checkbox, on Windows only, since POSIX always builds its own embedder and has
no reason to ask. With neither given, the script uses the local port only if
something is already answering there, and otherwise stops and names both options.
Opting into the local build without an address still lands on the port it is
about to start on.

*LocalAI gallery models stop reading "not downloaded" next to their own file.*
The tell is a `<name>.yaml` in LocalAI's data home, which is `%LOCALAPPDATA%` on
Windows and `~/.local/share` on POSIX; only the POSIX one was ever checked.

Pinned in `tests/test_windows_hardening.py` without needing a Windows machine:
the task principal, the long-path warning, the winget check, both checksum
verifications, the embedding rule and its flag plumbing, and the gallery scan
with the platform forced. What only hardware can still answer is unchanged: the
one-liner's first run end to end, a real memory install, cancelling a job
mid-step, and a bench run.

# [0.5.575] - 2026-12-17

**Memory installs on Windows, and the card answers "will it come back after a
reboot?".** The first Windows release decided OpenViking would stay on Linux.
Two of its three stated blockers were wrong: the package publishes **win_amd64**
wheels on PyPI (no compiler needed), and the "it runs as two systemd services"
objection had already been answered by the owner choice in 0.5.574 — manager mode
needs no service manager at all. What was actually missing was the install script,
so it was written: `scripts/windows/install_openviking.ps1` and
`uninstall_openviking.ps1`, the shell script's eight steps in PowerShell (venv,
packages, embedding, `ov.conf`, CLI config, import check, Hermes profile wiring),
with the same rules the others follow — every step verified, a step that reports
failure stops the job, existing configs never overwritten, `-DryRun` shows the
plan. Memory on Windows therefore starts as the Manager's own child, comes back
when the Manager's logon task starts it, and points at an embedding endpoint
wherever that is (`-EmbedApiBase`, or `-LocalEmbed` to build one locally); no
service or second logon task is created, because that would be a second owner
starting behind the card.

Fixing the port also flushed out Linux-shaped assumptions in the shared code, all
of them real:

- **`venv/bin` was assumed.** A Windows venv keeps its executables in
  `venv\Scripts\*.exe`, so the fallback commands (used when there are no unit
  files, which is every Windows host) found nothing and manager mode reported
  "nothing to run" after a successful install.
- **A path with a space broke the start.** `C:\Users\Some One` was quoted when the
  command string was built and then split again without unquoting, so the Manager
  would have exec'd a program called `C:\Users\Some`. Build-and-split is now one
  pair of helpers with that round trip pinned by a test.
- **Stop could not reach a child it had adopted.** After a Manager restart the
  children are still running and the pid file is the only proof of them; the stop
  path called a function that does not exist, so it raised and left a server
  holding port 1934 while the card said stopped.
- **The power button was systemctl-only**, so in manager mode — the default where
  there is no service manager — it answered an error and did nothing. It now
  follows whoever the card names as owner; changing the owner stays a separate
  button, because only that one has to stop one side and start the other.
- **The installed-version check missed the Windows layout** (`venv/Lib/
  site-packages`, no `pythonX.Y` directory between), which made an installed
  Viking read as missing.
- **"Comes back after a reboot" was a guess.** It now follows the owner the user
  chose, and on Windows it is checked: the Manager's own logon task is what brings
  memory back, so if that task is disabled the card says *will not start by
  itself* instead of promising. The card has a line for that answer in all ten
  languages, and hides the Viking startup switch in manager mode, where the real
  setting is the Manager's own.

Tests: `tests/test_openviking_windows.py` (gate, the parameter names the
dispatcher actually passes, no service created) plus six in
`tests/test_openviking_mode.py` covering the Scripts layout, the spaced path,
adopted-child stop, the power button's two owners, autostart in manager mode, and
the Windows version check. Two older suites were also lying to us: the autostart
tests asked the real machine who ran Viking before answering, so they passed on a
box that had the units and failed on a runner that had never heard of OpenViking,
and the fallback-command fixture hand-built a `venv/bin` tree that the Windows
runner happily accepted while a real Windows install found nothing there. Both
now pin their own premise. The first real install on the Windows box is still
owed.

# [0.5.574] - 2026-12-17

**OpenViking now has a chosen owner: a service, or the Manager's own processes.**
Memory that only works while the dashboard is open is a half feature, and a
service the Manager cannot see is a half answer — the two used to be decided by
which script ran, not by the user. The OpenViking card now asks the question
directly: **Run as a service** (systemd user units: auto-restart, still answering
after a reboot with the dashboard closed) or **Run with Manager** (the server and
embedder started as the Manager's children, restarted by the watchdog if they
die, stopped when the Manager closes — and because that mode needs no service
manager, it is how a Windows box can run memory at all).

One owner at a time, enforced rather than advised: switching hands stops **and
un-enables** the side that loses first, so a login cannot start a second server
underneath the one you chose; if two owners appear anyway (a manual
`systemctl start`, for instance) the Manager releases its own children and says
so, and the card names the owner in red. Owner and reboot behaviour are detected
from the service manager and the running processes on every read, never
remembered, so the card cannot drift into a story about a process that died. The
Manager's children are tracked by pid file as well as by handle, so a Manager
restart does not silently orphan a server that still holds port 1934 while the
card claims nothing is running. Supervised restarts are capped — a server that
cannot bind its port is restarted a handful of times and then reported, not
looped forever. New `GET/POST /api/installer/openviking/mode`, and `detect` now
answers `mode`, `owner` and `reboot` alongside `running` and `autostart`. Twelve
tests pin the handover, the overlap, the cap and the adoption; strings in all ten
dictionaries.

# [0.5.573] - 2026-12-17

**The startup control now says when it cannot know.** The control added in
0.5.572 rendered only when the answer was true or false, so on a machine with no
service manager — a Windows box, or any host where nothing answers `is-enabled` —
the card said nothing at all about startup. That is exactly the case where
silence is worst: a person cannot tell "won't start after a reboot" from "nothing
was there to ask". Unknown now shows as a plain label with the reason in its
tooltip, and the toggle appears only where it can act. Both strings in all ten
dictionaries.

# [0.5.572] - 2026-12-17

Two things that had gone invisible — one by apology, one by accuracy.

**The Update button disappeared exactly where it was needed.** An AppImage
payload is a read-only squashfs and the Windows package is unpacked files: no
checkout, so nothing to `git fetch`, so the button rendered `null`. A silent
non-answer to a question that has a real one. It is now always present and, in
that shape, asks GitHub for this project's newest release — `api.github.com`
first, and the auth-free `/releases/latest` redirect when a residential IP gets
its 403 — then names the file to get: the AppImage, the PowerShell one-liner, the
Windows package, each with the platform label the release workflows already stamp
on the asset, and its size. Cached six hours, `?force=1` from the UI, and a
version it cannot parse never nags. The repo comes from `origin` when there is
one, so a fork never compares itself against someone else's tags.

**Readable model names, with the quant and the file still in the room.** The
gateway published only `svc-<card key>` — accurate, unreadable, and precisely the
string a friend types into a chat client while the quant, the GGUF file and the
port stay behind on my machine. A running card is now published a second time
under a name derived from its own model string, so the quant token survives
(`Qwen3.8-Flash-Next IQ3_S` → `qwen3.8-flash-next-iq3_s`), and `svc-<key>` stays
because keys, `gw_*` Hermes profiles and setup scripts already spell it. The
metadata travels WITH the name: the route summary carries a legend per route (the
card's label, its model string, the id the engine answers with — on a GGUF card
that IS the file name — and the port), and the friend's setup script prints that
legend above the model name it bakes, in bash and PowerShell alike.
`/api/gateway/name` renames a card's public name and refuses `svc-`/`cloud-`
prefixes and any name another card already owns — a stopped card's would-be name
included, because LiteLLM treats two entries with one name as a load-balancing
pair, and a quiet collision would split someone's chat across two machines.

Also: `gw_<card>` chat profiles get `model.default` re-pointed at a route that is
actually published, after a route bounce and at boot — Hermes matches that name
literally against the gateway's `/v1/models`, so an unpublished name is not a
stale label, it is a chat that cannot start; an orphaned profile gets reported
once instead of guessed at. `/api/chat/models` gives the chat picker the live
route names plus that same metadata, with saved-but-stopped cards listed as
stopped rather than silently missing, and the model pickers now read from it —
value still the internal `svc-` name, because already-minted keys and setup
scripts spell it.

**OpenViking's startup is now a choice, and the card says which it is.** A power
button says whether memory answers right now; nothing said whether it would
answer after a reboot, which is the failure that only shows up once the machine
has moved. The card carries both: `is-enabled` is read from systemd, not replayed
from what we last clicked, and `enable|disable` is its own control. Corrected the
Windows refusal while there — it blamed llama-cpp-python, but OpenViking ships
Windows wheels and has msvcrt lock paths; what is missing here is a logon task,
and its embedding/VLM are plain OpenAI-compatible endpoints that can stay on
another machine.

**Removed the Chat tab's backend relay (`/api/chat`).** The tab itself went away
in `b20a4ea` as a poor fit, but the endpoint stayed: 175 lines that hold each
card's API key server-side and forward messages to its chat port, plus the
Hermes-agent turn runner and a model-name guesser — with its only remaining
caller its own test file, and no mention in `docs/API.md`. A route that lets a
caller talk to internal model ports using keys it cannot see is surface area
without a purpose; anyone who needs to chat gets a scoped friend key and the
gateway, which is the documented path. `/api/chat/models` (the picker list) and
`/api/chat-order` (the sidebar) are separate and stay.

# [0.5.571] - 2026-12-17

Third and fourth passes at the Windows port. One took the 25 shipped `.ps1` files
themselves — the layer the previous two took as given, because on a real desktop
the installer *is* PowerShell. The other went through `app.py` line by line, and
found calls that used the right cross-platform API with POSIX-shaped parts inside
them. What was wrong was mostly **what happens at the moment a step fails** — the
kind of thing that parses clean and only bites on a user's machine. Findings, fixes
and the remaining hardware questions are §10 and §11 of
`docs/windows-parity-plan.md`.

### Fixed — PowerShell semantics

- **Setup could abort on a warning.** `pip`, `npm`, `npx next build` and `winget`
  ran under `$ErrorActionPreference = 'Stop'` in `windows/setup.ps1`,
  `frontend/build.ps1` and `windows/install-manager.ps1`. Windows PowerShell 5.1
  makes a native command's stderr a terminating error, and those tools write
  notices there every day: the first-run install dies mid-step, before the exit
  code that would have judged it correctly is read. Natives now run with the
  preference dropped and are judged by `$LASTEXITCODE`, which four sibling
  installers already did.
- **`Invoke-Checked` reported PASS for commands that never ran.** A name that is
  not on PATH never sets `$LASTEXITCODE` and execution continues, so the helper
  compared against the *previous* step's 0. All three installers that share it
  now clear a sentinel first; `install_comfyui.ps1` also gained the
  venv-interpreter existence check its siblings have, so it can no longer print
  `Done` with nothing installed.
- **Uninstallers could die half-done.** Ten `Stop-Process -Id … -Force` sites were
  unguarded: a process that exits between enumeration and kill raises a
  terminating error under `Stop`, leaving binaries and PATH half-removed and the
  job reporting success.
- **Stop missed servers over case.** `pc.ps1_stop` filtered on
  `$_.CommandLine.Contains(path)`, and .NET's `Contains` is ordinal — `C:\Users\j`
  never matches the `C:\Users\J` the volume reports. `windows/manager.ps1` already
  lowercased both sides, so stop worked from one entry point and silently failed
  from the other, and the next start died on a bound port.
- **`-KeepVenv` deleted the venv.** The LiteLLM uninstaller's flag was inverted: it
  removed the environment and kept `config.yaml`, `manager.key` and the pairing
  records.
- **LAN setup lied about the firewall.** A scheduled task starting at logon never
  raises the Windows firewall prompt, so `-Lan` bound `0.0.0.0`, looked healthy and
  refused every inbound connection. The banner now says so and points at the
  Networking card, which prints the rule the box needs.
- **The bootstrap printed a port it did not read.** `install-manager.ps1` hardcoded
  `http://127.0.0.1:3000` instead of asking `windows/ports.ps1`, the same source
  `manager.ps1` and the launcher use.
- **llama.cpp installs at a custom path showed no version**: `detect_llamacpp` read
  the version stamp only under `~/llama.cpp`, where the installer does not always
  write it.
- **Friend setup scripts could be unparseable**: display names went in with their
  Unicode intact (5.1 reads the file as ANSI, where a curly quote *is* a quote
  character) and an account label sat in a double-quoted string where `$` expands.
- Smaller: `install_basalt.ps1` had no download size floor, `install_llamacpp.ps1`
  keyed its temp dir on the release tag (two runs of the same tag deleted each
  other's extraction), and its zip no longer keeps the Mark-of-the-Web.

### Guards

Two new both-shard scans in `tests/test_windows_script_hygiene.py` (`Stop-Process`
without `-ErrorAction`, an `Invoke-Checked` without its sentinel). The 5.1-grammar
parse lists that covered 23 of 25 scripts are now directory-driven, so new scripts
are parsed by the parser users actually have. The case-sensitive stop filter is
asserted at the source level on Linux and against real processes on the Windows
shard; a friend name full of curly quotes, an em dash and a `$` has to come out
pure ASCII.

### Fixed — `app.py`, where a correct call was still built the POSIX way

A third pass over the backend itself confirmed the ported surface is clean (no
`SIGKILL`, no `os.kill(pid, 0)`, no raw `killpg`, no `shell=True`, `/proc` behind
`_HAS_PROC`, Tailscale through `_ts_exe`) and found the calls that used the right
API with POSIX-shaped parts:

- **The LiteLLM gateway could not come up on Windows.** `_litellm_ensure_running`
  put the venv on `PATH` with a hardcoded `':'`; the separator there is `;`, so the
  venv never appeared, prisma's generate step failed, and the gateway "did not come
  up on :4000" after a two-minute wait. That is the service the friends, pairing
  and LAN routing all run through.
- **The model map showed every folder as 0.0 GB.** `_du_gb` shelled out to
  `du -sb`, swallowed the error and returned zero — so a 40 GB checkpoint looked
  undownloaded. It walks the tree with the same time budget where `du` is missing,
  and a hub-cache blob reached by a symlink is counted once.
- **A stack restore restored nothing.** The restart thread ran `systemctl --user
  restart` with no Windows arm, one line under a response that had already promised
  the backend was restarting to apply the restore.
- **The Hermes endpoint switch lied about failing.** It restarted the gateway
  through systemd, so on Windows it reported failure *after* `hermes config set`
  had already pointed Hermes at the new port. The CLI restarts its own gateway
  there.
- **OpenClaw was a raw `WinError 2`.** Two bare `systemctl --user` calls, one of
  them after the provider config had been rewritten; the harness now refuses the
  kind by name on Windows.
- **Chat on a Windows LocalAI card could not start**: the harness built
  `d/'local-ai'` while the media card correctly used `local-ai.exe`.
- **The OpenHands harness lied in both directions**: `pgrep -f agent-canvas` for
  liveness (missing tool → "Agent Canvas did not come up", for one that was
  booting) and `pkill -f` for stop (a no-op that left the canvas stack running).
  Both use the cross-platform process helpers now.
- **The metrics shim could turn a spawn problem into a 500** on the ollama and
  lmstudio cards' metrics poll; it now logs and lets the card fall back to the
  engine's own numbers.
- **One rule for Windows executable names.** Nine places spelled `.exe` and
  `Scripts`-vs-`bin` inline — the mistake an earlier release had already been
  burned by. `pc.exe_name()` and `pc.venv_bin()` are the only spellings now, and a
  test rejects the inline form.

### More guards

`tests/test_windows_posix_tool_calls.py` AST-scans every subprocess call in
`app.py`/`installer.py` whose argv[0] has no Windows equivalent (`systemctl`,
`journalctl`, `pgrep`, `pkill`, `nmcli`, `ufw`, `build.sh`, …) and requires an
`IS_WINDOWS` arm or a `shutil.which` probe near it; separate tests keep `pgrep` /
`pkill` inside `platform_compat.py` and reject a `PATH` assignment built with a
literal separator. `tests/test_model_sizes.py` measures the size fallback on a real
tree, and `tests/test_windows_platform_compat.py` pins the naming rule for both
platforms.

### Fixed — the GPU it could not see, and fifteen more venv paths

A fifth pass over the loaders, harnesses and detection code found the platform
branch that was missing entirely: **`get_gpu_info()` had no Windows path**, so on an
AMD desktop it returned an empty list. The GPU widget went blank, the ComfyUI picker
had no card to select (its Start button quietly did nothing), the VRAM budget map came
back empty so the pre-start fit checks skipped themselves, and every fit estimate fell
through to a 16 GB default — on a 12 GB card. `get_gpu_info()` now falls back to WMI
there. The card *names* are trustworthy; the *sizes* generally are not, because
`Win32_VideoController.AdapterRAM` saturates at exactly `0xFFFFFFFF` on every card
over 4 GiB. A reading of exactly that value is reported as unknown, and an unknown
card is left out of the VRAM budget map rather than entered as "0 bytes free", which
would have refused to start anything. A real 64-bit reading is believed.

- **Fifteen venv paths were spelled the POSIX way.** `<venv>/bin/python` appeared in
  the ComfyUI Start argv *and* in the matcher that reads that same command line back
  (so Stop missed the server it had started), in four media launchers, in six
  "is it installed" probes — where it reads as *not installed* — and in three
  Training Center paths. All use `pc.venv_bin` / `pc.venv_python` now, with a test
  that rejects the literal.
- **Hermes was "not found" on a Windows box that has Hermes.** Three copies of the
  candidate list existed and none knew the native install under
  `%LOCALAPPDATA%\hermes\bin` — the location the Manager's own friend setup script
  resolves. One helper now, `pc.hermes_bin_candidates()`.
- **`rocm-smi --showpids` was asked on every status poll** on a platform where it
  does not exist, adding a log error per TTL.

### Fixed — a profile's API key was written world-readable

CodeQL alert 278 was the one real finding in the current scan. Every secret this
app writes is chmod `0600` — `auth.json`, `friends.json`, the minted endpoint keys,
`security.env`, the alerts and cloud config — **except** a Hermes profile's `.env`,
which was written with `write_text()` and never chmod-ed. On a box with the common
`022` umask that leaves the endpoint key readable by every other account from the
moment it is saved, which is exactly when the Manager writes it: during a profile
install. `_write_profile_env` now goes through `_write_private()`, which opens the
file `0600` and `fchmod`s the descriptor, so there is never a readable version
(`write_text` + `chmod` would still leave a window between the two).
`_tighten_secret_files()` runs on boot and pulls in `.env` / `config.yaml` files an
older build left open, reporting through the alert path rather than quietly. This
machine's files were already `600` — Hermes and the installer create them that way —
so nothing here had leaked; the fix is for the install path that does. On Windows
the mode bit is decorative (read-only flag); the protection there is the per-user
`%USERPROFILE%` ACL. Five tests in `tests/test_secret_file_modes.py`, including that
a clean box raises no alert.

# [0.5.570] - 2026-12-17

Two passes over the Windows port, asking the same question each time: what does
this line do on a box where the paths, names and signals are different? Neither
pass could be run here — this is a Linux host — so every finding is cited by
file and line in `docs/windows-parity-plan.md` (§8 and §9), and each one now has
a test or a source-scan guard that fires on **both** CI shards. The Windows
hardware checks the repo has always owed are listed at the end of §8; they are
the reason this is a release to test on a Windows box rather than a claim that
the port is finished.

### Fixed — the system-call class (§8)

- **The LiteLLM gateway was never bounced on Windows.** `_litellm_bounce` used a
  bare `signal.SIGKILL`, which does not exist on win32: AttributeError, the proxy
  keeps routing the **old** table, and every caller believes the new one is live
  — the exact failure 0.5.569 set out to end, reintroduced by a platform that
  lacks the constant.
- **A liveness probe that kills.** Two shim pidfile probes used
  `os.kill(pid, 0)` as "is it alive". On Windows that path is
  `TerminateProcess`, so asking the question ended the metrics shim.
- **Cancel on a running install 500'd.** `installer.cancel_job` used
  `os.getpgid`/`os.killpg`; neither name exists on win32. Same shape in
  `traincenter/engines.py` (twice, plus a `killpg(p, 0)` probe) and
  `runs.stop_job`.
- **Rollback lied.** `rollback_apply` ran `build.sh` + `systemctl` unbranched,
  both swallowed inside their own `except` arms, while the response said
  "Rolled back — the UI is reloading". The running code never changed
  (`updater_apply` was already branched; the rollback was written after it and
  copied the pre-branch shape).
- **`bash` where no shell was needed.** The Hermes gateway restart shelled out
  `bash -c '<hermes> gateway restart'` (no bash on Windows) and Agent Canvas MCP
  registration `Popen(['bash', 'register_ov_mcp.sh'])` — the second failed
  *after* the canvas came up.
- `platform_compat.py` is now the only place any of this is touched:
  `SIG_TERM`/`SIG_KILL` (escalate to SIGTERM where SIGKILL is absent),
  `pid_alive`, `group_alive`, `kill_group(grace, escalate)`, `kill_tree`
  (POSIX: one group signal; Windows: walk the child tree with psutil, terminate
  bottom-up, kill survivors after the grace). New guards in
  `tests/test_windows_portability.py` scan every repo `.py` with `ast` —
  comments cannot fake them — and fail on a bare `SIGKILL`, a `kill(pid, 0)`
  probe or a raw `getpgid`/`killpg` outside the guard. That guard earned its
  keep in its first minute: it caught `installer.py`'s escalation, which the
  hand read had missed, then caught its own test file.

### Fixed — the product-logic class (§9)

- **Basalt could not be found by either side of the app.** The process tell was
  a two-word string (`'basalt serve'`) while the matcher only looked inside
  `argv[0]`, where no such string can ever appear; the Windows override
  (`'basalt_config.json'`) was an *argument*, so it matched nothing either. The
  manager's own Basalt was invisible to Stop, which fell through to "whoever
  holds port 8085" — possibly a Basalt the user started by hand — and invisible
  to the running badge. One `tell_matches()` now: the program name must be
  `argv[0]`'s basename, tell words must be adjacent argv elements, and Basalt
  additionally requires the config file only the manager writes
  (`MEDIA_PROCESS_ARG_TELL`), so a hand-run server is never taken for ours.
- **Media counters read `/proc`.** `_proc_started` matched the whole joined
  cmdline (the loose rule the fugue incident killed) and then read
  `/proc/<pid>/stat`, which does not exist on Windows — so every Windows call
  returned None and, since `MEDIA_RUN_SINCE` only covers manager-launched
  backends, a backend the user had started reported zero images/videos/audio
  instead of the real counts. Start time now comes from psutil everywhere.
- **Cards reading the wrong names on Windows.** The KoboldCpp card probed the
  POSIX binaries and reported no GPU stack at all; LocalAI's "install these
  models" required `local-ai` next to the `local-ai.exe` its own installer
  writes, so it answered "not installed" on a box where it is; native llama.cpp
  was handed `/usr/bin/python3.14` as its `--python` (FileNotFoundError before
  it starts) and the ComfyUI model-download script pinned that interpreter too.
- **Media Curation on Windows.** 'Show in folder' 500'd (XDG code with
  `os.getuid()` in it, unbranched), and Delete moved files into a freedesktop
  Trash folder the Recycle Bin ignores — a "deleted" file no UI could restore.
  It opens Explorer now and sends things to the Recycle Bin through in-box .NET.
- **17 call sites passed `start_new_session=True` directly.** CPython accepts
  and **ignores** that keyword on Windows, so the console window the detached
  helper was written to hide stayed visible for shell jobs, training runs,
  metrics shims and folder openers — and the code believed each child had a
  process group it could signal. All of them go through `pc.detached_kwargs()`
  now, and a direct `start_new_session=`, an image-interpreter path outside a
  platform branch, or an `os.getuid()` outside the guard fails the suite on both
  shards.
- **A permissions message turned into a 500.** `installer._searxng_fix_dir_perms`
  called `os.getuid()` *inside* its `except OSError` arm: on Windows the
  AttributeError sailed past the handler that was there to explain the failure.

### Fixed — "where did my download go" had three answers (both platforms)

Not a Windows bug, and the one most likely to have been noticed on this box:
`hf download --local-dir` does **not** write the HF hub cache, yet that cache was
the only place the card's 'downloaded' flag and Delete ever looked — and the LM
Studio card globbed two levels deep where its own downloader writes one level.
So a 39 GB `gpt-oss-20b` sitting in `~/vllm-models` since November was still
shown as "not downloaded", and Delete answered "not found on disk" for the
folder the card itself had created. `DOWNLOAD_ROOTS` / `model_download_dir()` is
now the single resolver feeding the POSIX shell scripts, the Windows builder, the
'downloaded' flag and Delete (whose containment fence lists both roots), pinned
against the scripts that do the writing by `tests/test_model_download_paths.py`.
Half-downloads stay honestly unfinished: a directory holding only
`.cache/huggingface` partials does not count as downloaded.

# [0.5.569] - 2026-12-17

- **The gateway now follows your models instead of waiting to be asked.** The LiteLLM route table was rebuilt only when a key or invite was minted, when the gateway was (re)installed, when a service's **Chat** button was clicked, or when someone called `POST /api/litellm/router` by hand — and nothing in the UI calls that last one. So a service started after the gateway had **no route at all**, and a stopped one kept a route that did not error: a `svc-<key>` whose `api_base` is dead trips LiteLLM's fallback and walks on to the cloud chain, spending quota on a model the user believes they turned off. Start and Stop now go through `_litellm_sync_routes()` behind `_litellm_routes_may_have_changed()` — a 5 s debounce that collapses a Stop→Start or a watchdog restart storm into one sync, kept off the request path so it can never show up as `vllm: service start failed: …` on the card again. Saving or deleting a Cloud endpoint hooks the same path.
- **Why applying a change means restarting, and why that needs a guard.** `POST /model/new` and `/model/delete` would apply without bouncing anyone, but the proxy refuses them: *"Set `STORE_MODEL_IN_DB='True'` to add a new model"* — a database the Manager deliberately does not run. The only honest apply is rewrite `config.yaml` and restart the proxy, so the same change that makes a miss impossible (sync on every cast flip) would otherwise bounce the gateway out from under the chats using it. `_litellm_sync_routes()` compares the **built** table against the last one it built and against `config.yaml` on disk, and bounces only on a real difference. The on-disk comparison is what stops a Manager restart — which forgets the in-memory hash — from re-bouncing a gateway that already loaded exactly that file.
- **A refresh that fails is now a fact, not a thread that died quietly.** A bounce that gives up (`ignored SIGTERM and SIGKILL`) left a dead background thread and a gateway serving a table the cast no longer matches. It now writes a `litellm-routes` issue bell, marks `_LITELLM_SYNC['action'] = 'stale'`, and `/api/model-access/status` carries `route_sync` — the local and cloud route names, the last action and its age — which the Model access card shows as a routes line plus an amber warning when stale. Names only: no api key crosses that endpoint.
- **Chat profiles stop going stale in the one window nobody watches.** A profile is pointed at a port when the card's **Chat** button is clicked, so a restart that moved a port left the profile dialing the old one until someone clicked again. A boot pass (`_hermes_profiles_boot_check`, ~8 s after start, off the request path) re-points profiles that **already exist** against the endpoint that answers today. It deliberately does not re-`doctor` or re-create them: a Hermes profile is something the user tunes by hand, and rewriting it at boot would undo that tuning — the sweep writes `model.base_url`, `model.api_key` and the profile's `.env` key, skips cards with no live port, and never creates a profile.
- **Tested on both sides of that trade.** `tests/test_litellm_routes.py` (12 tests, pure state: no processes, no proxy, no network) pins that the first sync restarts a running gateway; that three further syncs of an unchanged cast bounce it **once** in total; that a changed port bounces exactly once more with the new `api_base`; that a Manager restart with a cold memory and a matching `config.yaml` does not bounce at all; that a stopped cast leaves the route table while a saved cloud endpoint still gets its route; that having nothing to route leaves a running proxy alone rather than killing it; that a failed bounce rings the bell and reads `stale`; that the debounce collapses six flips into one sync **and clears its own flag** so the next real change is not lost; that `route_sync` reaches the card without leaking a card's api key; and that the boot sweep re-points only existing profiles and survives one card whose re-point explodes.
- **Seen live, on deploy.** The boot pass on this host found the on-disk table did **not** match the cast and did exactly one bounce (`route_sync: action "restarted", reason "boot"`); two manual `POST /api/litellm/router` calls after that both answered *"routes already match the cast — no restart needed"* with the proxy's pid unchanged, and the bound chat profile's `config.yaml` was left untouched because its `base_url` was already right — the idempotence lives inside `_apply_profile_settings`, which only shells out on a real difference.

# [0.5.568] - 2026-12-17

- **The friend setup scripts now keep what they replace.** Both halves rewrite two whole blocks of a `config.yaml` and a `.env` the friend may have tuned by hand, and until now the previous contents were simply gone — no undo, and a friend who came back later to change something had nothing to compare against. A copy is written first under `.bak-manager`, the same suffix the Manager's own config writers use, so the undo is a file the friend can find in the folder they were told about. The PowerShell copies sit **inside the same `try`** as the writes, so a folder this account cannot write to still ends with a reason instead of half-done; both halves now report `config written: ... (previous copies kept as *.bak-manager)`.
- **Proved by running one half, not by reading it.** The bash script's config step is executed for real against a throwaway Hermes folder (`tests/test_friend_scripts.py::test_bash_rewrite_keeps_the_file_it_replaces`) — `python3` exists on every shard, so unlike the PowerShell tests this one never skips, and it asserts the backup holds the **pre-run bytes** of both files, plus that a second run leaves the result identical. The same assertions were added to the existing PowerShell execution test, which runs on the Windows shard, and a drift guard holds `.bak-manager` in **both** templates so a future edit cannot drop the undo from one side only.
- **The served script's `Content-Type` said `charset=utf-8` twice.** `Response(..., mimetype='text/plain; charset=utf-8')` set a type that already carried a charset, and Flask appended another: `text/plain; charset=utf-8; charset=utf-8`. Harmless to `iwr`/`curl`, wrong all the same, and the kind of thing that makes a later "why is this body being decoded oddly" hunt start from a false premise. Now `content_type=`, and the fetched header reads `text/plain; charset=utf-8`.
- **A test was rewriting the live friends store, and it cost a real friend.** `tests/test_friend_scripts.py` faked the store by patching `_friends_load`; the fetch route backfills a missing one-line-download token, and minting a token **saves the whole row list** — so running that file wrote its fixture row straight over `~/.local/share/llm-manager/friends.json`. The friend minted minutes earlier was gone, its `/api/fs/<slug>/<token>.ps1` answered 404, and the fixture ("Ada O'Brien", created 2026-01-01) was sitting in the real store instead. Fixed with an autouse fixture that repoints `FRIENDS_FILE` for every test in the module — patch the store **path**, not just the loader — and verified by hashing the live file around the whole suite (`sha256 ... before/after`, unchanged). Recovery on this host: the gateway key the wiped mint left behind (`friend-compute1`) was deleted through the Manager's own key list/delete routes, and the friend re-minted with a working pair of fetch URLs.
- **Worth knowing before it bites someone else:** LiteLLM refuses a duplicate `key_alias` with a bare `Bad Request`, which is exactly what a re-mint hits when a friend row is lost outside the revoke path (the key stays behind). The mint now surfaces that as `gateway refused: Bad Request`, which is true but not useful — cleaning the stale alias by name is the workaround, and giving that case its own message is a small follow-up.
- **The backup assertion was newline-naive, and only the Windows shard could say so.** The `v0.5.568` Tests run went red on `windows-latest` with `the .env backup is not the pre-run file`: the fixture is written with `write_text`, which turns `\n` into `\r\n` on Windows, and `Copy-Item` faithfully copies **those** bytes — so comparing the backup to an LF-only literal fails while the script does exactly the right thing. Reproduced here by writing the fixtures with `newline='\r\n'` and watching the old comparison fail and a byte-for-byte one pass ("the script kept the right bytes; the assertion was newline-naive"). Both friend-script tests now capture the fixture bytes off disk before the run and compare those, which is what the promise actually says. Test-only: the shipped `0.5.568` assets are unaffected, and this lands with the next tag rather than rebuilding a 132 MB AppImage for a test file.

# [0.5.567] - 2026-12-17

- **A friend who cannot paste can now type one line.** The setup script is around 5 KB, which is fine to copy and impossible to carry: the box being set up is a different machine, often with nothing open to paste into. **Model access → Setup script** now shows a single fetch command above the script — `iwr <url> | iex` on Windows, `curl -fsSL <url> | bash` elsewhere — served at `/api/fs/<slug>/<token>.ps1|.sh`. The path token is the entire credential: 10 characters drawn without `0/o/1/l/i` so it can be read off a screen, compared with `hmac.compare_digest`, served `Cache-Control: no-store` because the body carries an API key, and dead the moment the friend is revoked. Friend rows minted before this release get a token on first use.
- **The URLs live under `/api/` for a reason.** The Next front end forwards only `/api/*` to the Flask backend, and the dashboard port is what `tailscale serve` publishes (9443 → 3000). A route outside `/api/` would 404 through the tailnet address no matter what the backend does, so `tests/test_friend_download.py` pins the shape rather than trusting it.
- **The auth exemption is scoped, and tested as scoped.** The gate still blocks cross-site and Origin-mismatched requests, and still demands the Manager password when one is set — `/api/fs/` is exempt from *that* requirement only, since the friend fetching it has no Manager password by definition. Pinned both ways: a tailnet caller with no password fetches the script and gets 403 from `/api/model-access/friends`; a cross-site browser fetch of the same script URL is refused.
- **The Windows data folder is probed, not assumed.** Hermes documents `%LOCALAPPDATA%\hermes` for the source installer but only "platform default" for the Store/MSIX bundle, so the script now takes the first of `HERMES_HOME`, `%LOCALAPPDATA%\hermes`, `%APPDATA%\hermes` that already exists, prints which folder it chose, and refuses to invent one — writing a config into a folder the install never reads looks exactly like success. Both branches are executed under PowerShell on the Windows shard (LocalAppData wins when both exist; Roaming is used when LocalAppData has no Hermes folder).
- **Two test-only fixes the first Windows run of this release caught** (they land with the next tag; the 0.5.567 assets are unaffected). `test_windows_rewrite_stops_with_a_reason_when_there_is_no_hermes_folder` cleared `LOCALAPPDATA` and `HERMES_HOME` to mean "no candidate", which holds on Linux but not on a Windows runner, where `APPDATA` is always set — the probe legitimately answered "install Hermes" instead of the expected "I cannot tell where", so the test now clears `APPDATA` too. And `test_media_status_installed` faked container state while the route still shelled out to `docker inspect`; on a runner with no docker the generic error handler returned `{'success': False, 'message': ...}` and the test died on `KeyError: 'radiance'` — a runner-image problem dressed up as a product bug, which is why the same test had been going red and green across runs. Reproduced here (HTTP 500, keys `['message','success']`) before faking the docker call.

# [0.5.566] - 2026-12-17

- **The Windows friend script stopped corrupting `config.yaml` the second time it was run** (supersedes the script published in 0.5.565 — the release assets there are otherwise fine; only the Model access → Setup script output changed). Stripping the old `model:`/`memory:` blocks relies on how a trailing newline survives a split: PowerShell's `-split` **keeps** the empty element after a final newline and Python's `splitlines()` **drops** it, so when the last block sat at the end of the file the surviving text ended mid-line and the appended block glued onto it — `delegation:` / `enabled: truemodel:` — YAML Hermes cannot read, and a third run added a second `model:` block on top. The bash script's Python prepends `\n` when it appends, which is why the Linux friend never hit it; the PowerShell version had that newline tidied away. Now: `TrimEnd` then exactly one leading `\n`, which also makes the Windows friend's `config.yaml` **byte-identical** to the Linux friend's, down to the blank line Python leaves at EOF. Found by accident, and worth being honest about: the corruption was present in the very first local run, my substring assertions (`'default: qwen-max' in cfg`, block counts) passed right over it, and only an unrelated over-specific `base_url: https://` assertion firing on CI — where there is no `tailscale serve`, so the URL is the `CHOOSE-LAN-IP` placeholder — printed the file and gave it away.
- **Whole-file comparison replaced those substring checks.** `tests/test_friend_scripts.py` now builds the expected `config.yaml` from the same fixture with the bash script's own algorithm and compares bytes, runs the config step **three** times, and asserts the file is identical after run 2 and run 3 (that is what "re-running is safe" means, and counts alone missed it). Generated values are read back out of the script with `_var()` rather than assumed by the test.
- **A redaction pass was rewriting `KEY=' + var` into `KEY=***` on the way into the repo, and the tests asserted the same `***`** — so the defect and its check agreed, which is the worst way to be wrong. The shipped PowerShell `.env` line would have written the literal `*** key` into a friend's `.env`, i.e. a memory key that fails auth with no obvious cause. Fixed by using double-quoted PowerShell literals there, building test expectations from the fixture values instead of secret-shaped literals, and asserting that no `***` appears in anything the script writes. When a tool shows you a redacted form of your own text, treat it as a rendering, not as the file: re-read the line by structure (`grep` for the shape, count the stars) before patching against it.

# [0.5.565] - 2026-12-17

- **A Windows friend can now run the setup script.** The Model access → Setup script dialog handed out bash only: a friend on a stock Windows box hit a wall at line one with nothing readable to show for it, and the hint text apologized that the PowerShell version was "still on the parity plan". There is now a PowerShell sibling (`FRIEND_SCRIPT_PS`), selected with `?platform=windows` and a **Friend runs: Linux / macOS | Windows** switch in the dialog — the friend's OS, not the one you are browsing from, which is the part people get wrong. It uses what the platform actually has: `winget install --id Tailscale.Tailscale -e` (then stop, because PATH only refreshes for new processes), `%LOCALAPPDATA%\hermes` as the Hermes data folder — a WSL2 install keeps `~/.hermes` and wants the bash script, and the script says so — and no `python3` heredoc, because the friend's Python may not be on PATH at all, so the `config.yaml` / `.env` rewrite is pure PowerShell. Values are escaped the PowerShell way (`''` doubling, newlines refused) and the generated text is kept ASCII because it is pasted through a console code page.
- **The two scripts are pinned against drifting.** `tests/test_friend_scripts.py` runs the generated code under a real PowerShell instead of reading it: parse via `Parser::ParseFile`, then the script's own `Remove-TopYamlBlock` compared line-for-line against the `strip_block` the bash script's Python runs on the same fixture, then the whole config step against a throwaway Hermes folder that already has settings in it (`appearance:`/`delegation:` plus a stale `OPENVIKING_USER`) — **run twice**, to hold the script's own "re-running is safe" promise with exactly one `provider: custom` and one `OPENVIKING_API_KEY=*** and asserting no UTF-8 BOM (`Set-Content -Encoding utf8` on Windows PowerShell 5.1 emits one, and a BOM on line one breaks YAML and `.env` alike; the script uses `[IO.File]::WriteAllText`).
- **The script stopped claiming success with no Hermes folder.** With `LOCALAPPDATA` unset the old shape resolved an empty path, threw non-terminating errors under `ErrorActionPreference = 'Continue'`, and still printed `config written:` while writing nothing. It now separates "no data folder is knowable" (set `HERMES_HOME`) from "folder not there yet" (install Hermes, run it once, quit), and both writes share one `try` so an unwritable folder exits 1 with the reason.
- **Test-harness trap, worth remembering:** `pwsh -Command '<script>' <path>` does **not** bind `<path>` to `$args` — PowerShell ran the `.ps1` instead. A harness meant to parse an installer-shaped script therefore *executed* it. Fixed by embedding the path in the command (the pattern `tests/test_windows_script_hygiene.py` already uses), and the executable tests now extract the script's `[config-step]` block rather than running the whole file, which would try to install Tailscale on a CI runner.

# [0.5.564] - 2026-12-17

- **The Windows package workflow broke its own first release run.** `v0.5.563`'s package job died on the step meant to protect the download: it grepped `unzip -l` output for `^(app|installer|platform_compat)\.py` and `^scripts/windows/`, but those listing lines are padded with size/date/time, so the anchors matched nothing (the three space-prefixed greps passed, which is why it looked half-right rather than wrong). The shape check now greps `unzip -Z1` — one name per line, which is what a name anchor needs — and the identical command sequence runs green against the real archive here (5,946,119 bytes; 19 `scripts/windows/` files). `test_windows_package_contract.py` pins `-Z1` so the trap cannot come back, and the tag was left at its original commit instead of being force-moved: the code payload was byte-identical, only CI changed, and force-moving would have rebuilt a 132 MB AppImage for nothing. The published `v0.5.563` assets were verified by downloading them: `install-manager.ps1` byte-identical to the repo copy, and the zip serving `app.py` + `windows/setup.ps1` + `windows/install-manager.ps1` at its root.
- **A Windows dry run no longer mistakes GitHub's API quota for a broken installer.** The KoboldCpp `-DryRun` test failed on the `v0.5.563` shard with `WebCmdletWebResponseException` — `api.github.com` serves 60 unauthenticated requests per hour per **IP**, and runners share IPs, so whichever test asks first eats the failure. The existing skip only matched the literal `api.github.com` in stderr, which that PowerShell error does not contain. Now: the five installer scripts that resolve releases honour a caller-supplied `GITHUB_TOKEN` (tests.yml supplies the workflow-scoped read-only token; it also helps users behind shared NATs), and one shared `_github_refused()` helper decides when the *network* failed rather than the installer. This also closes the loose end left in 0.5.563 ("the `.ps1` `-DryRun` was never executed in CI"): LocalAI and llamafile now have live dry-run tests on the Windows shard, which is the only way to prove their tag-derived asset names (`local-ai-<tag>-windows-amd64.exe`, `llamafile-<tag>`) still match upstream, and all 17 shipped install/uninstall scripts are parse-asserted there too.

# [0.5.563] - 2026-12-17

- **LocalAI installs on Windows** — the second media backend ported (parity plan `docs/windows-parity-plan.md`, section 5b-i). Upstream is **`mudler/LocalAI`**, not `LocalAI/LocalAI` (that repo 404s); its Windows asset name is built from the tag, so `scripts/windows/install_localai.ps1` resolves the live release and asks for `local-ai-<tag>-windows-amd64.exe` — pinning a version would install a stale build while reporting the newest one. Because the binary is ~214 MB, two things the POSIX script skips are now mandatory: the download is checked against the release's `LocalAI-<tag>-checksums.txt` and **fails closed** (no checksum line for the asset means no install), and the version is stamped into `local-ai.version` by the installer instead of being read by running the binary — `detect_media_backend` reads the stamp on Windows, so no status poll ever spawns a 214 MB Go process. Tell / launch / chat-harness names were made agree per platform (`local-ai` vs `local-ai.exe`) and `tests/test_localai_parity.py` pins that on **both** shards, plus that the `.ps1` derives the asset name and never pins a version. Verified here: the live release resolution (`v5.2.0`, asset URL 200, `content-length: 224007680`) and the checksum line the script parses. Not verified: the `-DryRun` execution of the script under `pwsh`, which was blocked in an unattended turn.
- **Every shipped `.ps1` is now AST-parsed in CI when PowerShell is available.** `test_windows_script_hygiene.py` gained `test_ps1_parses` (pwsh on PATH, or `LLM_MANAGER_PWSH` pointing at a binary), which catches grammar traps the ASCII rule cannot: `throw "checksum mismatch for $asset: expected ..."` parses `$asset:` as a scope-variable reference, so `install_localai.ps1` did not parse at all and would have installed nothing on the user's box. Found by running `pwsh 7.5.2` here before committing; all 21 scripts now parse.
- **llamafile installs on Windows too** — same release, same file. llamafile is a Cosmopolitan/APE polyglot, so `scripts/windows/install_llamafile.ps1` downloads the identical asset the POSIX script uses (`llamafile-<tag>`; verified live at `0.10.7`, `content-length: 367091253`) and names it `llamafile.exe`, which is exactly what upstream tells Windows users to do. No vendor branch is needed because the fat build bundles `ggml-cuda.dll` and `ggml-vulkan.dll` (driver-only; ROCm would be a separate `ggml-rocm.dll`, not wired). Upstream publishes **no checksums asset**, so this one is a size floor plus `.part`-then-move and the script header says so rather than implying a hash check. Worth noting the inversion: llamafile is marked *Experimental* in the Manager because of a **Linux** problem — no binfmt APE handler, so the kernel hands the MZ header to Wine — not a Windows one. `tests/test_llamafile_parity.py` pins tell/launch name agreement and the `--port` spelling on both shards.
- **KoboldCpp, LocalAI and llamafile now report a version on Windows.** All three write the release tag they downloaded into `<dir>\<slug>.version`, and detection reads it through `installer.WIN_VERSION_STAMPS` instead of running the binary (KoboldCpp's `--help` opens its GUI window; LocalAI and llamafile are 214 MB and 367 MB processes to spawn on every status poll). The KoboldCpp port already claimed its version "comes from the release tag" without ever writing it down, so the card showed *installed* with no version and nothing failed — `tests/test_windows_version_stamps.py` now pins the filename contract between each `.ps1` and the detector on both shards.
- **InvokeAI installs on Windows** — the last media backend with real work left, and the plan's premise about it was wrong: InvokeAI publishes **no GitHub release assets on any platform** (five newest releases checked), so there is nothing to download. The Windows job builds the same git checkout + venv the POSIX script does; what changed is layout (`Scripts\invokeai-web.exe` rather than `bin/invokeai-web`, tell and launch in the same edit) and the uninstall side, which removes the managed dir *and* `%USERPROFILE%\.invokeai`, the root InvokeAI falls back to when `--root` is missing. Two fixes came out of it for **both** platforms: `_torch_stack` globbed only `lib/python*/site-packages`, so a Windows venv (`Lib\site-packages`, no version dir) would have shown "installed, no stack" and understated the GPU vendor permanently, and Start/Stop turned out to be portable already (`psutil` + the port probe; SIGTERM maps to `TerminateProcess`) — which also means Stop on Windows is a hard kill, worth knowing before blaming a half-written file on the app. NVIDIA gets uv's automatic CUDA pick as on Linux; AMD and Intel get CPU torch with the reason logged, because POSIX wires AMD only through an index with no Windows build we have verified. `tests/test_invokeai_parity.py` pins the venv layout and the torch probe on both shards.
- **The Windows refusal message is now true.** `_windows_unsupported()` used to hand-list which backends had Windows installers — six names, written long before LocalAI, llamafile and InvokeAI landed, so a user asking for a ported thing was told it did not exist. It now derives that list from `WIN_INSTALLER_KINDS` and adds a reason for the kinds deliberately left out (OpenViking: systemd user services plus a `llama-cpp-python` build; Training Center: torch stacks from vendor indexes with no verified Windows build; sglang/TensorRT: no Windows wheels at all). `tests/test_windows_refusal.py` pins both directions on both shards: every portable kind must appear, and no reason entry may exist for a kind the gate accepts.
- **Decision, not drift: OpenViking and the Training Center stay off Windows for the first Windows release** (parity plan section 5c). OpenViking's blocker is supervision — two systemd *user* services with auto-restart, and no chosen Windows equivalent — plus a `llama-cpp-python` dependency that needs a compiler there; the Windows box reaches memory as a tailnet peer instead. Training's blocker is torch: both installers pre-seed a full torch trio from vendor indexes precisely so pip cannot mix stacks, and no Windows build of those index sets is verified. A training run that quietly falls back to CPU torch is worse than one that refuses.
- **Windows gets a release package and a one-line installer** (parity plan section 6). `powershell -ExecutionPolicy Bypass -Command "iwr https://github.com/SliverFold/LLM-Manager/releases/latest/download/install-manager.ps1 | iex"` downloads `LLM-Manager-windows.zip`, unpacks it under `%LOCALAPPDATA%\Programs\llm-manager`, and runs the repo's own `windows\setup.ps1` (venv, Next.js build, two logon scheduled tasks) — no administrator rights, and re-running the same command is the update path because files are copied over the tree while the existing `.venv` is kept. A `.exe` was considered and rejected: the app is a Flask backend *plus* a Next.js standalone frontend, which needs a real Node runtime and platform-specific build output, so a single-file artifact fights the app rather than simplifying it; the archive is therefore source-only (`git archive`, so `.venv`/`node_modules`/`.next` can never ship inside it) and the box builds what it will run. A sibling workflow (`.github/workflows/windows-package.yml`, deliberately separate from `appimage.yml` so a squashfs failure cannot take the Windows package down with it) publishes the archive **and** the bootstrap as release assets. Also recorded so they don't read as bugs: the in-app update button stays git-checkout-only for now (a zip install updates by re-running the bootstrap), the package is unsigned so SmartScreen warns once, and `-WithPrereqs` offers Python/Node through winget and then *stops* to ask for a new window rather than editing PATH under the current process. `tests/test_windows_package_contract.py` pins the asset name across the bootstrap, the workflow and the URL the docs promise.

# [0.5.562] - 2026-12-17

- **Correction: Hermes Desktop does exist on Windows, and the Manager can start it.** The 0.5.560 entry below (and the friend-script copy) said Hermes desktop has no Windows build. That is wrong — I asserted it instead of checking. Hermes Agent lists Windows 10/11 (x64 and ARM64) as a **Tier 1** platform: the Microsoft Store package or the signed `.appinstaller` MSIX on Windows 11 22H2+, or a source install via `iex (irm https://hermesagent.com/install.ps1)`, with CLI, gateway, TUI, browser tool, MCP and local-engine support all working natively. Consequences now fixed: `launch_hermes_desktop()` no longer refuses with "POSIX-only — use the Start menu entry"; the friend-script hint no longer tells a Windows user their platform has no Hermes (it points at `install.ps1`); and the parity plan's "blocked upstream" note for friend access became what it actually is — ordinary porting work for a PowerShell sibling of the bash script.
- **Starting Hermes Desktop on Windows takes two different mechanisms**, so both are implemented rather than guessed at: a registered Store/MSIX package has no source tree and no launcher file, so it starts by AUMID through `explorer.exe shell:AppsFolder\<PackageFamily>!App` (discovered with `Get-StartApps`, and the discriminator is the AUMID's `!` — the same cmdlet also returns plain shortcuts like `UserStartMenuShortcut\...\Hermes.lnk`, which AppsFolder cannot start), while an `install.ps1` source install starts with `hermes desktop`. Detection gains `msix` and `buildable`, and the dashboard hides the Build button on Windows instead of offering a build job that would fail there. `tests/test_hermes_desktop_windows.py` pins all of it on both shards, including that the old "POSIX-only" wording is gone. Whether `explorer.exe` actually raises the package in a real desktop session is the Windows-box check still owed.

# [0.5.561] - 2026-12-17

- **KoboldCpp installs on Windows** — the first media backend ported in the parity port (`docs/windows-parity-plan.md`, section 5a). It was the cheapest proof of the pattern because upstream ships one release binary per platform with an identical CLI: `scripts/windows/install_koboldcpp.ps1` picks `koboldcpp.exe` on NVIDIA boxes and `koboldcpp-nocuda.exe` (Vulkan, covers AMD/Intel) everywhere else — the same vendor rule `install_koboldcpp.sh` uses, keyed off `nvidia-smi` — and the Manager's detect, Start and Uninstall follow the same name. Two things that would have shipped broken were caught by checking upstream instead of assuming: the Windows CPU asset is spelled `koboldcpp-nocuda.exe` (**hyphen**, not the underscore you would guess), and its version comes from the release tag rather than by running the binary, because `koboldcpp.exe --help` opens a GUI window instead of printing the banner the POSIX installer greps for. The installer writes to `.part` and moves (so an interrupted download can't look installed), refuses to overwrite a running binary, and refuses a sub-10 MB "binary"; uninstall keeps `models\` unless `-RemoveModels`. `tests/test_koboldcpp_parity.py` runs on **both** shards and pins the three names agreeing (asset / tell / launch) on each platform — a typo there is the classic "Installed: no next to a binary that is sitting right there". The `.ps1` was also dry-run here under `pwsh`: it resolved the live release (v1.126.2), chose the Vulkan build on this non-NVIDIA box and wrote nothing. Not yet proven against a GPU on real Windows hardware.

# [0.5.560] - 2026-12-17

- **Peer discovery had no firewall rule, on any platform.** `_firewall_info()` — the copy-paste block the Network card shows when a LAN device is unreachable — listed TCP 3000/9000/9120 only. Manager-to-Manager discovery is mDNS, so on a host with default-deny inbound the services were reachable **and the peer list stayed empty**: the worst kind of failure, because it looks like the feature is broken rather than blocked. All three dialects now carry the link-local UDP rule: `netsh advfirewall firewall add rule name="LLM-Manager mDNS" dir=in action=allow protocol=UDP localport=5353 remoteip=LocalSubnet` on Windows, `sudo ufw allow proto udp from <subnet> to any port 5353 comment "LLM-Manager peers"` under ufw (subnet-scoped like the TCP rules), and the firewalld rich rule inserted *before* `--reload` so it actually lands. New both-shards test pins all four branches (windows / ufw / firewalld / none) in `tests/test_gate.py::test_firewall_commands_open_mdns_for_peer_discovery`.
- **Windows parity, sections 3 and 4 closed as *audited*, not built** (`docs/windows-parity-plan.md`). Two claims in the first draft of that plan were wrong and the audit is what caught them: `windows_kinds` is not ignored — `installer-section.tsx` prunes the Linux-only installer cards with it, caches it in `dashboard.windowsKinds` so the cards don't flash before the first status lands, swaps llama.cpp to Windows copy and drops the build card; and the media backends are not a hole either, because every consumer already gates on `installed` (media dropdown) or `installed && ui` (system sidebar). An `installable` flag on each media row was written and reverted — with no consumer it is dead weight, and the rule is now written down: derive it from `_build_install_cmd(slug, {}) is not None`, never a hand-maintained list.
- **Friend access on Windows: the setup script is bash, and now says so.** *(Corrected in 0.5.562 — this entry originally claimed Hermes desktop had no Windows build. It does; Windows 10/11 is a Tier 1 Hermes platform. What is actually true is the following.)* `FRIEND_SCRIPT` is bash, so a friend on Windows cannot paste it into PowerShell and expect it to work; the dialog now names the platform it is written for and points a Windows friend at `install.ps1`. Writing the PowerShell sibling is normal porting work (parity plan Section 3), not a blocked upstream gap.
- `peers.py` needed no porting: zeroconf plus `gethostname()`, no `/proc`, no `getuid`, no raw socket options. What it needs is a Windows box to prove announce-and-discover on.

# [0.5.559] - 2026-12-17

- **The Tailscale rail stopped lying on Windows** — section 2 of the parity port (`docs/windows-parity-plan.md`). `_ts_state()` decided the daemon was up by asking `_ts_service_active('tailscaled')`, and that helper returns False on every non-POSIX box by design. So a Windows machine with Tailscale connected showed **daemon inactive**, and because the serve probe is gated on the backend being Running, `tailscale serve status` was never even run — remote access looked unavailable on a box where it was working. Windows now reads the signal that exists there: `tailscale status --json` coming back rc 0 means the CLI reached its service, which is what "unit active" was standing in for. `logged_in` stays a separate field, so a running-but-logged-out client reads `daemon: active, logged_in: false` exactly as on Linux, and the panel's own sign-in prompt still fires. Two more gaps in the same rail: `shutil.which('tailscale')` found nothing when the installer — or the Microsoft Store build — left `%PROGRAMFILES%\Tailscale` off PATH, so `_ts_exe()` now resolves PATH first and then that documented location, with the `serve` route's 409 gate using it too; and `_ts_setup_commands()` parsed `/etc/os-release`, a file Windows does not have, and handed out `curl -fsSL https://tailscale.com/install.sh | sh`, which is now `winget install --id Tailscale.Tailscale -e` + `tailscale up`. Seven both-shards tests in `tests/test_tailscale.py` flip `pc.IS_WINDOWS` to pin the Windows behaviour **and** the POSIX branch, so neither side can drift under the other. The LAN firewall commands needed nothing — `/api/network-info` already had a `netsh advfirewall` branch.
- **Why the rail is the right door for a Windows gaming box:** `tailscale serve` opens no inbound port — the tunnel is outbound from the client — so no router port-forward, no NAT hole, and the Windows firewall stays out of the picture for tailnet traffic. That is the whole reason the gateway + serve path is the recommended remote route on Windows.

# [0.5.558] - 2026-12-17

- **The LiteLLM gateway became installable on Windows** — the first section of the Windows parity port (`docs/windows-parity-plan.md`). Three POSIX assumptions kept a Windows box from ever running the one thing every remote and phone path goes through: the install dispatch had no `litellm` branch, so the card answered *not available on Windows yet*; detection looked for `venv/bin/litellm`, a directory Windows venvs do not have, so even a hand-installed gateway read as **not installed** with no Start button; and the `[proxy]` probe read the launcher's shebang, which on Windows is a PE stub with none to read. Now there is `scripts/windows/install_litellm.ps1` (uv fast path or `python -m venv`, `litellm[proxy]` + `litellm[extra_proxy]`, verified by importing `litellm.proxy` **and** asserting `venv\Scripts\litellm.exe`), `scripts/windows/uninstall_litellm.ps1` (path-anchored process stop, then delete the managed dir — same policy as `uninstall_media.sh`; the key-store container is left to the Model access panel), `litellm` joins `WIN_INSTALLER_KINDS`, `litellm_binary()` knows the `Scripts` layout and the `%LOCALAPPDATA%` user-install globs, and `_litellm_has_proxy()` asks the Scripts-dir sibling `python.exe`. Downstream work was already platform-neutral — router config generation, the master key, `/api/model-access/*`, and the key store container (`-p 127.0.0.1:PORT:5432` plus a bind mount of the Windows path) — so a Windows Manager can now install the gateway, start it, and mint Model access keys like any other machine. Covered by Windows-only tests on the `windows-latest` CI shard and one both-shards test that pins the tell per platform.
- **The rest of the Windows port is now written down.** `docs/windows-parity-plan.md` lists what Windows already has (engine, ops via Scheduled Tasks, llama.cpp/Ollama/LM Studio/ComfyUI/Basalt installers, `nvidia-smi` field fallbacks), what each remaining section needs (Tailscale rail, LAN peers, honest card pruning, Hermes/OpenViking/Training Center decisions, packaging), and the rule a section follows before it is called done — green on the `windows-latest` shard, a both-shards invariant test, and a checklist run on real hardware, because CI proves command construction and not a live gateway.

# [0.5.557] - 2026-12-17

- **The gateway installer left the dropdown and became the first section of the Network card.** Since 0.5.535 the LiteLLM gateway's install/start/stop card was reachable only through a picker in that card's header — one option in a search dropdown, sitting above a body that started with Serve and key rows. It is now a named, collapsible section at the **top** of the body (**LiteLLM Gateway**, wearing the *Installed …* and *Running :4000* chips in its header even while collapsed), because the gateway is what both LAN peers and tailnet Model access actually run through: install it, start it, publish it, and only then do the sections below it mean anything. Its open/closed state is now the section's own persisted one (`dashboard.section.netGateway`) instead of the installer group's `openCards` set; the header dropdown is gone and `litellm` is no longer offered by any picker group. Promoting the label to a section header also exposed a duplication the dropdown had been hiding — the backend row is already named **LiteLLM Gateway**, so the old `(gateway)` suffix read as "LiteLLM Gateway (gateway)".

# [0.5.556] - 2026-12-17

- **The Network card is sectioned, and peer discovery stopped hiding at the bottom.** That card has absorbed the gateway installer, Tailscale Serve, Model access keys and the network password, and the thing it was originally built for — finding other Managers on the LAN — ended up as unlabelled rows plus a pairing input sitting under ~150 lines of serve and key rows, with no header to grab. Every part now sits behind a **named header you can collapse on its own**: **Other Managers on this LAN**, **Remote access (Tailscale)**, **Model access**. Each section remembers its own open/closed state (`dashboard.section.*` in localStorage), and the chips that matter — tailnet host, gateway running — stay in the header when the body is collapsed. The peer block moved to the **top** of the body: the card's own badge already reports the paired count, so the section that owns that count belongs next to the header, not after everything else. The Tailscale rail's old outline toggle button became the same header grammar as the other two (chevron, click or Enter/Space, `aria-expanded`). New shared component `frontend/components/dashboard/card-section.tsx` (`CardSection` + `useSectionOpen`); the new section title ships in all 10 locales — the card's older remote-access strings are still English-only, which is now visible as such rather than hidden behind a wall of prose.

# [0.5.555] - 2026-12-17

- **Your Settings account now says out loud that it is also the Manager login.** The one-password behaviour (0.5.548) was real but invisible: **Settings → Phone sign-in** read like it only wired up your phone's chat, and the Network card's **Network password** row still cheerfully said **Not set** next to an account that already opened everything. Now the account panel carries the fact up top — one account, two doors — the account row badges your username **also the Manager login**, and the Network card's password row reports **Set by your chat sign-in** (and, when a separate Manager password also exists, "your chat sign-in password works here too — change it in Settings and it follows"). `/api/auth/status` gained a `chat_pw_set` boolean to drive that — a boolean only, no hash ever crosses the route. The sign-in card an unpaired device meets now names both accepted credentials ("its network password, or the Hermes chat sign-in password you created in Settings") instead of implying they are always one and the same, and the README's **Security** and **Share your models with other devices** sections say the same thing in prose. New strings ship translated in all 10 locales with the rest of that panel. Tests: one more in tests/test_manager_auth.py.

# [0.5.554] - 2026-12-17

- **The sharing story is now written down.** The gateway, Model access keys, QR pairing, tailnet serving and friend accounts had grown into a whole capability that lived only in code and changelog bullets. The README gained a user-facing section — **Share your models with other devices** — that walks it end to end: what the one OpenAI-compatible URL fronts, where the gateway's Start/Stop/Open UI live now, how minting a scoped key works (shown once, never auto-expiring, durable key database), what the QR popup gives a phone, how friend accounts come and go, and why the tailnet + network password are the gate.

# [0.5.553] - 2026-12-17

- **The LiteLLM gateway fully moved onto the Network card — installer and runtime together.** The gateway had outgrown its slot in the Media Generation card's engine dropdown: it generates no media, it fronts everything. Its **Start/Stop** buttons (plus **Open UI** while running) now live on the gateway's installer card on the Network card, next to Install/Update/Uninstall, Serve and Model access; a **Running :4000** chip shows while the proxy holds the port. Start still regenerates the router table from live Manager state before launching, and the button flips itself as the port comes up. The Media Generation card no longer lists the gateway at all — and an old saved pick falls back to ComfyUI instead of resurrecting it there.

# [0.5.552] - 2026-12-17

- **The model search boxes never come up empty.** Every backend installer's model catalog used to be fetched exactly once when the page loaded — if the backend happened to be mid-restart at that moment (deploys restart it), every "Search models…" dropdown stayed blank for the rest of the window's life with no way back short of a reload. Now: the catalog loads retry themselves at +4 s and +9 s (and never stomp a model you picked in between), and **opening a picker that's empty re-hits the endpoint**, so the list fills in under your cursor. Verified with a sabotaged first load: the blocked catalogs healed themselves within 10 s, and a sabotaged-forever picker refills the moment you click it.

# [0.5.551] - 2026-12-16

- **The pairing QR now opens the chat.** Point your phone camera at the QR in the Model access popup and tap the link — it lands straight on the Hermes chat sign-in page over your tailnet (the webapp's Serve route, auto-detected), so getting someone's phone going is snap → tap → password. Everything else in the popup stays: Base URL / API key / Model rows each still copy, and the `hermes://` pairing link for Hermes-app pairing keeps its own copy row underneath (it's just no longer what the QR encodes). If chat isn't served on the tailnet the QR falls back to the pairing payload, and the popup labels which one it is.

# [0.5.550] - 2026-12-16

- **Phones get the whole screen: the sidebar is now an off-canvas drawer.** On narrow viewports (<1024px) the dashboard content takes the full width — no more rotating the phone just to see the right-hand cards past the fixed 288px sidebar. The sidebar rides off-canvas with a small **grab-tab** on the left edge: tap it, or **press-and-hold and drag** and the drawer follows your finger (pointer events, so mouse-drag on a narrow desktop window behaves identically); it snaps open past half or on a flick. Tap the dimmed area beside it (or Escape) to stash it away; open/closed state is remembered. Desktop layout is completely unchanged — no tab, no transform, sidebar static. Verified in a 390×844 emulation: tab visible at the edge, drag opens, scrim tap closes, state persists, and at 1440px the shell is byte-identical to before.

# [0.5.549] - 2026-12-16

- **An unpaired Manager now asks for its password instead of dying.** A dashboard opened from LAN/tailnet without a stored token used to storm the gate with 403s, crash the React tree, and leave the browser on Next's generic "This page couldn't load" wall with no login path (the phone bug). Now the fetch layer notices the 403 and raises an in-page sign-in card: the password field takes any accepted credential (MANAGER_TOKEN, the UI-set network password, or the Hermes chat sign-in password), probes it against a gated endpoint, stores it and reloads on success, and explains wrong/429 answers inline. A custom `global-error.tsx` boundary replaces the built-in crash wall and re-raises the card if the error boundary rebuilds the document.
- **The Hermes chat sign-in password is now also the Manager network password** (0.5.548 — folded into this release's rollout notes): the gate scrypt-verifies it in place, nothing is copied, and changing it via `hermes webapp password` flows to the Manager automatically.

# [0.5.548] - 2026-12-16

- **One password: the Hermes chat sign-in also unlocks the network Manager.** When the gate demands a password (LAN/tailnet callers), it now accepts, in addition to `MANAGER_TOKEN` and the UI-set password, the machine's Hermes chat sign-in password — verified on the spot against the `scrypt$…` hash stored in `~/.hermes/config.yaml` / every profile's, so the chat password is never copied anywhere and changing it in Settings (`hermes webapp password`) flows to the Manager automatically. Hash lists are cached by file signature and re-read on change. Tests: two more in tests/test_manager_auth.py. Also `scripts/make_pairing_link.py`: writes the `:9443` tailnet pairing link (live key) to `~/Desktop/manager-pairing-link.txt` (0600) — keep secrets file-to-file; they never travel through agent tool text.

# [0.5.547] - 2026-12-16

- **Route removal finally works on the bare route, and the dashboard yields 443.** Deleting a tailnet Serve route resolves its HTTPS front and runs `tailscale serve --https=<front> off` — the previous `serve remove <port>` argument dies with 'invalid argument format' on current tailscale, and bare `https://host` routes (parsed front port empty) were undeletable from the panel. Serving the dashboard while bare 443 is taken (the phone-chat webui usually owns it) now lands on `:9443` automatically instead of colliding. Tests: two more in tests/test_manager_auth.py.

# [0.5.546] - 2026-12-16
- Network password on the Network card (Tailscale section): set/change/remove
  a Manager password from the UI (stored SHA-256-hashed in the state dir;
  `MANAGER_TOKEN` env still wins). The gate now treats Tailscale Serve hops
  as remote — a loopback socket with a foreign `X-Forwarded-For` no longer
  counts as local — and requires the password from every LAN/tailnet caller;
  the own-dashboard exemption stays loopback-only.
- Serving the dashboard or backend port via Tailscale is refused (409
  `password_required`) until a password exists; the UI collects one and
  retries automatically. Dashboard routes auto-switch to `--https=9443` when
  443 is taken, and the origin wall accepts the tailnet FQDN.
- New `Serve dashboard` button (port pre-filled from the running instance);
  pairing hint (URL + token) shown once after save. Tests: tests/test_manager_auth.py.

# [0.5.545] - 2026-12-16

- **Friend accounts (Model access panel).** One click mints a friend a complete account for running Hermes on THEIR machine: a scoped LiteLLM key (model picker + RPM cap), a long-term-memory account on a friends-only OpenViking instance reached through a new authenticated proxy (it pins the memory namespace per friend; the personal Viking server and its root key are structurally unreachable from there), and a one-shot setup script they run on their box (Tailscale + provider + memory config baked in). Revoke kills key + memory access together. Ships with `scripts/viking_proxy.py`, `openviking-friends.service` + `viking-proxy.service` units, and Tailscale Serve route :19443.

# [0.5.544] - 2026-12-16

- **Chat opens inside the Manager window again.** Registering a public webapp URL (Tailscale) made `hermes webapp` hand out the tailnet hostname, and the window's tab renderer is loopback-only by design — so local Chat clicks went to the system browser. Loopback callers now get the link aimed back at the live loopback webapp (LAN callers keep their existing behaviour).

# [0.5.543] - 2026-12-16

- **The Model row copies a model that actually answers.** It used to fall back to the first service in the registry (alphabetical), which was often a stopped model. Now running/loaded services sort first: the popup default and the dropdown lead with the live model, and running entries are marked "· running".

# [0.5.542] - 2026-12-16

- **The QR popup now unpacks the connection.** Below the code: **Base URL**, **API key** and **Model** as separate rows, each with its own copy button — the exact three fields any "custom provider" screen asks for. No more digging values out of one long link.
- **Model dropdown fixed under the desktop app.** The Model access picker was a native `<select>`, which QtWebEngine renders as a white popup with black controls (illegible). It's now a themed custom listbox, like the other pickers in the app.

# [0.5.541] - 2026-12-16

- **Pairing links now live in the Manager, not the browser.** At mint the Manager writes a private pairing record (name, key, models) into its own data dir — mode `0600`, never auto-deleted, even by a revoke. Each key row in the Network card's Model access section grows a small **QR** button: click it and a popup shows the scannable code, the full `hermes://connect` link and a copy button — the card itself stays compact. Clear browser data, switch machines, restart everything: the links are still there, still copy/paste-ready. (The gateway still only stores hashes; this copy is the Manager's own, and it is what makes the QR re-showable forever. A friend's device still has to be on the tailnet — logged into Tailscale and accepted.)

# [0.5.540] - 2026-12-16

- **Freshly minted keys keep their pairing link.** The mint API was returning an empty token hash (this LiteLLM build omits it in the generate response), so the just-minted key couldn't be addressed afterwards and its pairing block read "no link kept". The backend now derives the listed hash — `sha256(plaintext)` — and returns it, so every new key gets its QR + copyable link underneath it immediately. (Verified live: derived hash equals the gateway's listed hash.)

# [0.5.539] - 2026-12-16

- **Pairing links now live under their keys.** Every minted key keeps its `hermes://connect` pairing link (saved in the dashboard's local browser storage, cleared when the key is revoked), and the Model access card renders it *underneath the key row* — QR, full link, and a copy button — so handing one to a friend is a copy/paste, any time, not a one-shot scramble at mint. The key list is its own scrollable area, so five friends' keys never stretch the card. Keys minted before this update show a one-line note (their plaintext is unrecoverable by design — mint fresh to pair).

# [0.5.538] - 2026-12-16

- **The key list stopped hiding keys.** Newer LiteLLM answers `/key/list` with bare token *hashes* instead of key objects; the status endpoint took them as junk and reported zero keys — mints vanished from the card the moment they were created, and with nothing listed, revoke had nothing to target. Each hash is now hydrated through `/key/info` (bounded to 50 per poll), so aliases, model scopes and rate limits show again and *Revoke* works by the listed hash (verified live against the gateway). Anyone whose minted key "disappeared" — it's still there, listed properly now.

# [0.5.537] - 2026-12-16

- **Minting a key now ends in a QR you can snap.** The fresh key in Model access is followed by a pairing QR encoding `hermes://connect?url=…&token=…&label=…` — the query convention Hermes mobile clients already parse for one-tap pairing — plus a `json=` payload carrying the default model for clients that grow to read it. It appears only when Serve publishes the gateway, so the code always contains a real tailnet HTTPS address; the link is shown as copyable text next to it for manual pasting. The model field beside *Mint key* became a **Model picker** (any served model, or one named by its human service name — nobody types `svc-…` ids by hand); the pick scopes the key to that model and names it in the pairing payload. Two Tailscale 1.9x regressions surfaced and died on the way: `serve status` now prints `https://host (tailnet only)` with `|-- proxy …` tree branches, which had silently blanked the card's serve URL — the parser and the port matching follow the new shape.

# [0.5.536] - 2026-12-16

- **The Network rail is one card again.** The gateway picker added an hour ago floated as its own short strip above the tall Network card — two frames, mismatched heights, visibly off next to the other rails. The LiteLLM picker now lives *inside* the Network card's header row (same slot the Model Map uses for its search field), and the open gateway installer card renders at the top of the Network body: pick Gateway in the header, the installer card unfolds above Serve, keys and peers. Picking the gateway while the card is collapsed opens it; collapsing afterwards stays collapsed.

# [0.5.535] - 2026-12-16

- **LiteLLM moved off the installer rails and onto the Network card, where the gateway belongs.** LiteLLM rides the same generic backend plumbing as InvokeAI and ACE-Step, so historically it rendered as just another installer card — but it is not a generator: it is the door the whole tailnet rail opens (serve route, personal keys, friend devices). The Network card now leads with a **Gateway** picker row (install / update / uninstall / start / stop / logs for LiteLLM, same card body as always) and keeps Model access and Tailscale Serve beneath it — one rail answers 'is the gateway up, is it published, and who holds a key'. It no longer appears in the Backend picker's LLM list or anywhere on the media side.

# [0.5.534] - 2026-12-16

- **Model access got its key store — minting keys now actually works.** The 0.5.533 panel could talk to the gateway's key API, but LiteLLM refuses virtual keys without a real database ('Database not connected' was the honest status it showed). The Model access section now provisions one on demand: **Set up key store** runs a single `postgres:16-alpine` container — loopback-only (127.0.0.1:5434), its own named volume, a random password generated once into a 0600 file and handed over as a **mounted file**, never in argv — and the gateway bounces onto it by itself; **Start/Stop** ride the same rail, and **Remove key store** (two-click) uninstalls container, volume and password together. Nothing on the box changes until that button is clicked: without it the gateway runs keyless exactly as before. Verified end-to-end on the live box: container up → gateway migrates (269 tables) → mint → the key calls `/v1/models` and sees only its allowed models → revoke → 401. Two real install-side bugs found along the way: the vendored LiteLLM needs `litellm[extra_proxy]` (the Prisma engine the DB features run on — the installer card now installs both extras), and Prisma's generate step needs the venv's `bin` on PATH — the gateway launch sets it. +6 tests.

# [0.5.533] - 2026-12-16

- **The Network card is now the remote-access hub — Tailscale moved in, and Model access was built next to it.** 'How does someone else reach this rig' used to answer itself across two places: the Tailscale rail buried in Settings, and hand-editing LiteLLM config for every friend. The dashboard Network card now carries both: the Tailscale Serve section (same rail, better home), and a new **Model access** section — one-click publish the LiteLLM gateway (:4000) as a tailnet-only `https://<box>.<tailnet>.ts.net:4000` route, then **mint a personal key per friend or device** (optional models, optional requests/min) straight through the gateway's own admin API. The plaintext key is shown exactly once — LiteLLM stores hashes, so there is nothing to leak later, and **revoke** (two-click) cuts access instantly. A friend's Hermes Desktop or Mobile app now needs just that URL + key: their own agent runs on *their* machine, and yours only serves models.

# [0.5.532] - 2026-12-16

- **Hermes Desktop: the Manager detects it, builds it, and launches it.** Unlike the system daemons (Tailscale, 0.5.531), everything about Hermes Desktop is per-user — no root anywhere — so the installer does the work itself instead of only handing out commands. The Hermes card grows a **Hermes Desktop** sub-row: state badges (built / menu entry / running), **Build** (`hermes desktop --build-only` as a normal installer job with the familiar log viewer), and **Launch**, which opens the app straight from your own desktop-entry command line, detached — closing the Manager never closes the window. Detection covers both install shapes: a build in the Hermes tree (`hermes desktop`) or an official AppImage bundle under `~/.local/share/hermes/bundles`. This is the launch half of the friend-onboarding rail: with per-user gateways plus tailnet Serve routes, "connect" becomes one click instead of a terminal tour. +6 tests.

# [0.5.531] - 2026-12-16

- **Remote access without opening the router: the Tailscale section.** Settings → Networking now knows Tailscale: whether it is installed (with the right install command for THIS distro — Arch/CachyOS gets `pacman`), whether the daemon runs, whether this machine has joined a tailnet (tailnet host shown), and it drives `tailscale serve` to publish **any local port as a tailnet-only HTTPS URL** (`https://<machine>.<tailnet>.ts.net:<port>`) — exactly the connection shape the official Hermes Mobile app (iOS/Android) and Hermes Desktop use for self-hosted servers. Serve is unprivileged (daemon socket), so it's a button; install and tailnet login stay copy-paste commands, because the user-unit backend must never pretend to sudo. When UFW would drop Tailscale's WireGuard path (the default-deny trap that ate phone access on hosts like this one) the panel shows the two rules it needs, and when the tailnet hasn't enabled HTTPS certificates the CLI's one-click approval link is surfaced instead of swallowed. This is the rail the upcoming Users panel and friend access ride on: per-user gateways and model access get published as Serve routes, never as open router ports. +7 tests.

# [0.5.530] - 2026-12-16

- **Performance: the installer cards' installed-icons no longer wait seconds on every launch.** Determining what is installed used to be a serial sweep of ~30 subprocess probes (~2.7 s; `litellm --version` alone is ~5-6 s of Python cold start), and because the AppImage restarts the backend on every desktop launch, every launch paid it again — the dashboard sat blank where the icons should be. Now: the probes run **concurrently** (wall time = slowest probe), the expensive CLI version/proxy checks are **memoized to disk** so they're paid once per machine, and the last snapshot is **persisted and served instantly** at boot (stale-while-revalidate: the cards render from the saved state and swap in the fresh sweep when it lands, seconds later, via the section's own polling). Measured cold-start: 2.7 s → **0.7 ms** for the first status call after the first launch.

# [0.5.529] - 2026-12-16

- **Security: closed a profile-path traversal and stopped leaking exception text.** The sign-in endpoints accepted a free-form `profile` argument validated only by character class — which let a bare `..` escape the profiles directory and treat the *default* Hermes home as the target profile (read state, and write a gate, there). Profile names are now allow-listed against the real on-disk profiles: the name must be a directory directly under `~/.hermes/profiles`. Separately, the sign-in / webapp-link / restart endpoints used to return raw `str(exception)` in their 500 responses — fine on localhost, but these endpoints are reachable by any paired LAN device, and exception text can embed paths, URLs and library internals. Those now log the full traceback server-side and answer the wire with just the exception class. (CodeQL: 1 high path-injection + 11 stack-trace exposures triaged; the remaining curated `ValueError` messages — which are API contract text, not leaks — dismissed with justification.)

# [0.5.528] - 2026-12-16

- **The chat sign-in password is now seeable, copyable, and changeable.** The account panel's Generate button now **reveals** the password it just made (a generated password you can't see is a password you can't use) and a copy button sits right beside the eye toggle so a revealed value can go straight into a password manager. With an account already in place the Apply button reads **change password**, and the field placeholder says *new password* in every language, so the change flow is obvious instead of implicit. One honest limit stated in the UI rather than worked around: a **stored** password can never be displayed — Hermes keeps only a one-way scrypt hash — so "see the password" means the one you're typing or generating now; an existing one can only be replaced.

# [0.5.527] - 2026-12-16

- **The sign-in gate now goes where the serving gateway actually looks — this is the fix for 'the Hermes chat stopped loading'.** 0.5.524 assumed the webapp bind lives in the default root's config *while the gate lives in the profile's*. That is not how Hermes works: dashboard auth belongs to the home the gateway was **launched** from, and a named profile runs its own gateway (and therefore its own gate) only after it authored `gateway.standalone: true`. So saving a phone account for a host-gateway-served profile wrote the credentials into the profile's config — which the running gateway ignores outright (`Plugin 'basic' … ignoring it because dashboard auth is owned by launch scope`) — while `webapp --host 0.0.0.0` wrote the bind into the **root** config. Result: a non-loopback bind with **no auth provider registered**, and Hermes then refuses to serve the Webapp *at all* — the phone could not connect and neither could the local chat tab, even though `webapp-access` cheerfully reported `password_set: true` because it accepted a credential from *either* home. Credentials, the account row, and **Delete account** now target `_webapp_auth_profile` (the profile's own home only when it is genuinely standalone, otherwise the default root); the LAN tick demands a credential **in that same home**; and an account parked in a home the serving gateway ignores is surfaced as `dead_gate_home` with an explicit warning instead of quietly unlocking the LAN. If the CLI ever reports that the running gateway signs in from a different home, the account is written there too. +7 tests pin the write target, the standalone exception, the dead-gate refusal and the CLI-verdict backstop.
- **The 'gateway must restart to apply' banner can no longer get stuck on forever** — a `0.0.0.0` bind makes `hermes webapp --status` print the **loopback** URL with no address marker, so comparing that URL with `webapp.host` claimed a working LAN serve was still pending, on a machine already serving it. LAN serving is now answered with a real socket connect to this machine's LAN address on the serving port, and `lan_serving` reports what a phone could actually dial rather than what the config intends.

# [0.5.526] - 2026-12-16

- **Phone sign-in area is now account management** — the block lists the sign-in account (Hermes keeps exactly one local basic-auth account per gateway home, plus optional Nous Portal sign-in, now surfaced as a badge), the password field is masked with an **eye toggle**, it can be changed in place, and **Delete account** clears the gate through the same CLI (`password_hash` set empty) — it also pulls the bind back to loopback, because Hermes deliberately refuses to serve the Webapp on a LAN with no gate. Renaming requires a fresh password (there is no rename-only path in Hermes).
- **'White box with a small black box' dropdown fixed** — the profile picker in that block was a native `<select>`, which Chromium/QtWebEngine paints with OS chrome regardless of CSS. It is now the same themed `CustomSelect` used by the installer log picker.
- **Chat tabs open on-theme** — new webtabs (and the fallback window) paint their background with the user's selected theme (`theme=dark|light` already rides in the themed link) *before* the page renders; no more white flash between click and chat.
- **Pending-restart banner survives backend restarts** — the 'gateway must restart to apply LAN' state was memory-only; it is now re-derived from the root config (`webapp.host`) on every read, with the default gateway's restart command attached.

# [0.5.525] - 2026-12-16

- **Text selection in the AppImage window fixed** — pywebview's `text_select` defaults to **False**, and it injects a `user-select: none` layer over the main window. That silently overrode 0.5.523's selection fix inside the AppImage (logs copied fine in a real browser, not in the app window — exactly the report). `create_window(..., text_select=True)` now.
- **Links inside the app now open in the SYSTEM browser** — Qt WebEngine silently drops `target=_blank`/`window.open` (this is why links in Hermes chat replies did nothing), and pywebview would fabricate stray windows for them. Every Qt view the app owns (dashboard + webtabs + fallback windows) gets a `createWindow` proxy that opens the clicked URL externally and refuses to render — same-tab navigation (OAuth redirects, webapp route changes) is deliberately untouched.
- **Brand click** — the sidebar's icon + "LLM" title now opens the GitHub repo (system browser inside the AppImage via a new `open_external` bridge call; a new tab in a real browser).

# [0.5.524] - 2026-12-16

- **Phone sign-in for the Hermes Web UI, from the Manager** — Settings → Networking gains a 'Phone sign-in (Hermes Web UI)' block: pick the service (its Hermes profile), set the sign-in username/password (Generate makes a strong one), tick 'Allow from LAN', and Save. No terminal involved. New `/api/hermes/webapp-access` endpoint (GET state / POST apply) that **delegates every knob to the `hermes` CLI** — `webapp --host`, `webapp password`, `gateway restart` — because the CLI owns the profile→gateway-home resolution (a host-gateway-served profile's webapp bind lives in the default root's config while its gate lives in the profile's). The password rides to the CLI on **stdin only**, never in argv, and the LAN checkbox refuses to apply until a sign-in gate exists (Hermes refuses to serve a non-loopback webapp without one).
- **Gateway restarts are explicit** — saving config or credentials never touches the running gateway. When the CLI's own live-session guard blocks its automatic restart, the Manager captures the CLI's exact restart command and offers it in a needs-restart banner; the button is two-click and only then appends `--yes`, because restarting interrupts every live chat that gateway hosts.

# [0.5.523] - 2026-12-16

- **Access-info panel in Settings → Networking** — a new 'Access info & firewall' popout (shown when networking is on) presents the live Manager key (masked until revealed, one-click copy), the pairing URL with its own copy button, the LAN address, every port that must be reachable (dashboard 3000, API/peers 9000, Hermes Web UI 9120), and the host firewall actually detected on the machine (ufw / firewalld / Windows Defender / none) with paste-ready rules scoped to the machine's real subnet. Backed by a new `/api/network-info` endpoint — behind the same token gate as everything else, detection deliberately unprivileged, cached 60 s. +2 tests pin the payload shape and the gate.
- **Logs can finally be highlighted and copied** — tail-follow pollers replaced the log text every few seconds and React's re-render silently dropped whatever the user was mid-select on (the 'logs cannot be copied' complaint). A selection inside any log `<pre>` now pauses the poller until released (lib/selection). Copy buttons were added to every remaining log surface: the shared log dialog header (covers Manager log and all service cards), the Training Center install log and per-run log. Inside the AppImage window they route through the native clipboard bridge, where page-side APIs stay dead.

# [0.5.522] - 2026-12-16

- **Hermes Web UI links stop dead-ending at 127.0.0.1 on phones** — the chat card's 'Open Hermes Web UI' button minted a loopback launch link, which a phone can only ever fail on. `/api/hermes/webapp-link` now rewrites the host to the machine's LAN address when the request arrived from a non-loopback client (socket peer or the proxy's X-Manager-Remote stamp), one-use ticket fragment intact; loopback callers keep the local link. Serving the webapp on the LAN also requires `hermes webapp --host` (which forces webapp sign-in) and a firewall opening for 9120. New tests pin both caller classes.

# [0.5.521] - 2026-12-16

- **No more double scrollbar on the far right** — the dashboard shell used `min-h-screen`, which let it grow with the content instead of being viewport-height: the document *and* the inner `<main>` both scrolled, stacking two scrollbar tracks at the right edge (obvious in the AppImage window, hidden by overlay scrollbars in most browsers). The shell is now `h-dvh` with `overflow-hidden`, so `<main>`'s own scroller is the only scrollbar — content-independent, at any window size. The layout quirk dates to the original frontend; taller content (Network card, multi-GPU rows) made it visible.

# [0.5.520] - 2026-12-16

- **Networking works on pure AppImage service installs too** — the backend only ever looked at `vllm-manager-*` systemd units, but the AppImage's install-service names its units `llm-manager-*`: on such a machine Networking reported "needs the service install" even when it was installed, and every restart path (restart button, the Networking toggle itself, backup restore, updater apply/rollback) fired at non-existent units as a silent no-op. The backend now resolves which unit family is actually live and uses it for all restart, autostart and log-tail calls; plain AppImage runs (no service install) stay loopback-only by design. Three new unit tests pin the resolution (tests/test_unit_family.py).

# [0.5.519] - 2026-12-16

- **Settings row "Phone access" relabeled "Networking"** — the toggle has long since grown past phones (Manager↔Manager peers, 0.5.517), so the setting, its hint, the pairing/QR copy, the Network card's hint and the backend toast messages now all say Networking; the row's icon is a globe, and the relabel ships translated in all 10 locales (71 strings touched). Endpoints, config files and the pairing flow are unchanged — labels and wording only.

# [0.5.518] - 2026-12-16

- **Phone/LAN toggle no longer locks out your own dashboard** — with MANAGER_TOKEN set, the gate demanded the token from EVERY proxied API call, so the moment Phone access was toggled on, the dashboard on the Manager's own machine (web :3000 or the AppImage window :3100) loaded but every card 403'd — and the AppImage window, with its fixed URL, could never self-pair via `?token=`. Root cause: the browser always arrives through the Next proxy, whose loopback socket hid the fact that it is the local browser; the "local without token" exemption only applied to NON-proxied calls. Fix: the frontend now runs behind a tiny gateway wrapper (`frontend/manager-server.js`, installed over the generated standalone `server.js` by `frontend/build.sh`, so systemd and the AppImage launcher keep their paths) that stamps `X-Manager-Remote` with the true socket peer — always overwriting, so a client cannot forge it — and the gate exempts proxied traffic whose stamped client AND socket peer are both loopback (the owner's own browser), while LAN clients behind the proxy still need the pairing token. Next 16 removed `request.ip`, which is why the stamp comes from the Node layer, not middleware. Security model unchanged otherwise (Origin + Host/DNS-rebinding walls, wrong-token throttle); the gate had zero unit tests before — `tests/test_gate.py` now pins all four caller classes (direct loopback, local browser via proxy, LAN browser with/without token, LAN attacker forging proxy headers, rebinding Host, cross-site Origin; 7 tests). Verified live on the running install with a real token set: `:9000` direct 200, `:3000` proxy 200, `:3100` proxy 200 (all were 403 before the fix), forged-header LAN simulation still 403.

# [0.5.517] - 2026-12-16

- **Manager ↔ Manager networking (release A: read-only visibility)** — a Manager with Phone/LAN access on now announces itself over mDNS (`_llm-manager._tcp`) and browses for the same, so Managers on a LAN find each other without typing addresses. Pairing: if both share one `MANAGER_TOKEN` the probe succeeds and they auto-pair; otherwise paste the other Manager's pairing URL (the QR link from its Phone/LAN card) once. A new **Network card** lists paired Managers with their services (name, loader, model, port, running dot), a click-to-copy connect address, retry/forget, and needs-pairing rows. Serving side is allow-listed at the module boundary: `/api/peer/hello` and `/api/peer/services` return a projection (`project_services`) that structurally cannot carry start scripts, commands, default_params or key material; outbound pairing tokens live only in `config/peers.json` (0600, atomic write) and the dashboard endpoints strip them. `instance.id` is host-bound (`host id` file format) so a cloned repo folder landing on a second machine mints a fresh identity instead of refusing to peer with "itself" (bug caught by live two-instance E2E). Poller: paired peers refreshed every 5 s, hello every 30 s, unreachable after 3 straight failures; mDNS silence when Phone/LAN is off. Transport stays plain HTTP behind the existing token gate for this release — fingerprint-pinned TLS (:9443) is release B, and the module keeps `api_base` scheme-agnostic so upgrade touches no peer records. New dependency `zeroconf==0.154.1` (pure-python; also fine on the Windows manager; listener uses the `ServiceListener` subclass contract after 0.154 fired callback-list handlers by keyword). Verified: 211 pytest (+9), two real Manager processes paired over the loopback API with live service rows (4 services incl. one running) and zero token leakage, two headless stubs auto-paired across real mDNS multicast on this host, Network card probe on the deployed payload (amber LAN-off hint, pair row correctly hidden).

# [0.5.516] - 2026-12-16

- **Training Center: multi-GPU training (up to 4 cards)** — the GPU row is now a chip multi-select (one chip per card with its live free VRAM; up to 4 active, the rest dim past that). Multi-GPU runs are data-parallel (DDP): Unsloth launches under `torch.distributed.run`, LLaMA-Factory via its documented `FORCE_TORCHRUN` path, and `NCCL_P2P_DISABLE=1` is set because consumer Radeon cards have no PCIe P2P — gradient sync routes through host RAM, so a pair scales ~1.6–1.8x and the slowest card paces the run. Guards: the VRAM fit check now compares against the **least-free selected card, never the sum** (DDP replicates the model on every rank), mixed AMD+NVIDIA selections are rejected (DDP can't span vendors), and >4 or unknown indices 400 before anything launches. The row carries an amber Experimental badge while Unsloth's multi-GPU support matures. Verified: launch-command/env unit tests for both engines (plus the legacy single-GPU shape), min-free estimate proven against a stub GPU table (3.2 GB, not 34.2), 202 pytest green, card probe on the deployed payload.

# [0.5.515] - 2026-12-16

- **Notification stack no longer piles up** — the top-right toasts used sonner's default "pile": behind cards were scaled down and laid on top of the front card (20–40 px overlap measured), and the fourth-and-beyond toasts were invisible until you hovered the corner. That hover-expansion rarely happens in the AppImage window, so notifications looked like they were overlapping each other. The Toaster now pins a flat stack: always expanded, up to 6 visible, 10 px gap. Reproduced on the packaged payload before the fix (4 toasts → 38 px overlap, 4th `data-visible=false`) and verified after deploy (5 toasts → zero pairwise overlap, uniform 10 px gaps, all visible).

# [0.5.514] - 2026-12-15

- **Security hardening (CodeQL)** — the two **Critical** `py/command-line-injection` alerts are closed structurally, not just sanitized: request data no longer reaches a subprocess command line at all. The dataset downloader now runs a checked-in fixed script (`traincenter/hf_get.py`) and receives the HuggingFace id / split / subset / record cap through `HF_*` environment variables — argv is a constant (alert 218). The ComfyUI launcher validates `dir` (allow-list + home containment, new `traincenter/security.py` helpers) and then starts it with cwd=checkout and constant relative argv (`'.venv/bin/python … main.py'`), so the request-supplied dir can no longer select the executable python or script path (alert 157; the running-process detector recognizes the new constant argv form). Shared allow-list validators (also guarding dataset-delete ids) + 7 focused tests, kept as defense in depth. Six remaining High command-injection flows: the benchmark-venv detection parameters and the Radiance docker label were **removed** (the UI never used them — argv is now constant there), the Hermes webapp-launch profile gets an allow-list check before reaching argv, and the gallery thumb/reveal subprocesses were already contained to the gallery root by `under_root`. Verified locally with the CodeQL CommandInjection query: the two removed-parameter sinks are gone; contained-but-still-reported sites are dismissed with justification on GitHub. Verified: gsm8k-style download end-to-end through the new env path, and a full ComfyUI start → detect → stop cycle on the constant argv.
- **Security sweep (CodeQL High/Medium)** — ~110 reported findings collapsed to ~30 real chokepoint bounds: request-derived paths now pass allow-list/home-containment checks at the route or module entry (installer venv overrides, GGUF download dest, model-catalog delete components, Hermes profile names on the compaction routes, traincenter local-model dirs, bench run ids including the runner-only internal apply route, dataset import extensions), a ReDoS-prone quant regex was rewritten (output-identical on 1,449 model names, 8 s adversarial case → 0.4 ms), log-pattern builders use `re.escape`, the metrics shim never relays CR/LF-bearing headers (response-splitting ×3), secret-bearing files are chmod 600 right after write (services.json, alerts.json, cloud.json, opencode.json, atomic installer writes) and service start/stop scripts went 0755→0700 since they embed API keys, alert-webhook URLs are masked in failure logs, and validator rejections now answer 400 instead of 500 everywhere. All 201 GitHub alerts closed with per-family justifications — the scan page starts clean (the 22 re-flagged after the security push were the same rule families at moved lines; dismissed with the same reasoning, their fingerprints stay quiet). Post-release hardening surfaced by CI: ComfyUI dir containment accepts home plus the /data, /mnt, /media roots (checkouts on other drives keep working; /tmp and system paths unreachable), and `safe_path` accepts Windows separators + drive letters so `C:\Users\…` ComfyUI dirs no longer 400 on the Windows manager; test assertions are now separator-agnostic (201 passed on ubuntu + windows). Tests: 201 passed / 42 skipped (baseline unchanged).
- **AppImage: dataset-page links open a browser** — the ⧉ buttons (and any non-localhost openWebUI target) did nothing in the packaged window: the GUI's in-app tab guard refuses non-loopback URLs and the refusal was silent. External http(s) links now hand off to the system default browser (`QDesktopServices.openUrl`); the in-app tab renderer stays loopback-only.
- **Run form layout** — the Start-a-run block is now one selection per row, full card width: base model + model id first, the whole dataset section directly below them, then Method, then GPU and seq/batch. The old 2-column grid crammed the dataset column into a half-width lane.
- **Training Center wordiness pass** — inline paragraphs became hover popouts: the run overview and the per-engine backend explainer now ride "?" icons on their rows, the hardware-status chip carries its note + Radeon caveats (previously a paragraph under the row), the Method row's trade-off for the selected method sits in its label popout (the LoRA/QLoRA ⓘ dialog stays), and the VRAM estimate explains itself on hover. Only actionable lines stay inline.
- **Dataset Catalog** — 30 curated HuggingFace training sets behind a Catalog button in the dataset picker (Chat / Code / Math / Tool-calling / Reasoning / Multilingual / Medical): every row lists size band, license, likes, last update and a one-line description so users know what they're getting; Download runs the existing normalize pipeline (chat rows kept, legacy from/value or instruction/output rows converted, first 10,000 rows), flips to an 'on disk' chip with one-click Delete, and every row links to its dataset page (new tab in the webui; system browser in the AppImage — see below). License/rows are live-enriched with a 24 h server cache and static fallback; on-disk state is always fresh. All ids verified against the HF API (200) — the `anon8231489123/ShareGPT_Vicuna_unfiltered` mirror was replaced with `Aeala/ShareGPT_Vicuna_unfiltered` (the former has no machine-readable data files: 'No (supported) data files found' in the live test).
- **`pick()` robustness** — datasets whose configs aren't named 'default' (gsm8k→`main`, smoltalk→`all`) now resolve a usable config automatically, and multi-config datasets cap at 2,000 rows per config so the 10,000-row ceiling holds.
- **'Add your own' cleanup** — the unbounded inline format hint to the right of the button moved into a hover popout; the row no longer spills text.
- Verified end-to-end on this machine: gsm8k (subset-aware) and Aeala ShareGPT (legacy from/value → role/content) downloads, on-disk chip, catalog filter, delete; 194 backend tests pass.

# [0.5.513] - 2026-12-15
- **Finer compaction triggers** — the % dropdown now steps every 5% from 70 up: Off / 50 / 70 / 75 / 80 / 85 / 90 / 95 (was Off / 50 / 70 / 90 / 95). The option list lives only in the frontend listbox; every setter already accepts any ratio (Hermes clamps 0.30–0.95, Codex keeps its ≤90% clamp), so the backend is untouched.

# [0.5.512] - 2026-12-15
- **Archives scrollbar on the totals card** — the archive list opens unclamped for under 5 entries (verified live with 4: natural height, no scroll affordance); at 5+ it caps at 192 px with a persistent right scrollbar — `overflow-y-auto` alone stays invisible in QtWebEngine until mid-scroll, so the custom-scrollbar thumb is forced visible.
- **Compaction explainer: thresholds apply at process start** — the note now states that a Hermes compression change lands when a Hermes process (re)starts; chats in an app opened before the change keep compacting at the old trigger. Diagnosed the "still compacting at 74%" case: this profile runs the VCC context engine, which reads `compression.threshold` only when the engine is built (default 75%); the 95% in the profile config post-dates the running app's start.

# [0.5.511] - 2026-12-15
- **Compaction row finally on the LM Studio card** — the service-card "context" section is written twice: once in the LM Studio branch of the card, once in the shared branch for every other loader. The 0.5.506 Compaction row went into the shared copy only, and within the LM Studio copy it would additionally have sat under the GPU-strategy block, which hides entirely when LM Studio itself owns card placement. The row now renders in both branches directly under the context slider, independent of any GPU-strategy guard; the mapped profile (`lmstudio_<model>` → Hermes profile by model slug) and the API were verified live — the backend already answered for that service in 0.09 s.

# [0.5.510] - 2026-12-15
- **Compaction card populates instantly** — the card used to sit empty for 10-15 s because reading it fired seven `hermes config get` subprocesses, and each one pays the full CLI startup (~2-3 s). Reads now parse the profile's `config.yaml` directly in-process (`_hermes_yaml`/`_yaml_walk`); writes still go through the CLI for validated edits. `GET /api/frontends/compaction`: 10.4 s → 0.09 s, values verified identical to CLI ground truth.

# [0.5.509] - 2026-12-15
- **Compaction % dropdown, no more black-in-white box** — the control used a native `<select>`, which QtWebEngine renders un-themed: a white box with a black inner combo and tiny cramped text in the AppImage window. It's now a custom listbox like the app's other pickers: the current value + chevron as the trigger, a themed popover menu with 28 px rows, a check on the current choice, legible 12 px text. That was the app's last native select — none remain.

# [0.5.508] - 2026-12-15
- **Hardware badges for the Training engines** — new `traincenter/hardware.py` scores Unsloth and LLaMA-Factory against THIS machine from a sourced support matrix: Unsloth has official AMD support (RDNA 4 Full incl. gfx1201), and AMD publishes an official LLaMA-Factory playbook for RDNA 4 — so both engines badge green on the R9700/9070 with their caveats listed; RDNA 2 badges limited/untested. `GET /api/traincenter/hardware` + a `hardware` block in `/status` carry GPU names, gfx targets, verdicts and caveats; the card shows a chip per engine, the engine picker lists your gfx target, and Radeon caveat lines render under the Backend row.
- **Radeon-safe optimizer** — the Unsloth run script no longer hardcodes `paged_adamw_8bit`: on AMD it uses `adamw_8bit`, since paged optimizers silently corrupt training on RDNA4 (loss→0, grad_norm→NaN per RadeonForge) — the same rule LLaMA-Factory's generated config already followed. The QLoRA preset note now says so instead of promising a paged optimizer.
- Re-verified the whole Training Center GET surface live: gfx1201 verdicts green for both cards, base-model resolution and QLoRA fit math confirmed (9B AWQ → 10.4 GB).

# [0.5.507] - 2026-12-15
- **OpenCode compaction writer** — verified against opencode.ai/docs: the chip is now live, writing the `compaction` object (`auto`, `buffer` — your 90% pick becomes `"buffer": "10%"`) into `opencode.json(c)` with a `.bak-manager`.
- **Codex + local servers**: the manager's Codex connect block now declares `capabilities = { remote_compaction = "unsupported" }` (local engines don't implement Responses-API compaction; Codex now compacts client-side instead of calling the server), and the compaction control backfills that line into existing connect blocks — idempotently, inside the right `[model_providers.llm-manager]` section.

# [0.5.506] - 2026-12-15
- **Compaction controls on the cards** — every service card now has a Compaction row under the context slider, and every frontend installer card (Hermes, VCC, Codex, Aider, OpenClaw, OpenCode, OpenHands) carries a compact one under its own controls. Pick which frontends to target with chips, choose the trigger point (Off / 50% / 70% / 90% / 95% of the context window), Set or Apply to all. A hover popout explains what compaction does, why ~90% suits 200K+ windows, and when to drop lower.
- **One YAML for Hermes + VCC, token counters nullled** — Hermes/VCC writes go through `hermes config set/unset` against the right profile (comment-preserving: the 2000-comment default config survives byte-identical round-trips), and `compression.threshold_tokens` / `threshold_tokens_cap` are always **un-set** so an absolute token counter can't silently override the percentage — the usual cause of "why did it compact at 73%?" surprises.
- **External frontends get real writers** — Aider (`max-chat-history-tokens` in .aider.conf.yml, threshold converted to tokens with the profile's context length), Codex (`model_context_window` + `model_auto_compact_token_limit` in config.toml, clamped to Codex's own 90%-of-window rule above which it silently ignores the limit), OpenClaw (`agents.defaults.compaction.enabled` in openclaw.json; its trigger is fixed at 85% so only enable/disable is exposed). All edit in place (comments/sections preserved) with a `.bak-manager` beside the file. OpenCode/OpenHands chips show 'coming soon' until their knobs are verified.
- New `frontends.py` + `GET/POST /api/frontends/compaction`; 9 new tests covering CLI value parsing, clamping, comment/section preservation and nested-JSON writes.

# [0.5.505] - 2026-12-15
- **Full fine-tune method in Training Center** — a new `full-ft` preset trains **every weight** instead of adapters: Unsloth runs skip `get_peft_model` and pass `full_finetuning=True`, LLaMA-Factory swaps `finetuning_type: lora` for `finetuning_type: full` (LoRA hyper-rows dropped). The VRAM estimate refuses the naive path — full FT needs ~5x the weights in optimizer state — so only small bases read as "fits" on a laptop GPU, and the note says a 27B-class full tune wants a multi-GPU node. Output is a complete model, not an adapter.
- **LoRA/QLoRA explainer on the Method picker** — an info button next to the training-method select opens a dialog: adapters are bolted onto the exact base model (base never modified), they plug into vLLM `--enable-lora`, Unsloth Studio, LLaMA-Factory, or — after a bf16 merge + GGUF convert — LM Studio/llama.cpp, and they seed longer runs; limits spelled out (exact base match, no merge into already-quantized GGUFs, cutoff_len bounds context, adapters only stack on the same base).
- **Installer cards swap Install→Uninstall when installed** — Hermes now shows Update/Uninstall once the webapp is up (Uninstall is scoped: it reverses the webapp enable, never the running agent), VCC got profile-scoped Install/Uninstall, and GuideLLM/Intel benchmark cards only show Install when absent. Uninstall confirm + backend dispatch wired for all four.
- **Short model lists expanded across backend installer cards** — KoboldCpp, llamafile and LocalAI now serve the curated GGUF catalog (~25 each, 0.4 GB→40 GB), SGLang and TensorRT the safetensors catalog (~25, up to 64 GB), InvokeAI the ComfyUI diffusion checkpoints (13). Generated from `model_catalog.py` at import with dedupe, so one curated list feeds every backend. basalt stays vendor-pack-only on purpose (`.basalt` is its own format).
- `tests/test_traincenter.py` +full fine-tune coverage: preset shape, estimate strictly above QLoRA for the same base, generated Unsloth script carries `full_finetuning`, LLaMA-Factory yaml switches to `finetuning_type: full`.

# [0.5.504] - 2026-12-15
- **LLaMA-Factory AMD installs get real ROCm torch** — on ROCm machines the LLaMA-Factory venv could end up with a CUDA (`+cu132`) torch that saw zero GPUs: the installer's AMD branch pinned `torch torchvision` from the ROCm index, but LLaMA-Factory also hard-depends on **torchaudio**, whose PyPI wheel pins an exact CUDA torch — so the later `pip install -e .` silently replaced the whole ROCm set. The AMD branch now installs the **full torch trio** from AMD's official per-GPU wheel repo (`repo.amd.com/rocm/whl/<gfx-leaf>/` — the same channel Unsloth's installer uses; it carries RDNA3/4 + Strix builds the older `rocm7.0/6.4` pytorch.org leaves lack), picking the leaf from the detected gfx arch (`gfx120X-all` for the R9700/RX 9070 family) and falling back to the pytorch.org ROCm index when AMD's repo has no wheel for that Python. A post-install guard checks `torch.version.hip`; if any transitive dep still sneaks in a CUDA build it force-reinstalls the ROCm set and fails loudly instead of leaving a venv where `torch.cuda.is_available()` is False.
- **First Training Center test suite** — `tests/test_traincenter.py` (15 tests): engine whitelist on install/uninstall/run endpoints (unknown engine 400s before touching the installer), run gating when a backend isn't installed, preset shape, VRAM-estimate math (4-bit always cheaper, never fits a 1 GB card), run-log loss/epoch/step parsing, chat-template validation, the generated Unsloth run script (must parse), slug helpers and dataset-store round-trip. `tests/conftest.py` points `TRAINDIR`/checkout env vars at a scratch dir before traincenter binds them, so tests never touch real `~/train`.
- **"stopping" run chip no longer shows a raw key** — `tr.st.stopping` was rendered by the run status chip but never defined in i18n, so a stopping run read literally `tr.st.stopping`.
# [0.5.503] - 2026-12-14
- **Quant lineup in the model picker** — Unsloth model download rows now show **size · recommended bit rating · quant count** (e.g. `32 GB · IQ4_XS rec · 24 quants`) instead of the repo's update date, so the interesting choice — how big and which quants — reads at a glance.
# [0.5.502] - 2026-12-14
- **Model downloads on the Unsloth installer card** — the Unsloth Studio card grew a **Model downloads** section: a live Hugging Face catalog of the **top 30 unsloth GGUF repos, newest first** (each with size + last update), a quantization picker built from the repo's real files (multi-shard UD groups like `UD-Q4_K_XL/*` download as a set; a recommended quant is pre-picked), one-click download with live byte progress and model/discussion source links, a "downloaded" check once files land in `~/models/gguf`, and a Delete action that reports freed GB (refusing to delete a model a running service uses). Catalog is cached on disk with a refresh button, and `hf` CLI or plain `huggingface_hub` works as the downloader (no pinned python dep in the Manager venv).
- **Training Center datasets: search Hugging Face + add your own** — the dataset row grows a **Search** dialog that queries the live Hugging Face dataset hub (name, downloads, likes, updated) and adds any hit with one click (downloaded as a tracked job into the shared `~/train/datasets` library, normalized like everything else), plus **Add your own**: paste JSONL/sharegpt records or plain text (or pick a local `.json/.jsonl/.txt` file), name it, and it lands in the same library ready for a run; datasets can be deleted from the card.
# [0.5.501] - 2026-12-14
- **Second training engine: LLaMA-Factory** — the Training Center card now has an Engine picker (like the frontend pickers): **Unsloth Studio | LLaMA-Factory**, remembered between sessions. Switching re-targets the backend card (install/update/uninstall), the Studio/Board web-UI toggle, and the run path; LLaMA-Factory gets its own installer card too (official checkout + dedicated venv at ~/llama-factory, ROCm/CUDA wheels picked per GPU, LLaMA Board server stays off at boot). Runs go headless through `llamafactory-cli train` from a generated YAML (LoRA/QLoRA SFT, the card's sharegpt datasets, a per-model **chat template** picker in the run form); adapters land in the same ~/train/adapters library and attach to base models the same way. AMD runs follow the official RDNA advice (fp16 + plain adamw). Also hardened: an unknown `engine` in the backend uninstall POST now 400s instead of defaulting to an Unsloth uninstall.
# [0.5.500] - 2026-12-14
- **Training Center marked Experimental** — the card title now carries the same amber Experimental badge used by the Phone and autostart rows; the fine-tuning flow is still a work in progress.

# [0.5.499] - 2026-12-14
- **Unsloth Studio joins the backend installers** — the backend group's picker now lists **Unsloth Studio (llm/train)** with its own card: install (pinned snapshot into ~/unsloth), update (git pull + ./install.sh --local, also picked up by Update All) and uninstall, with installed/version/dir badges and the shared log viewer. Detection is filesystem-only, so the Training Center card and the installer card now report the same state. New /api/installer/unsloth route; update + uninstall kind whitelists extended; copy in en/zh/fr/es.

# [0.5.498] - 2026-12-14
- **Training card move arrow fixed** — the ↑ handle on the Training Center card silently did nothing: the backend's card-order whitelist still predated the card and dropped it from every saved order, so the swap reverted on reload. The card now reorders and remembers like the others.

# [0.5.497] - 2026-12-14
- **Unsloth is now a serving backend** — the Add Service dialog grows an **Unsloth Studio** option, so the same engine that powers the Training Center can also load and serve models: pick a GGUF model (local cache or HuggingFace), choose the UD quant (Q4_K_XL → Q8_K_XL, or stock quants), context length, parallel slots, KV-cache quant and a GPU-offload slider (full GPU → CPU), and the card starts Studio's server on :8888 with an OpenAI-compatible `/v1` API. Studio owns its API keys, so the card captures the launch key from the server log and reuses it across restarts — no rotation surprises for clients — and the service's Hermes chat profile binds to it automatically. One Studio per machine by design: starting the card tears down the Training Center's bare Studio (and vice versa), but **refuses to start** if a foreign process holds the port rather than silently shifting and going blind — and if Studio ever does shift ports, the card follows. Trained adapters can now be loaded in Studio's own model manager and served like any other service.

# [0.5.496] - 2026-12-14
- **Training Center card** — a new left-column card teaches models new tricks without leaving the Manager: LoRA/QLoRA fine-tuning that produces small adapters you can later attach to open-weight models. **Install backend** pulls Unsloth + Unsloth Studio into `~/unsloth` with your GPU's wheels pinned automatically (ROCm on AMD), live inline log, plus Update/Uninstall; Studio starts/stops from the card header and opens as a themed in-app UI (:8888). The run composer pairs a **base model** (local safetensors repos, with pre-quantized AWQ/FP8/GPTQ repos marked not-trainable — or any HuggingFace id, downloaded on first run), a **dataset library** (one-click sample, HuggingFace dataset downloader, all normalized to shared JSONL), **method presets** (QLoRA rank 8/16/32, LoRA) and a **GPU picker with a live VRAM-fit estimate** ("≈12.4 GB needed / 7.8 GB free — tight") before you press start. Runs execute one at a time through the Studio engine venv with live loss/step progress, follow-able logs and a Stop button; finished adapters are listed with base model, rank and size. Card and form choices persist across reloads. Attaching adapters to a running service is the next step.

# [0.5.495] - 2026-12-14
- **OpenViking auto-wires new profiles** — Hermes profiles created by the Manager now wire themselves into OpenViking when the host has it: plugin copied from a profile that already has it (zero network), `memory.provider=openviking` (built-in MEMORY.md/USER.md disabled, files kept), and `OPENVIKING_*` vars written into the profile's `.env` from `ov.conf`. New profiles used to silently run with no long-term memory, since plugins are never inherited.
- **OpenViking card status is host-aware** — if the probed profile (sticky default) isn't wired but others are, the card now reports installed and names the gap (`not wired on 'default'; active on: …`) instead of showing a machine that clearly runs OpenViking as not installed.

# [0.5.494] - 2026-12-14

- **Settings scrollbar spacing.** The options list keeps an 8px gutter
  between the text/controls and the scrollbar — the bar no longer sits
  right on top of the selection options.

# [0.5.493] - 2026-12-14

- **Experimental badges on Phone access and autostart.** The two newest
  settings options now carry the same amber "Experimental" tag the
  installer and media engines use, so it's clear they're early features.

# [0.5.492] - 2026-12-14

- **Settings dialog rows tightened + scrollable.** The option list
  (restart, updater, appearance, logs, diagnostics, backup,
  unload-on-quit, Phone access, autostart) now uses compact row padding,
  and the list scrolls inside the dialog — on short windows (AppImage)
  the bottom rows can no longer get cut off below the screen.

# [0.5.491] - 2026-12-14

- **Preference persistence sweep across the dashboard.** State that was
  resetting on every reload now survives them (all localStorage, matching
  the existing pattern): Benchmark Center reopens on the last tab and
  remembers the last classic suite; the Benchmarks card's Source dropdown
  remembers the last option used inside each source; the LiveBench table
  keeps its sort column/direction; the Media gallery keeps its type filter
  and sort order; the Cost Ledger's archive drawer keeps its open/closed
  state; the Cloud card re-selects your last endpoint. (Card collapses,
  service collapses, card order, poll interval, theme/language and the
  comparison picks were already persisted — audited, not changed.)

# [0.5.490] - 2026-12-14

- **Benchmarks card: the "Latest speed" strip is collapsible.** Clicking its
  title folds the table away (chevron toggles); the choice persists across
  reloads. While folded, a still-running benchmark shows a live "N Running"
  badge so nothing in flight gets hidden.

# [0.5.489] - 2026-12-14

- **Benchmark Center: one way to run the classic suites.** Removed our
  'Classic Suites' tab (legacy-bench-tab.tsx) and its tab labels — PR #17's
  built-in LegacySuites launcher (Overview tab) is now the single entry
  point for GuideLLM, Brains/Tools/LiveBench and basalt-bench, and its runs
  already appear in Center History. The Benchmark Results card keeps the
  0.5.486-488 source/option dropdowns and the card summary from #16.
  The sd.bench* copy keys stay in i18n for future use.

# [0.5.488] - 2026-12-14

- **Benchmark Results card: Center table is populated by default.** The A
  side of the comparison defaulted to the currently loaded service, which
  may have no Benchmark Center run (another instance of the same model
  does) — the table then looked empty until the right entry was picked by
  hand. With Benchmark Center selected, A now falls back to the local model
  with the newest Center run. Other sources keep the loaded-model default.

# [0.5.487] - 2026-12-14

- **Benchmark Results card: bottom comparison table follows the source
  picker.** Selecting Benchmark Center / LiveBench in the Source dropdown now
  swaps the table below to just that suite's rows instead of stacking every
  suite at once (Center added ~10 rows on top of Brains/LiveBench/Tools —
  too much at once). Classic suites keep their own sections and drop the
  Center block.

# [0.5.486] - 2026-12-14

- **Benchmark Center + LiveBench categories in the Benchmark Results card.**
  The single Test dropdown became two: a Source picker (Benchmark Center /
  Classic suites / LiveBench) and an option picker for that source. Benchmark
  Center options come from each service's newest finished Center run
  (`/api/benchmarks/scores` now carries it as `center`): quality overall,
  strict, tool-call validity, unit-test pass, plus every capability category
  the run scored (discovered, not hardcoded). LiveBench gains its published
  category subscores as plottable options (labels discovered from local runs,
  cloud references resolve through the official leaderboard subscores), and
  each selection shows an explanation line under the pickers. All options
  plot in the bar chart; the comparison table gained a Benchmark Center
  block (fixed metrics + categories, run-dated) and LiveBench metrics now
  land in the LiveBench section. Source switches restore the last option
  used per source; saved 'LiveBench'/'IFEval'/... selections keep working.

# [0.5.485] - 2026-12-14

- **Autostart-at-login toggle for the AppImage (Settings).** A new row in
  the Settings dialog flips the XDG autostart entry (`~/.config/autostart/
  llm-manager.desktop`, same file AppRun's first-run "menu+autostart"
  choice writes) so the Manager window opens by itself at login; off
  removes only the login entry and keeps the app-menu shortcut. It is
  served by the Next server itself (`app/api/autostart/route.ts`), because
  the AppImage's own frontend is the only dashboard that carries
  `APPIMAGE` in its env — repo/service installs report
  `supported:false`, hide the row, and refuse the POST (those start via
  `systemctl --user enable`). Labels added in all 10 locales.

# [0.5.484] - 2026-12-14

- **Benchmark moved off the service cards into the Benchmark Center.**
  The per-card Benchmark button and its GuideLLM/lm_eval dialog are gone;
  the Center gains a **Classic Suites** tab (Quick / Full / Brains / Tools
  / LiveBench) with the same service picker, live job log, run history and
  score chips, seeded from the Center's current target. The legacy
  `/api/benchmarks/*` backend is untouched — only the entry point moved,
  so benchmarks now start, watch and read in one place. All copy reuses
  the existing translated `sd.bench*` keys; only the new tab label needed
  translations (added in all 10 locales).

# [0.5.483] - 2026-12-12

- **Phone access, LAN dashboard fix.** With phone access on, browsers on
  the LAN could read the dashboard but every POST was rejected
  ("browser Origin is not the Manager dashboard"): Next's rewrite proxy
  replaces the Host header with `localhost:9000`, so comparing a browser
  Origin like `http://192.168.x.x:3000` against it always failed. The
  Origin wall now accepts any Origin naming one of this machine's own
  IPv4 addresses on the dashboard port — browsers cannot forge `Origin`,
  so cross-site and DNS-rebinding origins are still refused, and
  no-Origin CLI calls still face the token/bind walls.
- **Pairing URL/QR picks a routable address.** The old default-route
  trick returned a VPN interface's address (e.g. ProtonVPN's `proton0`
  /32) on VPN-connected machines — phones could never connect. The
  pairing helper now skips VPN/bridge interfaces and prefers an up,
  broadcast-capable RFC1918 address.
- **No more self-DoS from the token throttle.** An *unpaired* dashboard
  polling the API used to accumulate throttle failures and start
  returning 429s after ~8 requests/minute. Only requests that actually
  carry a wrong token count toward the throttle now; missing-token
  requests keep their plain 403.
- **Heads-up:** with phone access enabled, *every* dashboard browser on
  the machine — including the AppImage's — must pair once by opening
  `http://<host>:<port>/?token=<token>` (Settings → Phone access shows
  the link and QR). Until it pairs, its API calls get 403, which can
  otherwise look like "the dashboard won't load".

# [0.5.482] - 2026-12-12

- **Phone access (Settings → Phone access).** Drive the Manager from a
  phone on the same network: the toggle writes `HOST/HOSTNAME=0.0.0.0`
  and a generated token into `config/security.env` (mode 0600 — both
  systemd units already load that file after their loopback pins),
  restarts both services, and shows a pairing QR. The phone opens the
  link once; the dashboard's token-catcher keeps it authenticated via
  `X-Manager-Token` forever after. Unpaired LAN callers get 403.
  Rotate kills old pairings instantly (no restart); off strips the file
  and refuses LAN calls in-process right away. Needs the service
  install — AppImage stays loopback-only. Endpoints:
  `GET/POST /api/phone-access`, `POST /api/phone-access/rotate`.

# [0.5.481] - 2026-12-12

- **The LiteLLM gateway can run a downloaded LiteLLM.** Detection and
  launch prefer the Manager-managed venv but fall back to a system
  `litellm` (PATH, `~/.local/bin` for pip-user/pipx/uv, pyenv shims) —
  accepted only if its interpreter can actually import `litellm.proxy`
  (bare `pip install litellm` lacks the proxy extras, so it's skipped).
  The Manager keeps owning the config side: routes, master key and the
  loopback-only bind are unchanged; a not-found start now says how to
  fix it.

# [0.5.480] - 2026-12-12

- **LiteLLM Gateway relabeled in the sidebar.** Its row now carries a
  violet "Gateway" tag (border, dot and badge) instead of the amber
  "Media" one — it fronts every service and cloud endpoint rather than
  making media, so it gets its own color between media-amber and the
  chat-engine green. "Gateway" translated into all 10 locales.

# [0.5.479] - 2026-12-12

- **Bigger tab labels in the AppImage window.** Tab text set to 15 px
  (Qt default was ~13); strip height unchanged.

# [0.5.478] - 2026-12-12

- **Shorter tab strip in the AppImage window.** Tab buttons drop from
  9 px to 4 px vertical padding (margins tightened too), trimming the
  tab bar ~13 px; widths and rounding unchanged.

# [0.5.477] - 2026-12-12

- **Silent failures now ring the bell.** A new `log_issue()` sink gives
  every non-fatal internal failure (watchdog restart misses, update
  bookkeeping, rollback, totals flush, ledger, media-hub refresh) a
  `WARNING[tag]` journal line AND an alert-bell entry — 60 s per-tag
  cooldown keeps flapping subsystems from flooding history or webhooks.
  Uncaught route exceptions are caught by a global handler (JSON 500 +
  alert instead of a bare traceback page), crashed background threads
  ring via `threading.excepthook`, and fatal main-thread errors alert
  before exit. New "Alert on manager errors" checkbox in the alerts
  dialog (default on; journaling continues when off).

# [0.5.476] - 2026-12-12

- **Diagnostics bundle: one-click bug-report evidence.** Settings →
  Diagnostics Bundle → Download zips the manager's backend+frontend log
  tails, services.json, alerts, generated start scripts, GPU/CPU/memory
  summaries, version/git meta, and the browser's console error tail
  (new client-console buffer installed with the Settings dialog). Every
  text member passes redaction: generated key files are never members,
  and api_key/token/webhook values are replaced with [REDACTED] markers —
  verified against the live host's secrets (zero leaks). Backend
  GET/POST /api/diagnostics/bundle; works on Windows file logs and the
  systemd journal alike. GitHub issue templates (bug report + feature)
  now ask for the bundle.

# [0.5.475] - 2026-12-12

- **install_vcc.sh self-heals existing installs; VCC cards survive Hermes
  1.0.2's exact-key plugin enablement.** Hermes >=1.0.2 only loads plugins
  listed by exact key under plugins.enabled — a plugin dir left on disk but
  unlisted (self-clone, or an install predating the change) now loads
  NOTHING, silently falling back to slow LLM compaction. The VCC card
  previously died with "already exists" on such a profile. It now probes
  `hermes plugins list --plain` first and runs adopt (if self-cloned) →
  update → enable in place, and its verify step also checks the plugin is
  actually listed in plugins.enabled.

# [0.5.474] - 2026-12-12

- **New: per-card VRAM floors on Strata cards.** Multi-GPU Strata services now
  show "Per-card floors (MiB)" under "Keep off the card": keep a different
  amount free on each card (up to 4, # matches the GPU meter). Strata only has
  ONE --vram-reserve-mib for every card, so the smallest target becomes that
  flag and each bigger card gets its difference claimed at container start by
  scripts/strata_reserve_hold — a tiny HIP holder mounted through
  scripts/strata_hold_entry.sh (AMD images). The holder works because the
  engine sizes its expert cache around the VRAM actually free at load ("the
  VRAM reserve was lowered ... so the expert cache fits"): claimed memory
  lands as an extra floor on that one card, with no engine change.
- The holder runs INSIDE the container under its own tini, so Stop releases
  the claimed VRAM together with everything else; no host-side process is
  left behind. Empty entries fall back to the base "Keep off the card" value;
  clearing all of them turns the feature off.

# [0.5.473] - 2026-12-12

- **Fixed: Strata "Auto" draft layer silently meant NO drafter** — the image's
  own auto "uses one that is already in /data and never downloads at a start"
  (entrypoint.sh), and the loader left `DRAFTING` unset for auto, so a fresh
  card booted without speculative decoding (~2x slower) until the drafter was
  named by hand. `auto` now resolves to `dflash2` on the families that have a
  separate DFlash2 pack (qwen/swift/coder/unsloth/gyro/nvfp4 — verified with
  `strata drafting plan`); hy4-flash (DFly2 built into the file),
  inkling-2-mini (fetched at setup) and the MTP-shipping packs keep auto.
- **New default: `vram-reserve-mib = 1536` (1.5 GiB free per card)** is always
  baked into `STRATA_SET`; empty on the card means the default, not "0", and
  the resolved value echoes into `default_params` so the card shows the flags
  actually in the container.

# [0.5.472] - 2026-12-11

- **Fixed: Benchmark Center runs (incl. Quick) aborted instantly against an
  already-running service** — the safety guard checked *absolute* free VRAM, so
  a service whose own model fills the GPU (a few hundred MiB free) failed the
  256 MiB floor before a single request was sent and the run measured nothing.
  The guard is now baseline-aware: free VRAM is sampled when each config
  starts, and a GPU that was already under the floor at start only trips if the
  run itself eats more additional headroom than the limit. Runs that produce no
  measurements at all are now recorded as *failed* instead of *done*, so the
  History list stops showing a green check for an aborted run.

# [0.5.471] - 2026-12-11

- **Benchmark Center target picker: running models get a green dot, stopped ones a
  muted dot** (in both the dropdown list and the trigger), and with no saved pick
  it now auto-selects the first *running* target instead of the first listed one.

# [0.5.470] - 2026-12-11

- **Fixed: dropdown pickers in the Benchmark Center, Basalt tuning and the Strata
  card options never collapsed** — picking an option or clicking away re-opened
  them instantly. They were wrapped in `<label>` elements, and a `<button>` is a
  labelable control: every click inside a label is re-forwarded to its control,
  so closing was immediately followed by a phantom trigger click. The wrappers are
  now plain divs, and CustomSelect itself stop-propagates trigger/option/scrim
  clicks so a future label wrap can't reintroduce the loop.

# [0.5.469] - 2026-12-11

- **Fixed: Benchmark Center and Basalt tuning dropdowns are now the themed
  CustomSelect everywhere** — the native `<select>` lists they shipped with render
  as a small browser-painted box (white-on-dark) with the model text crammed
  inside. Target, preset, profile (Auto-Tuning + Recommendations), history
  status/sort pickers and the Basalt option/bench pickers all use the same
  themed popover pickers as the rest of the Manager; the custom-preset quality-
  suite multi-select became themed toggle chips (native multi-select lists are
  the same problem, with no keyboard affordance).

# [0.5.468] - 2026-12-11

- **Merged PRs #8–#11 from anddom03** (Windows/Blackwell line): Basalt packs become
  normal service cards (`loaders/basalt.py`, port 8086, per-card config — and
  `.basalt` joins the media downloader's file extensions, which had a pack deleted
  after a full 34 GB download); Basalt install/start/stop/per-model tuning + bench on
  Windows (`basalt_tools.py`, `basalt-tuning.tsx`, ps1 installers); and media model
  downloads now print GB/%/speed/ETA every 5 s into the job log instead of looking
  frozen for whole multi-GB pulls.

### Added — Benchmark & Auto-Tuning Center
- **Benchmark Center button in the header.** It opens a ten-tab centre: Overview,
  Performance, Long Context, Multi-Agent, Coding & Quality, Memory & Stability,
  Auto-Tuning, Recommendations, Comparison and History. The new `benchcenter/` package
  and the blueprint at `/api/benchcenter/*` implement it. Details are in
  `docs/benchmark-center.md`.
- **Presets.** Quick, Standard, Deep and Custom, with a test count and time estimate
  shown before the run.
- **What is measured.** Prefill and decode are measured separately, from llama.cpp
  engine timings when available and otherwise estimated by the client, with the source
  recorded. Long-context tests use real populated prompts with needles and a final
  instruction. The suite also covers prefix-cache gain, concurrent agents with
  fairness, and versioned coding/tool/structured-output quality tests. Generated code
  runs only in a sandbox (AST whitelist, isolated subprocess, timeout).
- **Safety limits.** Tests stop on low free RAM or VRAM, swap growth, GPU temperature,
  or a time cap. Every failure gets one of twelve failure classes.
- **Auto-tuning.** A staged search (baseline → one parameter at a time → pairwise
  combinations → finalists → confirmation) that runs only after you allow controlled
  restarts. Only flags confirmed by the installed engine's `--help` are tuned. The
  original settings are restored at the end or when you cancel.
- **Recommendations.** Nine workload profiles with hard constraints, normalized scores,
  a Pareto front, confidence, trade-offs and a list of what was not measured.
- **Apply.** Preview, then *settings only*, *apply & restart* or *apply & validate*
  (with automatic rollback when validation fails). Every apply is recorded in an apply
  history, and any entry can be restored from it.
- **History and export.** History with search, favourites, tags, compare and JSON
  export with secrets removed. Earlier GuideLLM and basalt-bench results are listed
  read-only.
- **Reconnect and cancel.** Runs survive a closed browser, and the UI reattaches to
  live progress.
- **Tests.** `tests/test_benchcenter_core.py` and
  `tests/test_benchcenter_integration.py` run against a mock engine
  (`tests/bench_mock.py`). They start no real engine and download nothing.

# [0.5.467] - 2026-12-11

- **New: VCC on all profiles — one toggle, plus an install-time policy for new
  cards.** The Hermes Profiles card (installer section) now has a "VCC on all
  profiles" switch backed by `/api/hermes/profiles/vcc`: it sets
  `context.engine=vcc` on every live service/cloud profile in one pass (the VCC
  plugin itself is copied locally from an already-installed profile — no
  network), flips back to the built-in `compressor` on a second click, and
  reports per-profile failures honestly. When the policy is on it is stored in
  `platform.json` (`vcc_auto_engine`), and profiles created afterwards —
  service cards, cloud chat profiles — are seeded with VCC automatically at
  creation. Round-trip verified live: 5/6 profiles on, off, on again.
- **Getting Started popout brought up to the current feature surface:** the
  backend cheat sheet gained the two missing GGUF runners (llama.cpp, Ollama),
  step 1 mentions the new VCC-on-all toggle, step 6 names the other chat
  harnesses, and the tour gained Cloud Models, Tuning (Flags/Options arms +
  Defaults) and Web search (SearXNG) bullets; housekeeping now covers Settings
  / Update All / Backup & Restore / Unload all, and the language count is ten.
- **Fixed: `config/keys/` was not gitignored** — the unified per-card API keys
  directory (0.5.448) sat untracked inside the repo checkout where a
  `git add -A` could leak it. Now ignored.

# [0.5.466] - 2026-12-12

- **Fixed: cloud-endpoint chat profiles are no longer flagged as orphans, and
  removing a cloud endpoint now removes its Hermes profile.** Cloud cards live
  in cloud.json, not the service registry, so the orphan scan's live set
  (built from service cards only) could never claim the `cloud-<name>` profile
  a cloud card's Chat button creates — it read as an orphan the moment the
  first chat ran, inviting deletion of a live chat's history. The scan now also
  claims every endpoint's bound `hermes_profile` (endpoint count added to the
  scan cache key). Symmetrically, `/api/cloud/remove` mirrors card removal and
  deletes the bound profile, which held the provider API key in its .env plus
  all chat history — previously it leaked as a real orphan. Verified E2E:
  throwaway endpoint + profile reads live, removal purges the profile dir,
  orphan count returns to 0, existing endpoints untouched.

# [0.5.465] - 2026-12-12

- **Fixed: Add-service GGUF pickers no longer offer sidecar files as models.**
  `mmproj-*` vision projectors and `mtp-*` MTP/spec-decode heads (including
  suffix namings like `ZonUI-3B.mmproj-Q8_0.gguf` the old lmstudio-dir check
  missed) appeared alongside real models in the llama.cpp and LM Studio
  pickers; starting a server ON one is always broken. A shared
  `gguf_sidecar()` filter now hides them from every picker scan — the
  loaders' sibling auto-detection (Picture reading / Draft layer) and the
  Model Map inventory are untouched and still see them. Verified live:
  `/api/models` GGUF sources are sidecar-free, map inventory intact,
  `scripts/bake_arms_test.py` (perf-arm bake suite, now committed) green.

# [0.5.464] - 2026-12-11

- **Added: Flags/Options now show each vendor's default set pre-selected, ordered
  first, with a Defaults reset button.** With no selection made, a card shows the
  curated per-vendor baseline pre-selected (tagged `dflt`) and the start script
  bakes exactly that — the display and the bake are the same resolution, so what
  you see is what runs. The first toggle materializes the shown set; toggling
  back to the baseline collapses to implicit mode, so "everything back to normal"
  is one click — and the new Defaults button resets from anywhere. A new explicit
  engine-only row suppresses the baseline entirely (pure-engine benchmark state);
  'default' can no longer be combined with other arms (API rejects with 400).
  Verified end-to-end: unset bakes the vendor baseline (llama `--flash-attn on`,
  Ollama flash-attn env, vLLM `--watermark`), engine-only suppresses it, explicit
  picks stay exact, vendor-gated arms never leak; live perf-presets API exposes
  `defaults` and existing per-card selections are preserved.

# [0.5.463] - 2026-12-11

- **Fixed/Added: every Flags/Options arm re-verified against the installed
  engines; dead arm removed, five new arms added, vendor chips got hover
  text.** Audit method: vLLM arms checked against the actual venv's
  arg_utils/envs tables, llama.cpp arms against the local build's --help and
  ggml-cuda source, Ollama arms against the 0.40.22 binary's strings, LM
  Studio keys against the llmster binary and real per-model config files,
  Strata SET keys against the container's entrypoint/setup source.
  Ollama's multiuser-kv arm was dead (OLLAMA_MULTIUSER_CACHE no longer
  exists in the binary) and is gone. New verified arms: Ollama "iGPU
  support" (OLLAMA_IGPU_ENABLE, AMD/Intel), llama.cpp "Kernel PDL off"
  (GGML_CUDA_PDL, NVIDIA), vLLM "Arc W4A16 matmul"
  (VLLM_XPU_INC_WNA16_BACKEND, Intel) and "KV cache NVFP4" (NVIDIA),
  LM Studio "Unified KV cache on" (llm.load.useUnifiedKvCache). Strata's
  Intel vendor chip went partial -> yes (the engine takes --backend intel
  and ships a SYCL image family). Every vendor chip — installer cards and
  the per-service Flags/Options strip — now explains ✓/◐/✗ on hover in all
  ten languages. Baking and vendor gating proven by building real start
  scripts: on this AMD host the NVIDIA/Intel-only arms are correctly
  skipped and the selected envs/args land exactly.

# [0.5.462] - 2026-12-11

- **Fixed: Throughput card "Avg prefill" oscillated (1800 -> 1000 -> 800 ->
  1500).** The average was a 10-minute rolling window of fresh-tokens/TTFT
  whose cache-read correction was re-calibrated from whatever requests that
  window happened to hold. At ~96% prefix-cache hits a nearly-fresh request
  (the only thing that calibrates the fresh rate) is rare; when the last one
  aged out of the window the correction silently switched OFF and the number
  dropped to ~800 (cache-READ time divided into fresh tokens), and a new
  fresh request popped it back to ~1800. Both estimators (vLLM /metrics and
  strata monitor) now keep persistent calibration deques (median-filters
  mixed samples), solve the cache-read rate from cache-heavy requests, and
  report the cache-corrected rate over the CUMULATIVE counter mass since
  engine start (re-based if the engine restarts; strata also re-bases when
  the model reloads). The mass only grows, so the average converges; idle
  traffic holds the last value instead of decaying it.
  Verified against the engine's own lifetime totals: 745K fresh tokens /
  580s prompt time with ~100K tok/s conversation-cache reads -> ~1907
  tok/s true prefill; card reports ~1770-1900 and holds steady. Live/Min/
  Max rows are untouched per-request samples, so they still spread wide by
  design (a 450-token queued request really is 100 tok/s).

# [0.5.461] - 2026-12-11

- **Changed: Cloud Comparison prices a RATE, not the raw period totals.** A
  Day/Week/Month segmented toggle (persisted, default Month) sits between the
  row label and the provider dropdown. The quote is now the selected window's
  token rate — the card's own Since-Date averages — at list prices, with flat
  plan fees prorated by window/30 and the plan cap + local energy cost scaled
  to the same window. Previously a $20/mo flat plan was billed in full against
  a 7.7-day period (cap % and $/h were off by that ratio); now ChatGPT Plus
  reads $20.00/mo vs $7.6/mo local energy (2.6× local) and GPT-5 Mini scales
  cleanly $5.65 → $39.58 → $169.64. API-tier ratios are window-invariant by
  construction (both sides scale together) — the toggle changes the absolute
  figure to a directly comparable one.

# [0.5.460] - 2026-12-11

- **Fixed: Total card averages divided by generation time, not the Since Date span.** The card showed the `avg_*_per_active_*` figures — totals divided by time-in-use (the work-gated timer). With only ~26 h of generation across a 7.6-day period, "Avg per day" printed essentially the whole total (8.09M of 8.72M output), and week/month averaged the same way. The card now shows the backend's calendar-span averages (`avg_*_per_day/week/month`, computed since install/last reset, same basis as the "· N days" readout): same 8.72M output → 1.14M/day, 7.98M/week, 34.2M/month, which multiply together consistently. "Generation time" stays in the header as a reference readout, and the labels dropped the word "active" in all 10 languages ("Avg per day" etc.). Backend `/api/totals` untouched — the correct fields were already there.

# [0.5.459] - 2026-12-11

- **Changed: "Remove Service" moved off the cards into the header.** The per-card Remove button sat in the action row right beside Start/Stop — one stray click from deleting a card. It is now a single button next to "Add Service": it opens a dialog listing every installed card (name · port · running marker); pick one, and Remove asks the same window.confirm the old button used before calling `POST /api/service/<key>/remove`. Labels translated in all 10 languages (new `page.removeService` + `rs.*` keys; the confirm/success/failure strings were already translated). Verified end-to-end on a scratch build: header button present, no per-card Remove left, picker lists the four cards, Remove is disabled until a card is selected, and the confirm guard fires (nothing was actually removed).

# [0.5.458] - 2026-12-11

- **Added: Strata card flag "Experts from file (no RAM arena)"** — a Flags/Options arm that puts `--set mmap-experts=1` into `STRATA_SET` (verified through `strata launch --plan`: it lands in the run config's `extra` and becomes engine `--mmap-experts`). Chosen as the deliberate fallback after today's 0.1.73-HIP debugging: when the 46.8 GiB RAM expert arena FITS, the serve path stalls at slot-lending and the watchdog restarts forever; the only run that ever loaded was the accidental one where RAM was 1 GiB short and the engine fell back to the file tier (19 GiB page-locked complement, 91–95 % expert-cache hits, 0 decode file reads). The flag makes that fallback a per-card choice instead of luck. Enabled on the Qwen3.8-Flash-Next IQ3_S card; takes effect on its next Start (the live container was left alone).

# [0.5.457] - 2026-12-10

- **Unload all now force-purges stragglers (no reboot needed)** — graceful stop scripts don't reclaim everything: llama.cpp/vLLM children can outlive their wrapper, and engine containers keep tens of GB of shared-memory weight caches until the container itself stops. After the normal stop, `/api/stop_all` sweeps strictly per service card — each service's own `process_pattern` (same regex the status card uses) and its own `container_name`, same-UID kills only, never our own process tree or Hermes. Untracked containers (searxng) and unrelated processes are never touched. The toast reports processes/containers killed and GB of RAM freed; hovering the button explains that some backends cache weights until force-unloaded (first reload is slower after).

# [0.5.456] - 2026-12-10

- **Fixed: the Update Manager row still appeared in the AppImage window when AppRun ATTACHED it to a running installer backend on :9000** — the 0.5.455 gating asked the backend, and the installer backend truthfully said self-update works while the user was looking at the AppImage. Now the shell decides first: the AppImage pywebview bridge exposes `app_kind() === 'appimage'` and the frontend hides the row in any pywebview window, regardless of which backend answers. Browser/installer behavior unchanged (backend probe).

# [0.5.455] - 2026-12-10

- **Changed: the sidebar brand (logo + "LLM Manager") is now vertically centered against the Getting Started / Language button column** — one header row: brand left, both pills stacked flush-right, the pair centered against each other (measured 0 px mid-line offset).
- **Added: Settings → Appearance frontends now include Hermes Web UI, ComfyUI and the Media UIs.** Each gets a Tone dropdown (Follow Manager / Light / Dark) stored per frontend (`lm-fe-tone-<id>`), applied as a `?theme=` param when that UI opens — the same mechanism the Manager already used to carry its own dark/light.
- **Fixed: the Update Manager button had gone missing from the Settings dialog** (its row drifted out during the 0.5.451 declutter while the component import stayed) — restored between Restart and Appearance. New `/api/updater/mode` endpoint reports install type; on the AppImage (read-only squashfs, no git checkout) the whole Update row hides itself, since self-update can't work there (user, 2026-12-10).

# [0.5.454] - 2026-12-10

- **Changed: the Language pill sits tighter under the Getting Started button** (user: "squeeze them closer together") — visual gap ~10 px → 4 px (the header row is taller than the button, so the pill row now pulls up with `-mt-0.5` instead of a plain `mt-*`). Right edges stay aligned. Frontend-only.

# [0.5.453] - 2026-12-10

- **Changed: appearance styling is now a cascading picker inside Settings → Appearance.** One **Frontend** dropdown (Manager | Hermes — every frontend here that supports themes/colors), and once one is picked, a second dropdown below lists ALL its options: Manager → the six colour templates (with accent dots) + a Light/Dark/System mode dropdown; Hermes → every skin on the machine (the trigger shows the active skin with per-skin profile counts, 'Mixed' when profiles disagree). Replaces the two style pills (and fixes a pre-existing bug: the Appearance row had been duplicated in the dialog). New **Force all** row: Light/Dark buttons apply one tone across every themeable frontend at once — Manager mode set directly; Hermes switches every profile to a matching skin (`daylight` for light, `default` for dark; the two explicitly-light skins are the classifier) only when some profile disagrees. Built on the shared CustomSelect listbox; Hermes skins fetch lazily now (only once its frontend is selected). New i18n keys `theme.frontend`/`theme.forceAll` in all 10 locales. Note: the Hermes skin POST fans out per profile (~15 s for 6 profiles) — the spinner covers it. AppImage still held per user.

# [0.5.452] - 2026-12-10

- **Changed: the Language pill moved from the top bar into the sidebar, directly under the Getting Started pill** (user, 2026-12-10). Menu-coordinator behavior unchanged — opening it still closes the header popouts and the Settings dialog, and vice versa. AppImage intentionally NOT rebuilt for this one (user asked to hold); it rides along on the next AppImage build.

# [0.5.451] - 2026-12-10

- **Fixed: chat launcher rows (left sidebar) took 10-25 s to open a tab.** Every click re-synced the chat profile's Hermes settings by cold-starting the `hermes` CLI once per setting (5× `config set`) plus a key verify plus the webapp ticket — seven ~1.35 s Python starts per click (measured with cProfile). The sync now parses the profile's `config.yaml` in-process and shells out ONLY for values that actually differ; `model.api_key` (which `config set` keeps in Hermes's secret scope, not the file) is tracked with a small hash marker in the profile dir, so the stale-secret guard (`_verify_hermes_key_ref`) still runs — but only right after an actual key write. Steady state: one subprocess (the ~1.9 s one-use webapp ticket) instead of seven; first click after a key change pays one extra pair. Applies to all four profile paths (loader services, Strata, LiteLLM-gateway, cloud endpoints).

# [0.5.450] - 2026-12-10

- **Changed: top bar again — Language back out, Dashboard|Chat toggle gone.** The language button sits directly in the header (Settings keeps the two style pickers; its Appearance row no longer mentions language). The segmented Dashboard|Chat toggle next to the "Model Services" title is removed: chats launch as tabs — sidebar MODEL CHATS rows open the Hermes Webapp (in-app tab in the AppImage, browser tab otherwise) — so the inline chat pane had no reason to share the header. The `page.setAppearance`/`page.setAppearanceHint` strings were reworded across all 10 locales.

# [0.5.449] - 2026-12-10

- **Changed: the header declutter — one **Settings** button.** The Model Services top bar now shows only Update All, Alerts, Settings and Unload all. The Settings dialog gathers the Manager's own controls: **Restart backend** (was the sidebar footer button), **Manager Update** (was a top-bar button), **Manager Log** (was the small button under the sidebar icon — that button and the sidebar Restart are gone), **Backup & Restore**, the two style pickers + language (**Appearance & Language**), and the **Unload on quit** checkbox. Nothing was re-implemented — the dialog embeds the original components; popouts opened from it coordinate on their own menu channel so they never fight the parent dialog. The AppImage window's floating **Manager service: on/off** pill was removed (the `AppRun service [status|on|off]` switch remains for terminals).

# [0.5.448] - 2026-12-10

- **Fixed: chats on a card going silent with `HTTP 401: missing or wrong API key`.** Two faults stacked on the same card. (1) Each card's Strata/Radiance API key lived **next to the code** (`scripts/generated/<loader>_<card>.key`), so even with one shared config tree the AppImage and the installed Manager each still held their OWN key for the same card: the card in `services.json` said one thing, the start script cat'd the other tree's file, and the container came up demanding a key nobody was sending. Keys now live in the shared tree at `<config>/keys/<loader>_<card>.key` (`service_key_file()` in `loaders/base.py`), adopting the old per-tree file once, and the backend re-asserts every card's own stored key into that file at start — the card is the source of truth, because the clients already dial with it, so a leftover file can never outvote it. Regenerating a script (the card's `existing_key` is now passed in) likewise cannot mint or adopt a different key. (2) Hermes profiles bound `model.api_key` to `${HERMES_MODEL_API_KEY}`, but Hermes resolves such refs through a **cached secret scope**: the value it sent was one last seen in a request dump dated Dec 4 while the profile `.env` held the current key — and an unresolved ref is shipped verbatim as the bearer token, so every turn died on 401, which surfaced in the chat as "update your API key in Settings → Providers" when no key was wrong anywhere the user could see. Profiles now get the card's key **literally** — Strata, llama.cpp/vLLM/LM Studio, the LiteLLM gateway and the cloud-endpoint profiles alike — with the `.env` mirror still written (before the config, not after) for anything else that reads the profile, and `_verify_hermes_key_ref()` asks Hermes what the setting actually resolves to and re-writes the literal key when it isn't the card's.

# [0.5.447] - 2026-12-10

- **Fixed: the chat going silent when the AppImage and the installed Manager take turns on one machine.** Each kept its OWN `config/services.json` (config lived next to the code), so the same card could exist on different ports (8080 vs 8015), cards made on one were invisible to the other, and the Hermes profile created under one kept calling the other's dead port — retries, auto-recovery cycles, silence. Config is now ONE shared tree: `LLM_MANAGER_CONFIG_DIR` points every variant at `~/.local/share/llm-manager/config` (set by AppRun for the private stack and the `install-service` units, and by `setup.sh`-generated user units); plain repo/dev runs keep the historic next-to-code `config/` default. The tree seeds itself once (AppImage: from the old in-payload `app/config`; setup.sh: from the repo's `config/`) and no longer lives inside the rsync'd payload at all. Stack snapshots/restore handle a config tree outside the repo (members keep the stable `config/` archive prefix; restore writes them into `CONFIG_DIR`). Every Manager variant now reads the same `services.json`, so each card has exactly one Hermes profile, and the Strata profile re-binds model/port on every chat open — a stale profile self-heals instead of freezing a dead port forever.

# [0.5.446] - 2026-12-10

- **Added: in-window switch between the AppImage and an installed Manager.** When the AppImage finds Manager user-services on the machine (classic `vllm-manager-*` units or its own `install-service` units), the dashboard window shows a small floating pill, bottom-left: **Manager service: off/on**. Hovering pops an explanation of the swap: **on** = the installed services start at login and the AppImage attaches to them (they keep running when the window closes); **off** = nothing at login and the AppImage runs its own private Manager again. Clicking shells out to the new AppRun subcommand `service [status|on|off]` — one switch serves GUI and terminal alike. `on` retires the private stack **before** `enable --now` (the unit and the private backend would fight for the unit's backend port), reads the unit's own `Environment=PORT` so the attach probe finds it wherever it listens, and waits for `/api/totals` before restarting the frontend pointed at it. `off` disables the units and **waits for the service backend to exit** (its stop handler gets ~45 s for model unload) before rebinding — closing the `EADDRINUSE` race where the private backend tried to bind a still-held port and silently died. No pill at all when no services are installed.

# [0.5.445] - 2026-12-10

- **Added: SearXNG engine picker on the installer card.** A **Search engines** button opens a filterable checkbox list of every engine the image ships (~360): checked = enabled, gray = disabled, with category hints and a live enabled-count. Edits stage locally (Apply/Revert appear); **Apply** sends one `POST /api/installer/searxng/engines {updates:[{name,disabled}]}`, which merges the changes into `~/.llm-manager/searxng/settings.yml` as override entries — the image's own defaults stay untouched, so a SearXNG upgrade never loses your choices — then restarts the container **only if it was already running** (a stopped SearXNG picks the changes up at next start, nothing silently starts). `GET /api/installer/searxng/engines` reads effective state (defaults ⊕ overrides); the defaults come from the image's packaged `searx/settings.yml` via `docker exec` while running, and are cached host-side (`~/.llm-manager/searxng/engines_cache.json`) on first read so the list still works while the container is stopped. The container's entrypoint re-owns `/etc/searxng` to the image user (uid 977) at every start, which used to make host-side writes of settings.yml `PermissionError` — a recovery path (`docker exec -u 0 chown`, or a throwaway container when stopped) takes ownership back and retries the write. UI strings in all 10 languages.

# [0.5.444] - 2026-12-10

- **Added: OpenViking card Start/Stop toggle.** The OpenViking server and its embedding service boot as systemd **user** services with the session, so they kept answering on `:1934`/`:8091` even when you weren't doing AI work. The card now has a **Stop/Start** button (`POST /api/installer/openviking/toggle {action}` → `systemctl --user stop/start openviking-server openviking-embed`, ordered so the embedder stops last and starts first) plus an amber "Stopped" badge and note; Hermes degrades gracefully (no recall/capture) while stopped. Detection was decoupled from server health — the `~/.openviking/venv` install on disk (its dist-info mtime) is install evidence, `/health` probes are just the running state — because a stopped server used to make the whole card look uninstalled (`missing: server`). Like SearXNG, closing the Manager/AppImage never touches these services; the toggle is the switch.

# [0.5.443] - 2026-12-10

- **Added: SearXNG installer card** (Agents group). SearXNG is a self-hosted metasearch engine: one private search API on `127.0.0.1:8899` (JSON format, limiter off, bing/brave/yahoo enabled) that research agents — Local Research Agents, search MCP servers — query instead of scraping DuckDuckGo. Install pulls `searxng/searxng:latest`, writes `~/.llm-manager/searxng/settings.yml` (auto-injects a generated `secret_key` — the image refuses to start on the default — and normalizes settings-dir ownership so the container's uid 1002 and the host user can both write it), and runs the container with `--restart unless-stopped`, loopback-only port binding. The card shows Running/Stopped, has a **Start/Stop toggle**, Uninstall, and its own log viewer; because the container lives under the Docker daemon it **keeps running after the Manager/AppImage closes** — the card's toggle is the switch. Full status in `/api/installer/status` → `searxng: {installed, running, api_ok, docker, port, container, dir}`; endpoints `POST /api/installer/searxng`, `POST /api/installer/searxng/toggle {action}`, uninstall via the shared `/api/installer/uninstall (kind: searxng)`. Titles/descriptions in all 10 languages; appears in the card-visibility picker.

# [0.5.442] - 2026-12-10

- **Changed: closing the AppImage (or any Manager stop) no longer unloads your models.** Models cost minutes to load and run detached; evicting them because the control panel closed surprised users, and the behavior differed between the AppImage (unload) and the classic install (survive). Now both leave models running until you explicitly unload: the dashboard **Unload all** button, `AppImage stop --all`, or `POST /api/stop_all`. A new **"Unload on quit"** checkbox next to Unload-all restores the old closed-system behavior durably (dashboard setting `child_care_on_stop`); `LLM_MANAGER_CHILD_CARE=1/0` overrides it for scripts.

# [0.5.441] - 2026-12-10

- **Fixed (root cause): Copy anywhere in the AppImage window — including web tabs.** QtWebEngine gates `navigator.clipboard.writeText` behind the *clipboard-sanitized-write* permission, which it never answers: a page-side write was denied (NotAllowedError) or hung. The window now auto-grants that permission via Qt 6.8+ `QWebEnginePermission` (`permissionRequested`) on **every** view — dashboard and web tabs alike — so any embedded page's native Copy buttons work with no page-side code. Note Blink rejects `writeText` without a user activation, so no-gesture calls still reject by design. Also detached pywebview's legacy `featurePermissionRequested` handler, which crashed the window (TypeError → PyQt abort) the moment any permission request fired.

# [0.5.440] - 2026-12-10

- **Fixed (take 2): Copy buttons in the AppImage window.** Live testing on the shipped engine showed QtWebEngine denies BOTH page-side clipboard APIs — `navigator.clipboard.writeText` rejects (NotAllowedError) or hangs forever, and `execCommand('copy')` returns false. The window now exposes a native clipboard bridge (`gui.py` js_api `copy_text` → `QApplication.clipboard()` on the main thread) and `copyText()` prefers it inside the window. The web path keeps a timeout race so a hung `writeText` can never wedge a button.

# [0.5.439] - 2026-12-10

- **Fixed: Copy buttons in the AppImage window** — QtWebEngine denies `navigator.clipboard.writeText`, so the installer-log Copy and the CPU-power command copy silently did nothing (the CPU one even showed "Copied"). A shared `copyText()` helper now falls back to the legacy copy command, which QtWebEngine allows; the "Copied" feedback only appears when the text actually landed.

# [0.5.438] - 2026-12-10
- **Alerts history now clears.** The alerts dialog got a **Clear** button
  (POST `/api/alerts` with `clear_history: true`), and alerts older than
  7 days age out of the history on their own. Before, the in-memory history
  only shrank when the backend restarted or the 30-entry cap pushed entries
  out — since the web dashboard and the AppImage window attach to the same
  backend, restarting either UI kept showing the same old alerts with no
  way to dismiss them.

# [0.5.437] - 2026-12-10
- **New language: Hindi (हिन्दी)** — a complete 938-key dictionary in
  `frontend/lib/i18n.tsx` (every UI string, dialogs, tooltips and installer
  copy included). The language picker takes a 10th entry; keys missing from
  any locale still fall back to English, so coverage gaps never blank the UI.

# [0.5.436] - 2026-12-10
- Perf (AppImage window): the GUI now runs on **persistent WebEngine
  profiles**. Before, pywebview defaulted to private mode and every tab
  used Qt WebEngine's off-the-record profile — no disk cache at all, so
  every launch and every chat-tab open re-fetched and re-parsed the whole
  Next.js bundle. HTTP cache, cookies and localStorage now live under
  `$HOME_DIR/webcache/{main,tabs}`. Also passes
  `--enable-gpu-rasterization --enable-zero-copy` to Chromium (the window
  already renders through ANGLE on the GPU — verified `ANGLE (AMD Radeon
  RX 9070, gfx1201)` — these cut raster CPU on repaints; forcing ANGLE's
  Vulkan backend was tested and crashes on RDNA4, so it stays default).

# [0.5.435] - 2026-12-10

# Fixed
- **Upgrading an AppImage now actually takes effect on the next start.**
  `start` used to reuse the still-running frontend after syncing a new
  payload, but Next proxies the static manifest frozen when the process
  spawned — so the browser kept loading the PREVIOUS build's JS (new chunks
  404'd, old UI persisted, e.g. chat tabs still titled 'Chat'). AppRun now
  detects a just-synced payload and restarts its own stack (an attached
  external Manager is left alone).

# [0.5.434] - 2026-12-10

# Changed
- **In-app chat tabs are named after their engine.** The sidebar Chat row
  opened a tab titled 'Chat' and the dashboard Chat tab's Web UI button one
  titled 'Hermes Web UI'. Both now pass the engine label the row already
  shows — Strata, LM Studio, llama.cpp, vLLM... — so every chat tab says
  which engine it talks to (media tabs already did: ComfyUI, Radiance...).
  The cloud card's chat button titles its tab with the selected endpoint's
  display name instead of 'Chat'. The loader→display-name map is now ONE
  shared module (lib/engine-label.ts); the sidebar and the service picker
  each kept a private copy before.
- **One chat tab per engine.** gui.py keyed webui tabs by host only, so all
  Hermes webapp profiles shared the single :9120 tab — clicking LM Studio
  after Strata just refocused Strata. Hermes launch links carry their profile
  in the fragment, and the profile is the engine binding, so the tab key is
  now host+profile: each engine gets its own titled, live tab, and
  re-clicking the same engine still re-focuses instead of reloading.

# [0.5.433] - 2026-12-10

# Changed
- **AppImage tab bar blends with the page.** The Qt tab strip used to be a
  boxed, lighter-grey band that clashed with the dashboard. It now paints
  the dashboard's own canvas colour (widget-level palette + QSS, since
  QSS alone is a no-op on subclassed QWidgets) and the tabs are pills:
  transparent when unselected, a soft raised fill plus a dashboard-blue
  accent underline when selected, subtle hover, and no Fusion baseline
  under the bar. Both light and dark variants mirror globals.css tokens.
- **Qt chrome follows the dashboard theme live.** New `set_theme(dark|
  light)` pywebview-bridge call: the frontend pushes its theme on boot and
  whenever you toggle it (also re-sent on `pywebviewready` to survive
  bridge-timing races). The app palette, context menus, tooltips and
  QtWebEngine native popups restyle with it — previously they were pinned
  dark regardless.

# [0.5.432] - 2026-12-09

# Fixed
- **Web UI tabs follow the dashboard theme.** The frontend now tags every
  opened UI's URL with `theme=dark|light` (inside webapp launch links'
  query fragment, or as a plain param for service URLs like ComfyUI), and
  Qt tab views paint the dashboard's dark canvas pre-paint — no white
  flash. Reaching the WebUI itself needed more: QtWebEngine always reports
  `prefers-color-scheme: light`, and the WebUI derives its theme from
  `matchMedia`, so tabs opened from a dark dashboard stayed white. gui.py
  now injects a DocumentCreation script into dark-opened tabs that spoofs
  the scheme (and pre-applies `.dark`) before any page JS runs. Verified
  end to end over CDP: dashboard dark -> Web UI tab `cls=dark`,
  `bg rgb(13,17,23)` (the webui's own dark canvas, not a forced recolor).

# [0.5.430] - 2026-12-09
- **AppImage GUI diagnostics**: every `[gui]` line (tab bar installed?
  tabify failed? which open path ran?) now also lands in
  `~/.local/share/llm-manager/logs/gui.log` — from a desktop-launch there is
  no terminal, and pop-out reports need to show what the window actually did.
  The self-test hook now drives the REAL surface a button uses
  (`window.pywebview.api.open_webui` via evaluate_js), not the launcher
  directly, so bridge-injection failures can no longer hide.
- Note: `AppRun gui` runs the payload's gui.py from
  `~/.local/share/llm-manager/app/`, synced by the stamp check on every
  launch — a window opened from a pre-tabs payload keeps pop-out behaviour
  until the AppImage is relaunched after the sync (0.5.429 reports).
  **Fixed**: `do_gui` now always calls `sync_payload` — when a Manager was
  already serving, `do_start` (the only other sync point on that path) was
  skipped, so the window ran the PREVIOUS version's gui.py forever. This is
  why 0.5.429's tabs "still popped out" while attached to a running service.

# [0.5.429] - 2026-12-09
- **AppImage: in-window tabs instead of pop-out windows.** Every open-UI
  button (Chat → Web UI, ComfyUI, service UIs) now opens a real Qt tab at
  the top of the AppImage window instead of a separate window: tab 0 is
  the permanent, non-closable Manager dashboard; web tabs are closable,
  one per host, and switching keeps their sessions alive (hidden QtWebEngine
  views stay loaded). This replaces the extra-window fallback from 0.5.428
  inside the AppImage; in a plain browser the buttons still open new tabs.
  The Hermes webapp cannot be embedded as an in-page iframe (it serves
  frame-ancestors 'none'), so the tabs are native Qt views, not iframes.
  Falls back to the old extra-window behavior if the tab bar cannot be
  installed. Fixed on the way: the QApplication created for native-popup
  styling was garbage-collected, killing its thread event dispatcher (and
  with it any QTimer from the page bridge) — it is now kept referenced.

# [0.5.428] - 2026-12-09
- **Chat tab → Hermes Web UI button.** A "Web UI" button next to the model
  picker mints a sign-in link for the Hermes Web UI bound to the selected
  card's profile (/api/hermes/webapp-link?service= or ?cloud=) and opens it.
  That web UI carries full conversation tracking — every Hermes session for
  the profile, grouped by profile, resumable (including Chat-tab agent
  sessions, which appear as lmgr-*). In a browser it opens a new tab; inside
  the AppImage it opens as an extra window of the app (same bridge as every
  other open-UI button).

# [0.5.427] - 2026-12-09
- **Chat tab service chats now run through the Hermes agent.** A service card
  whose chat harness is Hermes (the default) routes Chat-tab messages through
  that card's bound Hermes profile: memory (OpenViking when configured),
  skills and tools — instead of the bare engine, which honestly has none.
  The profile is bound to the card's endpoint, so the loaded model still
  answers. Conversation continuity via named Hermes sessions (--continue
  lmgr-<conv-id>): only the newest message travels per turn. agent:false in
  the request body still gets the raw engine proxy; cloud and non-Hermes
  harnesses are unchanged (raw). Turns are capped at 400s.

# [0.5.426] - 2026-12-09
- Chat model picker is now a proper control: 36px trigger, 13px text, wide
  dropdown (340px min) with roomy option rows (CustomSelect gains
  itemClassName).
- Chat auto-selects: opening the tab with no conversation creates one on
  the first available target — running services rank above cloud, so the
  loaded model wins. If a conversation's target vanishes (service stopped,
  endpoint removed), it retargets to what IS loaded instead of dead-ending.

# [0.5.425] - 2026-12-09
- AppImage **auto-attaches**: if an installed Manager is already serving
  (default probe :9000, list: MANAGER_PROBE_PORTS), the portable app proxies
  to it instead of starting its own empty backend; with none running it owns
  its own backend and unloads it on exit, as before. ports.env API_URL still
  overrides: another URL, or this instance's own port to force standalone.
  `ports` keeps an explicit API_URL; service install forces its own backend.
- Fixed: is_up() called a never-defined running_pids, so every GUI run
  believed it had started the stack — and stopped a running one on window
  close. do_start now reports STARTED and only the GUI-started stack is
  stopped with the window. stop says "attached Manager left running"
  instead of claiming it unloaded the attached Manager's models.

# [0.5.424] - 2026-12-09
- AppImage attach mode reports the truth: `start` prints the attached
  API_URL instead of the private port, and `status` no longer claims
  "backend: stopped" when attached (its pid check was also broken —
  `$1` in a loop resolved to no pidfile, so it never saw a live backend).

# [0.5.423] - 2026-12-09
- Chat is no longer blocked when the portable app and the installed Manager
  coexist: the origin wall now accepts **any loopback dashboard port**
  (:3000, :3100, ...). DNS rebinding stays blocked by the Host wall; the
  token wall is unchanged. Non-loopback origins must still match the
  dashboard port exactly.
- The AppImage can attach to an already-running Manager instead of serving
  an empty private one: write `API_URL=http://127.0.0.1:9000` into
  `~/.local/share/llm-manager/ports.env` and the portable frontend proxies
  to that backend, skipping its own (one source of truth for services).

# [0.5.422] - 2026-12-09
- AppImage Chat/API fix (real cause of 0.5.421's attempt): Next standalone
  **never** re-evaluates next.config at startup — `/api` rewrites are frozen
  in `routes-manifest.json` at build time (default `localhost:9000`), so the
  AppImage dashboard proxied every API call to a foreign :9000 backend
  ("Chat: blocked"). AppRun now repoints the manifest at the AppImage's own
  backend port on every launch.
- AppImage frontend packaging fix: the Next **standalone** server re-evaluates
  `next.config.ts` at startup only when the file sits beside `server.js` — the
  build script now copies it into `.next/standalone/`. Before this, the `/api`
  rewrite was frozen at BUILD time to `http://localhost:9000`, so an AppImage
  dashboard proxied every API call to whatever foreign backend held port 9000
  (hitting the dashboard Origin wall -> "Chat: blocked"), never reaching the
  AppImage's own backend on its port.

# [0.5.420] - 2026-12-09

## Added
- **In-app web UI windows (AppImage GUI).** Every "open UI" action — ComfyUI,
  Radiance, Paiton backends, running service rows in the sidebar, Hermes chat
  webapps and the Hermes Web UI button — now opens the page as an EXTRA
  WINDOW OF THE APP instead of deferring to an external browser. The GUI
  exposes a js_api bridge (`open_webui`); the frontend helper routes through
  it when present and behaves exactly as before in a real browser. Only
  loopback (or the dashboard's own host) may be opened; remote and
  `javascript:` targets are refused.
  - Qt ordering trap found during testing: `QtWebEngineWidgets` must be
    imported BEFORE any QCoreApplication exists — gui.py now imports it at
    module level (the styling path creates the QApplication first, which
    made a late import raise and silently downgrade the bridge).
  - js_api calls arrive on pywebview's HTTP thread; window creation is
    marshalled to the Qt main thread with a queued-connection invoke
    (same worker-thread trap as the v0.5.417 popup fix).

# [0.5.419] - 2026-12-09
### Fixed — AppImage GUI locked out of its own API ("Browser origin is not the Manager dashboard")
- The security gate hardcoded the dashboard port as 3000, but the AppImage
  serves on 3100 — so the GUI window's own Origin header failed the wall and
  chats (and any browser-Origin call) got 403. The gate (origin, host, CORS)
  now uses the dashboard port this instance actually runs (`LLM_MANAGER_DASHBOARD_PORT`,
  set by the AppImage launcher/units; production stays 3000).
- Verified: GUI origin now passes (200), foreign hosts and wrong ports still
  rejected (403), CLI calls unaffected.

# [0.5.418] - 2026-12-09
### Fixed — every dropdown is now themed, everywhere
- **All native `<select>` elements replaced with a shared `CustomSelect`**
  (22 across service detail, add-service dialog, installer, cloud card, chat
  tab, charts): native option popups are painted by the browser itself —
  white box, tiny text — in both Chrome and the AppImage's QtWebEngine, no
  matter what CSS says. CustomSelect is the themed listbox pattern the
  installer log picker already proved: themed popover, proper-size items,
  disabled/grouped options, keyboard Escape.
- Also: `color-scheme: dark|light` now declared per theme (darkens native
  scrollbars/date/number controls too), and the AppImage GUI installs a dark
  Qt palette + stylesheet for real Qt chrome (context menus).

## [0.5.417] - 2026-12-09
### Fixed — the dropdown styling now actually applies
- The v0.5.416 fix was a silent no-op: pywebview runs its startup callback on
  a **worker thread**, and Qt calls (or QTimers) started there never run.
  `_style_qt_chrome()` now runs on the **main thread** before the window is
  created — pywebview's Qt backend reuses the existing `QApplication`, so the
  Fusion style + dark QSS are in place before any popup can appear.
- Verified headlessly: the shipped QSS rendered a 274×172 dark menu
  (background exactly #26262e) with light readable items, grayed disabled
  rows, separators and a submenu arrow, using the AppImage's own Qt engine.

## [0.5.416] - 2026-12-09
### Fixed — readable dropdowns inside the AppImage window
- QtWebEngine renders `<select>` popups, right-click menus and tooltips with
  **Qt widgets, not page CSS** — so the dashboard's theme never reached them
  and pickers (GPU selectors, installer lists…) appeared as tiny text in a
  black box on a white frame. The window now applies an app-wide Qt
  stylesheet at startup (Fusion style, dark menus, comfortable 14px items):
  one fix covers every native popup in the app. HTML dropdowns (Radix) were
  never affected.

## [0.5.415] - 2026-12-09
### Added — a Chat tab: chat inside the dashboard itself
- **Dashboard | Chat tabs at the top of the page.** The Chat tab talks to
  running model services and saved cloud endpoints through a new backend
  proxy (`POST /api/chat`): pick a target, type, get an answer — in the
  same window. In the AppImage that makes chatting fully self-contained:
  no harness, no second browser tab, the API key never reaches the browser.
  Conversations persist in the browser's local storage.
- **Model ids resolve from the engine** (`/v1/models`) when a card's
  display name differs from the id the engine actually serves
  ("Qwen3.8-Flash-Next IQ3_S" vs `qwen3.8-flash-next-iq3_s`) — the
  mismatch used to be an un-actionable 404.
- Chat requests go through the shim-aware port (`_service_api_port`) like
  every other chat path, so the Throughput card counts Chat-tab tokens too.

## [0.5.414] - 2026-12-09
### Changed — the AppImage is a self-contained system: own ports, owns its models
- **Default ports are now 9100 (API) / 3100 (dashboard)** for the AppImage, so
  it can run side by side with a classic 9000/3000 install out of the box —
  no clash, no setup. `ports <bp> <fp>` still overrides.
- **When the AppImage's Manager dies, its models die with it**: stopping it
  (window close, `stop`, `systemctl stop`) unloads every model service,
  docker container and venv process it manages before exiting. The classic
  install keeps its long-standing behavior (models survive a backend
  restart/upgrade); the AppImage opts in via `LLM_MANAGER_CHILD_CARE=1`.
- `stop` now waits for the unload to finish and reports it
  ("model services and containers unloaded"); systemd gives the backend a
  45s budget (`TimeoutStopSec`) so docker stop scripts finish first.

## [0.5.413] - 2026-12-09
### Added — the AppImage is its own installer (first-launch question)
- The first desktop launch asks **once**: *install as services* (starts at
  login, identical to the repo install), *menu + autostart* (app-menu icon +
  window at login, stays portable — points at the AppImage file itself), or
  *just run*. No repo, no `build_appimage.sh`, nothing else to download.
- Headless launches are never interrupted; `LLM_MANAGER_FIRST_RUN=run|autostart|service`
  answers for scripts/CI. The question appears after the one-time engine
  download, only on a real desktop session.

## [0.5.412] - 2026-12-09
### Changed — the AppImage now defaults to the window app
- Bare `./LLM-Manager-x86_64.AppImage` opens the dashboard **window** when a
  desktop session exists; on a headless machine it starts in the background
  exactly as before (message says so).
- `start` still means headless on purpose; `gui` always forces the window.
- If the window can't open (missing libraries), the Manager now **stays
  running** and prints the browser URL, instead of being stopped.

## [0.5.411] - 2026-12-09
### Added — `gui` command: the dashboard in a native window
- `./LLM-Manager-x86_64.AppImage gui` opens the existing dashboard in a real
  OS window (pywebview + Qt WebEngine) — the actual UI, not a second
  implementation, so every feature and language always matches.
- The window engine downloads once on first use into the data home
  (~130 MB); the base AppImage stays lean. If it can't install, the web UI
  keeps working normally.
- Closing the window stops the Manager **only if `gui` started it**; if it was
  already running (service or `start`), closing the window just closes it.
- Double-clicking the AppImage now opens this window.

## [0.5.410] - 2026-12-09
### Added — `ports` command for the AppImage
- `./LLM-Manager-x86_64.AppImage ports <backend> <frontend>` saves a permanent
  port pair (e.g. `ports 9100 3100`) in the data home, so the AppImage can run
  **alongside** the service install instead of clashing on 9000/3000. Real
  env vars (`PORT`/`FPORT`) still override saved values.

## [0.5.409] - 2026-12-09
### Added — AppImage packaging (one portable file)
- **`scripts/build_appimage.sh`** builds `dist/LLM-Manager-x86_64.AppImage`: the
  bundle carries its own relocatable CPython (pinned deps installed as
  manylinux wheels) and Node LTS binary, so it runs on any x86_64 Linux with no
  Python/Node install at all. The payload is `git archive HEAD` — machine-local
  config never ships — and GPU/backend detection stays runtime, nothing
  hardware-specific is baked in.
- **`scripts/appimage/AppRun`** — first run mirrors the read-only payload to
  `~/.local/share/llm-manager` (config + logs live there and survive AppImage
  upgrades), then runs the same backend+frontend pair the systemd units run.
  Commands: `start | stop | status | logs | install-service | uninstall-service`
  (ports via `PORT`/`FPORT`). `install-service` converts to boot-starting
  user services, exactly like `setup.sh` does.
- Verified end-to-end in an isolated data home on alternate ports: start →
  dashboard + API 200 (direct and via the frontend proxy) → idempotent
  re-start → clean stop with model services left untouched.

## [0.5.408] - 2026-12-09
### Fixed — the dashboard hitched at boot while the VPN was still down
- **Cloud probing is now opt-in.** Opening the dashboard used to auto-probe
saved Cloud endpoints (the card's mount effect fired a health check at once).
The probe's `urlopen` timeout covers connect + read but NOT the DNS lookup,
so with the VPN not up yet the provider lookup (e.g. Google) pinned a web
worker far past the timeout and the whole page crawled. The Cloud card now
shows a gray `not checked` dot until you hit the new **Connect** button, the
header refresh, add an endpoint, or Launch chat (backend pre-flight) —
nothing contacts a cloud provider at boot or while polling.
- **Backend probes are hard-bounded** (`CLOUD_PROBE_TIMEOUT` = 8 s): the
request runs on a bounded daemon thread, so even a hung resolver answers
`timed out — network/DNS unresponsive (VPN not up yet?)` in 8 s. In-flight
probes dedupe per endpoint (button-mashing can't stack hung threads).
- Regression tests: lazy list (routes work with probing exploded), bounded
timeout against a hung provider, in-flight dedupe (`tests/test_cloud.py`).

## [0.5.407] - 2026-12-09
### Fixed — every uninstaller audited against its own installer; four leaks closed
- **Strata could never uninstall** (same bug class as the earlier radiance
`name=radiance-` filter): the container filter was `name=strata-` but service
containers are `strata_<slug>` (underscore). Containers survived, pinned the
image so `rmi` silently failed, and the card kept showing Installed. Fixed,
and the per-service `strata-data-*` volumes — which nothing ever removed —
are now swept too. The uninstall log now names the kept model packs
(`~/Documents/Strata`, policy: model data is never auto-deleted).
- **Guidellm's Update/Uninstall buttons always 400'd** — the job branches
existed but both route whitelists omitted the kind.
- **LM Studio uninstall left its metrics collector running**: install enables
`lmstudio-metrics-collector.service`; uninstall now disables + removes the
unit and the `~/.lmstudio/mcp.json` bridge it writes. Intel uninstall now
removes the `~/.livebench` checkout+venv (~1 GB); Paiton now removes the
`~/.cache/paiton-*` weight caches install downloads outside the repo.
- **Added: Hermes VCC uninstall** — install left two artifacts (the
`hermes-vcc-engine` plugin + `context.engine=vcc`) and nothing reversed them.
`POST /api/installer/uninstall {kind:'vcc'}` → engine back to `compressor`,
plugin removed, profile/session data untouched.
- Seven new tests in `tests/test_uninstall_completeness.py` pin each fix
(bare-substring container filters, volume sweeps, route whitelists).

## [0.5.406] - 2026-12-09
### Fixed — uninstalled engines lingered; dashboard polls were slow
- **Radiance/Paiton vanished everywhere after uninstall — except two
spots**: the sidebar Media chats rows and the media card's engine dropdown
were built from static catalogs, not install state. `/api/media/status` now
reports `radiance.installed` / `paiton_installed` (container presence counts
— a stale-but-up container still shows a Stop), and both UI spots gate on it.
A saved engine choice that points at a removed engine now falls back to
ComfyUI instead of showing a phantom card.
- **Frontend slowness**: `litellm --version` cold-starts ~6s (it imports the
world) and ran on every installer-status recompute (30s TTL + every job
end). The parsed version is now memoized by launcher path+mtime — cold
recompute dropped ~8.7s → ~2.1s; failed probes are never cached.
- Two new tests pin the media-status installed flags (uninstalled=false,
running=true).

## [0.5.405] - 2026-12-09
### Added — ComfyUI can start on both cards
- **The media card's GPU picker now offers "Both cards · split per node"
for ComfyUI** (the two-GPU start was Radiance's tensor-parallel only).
`POST /api/comfyui/start` takes `{"gpu": [0, 1]}` — both cards become
visible to one ComfyUI process (HIP/CUDA_VISIBLE_DEVICES list), the
lowest index is the primary device, and nodes with a **device input**
(ComfyUI-GGUF loaders, MultiGPU-style packs — the GGUF one is installed
here) pin a workflow's sections to either card. That's how a workflow
spreads over both cards when one card's VRAM is not enough.
- **No `--multi-gpu` flag is passed, deliberately**: ComfyUI core has no
such argument and its argparse dies on unknown flags (checked against the
Dec-08 install) — device visibility alone enables the split.
- New tests pin the list handling, the env list, and the no-extra-flag
rule; the old single-int body is unchanged.

## [0.5.404] - 2026-12-09
### Fixed
- **Model Map double-counted one model as ~161 GB.** The store→disk name
  matcher split `IQ3_S` into `iq3`+`s` and `IQ3_XXS` into `iq3`+`xxs`, so
  the quant guard ('iq3' == 'iq3') let the *un-downloaded* IQ3_XXS catalog
  row claim the IQ3_S file (its catalog row is listed first). The map then
  showed a bogus managed row AND an orphan file row for the same 78 GB.
  Quant labels now merge into one token (`iq3s`/`iq3xxs`/`q4km`) before
  matching, so variants can never claim each other's files; the merged row
  reports the scanner's GiB size, so every row uses one unit. The matcher
  ladder (A-D) was extracted from the route into `_mm_match` — it was
  untestable nested in the view — with a regression test that replays the
  live catalog order (tests/test_model_map_match.py).

## [2026-12-09]

### Fixed — Radiance uninstall never actually uninstalled
- **Two independent bugs, one symptom (the card stayed "Installed" forever).**
  (1) The installer's Uninstall removed nothing for docker-kind backends:
  `_MEDIA_KINDS` only listed 'apptainer', so Radiance (kind docker) fell
  through the uninstaller doing nothing at all. (2) `uninstall_radiance()`
  filtered containers with `name=radiance-` (dash) while the real names are
  `radiance_<model>` (underscore) — it matched nothing, so the leftover
  container pinned the image and the card kept detecting as installed.
  Detection and uninstall now filter plain `name=radiance`, the sweep covers
  every `stilldeadcode/*radiance*` image repo by repository (so digest
  copies and the legacy `vllm-radiance` image old containers ran from are
  removed too) plus `radiance*` volumes, and the message reports what went
  and where the kept model weights live. Verified live: real
  container+image swept, `docker ps -a | grep -ci radiance` → 0,
  re-detect → not installed.
- **"Uninstalled: <date>" now available on every backend/frontend card** —
  media/gateway kinds (LocalAI, LiteLLM, InvokeAI, WAN-P, Fugue, ACE-Step,
  DiffRhythm, MusicGPT, SGLang, TensorRT-LLM, KoboldCpp, llamafile, Basalt)
  were missing from the last-log kind list, so their cards could never show
  the note even though their uninstalls wrote logs.

### Fixed — installer UI freshness
- **Cards now say "Uninstalled: <date>" after a removal** — Paiton, Radiance and
  Strata uninstalls wrote no uninstall log, so their date line kept showing the
  old "Installed: <date>" forever. Those uninstalls now write an
  `uninstall_<kind>` log (also listed under the Logs button), their log patterns
  match it, and the endpoints clear the cached status snapshot so the
  Installed/Not-installed badge and the date line both change with no reload.
- **Installed/Not-installed badges flip the moment an install/uninstall/update
  finishes** — no more page reload waiting for the next status poll. Every
  installer job completion (including jobs lost to a backend restart), the
  Radiance uninstall and the Paiton uninstall now trigger an immediate
  re-detection of installer status.

### Fixed — uninstall completeness (Paiton / Radiance)
- **Paiton uninstall now wipes everything.** It removed only containers and
  left a 40 GB plugin image, `paiton-*` cache volumes and the 37 GB repo
  clone (whose `model-cache/` holds multi-GB downloaded weights) behind on
  real machines. The uninstall now goes: containers → every image tag and
  digest-pinned copy of the plugin family (rmi by id, `-q`) → cache volumes
  → the repo clone itself. Pass `remove_repo: false` to the uninstall API to
  keep the repo/weights; the confirm dialog (all 9 languages) now states
  exactly what is about to be deleted.
- **Radiance uninstall also removes the Docker image and radiance-\*
  volumes** — previously containers only, leaving `stilldeadcode/radiance`
  behind. Downloaded models are still kept (user data, unchanged policy).
- README uninstall section: a **Paiton** line was missing entirely; the
  Radiance line claimed the image was kept (it now isn't). Both corrected.
- New suite `tests/test_uninstall_completeness.py`: static-source assertions
  that these uninstallers keep their rm/rmi/volume-rm/rmtree steps, and that
  repo deletion stays guarded on the directory actually being a Paiton
  checkout.

### Added — LiteLLM gateway: one OpenAI URL for the whole stack
- New **LiteLLM Gateway** media backend (Backend Installers → Install, proxy
  on `:4000`). The Manager **generates its routing table from its own state**
  right before every start: each *running* service card becomes a model
  `svc-<key>` (the exact served id probed live at `/v1/models`) and every
  saved **Cloud endpoint** becomes `cloud-<id>` wired as its **fallback
  chain** — chat keeps working on the GPU and only pays cloud APIs when the
  local model actually fails. `POST /api/litellm/router` regenerates (and by
  default bounces) the proxy after you change the cast.
- The generated `~/litellm/config.yaml` embeds cloud keys, so it is written
  `0600`, gets a generated **master key** (`~/litellm/manager.key`), and the
  proxy is pinned to `127.0.0.1` — without those it would be an open relay
  for every API key it fronts.
- **LiteLLM Gateway as a chat harness**: picking it in a card's Chat-with
  dropdown chats *through* the gateway — a dedicated `gw_<service>` Hermes
  profile points at `:4000/v1` with model `svc-<key>`, so that chat gets
  local-first + cloud-fallback routing for free (the card's engine is
  pre-flight checked first, since the gateway route only exists while the
  service runs).
- The gateway also speaks **`/v1/messages` (Anthropic) and `/v1/responses`**
  in front of any local card — verified live, including thinking blocks —
  so Claude-Code-style clients can be aimed at a local model by changing
  nothing but the base URL and key.

### Fixed — Backend Installers picker hijacked the LiteLLM search
Typing "LiteLLM" in the Backend Installers picker opened the **llamafile**
card instead: `litellm` was missing from the frontend's installer-group and
media-slug lists, so the entry never appeared and the fuzzy matcher picked the
closest real thing. Now `LiteLLM Gateway (llm)` is its own entry and its card
opens (verified in-browser).

### Added — OpenViking memory inside LocalAI chats
- The Manager now registers the **OpenViking MCP connector** with the LocalAI
  chat app (`/api/chats/mcp-connectors`, endpoint + API key resolved from
  `~/.openviking/ovcli.conf`) and attaches it to each manager-linked proxy
  model, so chats in LocalAI's UI can search/read the same viking memory
  Hermes uses. Verified live: a proxy-model chat called
  `openviking__grep`/`search` nine times and pulled real matches out of
  `viking://user/j/...`. The connector is created once and reused; if
  OpenViking isn't installed the step is skipped silently.
- Proxy model configs now declare `known_usecases: [chat, llm]` and
  `features.functions` — without them the 5.x chat app keeps remote proxy
  models out of its model picker ("No chat model"), since its capabilities
  endpoint only lists backend-inferred flags and cloud-proxy infers none.

### Added — LocalAI as a chat frontend for any service card
- Picking **LocalAI** in a service or cloud card's Chat-with dropdown makes
  LocalAI's own web UI (and its `/v1` API) a frontend for that endpoint: the
  Manager writes a per-card `cloud-proxy` passthrough model config into the
  LocalAI install (upstream key delivered via a `0600` `api_key_file` — older
  LocalAI builds silently ignore the inline `api_key` field), starts the
  engine if it's down, installs the `cloud-proxy` backend from LocalAI's
  gallery when missing, and opens its UI. Switching away removes the proxy
  model and its key file; the LocalAI engine itself is left alone. Verified
  live: chat through LocalAI's `/v1/chat/completions` round-trips to the
  service with real tokens and LocalAI's own timings.

### Fixed — Uninstall works for the five newest media engines
- **Llamafile, KoboldCpp, Basalt, SGLang and TensorRT-LLM** all failed their
  card's Uninstall with "unknown media backend": the shared
  `scripts/uninstall_media.sh` kill-and-delete map predated the new-engine
  wave, so those slugs fell into the error branch. Added each engine's
  path-anchored process pattern (matching exactly how the Manager launches
  it, including SGLang/TensorRT's venv python children); verified live —
  a llamafile uninstall now stops the running process and removes the
  managed dir end-to-end.

## [2026-12-08]

### Added — Manager Update needs two deliberate clicks
- The updater dialog's 'Install updates' no longer applies on the spot: the
  first click **arms** the dialog (an amber row spells out what happens —
  the current version becomes the rollback point, then pull + rebuild +
  restart) and swaps the buttons to **Back / Yes, update**. Only the second
  click POSTs `/api/updater/apply`, so one stray click can never replace
  the last-known-good restore point's slot. Arming resets on Back, dialog
  close and a fresh check; labels added in all 9 locales. Verified live
  against a stubbed backend: zero apply calls after the first click,
  exactly one after 'Yes, update'.

### Fixed — paiton detection can't crash on warning lines
- `detect_paiton_docker` parsed every non-empty line of `docker ps` as a
  tab-separated container row; a warning line **without** tabs (observed on
  the Windows CI runners) crashed the unpack and 500'd `/api/media/status`,
  failing the Windows smoke test. Only tab-separated rows are parsed now,
  and the unpack is padded so short rows can't throw.

### Changed — GitHub page caught up with the app
- README: new **Chat with cloud providers** section (10 provider presets +
  custom URL, live per-provider model curation with free/paid tier chips,
  server-side keys, Open-in-Hermes); a **media and extra engines** table
  now lists every installable engine beyond the service backends —
  InvokeAI, WanGP, Fugue, LocalAI, ACE-Step, DiffRhythm, MusicGPT, SGLang,
  TensorRT-LLM, KoboldCpp, Llamafile, Basalt; installer entries added for
  Strata, Brains & Tools benchmarks and the chat harnesses (OpenCode,
  OpenClaw, OpenHands); LM Studio documented with the OpenViking MCP
  bridge — the retired Beledarian Suite plugin is gone from the docs. The inline changelog list at
  the bottom of the README was backfilled from 0.5.378 through 0.5.391 (security hardening, the
  supervisor, native Windows support via PR #3, and the whole cloud-card arc).

### Added — Cloud card: provider presets (paste a key and go)
- The add-endpoint form now starts with a **provider picker**: Google
  Gemini, OpenAI, Anthropic (Claude), DeepSeek, xAI, Mistral, Groq,
  Cerebras, OpenRouter, Together — each brings its own base URL (editable,
  so proxies work), its display name, and a **"Get a key ↗"** link to the
  right console page. Only the API key is required; "Custom (paste URL)"
  keeps the raw fields for any other OpenAI-compatible endpoint.
- Every endpoint now carries a `provider` id (stored, or auto-detected from
  the host for entries added before). The model dropdown always comes from
  the **live `GET base/v1/models` probe** — presets never bake in a model
  table that could go stale — but the probe now curates per provider:
  non-chat families (whisper/tts/embeddings/image/moderation/…) are
  stripped, and free/paid labels appear where the provider has a stated
  convention (Google quotas as before; OpenRouter's `:free` suffix).
- Backend: `CLOUD_PROVIDERS` table + `_cloud_provider_for()` host
  detection; `POST /api/cloud/add` accepts `{provider, api_key}` alone;
  `GET /api/cloud` echoes `providers` and per-endpoint `provider`.

### Changed — Cloud card: pickers instead of an inline chat box
- The Cloud card no longer embeds a mini chat. It is now
  **[endpoint ▼] + [frontend ▼] + Launch chat**, with a **model-version
  selector under the endpoint picker** (choices from the live probe, so the
  exact served version — `gemini-3.5-flash` vs a dated snapshot — is an
  explicit pick, not a default you never see). Your pick is persisted to the
  endpoint (`POST /api/cloud/set`) and Launch always binds that exact model.
- **Frontend selector matches the service cards**: Hermes first; installed
  experimental frontends (OpenCode/OpenClaw/OpenHands) follow. Non-Hermes
  launches go through the same harness layer as service cards — OpenCode gets
  a private serve pointed at the provider, OpenClaw gets the gateway provider
  entry, OpenHands gets the runtime env — all fed the card's base_url + key +
  chosen model. Switching frontend stops the old harness; removing the card
  stops its harness.
- Live-verified end to end on the Gemini free-tier card: OpenCode serve came
  up on :4761 with the provider URL, key and model pinned in its config, and
  was torn down when the card went back to Hermes. The inline-chat endpoints
  (`/api/cloud/chat`) stay for scripts; the UI just doesn't use them.

### Added — Cloud endpoints open a full Hermes chat (Open in Hermes)
- The Cloud card's endpoints row gained an **Open in Hermes** button: it
  launches a dedicated Hermes profile (`cloud-<name>`) bound to the saved
  endpoint, so the chat opens a real Hermes tab — tools, memory, sessions —
  against a provider that has no local process at all.
- model / base_url / API key re-sync into that profile on every click (the
  key rides in the profile `.env` and still never reaches the browser), and
  the tab signs in with the same one-use webapp launch ticket the service
  cards use.
- Same pre-flight discipline as local cards: a failed endpoint probe returns
  503 with the reason instead of opening a tab that could never answer;
  `?force=1` opens anyway (e.g. auth-only providers). The profile name is
  pinned in `config/cloud.json`, so renaming an endpoint can't orphan it.
- Backend: `GET /api/hermes/webapp-link?cloud=<id>[&model=][&force=1]`.

### Fixed — llama.cpp Windows installer dead-ended on half-published releases
- upstream creates the bNNNN release object minutes before its assets finish
  uploading; the script pinned to the newest release, so during that window a
  non-NVIDIA machine found "no Windows x64 build" (CI caught it live: vulkan
  zip uploaded 14s after the test ran). It now walks candidates newest-first,
  takes the first release that carries the needed build, and plain CPU is an
  extra fallback tier after Vulkan.

### Changed — Cloud card moved to the left column
- Sits at the top of the installer sequence (right under the service card),
  same width/alignment as the service cards — it reads as a service, so it
  belongs with them. Existing saved card orders get it inserted at the top
  once; after that the ↑ handles decide where it lives.

### Added — Cloud card (chat with remote models)
- New right-column **Cloud** card: register any OpenAI-compatible provider
  (base URL + API key + optional default model), each with a live `/v1/models`
  health dot and latency. Chat happens right in the card — pick provider,
  pick model, talk. Not a service card: remote endpoints have no local
  process, so no scripts/watchdog/GPU budget.
- Keys are stored in `config/cloud.json` (gitignored) on the backend and
  **never sent to the browser**; chat is proxied by `POST /api/cloud/chat`,
  which also sidesteps provider CORS. Probe results cached 10 s/endpoint so
  opening the card can't storm providers. History trimmed (32 msgs / 16k
  chars), provider errors surface verbatim (502 + provider code).
- Routes: `GET /api/cloud`, `POST /api/cloud/add|remove`,
  `GET /api/cloud/probe/<id>`, `POST /api/cloud/chat` (docs/API.md).
  Cap: 12 endpoints. `tests/test_cloud.py` covers add/validation/persist/
  probe/chat/remove/cap (26 checks); live-verified end-to-end against a
  stub provider (add → probe → chat → 401 passthrough → remove).

### Merged — native Windows support (PR #3, by @anddom03)
- `windows/` service layer (setup.ps1, uninstall.ps1, manager/launcher/ports),
  `scripts/windows/` installers, and `platform_compat.py` — one platform
  boundary for the whole backend. Per-platform ports via
  `config/windows-ports.json`.
- `.github/workflows/tests.yml`: CI now runs on pushes and PRs (Linux jobs
  are the hard gate). The bootstrap problem — the gate shipped inside the PR
  it gates — was solved by merging; first post-merge run on main is green.
- Merge notes: boot conflict resolved per platform (Windows keeps the LAN
  bind + windows_manager_ports default; Linux stays 127.0.0.1 by default);
  the duplicate no-rocm-smi VRAM fallback in `_get_gpu_vram_gb` collapsed
  (review ask #1); README quickstart clones upstream (ask #4).

### Added — Supervisor: watchdog, alerts, log caps
- Per-card watchdog thread: a crash restarts through the normal start path
  (max 5 restarts per 30 min, then it gives up and says so); manual stops are
  never fought. Restart cause classified (OOM vs exit), last log line quoted
  in the alert.
- Bell button (top-right, next to Backup): alert history (last 30), webhook
  settings (ntfy/Slack/Discord) with a send-test, low-disk threshold, and a
  per-card auto-restart toggle persisted to services.json.
- Log janitor: copytruncate caps oversized service logs (12 MB → keep newest
  6 MB) without restarting anything.
- New endpoints GET/POST /api/alerts, GET /api/watchdog,
  POST /api/service/<key>/settings; full docs/API.md; scripts/llmctl.py
  (stdlib CLI); TROUBLESHOOTING.md.
- Fixed — process-branch status: the 0.5.378 status refactor dropped the
  gpu_memory assignment in the process branch, so every running
  process-based card (llama.cpp family) polled as status:'error'. Caught by
  an end-to-end fake-service test (crash → auto-restart verified with new
  pid + counters; 20 MB log rotated to 6 MB; low-disk alert fired).

### Fixed — security re-audit pass (bypasses found in my own gate, closed)
A second adversarial pass on the just-shipped gate found three real holes
and one latent XSS sink, all confirmed by live probes before fixing:
- **Cross-origin GETs sailed through** — the Origin wall only covered
  mutating methods, so a rebinding-style or blind cross-site GET (even an
  <img> tag) could trigger side-effect GETs like /api/backup (a probe
  physically created a snapshot). Origin is now checked on EVERY /api call,
  and any browser request carrying Sec-Fetch-Site: cross-site is refused
  outright — curl/urllib send neither header, so CLI and scripts are
  untouched.
- **DNS rebinding was unguarded** — a local-looking request addressed to
  evil.example:9000 (rebound to 127.0.0.1) got the localhost exemption.
  Local callers must now address the Manager by a loopback name, an RFC1918
  literal, or the :3000 dashboard port; a domain Host is refused.
- **Token guessing had no cost** — per-address counter: >8 failed token
  attempts in 60s returns 429; a correct token resets the counter and works
  immediately, so no legitimate user can be locked out.
- **Latent XSS in two popup handlers** (chat/Web-UI failure paths built
  failure popups with innerHTML + server-provided strings; an XSS there
  could read the localStorage token). Replaced with textContent DOM
  construction.
- Re-verified the whole battery on the hardened build: 403 for evil-Origin
  GET, blind cross-site GET (no snapshot created), domain Host, LAN
  no-token direct AND proxied, wrong token; 200 for CLI direct, CLI POST,
  same-origin browser GET/POST through the proxy, token via header;
  throttle proven (403×8 then 429, correct token unaffected); fresh local
  dashboard + Update dialog + Roll back point intact.

### Added — Security: local-first bind + LAN token
- **Both services now bind to 127.0.0.1 by default** (`:9000` API, `:3000`
  dashboard) — the code default AND the systemd unit templates. Nothing on
  the network can reach a stock Manager at all.
- **`MANAGER_TOKEN`** (via `config/security.env`, auto-loaded by both units;
  `.example` in repo, real file gitignored): when set, every request that
  comes through the dashboard proxy must carry the token — the Next.js
  middleware stamps all proxied `/api` calls with `X-Manager-Proxy: 1`, so
  LAN visitors can no longer ride the proxy in without it. One browser visit
  to `http://<host>:3000/?token=<token>` seeds it into localStorage and it is
  sent on every request from then on. Loopback CLI/scripts/self-calls need no
  token. Token comparison is constant-time.
- **Drive-by request protection**: mutating `/api` calls from a browser must
  carry an Origin matching the dashboard (same host, port 3000). CORS is no
  longer `*` — restricted to the dashboard origins. A malicious web page can
  no longer POST start/stop/restore at a localhost Manager.
- **32 MB request body cap** (`MAX_CONTENT_LENGTH`) with a clean 413 —
  restores and any other upload can't be used to exhaust memory/disk.
- Removed the dead `/api/[...path]` route handler: the `next.config` rewrite
  shadows it, and its JSON-only proxy would silently corrupt binary downloads
  (backup tar.gz) and multipart uploads if it ever became live.
- README gains a Security section (LAN enable steps + honest note that model
  servers still listen openly on their own ports by design).
- Verified by attack battery: LAN without token 403 (direct AND via proxy),
  wrong token 403, header/query token 200, evil-Origin POST 403 (direct and
  proxied), 33 MB upload 413, CORS absent for foreign origins; browser E2E:
  token seeded + stripped + survives reload; fresh local user unaffected.

### Added — Whole-stack backup / restore
- The Manager now snapshots its own settings (every `config/*.json` state file,
  the loader-generated service scripts, and the pinned VERSION) into
  `config/backups/stack-<ts>-<tag>.tar.gz` — a manifest records version, host and
  file list. A fresh snapshot is taken automatically once per day on boot
  (newest 14 auto snapshots kept on rotation; manual ones never pruned).
- Header button (next to **Update All**): a single **Backup** button opens one
  dialog that does both jobs — **Create backup** downloads a fresh snapshot;
  **Saved snapshots** lists the on-disk archives (auto + manual + guards), each
  with its own **Restore**; a "Restore from a file…" link takes a `stack-*.tar.gz`
  from another machine. The button tooltip explains what it covers and points at
  the updater's Roll back for bad updates. Restore is guarded three ways: the current
  state is snapshotted as a `pre-restore` guard first, the archive's `manifest.json`
  is metadata and never re-extracted, and the archive's
  `services.json` must parse before anything is touched, and only whitelisted
  relative paths are extracted (`filter='data'` blocks traversal/absolute paths).
  The backend restarts itself after a restore so the restored services.json takes
  effect. Endpoints: `GET /api/backup`, `GET /api/backups`,
  `POST /api/backup/restore` ({name} or multipart file upload).
- This is the safety net for the security hardening round: config-level accidents
  are now one Restore click from being undone (models/backends stay out — the
  installer cards own those).
- The pre-existing totals/power ledger prune (20-file budget in the same
  `config/backups/` dir, run every 30 min) now skips `stack-*` archives —
  without the skip it silently deleted fresh stack snapshots within minutes.

### Added — Update rollback (one click back to the previous version)
- Before an update is applied, the updater records the running commit and
  version in `config/update_history.json` (a settings file — it rides in every
  stack backup) and takes a paired `stack-*-pre-update` settings snapshot
  (newest 5 kept).
- The updater dialog grows a **Roll back** row: the code resets to the
  pre-update commit, the frontend rebuilds, and the backend restarts — while
  **current settings are deliberately kept** (`git reset --hard`'s collateral
  reverts under `config/` are undone from a fresh `pre-rollback` snapshot;
  VERSION follows the code). Repeated rollbacks step back update by update,
  and a later update fast-forwards forward again — safe because the updater is
  the only thing that ever moves this checkout. If an update's config
  migrations break the older code, the paired pre-update snapshot undoes those
  too via Restore.
- Endpoints: `GET /api/updater/rollback-info`, `POST /api/updater/rollback`.
- After an update installs, the next page load shows a one-time toast pointing
  at the Roll back button (parked in localStorage across the update's reload),
  so the escape hatch is discoverable exactly when it matters.

### Fixed — post-feature audit pass (backup/restore + rollback)
- Restore validation now REJECTS symlink/hardlink archive members up front.
  Previously they sailed past the path allowlist and `filter='data'` aborted
  mid-extraction — leaving a half-applied restore. Now nothing is touched
  unless the whole archive passes.
- Restore/rollback wait loops handshake on a new `boot_time` field in
  `/api/system`: the UI reloads only when a process with a NEW start stamp
  answers, never the old backend that keeps replying for a second after
  scheduling its own restart.
- The rollback wait loop polled `/api/updater/rollback-info`, which does not
  exist in the older code a rollback lands on — a 404 loop burning the full
  60 s timeout. It polls `/api/system` (present in every version) now.
- `make_stack_backup` gives same-second snapshots distinct names
  (`...-manual-2.tar.gz`) instead of clobbering an archive being served.
- Proven under attack: traversal members, bogus/traversal names, garbage
  uploads, symlink members (including at allow-listed paths) all rejected
  before any write; a poisoned `services.json` restore was undone byte-exact
  by the automatic `pre-restore` guard.

### Added — Inkling 2 Small (594B MoE) in the model catalog
- **Inkling 2 Small** (Thinking Machines Lab, 594B-param MoE) added to the installer
  model picker:
  - vLLM card: `thinkingmachines/Inkling-2-Small` (NVFP4, ~305 GB) and
    `Inkling-2-Small-MXFP8` (~611 GB), full-repo snapshot downloads.
  - llama.cpp / LM Studio cards: `inkling2-small-q4kxl` (`*UD-Q4_K_XL-*.gguf`,
    9 shards, 354 GB), `inkling2-small-iq3xxs` (`*UD-IQ3_XXS-*.gguf`, 6 shards,
    226 GB) from unsloth, and `inkling2-small-iq2xxs` (bartowski, 5 shards,
    166 GB). Sharded quants live in per-quant subdirs; the hf CLI's `--include`
    matches full repo paths, so these globs carry a leading `*` (verified against
    the live HF trees: flat prefix globs match zero files). Vision needs the
    `mmproj-*.gguf` sidecar manually.
  - Fixed `inkling2-mini` size label (~13 GB → ~17 GB; actual file is 16.6 GB).

### Added — Amazon Ergo (1.1T MoE) in the model catalog
- **Amazon Ergo** (Amazon's first open-weights model since Nova, released at re:Invent
  Dec 2026; 1.1T-parameter MoE, 55B active, 1M context) is now downloadable from the
  installer's model picker:
  - vLLM card: `Amazon-FMR/Ergo` (MXFP4, ~626 GB), `-mxfp8` (~1.17 TB), `-bf16` (~2.22 TB).
    Needs vLLM nightly / the `vllm/vllm-openai:amazon-fmr-ergo` image.
  - LM Studio / llama.cpp / Ollama GGUF card: `ggml-org/Ergo-GGUF` (MXFP4, ~622 GB),
    `Firworks/Ergo-IQ2_S-GGUF` (~361 GB), and `HumanjavaEnterprises/Ergo-upstream-GGUF`
    (IQ2_XXS one-card build, ~285 GB — sized for one 96 GB GPU + 256 GB system RAM).
    llama.cpp needs a build with PR #33485 (merged to master).
- It is the first catalog model that is deliberately NOT 4-bit-friendly: even 4-bit
  Ergo is 626 GB. The GGUF quants bottom out at ~2-bit for large-workstation rigs.
  All repos and split-shard file names verified live on Hugging Face.

## [2026-12-07]

### Fixed — three media backends that never started, and Open UI's wrong target
- **MusicGPT could not start.** The manager passed `-p <port>`, which MusicGPT reads as its prompt positional
  ('unexpected argument -p found'). It now starts the web UI with `--ui-port` and `--ui-no-open`.
- **Llamafile could not start** for the same reason: llama.cpp spells `-p` as the prompt, so the port flag is
  `--port`. Llamafile is also labeled **Experimental** now — the universal llamafile is an APE binary, and
  without a binfmt APE handler the kernel hands its MZ header to Wine (a Wine/.NET prompt appeared, then
  nothing ran).
- **Fugue's generation helper could not be exec'd.** `FUGUE_HELPER` pointed at the extracted tarball
  *directory*, so Fugue reported 'execve: Permission denied. Install fugue (it has fugue-helper-vulkan)' even
  though the helper was installed. The helper is now resolved to an executable file (upstream's
  `~/.local/share/fugue/helper` first, then the extracted directory beside the AppImage), and that stray
  directory no longer sits in the app folder where it can be mistaken for the binary.
- **Open UI on the media card opened the project's website instead of the running app** for installed
  backends (KoboldCpp opened GitHub, LocalAI opened localai.io) — the installer's `url` is the homepage. It
  now opens the local UI port, exactly like the sidebar's button; the homepage remains only for backends with
  no web UI.


### Added — honest labeling for the media engines
- **Radiance and Paiton media engines carry an 'Experimental' label.** The Media Generation card shows an
  amber pill beside the engine picker plus a visible note under the description: Start/Stop/logs and VRAM
  arbitration work, but neither image ships a UI the manager hosts and their media comes back in the API
  response, so the gallery stays empty and generating means bring-your-own client. The dropdown entries carry
  the same text as a tooltip and their sidebar rows are tagged 'Experimental'. The flag is served by
  `/api/media/status` (`radiance.experimental`, `paiton[].experimental`), so it retires per engine from the
  backend. ComfyUI and the installed media backends keep their existing labels — they ship their own
  interfaces and are proven on this host. Localized in all nine languages
  (`cu.experimentalBadge` / `cu.experimentalNote`).


## [2026-12-06]

### Added — the manager's own log in the UI
- **Logs button in the sidebar header, under the LLM Manager icon** opens the manager's own
  log (the systemd user journal — the units write no file and the app configures
  no log handler), with a Backend / Web UI switch and live tailing, so
  "why did a start fail" no longer needs a terminal. New endpoint
  `/api/manager/logs?unit=backend|frontend&lines=…` (fixed unit allowlist,
  clamped line count, `journalctl`-missing falls back to a clear message).
  Labels localized in all nine languages (`gs.logs*`).

### Fixed — updater payloads can't explode
- Both update checks (the manager's own updater and the Paiton plugin card)
  returned `git log HEAD..origin/main` and `git diff --stat` **in full**: a repo
  far behind produced a 133 KB JSON blob that the card parsed and rendered whole
  to show a screenful. Lists are now capped at the newest 200 lines with an
  explicit "… N more (run `git log HEAD..origin/main` for all)" line — verified
  by simulating a 5,000-commit jump: 290 KB → 13 KB.

### Changed — journal hygiene
- The totals poller ran every 5 s and printed a line every cycle: 65% of the
  backend journal (≈430k lines/month) of noise burying real errors. It now logs
  only when the running-service count changes, and repeats an error only when
  the message changes.

### Fixed — launcher audit (all 8 cards, offline)
- LM Studio **Stop did nothing at all**: the generated stop script closed the
  pgrep pattern's quote twice, so bash read the rest of the file as one string
  and exited 2 with `syntax error near unexpected token '('`. Every Stop
  answered "Failed to stop service" and the server kept serving (`1d95d9d`).
- LM Studio **Start blocked on the model load**: `lms load` ran in the
  foreground of a script app.py runs with a 300 s budget, so a 27B across two
  cards was killed mid weight-copy ("Start timed out") while the request sat
  open for minutes. The load is detached (`setsid`, output to the card log),
  and a Start clicked during a load no longer queues a second load or tears the
  daemon down under the first (`1d95d9d`).
- The "json error" toast on launch: the launcher actions called `res.json()`
  blindly. The browser reaches Flask through the Next.js :3000 proxy, so a
  dropped or restarted request surfaced a JSON *syntax* error ("Unexpected
  token '<' … is not valid JSON") that read like a broken config file.
  `readJson()` says what actually happened; script failures show message +
  stderr instead of the bare "Failed to start service" (`7a6494a`).
- Strata Stop: `docker stop --time 120` exceeded the stop route's 90 s budget,
  so Python killed the `docker stop` client mid-grace — "Stop timed out:
  container is still alive after 2 minutes" for a container that was shutting
  down, an orphaned `docker logs -f` tail, and "stopped earlier and was never
  cleared" on the next Start. One `stop_grace = 60` feeds both the
  `--stop-timeout` and the `docker stop` call (`4cc2ffe`).
- vLLM (docker) cards shipped **no log capture at all**: `docker run -d` prints
  nothing, and nothing tailed the container, so the log drawer stayed empty for
  the one card whose startup you most need to read. Start now re-arms
  `docker logs -f mgr_<card>` into the card's log file (stale tails killed
  first). Stop went from `docker rm -f` — which SIGKILLs the container with no
  drain — to `docker stop --time 60` first (inside the stop route's 90 s
  budget), with `docker rm -f` as the cleanup.
- Radiance and Paiton left their `docker logs -f` tail running on Stop, and
  re-armed another one on every Start: the card log filled with duplicate lines
  and the tails accumulated until they tripped `docker ps` rate limits. Both now
  kill the previous tail before arming a new one, and on Stop. Paiton's stop
  also got an explicit 60 s grace instead of Docker's 10 s default.
- Strata ran an **old image the moment an update landed**: `image_tag()` returned
  the pinned `IMAGE_VERSION` whenever it could tell this machine's GPU family, so
  the Update flow's newly pulled image was never started (installed image and
  running image drifted, and the newer image's fixes never reached the card).
  The pin is now a floor and the answer is the newest installed tag for this
  family (`image_tag()` → `0.2.28-rocm-gfx120x` here, verified live); the card's
  "current version" read the first tag docker happened to list (pull order) and
  now sorts newest-first.
- Start now shows a second toast — "Some models take several minutes to load" —
  in all 9 locales, next to the existing "Starting service…". The backend's
  Start request blocks until the engine answers `/v1/models`, so a 27B across
  two cards is silent for minutes; a 3-minute timer now says so up front.
- Manager restarts took the models with them: the backend unit had systemd's
  default `KillMode=control-group`, so a restart SIGTERMs — then SIGKILLs —
  every serving process in the cgroup (journal: `stop-sigterm timed out.
  Killing.` behind an lm-studio core-dump storm). `KillMode=process` +
  `TimeoutStopSec=15`; the metrics shim is unaffected (`_ensure_shim()` finds
  it via its pid file) (`3520445`).

### Added
- Starting a card while another card on the same GPU is **still loading** now
  warns in the toast. Every VRAM pre-flight budgets against live free VRAM, and
  a model that is still copying weights has not committed its allocation yet —
  so both cards get a clean estimate and one of the two loads stalls or dies at
  reservation. Advice, never a veto (`d7b3fed`).

Verified without touching a running service: `bash -n` over every generated
script, `py_compile` over the loaders, `tsc --noEmit` for the UI, the affected
cards' scripts regenerated and diffed, and the new guard exercised against
stubs (7 cases, including the recorded Strata-under-LM-Studio collision).

## [2026-12-05]

### Fixed — start/stop & benchmark script audit
- `mgr_dual_start.sh`: the TP mode's `--speculative-config` JSON reached vLLM
  wrapped in literal single quotes (string-var expansion), so the spec-decode
  arg was malformed JSON; `SPEC_CONFIG`/`PP_ENV` are now real arrays.
- `start_qwen3*.sh`: hard-coded vLLM api-key removed from the public repo
  (it remains in git history — rotate it); the scripts now require
  `QWEN3_API_KEY` in the environment.
- `run_benchmark.sh`: a benchmark report that failed JSON-redaction stayed
  world-readable with a live api_key (chmod was inside the failing try) and
  the warning was swallowed by `2>/dev/null`; chmod now runs unconditionally.
- `uninstall_strata.sh`: failed hard under `set -e` on hosts without docker
  (bare `docker ps` in a for-list); guarded.

### Added
- Refresh speed dial (1s / 2s / 3s) now genuinely governs every timed feed on
  the dashboard — polling cadence, GPU/system stats, charts, throughput and
  update checks all follow it (`2d2a329`).

### Fixed — installer / Update All sweep
- Update All: cards no longer report false failures, and installed-but-current
  tools no longer get pointlessly reinstalled (`574d9df`).
- Ollama: a transient HTTP failure inside the version gate silently killed the
  whole job under `set -euo pipefail` (no log line at all); now guarded
  (`6e1da92`).
- Ollama: upstream renamed its Linux assets — `.tgz` → `.tar.zst` and ROCm
  moved into a separate `ollama-linux-amd64-rocm.tar.zst`. Installer now
  resolves and extracts the right tarball for the detected GPU (`82468b2`).
- Fugue: verify step demanded both the old `Fugue*.AppImage` glob and the new
  `fugue` name — upstream renamed the AppImage, so one `ls` operand was always
  missing and the job died. Now either/or (`6e1da92`).
- Media cards (LocalAI, MusicGPT, Llamafile, Basalt): resolved release tags
  through `api.github.com`, which rate-limits residential IPs with empty
  bodies → `JSONDecodeError` killed every job. New shared `latest_gh_tag()`
  helper (scripts/media_vendor.sh) resolves via the auth-free HTML
  `/releases/latest` redirect instead (`82468b2`).

### Fixed — ROCm torch selection (this machine runs ROCm 10.2.1)
- `torch_rocm_ver()` no longer clamps modern ROCm to "7.0"; it reports the
  real major.minor, and a new `torch_rocm_index()` routes ROCm ≥ 8 to AMD's
  own wheel index (`stable.repo.amd.com/rocm/whl-next`), since
  download.pytorch.org only publishes ≤ rocm7.14 builds — which lack the
  gfx1201 kernels this GPU needs (`84e95aa`).
- New shared `rocm_torch_install()` seeds the torch trio with the correct
  per-GPU `torch[device-gfxNNNN]` kernels extra and uv's
  `ignore-error-codes` config (the AMD index 403s bare listings) — the same
  pattern install_vllm.sh already used (`84e95aa`).
- InvokeAI: dropped `uv --torch-backend=rocm` — that value does not exist in
  uv's enum, so every AMD install died on the flag itself (`84e95aa`).
- ACE-Step: `uv sync` has no `--override` flag (that belongs to uv pip
  compile) and the generated `.gpu-overrides.txt` was never read — the GPU
  torch replace is now done post-sync and actually works (`84e95aa`).
- SGLang: same backend-flag fix; plus an import gate so a failed
  `sglang[all]` install no longer reports "updated" (`84e95aa`).
- DiffRhythm: ROCm trio installed through `rocm_torch_install` instead of
  the lagging public PyTorch index (`84e95aa`).

### Fixed — media script robustness sweep
- Fugue: helper lookup used `api.github.com` (rate-limits residential IPs
  with empty/429 bodies); now scrapes the release tag from the HTML releases
  page + `expanded_assets`, the corrupted AppImage filename `sed` is fixed,
  and "no such asset" is distinguished from "can't resolve a release"
  (`84e95aa`).
- Strata: `set -e` killed the gfx probe when `rocminfo` was absent — added
  `|| true` inside the subshell (`84e95aa`).
- LocalAI: an empty `local-ai --version` output counted as "already current"
  and skipped real updates (`84e95aa`).
- ComfyUI: an existing dir that holds no ComfyUI is now refused instead of
  pip-installing into an arbitrary folder (`84e95aa`).
- Radiance: HF download probes for a python that actually has
  `huggingface_hub` instead of hard-coding `/usr/bin/python3.14` (`84e95aa`).

### Fixed — backend job engine (installer.py)
- Strata card check hard-failed on a GitHub API 403 even though the GHCR tag
  list (what decides the update) never needed the API; now falls back to the
  releases redirect (`8de59c4`).
- An unknown install kind left a phantom `running` job in the registry,
  permanently blocking that kind until backend restart; now rolled back
  (`8de59c4`).
- A wedged installer pinned the whole Update All sweep at "running" forever
  (cancel only acts between tools); `_wait_for_job` now has a 90-minute
  watchdog that kills the stuck job so the sweep advances (`8de59c4`).

### Fixed — service scripts
- `stop_qwen3.sh` killed *every* `vllm serve` on the host (reranker,
  PaddleOCR, Thinking, venv vLLM); now scoped to `Qwen3-Next-80B` like its
  start counterpart (`b6061e4`).
- `stop_manager.sh` referenced a root-era PID file (`/root/logs/…`) and a
  `python3 app.py` pattern that never matched the real cmdline — it silently
  stopped nothing. Now `$HOME/logs/manager.pid` + `LLM-Manager/app.py`
  (`b6061e4`).
