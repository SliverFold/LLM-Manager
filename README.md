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

**[Quick start](#quick-start)** • [What's new](#whats-new) • [Windows](#windows) •
[What you can do](#what-you-can-do) • [Supported backends](#supported-backends) •
[Troubleshooting](#troubleshooting) • [For developers](#for-developers)

---

## What's new

- **Windows runs the Manager natively.** One PowerShell command, no administrator
  rights: the dashboard, the LiteLLM gateway, the GPU monitor (NVIDIA and AMD), the
  model installers, Hermes profiles, the Model Map, Media Curation and remote access
  all work on Windows itself — not through a VM. The two areas that are not there yet
  (fine-tuning, OpenViking) say so on the card and name the reason instead of failing
  quietly.
- **One URL in front of everything.** The **LiteLLM gateway** card publishes every
  running model — local or cloud — as a single OpenAI-compatible endpoint, with
  separate keys per device, per friend and per app, each revocable on its own.
- **Reach your machine from outside it.** Pair a phone, a laptop or a second Manager
  over **Tailscale** or the LAN; a paired device gets its own token and its own view,
  and unpairing it takes one click.
- **Model Map.** Every model file, adapter, dataset and data store on your drives in
  one browsable map, with sizes, what is using what, and a **Show in folder** button
  that lands on the right file. Downloads, the map and the file manager now agree on
  one folder instead of three.
- **Media Curation.** The images and videos your media backends generate, collected in
  one place, deleted to the freedesktop Trash on Linux or the **Recycle Bin** on
  Windows — never past it.
- **Fine-tuning, experimentally.** The **Training Center** runs LoRA and QLoRA jobs on
  Unsloth or LLaMA-Factory with a preset, an estimate before you start, and progress
  read off the run log; finished adapters go straight back into the model library.
  (Linux; AMD support varies by architecture.)
- **Numbers, not vibes.** Benchmark any running model for tokens/s and time to first
  token, and watch live throughput per card next to the VRAM actually in use.

---

## Screenshots

**The manager dashboard** — model service cards, live system monitor,
generation throughput, and the one-click installers:

<img src="docs/screenshots/llm-manager-slideshow.gif" alt="LLM Manager dashboard — auto-advancing slideshow">

**The Hermes web UI** — the agent workspace the manager's chat buttons open
(sessions, cron jobs, profiles, and the model chat):

<img src="docs/screenshots/hermes-slideshow.gif" alt="Hermes web UI — auto-advancing slideshow">

**Browse every shot with the arrows** — the captioned gallery on the
[GitHub Pages front page](https://sliverfold.github.io/LLM-Manager/), for both the
manager dashboard and the Hermes UI.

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

### AppImage — Linux (portable, no Python or Node needed)

Prefer not to install anything? The [Releases](https://github.com/SliverFold/LLM-Manager/releases)
page carries the prebuilt builds, labelled by platform — the Linux one is
`LLM-Manager-x86_64.AppImage` — or build it yourself with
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

### Windows

One command in a PowerShell window — no administrator rights:

```powershell
powershell -ExecutionPolicy Bypass -Command "iex (irm https://github.com/SliverFold/LLM-Manager/releases/latest/download/install-manager.ps1)"
```

On the [Releases](https://github.com/SliverFold/LLM-Manager/releases) page the files
are marked by platform: **Linux** is `LLM-Manager-x86_64.AppImage`, **Windows** is
`install-manager.ps1` (run that one) and `LLM-Manager-windows.zip` (the package it
fetches). The `Source code` entries are GitHub's own archives, not builds.

It downloads the release package (`LLM-Manager-windows.zip`), unpacks it into
`%LOCALAPPDATA%\Programs\llm-manager`, builds the Python venv and the frontend there,
and registers the two autostart tasks (machine boot and logon). **Re-run the same
command to update** (the venv is
kept). SmartScreen warns once — the package is not code-signed yet.

Needs Python 3.10+, Node.js 18+ and git on PATH (git is what the source-based
media installers clone with). To have them installed for you, download that
script and run it with the switch, then open a **new** PowerShell window and run
it again (PATH only refreshes for new processes):

```powershell
powershell -ExecutionPolicy Bypass -File .\install-manager.ps1 -WithPrereqs
```

From a git checkout instead of the release package:

```powershell
git clone https://github.com/SliverFold/LLM-Manager.git
cd LLM-Manager
powershell -ExecutionPolicy Bypass -File windows\setup.ps1
```

Then open **http://127.0.0.1:3000**. The manager starts at machine boot and at
logon (two scheduled tasks; `-NoAutostart` skips that, `-NoBootStart` goes back to
logon only, `-Lan` listens on all interfaces), and
`windows\manager.ps1 status|start|stop|restart` controls it. Logs live in
`%USERPROFILE%\logs\llm-manager-*.log`, and `windows\uninstall.ps1` removes the tasks.

**What runs natively on Windows** — no VM, no WSL: the dashboard and its live
GPU/system monitor (NVIDIA and AMD adapters), llama.cpp and Ollama as Windows
services, the **LiteLLM gateway** (Model access, LAN and remote chat), the **Hermes**
cards including endpoint switching and profile discovery under `%LOCALAPPDATA%`,
ComfyUI and the other media backends' start/stop, **Media Curation** with
Recycle-Bin delete, the **Model Map** with real folder sizes, benchmarks, Tailscale
and Manager-to-Manager peers, and one-click installers for llama.cpp, Ollama,
LM Studio, ComfyUI, Basalt, the LiteLLM gateway, KoboldCpp, LocalAI, llamafile and
InvokeAI.

**Through Docker Desktop:** vLLM and the other container-only engines
(`docker pull vllm/vllm-openai:latest` first) — same card, same buttons.

**Not on Windows yet:** the **Training Center**, and **OpenViking's install step**
(the package itself has Windows wheels, and either run mode works there — see
the card explains both modes — but there is no Windows
install script yet). Both are refused on the card with the reason named rather
than hidden. What is being ported, and how far it has got:
[docs/windows-parity-plan.md](docs/windows-parity-plan.md).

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

### Share your models with other devices — the gateway & Model access

The **LiteLLM Gateway** puts one **OpenAI-compatible URL** (`:4000`) in front
of your whole rig: every running service card **and** every saved cloud
endpoint, with local-first routing (your GPUs answer; cloud APIs only catch a
failure) and dialect translation — a Claude-style `/v1/messages` or OpenAI
`/v1/responses` app can talk to it too. You control it from the **Network**
card, where its installer card lives: Install/Update/Uninstall plus **Start**
/ **Stop** / **Open UI**, with a **Running :4000** chip while it's up. Start
rebuilds the gateway's model list from what is actually running — start or
stop a service, restart the gateway, and its model list follows. There are no
router config files to edit by hand.

The **Model access** panel on the same card turns that URL into something you
can hand out safely:

- **Keys** — mint an API key with a name, an optional requests-per-minute
  cap, and an optional model scope (pick the served models from a list; you
  never type model ids). The plaintext key is shown **exactly once**, so
  store it when it appears. Keys never expire on their own — you revoke them
  from the same panel. A one-click **key database** (a small local database
  the Manager runs for it) keeps keys durable across gateway restarts.
- **QR pairing** — every key row opens a QR popup. Point a phone camera at it
  and it lands on your Hermes chat sign-in over the tailnet — if the chat
  isn't served yet, the QR falls back to the pairing link and the popup says
  which. The popup also breaks the connection into **Base URL**, **API key**
  and **Model** rows you can copy one at a time into any app's
  "custom provider" settings — that is all a phone needs to chat with your
  rig.
- **Friends** — after inviting a friend to your tailnet, one click mints them
  a full account: a key scoped to the models you choose, their own OpenViking
  memory space, and a setup script for their machine — pick **Linux / macOS** or
  **Windows** there, because the script has to match the *friend's* OS, not the
  one you are browsing from. Revoking kills the key and the memory account
  together.

Getting that URL to other machines is the **Tailscale** section on the same
card: publishing the gateway port with *tailscale serve* yields
`https://<machine>.<tailnet>.ts.net:4000` — reachable only from your tailnet.
Tailnet membership is the per-device gate, which is exactly why the keys are
scoped and why the dashboard refuses to be served at all until you have a
**network password** — and one account covers both doors: if you created an
account under **Settings → Phone sign-in (Hermes Web UI)**, that very password
*is* a Manager login (the Manager verifies it where Hermes stores it, nothing
is copied). The Manager only ever guides tailnet-only routes — it never opens
a port to the public internet.

The password covers every device **except this machine's own browsers** — that
is what lets the desktop dashboard and the AppImage window keep working with no
sign-in, and on a workstation you use yourself it is the right shape: you are
the boundary. On a machine other people can sit at, it isn't. **Settings →
Networking → Desktop dashboards must unlock too** turns that last exemption
off: this machine's browsers then unlock once with the same password, while
scripts and the CLI on it stay free (a process running as your user can already
read the password file, so the line sits at the screen, not at the shell). It
applies to every request, including one that arrives through Tailscale Serve,
takes effect without a restart, and can be undone from that same machine by
deleting the `MANAGER_WALL_LOCAL_BROWSER` line in `config/security.env`.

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
  Hermes memory-provider config. **You choose who runs them**: as a **service**
  (systemd user units, auto-restart, still answering after a reboot with the
  dashboard closed) or **with the Manager** (started as its children, watched and
  restarted if they die, stopped when the Manager closes — which needs no service
  manager at all, so it is how a Windows box runs them). One owner at a time:
  switching hands stops and un-enables the side that loses, and the card names
  whoever is running it right now.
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
  Requires Docker on Linux and an AMD GPU — a Windows Manager cannot run these
  containers and the media card says so instead of offering them.
- **Radiance (AMD multi-GPU)** — the high-throughput inference engine. It runs
  one model tensor-parallel across several AMD GPUs (e.g. 2× 16–32 GB cards),
  with context lengths up to 1M tokens. The installer pulls the Radiance Docker
  image; the card's **Download** button fetches a model from a curated list
  (each entry shows its size and the tensor-parallel count it needs). On the
  service card you then pick which GPUs to use, the % of VRAM to claim, and the
  context length. Requires Docker on Linux and AMD GPUs.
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

**What the installers do not do.** The Manager installs and updates the *tools
and their Python dependencies*. It does not install or repair GPU drivers or the
CUDA/ROCm toolkits — it reads them (driver version, ROCm archs, VRAM) and
installs wheels built for what it finds, but getting the driver onto the machine
is your job. It is not a model zoo: it downloads models you pick into the
serving stack's directory (or an external folder you set), and it will not
deduplicate a weight file that two engines already share. And it does not
install an inference engine onto a platform that engine does not run on.

**Platform support.** vLLM is a CUDA/ROCm engine and llama.cpp's Windows build
depends on a CUDA toolchain, so the Manager's vLLM/llama.cpp installer jobs are
Linux-only by dependency, not by choice — Ollama, LM Studio, KoboldCpp and
OpenViking remain the Windows paths to a running model. For training and other
Linux-only jobs the fix is WSL2, not new code. A Windows user who clicks a
Linux-only card gets the reason and the way out rather than a dead end: vLLM and
Strata say upstream ships no Windows build, so run them under WSL2 and add a
service card for the port; the benchmark runners say the same about their Linux
venv; any other kind names the Linux script the job would have driven.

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

**On Windows**, llama.cpp, Ollama and LM Studio run as native Windows processes and
the LiteLLM gateway installs and serves there too; the container-based engines
(vLLM, Strata, Paiton) go through Docker Desktop with the same cards and buttons.
The Training Center and OpenViking are the two areas not on Windows yet.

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
   both Manager services. (Or set a **network password** from the Network
   card → Tailscale section; it is stored hashed and behaves identically.
   Serving the dashboard to a tailnet requires one either way.) If you
   already made an account in **Settings → Phone sign-in (Hermes Web UI)**,
   that is already your Manager login: the gate checks your chat sign-in
   password where Hermes keeps it, so there is no second password to create
   (and changing it in Settings flows to the Manager automatically).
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

- 0.5.604 (2026-12-20): **Tools installed through npm are found where Windows puts them.** Codex, Qwen Code and the npm chat harnesses were looked for on the command PATH and then in `~/.npm-global/bin` — a Linux path that never exists on Windows — so a CLI the Manager installed itself could read as not installed there. npm's global folder on Windows is `%APPDATA%\npm`, its launchers are `.cmd` batch files, and Windows refuses to run a bare command name even after the PATH lookup finds it; detection now resolves an absolute path on both systems and every launch uses it, and a package with no runnable launcher says which directories it searched. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.603 (2026-12-20): **An update reports what it did to the running process.** "Rolled back — the UI is reloading." used to print while the Manager process behind the dashboard never changed, because the restart's output was discarded and its failure swallowed; the apply path checked nothing at all and always reported success. A restart is now confirmed (exit 0), refused with its code and output (non-zero, captured to `config/last_restart.log`), or reported as *issued, not confirmed* if it is still running at the deadline — and on Windows a release update was proven to replace the live service, new process and build stamp, with settings and autostart untouched. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.602 (2026-12-19): **The network wall now has a switch for this machine's own dashboard.** Turning Networking on asked every device *except* this one for the password, which reads wrong on any box more than one person can sit at: an unlocked screen could start, stop and read the whole stack without being challenged. Settings → Networking carries the decision beside the password itself — *Desktop dashboards must unlock too* — stored as `MANAGER_WALL_LOCAL_BROWSER=1`, reported by `/api/auth/status`, applied without a restart and honoured behind a Tailscale Serve hop, where only the proxy's stamp says where the request really came from. Local scripts and the CLI stay exempt on purpose. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.601 (2026-12-19): **A port conflict names who holds it, and Unload all really releases the port.** After a clean Stop the engine port stayed reserved, every Start refused with "already in use — stop whatever holds it", Unload all reported success, and only a reboot cleared it: the holder was root's `docker-proxy`, whose listening socket the Manager's own user can't even see. Refusals now name the container that still publishes the port, identify the proxy process, and say *restart Docker* when the socket belongs to the daemon; a container publishing a port that belongs to no card is removed on the spot. Unload all removes the containers it stops (an exited container keeps its port reserved) and re-checks every card port, warning about anything still held instead of reporting a clean purge — and every refusal is logged. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.600 (2026-12-19): **The media curation tab renders on a paired phone.** Thumbnails load as `<img>` tags, and a browser can't attach the wall's header to an image, video, or download URL — over Tailscale every thumbnail was remote and got 403'd into a blank box, while the desktop tab (localhost, exempt) looked fine. Pairing now also leaves a `SameSite=Strict` cookie the browser attaches to those loads; the gate accepts it but never counts it as a wrong-token guess, so a password rotation can't throttle the owner's own gallery. Already-paired browsers pick it up on reload — no re-pairing. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.599 (2026-12-19): **Windows stack backups restore, and the supervisor survives a kill.** Snapshots archived on Windows stored backslash paths the restore reader couldn't unpack — members now speak `/` everywhere (old archives still read). The launcher's `Start-Process -Wait` could hang forever after an external kill on PowerShell 5.1, so a killed backend was never respawned; it polls instead. First Windows self-update (0.5.598 → 0.5.599 via `install-manager.ps1 -Tag`) and a full backup→restore→restart round-trip ran on the VM with settings and memory intact. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.593–0.5.598 (2026-12-19): **The Windows dashboard stopped crawling, and memory arrived there.** One poll cycle now pays for one listener-table read — port health, Ollama, LM Studio and llama.cpp metrics all consult it instead of connecting first, which matters because a closed-port connect on Windows waits out its full timeout while Linux refuses instantly. OpenViking installs, starts and searches on Windows: the installer's PowerShell-written `ov.conf` carried a UTF-8 byte-order mark the RAGFS Rust parser refuses, so configs are written BOM-free now and re-runs heal old ones; the semantic loop (add → embed → VLM summary → find → read) closed on the VM. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.592 (2026-12-19): **The download catalogs caught up with December, and 4-bit is the headline** — 21 new models on the vLLM and LM Studio cards, chosen for what a 16/24/32 GB card can actually hold. Meta's **Muse Glimmer 1.5** (30B, multimodal, Apache 2.0) is 13-16 GB at IQ3_XXS/INT4, NVIDIA's **Nemotron 3 Nano 30B-A3B** (MoE, 3B active) 18-19 GB at IQ4_XS/NVFP4, and the ~100 GB tier — **Mistral 5 Nano** (NemoChonk 95B-A7B) and **Mistral Small 4 119B** — is offered honestly: Unsloth's dynamic 2-3 bit quants at 27-43 GB for one card, 4-bit only as multi-card rows. Every row was checked against Hugging Face's tree API (repo, exact filename, real byte size), and the catalog now says out loud that the newest archs need a current llama.cpp build and that Mistral's own repos are licence-gated, so its GGUF rows point at ungated quants. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.591 (2026-12-19): **The dashboard's own autostart route was an open door.** Sweeping the *dashboard* port on Windows instead of only the backend showed `/api/autostart` answering 200 to an unpaired LAN caller while every proxied API route correctly answered 403 — the Next server answers that path itself, so the Flask security gate never sees the caller, which on an AppImage meant any device on the network could read the install path and write or delete the owner's login-autostart entry with no credential. The backend now publishes `/api/authorize`, a no-op probe that only answers when the gate would let the caller through, and the route asks it with the browser's pairing token plus the proxy's real-client stamp: one decision for both servers, the probe behind the same gate so it cannot promote itself, and a backend with no probe fails closed. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.590 (2026-12-19): **A missing Hermes CLI is an answer now, not a crash.** Sweeping 85 read-only API routes on the Windows test machine left exactly two failures, both 500: `/api/hermes/webapp-access` and `/api/hermes/webapp-link`, both of which shell out to the Hermes CLI on a box that has no Hermes Agent installed, so `FileNotFoundError` came back as "Internal error (FileNotFoundError); see Manager log". Both now ask whether the CLI exists first and answer `installed: false` with the same wording as the manager status API, and `hermes_cli_path()` went through the platform lookup so a Windows Hermes install is found too. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.589 (2026-12-19): **Windows Networking now says when the firewall disagrees with it.** Uninstall left the LAN allow rule (`LLM-Manager-LAN`, TCP 3000/9000) behind on a machine with no Manager installed, so those ports stayed open to the LAN forever; and because only the toggle ever (re)creates that rule, anything else that removes it left `security.env`, Settings and `/api/phone-access` all claiming Networking was on while a LAN client got a bare connect failure. The GET reads the live rule now — present, enabled, ports, scope, and any Block rule for the Manager's own interpreter, which outranks the allow — and puts the plain-language reason in the message the panel already shows. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.588 (2026-12-19): **Turning the Manager's autostart off on Windows now reports as off.** The probe read only each scheduled task's `State`, and a *disabled* task whose process is still running keeps `State='Running'` indefinitely — measured: `Disable-ScheduledTask` succeeded, Task Scheduler's own column flipped to `Disabled`, `State` never moved, and both `.Enabled` readings came back empty. So `/api/autostart` said `enabled: true` for a Manager the user had just switched off, and the memory card kept promising it would bring the server back after a reboot on a box that would not come back. The flag now comes from Task Scheduler's export XML (`<enabled>false</enabled>`), folded in Python where a test can see it, verified through a Running → Disabled → Running cycle with the service untouched. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.578–0.5.587 (2026-12-18–19): **The Windows install got its first honest end-to-end pass, and eight fixes came out of it** — the upgrade one-liner stopped killing the install it was upgrading (its Mark-of-the-Web sweep walked the *previous* install's deep `node_modules`, hit MAX_PATH, and died after stopping the running Manager); a missing Docker stopped being a 500 that dragged the whole dashboard into a login card that demanded a password the install never created; a PowerShell function returning its whole output stream stopped calling a successful `npm install` a failure; the Store `python` stub stopped being accepted as a prerequisite; a toggle that meant something else (vision default silently dropped from the Strata card) and an install line that could not run on stock Windows (`iwr | iex` → `iex (irm ...)`) were fixed; a release that failed in `npm ci` because `eslint-config-next` caps TypeScript at <6.1 dragged the test workflow into building the frontend on the same Node the release uses; and the 0.5.586 setup script failed at *parse time* — `"$name: starting…"` is a scope-qualified variable reference in PowerShell, so a fresh install registered no scheduled tasks — which is why `install-manager.ps1` now re-checks its download with a literal `-LiteralPath` and 0.5.586 was pulled out of `releases/latest`. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.575–0.5.577 (2026-12-17–18): **Memory installs on Windows, four Windows decisions stopped being guesses, and the toolchain got dragged current** — the OpenViking card's Install button works there (the same eight steps as on Linux, and memory runs as the Manager's own child on a box with no service manager, coming back whenever the Manager does); start-at-login registers under the account Windows actually knows instead of a name the environment carries, winget's answer is read instead of inferred from an exit code, Basalt downloads are checksum-verified on both platforms, and memory on Windows asks where its embeddings come from instead of pointing at a port nothing listens on. Twelve dependabot upgrades landed — `next` 16.4.5 → 16.5.1, React 19.2.3 → 19.3.1, `lucide-react` across 1.0, `framer-motion` 12 → 15, `@types/node` 20 → 26, `typescript` 5.9 → 7 (native compiler) and the CI actions — each built in its own worktree because nothing in CI compiled the frontend then; **ESLint 10 was held back**, it kills `eslint .` through `eslint-config-next`. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.560–0.5.574 (2026-12-17): **A Windows friend can set themselves up, and the backends install there too.** KoboldCpp, LocalAI, llamafile and InvokeAI got Windows installers (llamafile is a Cosmopolitan/APE polyglot, so Windows runs the *same* GitHub asset Linux downloads once it is named `.exe`), and every shipped `.ps1` is AST-parsed in CI, which caught a `$asset:` scope bug before it reached anyone; the single-binary backends stamp the tag they installed into a `.version` file so a card never runs a 200–400 MB binary just to print a version; Hermes Desktop launches from Windows too (Store/MSIX by AUMID, source installs via `hermes desktop`) — with a correction, because the Manager had claimed Hermes had no Windows build; LAN peer discovery finally got its mDNS UDP 5353 firewall rule in all three dialects; and Windows got its own release package, installed or updated from one PowerShell line. The Model access setup script ships in PowerShell as well as bash, its config rewrite is byte-exact and safe to re-run (it stopped corrupting `config.yaml` on the second pass), the data folder is probed rather than assumed, one typed line — `iex (irm <url>)` — fetches the ~5 KB script instead of carrying it between machines, and every rewrite leaves a `.bak-manager` undo behind. Those scripts are now **executed** by the tests (real PowerShell, real `python3`), not read; the Windows package workflow also fixed its own checksum grep, and a GitHub API quota refusal on a shared runner IP is no longer mistaken for a broken installer. The LiteLLM route table now follows your models on its own: Start/Stop re-syncs the gateway, so a service started after the gateway no longer has no route and a stopped one no longer falls through to the cloud chain. Windows-only system calls are gone too: every one now goes through a shared platform guard, and a source scan fails the build if a raw call comes back. The Windows installers also stopped trusting their own steps: every step is verified after it runs. Later in that span, memory learned to ask **who** owns its server and embedder — a service, or the Manager itself as its own child, never both at once, which is the only way a box with no service manager runs it at all — and its startup became a switch read from the service manager instead of whatever was last clicked — and on a machine with no service manager it says **Startup not managed** rather than nothing; model pickers print each card's readable name with its **quant**, served id and port underneath, while the friend key you mint still sends the internal name existing scripts already spell; the Chat tab's key-holding relay was removed as dead weight; and the Windows note about OpenViking was corrected — the gap was a logon task, not a compiler. Details in [CHANGELOG.md](CHANGELOG.md).
- 0.5.532–0.5.559 (2026-12-16–17): **Friend accounts, tailnet Model access, the Manager itself behind a password, one password for chat and Manager, a real sign-in screen, and a phone drawer** — mint friends a full account (scoped LiteLLM key + pinned OpenViking memory) with a scannable `hermes://connect` QR whose Base URL / key / Model rows copy individually; serve the dashboard itself on the tailnet behind a hashed network password (the Hermes chat sign-in doubles as it, and a Serve hop can no longer masquerade as local); an unpaired Manager over LAN/tailnet shows a password card instead of a dead "couldn't load" wall; on phones the sidebar became an off-canvas drawer; the Model access QR lands a phone camera straight on the chat sign-in; Tailscale Serve moved to the Network card, the gateway installer card picked up Start/Stop and Open UI while the Media Generation engine list dropped it, Hermes Desktop gained Build/Launch, and served-model pickers default to running services, and the model search boxes refill themselves when a catalog load comes up empty, and the sharing story got a written end-to-end guide in the README (*Share your models with other devices*), the Settings account now says plainly that its one password also opens the Manager, and the Network card split into named sections that each collapse and remember on their own., and the LiteLLM gateway installer moved out of the dropdown into the first collapsible section of the Network card, and Windows machines got a PowerShell installer for the LiteLLM gateway, and a Windows box that is connected to Tailscale is no longer reported as daemon-inactive because there is no systemd unit to ask there. Details in [CHANGELOG.md](CHANGELOG.md).
- Older releases (0.5.531 and before) live on their own page:
  **[CHANGELOG-archive.md](CHANGELOG-archive.md)** — the full per-release history.