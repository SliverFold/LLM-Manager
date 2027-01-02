# Write-route ledger — who answers every non-GET route

_Generated from `app.py`'s own `@app.route` decorators and every `.route(...)`
registration in `crates/manager-server/src/*.rs`, including a router a module builds
for itself and `lib.rs` mounts with `.nest(prefix, module::routes())`. Registering a
verb on a path IS the answer — axum's `fallback` inside a route layer only runs for
the verbs that layer does not carry — so a route counts as SHELL when the shell
registers its method, and as RELAY when it falls through to
`/api/{*rest} -> any(api_any)`. Regenerate with `tools/gen_route_ledger.py`._

**120 answered by the shell · 20 relayed to the Python backend · 140 non-GET routes**

| route | app.py handler | body | answers | why |
|---|---|---|---|---|
| `/api/alerts` POST | `set_alerts` | 39 ln | SHELL | `alerts_write::handle_set` answers in the shell |
| `/api/alerts/raise` POST | `raise_alert_from_shell` | 12 ln | SHELL | `alerts_bell::handle_raise` answers in the shell |
| `/api/auth/clear-token` POST | `auth_clear_token_post` | 6 ln | SHELL | `auth_write::handle_clear_token` answers in the shell |
| `/api/auth/set-token` POST | `auth_set_token_post` | 11 ln | SHELL | `auth_write::handle_set_token` answers in the shell |
| `/api/auth/wall-local` POST | `auth_wall_local_post` | 45 ln | SHELL | `auth_write::handle_wall_local` answers in the shell |
| `/api/autostart` POST | `set_autostart` | 87 ln | SHELL | `autostart::handle_post` answers in the shell (falls back to the backend only if the shell has no config tree of its own) |
| `/api/backup/restore` POST | `restore_stack_backup` | 91 ln | RELAY | not registered — the generic relay answers |
| `/api/basalt/bench` POST | `basalt_bench_start` | 5 ln | RELAY | not registered — the generic relay answers |
| `/api/basalt/bench/apply` POST | `basalt_bench_apply` | 11 ln | SHELL | `basalt::handle_bench_apply` answers in the shell |
| `/api/basalt/opencode` POST | `basalt_opencode_register` | 18 ln | SHELL | `basalt::handle_opencode_post` answers in the shell |
| `/api/basalt/options` POST | `basalt_options_set` | 10 ln | SHELL | `basalt::handle_options_post` answers in the shell |
| `/api/benchmarks/run` POST | `benchmarks_run` | 80 ln | RELAY | not registered — the generic relay answers |
| `/api/card-order` POST | `set_card_order` | 11 ln | SHELL | `config_write::handle_set_card_order` answers in the shell |
| `/api/chat-order` POST | `set_chat_order` | 17 ln | SHELL | `config_write::handle_set_chat_order` answers in the shell (falls back to the backend only if the shell has no config tree of its own) |
| `/api/cloud/add` POST | `cloud_add` | 34 ln | SHELL | `cloud_write::handle_add` answers in the shell |
| `/api/cloud/chat` POST | `cloud_chat` | 50 ln | SHELL | `cloud_write::handle_chat` answers in the shell |
| `/api/cloud/remove` POST | `cloud_remove` | 28 ln | SHELL | `cloud_write::handle_remove` answers in the shell |
| `/api/cloud/set` POST | `cloud_set` | 35 ln | SHELL | `cloud_write::handle_set` answers in the shell |
| `/api/comfyui/start` POST | `start_comfyui` | 150 ln | SHELL | `comfyui::handle_start` answers in the shell |
| `/api/comfyui/stop` POST | `stop_comfyui` | 34 ln | SHELL | `comfyui::handle_stop` answers in the shell |
| `/api/diagnostics/bundle` POST | `diagnostics_bundle` | 117 ln | RELAY | not registered — the generic relay answers |
| `/api/frontends/compaction` POST | `set_frontends_compaction` | 35 ln | SHELL | `hermes_write::handle_compaction` answers in the shell |
| `/api/gateway/name` POST | `gateway_name_set` | 38 ln | SHELL | `gateway_routes::handle_gateway_name` answers in the shell |
| `/api/gateway/routes-changed` POST | `gateway_routes_changed_from_shell` | 12 ln | RELAY | loopback-only by design — the shell calls it to debounce app.py's gateway route-table resync |
| `/api/hermes/context` POST | `set_hermes_context` | 46 ln | SHELL | `hermes_cli_write::handle_context` answers in the shell |
| `/api/hermes/desktop/launch` POST | `hermes_desktop_launch` | 5 ln | SHELL | `hermes_write::handle_desktop_launch` answers in the shell |
| `/api/hermes/profiles/remove` POST | `hermes_profiles_remove` | 24 ln | SHELL | `hermes_cli_write::handle_profiles_remove` answers in the shell |
| `/api/hermes/profiles/vcc` POST | `hermes_profiles_vcc` | 40 ln | SHELL | `hermes_write::handle_profiles_vcc` answers in the shell |
| `/api/hermes/switch` POST | `switch_hermes_port` | 66 ln | SHELL | `hermes_cli_write::handle_switch` answers in the shell |
| `/api/hermes/webapp-access` POST | `set_webapp_access` | 155 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/aider` POST | `install_aider_cli` | 6 ln | SHELL | `installer_jobs::handle_aider` answers in the shell |
| `/api/installer/cancel` POST | `installer_cancel` | 21 ln | SHELL | `installer_jobs::handle_cancel` answers in the shell |
| `/api/installer/codex` POST | `install_codex_cli` | 6 ln | SHELL | `installer_jobs::handle_codex` answers in the shell |
| `/api/installer/comfyui` POST | `install_comfyui` | 6 ln | SHELL | `installer_jobs::handle_comfyui` answers in the shell |
| `/api/installer/comfyui/download` POST | `download_comfyui_model` | 7 ln | SHELL | `installer_jobs::handle_comfy_download` answers in the shell |
| `/api/installer/docker` POST | `installer_docker` | 10 ln | SHELL | `installer_jobs::handle_docker` answers in the shell |
| `/api/installer/gateway/restart` POST | `restart_hermes_gateway` | 22 ln | SHELL | `gateway_routes::handle_gateway_restart` answers in the shell |
| `/api/installer/guidellm` POST | `install_guidellm` | 6 ln | SHELL | `installer_jobs::handle_guidellm` answers in the shell |
| `/api/installer/hermes` POST | `install_hermes` | 5 ln | SHELL | `installer_jobs::handle_hermes` answers in the shell |
| `/api/installer/hermes-desktop` POST | `install_hermes_desktop` | 5 ln | SHELL | `installer_jobs::handle_hermes_desktop` answers in the shell |
| `/api/installer/intel` POST | `install_intel` | 7 ln | SHELL | `installer_jobs::handle_intel` answers in the shell |
| `/api/installer/llamacpp` POST | `install_llamacpp` | 6 ln | SHELL | `installer_jobs::handle_llamacpp` answers in the shell |
| `/api/installer/llamacpp-model` POST | `llamacpp_model` | 6 ln | SHELL | `installer_jobs::handle_llamacpp_model` answers in the shell |
| `/api/installer/llamafactory` POST | `install_llamafactory` | 8 ln | SHELL | `installer_jobs::handle_llamafactory` answers in the shell |
| `/api/installer/lmstudio` POST | `install_lmstudio` | 5 ln | SHELL | `installer_jobs::handle_lmstudio` answers in the shell |
| `/api/installer/lmstudio-model` POST | `lmstudio_model` | 6 ln | SHELL | `installer_jobs::handle_lmstudio_model` answers in the shell |
| `/api/installer/media/adopt` POST | `adopt_media_model` | 10 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/media/download` POST | `download_media_model` | 6 ln | SHELL | `installer_jobs::handle_media_download` answers in the shell |
| `/api/installer/media/install` POST | `install_media_backend` | 9 ln | SHELL | `installer_jobs::handle_media_install` answers in the shell |
| `/api/installer/model-delete` POST | `delete_model_files` | 17 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/ollama` POST | `install_ollama` | 6 ln | SHELL | `installer_jobs::handle_ollama` answers in the shell |
| `/api/installer/ollama-model` POST | `ollama_model` | 6 ln | SHELL | `installer_jobs::handle_ollama_model` answers in the shell |
| `/api/installer/openclaw` POST | `install_openclaw` | 5 ln | SHELL | `installer_jobs::handle_openclaw` answers in the shell |
| `/api/installer/opencode` POST | `install_opencode` | 5 ln | SHELL | `installer_jobs::handle_opencode` answers in the shell |
| `/api/installer/openhands` POST | `install_openhands` | 5 ln | SHELL | `installer_jobs::handle_openhands` answers in the shell |
| `/api/installer/openviking` POST | `install_openviking` | 7 ln | SHELL | `installer_jobs::handle_openviking` answers in the shell |
| `/api/installer/openviking/autostart` POST | `installer_openviking_autostart` | 9 ln | SHELL | `openviking::handle_autostart` answers in the shell |
| `/api/installer/openviking/mode` POST | `installer_openviking_mode` | 18 ln | SHELL | `openviking::handle_mode_post` answers in the shell |
| `/api/installer/openviking/toggle` POST | `installer_openviking_toggle` | 10 ln | SHELL | `openviking::handle_toggle` answers in the shell |
| `/api/installer/paiton` POST | `install_paiton` | 10 ln | SHELL | `installer_jobs::handle_paiton_install` answers in the shell |
| `/api/installer/paiton-download` POST | `download_paiton` | 8 ln | SHELL | `installer_jobs::handle_paiton_download` answers in the shell |
| `/api/installer/paiton/restart` POST | `restart_paiton_endpoint` | 3 ln | SHELL | `media_docker::handle_paiton_restart` answers in the shell |
| `/api/installer/paiton/stop` POST | `stop_paiton_endpoint` | 3 ln | SHELL | `media_docker::handle_paiton_stop` answers in the shell |
| `/api/installer/paiton/uninstall` POST | `uninstall_paiton_endpoint` | 7 ln | SHELL | `media_docker::handle_paiton_uninstall` answers in the shell |
| `/api/installer/paiton/update` POST | `update_paiton_endpoint` | 4 ln | SHELL | `media_docker::handle_paiton_update` answers in the shell |
| `/api/installer/qwen` POST | `install_qwen_tools` | 7 ln | SHELL | `installer_jobs::handle_qwen` answers in the shell |
| `/api/installer/radiance` POST | `install_radiance` | 8 ln | SHELL | `installer_jobs::handle_radiance_install` answers in the shell |
| `/api/installer/radiance/download` POST | `download_radiance_model` | 6 ln | SHELL | `installer_jobs::handle_radiance_download` answers in the shell |
| `/api/installer/radiance/uninstall` POST | `uninstall_radiance_endpoint` | 6 ln | SHELL | `media_docker::handle_radiance_uninstall` answers in the shell |
| `/api/installer/searxng` POST | `installer_searxng` | 6 ln | SHELL | `installer_jobs::handle_searxng` answers in the shell |
| `/api/installer/searxng/engines` POST | `installer_searxng_engines_apply` | 9 ln | SHELL | `searxng::handle_engines_post` answers in the shell |
| `/api/installer/searxng/toggle` POST | `installer_searxng_toggle` | 9 ln | SHELL | `searxng::handle_toggle` answers in the shell |
| `/api/installer/strata` POST | `install_strata` | 9 ln | SHELL | `installer_jobs::handle_strata_install` answers in the shell |
| `/api/installer/strata/download` POST | `download_strata_model` | 8 ln | SHELL | `installer_jobs::handle_strata_download` answers in the shell |
| `/api/installer/uninstall` POST | `uninstall` | 14 ln | SHELL | `installer_jobs::handle_uninstall` answers in the shell |
| `/api/installer/unsloth` POST | `install_unsloth` | 8 ln | SHELL | `installer_jobs::handle_unsloth` answers in the shell |
| `/api/installer/unsloth-model` POST | `unsloth_model` | 7 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/update` POST | `update_tool` | 17 ln | SHELL | `installer_jobs::handle_update` answers in the shell |
| `/api/installer/update-all` POST | `update_all_start` | 8 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/update-all/cancel` POST | `update_all_cancel` | 5 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/update-all/scan` POST | `update_all_scan_start` | 8 ln | RELAY | not registered — the generic relay answers |
| `/api/installer/vcc` POST | `install_vcc` | 7 ln | SHELL | `installer_jobs::handle_vcc` answers in the shell |
| `/api/installer/vcc/engine` POST | `set_vcc_engine_endpoint` | 6 ln | SHELL | `hermes_write::handle_vcc_engine` answers in the shell |
| `/api/installer/vllm` POST | `install_vllm` | 6 ln | SHELL | `installer_jobs::handle_vllm` answers in the shell |
| `/api/installer/vllm-model` POST | `vllm_model` | 6 ln | SHELL | `installer_jobs::handle_vllm_model` answers in the shell |
| `/api/litellm/router` POST | `litellm_router_regenerate` | 31 ln | RELAY | not registered — the generic relay answers |
| `/api/manager/restart` POST | `restart_manager` | 27 ln | SHELL | `updater_write::handle_restart_manager` answers in the shell |
| `/api/media/backend/start` POST | `media_backend_start` | 85 ln | SHELL | `media_run::handle_media_backend_start` answers in the shell |
| `/api/media/backend/stop` POST | `media_backend_stop` | 26 ln | SHELL | `media_run::handle_media_backend_stop` answers in the shell |
| `/api/media/gallery/reveal` POST | `media_gallery_reveal` | 4 ln | SHELL | `handle_reveal` answers in the shell |
| `/api/media/gallery/trash` POST | `media_gallery_trash` | 12 ln | SHELL | `handle_trash` answers in the shell |
| `/api/media/paiton/start` POST | `paiton_media_start` | 35 ln | SHELL | `media_docker::handle_paiton_start` answers in the shell |
| `/api/media/radiance/start` POST | `radiance_media_start` | 34 ln | SHELL | `media_docker::handle_radiance_start` answers in the shell |
| `/api/media/stop` POST | `media_stop` | 19 ln | SHELL | `media_docker::handle_media_stop` answers in the shell |
| `/api/model-access/db` POST | `model_access_db` | 51 ln | RELAY | not registered — the generic relay answers |
| `/api/model-access/friend` POST | `model_access_friend_mint` | 36 ln | SHELL | `model_access::handle_friend_mint` answers in the shell |
| `/api/model-access/friend/revoke` POST | `model_access_friend_revoke` | 10 ln | SHELL | `model_access::handle_friend_revoke` answers in the shell |
| `/api/model-access/key` POST | `model_access_key_mint` | 46 ln | SHELL | `model_access::handle_key_mint` answers in the shell |
| `/api/model-access/key/delete` POST | `model_access_key_delete` | 10 ln | SHELL | `model_access::handle_key_delete` answers in the shell |
| `/api/model-tools/<tool>/connect` POST | `connect_model_tool` | 13 ln | RELAY | not registered — the generic relay answers |
| `/api/models/map/delete` POST | `model_map_delete` | 60 ln | SHELL | `model_write::handle_map_delete` answers in the shell |
| `/api/models/map/ignore` POST | `model_map_ignore` | 12 ln | SHELL | `model_write::handle_map_ignore` answers in the shell |
| `/api/models/map/reveal` POST | `models_map_reveal` | 6 ln | SHELL | `map_system::handle_map_reveal` answers in the shell |
| `/api/models/scan` POST | `start_model_scan` | 6 ln | SHELL | `model_scan::handle_start` answers in the shell |
| `/api/models/scan-roots` POST | `model_scan_roots_update` | 25 ln | SHELL | `model_write::handle_scan_roots` answers in the shell |
| `/api/peers/<pid>/forget` POST | `peers_forget` | 1 ln | SHELL | `peers::handle_forget` answers in the shell |
| `/api/peers/<pid>/retry` POST | `peers_retry` | 2 ln | SHELL | `peers::handle_retry` answers in the shell |
| `/api/peers/add` POST | `peers_add` | 3 ln | SHELL | `peers::handle_add` answers in the shell |
| `/api/peers/pair` POST | `peers_pair` | 3 ln | SHELL | `peers::handle_pair` answers in the shell |
| `/api/phone-access` POST | `phone_access_set` | 69 ln | SHELL | `auth_write::handle_phone_access_set` answers in the shell |
| `/api/phone-access/rotate` POST | `phone_access_rotate` | 15 ln | SHELL | `auth_write::handle_phone_access_rotate` answers in the shell |
| `/api/service/<service_key>/config` POST | `save_service_config` | 19 ln | SHELL | `service_cfg::card_config` answers in the shell |
| `/api/service/<service_key>/context` POST | `set_service_context` | 32 ln | SHELL | `service_cfg::context` answers in the shell |
| `/api/service/<service_key>/cpu-offload` POST | `set_service_cpu_offload` | 33 ln | SHELL | `service_cfg::cpu_offload` answers in the shell |
| `/api/service/<service_key>/gpus` POST | `set_service_gpus` | 85 ln | SHELL | `service_cfg::gpus` answers in the shell (falls back to the backend only if the shell has no config tree of its own) |
| `/api/service/<service_key>/kv-cache` POST | `set_service_kv_cache` | 26 ln | SHELL | `service_cfg::kv_cache` answers in the shell |
| `/api/service/<service_key>/max-model-len` POST | `set_service_max_model_len` | 28 ln | SHELL | `service_cfg::max_model_len` answers in the shell |
| `/api/service/<service_key>/perf-preset` POST | `set_service_perf_preset` | 41 ln | SHELL | `service_cfg::perf_preset` answers in the shell |
| `/api/service/<service_key>/remove` POST | `remove_service` | 67 ln | RELAY | not registered — the generic relay answers |
| `/api/service/<service_key>/reset-params` POST | `reset_service_params` | 14 ln | SHELL | `service_cfg::reset_params` answers in the shell |
| `/api/service/<service_key>/settings` POST | `set_service_settings` | 10 ln | SHELL | `service_cfg::settings` answers in the shell |
| `/api/service/<service_key>/shim` POST | `set_service_shim` | 16 ln | SHELL | `service_cfg::shim_toggle` answers in the shell (falls back to the backend only if the shell has no config tree of its own) |
| `/api/service/<service_key>/start` POST | `start_service` | 325 ln | SHELL | `launcher::handle_start` answers in the shell |
| `/api/service/<service_key>/stop` POST | `stop_service` | 121 ln | SHELL | `launcher::handle_stop` answers in the shell |
| `/api/service/<service_key>/stop-harness` POST | `stop_harness_from_shell` | 8 ln | RELAY | loopback-only by design — the shell calls it so app.py can stop the chat harness processes it launched |
| `/api/service/<service_key>/strata-params` POST | `set_service_strata_params` | 96 ln | SHELL | `service_cfg::strata_params` answers in the shell |
| `/api/service/<service_key>/vram` POST | `set_service_vram` | 29 ln | SHELL | `service_cfg::vram` answers in the shell |
| `/api/services/<service_key>/chat-harness` POST | `set_chat_harness` | 15 ln | SHELL | `service_cfg::chat_harness` answers in the shell (falls back to the backend only if the shell has no config tree of its own) |
| `/api/services/generate` POST | `generate_service` | 87 ln | RELAY | not registered — the generic relay answers |
| `/api/settings` POST | `update_settings` | 37 ln | SHELL | `settings_write::handle_update` answers in the shell |
| `/api/shim/ensure-from-shell` POST | `ensure_shim_from_shell` | 13 ln | RELAY | not registered — the generic relay answers |
| `/api/stop_all` POST | `stop_all` | 10 ln | SHELL | `launcher::handle_stop_all` answers in the shell |
| `/api/tailscale/serve` POST | `tailscale_serve_post` | 72 ln | SHELL | `tailscale::handle_serve_post` answers in the shell |
| `/api/theme/hermes` POST | `theme_hermes_set` | 28 ln | SHELL | `hermes_cli_write::handle_theme_set` answers in the shell |
| `/api/totals/archives` DELETE | `clear_totals_archives` | 12 ln | SHELL | `totals_ledger::handle_archives_clear` answers in the shell |
| `/api/totals/archives/<int:index>` DELETE | `delete_totals_archive` | 14 ln | SHELL | `totals_ledger::handle_archive_delete` answers in the shell |
| `/api/totals/reset` POST | `reset_totals` | 88 ln | SHELL | `totals_ledger::handle_reset` answers in the shell |
| `/api/updater/apply` POST | `updater_apply` | 53 ln | SHELL | `updater_write::handle_apply` answers in the shell |
| `/api/updater/rollback` POST | `updater_rollback` | 66 ln | SHELL | `updater_write::handle_rollback` answers in the shell |
| `/api/vllm/estimate-max-context` POST | `estimate_max_context` | 601 ln | RELAY | not registered — the generic relay answers |

## What the relayed routes are

- **1 process-control routes** (per-card `start`/`stop`, `stop_all`, ComfyUI,
  media backends, endpoint restarts, benchmark runs). Today these need the backend's
  in-process state: `stop_service` (app.py:4438) writes the in-memory `WATCHDOG` table
  so a requested stop is not read as a crash, and reaches `_stop_harness` (the chat-
  harness registry), `_totals_flush_now` (the totals ledger) and
  `_litellm_routes_may_have_changed` (the gateway route table), while
  `_watchdog_tick` (app.py:4034) restarts cards it sees die. Two supervisors would
  fight, so the rule was never "processes are impossible" — it was one supervisor per
  card. The watchdog is shell-owned (F.2) and card start/stop is on the list now.
- **6 installer routes** (`/api/installer/**`): long subprocess jobs — docker
  builds, venv creation, download threads with progress state, post-install model
  registration — plus a job table the UI polls. Their read sides (last-logs, the
  Radiance model catalog, status snapshots) are already answered by the shell, and so
  is the install/update job engine itself (P.3, `MANAGER_JOBS_OWNER=shell`: the ledger,
  worker, argv and cancel live in `installer_jobs.rs`, and the shell merges the
  backend's remaining families — model downloads, benchmark runs, update-all — into
  the job list and relays their cancels). What is left relayed is those other families.
- **13 small config/JSON writes**: the portable backlog — each one a validated
  body plus an atomic file rewrite, or a CLI subprocess whose sibling routes the shell
  already runs. `tools/write_route_triage.py` ranks them by what the handler's call
  closure touches; its `pure` column is a first filter, not a verdict —
  `/api/models/scan` and `/api/installer/vllm` read as `pure` because the subprocess
  work sits behind names the tagger does not know, so each route still gets its body
  read before it is ported.

## How to regenerate

```
python3 tools/gen_route_ledger.py app.py crates/manager-server/src/lib.rs \
        docs/route_ledger.md
```
