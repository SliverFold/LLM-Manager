# LLM Manager

A web dashboard for running AI models on your own computer. Start and stop models
with a button, watch your GPU in real time, chat with your models in the browser
(or plug in a cloud provider's API key and chat with those too), benchmark any
running model with real numbers, see every model and data store on your disk in
one map, and install the tools you need (vLLM, llama.cpp, Hermes, ComfyUI) from
the same page — no terminal required. With Radiance you can even run a single
model tensor-parallel across several AMD GPUs, with context lengths up to 1M
tokens. It runs on **Linux and Windows**, on **AMD (ROCm) and NVIDIA (CUDA)**,
and puts one OpenAI-compatible URL (via its LiteLLM gateway) in front of the
whole stack — local-first, with cloud APIs as fallback.

<div align="center">

[![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)]()
[![Flask](https://img.shields.io/badge/Flask-3.0+-green.svg)]()
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Fork of](https://img.shields.io/badge/fork%20of-vllm%20model%20manager-brightgreen)](https://github.com/shihaohou/vllm-model-manager-)
[![Reddit](https://img.shields.io/badge/reddit-r%2FLLmManager-orange.svg)](https://www.reddit.com/r/LLmManager/)

</div>

**Community:** [r/LLmManager](https://www.reddit.com/r/LLmManager/) — ask questions,
get help, and share what you're building.

**[Quick start](#quick-start)** • [What you can do](#what-you-can-do) •
[Supported backends](#supported-backends) • [Troubleshooting](#troubleshooting) •
[For developers](#for-developers)

---

## Screenshots

**The manager dashboard** — model service cards, live system monitor,
generation throughput, and the one-click installers:

<img src="docs/screenshots/llm-manager-slideshow.gif" alt="LLM Manager dashboard — auto-advancing slideshow">

**The Hermes web UI** — the agent workspace the manager's chat buttons open
(sessions, cron jobs, profiles, and the model chat):

<img src="docs/screenshots/hermes-slideshow.gif" alt="Hermes web UI — auto-advancing slideshow">

**Browse every shot with the arrows** — the interactive gallery on the
[GitHub Pages front page](https://sliverfold.github.io/LLM-Manager/):

- LLM Manager Screenshots
- Hermes Screenshots

---

## Quick start

Four steps:

```bash
git clone https://github.com/SliverFold/LLM-Manager.git
cd LLM-Manager
chmod +x setup.sh
./setup.sh
```

Then open **http://127.0.0.1:3000** in your browser.

That's it. `setup.sh` installs everything (Python environment, frontend, and the
background services that keep the manager running) and finishes with a
"ready" message. The manager starts automatically when your computer boots.

**Requirements:** a Linux machine with systemd, Python 3.8+, Node.js 18+,
git, and a GPU — AMD (ROCm) and NVIDIA (CUDA) are first-class, and Intel
graphics are supported on selected backends (limited; see the Intel note under
[Supported backends](#supported-backends)). Nothing else — vLLM,
Hermes, and ComfyUI can all be installed from the UI itself (see below).

### Windows (this fork, work in progress)

Needs Python 3.10+, Node.js 18+ and git on PATH; no administrator rights.

```powershell
git clone https://github.com/SliverFold/LLM-Manager.git
cd LLM-Manager
powershell -ExecutionPolicy Bypass -File windows\setup.ps1
```

Then open **http://127.0.0.1:3000**. The manager starts at logon (two
scheduled tasks; `-NoAutostart` skips that, `-Lan` listens on all
interfaces). `windows\manager.ps1 status|start|stop|restart` controls it,
`windows\uninstall.ps1` removes the tasks, logs are in
`%USERPROFILE%\logs\llm-manager-*.log`. Works today: GPU/system monitor
(NVIDIA), llama.cpp and Ollama services, vLLM through Docker Desktop
(`docker pull vllm/vllm-openai:latest` first), ComfyUI start/stop, and the
llama.cpp, Ollama, LM Studio (both through winget) and ComfyUI installers.
Status and plan:
[docs/windows-plan.md](docs/windows-plan.md).

---

## What you can do

### Start, stop, and watch your models

Each model service is a card with **Start**, **Stop**, and **Logs** buttons,
plus a live **Running / Stopped** badge. Use **Unload all** to stop everything
at once. The left sidebar shows a live system monitor: per-GPU VRAM,
utilization, temperature, and power, plus CPU, memory, and disk.

Each card also has a **% of total VRAM to use for Model + Context** slider
(0–100%, capped at 97%) that sets how much of the GPU's memory the model can
use, and — depending on the backend — KV cache and context-length controls
(KV cache quantization, max context length).

Under the slider sits a collapsible **Flags/Options** section: the backend's
extra knobs (KV-cache quantization, CPU threads, experts-in-RAM, draft
layers, …) with a **Default** toggle that clears them back to the backend's
stock settings. Each backend card also shows its engine's
**hardware badges** — NVIDIA, AMD, Intel, CPU — in the vendor's color, and the
one your machine actually provides lights up in its bright variant; the card
for a running service lights up the hardware *that service* runs on. Below the
badges sits a ready-to-paste snippet of the vendor-specific flags worth
setting for your hardware (ROCm arch flags on AMD, CUDA knobs on NVIDIA,
SYCL/Vulkan knobs on Intel).

The **Generation Throughput** card (right of the service cards) meters every
running backend that reports them — prefill and generation speed (tokens/sec),
time to first token, cache-hit rate, and token totals, with a live chart —
plus power: the live wattage of the service's GPUs (summed across up to
4 cards), the session's watt-hours, and — enter your cost per kWh once — the
live electricity cost of the current session.

Next to it, the **Total Generation** card keeps the lifetime ledger: total
input and output tokens (3-decimal precision), per-day and per-week averages
for each direction, and — with a cost per kWh set — the average cost per hour.
Hover the small chips under the totals to see exactly what is counted
(streamed vs non-streamed, which requests, what happens on stop). **Reset**
archives the ledger before zeroing it (an archive dropdown lists past ledgers
with per-archive totals and deletes), so a reset never loses history.

The sidebar has a **currency selector** next to the cost input: each of the
supported languages defaults to its region's currency (with BRL, MXN, GBP,
CAD, AUD, and more available), and every cost readout in the app follows it.

The sidebar's **Manager Update** button (below the language toggle) checks
GitHub for updates to the manager itself: it lists the new commits and lets
you install them (fast-forward pull + rebuild + restart) or decline. Each
installed update bumps the manager's version (shown in the sidebar footer —
0.5.1, 0.5.2, and so on).

### Chat with your models

The **Model chats** list in the sidebar opens a browser chat for each model
that's running — no extra setup. Chats open in the **Hermes web UI**, signed
in automatically with a one-use launch link, so every model chat is a real
agent session: history, profiles, tools, and memory included. Each service
card can also switch its chat to a different **chat harness** — **OpenCode**,
**OpenClaw**, **OpenHands** (experimental), **LocalAI**, or **LiteLLM Gateway**
— opening that harness's own web UI attached to the service instead. The agent
harnesses are each installable with one click from the Installers section and
pre-wired to the same OpenViking long-term memory; **LocalAI** turns its media
engine into a frontend for the card: it registers the service as a passthrough
proxy model in LocalAI, so its UI (and its `/v1` API, usable by any other app)
chats through the Manager's service — and its chats get the same **OpenViking**
memory through LocalAI's MCP connector, so the model can search and read the
viking store mid-conversation. **LiteLLM Gateway** fronts *every* running
service **and** every saved cloud endpoint behind one OpenAI-compatible URL
(`:4000`) with automatic local-first → cloud-fallback routing: chats picked on
it keep answering from the GPU and only fail over to cloud APIs when the local
model actually breaks. Running media engines with a web interface
(KoboldCpp, ComfyUI,
Radiance, Paiton, …) appear in the same sidebar list and open their own UIs.

### Chat with cloud providers

The **Cloud** card adds hosted models beside your local ones. Pick a
**Provider** — **Google Gemini, OpenAI, Anthropic (Claude), DeepSeek, xAI
(Grok), Mistral, Groq, Cerebras, OpenRouter, Together** — and the base URL
fills itself (each entry shows the provider's *Get a key* link), so adding
a cloud model is just a name and an API key; **Custom (paste URL)** takes
any OpenAI-compatible server, and the provider is auto-detected from the
host. The key is stored only in the Manager backend and chat is proxied
server-side — the browser never sees it. The **Models** dropdown is curated
live per provider (Google's current-generation chat models split into
**free** / **paid** tier chips with their rate limits), a probe marks each
endpoint up or down, and **Launch chat** opens the endpoint in your chat
frontend — including a full **Hermes** agent session bound to the endpoint
(tools and memory included, the key never leaves the backend). Up to 12
endpoints.

### Add a new model

Click **Add Service** and pick a backend (e.g. vLLM), a model, and the GPU(s)
to use. The manager finds the model for you (it scans your model folders) and
generates the start/stop scripts automatically. You can also browse the
filesystem to point at a model the scan missed. The **HuggingFace** button
next to it opens the HuggingFace model hub in a new tab, so you can browse
and download models before adding a service.

### Benchmark your model

Every service card has a **Benchmark** button that runs a
[GuideLLM](https://github.com/lecl0429/GuideLLM) load test against the live
service and explains the results in plain language: throughput (tokens/sec),
time to first token, how fast it answers per user at each concurrency level,
and the point where the GPU saturates. Pick a suite — **Quick** (~6 requests,
about a minute) or **Full** (a concurrency sweep, ~10 minutes) — watch the
live log in the dialog (it's safe to close and reopen; the run keeps going in
the background), and past runs stay listed under **Recent runs** with their
numbers. Install the engine itself from the **Speed** installer card; the
button on the service card appears once it's installed and the service is
running.

### See where everything lives — the Model Map

The **Model Map** card answers "what's actually on this disk, and what's it
for?" It scans your whole drive (not just the usual model folders) and groups
everything by home directory:

- **Model homes** — every model folder found, with file counts and sizes per
  group, and which manager services use which folders.
- **Trashcan** — click the trashcan to **untrack** (stop scanning, keep the
  files) or **delete** a model, a whole group (shards/layers), or a folder.
  Anything in use by a running service is guarded against deletion.
- **System data** — collapsible sections for Docker images, containers, and
  volumes; Python venvs; OpenViking memory (so you know how big your agent's
  memory has grown); and chat/session files — each with its size, plus a
  combined total so you can see how much of the disk is AI.

### Install tools with one click

The **Installers** section at the bottom of the page installs:

- **vLLM** — the fast LLM inference engine. The installer picks the right
  wheels for your GPU (AMD ROCm or NVIDIA CUDA). On AMD you can also add the
  Paiton plugin for faster quantized-model performance.
  The vLLM card also has a **Download a vLLM model** dropdown — pick from a
  curated list of the newest models (Qwen 3.5/3.8, Gemma 4, and more) in
  Q4/4-bit quantizations and download them with one click.
- **Hermes Agent + Web UI** — the AI assistant and its browser workspace
  (port 9120).
- **OpenViking — Hermes memory** — long-term memory for Hermes: the
  OpenViking server (port 1934), a CPU embedding service (bge-small-en-v1.5
  GGUF via llama.cpp, port 8091, zero VRAM), the Hermes memory plugin, and the
  Hermes memory-provider config. Everything runs as systemd user services
  with auto-restart.
- **Hermes VCC — instant compaction** — an alternative context-compression
  engine for Hermes Agent: it compacts long sessions deterministically (zero
  LLM calls, ~milliseconds instead of minutes) with recall links back to the
  original messages. Pick the profile to install it into (a picker lists your
  Hermes profiles and shows which already have it), flip the **VCC engine**
  switch, and a gateway restart activates it.
- **ComfyUI** — the AI image/video generation framework. Once installed,
  the ComfyUI card (below the services section) has **Start** / **Stop**
  buttons: Start opens a GPU picker so you choose which card to run on, and
  **Open UI** opens the web interface in a new tab.
- **llama.cpp (llama-server)** — installed from source, built for your GPU
  vendor (ROCm on AMD with the detected `gfx*` archs, CUDA on NVIDIA, CPU
  otherwise). With two cards, the default layer split pipelines the model
  across both GPUs (pipeline parallelism) — the multi-GPU option the other
  backends lack. The card has a **Download a GGUF model** dropdown: a curated
  list (Qwen4 35B-A3B in Q4/IQ4/IQ3 quantizations and more) downloaded into a
  shared `~/models/gguf` folder that llama.cpp **and** Ollama services both
  use, so a GGUF download is shared across GGUF loaders — no double downloads.
- **Ollama** — the latest linux-amd64 release, which bundles both the ROCm
  (AMD) and CUDA (NVIDIA) runtimes and auto-selects at serve time. One
  server, many GGUF models, OpenAI-compatible API on port 11434. No system
  service is created: the service card starts and stops `ollama serve`. Its
  card has the same shared **Download a GGUF model** dropdown as llama.cpp.
- **LM Studio** — the LM Studio app (any Linux distro). The installer also
  registers the **OpenViking MCP bridge** — Hermes long-term memory and
  agentic tools inside LM Studio — and enables developer mode + the metrics
  collector. The card also has a **Download an LM Studio model** dropdown —
  pick from a curated list of GGUF models (Qwen 3.5/3.8, Gemma 4, and more)
  in Q4 quantizations and download them with one click.
- **Paiton (release models)** — serves any Paiton release model as a Docker
  container: pick from a dropdown (Qwen4 35B-A3B in 3-bit W3A8 or 4-bit W4A8,
  Qwen3.8 27B in 3-bit W3A4 or MXFP4, GPT-OSS
  20B, MiniCPM5 2B, Ornith 1.5 35B, Qwen3-Coder 30B, Qwen3.8 NEO CODER MAX), and
  the installer pulls the pinned Paiton vLLM image and starts the server.
  The card has a **Download** button that pulls the image and downloads the
  model weights without starting a container, and the model dropdown shows the
  quantization (bits) and download size for each model.
  Requires Docker and an AMD GPU.
- **Radiance (AMD multi-GPU)** — the high-throughput inference engine. It runs
  one model tensor-parallel across several AMD GPUs (e.g. 2× 16–32 GB cards),
  with context lengths up to 1M tokens. The installer pulls the Radiance Docker
  image; the card's **Download** button fetches a model from a curated list
  (each entry shows its size and the tensor-parallel count it needs). On the
  service card you then pick which GPUs to use, the % of VRAM to claim, and the
  context length. Requires Docker and AMD GPUs.
- **Speed (GuideLLM benchmarks)** — the load-test engine behind the service
  cards' **Benchmark** button: pip package into a dedicated venv, nothing
  running until you start a benchmark.
- **Codex CLI & Aider (model tools)** — terminal coding agents that work with
  any OpenAI-compatible endpoint — no account or cloud needed when pointed at
  a local model. Each card has a **Connect** button that aims the tool at a
  manager service (these cards are marked **Experimental**).
- **Qwen tools (Qwen-Agent + Qwen Code)** — client-side tools for Qwen models:
  the Qwen-Agent Python SDK (function calling, MCP, code interpreter) installs
  into a venv you choose (default: a dedicated `~/qwen-tools-venv`, kept out
  of the vLLM venv so the tools' `pip -U` lifecycle can't touch the
  engine's pinned dependencies), and the Qwen Code terminal CLI
  (Claude Code-style) installs machine-wide. Works with any Qwen model on any
  backend that serves an OpenAI-compatible API (vLLM, Paiton, LM Studio,
  Radiance, Ollama) — point the tools at your backend in their
  own settings.
- **Strata (large models on modest hardware)** — the experimental engine
  described under [Supported backends](#supported-backends): the installer
  pulls the Docker image for your GPU family, installs the terminal CLI, and
  offers a curated model list; **Create service** on the card registers the
  service afterwards.
- **Brains & Tools (intelligence benchmarks)** — installs lm-eval-harness +
  datasets (IFEval, GSM8K, MMLU-Pro) and the official LiveBench harness into
  a dedicated venv; powers the **Brains**, **Tools** and **LiveBench**
  benchmark suites on the service cards.
- **Chat harnesses (OpenCode, OpenClaw, OpenHands, LocalAI, LiteLLM Gateway)**
  — experimental web-UI frontends that attach to any service card (see *Chat
  with your models* above); the agent harnesses install with one click and are
  pre-wired to the same OpenViking long-term memory via the MCP bridge; LocalAI
  instead registers the service as a passthrough proxy model inside its own
  engine, making its web UI and `/v1` API a frontend for the service; the
  LiteLLM Gateway routes one OpenAI URL across all running services plus cloud
  fallbacks.

Each card shows whether the tool is already installed, and a small
**Website** link opens the project's site in a new tab so you can see what
a tool is before installing it. While an install, update, or model download
is running, the card tracks it in place: **Logs** opens a live log dialog
(close and reopen it freely — the job keeps running in the background), and
**Stop** cancels the running job mid-flight, downloads included.

### Uninstall tools

Every card has an **Uninstall** button (with a confirmation dialog) that
reverses the install:

- **vLLM** — removes the venv and its packages (tick "delete the venv" to
  also delete the folder).
- **Hermes** — "uninstall" safely disables the webapp without removing the
  running agent.
- **OpenViking** — stops and removes the server + embedding services and the
  Hermes plugin, and resets the Hermes memory config. Your memory data
  (`~/.openviking`) is kept unless you tick "delete the memory data".
- **ComfyUI** — removes the venv and its packages (tick "delete the
  checkout" to also remove the checkout with custom nodes, outputs, configs).
- **LM Studio** — removes the app. Your models (`~/.lmstudio/models`) and
  settings are kept.
- **Radiance** — removes the Radiance containers, the Radiance Docker image
  and radiance-* volumes. Your downloaded models are kept, so starting the
  installer again re-serves them without re-downloading anything.
- **Paiton** — removes the paiton containers, the Paiton plugin Docker image,
  its cache volumes, and the plugin repo including the multi-GB model cache
  the launchers downloaded. Re-installing pulls everything fresh (pass
  `remove_repo: false` to the uninstall API to keep the repo).

### Uninstall the manager itself

To remove the manager (reverses `setup.sh`), run from the repo folder:

```bash
./uninstall_manager.sh            # stop + disable services, remove units
./uninstall_manager.sh --remove-venv   # also delete the Python venv
```

This does **not** delete the repo itself (your clone, `config/`, and
`services.json`) — remove the folder manually for a full wipe. Installed AI
tools (vLLM venvs, Hermes, ComfyUI, LM Studio) and your models are never
touched.

### Make it yours

- **9 languages** — English, 中文, Français, Español, Deutsch, Português,
  日本語, 한국어, Русский (sidebar toggle, remembers your choice).
- **Color templates** — six themes (Classic, Ocean, Ember, Forest, Violet,
  Rose), each in light and dark, picked from the header.
- **Style pickers** — *Manager Style* (light / dark / follow system) for the
  dashboard itself, and *Hermes Style* to skin the Hermes web UI on any
  profile; both repaint live.
- **Stale-tab auto-reload** — open tabs detect when the manager updates and
  reload themselves, so you're never looking at an old UI.

---

## Supported backends

| Backend | What it is | GPU |
|---------|------------|-----|
| **vLLM** | High-performance LLM inference (the default for most users) | AMD (ROCm) · NVIDIA (CUDA) |
| **Radiance** | High-throughput multi-GPU inference — one model, tensor-parallel across several AMD GPUs, up to 1M-token context | AMD (multi-GPU) |
| **Paiton** | Fast quantized-model serving, release models run as Docker containers | AMD (ROCm) |
| **Strata** | Local AI engine (chat, code, images) with OpenAI- and Anthropic-compatible APIs, served as a Docker container — the image tag is picked for your GPU family | AMD (ROCm) · NVIDIA (CUDA) · Intel (SYCL) |
| **Ollama** | Popular local LLM runner | CPU · GPU |
| **LM Studio** | GUI LLM runner with a built-in server | CPU · GPU |
| **llama.cpp** | Lightweight CPU/GPU LLM inference | CPU · GPU |

Anything with a start/stop script and a port works — the backends above get
extra integration (model scanning, chat, etc.).

Beyond those service backends (and ComfyUI, above), the Installers section
installs **media and extra engines** — image, video, audio and additional
LLM runners — each appearing as a launchable card with install, update,
model downloads and GPU-pinned start:

| Engine | What it is | GPU |
|--------|------------|-----|
| **InvokeAI** | Node-graph image suite (SDXL, FLUX, LoRAs), web UI on :9090 | NVIDIA · AMD · Intel · CPU |
| **WanGP** | Wan 2.2 video/image/audio in one Gradio app, quantized for low-VRAM cards (:7860) | NVIDIA · AMD |
| **Fugue** | Node-based image/video/song workflows — desktop Qt app | NVIDIA · AMD · Intel · CPU |
| **LocalAI** | OpenAI-compatible all-rounder — LLMs, whisper, TTS and diffusion from its model gallery (:8081) | NVIDIA · AMD · Intel · CPU |
| **LiteLLM Gateway** | One OpenAI URL in front of every service card + cloud endpoints: local-first routing, cloud fallback, `/v1/messages` + `/v1/responses` translation (:4000) | NVIDIA · AMD · Intel · CPU |
| **ACE-Step** | Music/song generation (ACE-Step 1.5), web UI on :7865 | NVIDIA · AMD (Intel/CPU partial) |
| **DiffRhythm** | Full-song generation from lyrics | NVIDIA · AMD · CPU |
| **MusicGPT** | Music/audio generation | NVIDIA · CPU |
| **SGLang** | Fast LLM serving engine, OpenAI-compatible | NVIDIA · AMD · Intel · CPU |
| **TensorRT-LLM** | NVIDIA's optimized LLM serving engine | NVIDIA |
| **KoboldCpp** | Classic all-round runner: LLM chat, image and story tools (Vulkan on AMD) | NVIDIA · AMD · Intel · CPU |
| **Llamafile** | Single-file Llama.cpp runner | NVIDIA · AMD · Intel · CPU |
| **Basalt** | LLM engine | NVIDIA |

> **Intel GPUs: supported, but limited.** The manager detects Intel graphics
> and lights up the Intel badge on every card, and selected backends use them:
> llama.cpp (SYCL/Vulkan), LM Studio, Strata (SYCL image), and media backends
> such as SGLang, InvokeAI, llamafile and Fugue. Ollama's Intel path runs on
> community builds. The AMD (ROCm) and NVIDIA (CUDA) paths stay first-class —
> installer wheels, per-vendor perf presets, and metrics are built for them —
> and Radiance and Paiton are AMD-only while TensorRT-LLM is NVIDIA-only.

> **Note:** the in-UI **Installers** section covers vLLM (plus the optional
> Paiton plugin), Paiton release models, Radiance, Strata, Hermes, Hermes
> VCC, ComfyUI, the media and extra engines listed above, OpenViking,
> LM Studio (with the OpenViking MCP bridge), chat harnesses (OpenCode,
> OpenClaw, OpenHands), Speed (GuideLLM), Brains & Tools benchmarks,
> llama.cpp, Ollama, and the model tools (Codex CLI, Aider, Qwen tools).

---

## Security

Out of the box the Manager is **local-only**: the dashboard (:3000) and the
API (:9000) bind to `127.0.0.1`, so only this machine can reach them. There
is no login because there is nothing exposed to log in to.

To reach it from other machines on your network:

1. `cp config/security.env.example config/security.env`
2. Set `MANAGER_TOKEN=<long random string>` (`openssl rand -hex 24`) and
   `HOSTNAME=0.0.0.0` — then `systemctl --user daemon-reload` and restart
   both Manager services.
3. On the other machine open `http://<this-machine>:3000/?token=<token>`
   **once** — the browser remembers the token and sends it on every request
   afterwards.

The API keeps its loopback bind even then: LAN traffic goes through the
dashboard's proxy, and the token gates every call. What this protects you
from: other machines on your network (without the token), drive-by requests
from web pages opened in your browser (Origin + Sec-Fetch-Site checks on
every request, not just writes), DNS-rebinding tricks (a local request must
address the Manager by a local name or IP, never a domain), token guessing
(after 8 bad tokens from an address in a minute, further attempts wait it
out), and oversized-upload abuse (32 MB body cap). The model servers
themselves (vLLM, llama.cpp…) still answer openly on the ports you gave
them — that is what makes them usable from your other tools; keep those on
a network you trust.

## Troubleshooting

**The page is a white screen or looks unstyled (bare buttons and text, no styling).**
The HTML loads, but its JavaScript/CSS chunks 404 — the standalone tree's
`static/` is missing or out of sync with the running `server.js` (a bare
`npx next build` without the asset copy, or the service running an older
build than the tree on disk). Check it in one line:

```
CH=$(curl -s http://127.0.0.1:3000/ | grep -oE '/_next/static/[^"]+\.js' | head -1)
curl -s -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:3000$CH"   # 404 = white screen
```

Fix — reset the copied assets and rebuild (this also restarts the service):

```
rm -rf frontend/.next/standalone/.next/static frontend/.next/standalone/public
cd frontend && bash build.sh
```

`build.sh` now verifies that the served page's assets actually load and fails
loudly (non-zero exit) if it would have produced a white screen.

**GPU details don't show up.**
Make sure `rocm-smi` (AMD) or `nvidia-smi` (NVIDIA) works from your terminal
and the current user can run it.

**A service won't start.**
Check the service's **Logs** button first — the error is almost always there.
Common causes: the port is already taken, the GPU is busy with another model,
or the model path is wrong.

**I edited the config file but nothing changed.**
The manager reads `config/services.json` only at startup. Click
**Restart Manager** in the sidebar footer (or use the *Add Service* dialog,
which restarts automatically).

**I changed the config and the UI is blank / shows old services.**
Same fix — **Restart Manager**.

---

## For developers

### Manual install

```bash
pip install -r requirements.txt
cd frontend && npm ci && cd ..

# build the frontend (copies static assets into the standalone bundle and
# restarts the frontend service — do NOT run bare `npx next build`)
cd frontend && bash build.sh && cd ..
```

Endpoints: **UI** at http://localhost:3000, **backend API** at
http://localhost:9000.

### systemd

`setup.sh` installs two **user** services (`vllm-manager-backend`,
`vllm-manager-frontend`) and enables linger so they survive logout. System
units (`vllm-manager-{backend,frontend}.service`) are also in the repo if you
prefer root-level services.

```bash
systemctl --user status vllm-manager-backend
systemctl --user restart vllm-manager-frontend
```

### Configuration

Services are defined in `config/services.json` (see
`config/services.json.example`). Each entry:

```json
{
    "my-model": {
        "name": "My Model",
        "port": 8000,
        "start_script": "/path/to/start.sh",
        "stop_script": "/path/to/stop.sh",
        "log_file": "/path/to/log.log",
        "process_pattern": "vllm serve.*MyModel",
        "gpus": [0]
    }
}
```

> **Tip:** `process_pattern` is matched with `pgrep -f`, so it must uniquely identify *this* service's process. If two services run the same binary (e.g. two Paiton `paiton-qwen38 serve` instances on different ports), qualify the pattern with the port — `paiton-qwen38 serve.*--port 8000` — so the dashboard doesn't show one service as "running" when the other is the one actually up.

The **Add Service** dialog in the UI generates entries like this for you.

### Backend API (quick reference)

| Endpoint | Purpose |
|----------|---------|
| `GET /api/services` | All services + live status (running/stopped, PID, CPU, memory) |
| `POST /api/service/{key}/start` · `/stop` | Start or stop a service |
| `GET /api/service/{key}/logs?lines=200` | Recent log lines |
| `GET /api/gpu` | Per-GPU info (VRAM, utilization, temperature, power) |
| `GET /api/system` | CPU / memory / disk usage |
| `GET /api/models` | Scan of installed models (HF cache, GGUF dirs, loader APIs) |
| `GET /api/models/browse?dir=/path` | List a directory (manual model picker) |
| `GET /api/installer/status` · `POST /api/installer/{vllm,hermes,comfyui,lmstudio,openviking,paiton,radiance,llamacpp,ollama}` · `POST /api/installer/uninstall` (kind: vllm, hermes, comfyui, lmstudio, openviking, strata, qwen, codex, aider, llamacpp, ollama) · `POST /api/installer/cancel` (stop a running job) | Installers |
| `POST /api/installer/paiton-download` (body: `{"model": "<slug>"}`) | Paiton model weight downloader (pull image + download weights, no container start) |
| `GET /api/installer/radiance/models` · `POST /api/installer/radiance/download` (body: `{"model": "<name>"}`) · `POST /api/installer/radiance/uninstall` | Radiance model catalog + downloader, container removal |
| `GET /api/installer/vllm-models` · `POST /api/installer/vllm-model` (body: `{"slug": "<slug>"}`) | vLLM model downloader (curated list + download) |
| `GET /api/installer/llamacpp-models` · `ollama-models` · `POST /api/installer/llamacpp-model` · `ollama-model` (body: `{"model": "<slug>"}`) | Shared GGUF downloader (llama.cpp + Ollama, curated list, `~/models/gguf`) |
| `GET /api/installer/lmstudio-models` · `POST /api/installer/lmstudio-model` (body: `{"slug": "<slug>"}`) | LM Studio model downloader (curated list + download) |
| `GET /api/comfyui/status` · `POST /api/comfyui/start` (body: `{"gpu": <index or list of indices>}`) · `POST /api/comfyui/stop` · `GET /api/comfyui/logs` | ComfyUI start/stop + logs |
| `GET /api/hermes/webapp-link?profile=<name>` | One-use link to the Hermes web UI |
| `GET /api/hermes/profiles` · `POST /api/hermes/profiles/remove` | Hermes profiles (name, path, VCC status) + removal |
| `POST /api/installer/vcc` (body: `{"profile": "<name>"}`) · `POST /api/installer/vcc/engine` (body: `{"profile": "...", "engine": "vcc"\|"hermes"}`) | Hermes VCC install/uninstall + compression-engine switch |
| `POST /api/benchmarks/run` (body: `{"service": "<key>", "suite": "quick"\|"full"}`) · `GET /api/benchmarks/results?service=<key>` | GuideLLM benchmark runs + parsed results |
| `GET /api/models/map` · `GET /api/models/map/system` | Model Map: model homes (groups, sizes, service refs) + system data (docker, venvs, OpenViking, chat files) |
| `POST /api/models/map/ignore` · `POST /api/models/map/delete` | Untrack (stop scanning) or delete a model/group/folder (in-use guarded) |
| `GET /api/totals` · `POST /api/totals/reset` · `DELETE /api/totals/archives` | Total Generation ledger (tokens, day/week averages), archive-and-reset, archive deletes |
| `POST /api/model-tools/<tool>/connect` (body: `{"service": "<key>"}`) | Point Codex/Aider/Qwen tools at a manager service (tool: codex, aider, qwen) |

### Project structure

```
LLM-Manager/
├── app.py                     # Flask backend (:9000)
├── installer.py               # install/uninstall job runner
├── loaders/                   # backend loaders (vllm, ollama, lmstudio, llama_cpp, radiance, paiton, strata)
├── frontend/                  # Next.js frontend (:3000)
│   └── build.sh               # build + copy static assets + restart service
├── templates/                 # per-model web chat page
├── config/
│   ├── services.json          # your services
│   └── platform.json          # model scan dirs + ports
├── scripts/                   # generated start/stop + installer scripts
├── setup.sh                   # first-run installer
├── uninstall_manager.sh       # removes the manager itself (not the repo)
└── vllm-manager-*.service     # systemd units (system + user templates)
```

### Screenshots

**Adding a screenshot**: drop the image into `docs/screenshots/llm-manager/`
or `docs/screenshots/hermes/`, regenerate the manifest and the README
slideshow, then commit everything:

```bash
python scripts/screenshot-manifest.py
python scripts/make-slideshow-gif.py llm-manager
python scripts/make-slideshow-gif.py hermes
```

---

## Contributing

Issues and pull requests are welcome — see
[Issues](https://github.com/SliverFold/LLM-Manager/issues).

## Acknowledgments

This project is a fork of [vllm-model-manager](https://github.com/shihaohou/vllm-model-manager-)
by [Hou Shihao](https://github.com/shihaohou) — thanks for the original work.

## License

MIT — see [LICENSE](LICENSE).

## Changelog

- 0.5.406 (2026-12-09): **Uninstalled engines now disappear everywhere** — the sidebar Media chats rows and the media card dropdown were static lists; both now gate on `/api/media/status` install flags (`radiance.installed`, `paiton_installed`; a running container still counts so its Stop stays visible), and a saved engine pointing at a removed one falls back to ComfyUI. Also: **~6s of every installer-status recompute was `litellm --version` cold-starting** — memoized by launcher mtime, cold recompute 8.7s→2.1s.
- 0.5.405 (2026-12-09): **ComfyUI can start on both cards** — the GPU picker gained "Both cards · split per node" and `POST /api/comfyui/start` takes `{"gpu": [0,1]}`: both cards become visible to one ComfyUI process (lowest index primary), and nodes with a device input (ComfyUI-GGUF loaders and MultiGPU-style packs) pin a workflow's sections to either card, spreading VRAM across the pair. No `--multi-gpu` flag — ComfyUI core has no such argument, visibility alone enables the split. Single-card bodies unchanged.
- 0.5.404 (2026-12-09): **Model Map stopped double-counting one model as ~161 GB** — the store→disk matcher split `IQ3_S` into `iq3`+`s`, so the un-downloaded `IQ3_XXS` catalog row claimed the IQ3_S file and the map showed it twice (bogus managed row + orphan file row); quants now merge into one token (`iq3s`/`iq3xxs`/`q4km`) so variants can't claim each other's files, merged rows report one unit (GiB), and the whole matcher ladder moved out of the route into `_mm_match` with a regression test.
- 0.5.403 (2026-12-09): **Radiance uninstall actually uninstalls** — the installer's docker branch was a silent no-op (`_MEDIA_KINDS` lacked 'docker'), and `uninstall_radiance()` filtered `name=radiance-` (dash) while containers are named `radiance_<model>`, so nothing was removed and the leftover container pinned the image; filters now match plain `name=radiance`, the sweep takes every `stilldeadcode/*radiance*` image repo (incl. legacy `vllm-radiance`) and radiance volumes, media uninstall stays scoped to its own containers/images, and "Uninstalled: date" covers every backend/frontend card (all media slugs added to the log-kind list).
- 0.5.402 (2026-12-09): **cards show "Uninstalled: date"** — Paiton/Radiance/Strata uninstalls wrote no uninstall log so the card kept saying "Installed: <old date>"; they now record an uninstall log (visible under Logs) and clear the backend status cache, so badge + date line update instantly.
- 0.5.401 (2026-12-09): **installer badges update instantly** — finishing an install/uninstall/update (or losing the job to a backend restart) re-detects installer status right away; no page reload, no waiting for the next poll.
- 0.5.400 (2026-12-09): **Paiton uninstall wipes everything** — it removed only containers and left the 40 GB plugin image, `paiton-*` cache volumes and the 37 GB repo clone (model-cache weights included) behind; it now removes containers → all image tags/digest copies → volumes → repo (`remove_repo: false` opts out; confirm text in 9 languages says so). Radiance uninstall also removes its image + volumes (kept the 1.34 GB image before). New `tests/test_uninstall_completeness.py`.
- 0.5.399 (2026-12-09): **Backend Installers picker: LiteLLM finds LiteLLM** — typing "LiteLLM" used to open the **llamafile** card (the entry was missing from the frontend's installer lists, so the fuzzy matcher took the nearest real one); `LiteLLM Gateway (llm)` is now its own entry with a working card.
- 0.5.398 (2026-12-09): **LiteLLM Gateway — one OpenAI URL for the whole stack** (:4000): the Manager *generates* its routes from its own state — every running card becomes `svc-<key>` (served id probed live), every saved cloud endpoint becomes its `cloud-<id>` fallback, so chats stay local-first and fail over to cloud APIs only when the model actually breaks. Config written 0600 with a master key, proxy pinned to loopback; a **LiteLLM Gateway chat harness** chats any card through the gateway via a dedicated `gw_<service>` Hermes profile; the gateway also speaks `/v1/messages` (Anthropic) and `/v1/responses` in front of local models. `POST /api/litellm/router` regenerates after cast changes.
- 0.5.397 (2026-12-09): **LocalAI chats get OpenViking memory** — the Manager registers the OpenViking MCP connector with LocalAI and auto-wires it into every manager-linked proxy model, so LocalAI chats can search and read the viking store mid-conversation.
- 0.5.396 (2026-12-09): **LocalAI as a chat frontend** — a card can now attach to the LocalAI harness: the service is registered inside LocalAI (:8081) as a passthrough proxy model, making its web UI and `/v1` API a frontend for the Manager's service.
- 0.5.395 (2026-12-09): **media uninstallers actually uninstall** — llamafile, KoboldCpp, basalt, SGLang and TensorRT fell into the unknown-backend error branch; kill patterns are now path-anchored to each engine's real launch form, verified end-to-end.
- 0.5.394 (2026-12-08): **Manager Update is two deliberate clicks** — 'Install updates' now *arms* the
  dialog first: an amber row states that the current version becomes the rollback point before pull +
  rebuild + restart, and the buttons switch to **Back / Yes, update**; only the second click applies,
  so one click can no longer overwrite the last-known-good restore point's slot.
- 0.5.393 (2026-12-08): **paiton detection can no longer crash** — `detect_paiton_docker` parsed every
  non-empty `docker ps` line as a tab-separated container row, and a warning line *without* tabs (seen
  on the Windows CI runners) threw 'not enough values to unpack', 500'd `/api/media/status` and failed
  the Windows smoke test; only tab-separated rows are parsed now and the unpack is padded.
- 0.5.392 (2026-12-08): the README changelog list below was **backfilled from 0.5.378 to 0.5.391** —
  the GitHub page now shows every recent update, not just through 0.5.377.
- 0.5.391 (2026-12-08): **the GitHub page caught up with the app** — new *Chat with cloud providers*
  section (10 provider presets + custom URL, live per-provider model curation, server-side keys,
  Open-in-Hermes), a **media and extra engines** table listing every installable engine beyond the
  service backends (InvokeAI, WanGP, Fugue, LocalAI, ACE-Step, DiffRhythm, MusicGPT, SGLang,
  TensorRT-LLM, KoboldCpp, Llamafile, Basalt), installer entries for Strata, Brains & Tools and the
  chat harnesses, and LM Studio documented with the OpenViking MCP bridge (the retired Beledarian
  Suite references are gone).
- 0.5.390 (2026-12-08): **cloud card provider presets** — the add-endpoint form starts with a
  provider picker (Google Gemini, OpenAI, Anthropic Claude, DeepSeek, xAI Grok, Mistral, Groq,
  Cerebras, OpenRouter, Together): each fills its base URL (editable, so proxies work) and shows a
  'Get a key ↗' link, so adding a cloud model is name + key only; **Custom (paste URL)** takes any
  OpenAI-compatible server with provider auto-detected from the host, and model lists are curated
  live per provider behind a probe.
- 0.5.389 (2026-12-08): the Google model labels carry **free-tier quotas (RPM/RPD)**, and
  gemini-4-hydrogen joins the free tier.
- 0.5.388 (2026-12-08): the Google **model dropdown is curated** to current-generation chat models
  with **free / paid** tier chips instead of the raw hundreds-deep list.
- 0.5.387 (2026-12-08): **Launch chat opens the tab on click** — the ~10 s link mint can no longer
  get the popup blocked.
- 0.5.386 (2026-12-08): Google's `models/<name>` prefix is **normalized when storing the model**, so
  the saved default matches the selector and chat.
- 0.5.385 (2026-12-08): the cloud card grew **endpoint / chat-frontend / model pickers**, and
  Launch chat goes through the same harness layer as local models.
- 0.5.384 (2026-12-08): **Open in Hermes** — a cloud endpoint can launch a full Hermes agent session
  bound to that endpoint (tools + memory): probe pre-flight, force re-mint, and the key stays
  server-side in the profile's .env — never in the URL or browser.
- 0.5.383 (2026-12-08): the **cloud card moved to the left column**, aligned with the service cards;
  the Windows llama.cpp installer now skips releases whose assets are still uploading.
- 0.5.382 (2026-12-08): **cloud card** — chat with hosted models beside your local ones: up to 12
  API-key endpoints, chat proxied server-side so the browser never sees the key.
- 0.5.381 (2026-12-08): **native Windows support merged (PR #3)** — the manager now runs on Windows:
  Windows installers/services, PowerShell script parity and a CI bootstrap; main is the shared line
  for both machines.
- 0.5.380 (2026-12-08): **supervisor** — a watchdog that auto-restarts dead backend/frontend
  services, an alerts UI surfacing what it caught, and a log janitor keeping the journals bounded.
- 0.5.379 (2026-12-08): the **VERSION date line is restored** and a new `scripts/bump_version.sh`
  stamps version + date in one step — manual `echo` bumps had been silently dropping the date.
- 0.5.378 (2026-12-08): **security hardening + backup/rollback audit** — local-first network binds
  with an optional `MANAGER_TOKEN` gate, Origin/CSRF guard, tightened CORS and a 32 MB body cap
  (plus a re-audit pass closing Origin/GET, rebinding, throttle gaps and a popup XSS sink); backups
  now reject symlink members, the updater detects restarts via boot_time and waits properly for
  rollback, and per-machine `update_history.json` left the repo.
- 0.5.377 (2026-12-07): **three media backends that could not start are fixed, and 'Open UI' no longer opens
  the project's website.** MusicGPT was launched with `-p <port>`, which it reads as its prompt positional
  ('unexpected argument -p found') — it now uses `--ui-port` plus `--ui-no-open`. Llamafile had the same flag
  bug (llama.cpp's `-p` is the prompt; the port is `--port`) and is now labeled **Experimental**: the universal
  llamafile is an APE binary, and without a binfmt APE handler the kernel hands it to Wine, so a Wine/.NET
  install prompt appeared and then nothing ran. Fugue's generation helper failed with 'execve: Permission
  denied. Install fugue (it has fugue-helper-vulkan)' because `FUGUE_HELPER` pointed at the extracted tarball
  *directory* instead of the executable inside it; it now resolves to a real file (upstream's
  `~/.local/share/fugue/helper` first). 'Open UI' on the media card opened the project homepage for installed
  backends (KoboldCpp → GitHub, LocalAI → localai.io) because the installer's url is the homepage — it now
  opens the local UI port like the sidebar does, keeping the homepage only for backends with no web UI.
- 0.5.376 (2026-12-07): **the Radiance and Paiton media engines are labeled 'Experimental'** — an amber pill
  beside the engine picker, a plain line under the description ('Start, Stop and logs work, but this engine has
  no interface inside the manager — generation goes through its own API and results come back in the response,
  not the gallery. Expect rough edges.'), the same text as a tooltip on the two dropdown entries, and an
  'Experimental' tag on their sidebar rows. ComfyUI and the installed media backends keep their old labels: they
  ship their own UIs and are proven on this box. The flag is served by `/api/media/status`, so retiring it per
  engine is a backend one-liner. Labels in all nine languages.
- 0.5.375 (2026-12-06): the **'Logs' button moved out of the 'Getting started' panel** into the sidebar
  header, tucked under the LLM Manager icon, so the manager's log is one click from anywhere instead of
  buried two clicks deep in a help panel.
- 0.5.374 (2026-12-06): **'Logs' button in the sidebar header**, under the LLM Manager icon — the manager's own log (systemd user
  journal) in the dashboard, with a Backend / Web UI switch and live tailing, so "why did that start fail"
  no longer needs a terminal; new `/api/manager/logs` endpoint (fixed unit allowlist, clamped line count).
  The totals poller stopped printing a line every 5 s (65% of the backend journal) and now logs on state
  change only. Update-check commit/diffstat lists are capped at the newest 200 lines so a far-behind repo
  can't hand the card a 133 KB payload.
- 0.5.373 (2026-12-05): **Backend performance overhaul** — steady-state dashboard CPU cut ~5x (about 1.3 → 0.26 cores) and every card responds faster. GPU metrics now come straight from sysfs/hwmon — no rocm-smi subprocess per poll (card names cached an hour, util/temp/power/clocks read per-card, the AMD power-limit probe runs once per hour instead of thrashing pp_dpm_sclk); service CPU/RAM share one psutil snapshot; per-process VRAM probes dedupe (5s TTL); the LM Studio port probe is urllib, not curl. Short-TTL caches everywhere the frontend polls: model scan 15s shared with the Model Map, loader detection 30s, installer detection 30s per dropdown-set (two open tabs no longer thrash each other), media status 3s shared by both pollers, Strata monitor snapshots deduped under 1s. The vLLM version probe reads pip metadata instead of importing vllm+torch — 5 CPU-seconds down to 0.04. And the API now runs on waitress (threaded) instead of Flask's dev server: no more single-thread 'connection failed' flicker while a model is loading.
- 0.5.372 (2026-12-05): **Update All button in the header** (left of the Manager-style picker) — one click updates every installed tool, one at a time, through each card's own Update path: pip/uv tools stay in their own venvs, vLLM stays on its detected wheel channel, Strata checks the GitHub release and pulls the new ROCm image (old→new tag shown), Paiton pulls its repo, and installed media backends re-run their install scripts. Sequential on purpose (two resolvers in one venv would race), survives page reloads, and the dialog keeps a live per-tool summary — Updated / Up to date / Reinstalled / Failed / Skipped — with the resolver's 'Successfully installed …' line as the note. 'Stop after current tool' interrupts safely between tools; a half-applied pip upgrade is never killed.
- 0.5.371 (2026-12-05): **Qwen4 35B-A3B on the Paiton and Strata download cards** — completes the Qwen4 rollout (KoboldCpp, Llamafile, SGLang, TensorRT-LLM, Basalt, Radiance, vLLM, LM Studio already had it): Paiton's card now leads with the official `Qwen4-35B-A3B-rocm10-vllm029-20261205-r1` release — **3-bit W3A8** (~41 GB, 285 tok/s decode, 500K ctx, default) and **4-bit W4A8** (~45 GB, most accurate, 262K ctx), both first in the dropdown and in the loader catalog for Add-service. Weights self-fetch on first start (the release's own entrypoint fetches into `~/paiton-models/qwen4-35b`), serving goes through the release's own `run-qwen4-35b.sh` launcher with the `--weights 3bit|4bit` toggle, and the card's VRAM estimate understands the new context ceilings (499712 / 262144). Strata's card pins image **0.2.24 → 0.2.27** (the first release publishing a `rocm-gfx120x` build with the Qwen4 engine; 0.2.26 skipped gfx120x) and leads its model picker with five Qwen4 builds: Strata's own **Compact / Balanced / Ultra** `.strata` v1.2 packs plus Unsloth's **UD-Q4_K_XL / UD-IQ4_XS** GGUFs — sizes are the container's own download math (verified: a gfx120x probe starts `qwen4-35b-a3b/Compact`, auto-fetches the 384 MB `strata-q4-lite` engine and reports 33.6 GB for Compact).
- 0.5.370 (2026-12-05): **'Models' dropdown in the header** — the HuggingFace button became 'Models': it opens a dropdown with Hugging Face first and every source from the Getting Started popout below (ModelScope, Civitai, Ollama, Kaggle, GitHub, NGC, LiblibAI, Tensor.Art); each opens in a new tab. Also: every expanded section in the Model Map is now a short scrollable list (max ~10 rows) instead of spilling the card off screen.
- 0.5.369 (2026-12-05): **Media Curation: frame sequences collapsed by default** — the frame-sequence list (14+ entries of frame dumps) starts folded under its own header showing the count; your open/closed choice is remembered (storage key version-bumped so every browser picks up the new default once).
- 0.5.368 (2026-12-05): **Model Map: System data collapsible** — the Docker/venv/memory/chat block gets a chevron header like the other sections, collapsed by default; the item count + total stay visible on the header row and your open/closed choice is remembered.
- 0.5.367 (2026-12-05): **Model Map: rogue models collapsed by default** — every section (locations, rogue, system groups) now starts collapsed; whatever you open stays open, remembered per browser and in the dashboard settings store.
- 0.5.366 (2026-12-05): **Model Map: compact layout + click-to-reveal paths** — the per-location size chart merged into a mini bar inside each location header; model entries are one line (name · path · format · size); clicking any path (model file, rogue file, venv, OpenViking data) or a location's folder icon opens its folder in the desktop file manager via a new `/api/models/map/reveal` endpoint (path must exist, parent folder opened for files; loopback-only).
- 0.5.365 (2026-12-05): **Honest throughput metrics for every backend + zero-friction agent chats + all 76 security advisories cleared** — the Throughput card now runs a tiny **metrics shim** in front of llama.cpp-family engines (its port is the service port + 1000; off by default, on for LM Studio cards): it proxies every request untouched while measuring real **TTFT** from the first streamed token, **prefill speed** from the engine's own token math, and decode tok/s — so TTFT/prefill appear on llama.cpp and Strata cards that previously showed only decode speed. **Cache hit is now counted only where the backend actually reports it**: each engine is classified report-vs-not from its own `/metrics` output (vLLM, Paiton and Strata report; llama.cpp never does), non-reporting engines render a **dash** and are excluded from every average on the card and in the ledger — a missing metric no longer drags the cache average down as an invisible zero. A **shim on/off toggle** (power icon beside the expand arrow, hover explains that it only measures, caches nothing and changes no traffic) switches it per card; with it off, tok/s falls back to the raw backend. **Avg Cache hit** is now a persistent per-service ledger (cumulative cached/known-input tokens), shown on both the Throughput card and Total Generation, and the **cloud comparison blends each vendor's cached-input discounts at your measured hit rate**, quoting the system Cache avg next to the blended price. **Every chat path is metered** — tokens from Hermes chat sessions now feed the same totals. Agent chats work out of the box: **OpenClaw**'s gateway runs loopback-auth-free and the installer pins its model to the clicked service card (it used to default to a nonexistent OpenAI model, so replies died with "nothing returned"), **OpenHands Agent Canvas** is **pre-seeded with an LLM profile** on every chat click (`openai/<live model id>` at the card's endpoint, shim port when one is listening), auto-completing its "Add LLM API key" checklist step, **opencode** gets a scratch workspace per service (`~/opencode-workspaces/<service>`) so its project picker never blocks a first chat, and **OpenViking MCP is now auto-wired into all four harnesses** right after launch (Hermes profiles via plugin config + gateway restart, opencode `mcp.openviking`, OpenClaw `gateway.mcp.servers.openviking`, OpenHands `/api/settings/mcp/openviking`) with the Manager's OpenViking key never written into any harness config. **Security: all 76 Dependabot alerts on the default branch cleared** (5 critical, 33 high — `next` 16.1.4 → 16.4.5 plus every transitive npm fix: sharp, postcss, nanoid, js-yaml, cross-spawn…); `npm audit` reports 0 vulnerabilities and the Python side is clean.
- 0.5.364 (2026-12-04): **Media card: inline GPU picker, LLM hint, port at the bottom** — every engine on the media generation card (ComfyUI, Radiance, Paiton, and installed web backends incl. AppImages, which take the pinned HIP/CUDA_VISIBLE_DEVICES the same way) now carries an inline **hardware dropdown**: each card with its free VRAM, preselecting the emptiest one; Radiance additionally offers a **Both cards · TP2** combo since it's the one engine that tensor-splits today. The old Start dialog is gone. The card reads top-to-bottom: hardware badges → **GPU picker** → **⚡ "Tell your LLM to run these for you"** hint → description → model picker (where the card needs one) → counters; the **API :port** chip sits bottom-left, opposite the Generated: counters (Fugue-style port-less apps show nothing). All "not running / install it first / start to see stats" prose is gone — the Stopped badge and Start button already say it. Card header wraps instead of pushing controls off the card. A **Photo/Video/Audio capability chip row** sits under the hardware badges (Photo yellow, Video purple, Audio orange; bright + ringed when the engine does it, a light tint when not) — derived live from each engine's model catalog (Paiton/Radiance kinds, backend catalog `kind` strings), so it can never drift from what the app actually serves. The capability chips share the hardware-badge row (vendors left, capabilities right), and the bottom-left **API :port** now shows for every port-owning app **even while stopped** (ComfyUI falls back to its default :8188, Paiton shows the selected launcher's port) — a plain list of the ports each app takes, so a service card can be pointed away from one before it's created; the two genuinely port-less apps (Fugue's desktop app, DiffRhythm's scripts) show nothing. Sidebar **Model chats**: the row list's fixed 12rem scroll box is replaced by a **viewport-sized cap** (`calc(100dvh - 34rem)`), so the list takes every pixel left beside the GPU and System Monitor cards — those are never pushed off screen, and on a normal-height display all launcher rows are visible at once (only very tall lists scroll inside the list), and installed apps with a web UI keep their row even while stopped (dimmed). Apps with no web UI at all (Fugue AppImage, DiffRhythm scripts) get no sidebar row — nothing to launch. Every row, service or media, carries the **↑** reorder button, and the saved order (config/chat_order.json) now mixes service keys with media keys (`comfyui`, `radiance`, `paiton-<slug>`, `backend-<slug>`) so media launchers can be moved up among the chat buttons. Sidebar footer: the **Restart Manager** button now hugs the footer (it floats flush above it instead of drifting up after the monitor cards), and the "Last updated" label became **"Refresh speed"** — the 1/2/3 dots are the selectable poll speeds (the clock on the right still shows the last refresh), pressed right up against the Restart button. The **System Monitor** title is **sticky** — it stays pinned at the top of its panel while the GPU/RAM/storage rows scroll underneath it. Sidebar scrollers (chat list, monitor panel, Getting Started dialog) got **overscroll-contain** — when one hits its end the mouse wheel no longer chains out and starts scrolling the main dashboard next to it. **Main-window cards are now reorderable**: every card except the service card (which stays pinned at the top) carries a small **↑ handle** above its top-right corner that swaps it with the card above — the left column shuffles Media Generation, Backend/Frontend/System installer cards and Media Curation in any mix (an opened installer stays attached to its picker card), the right column shuffles Totals, Throughput, Benchmarks and LiveBench. Order persists on the backend (config/card_order.json via /api/card-order) so it follows the dashboard to any browser. The ↑ handle now lives **inside** the card, in its top-left corner just below the header icon (card content gets a slightly wider left gutter so nothing sits under it), and **every collapsed card matches the Total Generation card's collapsed height** — uniform rows, room for the handle even fully collapsed. The **Media Generation card is now collapsible** too (chevron in its header; the engine picker, Running badge and Start/Logs/Stop stay in the title row, state remembered). Collapsed cards also read as one uniform row now: each card's content is **centered on the y-axis** (no dead band under top-hugging headers), every card title uses the same bold display type (Media Curation, LiveBench, Benchmark Scores and Model Map previously rendered light), icons/titles/search fields now **hug the ↑ handle** (header left padding halved — content starts 4px past the arrow), and **every main-window card has a clickable collapse chevron on its right edge** — the three installer picker cards gained one (collapses the open installer; while collapsed it opens the installer picker). The sidebar **Restart Manager** button got **shorter** (same width). And the **service card** collapsed to the same size as every other card: it now pins to **89px** with its Start/Stop, harness pick, Logs and Benchmark on one line — the context readout and **Remove service** only appear when expanded (a destructive click shouldn't sit next to the collapsed quick-controls). Collapsing/expanding is now **motionless**: every card carries a fixed header zone (73px inside the 89px row, content centered in it), so titles, search fields, chevrons and the ↑ handle sit at the exact same pixel collapsed or expanded — cards grow strictly downward. The Media Generation card's chevron no longer wraps onto its own line (pinned to the title row's right edge). The three installer picker cards **remember which installer was open across reloads** (no more snapping back to expanded). The Frontend installer dropdown options dropped their version strings (labels only), and the Media Curation card moved its search into the title row (visible collapsed and expanded) with the media badges under the filter chips. README changelog: older releases now fold behind an "Older releases" toggle.
- 0.5.363 (2026-12-04): **True hardware sizes** — the service cards' **This machine** block (and every capacity label fed from it) was converting bytes ÷ 1e9, so a 32 GB R9700 read as 34.2, a 16 GB 9070 as 17.1, and 64 GB of RAM as 65.8. RAM and every card (rocm-smi, nvidia-smi, PCI/DRM fallback) now report the size the part is sold as: binary GiB first, snapped up to the nearest standard size when the measurement explains ≥90% of it (drivers and the kernel keep a slice, so a 64 GB box legitimately reports 62.7); odd readings stay raw rather than being force-fitted. This machine now reads 64 GB RAM + 48 GB across 2 cards (32 + 16), ~112 GB resident. Live usage gauges (System Monitor RAM bar, free-VRAM pickers, fit estimates) deliberately keep measuring real bytes — they meter what's there, not what the sticker says.
- 0.5.362 (2026-12-04): **Media Curation card** — a new collapsible card glued under System Information (same width, collapsed by default) shows everything the media generators made: ComfyUI's output folders plus the output dirs of every installed media backend, and any extra folders added in platform config (`media_gallery_dirs`). Loose files render as lazy thumbnail tiles (Pillow stills for images, ffmpeg first-frame grabs for videos) with a lightbox that plays images/videos/audio and steps through the list with the arrow keys; folders of 100+ numbered files (frame dumps) collapse to one row each with sample thumb, count and size. Filter by type/app/name, sort newest/oldest/largest, multi-select, and anything can go to the desktop Trash (restorable, never rm) or be revealed in the file manager. Scans are cached with a 60 s TTL and a manual rescan button; thumbs live in config/media-thumbs keyed by path+timestamp and are GC'd monthly.

<details><summary><b>Older releases</b> (click to expand)</summary>

- 0.5.361 (2026-12-04): **Model scans cover every drive** — the Model Map now also walks every mounted data drive (anything under `/run/media`, HDDs, NVMe spares, USB drives), not just the configured model dirs; the card lists each drive with capacity/free and a **Scan mounted drives** toggle per drive so you can exclude one without unmounting it. The llama.cpp/Ollama **Download a GGUF model** cards grew a **Download to** picker fed by the same roots — pick which drive a new GGUF lands on instead of always `~/models/gguf`. Drive walks prune heavy folders (Steam libraries, caches, dot-dirs), which turned a 4-minute-plus map scan over a 931 GB games drive into an instant one, and the llama.cpp download-status check replaced its per-model recursive search with one indexed pass (over 60 s → ~20 ms on the same drive).
- 0.5.350–0.5.360 (2026-12-04): **Benchmark context** — every benchmark run now stamps its own setup into the report when it starts: the GPU card(s) actually used (name, VRAM, **power cap in watts** — overclocking or power-limiting changes the numbers), the CPU model, any non-default Flags/Options, and the tokenizer the run used. That context shows as a hardware chip on each **Recent Runs** row (full detail in its tooltip), on every option of the Benchmark card's **Run** selector, in the bar-chart hover, and in the comparison table's meta line. The run selector now works in **both** comparison columns for **any** model pair — line up specific dated runs, e.g. the same model benched on different cards, instead of newest-vs-previous only. AMD power caps come from the card's sysfs `power1_cap` (rocm-smi doesn't expose caps); NVIDIA from nvidia-smi `power.limit`. **System Monitor drives** — the Disk row became one row per physical drive: every real block device (NVMe/SATA/…), mounted or not, each showing its model, mount point and used/total; a not-mounted drive still appears as a dim row so spare capacity is visible. Drives are discovered from /sys/class/block and mounts matched to their parent device, so one btrfs box with many subvolume mounts still reads as a single drive. (0.5.360)
- 0.5.289–0.5.349 (2026-12-04): **Backend depth** — service cards gain a collapsible **Flags/Options** section per backend (KV quant, CPU threads, experts-in-RAM, draft layers, …) with a **Default** toggle that clears them, colored **hardware badges** (NVIDIA/AMD/Intel/CPU — the vendor your machine has lights up bright, and running services light up the hardware they actually run on) plus a copy-paste snippet of vendor-recommended flags; llama.cpp/Ollama cards get a **Download a GGUF model** dropdown backed by a curated Qwen4 35B-A3B (and more) list into a shared `~/models/gguf` folder used by both GGUF loaders, with a **Stop** button that cancels any running install/update/download (live log dialog shows the running job); the **Generation Throughput** card now meters every backend that can report it — llama.cpp via Prometheus `--metrics` (cache-hit %, token counters, queue gauges) and the same for Strata, Paiton, Radiance — showing prefill/generation tok/s, TTFT, cache hit, and token totals (Ollama has no metrics surface upstream, so its card shows models + VRAM only); GuideLLM's installer card is now **Speed**; the frontend installer picker groups **Hermes VCC** under Hermes and marks agent chats (Chat/Agent); the Chat selector's up/down position now persists, and **Logs**, **Benchmark**, and the context readout moved up next to it; the service card now **remembers which card you selected** across reloads and Set/Start/Stop (it no longer jumps back to the top service); the Quick speed benchmark labels its tokenizer line **closest local match** (the exact tokenizer isn't always on disk — e.g. GGUF-embedded tokenizers); and the **Hermes Profiles** card now counts the **default** root profile too, matching `hermes profile list`.
- 0.5.287–0.5.288 (2026-12-01): **Ollama + llama.cpp installers** — two new installer cards so every first-party backend now installs from the UI: llama.cpp builds from source for your GPU vendor (ROCm on AMD with the detected `gfx*` archs, CUDA on NVIDIA, CPU otherwise; with two cards the default layer split pipelines the model across both GPUs — pipeline parallelism), and Ollama takes the official release that bundles both the ROCm and CUDA runtimes. Both get Install / Update / Uninstall, filesystem-only detection, and symlinks into `~/.local/bin` so the service cards find the binaries; the llama.cpp/Ollama cards sit in the left column and the Benchmarks (GuideLLM) card moved to the right.
- 0.5.280 (2026-12-01): **Benchmarks land** — service cards gain a **Benchmark** button (GuideLLM load test against the live service): Quick/Full suites, plain-language results (tokens/sec, time to first token, per-user speed at each concurrency, saturation point), live log dialog you can close and reopen mid-run, **Recent runs** history, and a **GuideLLM** installer card. Dialog is wider, and the Start button disables only while a job is actually in flight.
- 0.5.278 (2026-12-01): **OpenViking installer goes per-profile** — the card installs the server + embedding service + Hermes memory plugin into any profile and wires that profile's memory provider; System data in the Model Map uses stale-while-revalidate so it never shows a stale "Scanning" state.
- 0.5.273–0.5.277 (2026-12-01): **Model Map** — the dashboard now maps the whole disk: model homes grouped by location with file counts/sizes and resolved service references, a **trashcan** (untrack-or-delete with shard/layer group deletion and an in-use guard), a collapsible rogue section, and a **System data** section (Docker images/containers/volumes, Python venvs, OpenViking memory size, chat/session files) — indented and individually collapsible.
- 0.5.269–0.5.272 (2026-12-01): **Total Generation** — per-direction input/output totals with day and week averages (3-decimal tokens), average cost/hour, hover pop-outs explaining exactly what is counted, and a reset that archives the ledger first (archive dropdown with per-archive totals and deletes).
- 0.5.264–0.5.268 (2026-12-01): Appearance — six color templates (Classic/Ocean/Ember/Forest/Violet/Rose, light+dark), header style pickers (Manager Style + Hermes Style on any profile, live repaint), a sidebar currency selector (per-language defaults, BRL/MXN/GBP/CAD/AUD added), refresh-rate persistence fix, and stale tabs auto-reloading when a new version is installed.
- 0.5.251–0.5.260 (2026-12-01): **Hermes VCC** — installer card for the deterministic context-compaction engine (zero LLM calls) with a profile picker showing per-profile install status, an engine switch, and gateway-restart guidance; **model tools** cards (Codex CLI, Aider, Qwen tools) with a **Connect** button that aims the tool at a manager service, each marked Experimental; Getting-started pop-out (sidebar button + chat workflow); GPU card VRAM clock fixed to the effective rate (AMD); compact sidebar monitor cards.
- 0.5.10 (2026-11-30): Qwen tools card now defaults to a dedicated `~/qwen-tools-venv` instead of the vLLM venv — the tools are client-side and don't need the engine's venv, and sharing it let the tools' `pip -U` lifecycle touch the engine's pinned dependencies (pip check flagged a triton mismatch in the shared venv).
- 0.5.09 (2026-11-30): Qwen tools moved out of the vLLM card into their own **Qwen tools** installer card (new "Model tools" section under ComfyUI) — installs Qwen-Agent into any venv you choose + the Qwen Code CLI machine-wide, with Install / Update / Uninstall and a per-component installed badge; the tools work with any Qwen model on any OpenAI-compatible backend (vLLM, Paiton, LM Studio, Radiance, Ollama); the vLLM installer keeps its `qwentools` flag but now delegates to the shared script.
- 0.5.08 (2026-11-30): LM Studio lifecycle is now fully card-driven — the chat launcher no longer auto-starts the LM Studio server (loading models and starting/stopping backends happens only via the service card Start/Stop); portability fix — the backend's metrics CSV path and ComfyUI log path derive from the user's home directory instead of a hardcoded one.
- 0.5.07 (2026-11-30): Radiance is now a stable, first-class backend — per-service card selection (which AMD GPUs, tensor parallel, % VRAM claim, up to 1M-token context). All installer cards standardized on Install / Update / Uninstall (Radiance gains an Update); update flows hardened (fetch timeouts, stuck-card recovery after a backend restart, Paiton update rollback tag); the Qwen tools checkbox now installs immediately on check (with a non-root npm prefix fallback); Paiton install-detection fix (present image = installed) + clearer card wording; collapsible Getting-started card with HuggingFace backend routing; negative prefill-average fix.
- 0.5.06 (2026-11-29): Context and KV cache quantization are now set exclusively on the service card (context slider + 8-bit/4-bit KV toggle) — the options were removed from the Add Service and Start dialogs for all backends (vLLM, Paiton, LM Studio, Strata, llama.cpp). Multi-GPU dialog options (tensor parallel, parallel mode) stay for now.
- 0.5.05 (2026-11-29): Power & cost meter on the Generation Throughput card — live wattage per GPU (summed across up to 4 cards), session watt-hours, a cost-per-kWh input, and a live session-cost readout; service cards note that Hermes requires a minimum 60K context.
- 0.5.04 (2026-11-29): Per-service VRAM utilization slider (0–100%, capped at 97%) + `POST /api/service/{key}/vram` endpoint; service cards now show the model name; Paiton Qwen3.8 27B renamed from "big brain" to "3-bit W3A4".
- 0.5.03 (2026-11-27): KV cache + context controls on start cards for all backends; Paiton card Download button (pull image + download weights, no container start) + quantization/size in the model dropdown; Qwen3.8 27B MXFP4 weight choice; installer button layout standardized; GPT-OSS 20B added to vLLM + LM Studio catalogs; port-qualified `process_pattern` tip.
- 0.5.02 (2026-11-26): Model downloaders (vLLM + LM Studio, curated newest models in Q4/4-bit), Paiton release-model installer (any model, not just Qwen3.8), fork-of badge restored.
- 0.5.01 (2026-11-26): ComfyUI start/stop + GPU picker, Open UI button, OpenViking + LM Studio installers, LLM Manager updater.
</details>

