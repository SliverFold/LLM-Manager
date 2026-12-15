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

### Linux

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

### AppImage (portable — no Python or Node needed)

Prefer not to install anything? The [Releases](https://github.com/SliverFold/LLM-Manager/releases)
page carries a prebuilt `LLM-Manager-x86_64.AppImage` — or build it yourself with
`scripts/build_appimage.sh`. Either way it's a single self-contained file with its
own Python and Node. It works the same on any machine — it detects your GPU and
drives whatever is installed, exactly like the service version. The
dashboard's **Chat tab** talks to your models and cloud endpoints inside
the same window — chatting needs nothing external either.

```bash
# download it from Releases, or build it:
./scripts/build_appimage.sh          # needs the frontend built first (setup.sh does it)
./LLM-Manager-x86_64.AppImage        # opens the dashboard window (headless servers:
                                     #  starts in the background, open http://localhost:3100)
```

The one-time question at initial setup (first launch, desktop only) is only
about staying available at login — **install as services** (starts at login,
like the repo install), **menu + autostart** (stays a portable file, opens a
window at login), or **nothing at all**. Whatever you pick, while the AppImage
runs it *is* the running Manager: it starts the backend and dashboard as
background processes and the window is just a view onto them (if a classic
Manager is already up, it attaches to it instead of starting a second
backend). Headless launches are never interrupted;
`LLM_MANAGER_FIRST_RUN=run|autostart|service` answers initial setup for scripts.

Other commands: `stop`, `status`, `logs`, `start` (headless on purpose), `gui`
(force the window), `ports <backend> <frontend>` (it already uses **9100/3100**
by default, so it never clashes with a classic 9000/3000 install; this command
changes them permanently), and `install-service` —
the last one
switches to the boot-starting background services, the same as `setup.sh`.
Stopping the AppImage (window close, `stop`, or the services) also unloads the
models, containers and venv processes it manages — the AppImage owns its whole
stack.
First run unpacks into `~/.local/share/llm-manager` (your config and logs live
there; delete it to reset). On Ubuntu 24.04+ prefix with
`APPIMAGE_EXTRACT_AND_RUN=1` (the system lacks libfuse2).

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
<details>

<summary>Click to expand — run and watch models, chat, cloud providers, downloads, benchmarks, fine-tuning, Model Map, installers, themes</summary>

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

The **Benchmark Center** card runs [GuideLLM](https://github.com/lecl0429/GuideLLM)
load tests against a live service and explains the results in plain language:
throughput (tokens/sec), time to first token, how fast it answers per user at
each concurrency level, and the point where the GPU saturates. Pick a suite —
**Quick** (~6 requests, about a minute) or **Full** (a concurrency sweep,
~10 minutes) — watch the live log in the dialog (it's safe to close and
reopen; the run keeps going in the background), and past runs stay listed
under **Recent runs** with their numbers. The Center also hosts the classic
suites (Brains, Tools, LiveBench, basalt-bench) with their scores shown as
comparison bars. Install the engine itself from the **Speed** installer card.

### Fine-tune your own models (Experimental)

The **Training Center** card trains LoRA/QLoRA adapters on top of your
open-weight models. An **Engine** picker switches between two toolchains —
**Unsloth Studio** (fast, memory-frugal; runs headless or opens its Studio
web UI) and **LLaMA-Factory** (broad model/template coverage; runs headless
or opens the LLaMA Board web UI) — each with its own one-click installer
card. The card keeps a dataset library (with an Hugging Face downloader),
method presets, a live VRAM-fit estimate before you start, run logs with
loss/step progress, and an adapter library — finished adapters are saved and
can be loaded back onto a running model.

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
</details>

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
| **Unsloth** | Serve GGUF models (Unsloth Studio's llama.cpp server) with an OpenAI /v1 API and auto-captured API key | AMD (ROCm) |

Anything with a start/stop script and a port works — the backends above get
extra integration (model scanning, chat, etc.). For fine-tuning, the
Training Center (Experimental) offers two selectable engines with their own
installers: **Unsloth Studio** and **LLaMA-Factory** (LLaMA Board).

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
<details>

<summary>Local-only by default — how to expose it to your network safely, and what that protects you from</summary>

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

</details>

## Troubleshooting

<details>

<summary>White screen, missing GPU details, service won’t start, config not applying</summary>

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
</details>

## For developers

<details>

<summary>Manual install, systemd units, config format, backend API table, project structure</summary>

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
</details>

## Contributing

Issues and pull requests are welcome — see
[Issues](https://github.com/SliverFold/LLM-Manager/issues).

## Acknowledgments

This project is a fork of [vllm-model-manager](https://github.com/shihaohou/vllm-model-manager-)
by [Hou Shihao](https://github.com/shihaohou) — thanks for the original work.

## License

MIT — see [LICENSE](LICENSE).

## Changelog

- 0.5.511 (2026-12-15): **Compaction row on the LM Studio card** — the service-card context section exists twice (once per loader branch); the compaction row was added to the shared branch only, so LM Studio-based services never showed it. Both branches now render it under the context slider, independent of the GPU-strategy block (which hides when LM Studio owns the strategy). Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.510 (2026-12-15): **Instant compaction card** — reading it used to fire seven Hermes-CLI subprocesses (~10-15 s of pure boot time); reads now parse profile YAML in-process (0.09 s), writes still go via the CLI. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.509 (2026-12-15): **Compaction % dropdown fix** — the native `<select>` rendered as an un-themed white box with a black inner combo and tiny text in the AppImage's Qt window; it's now a themed custom listbox like the app's other pickers. No native selects remain. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.508 (2026-12-15): **Training hardware badges** — the Training Center now judges each engine against your actual GPUs from a sourced support matrix (Unsloth and LLaMA-Factory both officially support RDNA 4 / your R9700; RDNA 2 = limited/untested): per-engine chips, your gfx target in the engine picker, and Radeon caveat lines. Unsloth runs also drop `paged_adamw_8bit` on AMD (paged optimizers silently corrupt RDNA4 training). Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.507 (2026-12-15): **OpenCode + Codex local-server fixes** — OpenCode's compaction chip is live (verified `compaction.auto/buffer` keys in opencode.json), and the Codex connect block now declares `remote_compaction = "unsupported"` so Codex compacts client-side against local engines (existing connect blocks are backfilled idempotently). Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.506 (2026-12-15): **Compaction, one control** — a Compaction row under every service card's context slider and inside each frontend installer card (Hermes, VCC, Codex, Aider, OpenClaw, OpenCode, OpenHands): pick frontends with chips, set the trigger (Off/50/70/90/95%) or Apply-to-all. Hermes/VCC edits ride `hermes config set` (comments preserved, stray token counters nullled — the '73% surprise' killer); Aider/Codex/OpenClaw write their own config files in place with a `.bak-manager`. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.505 (2026-12-15): **Full fine-tune + bigger model lists** — Training Center gains a `full-ft` method (trains every weight, honest fit math, multi-GPU territory); an info popout on the Method picker explains what LoRA/QLoRA adapters plug into and their limits; Hermes/VCC/benchmark installer cards now swap Install→Uninstall when installed; KoboldCpp/llamafile/LocalAI/SGLang/TensorRT/InvokeAI model pickers expand from 3–6 entries to ~13–26 generated from the curated catalog. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.504 (2026-12-15): **LLaMA-Factory AMD installs get real ROCm torch** — the AMD path installs the full torch/torchvision/torchaudio trio from AMD's per-GPU wheel repo (gfx-leaf auto-detected; pytorch.org ROCm index as fallback) and verifies `torch.version.hip` after install — PyPI torchaudio's exact-version CUDA pin was silently replacing the ROCm set, leaving venvs that saw zero GPUs. Plus the Training Center's first test suite (15 tests: engine whitelist, run gating, estimate math, log parsing, generated run script) and the missing `tr.st.stopping` label. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.503 (2026-12-14): **Quant lineup in the model picker** — Unsloth download rows show size · recommended bit rating · quant count (e.g. `32 GB · IQ4_XS rec · 24 quants`) instead of the update date. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.502 (2026-12-14): **Unsloth model downloads + dataset freedom** — the Unsloth installer card downloads the top 30 GGUF repos from Hugging Face (quant picker incl. multi-shard UD groups, live progress, delete with freed GB); the Training Center adds live HF dataset search and paste-your-own datasets. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.501 (2026-12-14): **Second training engine — LLaMA-Factory** — Training Center Engine picker (Unsloth Studio | LLaMA-Factory) switches backend install, Board/Studio UI and headless runs; installer card, chat-template picker, shared adapter library. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.500 (2026-12-14): **Training Center marked Experimental** — amber Experimental badge on the card title; the fine-tuning flow is still a work in progress. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.499 (2026-12-14): **Unsloth Studio joins the backend installers** — picker entry + card with install/update/uninstall, installed/version/dir badges and shared log viewer; detection is filesystem-only so Training Center and installer agree on state. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.498 (2026-12-14): **Training card move arrow fixed** — the card-order whitelist dropped 'training', so its ↑ handle silently reverted on reload; reordering now sticks like every other card. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.497 (2026-12-14): **Unsloth serving backend** — Unsloth Studio now appears in Add Service: serve GGUF models (UD quants, context/KV/parallel/offload controls) with an OpenAI /v1 API, launch API key auto-captured onto the card and stable across restarts; one Studio shared with the Training Center, refusing to start over foreign port owners. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.496 (2026-12-14): **Training Center** — LoRA/QLoRA fine-tuning card: one-click Unsloth backend install (ROCm-pinned), dataset library with HF downloader, method presets, live VRAM-fit estimate, run logs with loss/step progress, adapter library. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.495 (2026-12-14): **OpenViking auto-wiring** — new Hermes profiles get the plugin, memory provider and OPENVIKING_* env wired automatically when the host runs OpenViking; the card's status is now host-aware (installed on the machine beats one unwired profile). Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.492–0.5.494 (2026-12-14): **Settings dialog polish** — compact scrollable options list, amber Experimental badges on Phone access and Start-at-login, scrollbar gutter. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.489–0.5.491 (2026-12-14): **One way to run classic suites** + **preference persistence sweep** — the Center's built-in LegacySuites launcher is the single entry point (GuideLLM, Brains/Tools/LiveBench, basalt-bench) with a collapsible “Latest speed” strip; Benchmarks, Media gallery, Cost Ledger and Cloud endpoint choices all survive reloads now. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.480–0.5.483 (2026-12-12): **Phone access** — drive the Manager from your phone on the LAN (Settings → Phone access: pairing QR/token, rotate, LAN origin fixes, VPN-safe pairing addresses, no more self-DoS throttle); LiteLLM Gateway gets its violet sidebar tag and can run a system-installed litellm; AppImage tab strip trimmed and labels enlarged. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.476–0.5.479 (2026-12-12): **Silent failures now ring the bell** — every non-fatal internal failure lands in the alert bell + journal, and **Settings → Diagnostics Bundle** zips redacted bug-report evidence (logs, config, GPU summary, browser console). Details in [CHANGELOG.md](CHANGELOG.md).
- Older releases (0.5.488 and before) live on their own page:
  **[CHANGELOG-archive.md](CHANGELOG-archive.md)** — the full per-release history.
