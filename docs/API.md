# LLM-Manager HTTP API

Base URL: `http://<host>:9000` (the backend). Everything below lives under
`/api/`. All responses are JSON with `"success": true/false` unless noted
(the backup download returns a file).

This document covers the endpoints scripts and integrations are expected to
use. The UI uses more (installers, benchmarks, media gallery); those are
listed in the appendix and documented in `app.py` next to each route.

## Authentication

Set in `config/security.env` (see `config/security.env.example`):

- **No `MANAGER_TOKEN`** — the API only answers **loopback** (localhost,
  including the :3000 frontend proxy and CLI tools). Any other source gets
  403 with a hint.
- **`MANAGER_TOKEN` set** — LAN requests must carry the token as the
  `X-Manager-Token` header or a `?token=*** Local requests (curl on the
  same machine) never need it. Wrong tokens from remote are throttled.

Browser-only walls also apply (cross-site `Sec-Fetch-Site`, foreign
`Origin`, DNS-rebinding `Host`): curl/urllib never send those headers, so
scripts are unaffected.

```bash
curl -s -H "X-Manager-Token: $MANAGER_TOKEN" http://lan-host:9000/api/services
```

A tiny stdlib CLI for most of this doc: `scripts/llmctl.py` (see below).

## Services

### `GET /api/services`
All service cards keyed by service key. Each value:

```json
{
  "status": "running | stopped | starting | stopping | error",
  "pid": 1234, "port": 8080, "port_accessible": true,
  "cpu_percent": 3.1, "memory_mb": 1234.5, "gpu_memory_mb": 18000.0,
  "uptime": "2026-12-08 14:02:11", "uptime_seconds": 3600,
  "message": "…", "name": "…", "watchdog": {…}
}
```

Services with a crash in the current window also carry `"watchdog"`.

### Lifecycle
| Route | Notes |
|---|---|
| `POST /api/service/<key>/start` | body optional; launch overrides go in the body (see config route) |
| `POST /api/service/<key>/stop` | graceful, SIGKILL after grace |
| `POST /api/service/<key>/remove` | stops then deletes the card |
| `POST /api/stop_all` | stops every running service |
| `GET  /api/service/<key>/config` | the service definition from services.json |
| `POST /api/service/<key>/vram\|/context\|/max-model-len\|/gpus\|/kv-cache\|/cpu-offload\|/reset-params` | launch-option knobs; take `{"value": …}` (gpus: list) |
| `GET/POST /api/service/<key>/perf-presets` · `perf-preset` | benchmark arms |
| `POST /api/service/<key>/settings` | supervisor knobs: `{"restart_on_crash": true/false}` (persisted) |

## Logs

- `GET /api/service/<key>/logs?lines=200` → `{"logs": "…"}` (tail)
- `GET /api/manager/logs?lines=200` → the Manager's own log

Logs of running services are size-capped automatically (copytruncate,
default 12 MB cap → keep newest 6 MB); see Watchdog.

## Watchdog & alerts

The backend thread supervises every card: crash → auto-restart through the
normal start path, max 5 restarts per 30 min, then it gives up and says so.
Manual stops are never treated as crashes.

| Route | Notes |
|---|---|
| `GET /api/watchdog` | `{"services": {key: {"status", "restart_on_crash", "restarts", "gaveup", "last_cause"} \| null}, "log_max_mb": 12}` — `null` until the first observation |
| `POST /api/service/<key>/settings` | toggle per card: `{"restart_on_crash": false}` |
| `GET /api/alerts` | `{"config": {"enabled", "webhook_url", "disk_min_gb"}, "history": [{"ts", "title", "body"}]}` (last 30, newest first) |
| `POST /api/alerts` | set `enabled`, `webhook_url`, `disk_min_gb` (1–500); `{"test": true}` sends a test alert → `"test_sent"` |

Webhook delivery: Slack/Discord webhooks get JSON, anything else (ntfy,
DIY) a plain-text POST. Same alert tag has a 60 s cooldown. Alerts are also
raised for low free disk (under `disk_min_gb`, default 10 GB).

## Cloud endpoints

The Cloud card talks to OpenAI-compatible **remote** providers (OpenRouter,
DeepSeek, a friend's server…). Not service cards: no start/stop scripts, no
watchdog, no GPU budget. Endpoints live in `config/cloud.json` (gitignored —
it stores API keys) and chat is **proxied by the backend**, so the browser
never sees a key and provider CORS never applies. Health = `GET {base}/models`,
cached 10 s per endpoint.

| Route | Notes |
|---|---|
| `GET /api/cloud` | `{"endpoints": [{"id","name","base_url","provider","model","has_key","key_hint","chat_harness"}], "providers": [{id,label,base_url,key_page}], "probes": {id: probe\\|null}}` — `key_hint` is the last 4 chars only; the raw key never leaves the backend; `provider` is the preset id (or `custom`, auto-detected from the host); `chat_harness` is the frontend the Launch button opens (`hermes` default, or `opencode`/`openclaw`/`openhands`) |
| `POST /api/cloud/add` | `{provider}` alone + `{api_key}` is enough for a preset (base_url and name come from the preset); or `{name, base_url, api_key, model?}` for any OpenAI-compatible URL; `provider`/`base_url` may also be combined to point a preset at a proxy; http(s) only, base normalized to `…/v1`; max 12 endpoints → `{id", "endpoint"}` |
| `POST /api/cloud/set` | `{"id", ["model"], ["harness"]}` — persist the card's default model and/or launch frontend (switching frontend stops the old harness process); unknown id 404, unknown harness 400 |
| `POST /api/cloud/remove` | `{"id"}` |
| `GET /api/cloud/probe/<id>` | `{ok", "models": [ids], "model_tiers": {id: free\\|paid}, "model_limits": {id: {rpm, rpd}}, "latency_ms", "error"}`; live `GET base/v1/models` list, curated per provider (non-chat families stripped; tiers only where the provider has a stated convention); `?force=1` bypasses the 10 s cache |
| `GET /api/hermes/webapp-link?cloud=<id>` | launch link for a full chat on this endpoint (`[&model=]` override, `[&force=1]` skips the probe pre-flight); unknown id 400, failed probe 503 with reason. `chat_harness=hermes` → one-time Hermes profile `cloud-<id>` bound to the exact model; other harnesses → that frontend is started pointed at the provider and its URL is returned (`{"url", "harness"}`) |
| `POST /api/cloud/chat` | `{id", "model", "messages": [{role, content}], "max_tokens"?}` → `{content", "model", "usage", "finish_reason"}`; history trimmed to last 32 msgs / 16 k chars each, 90 s provider timeout, provider errors surface as 502 with the provider code |

## Backup / restore / self-update

| Route | Notes |
|---|---|
| `GET /api/backup` | downloads `stack-<ts>.tar.gz` (config + generated scripts + VERSION) |
| `GET /api/backups` | `{"backups": [{"name","size","created"}]}` incl. daily autos (14 kept) |
| `POST /api/backup/restore` | `{"name": "…"}` **or** multipart `file=` upload; snapshots config first, then **restarts the backend** — poll `GET /api/system` until `boot_time` changes |
| `GET /api/updater/check` · `POST /api/updater/apply` | GitHub self-update (auto-rolls-back if the new build is unhealthy) |
| `GET /api/updater/rollback-info` · `POST /api/updater/rollback` | git-based rollback of the whole app |

## Metrics & totals

- `GET /api/service/<key>/metrics` — throughput history for the charts
- `GET /api/service/<key>/vllm_metrics` — raw vLLM counters
- `GET/POST /api/service/<key>/shim` — metrics shim control
- `GET /api/totals` · `POST /api/totals/reset` · `DELETE /api/totals/archives[/<i>]`
- `GET /api/gpu` — rocm-smi snapshot

## System & misc

- `GET /api/system` — host info incl. `boot_time` (epoch; changes on restart —
  use it to detect a backend restart)
- `GET /api/manager/version` · `POST /api/manager/restart`
- `GET /api/loaders` — backend loader catalog
- `POST /api/services/generate` — create a service card from loader + params
- `GET /api/models` · `/api/models/scan` · `/api/models/map` — model inventory
- `GET /api/hermes/current` · `POST /api/hermes/switch` — chat-harness wiring
- `POST /api/litellm/router` — regenerate the LiteLLM gateway's routes from
  live state (running services → `svc-<key>`, saved cloud endpoints →
  `cloud-<id>` fallbacks) and bounce the proxy (`{"restart": false}` skips
  the bounce). Routes also regenerate on every gateway start.

## `scripts/llmctl.py`

Stdlib-only CLI over the endpoints above (no dependencies, python3 only):

```bash
scripts/llmctl.py services                    # table of cards + status
scripts/llmctl.py start <key> / stop <key> / stop-all
scripts/llmctl.py logs <key> [-n 200]
scripts/llmctl.py watchdog                    # restart counters, policy
scripts/llmctl.py wd <key> --on | --off       # per-card auto-restart
scripts/llmctl.py alerts                      # config + recent alerts
scripts/llmctl.py alerts-set [--on|--off] [--url …] [--disk 20] [--test]
scripts/llmctl.py backups / backup [file] / restore <name>
scripts/llmctl.py version / system / restart
scripts/llmctl.py generate-help <loader>      # params a loader accepts
```

Point it at another machine / token with env vars:
`LLM_URL=http://host:9000 LLM_TOKEN=*** scripts/llmctl.py …`
(localhost needs no token). `restore` waits for the backend to come back.

## Appendix — UI-only groups

Installers (`/api/installer/*` for vllm, hermes, comfyui, lmstudio, strata,
paiton, radiance, ollama, codex/aider/opencode/openclaw/openhands/vcc,
media backends, model downloads), benchmarks (`/api/benchmarks/*`), media
gallery (`/api/media/*`), model map (`/api/models/map/*`), chat harness
(`/api/services/<key>/chat-harness`), chat order / card order
(`/api/chat-order`, `/api/card-order`), autostart (`/api/autostart`).
Behavior is documented inline in `app.py` next to each route.