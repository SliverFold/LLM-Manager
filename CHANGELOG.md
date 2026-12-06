# Changelog

Notable changes to LLM-Manager. Newest first.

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
