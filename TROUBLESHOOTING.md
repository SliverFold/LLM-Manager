# Troubleshooting

Quick fixes for the failures people actually hit. When a card is red, the
`watchdog` / `alerts` dialog (bell button, top right) usually already says
why — crash cause + last log line included.

## First checks

```bash
systemctl --user status vllm-manager-backend vllm-manager-frontend
curl -s http://127.0.0.1:9000/api/system | head -5    # backend alive?
ss -tlnp | grep -E ':9000|:3000'                       # who holds the ports
```

| Port | What runs there |
|---|---|
| 9000 | Flask backend (API + the dashboard's data) |
| 3000 | Next.js frontend (the page you open) |
| 8001–8999 | your model services (each card shows its port) |
| 45987 | LM Studio engine (fixed) |
| 46987 | llama.cpp metrics shim (feeds the throughput chart) |

NEVER restart `app-vllm\x2dmanager@*.service` — that is a KDE autostart unit
that happens to have a similar name; it runs Firefox, not the Manager.

## White screen / "Connection failed" page at :3000

- Backend down: `systemctl --user restart vllm-manager-backend`.
- You set `MANAGER_TOKEN` but opened the bare address: use
  `http://<host>:3000/?token=<MANAGER_TOKEN>` once — the token is then kept
  in the browser.
- Page looks stale after an update: hard refresh (Ctrl+Shift+R); the
  frontend rebuild changes chunk hashes.

## 403 "only serves localhost"

No `MANAGER_TOKEN` set → the backend intentionally refuses non-localhost
callers. Copy `config/security.env.example` to `config/security.env`, set a
token, restart the backend. Other 403 texts (`cross-site browser request`,
`Origin is not the Manager dashboard`, `Host is not a local address`) are
the CSRF/DNS-rebinding walls — they mean something other than the dashboard
is trying to call the API.

## A card won't start / flaps back to stopped

- Open the card's log (log icon) or `scripts/llmctl.py logs <key> -n 200`.
- The watchdog auto-restarts crashes up to 5 times / 30 min, then **gives
  up** (bell dialog shows `gave up`, cause, restart count). Re-start it
  manually to reset the counter.
- `last_cause: OOM / out of memory / not enough space on card` → the model
  doesn't fit the VRAM you allocated. Lower %VRAM / context on the card, or
  free the other card: check `rocm-smi --showmeminfo vram` — on this box the
  cards are gfx1201 (R9700 + RX 9070), ROCm preview builds required;
  loaders already pick `rocm-gfx120x` images for container backends.
- Port taken: the card's port belongs to another service
  (`ss -tlnp | grep :8000`). Edit the port in the card config; note
  `next_free_port` may hand back 8000 which the Paiton big-brain owns.
- Auto-restart per card can be switched off in the bell dialog
  (`scripts/llmctl.py wd <key> --off` for scripts).

## A service died and nothing restarted

Check the bell dialog: auto-restart off for that card, or the window is
already spent (gave up). `scripts/llmctl.py watchdog` shows counters. The
watchdog never fights manual stops — if you stopped it, that's final.

## LocalAI chat app: "No chat model" or a proxy model missing from the picker

The chat app only lists models whose capabilities include chat. Manager-linked
proxy models declare `known_usecases: [chat, llm]` in
`~/localai/models/manager-<key>.yaml` — if that key is missing (hand-edited
config, old Manager version), the model loads and answers on `/v1` but stays
out of the picker. Check `curl -s http://127.0.0.1:8081/api/models/capabilities`
— the model should show `FLAG_CHAT`/`FLAG_LLM`; re-click **Connect chat app to
Hermes** on the card to regenerate the config. "The context window of this
model is too small" → the chat app needs ≥24k tokens for tool-equipped chats;
click **Set the window to 32768** in the banner.

## LiteLLM Gateway: "Nothing to route", or a model missing from `/v1/models`

The gateway's model list is **generated**, not hand-written: it comes from the
cards that are *listening* plus the saved Cloud endpoints, regenerated right
before every start (and by `POST /api/litellm/router`). A card that stopped or
crashed after the last generation leaves a dead `svc-…` route — restart the
gateway from its card, or hit **Regenerate** (`curl -X POST
http://127.0.0.1:9000/api/litellm/router`). "Nothing to route" simply means no
service is running *and* no cloud endpoint is saved. Requests answering `401` →
use the master key from `~/litellm/manager.key` as the bearer token (the
gateway is never an open relay). A chat harness picked on **LiteLLM Gateway**
refuses to open when the card's engine is down — that's deliberate: the
gateway would otherwise silently answer from Cloud instead of your GPU. The
generated `~/litellm/config.yaml` contains your cloud API keys — keep it at
`0600` (the Manager sets it) and never commit it.

## Logs ate the disk / logs too big to open

Service logs are capped automatically (default 12 MB → keep newest 6 MB,
copytruncate so running writers are never killed). Tune with `LOG_MAX_BYTES`
in `app.py`. The Manager's own log: `~/logs/vllm_manager.log`; per-service:
the `log_file` path on each card's config.

## Bad update

The updater snapshots before applying and auto-rolls-back if the new build
never becomes healthy. Manual: Update button → Roll back, or
`scripts/llmctl.py` + `git -C ~/LLM-Manager log --oneline` for surgery.
Whole-config safety net: Backup dialog (`/api/backups`, daily autos kept).

## Units don't come back after reboot

```bash
loginctl enable-linger $USER   # keeps user services alive without login
```

## API sanity from scripts

`scripts/llmctl.py services` should match what the dashboard shows. If the
dashboard is up but llmctl 403s from another machine, that's the token gate
(see above). Full contract: `docs/API.md`.
