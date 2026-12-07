# Windows support — plan (fork anddom03/LLM-Manager)

Scope: this fork only. Unlike `docs/windows-port-scope.md` (upstream's scoping
note, 2026-11-27), the Linux code may be changed in place: shared code gets
`IS_WINDOWS` branches through one platform module, as long as Linux keeps
behaving exactly as before.

Target machine: Windows 11, RTX 5070 12 GB (Blackwell, driver 610.88),
Python 3.12, Node 24, Docker Desktop (WSL2), native CUDA `llama-server`.

## Findings (checked 2026-12-07 by running the backend on Windows)

| Area | State on Windows |
|---|---|
| `pip install -r requirements.txt`, backend start | works |
| `/api/services`, `/api/models`, `/api/loaders` | work (llama.cpp detected) |
| `/api/gpu` | empty: `nvidia-smi` rejects the `clocks.graphics` field, so the whole query fails (`clocks.gr` works) |
| `/api/system` | CPU name, MHz, temperature empty, `disks: []` (read from `/proc`, `/sys`) |
| Start/stop of models | broken: everything runs `bash script.sh`; on Windows `bash` is WSL's bash (here: the docker-desktop distro) |
| Generated scripts | `.sh` with `nohup`, `pkill`, `pgrep` |
| Restart / self-update | `systemctl --user` (16 call sites) |
| Process lookup | `pgrep`/`pkill`, `/proc` scans; `os.getuid()` raises on Windows |
| Installers | `installer.py` + 40+ `scripts/*.sh` |
| Paths | mixed separators (`C:\Users\x/.cache/...`) |

## Stages

Status: 0, 1 done; 2 done for llama.cpp (tested through the API) and Ollama
(scripts generated and syntax-checked, Ollama not installed here).
For LM Studio, open the desktop app once so it installs `lms.exe`, then add
an LM Studio service for a downloaded model in the dashboard. Start loads the
model in the background on the shared local server (port 45987), and Stop
unloads that card's model. Choose devices in LM Studio's GPU settings. The
dashboard uses the local LM Studio API at `/api/v1/models` to check model state.
3 done: `windows\setup.ps1` / `uninstall.ps1` / `manager.ps1` /
`launcher.ps1`, `frontend\build.ps1`; dashboard restart, self-update,
autostart toggle and manager logs work on Windows (tested end to end).
4 done except a live model run: vLLM services run `vllm/vllm-openai` in
Docker Desktop (`--gpus device=N`, port on 127.0.0.1, Windows HF cache
mounted, `--pull never`). The `docker run` arguments were checked on a real
container with a stand-in image; a real vLLM start needs
`docker pull vllm/vllm-openai:latest` (~10 GB) and a free GPU.
5 done for llama.cpp (official release zip: CUDA build matched to the
driver, else Vulkan; `%USERPROFILE%\llama.cpp\bin` on the user PATH), Ollama
and LM Studio (winget install/upgrade/uninstall). Every other installer card
answers "not available on Windows yet"; cancelling a job kills its process
tree. Checked with dry runs; no real install was run.
ComfyUI: start/stop/logs from the dashboard work on Windows (checked with a
stand-in checkout), and `scripts\windows\install_comfyui.ps1` clones it,
makes the venv and installs PyTorch from the CUDA index (cu128) before
requirements.txt - PyPI's Windows torch is CPU-only. Dry run only.
UI: `/api/installer/status` returns `windows_kinds` on Windows and the
dashboard lists only those installers (Backend: LM Studio, llama.cpp, Ollama,
ComfyUI; System: Hermes Profiles, Model Map); the Frontend card is hidden.
Checked in the browser.
Basalt (NVIDIA Blackwell only): `scripts\windows\install_basalt.ps1` checks
compute capability 12.x and unpacks the latest `basalt-*-windows-x64.zip`
into `%USERPROFILE%\basalt`; uninstall keeps `models\` unless asked.
Start keeps the user's options in `basalt_config.json` (only model and port
are set), and only a Basalt started with that config counts as the
manager's. Catalog model downloads use the manager's own Python. The
installer also makes `<dir>\.venv` with Basalt's requirements.txt (the
`serve` Python server; Start passes `--python`, as the default python3 is
the Microsoft Store stub).
Basalt card (`basalt_tools.py`, `basalt-tuning.tsx`): per-model engine
options saved in `<dir>\basalt_models.json` and used by Start and the
benchmark; "Run with these settings" runs `basalt-bench -o json` as a job
(`scripts/basalt_bench_run.py`), saves each run with its options under
`%USERPROFILE%\logs\basalt-bench`, and "Use" copies a run's options back.
On Windows, Start adds/refreshes the `llm-manager-basalt` provider in
`~/.config/opencode/opencode.json` (shape copied from the user's own local
provider, backup `.llm-manager.bak`; files with comments are left alone).
Checked: save in the browser, a benchmark job end to end (stopped on a
placeholder model). Not yet run with a real model.
Fixed on the way: job and service logs used `tail` (missing on Windows).
Stage 6: `scripts/smoke_test.py` starts the backend on a spare port and
queries 11 read-only routes (passes on Windows and Linux). Linux regression
check in a `python:3.12-slim` container against `main` (540cdc4): pytest
passes (Windows-only tests skip), smoke passes on both, and the generated
start/stop scripts (vLLM x2, llama.cpp x2, Ollama, LM Studio), their
services.json entries and the install commands of 19 installer kinds are
identical to `main` apart from the repo path. The container has no systemd
or Docker, so `systemctl`/`docker` were stubbed (main fails there the same
way without them). Not run on a real Linux host with a GPU.

0. **Platform layer** (`platform_compat.py`): `IS_WINDOWS`, process find/kill
   via psutil, detached spawn flags, `run_script()` (`.ps1` via PowerShell,
   `.sh` via bash), CPU name, safe uid.
1. **Dashboard**: `nvidia-smi` field fix, CPU name/MHz, drives from psutil on
   Windows, temperature shown as unavailable when Windows doesn't expose it.
2. **Start/stop of models**: Windows branch of `write_scripts` emitting `.ps1`
   (`Start-Process` + log + PID file, `Stop-Process`); llama.cpp first, then
   Ollama and LM Studio.
3. **Autostart/restart without systemd**: Task Scheduler at logon (no admin,
   runs in the user session); `windows/setup.ps1`, `windows/uninstall.ps1`,
   `frontend/build.ps1`; restart/self-update through the platform layer.
4. **vLLM via Docker Desktop**: `vllm/vllm-openai` with `--gpus all` (needs a
   CUDA 12.8+ image for Blackwell). Fallback: Ubuntu in WSL.
5. **PowerShell installers** for llama.cpp, Ollama, LM Studio, ComfyUI.
   Paiton, Radiance, Strata and Intel/ROCm paths report "not available".
6. **Tests**: unit tests of the platform layer and Windows loader branches,
   a smoke script (start backend, query API), Linux regression check.

Out of scope: Paiton, Radiance, Strata, dual AMD cards, `rocm-smi` metrics,
CPU package power (`powercap`).

For custom manager ports, create `config/windows-ports.json` with `{"backend": 9100, "frontend": 3100}`. Omitted keys default to 9000 and 3000. Put the file in place before setup,
or restart the backend and rebuild the frontend after changing the file.
