# Changelog

Notable changes to LLM-Manager. Newest first.

## [2026-12-05]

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
