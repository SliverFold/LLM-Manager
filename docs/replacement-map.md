# What the Rust shell can replace — the map (2026-12-26)

The question this answers: **is the plan to replace Flask entirely?** Answer below,
backed by an AST sweep rather than by feel.

## Method

`tools/route_map.py` parses `app.py` and, for every `@app.route` handler, walks the
closure through app.py's own helpers (depth 5) and records which of these the closure
reaches: `subprocess`/`psutil` (process state), `requests`/`socket` (probing another
service), a module-level mutable dict/list (an in-process cache), a repo module call
(`installer.*`, `pc.*`, `mg.*`, …), a file read, or a write. Reproduce:

```
cd ~/LLM-Manager && python3 ~/LLM-Manager-rs/tools/route_map.py ~/LLM-Manager /tmp/route_map.json
```

A route lands in the first bucket its closure proves. That is why `/api/service/<key>/logs`
is `file_read` (it reads a path from `services.json`) while `/api/services` is `proc_state`
(it walks `psutil.process_iter` through `installer.*`).

## The surface

`app.py` registers **224 routes**: 89 GET-only, 135 write-capable. Two sub-apps add **52
more** under their own prefixes (`/api/benchcenter`, `/api/traincenter`) — separate route
tables, not counted below, and not touched by the shell today.

| bucket | GET-only | write-capable |
|---|---|---|
| answered by the shell already | 12 | — |
| `file_read` — reads a file the backend wrote | 8 | — |
| `static` — serves bytes off disk | 5 | 1 |
| `cached_read` — needs an in-process cache or an `installer.*` probe | 30 | — |
| `proc_state` — needs process / GPU / Docker / vendor-CLI state | 26 | — |
| `other` — closure proved nothing; needs a human read | 8 | — |
| `write_cfg` — a POST that only writes a state file | — | 27 |
| `control` — starts/stops/installs/downloads/kills something | — | 107 |

So: **the shell answers 12 (9 from Phase D + the 3 D.5 routes below), and 8 more GETs
plus 27 writes are one small handler away** (file reads, static bytes, state-file writes) — **2 of those writes have moved** (E.1), leaving 25. Everything past that — 56 GETs and
107 control routes — needs state the Rust side does not have yet.

## GETs that are replaceable now (no new state needed)

### `file_read` (8 — the three D.5 routes moved to `answered`)
| route | handler | why |
|---|---|---|
| `/api/alerts` | `get_alerts` | read_text |
| `/api/auth/status` | `auth_status_get` | glob,read_text,stat |
| `/api/benchmarks/livebench` | `benchmarks_livebench` | exists,is_file,open |
| `/api/benchmarks/results` | `benchmarks_results` | exists,glob,is_dir |
| `/api/benchmarks/scores` | `benchmarks_scores` | exists,glob,is_dir |
| `/api/installer/radiance/models` | `radiance_models` | exists |
| `/api/models/browse` | `browse_models` | listdir |
| `/api/totals` | `get_totals` | exists,is_file,iterdir |

### `static` (5 GET + 1 POST)
`/api/media/gallery/file` · `/preview` · `/thumb` · `/codec-test.mp4` · `/api/backup`
(download a stack backup) · `/api/diagnostics/bundle` (POST that returns a tarball).
`ServeDir` already streams the UI; these are the same trick with path rules.

### `write_cfg` (27)
| route | handler | why |
|---|---|---|
| `/api/alerts` | `set_alerts` | ALERTS_FILE.write_text,mkdir,replace; read_text,write_text |
| `/api/auth/clear-token` | `auth_clear_token_post` | AUTH_FILE.write_text; write_text |
| `/api/auth/set-token` | `auth_set_token_post` | AUTH_FILE.write_text,mkdir; write_text |
| `/api/auth/wall-local` | `auth_wall_local_post` | mkdir,os.replace,tmp.write_text; read_text,stat,write_text |
| ~~`/api/card-order`~~ | `set_card_order` | **answered by the shell since E.1** (`config_write.rs`) |
| ~~`/api/chat-order`~~ | `set_chat_order` | **answered by the shell since E.1** (`config_write.rs`) |
| `/api/cloud/chat` | `cloud_chat` | read_text |
| `/api/frontends/compaction` | `set_frontends_compaction` | replace |
| `/api/models/map/ignore` | `model_map_ignore` | os.replace; open |
| `/api/models/scan` | `start_model_scan` | start,threading.Thread |
| `/api/models/scan-roots` | `model_scan_roots_update` | os.replace; open |
| `/api/peers/<pid>/forget` | `peers_forget` | plain file read |
| `/api/peers/<pid>/retry` | `peers_retry` | plain file read |
| `/api/peers/add` | `peers_add` | plain file read |
| `/api/peers/pair` | `peers_pair` | plain file read |
| `/api/service/<service_key>/config` | `save_service_config` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/cpu-offload` | `set_service_cpu_offload` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/kv-cache` | `set_service_kv_cache` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/max-model-len` | `set_service_max_model_len` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/reset-params` | `reset_service_params` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/settings` | `set_service_settings` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/strata-params` | `set_service_strata_params` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/service/<service_key>/vram` | `set_service_vram` | _write_json_atomic,os.replace,tmp.unlink; open |
| `/api/settings` | `update_settings` | _write_json_atomic,os.replace,tmp.unlink; exists,open |
| `/api/totals/archives` | `clear_totals_archives` | os.replace,replace; exists,is_file,iterdir |
| `/api/totals/archives/<int:index>` | `delete_totals_archive` | os.replace,replace; exists,is_file,iterdir |
| `/api/totals/reset` | `reset_totals` | bdir.mkdir,old.unlink,os.replace; exists,glob,is_file |

The two moves that have happened (E.1) set the rules the other 25 follow:

* **The atomic write exists in Rust** (`config_write::write_json_atomic`): one temp per
  writer in the target's own directory, fsync, `rename`, temp cleaned on failure. Two
  processes now write and read these files, so a truncate-and-write is a corrupted-config
  race, not a style choice.
* **The file bytes are Python's bytes** (`config_write::py_dump`, indent 4,
  `ensure_ascii=False`, no trailing newline), asserted against strings `json.dumps`
  produced. `serde_json`'s map is a BTreeMap, so key order is sorted on the way in — equal
  to app.py here only because `card_order`'s keys are (`left`, `right`); a write whose key
  order matters needs an ordered payload.
* **The gate runs before the disk** (`wall::serve_local_write`): front door, then the
  backend's own gate via the probe; on a dead backend the degraded wall decides. A refused
  caller leaves no file, which is asserted rather than assumed.
* Validation is the handler's, not a simplification: unknown ids and repeats drop, a
  non-list is empty, a missing `services.json` is a fresh install (`SERVICES == {}`).

Remaining `write_cfg` routes need the same treatment plus whatever the specific handler
reads back (settings merges an existing dict; the per-service writes unlink a temp and edit
one card inside `services.json` with `private=True`).

## What is NOT replaceable without new state

### `cached_read` (30)
| route | handler | why |
|---|---|---|
| `/api/basalt/options` | `basalt_options_get` | installer.detect_media_backend,installer.media_model_launch_path |
| `/api/chat/models` | `chat_models` | CLOUD_PROVIDERS,_LITELLM_MODEL_PREFIX; installer._port_listening; read_text |
| `/api/cloud` | `cloud_list` | CLOUD_PROVIDERS,_CLOUD_PROBE_CACHE; read_text |
| `/api/cloud/probe/<eid>` | `cloud_probe_route` | CLOUD_PROVIDERS,_CLOUD_PROBE_CACHE,_GOOGLE_FREE_LIMITS; read_text |
| `/api/hermes/desktop` | `hermes_desktop_get` | installer.detect_hermes_desktop |
| `/api/hermes/profiles` | `hermes_profiles` | _HPROF_CACHE; installer.detect_orphan_profiles,installer.detect_vcc_profiles; read_text |
| `/api/installer/comfyui/models` | `comfyui_models` | installer.list_comfy_models |
| `/api/installer/last-logs` | `get_installer_last_logs` | installer.latest_installer_log_times |
| `/api/installer/llamacpp-models` | `llamacpp_models` | installer.check_model_download_status |
| `/api/installer/lmstudio-models` | `lmstudio_models` | installer.check_model_download_status |
| `/api/installer/logs` | `get_installer_logs` | installer.tail_job_log |
| `/api/installer/logs/<kind>` | `get_installer_logs_for_kind` | installer.list_installer_logs,installer.read_installer_log |
| `/api/installer/media/backends` | `media_backend_list` | installer._port_listening,installer.detect_media_backend,installer.media_backend_active |
| `/api/installer/media/models` | `media_models` | installer.list_media_models |
| `/api/installer/ollama-models` | `ollama_models` | installer.check_model_download_status |
| `/api/installer/paiton-models` | `paiton_models` | installer.check_model_download_status |
| `/api/installer/paiton/check` | `check_paiton_update_endpoint` | installer.check_paiton_update |
| `/api/installer/searxng/engines` | `installer_searxng_engines` | installer.searxng_engines |
| `/api/installer/status` | `get_installer_status` | _INSTALLER_STATUS_CACHE; write_text |
| `/api/installer/strata/check` | `check_strata_update` | installer.check_strata_update |
| `/api/installer/strata/models` | `strata_models` | installer.detect_strata_local_models |
| `/api/installer/unsloth-models` | `unsloth_models` | installer.check_model_download_status |
| `/api/installer/vllm-models` | `vllm_models` | installer.check_model_download_status |
| `/api/loaders` | `get_loaders` | _LOADERS_CACHE |
| `/api/media/gallery` | `media_gallery` | mg.scan_gallery |
| `/api/models` | `get_models` | _MODELS_CACHE |
| `/api/models/map` | `models_map` | _MODELS_CACHE; exists,open,walk |
| `/api/models/scan` | `model_scan_status` | MODEL_SCAN_STATE; open |
| `/api/service/<service_key>/chat` | `get_service_chat` | _MODEL_COUNT_CACHE; installer._port_listening |
| `/api/watchdog` | `watchdog_state` | WATCHDOG |

### `proc_state` (26)
| route | handler | why |
|---|---|---|
| `/api/comfyui/status` | `get_comfyui_status` | COMFYUI_STATE; psutil.net_connections,psutil.process_iter; requests.get; exists,is_file,iterdir |
| `/api/fs/<slug>/<spec>` | `friend_script_fetch` | CLOUD_PROVIDERS,_LITELLM_MODEL_PREFIX,_ts_cache; installer._port_listening; subprocess.run; is_file,open,read_text |
| `/api/gpu` | `get_gpu` | _GPU_NAMES_CACHE,_GPU_WIN_CACHE,_NV_FIELDS; pc.powershell; subprocess.run; exists,glob,iterdir |
| `/api/hermes/context` | `get_hermes_context` | installer.hermes_extra_path; subprocess.run |
| `/api/hermes/current` | `get_hermes_current` | installer.hermes_extra_path; subprocess.run |
| `/api/hermes/webapp-access` | `get_webapp_access` | _webapp_pending_restart; installer._path_safe,installer._port_listening,installer.copy_vcc_plugin; socket.create_connection,subprocess.run; requests.get,socket.create_connection,socket.socket; exists,is_dir,open |
| `/api/hermes/webapp-link` | `get_hermes_webapp_link` | CLOUD_PROVIDERS,_CLOUD_PROBE_CACHE,_GOOGLE_FREE_LIMITS; installer._path_safe,installer._port_listening,installer.copy_vcc_plugin; psutil.process_iter,subprocess.Popen,subprocess.run; requests.get,requests.post,socket.socket; exists,glob,is_dir |
| `/api/manager/logs` | `get_manager_logs` | pc.manager_log_path; subprocess.run; open |
| `/api/media/logs` | `media_logs` | PAITON_MEDIA; subprocess.run |
| `/api/media/status` | `media_status` | PAITON_MEDIA,_MEDIA_STATUS_CACHE; installer.detect_comfyui,installer.detect_paiton_docker,installer.detect_radiance; psutil.net_connections,psutil.process_iter,subprocess.run; exists |
| `/api/model-access/friend/script` | `model_access_friend_script` | CLOUD_PROVIDERS,_LITELLM_MODEL_PREFIX,_ts_cache; installer._port_listening; subprocess.run; is_file,open,read_text |
| `/api/model-access/status` | `model_access_status` | _GATEWAY_KEEP,_LITELLM_SYNC,_LITELLM_SYNC_TABLE; installer._port_listening; subprocess.run; exists,is_file,open |
| `/api/models/map/system` | `models_map_system` | MAP_SYSTEM_CACHE; installer.hermes_root; subprocess.run; exists,is_dir,is_file |
| `/api/network-info` | `network_info_get` | pc.block_rule_note,pc.find_program_block_rules,pc.watched_interpreters; subprocess.run; socket.socket; read_text |
| `/api/peer/services` | `peer_services` | _DOCKER_STATE,_GPU_PIDS_CACHE,_MODEL_COUNT_CACHE; installer._port_listening,pc.process_regex; proc.cpu_percent,psutil.process_iter,subprocess.run; exists |
| `/api/phone-access` | `phone_access_get` | pc.lan_firewall_state,pc.watched_interpreters,pc.windows_manager_ports; subprocess.run; socket.socket; read_text,stat |
| `/api/service/<service_key>/metrics` | `get_service_metrics` | LLAMA_METRIC_STATE,STRATA_STATE,VLLM_STATE; installer._port_listening,pc.detached_kwargs,pc.pid_alive; os.kill,proc.cpu_percent,psutil.net_connections; exists,is_file,iterdir |
| `/api/service/<service_key>/perf-presets` | `service_perf_presets` | _GPU_NAMES_CACHE,_GPU_WIN_CACHE,_NV_FIELDS; pc.powershell; subprocess.run; exists,glob,iterdir |
| `/api/service/<service_key>/power` | `get_service_power_endpoint` | CPU_POWER_STATE,DOCKER_CPU_CACHE,PROC_STAT_CACHE; installer._port_listening,pc.powershell,pc.process_regex; proc.cpu_percent,psutil.process_iter,subprocess.run; exists,glob,is_file |
| `/api/service/<service_key>/vllm_metrics` | `get_vllm_metrics` | VLLM_STATE,_DOCKER_STATE,_GPU_PIDS_CACHE; installer._port_listening,pc.process_regex; proc.cpu_percent,psutil.process_iter,subprocess.run; exists |
| `/api/services` | `get_services` | WATCHDOG,_DOCKER_STATE,_GPU_PIDS_CACHE; installer._port_listening,pc.process_regex; proc.cpu_percent,psutil.process_iter,subprocess.run; exists |
| `/api/system` | `get_system_info` | pc.cpu_mhz,pc.cpu_name,pc.root_path; psutil.cpu_percent,psutil.disk_usage,psutil.virtual_memory; exists,glob,open |
| `/api/tailscale/status` | `tailscale_status_get` | _ts_cache; subprocess.run; is_file,open |
| `/api/theme/hermes` | `theme_hermes` | _HERMES_SKIN_CACHE; installer.hermes_root,pc.hermes_bin_candidates; subprocess.run; exists,glob,is_dir |
| `/api/updater/check` | `updater_check` | _release_cache; installer.cap_update_list; subprocess.run; exists,read_text |
| `/api/updater/rollback-info` | `updater_rollback_info` | subprocess.run; read_text |

## Three end-states, and what each costs

1. **Thin front door (what runs on `:3000` today).** Rust owns the ports, the UI, the
   WebSocket relay, auth/pairing, the autostart card and cheap reads; Flask owns everything
   stateful. Cost so far: one crate. Ceiling: Flask is still required for a working
   dashboard.
2. **Front door + stateless API (bucket 1's + 16 GETs + 27 writes + 6 static).** ~52 of 224
   routes answered locally; the relay is left for state and control. Cost: mostly mechanical
   Rust (each read is 20–60 lines), plus a shared rule for atomic writes. This does **not**
   remove the Python process.
3. **Flask gone.** Then the Rust side must own `live_context` (the 26 `proc_state` GETs:
   psutil-equivalent process walk, GPU vendor CLIs, Docker probes, metrics scrapes, with the
   same caches/TTLs) **and** the control plane (107 routes: `installer.py` is 8,005 lines of
   subprocess orchestration, `platform_compat.py` 1,074, `loaders/*` ~4,500, model downloads,
   backups, git/updater, firewall, Hermes integration). `app.py` alone is 19,548 lines.
   Total Python surface in the product: ~34k lines.

3b. **Replay instead of reimplement (D.10, shipped).** For the payload that is
   *Python's data* rather than machine state — Strata's catalog table, the token/energy
   ledger, loader detect reports — the shell keeps the last 200/JSON answer it relayed
   and serves those exact bytes when the port stops answering, marked `X-Manager-Stale`
   (+ `stale`/`stale_age_s` in any object body), for 30 minutes. Costs ~40 lines in the
   relay tee, no second copy of any table, and the card keeps showing facts the backend
   actually asserted. A cold shell with nothing remembered still returns the 502.

**Nothing about deployment argues for #3.** Linux runs it in a venv and `windows/prereqs.ps1`
installs a real interpreter (and refuses the Store stub), so a Python runtime is already a
requirement on both OSes. A single-binary story was never what the Rust port bought us: the
shell bought a **sub-second, 7.5 MB front door that survives the Python backend restarting**,
plus a shim and a window.

**Recommendation:** finish #2, then cherry-pick from #3 only where it makes the dashboard
better on its own — the cards that should keep rendering when the backend is down. That is
now the set: `/api/services` answered from the machine when the backend is down (D.8),
`/api/gpu` and `/api/system` answered from the machine **always** (D.6/D.9 built them as
fallbacks; E.5 promoted them), and `/api/models`, `/api/totals`, `/api/loaders` answered
from the backend's own last word (D.10). Full replacement is a rewrite of the product's other half; it needs a
reason stronger than language preference.

## D.6 — `proc_state` is not rewritten, it is *fallen back to*

`GET /api/gpu` stays a relay while the backend answers; the shell answers it from amdgpu
sysfs **only when the relay hits a connection error** (`proxy::forward_or` + `e.is_connect()`).
That is the rule the `proc_state` bucket needs: a live-state route rewritten to answer
always would silently disagree with the backend (its 1 h name cache, its 2 s poll caching,
rocm-smi's card names), and a fallback that also fires on a *bad* answer would hide a dying
manager. Names degrade to `AMD GPU <idx>`; numbers are live sysfs.

## E.5 — the D.6 rule reversed, on measurement

The D.6 rule above (live-state routes relay, and the rewrite only catches the dead backend)
was right about *why* it was risky — a second producer of live state can silently disagree
with the first — and the disagreement it feared was real and is now closed: the shell's
answer named cards `AMD GPU 0` where the backend named them `AMD Radeon AI PRO R9700`.
The shell now pays the same `rocm-smi --showproductname` call, on the same hourly cache, and
`tools/hot_poll_probe.py` compares the two answers field by field on the live box.

What changed the decision is the cost of keeping it. On this machine the dashboard's 2 s
polls cost the Python backend 4.17 ms of CPU per `/api/gpu` and 1.83 ms per `/api/system`,
to re-read kernel files and re-serialize the same dozen numbers. A route that is a
byte-comparable read of `/sys` is not really live state; it is a file read with a clock in
it. So both are answered locally on every request, and the relay is kept only for the case
the rewrite genuinely cannot serve (no amdgpu sysfs, or no `/proc`).

`GET /api/services` keeps the D.6 rule for the reason D.6 predicted: `watchdog` is
supervisor state in the backend's memory (restart timestamps, gave-up flags), not a file.
There the rewrite really would disagree, so the card keeps its history and pays 0.67 ms.

## D.7 groundwork — the probe comes before the assembly

`GET /api/services` needs one answer no file holds: the context window the engine
*actually runs*. `crates/manager-server/src/live_ctx.rs` mirrors `app.py:live_context`
(`/props` `n_ctx` → `/v1/models` `max_model_len` / `max_context_length` → configured
launch value; 1.2 s probes, 10 s per-key cache) and `installer._port_listening`
(listener-table snapshot → per-port cache → 0.35 s connect only if the table cannot be
read). The gate matters: without it a stopped card costs two timeouts instead of one
table read. D.8 assembles the payload on top of it.

## D.5 — the three that moved out of `file_read`

`GET /api/comfyui/logs`, `GET /api/media/backend/logs`, `GET
/api/model-access/friends` are answered in the shell now
(`crates/manager-server/src/home_logs.rs`, parity suite
`tests/test_shell_parity_home_logs.py`). Two findings worth keeping, because
both are the kind of thing a bulk rewrite flattens:

* the two log routes **disagree on their default line count** (ComfyUI 200, media
  backends 300) and on a missing file (ComfyUI: `success: false` with a launch
  hint; media backend: `success: true` with empty logs);
* `_friends_load` wraps its read in a bare `except`, so a missing store, an empty
  file, `not json at all` and a top-level object are all `[]` — four cases that
  look like errors and are not.

`/api/media/backend/logs` also pins `installer.MEDIA_BACKENDS`'s 13 keys as Rust
literals, with a test that fails if installer.py adds one — a whitelist that
silently falls behind would 400 a card the dashboard can launch.
