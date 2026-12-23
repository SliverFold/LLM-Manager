# Windows parity plan — porting the rest of the Manager to Windows

Status: **in progress, section by section** (started 2026-12-17). Read
`docs/windows-plan.md` for the scope rule (the `anddom03/LLM-Manager` fork, Linux
code edited in place behind `IS_WINDOWS`) and `docs/windows-port-scope.md` for
the 2026-11-27 upstream scoping note (target box, WSL2 idea) — that last file
still says "not yet built" and is history, not the current state.

## How a section gets called done

This box is Linux. The only Windows we have is the CI shard
(`.github/workflows/tests.yml` → `backend (windows-latest)`, plus
`tests/test_windows_*.py`, which are `skipif not IS_WINDOWS`). So each section
closes when:

1. the Windows-only tests in `tests/test_windows_installers.py` /
   `test_windows_scripts.py` are green on the windows-latest shard, and
2. cross-platform invariants have a test that runs on **both** shards (usually
   by monkeypatching `installer.pc.IS_WINDOWS`, see
   `tests/test_model_access.py::test_gateway_binary_prefers_windows_venv_layout`), and
3. a human runs the checklist below on a real desktop (anddom03's RTX 5070 box).
   CI proves command construction and detection logic; it does not prove the
   gateway answers on :4000 over a Windows NIC.

Never claim a Windows feature works from the Linux box. The honest wording is
"the job runs and the tests are green"; "works" needs step 3.

Two rules the first section paid for:

- **`.ps1` files are ASCII-only.** Windows PowerShell 5.1 (the shard's parser)
  reads BOM-less UTF-8 as the ANSI codepage, so an em dash becomes
  `a`/`€`/`”` and that `”` is a *quote character* to the grammar — inside a
  `"` string the file stops parsing, with a `Missing closing }` cascade. pwsh 7
  parses the same bytes clean, so the break is invisible until CI. Enforced by
  `tests/test_windows_script_hygiene.py`. Local check:
  `pwsh -NoProfile -Command 'ParseFile …'` — a Linux `pwsh` is worth having
  (`~/.hermes/tools/pwsh-*/pwsh` here), but it cannot see 5.1's encoding trap.
- **Shared tests must build the fixture the platform branch looks for.** A test
  that writes `venv/bin/litellm` proves nothing on Windows, where the launcher is
  `venv\Scripts\litellm.exe`; branch the fixture on `installer.pc.IS_WINDOWS`.

## Section 1 — LiteLLM gateway (Model access, LAN/remote chat) — DONE (CI green 2026-12-19)

Why first: the Network card now leads with the gateway (0.5.557), and every
remote/phone path routes through it. Pure Python, no GPU wheels, so it is the
cheapest real win.

Landed:
- `scripts/windows/install_litellm.ps1` — `<dir>\venv` (uv fast path, else
  `python -m venv`), `litellm[proxy]` + `litellm[extra_proxy]`, verify by
  importing `litellm.proxy` **and** asserting `venv\Scripts\litellm.exe`.
- `scripts/windows/uninstall_litellm.ps1` — path-anchored process stop (only
  processes whose cmdline contains this install's dir), then delete the managed
  dir, same policy as `scripts/uninstall_media.sh`. The keys container is left
  alone; the Model access panel owns it.
- `installer._windows_job_cmd` litellm branch, `litellm` added to
  `WIN_INSTALLER_KINDS` (that tuple is what makes a card installable at all).
- `installer.litellm_binary()` — vendored tell is
  `venv\Scripts\litellm.exe` on Windows (`bin/litellm` never exists there, which
  is why the gateway looked permanently "not installed"), system fallback globs
  `%LOCALAPPDATA%\Programs\Python\Python*\Scripts`.
- `installer._litellm_has_proxy()` — Windows launchers are PE stubs, not shebang
  scripts, so the `[proxy]` check runs the Scripts-dir sibling `python.exe`.

Everything downstream (`_media_backend_cmd`, `_litellm_write_router`,
`_litellm_master_key`, `/api/model-access/*`, the key store container with
`-p 127.0.0.1:PORT:5432` + a bind mount of the Windows path) is platform-neutral
and needed no change.

Still open inside this section:
- Human check on a real Windows desktop (the CI shard cannot do this part):
  1. `git clone` + `powershell -File windows\setup.ps1`, sign in, open Network.
  2. The **LiteLLM Gateway** section reads *Not installed* with an Install
     button (it used to read "not available on Windows yet"). Watch the job log:
     venv line, pip line, then `Installed: LiteLLM ...`.
  3. Reload: section header now says *Installed …*; Start → *Running :4000*.
  4. `Get-Process | ? Path -like '*\litellm\venv\Scripts\*'` shows the proxy.
  5. Model access: register the key store (needs Docker Desktop running), mint a
     personal key, then chat through the gateway from a phone or `curl`.
  6. Update and Uninstall from the same section; after Uninstall the Start
     button is back and `~/litellm` is gone.
- `os.chmod(..., 0o600)` on `manager.key` / `db.key` / router config is a
  near-no-op on Windows (read-only bit). Files under a user profile are already
  ACL'd to that user + admins, so this is hardening, not exposure.
- The friend-access download (`_friend_script_text`) now has a PowerShell sibling
  (`FRIEND_SCRIPT_PS`, `?platform=windows`); see Section 3, marked done there.

## Section 2 — Tailscale rail (remote access) — DONE; still needs a box running Tailscale

Landed:
- `_ts_state()` daemon state: Windows has no `tailscaled` unit, and
  `_ts_service_active()` returns False for every non-POSIX box — the rail said
  *daemon inactive* on a connected Windows client and skipped
  `tailscale serve status` with it. Windows now takes "the CLI reached its
  service" (`tailscale status --json` rc 0) as the unit-equivalent signal;
  `logged_in` stays separate, so NeedsLogin reads active+logged-out.
- `_ts_exe()` — PATH first (`shutil.which` honours `PATHEXT`, so
  `which('tailscale')` does find `tailscale.exe` when the dir is on PATH), then
  `%PROGRAMFILES%\Tailscale\tailscale.exe` for installs that are not. `_ts_run`
  and the `serve` route's 409 gate both use it.
- `_ts_setup_commands()` — Windows branch: `winget install --id
  Tailscale.Tailscale -e` + `tailscale up` (was: parse `/etc/os-release`, fall
  through to `curl … | sh`).

Corrections to the original scoping note: `/api/network-info` **already** had a
Windows firewall branch (`netsh advfirewall firewall add rule … localport=` per
port), so the LAN side needed nothing; and `tailscale serve` opens no inbound
port at all, so for tailnet access the Windows firewall is not in play.

Tests: `tests/test_tailscale.py` — seven both-shards tests flipping
`pc.IS_WINDOWS` (daemon active / logged-out / unreachable, POSIX branch pinned
so it cannot drift, setup commands per platform, `_ts_exe` PATH-win,
`PROGRAMFILES` fallback, and no Windows fallback on POSIX).

Still open inside this section:
- Human check on the Windows box: install Tailscale (winget or Store) → the
  **Remote access (Tailscale)** header shows the tailnet host chip, *daemon
  active*, and the Serve rows for 3000/9000/4000 appear after Serve; then open
  `https://<box>.tailnet.ts.net:9443` from a phone.
- If the Store build turns out to hide the CLI entirely (no `tailscale.exe`),
  the rail will read *not installed* honestly — the fallback covers the documented
  location, and the setup copy already points at winget.
- Inbound mDNS (UDP 5353) for peer discovery is a different question and lives
  with Section 3.

## Section 3 — Manager-to-Manager peers + LAN access — DONE, hardware check closed 2026-12-19

Audited rather than assumed:
- `peers.py` is platform-neutral — zeroconf (`ServiceBrowser`/`ServiceInfo`) plus
  `socket.gethostname()`; no `/proc`, no `os.getuid()`, no raw socket options.
  Nothing to port. What was missing was proof a Windows box announces **and** is
  discovered. Both directions are shown on real boxes now: `avahi-browse -r -t
  _llm-manager._tcp` on the Linux host returns
  `llm-25d3c24cad6181f9._llm-manager._tcp.local → 10.66.0.45:9000`,
  `name=WIN-VM ver=0.5.602` over the VM bridge, and the Windows box's own
  `/api/peers` lists the Linux host (`name=Compute2`,
  `api_base=http://192.168.1.170:9000`, `source=mdns`, `lan_enabled=true`).
- **Fixed (helps Linux too):** `_firewall_info()` listed TCP 3000/9000/9120 only.
  The "other Managers on the LAN" list is mDNS, so on any host with default-deny
  inbound the ports worked while the peer list stayed empty — indistinguishable
  from a broken feature. All three dialects now carry the link-local UDP rule:
  `netsh advfirewall … protocol=UDP localport=5353 remoteip=LocalSubnet`,
  `sudo ufw allow proto udp from <subnet> to any port 5353`, and the firewalld
  rich rule inserted before `--reload`. Pinned in
  `tests/test_gate.py::test_firewall_commands_open_mdns_for_peer_discovery`
  across windows / ufw / firewalld / none.
- **Friend access on Windows: DONE (0.5.565), and it was buildable work, not an
  upstream wall.** The earlier claim here — that Hermes desktop has no Windows
  build — was wrong (corrected in 0.5.562; Hermes lists Windows 10/11 x64 and
  ARM64 as Tier 1: Store / signed `.appinstaller` MSIX on Windows 11 22H2+, or
  `install.ps1` with `iex (irm https://hermesagent.com/install.ps1)`). What was
  actually true is that `FRIEND_SCRIPT` is bash, so a Windows friend could not run
  it at all. Landed: `FRIEND_SCRIPT_PS` selected with `?platform=windows` plus a
  *Friend runs: Linux / macOS | Windows* switch (the friend's OS, not the
  browser's), `winget install --id Tailscale.Tailscale -e`, `%LOCALAPPDATA%\hermes`
  as the Hermes folder with the script saying a WSL2 install wants the bash one,
  and a pure-PowerShell `config.yaml`/`.env` rewrite because the friend's `python3`
  may not be on PATH. `tests/test_friend_scripts.py` runs that generated code under
  a real PowerShell — parse, block-strip compared line-for-line against the Python
  the bash script runs, then the config step against a throwaway Hermes folder,
  twice, for no duplicated blocks and no BOM.
- The network password gate already restarts the Manager through
  `pc.restart_manager_windows`.

## Section 4 — Honest cards on Windows — AUDITED, already honest (two of my own claims corrected)

Correction to the first draft of this plan: it claimed `windows_kinds` was sent
but unused. It is used. `app.py` adds `windows_kinds` (=`WIN_INSTALLER_KINDS`) to
`/api/installer/status` when `IS_WINDOWS`, and `installer-section.tsx` prunes to
it: `allowedKey()` hides the Linux-only installer cards, the list is cached in
`dashboard.windowsKinds` so they do not flash up before the first status lands,
the llama.cpp card swaps to `inst.llamacppDescWin`, and the `frontend` build card
is dropped from the card order. That part is fine.

The media backends were the second candidate gap and they are **not** one. Every
consumer of `media_backends_status()` gates on reality: the installer picker
entries run through `allowedKey()`, the Media card's engine dropdown is
`filter((b) => b.installed && …)`, and the system sidebar does
`if (!b.installed || !b.ui) continue`. So on Windows those eleven POSIX-only
slugs are unreachable rather than offering an Install button that 400s. (An
`installable` flag on each row was tried, reverted, and rebuilt in a later
session — reverted again, with the reachability chain written down so a third
pass does not spend effort on it: a media card only renders for a slug in
`openCards`, `openCards` is only written by `pickInstaller`, and every backend
picker entry goes through `allowedKey(e.key)`, which on Windows admits only
`windows_kinds`. So an unportable slug's Install button cannot be reached. If a
future surface lists backends regardless of platform, derive the flag from
`_windows_job_cmd(slug, {}, 'install') is not None` — never a hand-maintained
list.)

Detection tells branched the way Section 5 required: `installer.detect_media_backend`'s
tell dict is POSIX-layout (`.venv/bin/<cli>`, `d/local-ai`), and every Windows
installer branches its tell in the same breath as its `.ps1` — litellm
(`litellm_binary`), basalt (`basalt.exe`), invokeai, localai, llamafile and
koboldcpp (`installer.MEDIA_PROCESS_TELL`). The sentence that used to sit here —
"only litellm and basalt branch today" — was an audit snapshot from before
Section 5 shipped; it is replaced by the fact, because a stale instruction in
this doc is exactly how a later pass ends up "fixing" something already fixed.

## Section 5 — Media backends + Hermes/OpenViking/Training — DONE; GPU, Store and Tailscale checks remain

**5a — KoboldCpp: PORTED (0.5.561).** The cheapest Windows backend and the
pattern case for the rest: upstream ships one release binary per platform, and
its CLI is identical (`--model`, `--port`, `--usevulkan`). Three names had to be
made agree — the asset the installer downloads, the file detection checks, the
binary Start execs — and they now come from one pair of constants per platform.
Upstream spelling is `koboldcpp.exe` / `koboldcpp-nocuda.exe` (**hyphen**, not
the underscore you would guess); NVIDIA picks the CUDA build, everything else
gets the Vulkan build, matching `install_koboldcpp.sh`'s vendor rule.
`scripts/windows/{install,uninstall}_koboldcpp.ps1`; `tests/test_koboldcpp_parity.py`
runs on **both** shards and pins the name agreement, and the `.ps1` dry run was
executed here under `pwsh` 7.5.2 — it resolved the live release (v1.126.2),
chose `koboldcpp-nocuda.exe` on this non-NVIDIA box, and wrote nothing. Not
yet run against a GPU on real Windows hardware (still the standing gap). The
check for whoever is at that box: Install → `koboldcpp.exe` (NVIDIA) or
`koboldcpp-nocuda.exe` lands in `%USERPROFILE%\koboldcpp` → download a GGUF →
Start → KoboldCpp's own UI answers on `:5001` and the Chat page can use it →
Update re-downloads in place → Uninstall removes the binaries and keeps
`models\`.

**5b — the rest, port or hide, grounded in upstream's actual release assets**
(re-read 2026-12-17 with `gh api .../releases/latest --jq '.assets[].name'`
rather than memory; the verbatim strings are in the rows that quote them):

| backend | Windows story (verified) | call |
|---|---|---|
| LocalAI | upstream is **`mudler/LocalAI`** (`LocalAI/LocalAI` 404s, and `install_localai.sh` already resolves mudler/). Latest tag `v5.2.0`, 27 assets, Windows among them: `local-ai-v5.2.0-windows-amd64.exe` (224,007,680 bytes) + `LocalAI-v5.2.0-checksums.txt`; there is also a desktop `LocalAI-Launcher-Setup-x64.exe` we do not use | **PORTED (0.5.563)** |
| InvokeAI | releases carry **zero assets** on every platform (checked the five newest) — do not build an asset-download installer against InvokeAI releases. Windows is a supported platform through `uv` + PyPI (and the Invoke Launcher EXE on invoke.ai), with broader vendor support than our POSIX script wires: CUDA, AMD ROCm *on Windows*, Intel Arc XPU wheels | **PORTED (0.5.563)**, AMD/Intel GPU accel not wired |
| llamafile | `0.10.7` ships 8 assets, none named `.exe` — but that is the wrong tell: `llamafile-0.10.7` and the `bin/llamafile` inside `llamafile-0.10.7.zip` are Cosmopolitan/APE polyglots, byte-identical in size (367,091,253), and upstream's own Windows instruction is "rename the file by adding '.exe' on the end". The fat binary bundles `ggml-cuda.dll` + `ggml-vulkan.dll` for x86_64 Windows (driver-only, compute >= 7.5, IQ quants stay on CPU; `llamafile-0.10.7-thin` omits the GPU libs; ROCm is a separate `ggml-rocm.dll` from HF `mozilla-ai/llamafile_0.10`) | **PORTED (0.5.563)** |
| sglang | `v1.0.0` release has **0 assets**; PyPI `sglang==1.0.0` ships only `cp311/312/313-manylinux_2_34_{x86_64,aarch64}.whl` — no Windows wheel anywhere | HIDE with reason |
| TensorRT-LLM | `v1.3.0` release has **0 assets**; PyPI `tensorrt-llm` is sdist-only (binary wheels live on pypi.nvidia.com, Linux only); support matrix says "requires Linux x86_64 or aarch64" and the release notes carry **"[BREAKING CHANGE] Windows platform support is deprecated as of v0.18.0"** | HIDE with reason |
| ACE-Step, MusicGen, WanGP, DiffRhythm, Fugue | POSIX/AppImage-shaped launchers (Fugue is literally an AppImage) | HIDE with reason |
| Paiton, Radiance | Docker containers on the host | separate decision — Docker Desktop is a different dependency, not a port |
| vLLM / Strata | vLLM has no native Windows (WSL only); Strata/Paiton ride on it | OUT (WSL is its own plan) |

**5b-i — LocalAI: PORTED (0.5.563).** Same one-binary shape as KoboldCpp, with
two differences worth writing down. LocalAI's asset name is **derived from the
resolved tag** (`local-ai-$($rel.tag_name)-windows-amd64.exe`), so the script
must never pin a version; and the Windows binary is ~214 MB, which buys two
things the POSIX script does not do: the download is verified against the
release's `LocalAI-<tag>-checksums.txt` (failing closed — a missing checksum
line for the asset aborts the install rather than skipping the check), and the
version is recorded in `local-ai.version` by the installer instead of obtained
by running the binary. `detect_media_backend` reads that stamp on Windows, so no
status poll ever spawns a 214 MB Go process. Uninstall mirrors
`scripts/uninstall_media.sh` for this slug: path-anchored stop, delete the whole
managed dir (LocalAI keeps its weights inside it), then the gallery model dir —
`~/.local/share/local-ai/models` on POSIX, `%LOCALAPPDATA%\local-ai\models`
here.

Verified here: the tag/asset resolution against the live release (`v5.2.0`, the
asset URL answers 200 with `content-length: 224007680`), the checksum line the
script parses, and the `--address 127.0.0.1:<port>` CLI carried over unchanged
from the POSIX launch because it is the same binary built for Windows.
**Not** run: the `-DryRun` of the new `.ps1` under `pwsh` (the turn that tried it
started from a background notification, so interpreter execution was blocked).
What replaced it is a permanent gate: `test_windows_script_hygiene.py` now
AST-parses **every** shipped `.ps1` with `pwsh -NoProfile -Command
[Parser]::ParseFile(...)` whenever a PowerShell exists (on PATH, or via
`LLM_MANAGER_PWSH`). That gate paid for itself before it was even committed:
`throw "... for $asset: expected ..."` is a PowerShell **scope-variable
reference** (`$asset:`), the file did not parse, and the ASCII check alone never
would have said so. All 21 scripts parse under pwsh 7.5.2.

**5b-ii — llamafile: PORTED (0.5.563).** The asset is the *same file* POSIX
downloads (`llamafile-<tag>`, verified live: `0.10.7`, `content-length:
367091253`); llamafile is an APE polyglot, so Windows runs those bytes natively
once they are named `llamafile.exe`. There is no CUDA-vs-CPU asset choice to get
wrong (the fat build carries `ggml-cuda.dll` and `ggml-vulkan.dll`), which also
means no vendor branch in the installer. Upstream publishes **no checksums
asset**, so this installer is size-floor + `.part`-then-move only and says so in
its header instead of implying a verification it cannot do. Note the inversion:
the Manager marks llamafile `experimental` because of a **Linux** problem (no
binfmt APE handler, so the kernel hands the MZ header to Wine and the user got a
Wine/.NET prompt); on Windows the same binary is simply native.
`tests/test_llamafile_parity.py` pins the name agreement and that the CLI keeps
`--port` (llama.cpp's `-p` is the *prompt* — a real burn).

**5b-iii — InvokeAI: PORTED (0.5.563), and the plan's premise was wrong.** The
table said "venv + `uv`", which is right about the mechanism but the row implied
an asset hunt that cannot happen: InvokeAI's five newest releases carry **zero
assets**, on every platform. The Windows job is therefore the same git checkout
plus venv that `install_invokeai.sh` builds — what changes is layout, not
distribution: `Scripts/invokeai-web.exe` instead of `bin/invokeai-web` (tell and
launch changed in the same breath), `--root <dir>` still keeps the model store
inside the managed dir so uninstall removes one directory, and the uninstaller
also drops `%USERPROFILE%\.invokeai`, the root InvokeAI uses when `--root` is
missing (POSIX removes the same `~/.invokeai`). Two things this port fixed for
**both** platforms:

- `_torch_stack` globbed only `lib/python*/site-packages`, so a Windows venv
  (`Lib/site-packages`, no version dir) would have rendered "installed, no
  stack" and the card would have under-reported the GPU vendor forever.
- Start/Stop were already portable (`psutil` + the port probe; `os.kill` with
  SIGTERM maps to `TerminateProcess` on Windows), so no branch was needed — but
  that means **Stop on Windows is a hard kill**, not a graceful shutdown. Worth
  knowing before blaming InvokeAI for a half-written file after Stop; our own
  installers are safe because single binaries land via `.part` + move.

GPU vendors on Windows: NVIDIA gets `uv`'s automatic CUDA pick, same as POSIX.
AMD and Intel install **CPU torch** and the script logs that plainly. POSIX wires
AMD only, by pre-seeding the ROCm torch trio from AMD's index, and there is no
Windows build of that trio we have verified — wiring an unverified index URL
would fail in the user's house, not ours. InvokeAI's own docs say AMD ROCm on
Windows and Intel Arc are supported, so this is a known gap, not a verdict.
`tests/test_invokeai_parity.py` pins the venv layout on both shards, that the
torch probe sees both layouts, and that the script *says* what it does not wire.

Check for whoever sits at the Windows box: Install → clone + venv run to
completion → card shows installed with a torch stack line naming the vendor →
Start → InvokeAI answers on 9090 → Uninstall removes `%USERPROFILE%\invokeai`
and `%USERPROFILE%\.invokeai`.

**5b-iv — the version stamps (0.5.563).** KoboldCpp, LocalAI and llamafile now
all record the release tag they downloaded in `<dir>\<slug>.version`, and
`detect_media_backend` reads it on Windows via `installer.WIN_VERSION_STAMPS`.
The KoboldCpp port claimed "the version comes from the release tag" while its
installer never wrote it down — the card showed *installed* with no version and
nothing errored, which is how an unwritten contract behaves. `tests/
test_windows_version_stamps.py` (both shards, no PowerShell needed) pins that
every stamp name in the table is written by the matching `install_*.ps1` with
`-Value $rel.tag_name`, and that POSIX never reads the stamp. Unlike the
`installable` flag in section 4, this table has no dispatcher to derive from —
it is a filename contract between a `.ps1` and Python, so it gets a test instead.

Check for whoever sits at the Windows box: Install → `local-ai.exe` +
`local-ai.version` land in `%USERPROFILE%\localai` → Start → LocalAI's UI
answers on its port and the Model picker can pull from the gallery → Update
re-downloads when the tag moves → Uninstall removes the dir and the gallery
models.

**5c — Hermes desktop: launched (0.5.562); OpenViking + Training Center pending.**
Hermes Agent supports Windows as a Tier 1 platform, so the Manager's old
`launch_hermes_desktop` refusal ("POSIX-only — use the Start menu entry") was
based on a false premise and is gone. Windows now has two launch shapes, which
do not share a mechanism: a registered Store/MSIX package is started by AUMID
(`explorer.exe shell:AppsFolder\<PackageFamily>!App`, AUMIDs identified by their
`!` because `Get-StartApps` also returns plain shortcuts), and an `install.ps1`
source install is started with `hermes desktop`. Detection reports `msix` and a
`buildable: false` (there is no source tree to build there), and the frontend
hides the Build button when it is not buildable instead of offering a job that
would fail. Both shards pin this in `tests/test_hermes_desktop_windows.py`;
whether `explorer.exe` really brings the package up on a desktop session still
needs the hardware check -- and the check needs a Store install as much as a
desktop: the test VM's `Get-StartApps` returns 88 entries and none of them is
Hermes, so there is no package there for `shell:AppsFolder` to launch.

**5c decision (0.5.563): OpenViking and the Training Center stay off Windows for
the first Windows release, and say why instead of disappearing silently.** Both
have blockers that are not port-shaped code:

- **OpenViking.** The venv, `ov.conf` and the Hermes profile wiring are
  portable. The two parts that are not: it runs as **two systemd *user*
  services** with auto-restart, and Windows has no equivalent we have chosen yet
  (a scheduled task at logon, or a Manager-owned child process — a real design
  difference, because a Manager-owned service dies with the Manager); and the
  package pulls `llama-cpp-python`, which on Windows means a compiler unless a
  wheel is verified first. It is also not what the Windows box is for: the memory
  service lives on the Linux machine, and a Windows Manager reaches it as a peer
  over the tailnet (Section 3), which is already ported.
- **Training Center** (Unsloth Studio + LLaMA-Factory). Both installers pre-seed
  a full torch trio from vendor indexes — ROCm per-arch wheels from AMD's repo on
  AMD boxes, CUDA otherwise — and `install_llamafactory.sh` says plainly why
  ("pip must never see a partial set"). There is no Windows build of those index
  sets we have verified, and a training run that silently gets CPU torch is worse
  than one that refuses to start. The port is its own project: a Windows torch
  matrix per vendor, verified indexes, then the `Scripts`-layout fixes this
  session already made for InvokeAI.

What landed instead is honest refusal: `_windows_unsupported()` now **derives**
its "installable here" list from `WIN_INSTALLER_KINDS` and names a per-kind
reason from `WINDOWS_UNPORTED_WHY`. The hand-written version of that sentence
listed six backends for months after LocalAI, llamafile and InvokeAI landed — an
error message that told users a port did not exist. `tests/test_windows_refusal.py`
pins both directions on both shards: every portable kind must appear in the
sentence, and a "why not" entry must not exist for a kind the gate accepts.

**5c revised (0.5.575): OpenViking is installable on Windows; the Training Center
still is not.** Two of the three blockers above turned out not to be blockers, and
the third was solved by a design choice rather than by finding a Windows service
manager:

- *"the package pulls llama-cpp-python, which needs a compiler"* — it does not.
  The PyPI page lists `openviking-*.whl` for **win_amd64**, and the embedder's
  GGUF model loads through llama.cpp the same way it does here. The Windows
  install script keeps the embedder optional anyway (`-EmbedApiBase` /
  `-LocalEmbed`), because pointing `ov.conf` at an embedding endpoint on any other
  machine is usually the better answer on a box without a spare GPU.
- *"it runs as two systemd user services"* — 0.5.574 made the *owner* a user
  choice (mode: service | manager), and manager mode needs no service manager at
  all: the server and embedder are the Manager's own children, supervised by the
  watchdog, stopped on Manager exit. The Manager already runs at logon as a
  scheduled task, so "memory comes back after a reboot" is true on Windows too —
  and it is now *checked* (the card reads the Manager's own task state instead of
  claiming it) rather than assumed.
- *what stays*: `pip install openviking` pulls a Rust core plus a CUDA-flavoured
  torch, so the install is a multi-hundred-MB download. That is a fact about the
  package, not a port gap, and the card's install button is the place to discover
  it — which is why the kind is now gated on the script existing rather than on a
  judgement about what the Windows box is for.

`install_openviking.ps1` (8 steps, the sh's shape) and `uninstall_openviking.ps1`
are the port; `tests/test_openviking_windows.py` pins the gate, the flag names the
dispatcher passes, and that the scripts create **no** service or second logon task.
Hardware check still owed: a first real install on the Windows box.

## Section 6 — Packaging ("the AppImage for Windows") — SHAPE CHOSEN + BUILT (0.5.563)

**Decision: a source archive plus a bootstrap script, not a single-file `.exe`.**
The user asked for "an AppImage for Windows"; there isn't one, and the two
heavier shapes were rejected for concrete reasons rather than taste:

- **PyInstaller / embedded venv** — the app is a Flask backend *and* a Next.js
  standalone frontend. Standalone needs a Node runtime, and its build output
  carries platform binaries (swc), so a single-file Linux-built artifact cannot
  run it. This is the option that fights the app.
- **Inno Setup / MSIX** — a real installer with an Add/Remove Programs entry and
  a Start Menu shortcut. Genuinely nicer, but it wraps the same payload, and
  `windows\setup.ps1` already registers the two logon scheduled tasks that are
  the actual "starts at boot" behaviour. Deferred, not refused.
- **Chosen: `LLM-Manager-windows.zip` (source) + `install-manager.ps1`.**

Why source-only is the right payload: the venv is not portable, and the frontend
build belongs on the machine that will run it. `git archive` gives tracked files
only, so `.venv`, `node_modules`, `.next` and `dist` cannot leak into the
archive; CI's shape check asserts both that `windows/setup.ps1` sits at the root
(which the bootstrap demands before unpacking) and that none of those build trees
are inside.

The user-facing command:

```powershell
powershell -ExecutionPolicy Bypass -Command "iex (irm https://github.com/SliverFold/LLM-Manager/releases/latest/download/install-manager.ps1)"
```

It downloads the asset, verifies it is not an error page by size, unblocks
Mark-of-the-Web, copies files over an existing install **keeping its `.venv`**
(the archive never contains one, so re-running is the update path), then runs
`windows\setup.ps1`. Re-running the same command updates.

Two honesty notes recorded here because they look like bugs:
- **No in-app "update" button for a zip install.** `app.py` only offers
  `self_update` for git checkouts (`'self_update': git_checkout and not appimage`),
  and a zip install is neither. Updates are the bootstrap re-run.
- **SmartScreen warns once.** There is no code signing yet; the bootstrap's own
  header says so instead of hoping nobody notices.

`.github/workflows/windows-package.yml` is a **sibling** of `appimage.yml` on
purpose (an AppImage build can fail on squashfs tooling without taking the
Windows package down), and `tests/test_windows_package_contract.py` pins the
asset name across the bootstrap, the workflow and the documented URL — the three
places a rename would turn into a 404 on the user's box.

Owed on hardware: run the one-liner end to end (prerequisites via
`-WithPrereqs`, venv + frontend build, logon tasks, dashboard on 3000). Partly
answered on the test VM, which is installed that way and running it:
`%LOCALAPPDATA%\Programs\llm-manager` with its own `.venv`,
`windows\manager.ps1`, both logon tasks registered, `:3000` serving
`.next\standalone\server.js`, and `-Tag` self-update exercised on it.
`-WithPrereqs` is the piece still unexercised.

## Section 7 — Benchmarks + GPU probes — VERIFY ONLY

`windows_disks`, cpu/RAM probes and the `nvidia-smi` field fallbacks
(`clocks.gr`, no `power.limit`) are already in `platform_compat.py`; the Dec 7
finding that `/api/gpu` came back empty on Windows was that field list. Confirm
the Bench center runs a committed suite there before calling this closed.

## Section 8 — POSIX-isms the port left running (0.5.570) — FIXED; the box has answered part of the list

Sections 1-7 branched the *visible* platform logic. This section is about the
calls that were copied straight through from the Linux code and only misbehave on
a Windows desktop — found by reading the shipped paths line by line rather than
by testing (which is all this box can do; see the rule at the top).

| path | the POSIX-ism | what Windows would have done |
|---|---|---|
| gateway bounce (`app._litellm_bounce`) | bare `signal.SIGKILL` | AttributeError → the proxy is never bounced, so it keeps routing the **old** table while every caller believes the new one is live — the exact failure 0.5.569 set out to end |
| shim pidfile ×2 (`app`) | `os.kill(pid, 0)` as "is it alive" | on Windows that path is `TerminateProcess`: the liveness probe **kills** the metrics shim it was asking about |
| install-job Cancel (`installer.cancel_job`) | `os.getpgid` / `os.killpg` | neither name exists on win32 → Cancel on a running install 500s |
| engine stop ×2 + probe (`traincenter/engines.py`), `runs.stop_job` | same | AttributeError when stopping a host engine |
| updater rollback (`app.rollback_apply`) | `build.sh` + `systemctl`, unbranched | both fail inside their `except` arms while the response says "Rolled back — the UI is reloading"; the running code never changed (`updater_apply` was already branched — the rollback was written after it and copied the pre-branch shape) |
| Hermes gateway restart (`app`) | `bash -c '<hermes> gateway restart'` | no bash on Windows → restart broken; the string never needed a shell, so it is exec'd directly now |
| Agent Canvas MCP registration (`app`) | `Popen(['bash', 'register_ov_mcp.sh'])` | FileNotFoundError *after* the canvas came up; the `.sh` is POSIX-only, the canvas itself (uvx) is not |

**Fix shape.** `platform_compat.py` is now the only place that touches these:
`SIG_TERM`/`SIG_KILL` (the escalation names SIGTERM where SIGKILL does not
exist), `pid_alive`, `group_alive`, `kill_group(grace, escalate)` and
`kill_tree` (POSIX: one group signal, because jobs start with
`start_new_session=True`; Windows: walk the child tree with psutil, terminate
bottom-up, kill the survivors after the grace). Call sites went to those
helpers, and three files lost a now-unused `import signal`.

**The probe that was supposed to prove the Windows kill found a POSIX lie.** The
app starts its long-running jobs with `subprocess.Popen` and never waits on them,
so once a job is killed the process it started lingers in the pid table as a
**zombie**. `psutil.pid_exists` answers True for it and `os.getpgid` still resolves
it, so `pid_alive` and `group_alive` both said True -- and with them
`traincenter/engines.py`'s `_pid_alive`, which is what the dashboard uses to call
an engine running (measured on Linux: after `kill_group` the group leader was a
zombie, `pid_alive` True, `group_alive` True, `proc.poll()` -15). The child
processes were fine; they get reparented and reaped, and the only pid that lies is
the one the app stores. `benchcenter/api.py`'s `_pid_alive` had the same hole
through `create_time`, so a finished bench kept status `running`. NT has no zombie
state, which is why none of this surfaced while Windows was being built. Both
probes now discount zombies, and `group_alive` falls back to asking whether any
*member* of the group is live, so a zombie launcher whose children are still
working does not read as finished -- psutil has no `pgid` attribute
(`process_iter(['pgid'])` raises ValueError), so that membership test is the
syscall, inside the guard where the scan allows it.

**Guards, because reading found one class and the same class will come back.**
`tests/test_windows_portability.py` scans every repo `.py` with `ast` (comments
cannot fake it) and fails the build on: a bare `signal.SIGKILL`, an
`os.kill(pid, 0)` probe, or a raw `os.getpgid`/`os.killpg` outside the guard. It
earns its keep in its first minute — it caught `installer.py`'s escalation, which
the hand pass had missed, then caught its own test file. Plus behavioural tests
for the POSIX arms of `kill_group`/`kill_tree`/`pid_alive` (reaping before the
liveness assert, or a zombie answers "alive") and a fake-pid test that the
gateway bounce asks for `SIG_TERM` then `SIG_KILL`.

**Coverage gaps closed from the same audit.** `install_invokeai.ps1` was the one
ported media installer with no `-DryRun` test on either shard (it resolves a
python and the torch backend rather than a release asset — now tested on the
Windows shard). `basalt_tools.bench_exe`'s `.exe` tell had no test anywhere;
`test_bench_exe_finds_the_platform_name` creates both spellings in both
locations so each shard must pick its own and prefer `bin/`.

**Checked and deliberately not changed.** `windows/install-manager.ps1` is not in
`test_windows_scripts.py`'s parse list but **is** covered by the hygiene glob
(`scripts/windows/*.ps1` + `windows/*.ps1` + `frontend/build.ps1`), so it is
ASCII-checked on both shards and parsed wherever pwsh exists — no gap.
`platform_compat.windows_disks`' sort key trips the type checker
(`-(d['size_gb'] or 0)`) but every append puts a float: inference artifact, not
a bug. `_port_holder_pids` already uses psutil. `traincenter/engines.py` still
builds the unsloth path as `VENV/'bin'/unsloth`, which is POSIX-only. The claim
under 5c that "the Training card on Windows is container-only, so it is
unreachable" was **wrong** — measured on the guest at 0.5.604, the dashboard
renders a full "Training Center / Experimental" section there with an Install row
and a *Start training* form. The picker's `windows_kinds` filter never covered it
because it is a section, not a card. 0.5.605 hides the section on the same derived
rule (neither engine kind in `windows_kinds`), so porting an engine lifts the gate
by itself; `tests/test_windows_refusals.py` pins the coupling. The engine path
itself stays a hardware check, not a branch.

**Owed on hardware (the arms CI cannot reach).** (1) Cancel a real running
install job -- closed further down this section: an InvokeAI install was
cancelled mid-run on the guest and its `uv`/`pip`/`git`/venv-`python` tree was
swept. The shape of that walk had already run once via ComfyUI Stop, which
killed the venv redirector **and** the base interpreter it re-execs (three pids,
children first, port 8188 free). (2) Stop a host engine via `kill_group` on
Windows -- **done on the guest**, through the same entry point the Training Center
uses: a three-level tree (6 pids once the venv redirector and the base interpreter
it re-execs are counted at each level), `kill_group(pid, grace=5)` returned True in
0.01 s, every pid was gone, and port 8123 came free. The port was held by the
*re-execed child*, not by the pid that was passed -- which is why the caller also
kills whoever owns the port, and why an already-dead or non-pid argument has to
answer False rather than raise; both are now asserted. It is a behavioural test
(`tests/test_kill_group_tree.py`) that runs on both shards rather than a one-off
probe. What is still out of reach is the *caller*: it needs a GPU or a container
runtime the guest does not have, and since 0.5.605 the section that reaches it is
hidden on Windows, so a Windows dashboard cannot start what it cannot stop.
(3) Updater rollback end to end on a Windows git checkout (the zip install has no
`.git`, so this path is dev-only there). (4) The Section 7 bench run, which needs a
real GPU -- the VM's display adapter makes any timing read there worthless. The
Section 6 one-liner first run has now been run for real on the guest (`-To
C:\Manager-preq -WithPrereqs -NoAutostart`: prereqs checked, unpack, venv, frontend
build, exit 0, the new directory at the same version as the primary), and it paid
for itself at once -- the behaviour *before* 0.5.607 was that such a run overwrote
the primary install's autostart tasks. `setup.ps1` registered the two task names
with `-Force` whichever directory it was installing into, so the second install
re-pointed `\LLM-Manager Backend` / `\LLM-Manager Frontend` at its own
`launcher.ps1`, and with `-NoAutostart` it then disabled them, leaving the box with
no autostart at all and only an already-running primary answering on `:9000`.
Nothing in the running install reveals this: it takes a task-definition read
(`Get-ScheduledTask` action path and state) to see it at all. The same names leaked
back the other way in `manager.ps1`, where they *were* on screen: it resolves a task
by name, so run from the second install `start` started the primary, `stop` stopped
it, and `status` printed the primary's state as `task: Ready` above its own `pid: -`.
A task is now identified by the launcher path in its action, which says whose it is;
a foreign one is reported (`not ours: runs <dir>`) and never touched. Checked on the
guest by issuing `stop backend` from the second install and confirming the primary
kept pid 956, stayed `Ready`, and still answered on `:9000`. Everything else in
this section is CI-verified as far as Linux can verify it: the source scans run on
both shards.

**ComfyUI on Windows is now end to end (guest `mgrtest`, which has no GPU).**
That box's only video device is the Microsoft Basic Display Adapter, and that
is what turned the start route's `gpu` gate into a wall: with no cards to
offer, the picker sent `gpu: null`, the gate answered 400, and the `--cpu`
branch underneath it -- the branch written for exactly this machine -- could
not be reached, because reaching it required passing an index. `d26f89f` made
an omitted key, `null` and `[]` one request meaning "no card". Started that
way, the server answered on 8188 in 10 s, an 18-step 512x512 txt2img finished
in 176 s on CPU, `mgrwin_00001_.png` appeared in `output/`, the gallery
catalog counted it (`media_images: 1`), and
`/api/media/gallery/thumb` answered 200 with a real PNG (`89504e47`, 508,718
bytes) on a box where `ffmpeg` is absent -- image thumbs never needed it.
Stop reported `killed: [6888, 8040, 9752]`: the venv redirector, the base
interpreter and the torchrun child, including **the child orphaned by the run
that aborted earlier in the same session**, and after it
`Get-NetTCPConnection` showed no listener on 8187-8189 and no ComfyUI python
process left. That closes owed item (1): the tree kill is now proven from its
caller, one Stop sweeping across two server generations.

**The generation counters are a queue sampler, so they depend on how often the
status route is called.** `total_images` / `last_gen_s` / `avg_gen_s` come from
diffing `/api/queue` prompt ids between status polls (`app.py:15171-15189`);
`COMFYUI_STATE` is a module-level dict, so that history lives until the backend
restarts, and the route returns its zero defaults whenever ComfyUI is not
running (`app.py:15149-15160`) -- which is why a stopped server reads
`total_images: 0` beside a `media_images: 1` that came from the persisted
curation totals. Tested on the guest rather than inferred: with no status call
during a 190 s generation the counters stayed at 0 because the sampler never
saw the id in a queue, and with one status call every 5 s the same generation
read `current_gen_s` climbing from 75.6 s to 171.4 s and then landed as
`last_gen_s: 176.4, total_images: 1`. Same code on both OSes, so it is not a
Windows gap, but a scripted or dashboard-less start will show empty stats next
to a non-zero media count, and whether the sampler should seed from `/history`
instead of only live queue diffs is a decision this write-up does not make.

**A second backend runs for real on Windows.** KoboldCpp was installed through
the Manager (one binary, `koboldcpp-nocuda.exe`, 89,600 KB plus a
`koboldcpp.version` stamp and a `models/` directory), a GGUF was pulled through
`POST /api/installer/media/download` (MiniCPM5-2B-Q4_K_M, 1,489 MB, into
`~/koboldcpp/models`), and `POST /api/media/backend/start` returned
`pid 8824` with `/v1/models` answering `status: loaded` 15 s later. A
`/v1/chat/completions` request came back 200 in 2.2 s with 24 completion tokens
-- the first non-ComfyUI engine to generate anything on this box. The card's own
row described it as `installed: true, running: true, active: {stack: "Vulkan
build", vendor: "cpu"}`. Stop said `KoboldCpp stopped (pids [2544, 8824])`: the
registered pid **and** a second found by name/port rather than trusting the one
pid it stored, after which no koboldcpp process existed and `:5001` had no
listener. A restart straight after took a fresh pid (1688) with no lock left
behind. The guest was left clean: no engine processes, ports 5001/8188/8000
free, only `:9000` listening, 15.3 GB free on C.

**That start message says GPU on a box that has none.**
`/api/media/backend/start` defaults `gpu` to 0 when the body omits it
(`app.py:16189`), passes it into `HIP_VISIBLE_DEVICES` / `CUDA_VISIBLE_DEVICES`
(`app.py:16220-16221`) and then composes
`'{name} starting on GPU {gpu} (pid {pid})'` (`app.py:16236`). On the card-less
guest the message read `KoboldCpp starting on GPU 0 (pid 8824)` while the same
route's status row reported `vendor: "cpu"` on a `Vulkan build`. Nothing breaks:
`CUDA_VISIBLE_DEVICES=0` selects nothing where there is no CUDA device, and
KoboldCpp never asked for one. It is the same family as the Section 9 cosmetics
-- the card showing a number the machine does not have -- and it is not yet
changed. It was, later the same day: the label now follows the host vendor, and
on this same guest the message reads `KoboldCpp starting on CPU (pid 3280)`
while `gpu` in the response stays 0 and the exported index is untouched; the
test pins that a host reporting `amd` still gets `GPU 1`.

**Install-job cancel is now proven on Windows, which closes owed item (1).**
InvokeAI was started on the guest -- its installer takes the documented
non-NVIDIA branch (`--torch-backend=cpu`) and pulls torch and diffusers through
uv/pip, so the job is a tree rather than a process -- watched at 5 to 7 live
processes, then cancelled 45 s into polling with
`POST /api/installer/cancel {kind: 'invokeai'}`, the call the card's Cancel
button makes. The route answered `invokeai job cancelled`; the job record ended
`status: cancelled, cancel_requested: true, exit_code: 15`; a same-kind
double-start while it ran was refused with
`409 invokeai install already running (job install-invokeai-...)` and allowed
again afterwards. After the cancel, the only processes still matching the name
were the probe itself -- `uv`, `pip`, `git` and the venv `python` were gone,
which is exactly what `kill_tree`'s recursive arm is for. Cancel does not roll
back: the partial checkout survived at 18,607 files including a working
`.venv\Scripts\python.exe`, matching POSIX where cancel never rolled back
either, and it is what lets a re-run resume instead of starting over. Deleting
that tree took `rmdir /s /q`; the `Remove-Item -Recurse -Force` attempt did not
report finishing.

**The status payload dropped job ids.** `JOBS` is keyed by id and the install
route returns that id, but `GET /api/installer/status` emitted
`list(JOBS.values())`, so a caller that did not keep the start response could only
address a job by `kind`. `POST /api/installer/cancel {job: ...}` was implemented
and unreachable from the status route -- fine for the UI, which cancels by kind,
and a trap for anyone scripting against it. My first harness tried to match a
job by id through that endpoint, matched nothing, and reported a cancel that had
never been sent.

**Fixed the same day, and verified on the guest.** Every job in the status
payload now carries its `id`. On Windows, while an InvokeAI install was running,
the status call reported `with_id=1/1`, the payload's own id fed
`POST /api/installer/cancel {job: 'install-invokeai-1797754461'}` and answered
`job install-invokeai-1797754461 cancelled`, and the record ended
`status=cancelled cancel_requested=True exit=15` with `workers_left=0`. The
negative cases are distinguishable, which is what makes the positive one mean
anything: an id not in `JOBS` answers `unknown job: <id>` and a finished job
answers `job is not running`. The first attempt raced that second message -- the
KoboldCpp re-install found its binary already cached and finished inside the two
seconds between the status poll and the cancel -- so the run was repeated
against a job that really takes minutes.

## Section 9 — The same class, second pass: product logic (0.5.570, later the same day)

The first pass read the *system-call* surface. The second read the product logic
with the same question — what does this line do on a box where the paths, names
and signals are different? These are all findings a 12 GB small-model Windows
desktop hits on ordinary cards, none of them syscall-shaped.

| path | what was wrong | what it did |
|---|---|---|
| `MEDIA_PROCESS_TELL` + matching (`installer`) | The Windows Basalt override was `('basalt_config.json',)` — an **argument**, and the matcher only looked inside `argv[0]`, so no process could ever match it. The POSIX `'basalt serve'` was equally unmatchable for the same reason. | The manager's own Basalt was invisible to Stop (falling through to "whoever holds port 8085" — possibly a Basalt the user started by hand) and to the running badge. One shared `tell_matches()` now: program name = `argv[0]`'s basename, tell words adjacent in argv, plus `MEDIA_PROCESS_ARG_TELL` (the config file only the manager writes) so a hand-run server is not taken for ours |
| `installer._proc_started` | Matched the whole joined cmdline (the loose rule the fugue incident killed) and then read `/proc/<pid>/stat`, which does not exist here | Every Windows call returned None, and since `MEDIA_RUN_SINCE` only covers manager-launched backends, a backend the user had started reported zero images/videos/audio instead of the real counts. Now `psutil.Process.create_time()` |
| `media_backend_active('koboldcpp')` | Probed the POSIX binary names | A correctly installed Windows card missed both builds, fell to the venv probe and reported no GPU stack at all |
| LocalAI gallery install | Hard-coded `local-ai` next to the `.exe` the Windows installer writes | Every "install these models" on Windows answered "LocalAI is not installed yet" on a box where it is installed |
| native llama.cpp `--python`, `scripts/download_comfyui_model.py` | `/usr/bin/python3.14` handed to a *native* backend / a module-level interpreter constant | `FileNotFoundError` before llama.cpp started; every ComfyUI model download died in Popen and the blanket job handler just marked it failed |
| `media_gallery._reveal_path` | XDG code with `os.getuid()` in it, unbranched | 'Show in folder' 500'd |
| `media_gallery.to_trash` | The freedesktop Trash is an XDG construct; on Windows it just makes a folder the Recycle Bin ignores | Media 'Delete' looked like it worked and left the file unrecoverable from any UI. Now .NET `SendToRecycleBin` through in-box PowerShell, and `explorer.exe` for reveal |
| `start_new_session=True` at 17 sites (`app.py`, `media_gallery.py`, `traincenter/*`) | CPython accepts and **ignores** that keyword on Windows | The console window `pc.detached_kwargs()` was written to hide stayed visible for shell jobs, training runs, shims and openers — and the code believed each child had a process group it could signal. All call sites now go through the helper |
| `installer._searxng_fix_dir_perms` | `os.getuid()` inside an `except OSError` arm | AttributeError sailed past the handler that was there to explain the failure: a clear "could not write settings.yml (permissions)" became a 500 |
| model downloads (`installer`) | Not a platform bug: three answers to "where does a download go". `hf download --local-dir` does **not** write the HF hub cache, but the card's 'downloaded' flag and Delete looked only there; LM Studio looked two levels deep where its own downloader writes one level | A 39 GB model on disk shown as "not downloaded", and Delete answering "not found on disk" for the folder the card created. One resolver — `DOWNLOAD_ROOTS` / `model_download_dir()` — now feeds the POSIX scripts, the Windows builder, the flag and Delete, and the delete fence gained both roots |

**Guards for this class.** `test_windows_portability.py` now also fails the build
on a direct `start_new_session=` outside the helper, an image-interpreter path
outside a platform branch, and a direct `os.getuid()/getgid()` outside the guard
(a trailing `# posix:` marks the handful that are genuinely POSIX-only). New
behavioural tests: `tests/test_media_process_tells.py` (the matcher rules, the
hand-run guarantee, `create_time` on a real child) and
`tests/test_model_download_paths.py` (download dirs, partials stay unfinished,
hub-cache models still count, delete reaches both roots, and the roots are pinned
against the shell scripts that write them).

## Section 10 — The PowerShell surface itself (0.5.571) — FIXED; the logon tasks are now box-proven

Everything above asked what a Python line does on Windows. This pass asked the
same question of the 25 shipped `.ps1` files, because on a real desktop the
installer *is* PowerShell: `scripts/windows/*.ps1` (18), `windows/*.ps1` (6) and
`frontend/build.ps1`, plus the two generated surfaces (`FRIEND_SCRIPT_PS` in
`app.py`, `pc.ps1_start`/`ps1_stop`). The scripts parse, the action-to-script
contract in `installer.py` has no missing or orphaned file, the vendor asset
names match upstream releases, and the scheduled-task registration is sound for a
no-admin install. What was wrong was mostly **what happens at the moment a step
fails** — the kind of thing that parses clean and only bites on a user's machine.

| site | what was wrong | what it would have done |
|---|---|---|
| `windows/setup.ps1`, `frontend/build.ps1`, `windows/install-manager.ps1` | `pip`, `npm`, `npx next build` and `winget` ran under `$ErrorActionPreference = 'Stop'`. Windows PowerShell 5.1 turns a **native command's stderr** into a terminating error | First-run setup aborts on an npm warning, mid-install, before the `$LASTEXITCODE` check that would have judged it correctly. Four sibling installers already worked around this; these three had not |
| `Invoke-Checked` in `install_comfyui`/`install_litellm`/`install_invokeai` | Compared `$LASTEXITCODE` without clearing it. A command that is not on PATH never sets it, and execution continues | A missing interpreter reported **PASS** on the previous step's 0. `install_comfyui.ps1` was also the one venv installer with no follow-up existence check, so it could print `Done` with no `python.exe` in the venv |
| 10 `Stop-Process -Id … -Force` sites | Unguarded, under `Stop`. Verified: killing a pid that vanished between enumeration and kill raises a *terminating* error | An uninstall dies half-done — binaries and the PATH entry already removed, the rest left behind — and the job reports it as finished |
| `pc.ps1_stop` | `$_.CommandLine.Contains('<path>')`: .NET `String.Contains` is **ordinal**, so a stored dir of `C:\Users\j` never matches the `C:\Users\J` the volume reports. `windows/manager.ps1` lowercases both sides, so the two stop paths disagreed | Stop silently found nothing from one entry point and reported success; the next start died on a port the old server still held |
| `uninstall_litellm.ps1 -KeepVenv` | `if ($KeepVenv) { Remove-Item -Recurse -Force $venv }` — the flag deleted the thing it promises to keep, and left `config.yaml`, `manager.key` and pairing records behind | Whoever reinstalled the proxy over a working environment lost the environment and kept the config |
| `windows/setup.ps1 -Lan` | Header promised "Windows asks about the firewall". A scheduled task starting at logon never raises that prompt, and no `.ps1` creates a rule | LAN installs bind `0.0.0.0`, look healthy, and refuse every inbound connection with no hint where the rule lives |
| `windows/install-manager.ps1` | Printed `http://127.0.0.1:3000` while `windows/ports.ps1` and `config/windows-ports.json` (gitignored, so absent from the release archive) decide the real port | A stale URL after any port override |
| `install_basalt.ps1` | No size floor on the download, unlike every sibling | A rate-limit error page (a 200 with a few hundred bytes) failed as "corrupt zip" |
| `install_llamacpp.ps1` | Temp dir keyed on the release tag, wiped at start and end | Two runs of the same tag delete each other's extraction mid-run |
| `installer.detect_llamacpp` | Read `.llama_cpp_version` only under `~/llama.cpp`, while the script writes it into `-Dir` | A custom install dir showed an installed card with no version |
| `app.py _ps_literal` / `FRIEND_SCRIPT_PS` | Friend display names and account labels went in with their Unicode intact, and one value sat inside a **double-quoted** PS string. 5.1 reads BOM-less UTF-8 as ANSI, where a curly quote becomes a quote character | A friend named with an em dash produced a script that does not parse on the user's box; a `$` in a label expanded as a variable |

**Guards.** `tests/test_windows_script_hygiene.py` now fails the build on a
`Stop-Process` without `-ErrorAction` and on an `Invoke-Checked` that does not
clear its `$LASTEXITCODE` sentinel — both textual, both shards, no PowerShell
needed. The 5.1-grammar parse lists in `tests/test_windows_installers.py` and
`tests/test_windows_scripts.py` were hand-maintained literals covering 23 of the
25 scripts; they now discover the directory, so a newly added script is parsed by
5.1 the day it lands. `tests/test_platform_compat.py` asserts the stop filter is
case-insensitive at the source level (fails on a Linux box), and
`tests/test_windows_scripts.py` runs the same trap against real processes on the
Windows shard with the pid file deleted, so only the command-line filter can find
the process. `tests/test_friend_scripts.py` generates a script from a name full of
curly quotes, an em dash and a `$`, and requires it to stay pure ASCII.

**What still needs the box.** 0.5.576 hardened four of these without confirming
any of them on hardware at the time; one of the four is now confirmed, and the
rest still need a backend installed that the test VM does not have. The task
principal in `setup.ps1` now comes from
`[Security.Principal.WindowsIdentity]::GetCurrent().Name` rather than
`$env:USERNAME` -- that is the robust form on a Microsoft-account or Azure-AD
desktop, and the test VM shows it firing: both tasks are registered for the real
user with S4U logon and carry logon **and** boot triggers, and the Backend
instance is live (`LastTaskResult` 0x41301, meaning still running, `:9000`
answering). The Frontend task's last recorded result is 0x800710E0 -- the code
Task Scheduler writes when it ends a running instance, which is what
`manager.ps1 stop` asks for -- so that task's logon start is supported by `:3000`
serving `.next\standalone\server.js`, not by its exit code.
`install_winget.ps1` now reads the package id out of the `winget list` output
instead of trusting its exit code. Basalt's download is now checked against the
sha256 upstream publishes in `release.json`, on both platforms (the `.minisig`
beside it is still unread: verifying it wants a signature tool neither platform
carries); the archive's `bin\basalt.exe` layout remains an assumption, found by
search rather than by contract. Long paths are called out before the frontend
build instead of after it fails, because `LongPathsEnabled` is an administrator's
setting -- `Copy-Item` over `frontend\node_modules` still has to survive the
limit itself. LocalAI's gallery scan now also asks
`%LOCALAPPDATA%\local-ai\models`, which is where its Windows binary is expected
to keep gallery models, and "expected" is still the operative word -- LocalAI is
not installed on the test VM, so the path stays an assumption until something
installs it.

## Section 11 — `app.py` itself (same release) — FIXED; the Hermes CLI shape is box-verified

A third read-only pass, over the 17,000 lines that decide what a card does, rather
than the scripts it calls. It confirmed the ported surface is clean — no
`SIGKILL`, no `os.kill(pid, 0)`, no `os.getpgid`/`killpg` outside the guard, no
`shell=True`, no `os.symlink`, `/proc` reads behind `_HAS_PROC`, Tailscale through
`_ts_exe`, mDNS peers cross-platform — and found the places where a **correct
call was still assembled the POSIX way**.

| site | what was wrong | what it would have done |
|---|---|---|
| `_litellm_ensure_running` | `env['PATH'] = bin_dir + ':' + PATH` — the separator is `;` there | The venv never reached PATH, prisma's generate step failed, and the gateway "did not come up on :4000" after a 120 s wait — for the service the friends, pairing and LAN routing all depend on |
| `_du_gb` | `du -sb`, caught, `return 0.0` | Every model, venv and OpenViking folder in the model map read **0.0 GB**, which reads as "not downloaded yet" and sends people off to fetch a 40 GB checkpoint again |
| `_openclaw_point_at`, openclaw harness | Bare `systemctl --user start/restart openclaw-gateway` | A 500 whose text was `WinError 2`, after the provider config had already been rewritten |
| Hermes endpoint switch | `systemctl --user restart hermes-gateway` on a box with no systemd | Reported failure **after** `hermes config set` had succeeded: the config was pointed at the new port and the UI said it wasn't |
| Stack restore | `_restart_after_restore` ran `systemctl --user restart` in a thread with no Windows arm | The response promised "Stack restored. Manager backend restarting to apply it." The thread died silently and the restored `services.json` was never loaded |
| LocalAI chat harness | `d / 'local-ai'`, unlike the media card's path | `FileNotFoundError` when clicking Chat on a LocalAI card installed on Windows |
| OpenHands harness liveness | `pgrep -f agent-canvas` (missing → `alive` stayed False) | "Agent Canvas did not come up on :8123" for a canvas that was booting fine |
| OpenHands stop | `pkill -f` | A no-op: the canvas stack kept running after Stop |
| `.exe` / `Scripts` spellings | Nine sites inline (`'x.exe' if pc.IS_WINDOWS else 'x'`, `'.venv/Scripts/...'`) | The rule a previous release had already been burned by, spelled out inline wherever a backend grew |
| metrics shim | The spawn was not in a `try`, and the ollama/lmstudio metric routes call it inline | Any spawn problem became an HTTP 500 on the card's metrics poll instead of the card falling back to the engine's own numbers |

**One rule instead of nine.** `pc.exe_name('basalt')` and
`pc.venv_bin(venv_dir, 'invokeai-web')` are now the only places that know a
Windows executable gets a suffix and lives in `Scripts` instead of `bin`. A test
fails on any inline `'x.exe' if pc.IS_WINDOWS` left in `app.py` or `installer.py`.

**Guards** — `tests/test_windows_posix_tool_calls.py`:
`test_posix_only_tool_calls_are_guarded_or_branched` (AST scan of every
`subprocess` call in `app.py`/`installer.py` whose argv[0] has no Windows
equivalent — `systemctl`, `journalctl`, `pgrep`, `pkill`, `nmcli`, `ufw`,
`build.sh`, … — each must sit near an `IS_WINDOWS` arm or a `shutil.which` probe),
`test_pgrep_and_pkill_do_not_appear_outside_the_platform_guard` (use
`pc.pids_matching` / `pc.kill_matching`), and
`test_path_environment_uses_the_platform_separator` (no literal `':'`/`';'` in a
`PATH` assignment). Plus `tests/test_model_sizes.py` — the `du` fallback measured
on a real tree, and a hub-cache symlink counted once — and
`tests/test_windows_platform_compat.py` for the naming rule on both fakes.

### Fifth pass — `get_gpu_info`, venv layouts, and the Hermes CLI (same release)

The Windows GPU path did not exist: `_gpu_amd_sysfs` needs `/sys`, `_gpu_metrics_rocm`
skips Windows, and there is no `rocm-smi` there, so `get_gpu_info()` returned `[]` on
an AMD desktop. That blanked the GPU widget, gave the ComfyUI picker no cards to
select (so its Start button no-oped behind a `selectedGpu === null` guard), and left
`_gpu_free_gb()` empty — the pre-start VRAM checks then quietly did nothing, and
`_get_gpu_vram_gb` fell through to its 16 GB default on a 12 GB card.

`_gpu_windows()` now answers from WMI (`Get-CimInstance Win32_VideoController` through
`pc.powershell`, TTL-cached because `/api/gpu`, the service poller and the fit
estimates all ask). Names and vendors are trustworthy. **Sizes usually are not**:
`AdapterRAM` is a field drivers populate with only 32 bits, so it reads exactly
`0xFFFFFFFF` on every card bigger than 4 GiB — which is every card this manager runs
models on. A reading of exactly that value is treated as *no reading*: the card
reports zero memory and carries `memory_unknown`, and `_gpu_free_gb` leaves it out of
the budget map entirely rather than entering it with 0 bytes free (in the map it would
mean "no room for anything" and refuse to start; out of it the caller knows the number
is not knowable here). A genuine 64-bit reading — newer drivers do report one — is
believed. The remaining honesty problem is `_get_gpu_vram_gb`'s 16 GB default, which a
Windows AMD card still lands on; the alternatives (`dxdiag`, DXGI through a compiled
helper, the engine's own log lines) all need a real desktop to choose between.

Also fixed in this pass, all the same "right call, POSIX-shaped part" family:

- **Nine more venv layouts.** `<venv>/bin/python` was written out in the ComfyUI
  Start argv (and in the matcher that reads that same command line back — so Stop
  missed it too), in four media launchers (wangp, acestep, sglang, TensorRT-LLM), in
  six "is it installed" probes (`detect_vllm`, `detect_paiton`, `detect_qwen`,
  unsloth, LLaMA-Factory, guidellm) and in three Training Center paths. All go
  through `pc.venv_bin` / `pc.venv_python` now, and
  `test_venv_executables_are_never_spelled_with_a_posix_bin_directory` rejects the
  literal.
- **The Hermes CLI was "not found" on a Windows box that has Hermes.** Three copies
  of the candidate list existed (the app, the gateway-restart route, the installer's
  detection) and none of them knew the native install under
  `%LOCALAPPDATA%\hermes\bin`, which is where the friend setup script looks. One
  helper, `pc.hermes_bin_candidates()`, with the Windows home first there and `~/.hermes`
  only as the POSIX (or WSL2) location.
- **`rocm-smi --showpids` ran on every status poll on Windows**, guarded but always
  failing, putting an error in the log on each TTL while the sibling AMD probes
  already skipped the platform.

**Still open in this family, and what each needs.** The unsloth / LLaMA-Factory
detectors read pip metadata at `lib/python*/site-packages/`, which is the POSIX venv
layout — a Windows venv keeps `Lib/site-packages` with no version directory; those
kinds have no Windows installer, so the card should be hidden there rather than
probed wrongly, and that is frontend work. Whether the
Windows Hermes CLI ships `hermes.exe` or a `.cmd` shim is settled: it is
`%LOCALAPPDATA%\hermes\bin\hermes.exe`, resolved as an `Application`, so
`Popen` on the resolved path needs no `cmd /c` wrapper. The npm CLIs (`codex`,
`qwen`) are settled too, and the guess in the previous draft was wrong in the
safe direction (Pass 14): `%APPDATA%\npm` **is** npm's global prefix there and is
on PATH even before npm creates the directory, its launchers are `<name>.cmd`,
`os.access(that, os.X_OK)` is **True** — so an `X_OK` gate is not a Windows break —
and `Popen` on the full `.cmd` path runs it with **no `cmd /c` wrapper**. What does
fail is the bare name: `Popen(['probe-cli'])` raises `FileNotFoundError`
(WinError 2) because CreateProcess applies neither PATH nor PATHEXT to a name
without a suffix, which means the string `shutil.which` answers with is not a
string `Popen` accepts. `pc.npm_cli_path` now returns a full path (PATH first, then
`%APPDATA%\npm` there / `~/.npm-global/bin` here) and callers never fall back to
the command name. `lms` stays an assumption: LM Studio's CLI is not on the test VM
and its Windows layout is unverified.

**Known and left alone, on purpose.** `os.chmod(0o600)` on `auth.json`, key files
and `friends.json` is decorative on Windows (it toggles one read-only bit); the
protection is the per-user `%USERPROFILE%` ACL, which is why the intent still
holds. `_lan_ip` loses its VPN/bridge interface heuristics there (the UDP
default-route fallback answers) and `_lan_cidr` returns no CIDR, so the firewall
panel prints rules without a subnet. `watchdog` and `network_info_get` read
`os.environ['PORT']` while `main()` resolves the port from
`config/windows-ports.json` — consistent under `launcher.ps1`, which sets the
variable, and only wrong for an ad-hoc `python app.py` on a custom port. The
legacy native vLLM start is still a bash one-liner (vLLM has no Windows
installer, but a Linux stack backup restored onto Windows recreates the card).
OpenClaw is now refused by name on Windows rather than raising. Whether the
Windows Hermes CLI ships `hermes.exe` or a `.cmd` shim is unverified — the
fallback paths use `pc.exe_name` now, but a `.cmd` would need `shell`-style
resolution that `Popen` does not do for us.

---

## Pass 6 — 0.5.596: the probe-TTL fan-out, and the first green Windows CI

`test_all_the_media_ports` still failed on Windows-latest after the .592
probe gating. The real mechanism: the media fan-out called
`get_live_service_status(force=True)` for every service, and each forced
call re-ran **all four** `_system_port_map()` scans — ~1–2 s each under
Windows `process_iter` — so the fan-out outlived the shared snapshot's 1 s
TTL and every later card re-enumerated the system again. `live_context()`
had no sharing at all (force=True per card, ~6–7 s per poll, p99 2.6 s).
The `live_context` closed-port failure was the same family: the wrapper
probed even for a card with no port in config, and the test patched only
the inner symbol.

Fixes (one commit): snapshot TTL 3 s + single-flight waiters on
`/api/services` and `/api/media/status` (same shape `/api/gpu` already
used); the media fan-out reuses the process→port map captured before the
loop; `live_context()` renders the whole card tree from one
`_status_snapshot()` and reports configured-but-closed ports as `stopped`
without probing (the .593 invariant, now shared by every caller).

Guest upgrade 0.5.594 -> 0.5.596 over SSH. Two false starts: launching the
upinner script with `Start-Process` from the ssh session produced an
instant no-op (redirect files created, zero bytes, no transcript) — even
after the missing-scp was fixed. `Invoke-CimMethod Win32_Process Create`
(spawns under the WMI provider, immune to the ssh pipe dying; ReturnValue 0
+ ProcessId = proof of life) worked: VERSION -> 0.5.596, service restarted
on 9000. The pitfall is recorded in the kvm-windows-vm skill.

**Windows-latest test job: SUCCESS** — the first green Windows run in this
chain (Windows AppImage x64 also built). The 0.5.596 tag carries all
Linux artifacts plus the two Windows ones; the installer.py/app.py syntax
alerts on Code Scanning for this ref are the known whole-file-rewrite
artifacts (no new alerts vs 0.5.594).

Guest sweep (57 routes, same tree as the 0.5.592 baseline — 42x200,
11x404, 4x400, zero status flips, zero regressions):

| route | before | on 0.5.596 |
|-------|--------|------------|
| /api/services | p99 2616 ms, worst cold 2517 | 12–14 ms flat (10x) |
| /api/media/status | 3912 ms/poll | 14–16 ms |
| /api/phone-access (cold) | 10444 ms | 405 ms |
| /api/network-info (cold) | 7391 ms | 424 ms |
| per-service perf-presets | 1453 ms | 16 ms |
| /api/gpu | WMI per call | 300 s TTL; 1162 ms only on first call |
| /api/media/logs?engine=radiance | 500 (docker Popen) | 200 "docker is not installed" (85 ms) |

Still slow by design on cold (first WMI/netsh call, then cached):
`/api/hermes/desktop` (1.4 s), `/api/gpu` first call (1.2 s),
`/api/network-info` (0.42 s). Remaining open probes of the same family,
not yet gated on the listener table: `_port_health` (~1033, 2 s),
ComfyUI `/api/ps` + `/api/version` per card (~10406/10417, 3 s x 2 per
stopped card), `/v1/models` (~10572, 3 s), `/metrics` (~10830, 1.5 s).

---

## Pass 7 — 0.5.597: the last probes gated, and the first engine started on Windows

All four remaining direct probes now consult `_port_listening(ttl=3.0)`
before connecting: `_port_health`, the Ollama `/api/ps`+`/api/version`
pair (one gate covers both), the LM Studio `/v1/models` fallback, and the
llama.cpp `/metrics` read (which was paying 1.5 s per refresh even on a
stopped card or one started without `--metrics`). The new test monkey-
patches an exploding `urlopen` behind the table gate, pinning that a
closed port never reaches a socket. 640 tests green; tag `v0.5.597`,
Windows CI green, both Windows artifacts published.

Guest upgraded 0.5.596 -> 0.5.597 (same WMI `Win32_Process Create` path;
the Start-Process-from-ssh no-op is now permanent in the harness scripts).
Sweep after the upgrade: same 57-route profile — 42x200, 11x404, 4x400 —
zero status flips.

**First full engine lifecycle ever run on Windows**, with the guest's
tiny `Ivonnet-0.8B-Q4_K_M.gguf` llama.cpp card (CPU only — the VM has no
GPU, which is the whole point of the box): `POST /api/service/<key>/start`
-> running at t+5s, model loaded and one inference pass completed per
the card log (85.6 t/s prefill / 36.4 t/s decode on 8 vCPUs), direct
`GET :8010/metrics` -> 200 with `llamacpp:prompt_tokens_total`, the
manager's `/api/service/<key>/metrics` -> `cache_reported=True` (the new
gate lets the fetch through on an open port), `POST .../stop` ->
`success: true`, zero `llama-server` processes and zero :8010 listeners
afterwards. That exercises the stop script, the process-pattern kill
arm, and the health/metrics probes on live ports in one pass.

Harness facts learned the hard way (also in the kvm-windows-vm skill):
`/api/services` is keyed by service key at the **top level** (not under a
`services` array), there is no `/api/service/<key>/status` route (poll
the payload), and `./winsh <path>` copies the script itself — passing it
a `C:/...` remote path makes scp parse `C` as a hostname.

## Pass 8 — 0.5.597+: OpenViking on Windows, install cancels, pairing E2E

**Install cancellation (kill_tree's whole point)** — the first jobs were too
fast or not jobs at all: the ComfyUI Windows installer correctly refuses
without git on PATH (honest failure, logged), llama.cpp installs in <40 s at
the VM's throughput, and `llamafile`/`koboldcpp` have installer kinds but no
routes (phantom POST -> 404/400, nothing to cancel). The honest target was
the GGUF model download job (`/api/installer/llamacpp-model`, kind
`llamacpp`): cancel mid-download returned success, the job entry showed
`cancel_requested: true, exit_code: 15`, the log ended
`=== cancelled by user ===`, and the partial model dir was cleaned. That is
the first real execution of `pc.kill_tree`'s Windows arm. A now test covers
both platforms for real: `tests/test_kill_tree.py` spawns a parent+child
(`powershell` + `ping.exe` grandchild on Windows, session leader on POSIX)
and asserts the tree dies and re-killing reports already-gone — the Windows
arm finally runs in CI.

**Pairing E2E over the LAN** — guest :3000 from a real browser: unpaired
dashboard shows the sign-in card (global-error -> token-catcher overlay),
submitting the network password probes `/api/system` with `X-Manager-Token`,
accepts it into localStorage, and every later `/api/` fetch carries it —
`/api/services` went 403 -> 200 and the dashboard rendered live (cards,
media, monitor) on the Windows box. `POST /api/phone-access/rotate` mints a
fresh one-time token; tokens are single-use-in-practice (a stale one lands
the sign-in card, not a login). Harness fact: pasting tokens into prose
invites typographic damage — a U+2026 once rode inside a `localStorage`
token and every header-stamped fetch then died on
"String contains non ISO-8859-1 code point"; pass tokens through files,
never prose.

**OpenViking on Windows** — route and job exist; the first job failed by
design: Windows cannot build the local embedder (llama-cpp-python ships no
win wheel without a C++ toolchain) and the script refuses to guess an
embedding endpoint (`throw` before writing anything). The job builder DOES
accept `embed_api_base`/`local_embed` params — the stale comment claiming
otherwise was corrected. Gap filed against the dashboard: the OV install
card never prompts for the embed endpoint, so the Windows install card
always fails loudly. End-to-end install in flight: host embed (bge-small
on :8091, localhost-only) bridged to the VM net via a temporary
`socat 10.66.0.1:8091 -> 127.0.0.1:8091` (kill when testing ends), install
POSTed with `embed_api_base=http://10.66.0.1:8091/v1`.

## Pass 9 — OpenViking end-to-end on the VM: BOM bug found, loop closed

The pass-8 install completed through venv, config, CLI config, and version
check, then the server died in storage init with a RuntimeError the
structured logger swallowed (`error_stack` only, message discarded). The
cause was three bytes: PowerShell 5.1's `Set-Content -Encoding UTF8` wrote
a UTF-8 BOM into ov.conf, and the RAGFS Rust binding's config parser
refuses a leading U+FEFF. Everything BEFORE storage (auth, Web Studio
mount, the pip version check) passes, so the failure looked like a server
bug — foreground runs of the server exe showed the same silent death.
Fix: `[IO.File]::WriteAllText` for both configs (no BOM), plus a re-run
self-heal that strips the mark from configs an older script wrote. The
re-heal was proven on the VM by re-adding the BOM and watching the job log
say `Stripping UTF-8 BOM from ov.conf / ovcli.conf`, after which the
server started healthy (`server: true`, `version 0.5.9`, :1934 healthy).

The full memory loop then closed: `ov add-resource` -> embedding through
the bridged bge-small (:8091) -> VLM summary -> vector records -> `ov find
"what coffee does the manager drink"` returned the note ranked at 0.875
with the generated overview, and `ov read` returned the exact stored text.
Two more Windows facts that cost time: the FIRST find silently returned
zero results because VLM point-fing at 127.0.0.1:8000 (nothing there) —
`retrieval ... 100.0% zero-result rate` in `ov status` is the tell, the
queue reports the summary as failed-but-nonfatal; and the `ov` CLI halts
on first run until `ov language en` sets a display language. Bridges for
the test were socat forwards bound to the libvirt bridge only
(10.66.0.1:8091 and :8080 -> host loopback), killed after testing.

Manager lifecycle facts from the same pass: the toggle-start request can
time out client-side while the start succeeds (the 30 s embed-health poll
inside `openviking_children_start` plus slow first boot) — verify by
health, never by re-POSTing; and repeated failed starts are supervised
retries, so one toggle can leave three child pids in the log.
`/api/installer/status`'s running job entries are keyed by `kind`+
`proc_pid` (no `job` id until finished) — a poller matching `$s.jobs.$jid`
silently watches nothing.

## Pass 10 — gateway live on the VM; OV key gap found and fixed

- LiteLLM gateway ran E2E on Windows for the first time: installer job ->
  venv + litellm[proxy] 1.114.2, card start wrote config.yaml from the RUNNING
  llama.cpp service (`svc-<key>` + slug in /v1/models), master key auth, and a
  chat.completions round-trip answered. Stop took the whole tree (3 pids),
  :4000 closed, zero procs left. One bug: the ps1 verify read
  `litellm.__version__`, which litellm's lazy module attrs make AttributeError
  (the install itself was healthy); fixed to importlib.metadata, hygiene test
  added.
- OV uninstall -> reinstall round-trip: uninstall stopped the running tree by
  OvHome command-line scope (not by image name), unwired Hermes as printed
  commands on a hermes-less box (divergence by design), removed the venv, kept
  ov.conf/ovcli.conf/workspace; server port closed.
- Silent-dead-memory gap found while reinstalling: BOTH installers wrote
  `api_key='***'` for VLM/embed with no way to pass a real key, and a keyed
  endpoint then degrades to exactly the trap we already document — server up,
  queue errors zero, every find empty. `vlm_api_key`/`embed_api_key` are now job
  params on both platforms (Windows flags, POSIX $4), and both installers
  PROBE the endpoints after writing ov.conf: 401/403 fails the job loudly,
  endpoint merely down warns. Keys go through request headers, never argv
  (argv is world-readable to process queries — this harness proves it daily).
  Card UI fields for the keys remain pending.

## Pass 11 — Hermes on Windows: real install reshapes the OV card (GREEN)

Installed Hermes v1.0.7 (official install.ps1) on the guest. Three durable facts,
each silently breaking the OV card before the fix:

1. hermes.exe, not .cmd — but published at %LOCALAPPDATA%\hermes\bin (fixed by
   the lookup list).
2. HERMES HOME on Windows is %LOCALAPPDATA%\hermes (config.yaml directly in it).
   ~/.hermes does not exist. Both OV ps1 scripts hardcoded $HOME\.hermes, so a
   real Windows Hermes was invisible to them; now resolve
   HERMES_HOME > %LOCALAPPDATA%\hermes > $HOME\.hermes. Pinned by tests.
3. Hermes bundles its own Node toolchain (%LOCALAPPDATA%\hermes\tools\node-*);
   system Node also lands at C:\Program Files\nodejs. Job PATH prepend added
   anyway (harmless, helps third-party CLIs).

E2E: OV install job green end-to-end via the Manager card API (server started,
supervised child visible, plugin installed+enabled in %LOCALAPPDATA%\hermes\plugins,
memory.provider=openviking, built-in memory off, OPENVIKING_* in .env, embed
endpoint verified). Semantic recall on the guest: `ov find` scores 0.765-0.846
(bridge embed + rerank through llama-server). Queue 0 pending/0 errors.

Known both-platform gaps (NOT Windows-specific): the plugin's Node bridge / MCP
tool wiring (`hermes memory setup` wizard is interactive; card path sets config
non-interactively, same as Linux) and the "Skipped Node deps ... rerun install"
loop (hermes skips deps on first install regardless of Node visibility; force
reinstall installs files but node deps stay deferred — same on Linux plugin
versions; capture/recall works without the bridge).

Also fixed this pass: litellm verify `litellm.__version__` lazy-attr crash
(litellm>=1.94 moved the attr behind _lazy_imports; verify now imports
litellm.proxy instead).

Left: card UI fields for API keys (currently .env-file-only), LiteLLM master key +
gateway live boot on boot. ~~Full VM reboot persistence~~ — PASS, witnessed:
remote reboot sent 13:57, guest back ~90 s; boot 13:57:47, both scheduled tasks
fired 13:57:54 (7 s); Manager :9000 answers 0.5.597; OV :1934 LISTEN, parent
chain backend -> openviking-server.exe (backend spawned it itself, no manual
start); cold `ov find` scored 0.846 through the host bridges. Hermes needs no
autostart (user-launched).

## Pass 12 — Update All on Windows

POST /api/installer/update-all on the guest: llama.cpp, LiteLLM, KoboldAI all
`done` in ~40 s total; Hermes honestly `skipped` (its job drives
install_hermes.sh — a Windows update via `hermes update` is a separate wiring
item). OpenViking initially VANISHED from the sweep: the Python detection side
still hardcoded ~/.hermes (same bug class as the ps1 scripts, ~20 sites).
Fixed with one installer.hermes_root() seam: HERMES_HOME env ->
%LOCALAPPDATA%\hermes (when it has config.yaml) -> ~/.hermes; hermes_bin now
finds %LOCALAPPDATA%\hermes\bin\hermes.exe too. Linux behavior unchanged;
HERMES_HOME pins now actually respected on both. Then the OV update job
reached its target and failed 'no embedding endpoint' — the param-free Update
re-run demanded a stated embedder while the kept ov.conf sat right there;
param-free runs now inherit embedding+VLM endpoints/model/keys from the conf
(explicit args win). Witnessed green: 'embedding: reusing ... (update run)'
x2, plugin 'already up to date', card installed+running after. Known noise:
hermes plugins refresh prints 'Skipped Node deps' warning — Hermes CLI's own
line, plugin works.

## Pass 12b — Stack backup/restore E2E on the VM: tars speak '/', and -Wait lies

*(Renumbered from a second "Pass 10" on 2026-12-20: this pass ran after Pass 12
(Update All) and before Pass 13 (self-update on the installed tree), and the
document had two sections with the same number — one of them at heading level
`#`. Nothing else in the file cross-references this number.)*

Backup ran green on the guest; restore rejected its OWN snapshot:
`Archive contains unexpected path: config\bench_reference.json`.
`_backup_arc` built member names with `str(p.relative_to(root))` — on Windows
that is backslashes, and the restore allowlist matches `config/...`, so every
Windows-made archive failed its own guard. Backups that cannot restore are
the worst kind of theatre: the UI said "snapshot saved" for weeks.
Fix: `as_posix()` in the writer; the reader normalizes `\` to `/` for the
allowlist and rewrites member names before `extractall`, so archives written
by the old code still restore on either OS and `..` traversal is rejected
through either separator (`tests/test_stack_backup_posix.py`).

Then the restart arm proved the hard way. The first restore attempts returned
"NO NEW PID" repeatedly — but the real story was two harness lies plus one
product bug: (1) PowerShell 5.1 mangles embedded double quotes when passing
JSON to curl.exe, so the server received an unparseable body and `name` came
back empty — POST JSON bodies must go through `--data-binary @file`; (2)
`schtasks /End` does not reliably kill the launcher powershell tree, and the
task's instance policy then ignores the follow-up `/Run`, so an End+Run
"restart" can silently no-op; (3) with a healthy backend and a real snapshot,
restore went 200, wrote `stack-...-pre-restore.tar.gz`, and
`restart_manager_windows` brought the backend back with a new pid in ~8 s —
the app-side arm was fine all along.

One real supervisor bug surfaced on the way: after an external kill of the
backend python, the launcher loop stayed alive with NO children and never
respawned the service for ~25 minutes — PS 5.1's `Start-Process -Wait` waits
on the whole tree and had hung on the dead cmd. The loop now uses
`-PassThru` + a `HasExited` poll (`windows/launcher.ps1`, pinned static by
`test_windows_launcher_supervisor_does_not_tree_wait`). Reproduced once,
could not re-trigger at will — a race, which is exactly why the loop must
not depend on it.

**Owed item (3) is closed, and it caught a second bug on the way.** The rollback
probe ran against a real git checkout on the guest (`git init` + fetch +
`reset --hard` over the install tree): `POST /api/updater/rollback` moved HEAD
9cccc4c -> ed651e6, and `git status` afterwards still showed ` M
config/platform.json` — the stack snapshot had restored the settings edit across a
`reset --hard` that would otherwise have thrown it away. The first answer to "did the
running process follow?" was wrong to even ask the way it asked: the checkout's
`VERSION` read 0.5.603 while `/api/manager/version` still reported
`build 9cccc4c-202612200421`, and that comparison proves nothing. `_manager_build()`
(app.py:9667) reads a **`BUILD_STAMP` file written at package time** and answers `''`
in a source checkout, so `build`/`version` always describe the installed tree
(`%LOCALAPPDATA%\Programs\llm-manager`, stamp `9cccc4c-202612200421`) — never the
`~/LLM-Manager-git` checkout the probe was driving, which the service does not run
from at all. The observable that matters is the process, so that is what got measured.

Then the same probe's `Apply now` did the forward half and exposed the rest of that
Section 8 row: the checkout had no `frontend\node_modules`, `npx next build` answered
"Could not find the Next.js package" (`next build failed (exit 1)`), and the route
still said **"Update applied — the UI is reloading."** Both routes ran the build in
an `except` that only caught exceptions, so a non-zero exit was read by nobody — the
code moved, the dashboard did not, and the answer was a success toast. Two changes,
both under test (`tests/test_updater_build_honesty.py`, which drives each route with
a stubbed build at exit 0 and exit 1): `_rebuild_frontend()` returns `(ok, output)`,
the routes carry `build_failed` and say which half landed, and the button warns
instead of celebrating; and `build.sh`/`build.ps1` now install from
`package-lock.json` when `node_modules` is missing, so an update on a git checkout
can rebuild the UI instead of only reporting that it couldn't.

**Measuring the process instead of the stamp found a hole of the same kind.** Re-running
the rollback with `harness_rb_only.py` (rolls back and stops, so a poll is not fighting a
forward move) moved HEAD `9cccc4c -> ed651e6`, kept the `config/platform.json` marker, and
answered **"Rolled back — the UI is reloading."** The process listening on `:9000` stayed
`pid 6536`, started 01:10:19, for the entire 60-second poll: nothing restarted. The arm was
`pc.restart_manager_windows()` (platform_compat.py:314) — `Popen(..., stdout=DEVNULL,
stderr=DEVNULL)` — inside `try/except Exception: pass`, i.e. fire-and-forget with the
evidence discarded, so a restart command that dies immediately is indistinguishable from
one that worked. On this guest dying immediately is the expected outcome (`manager.ps1`
belongs to the installed tree; the checkout has no `.venv` beside it), which is exactly why
the silent version was worth fixing rather than explaining away. The fix cannot be "wait
for the restart to finish" — the restart kills the caller. What is catchable is a restart
that fails *fast*: `restart_manager_windows` now returns the `Popen` and takes `log_file`,
and `_request_backend_restart()` writes `config/last_restart.log`, waits up to
`RESTART_CONFIRM_SECS` (3 s) and returns `{requested, failed, command, detail}` — exit 0 is
*confirmed*, non-zero comes back as e.g. `exit 4 no .venv next to this checkout` (or
`exit 7 (no output captured)` when the child said nothing), and a command still alive at the
deadline is reported as *"still running after 3s: the restart was issued, not confirmed"*.
Both updater routes carry `restart` in the payload and swap the promise for
*"The BACKEND RESTART FAILED: … the dashboard will keep showing the old build until it is
restarted by hand (windows\manager.ps1 restart -Component backend)"*.
`tests/test_updater_restart_honesty.py` pins those arms and the route: it asserts HEAD
really moved **and** that the message admits the service did not follow — the two facts the
old payload blurred into one green sentence. The dashboard had the same gap in miniature:
the rollback handler looked at `build_failed`, the **apply handler looked at nothing at
all** and always toasted success (`frontend/components/dashboard/updater-button.tsx`); both
now warn on `build_failed || restart.failed`, and `tsc --noEmit` is clean. The other half
of that row — a *running* backend actually picking up new code — was still unproven here,
because the probe drove a separate checkout while the service ran from the installed tree.
Pass 13 closes it on the installed tree itself.

---

## Pass 13 — a zip install updates itself, and the running backend follows (0.5.603)

The Windows install has no `.git`, so the updater's in-app button is correctly absent:
`/api/updater/mode` answers `{appimage: false, git_checkout: false, self_update: false}`
and the routes point at `install-manager.ps1`. What had never been shown is what that
does to a **live** service. Ran the documented path on the guest
(`install-manager.ps1 -Tag v0.5.603`, bootstrap fetched from the release) with
fingerprints on both sides:

| | before | after |
|---|---|---|
| `BUILD_STAMP` on disk | `9cccc4c-202612200421` | `ae1101c-202612201205` |
| `/api/manager/version` (the running process) | `0.5.602`, build `9cccc4c…` | `0.5.603`, build `ae1101c…` |
| listener on `:9000` | pid 6536, started 01:10:19 | pid 4508, started 05:08:31 |
| `security.env` / `services.json` / `platform.json` (sha256, first 16) | `7CC5…` / `C86A…` / `1BC6…` | unchanged |
| marker file written into `config/` by the probe | present | present |
| scheduled tasks matching `llm` | 5 | 5 |

An overwrite install on Windows therefore keeps config, `.venv` and autostart, and the
backend process really is replaced: the running service reports the released build. The
release asset was checked before spending a multi-minute update on the guest —
`unzip -p LLM-Manager-windows.zip BUILD_STAMP` → `ae1101c-202612201205` — because a tag
can point at an older commit than the CI build that carries it, and a green "Latest"
badge proves nothing about contents.

One log line worth not misreading: under PowerShell 5.1, `2>&1` converts any stderr from
the installer child into a `NativeCommandError` / `RemoteException` record (pip's
"[notice] To update, run:" was enough). That is not an installer failure; the child exited
0 and the after-state above is the evidence.

## Pass 14 — npm CLIs resolve on Windows (0.5.604)

Detection of `codex`, `qwen-code` and the npm chat harnesses asked PATH and then fell back
to `~/.npm-global/bin/<name>` — a path that only exists on POSIX. On Windows a CLI the
manager installed itself (`installer.npm_install` sets a user-local prefix) could read as
not installed, and `_npm_global_version` never looked at the Windows package root.

Probed on the guest rather than guessed (npm 11.21.3, node v26.15.1, run from the
manager's own venv against an npm-shaped shim at `%APPDATA%\npm\probe-cli.cmd`):
`npm prefix -g` is `%APPDATA%\npm`; that directory is on PATH **before** npm creates it;
`os.access(shim, os.X_OK)` is **True**, so the `X_OK` gate in `_harness_bin` was never the
Windows break the draft assumed; `Popen([full path to the .cmd])` returns 0 with **no
`cmd /c` wrapper**; `Popen(['probe-cli'])` — the bare name — raises `FileNotFoundError`
(WinError 2). That last one is the real trap: `shutil.which('probe-cli')` answers
`…\probe-cli.CMD`, and that same string used as a *name* cannot be executed, because
CreateProcess applies neither PATH nor PATHEXT to a name without a suffix.

`platform_compat` gained `npm_bin_dirs()`, `npm_global_modules_dirs()` and
`npm_cli_path(name)` — each docstring carrying the measured expectation — and the five
call sites (`installer.detect_qwen`, `detect_codex`, `_detect_npm_harness`,
`_npm_global_version`, `app._harness_bin`) use it instead of hand-built POSIX paths;
`_npm_user_bin` is gone, and the "not on PATH" detail now names the directories it
actually searched. `tests/test_npm_cli_resolution.py` pins both shapes: the POSIX fallback
still requires the exec bit, the Windows shape resolves an off-PATH `.cmd` to an absolute
path, and a package found only under the global root reports that detail. Re-proved on
real Windows with the shipped module copied to the guest: with `%APPDATA%\npm` **removed
from PATH**, `npm_cli_path('probe-cli')` still returns the `.cmd` and the resolved path
launches (rc 0) at the point where `shutil.which` alone returns `None`.

`aider` (`~/.local/bin`) and `lms` (`~/.lmstudio/bin`) were left as they were: neither has
a Windows installer in the manager, and their Windows layout is unverified rather than
imagined.

---

## Pass 14b — backfill: what 0.5.606 → 0.5.617 changed on Windows

This section was written on 2026-12-20. Thirteen releases landed after Pass 14 and the
plan never mentioned them: their whole record was commit messages, which is the wrong
place for a gate document. Each row below is the commit's own claim plus where it was
witnessed. Nothing here re-verifies them — Pass 15 re-entered the guest at the end of the
run and found what the sweep could still see.

**Liveness said "alive" about a corpse (`054f279`, 0.5.606).** Jobs start with `Popen` and
are never waited on, so on POSIX the killed leader stays in the pid table as a zombie:
`psutil.pid_exists` answers True and `os.getpgid` still resolves it, so `pc.pid_alive` and
`pc.group_alive` — the answer the Training Center card and bench status both read — called a
stopped engine running. Measured after `kill_group`: leader zombie, both probes True. Both
now discount zombies, and `group_alive` falls back to "does any member of the group live?"
so a launcher that died while its children keep working still counts as running.

**A second install used to steal the first one's autostart (`c806c38`, 0.5.607).**
`setup.ps1` registered `LLM-Manager Backend` / `LLM-Manager Frontend` with `-Force` in
whichever directory it was installing into, so a `-To <other dir>` run rewrote the tasks to
the new copy's launcher — and `-NoAutostart` then disabled them. Witnessed on the guest:
both tasks pointed at `C:\Manager-preq\windows\launcher.ps1`, state Disabled, while the
primary kept answering on 9000 only because it was already in memory. The next boot would
have started nothing, and no read of the running install reveals it.
`manager.ps1` got the matching half (`bd23f60`): it had resolved those tasks **by name**, so
from a second install `status` printed the first install's task as `task: Ready`, `start`
started the other install, and `stop` stopped it. A task is now identified by the launcher
path inside its action — `Get-OwnTask` returns only a task that runs this install's
launcher, `Get-TaskOwner` names whoever does hold the name, and `status` prints
`not ours: runs <dir>`.

**Docker stopped being a prerequisite the Manager could only name.** It was demanded in
~40 call sites with one sentence covering four different failures (nothing installed / no
daemon answering / socket not writable / client the probe cannot find), and the fourth was
the common Windows one: Docker Desktop keeps `docker.exe` in its own folder and only puts it
on PATH once the desktop app has run, so a Manager service that started earlier saw a
working install as `docker not found`. `platform_compat.ensure_docker_on_path` fixes the
process PATH once at import — including for spawned jobs — instead of a resolver per call
site (`4abce12`). Detection then split into the states it can actually distinguish, and the
Docker card became its own surface saying which state it found (336adef, 829df0e). Two
Windows-only probe bugs came out of the same guest runs: `wsl.exe` writes UTF-16LE that
PowerShell 5.1 decodes into a string with a NUL between every character, so a `-text` match
on "not installed" could never fire and control characters went into the job log the card
renders (`667c5bf` — strip NULs in `Invoke-NativeProbe`, take WSL2 presence from
`wsl --status`'s exit code); and that same check wrapped its one useful line in
`+ CategoryInfo : NotSpecified … NativeCommandError` because PS 5.1 merges native stderr
into ErrorRecord objects (`8f30b35` — unwrap to the message).

**CI was saying the truth about the tests (`e136c1d`, 0.5.613).** Five failures on
`windows-latest`, every Linux run green: three asserted a box with no Docker (GitHub's
Windows runners ship Docker Desktop with an answering engine), one raised its fake CLI as a
POSIX script Windows cannot launch, one ran the Linux install script under Git Bash. Each
now names its shard. The byte check behind it caught a real one: Windows checkouts were
rewriting `scripts/*.sh` to CRLF, so `.gitattributes` pins shell scripts to LF (60ff432).

**The profile-name seam got closed once (93bf262, b19ed80, 20ebfd6, 5e6e5fd).** A profile id
off a route body went into `<hermes home>/profiles/<name>` and the allow-list already there
let a bare `..` through; twenty-seven of sixty-six CodeQL alerts sat on that one seam. Both
the name and the resolved directory are checked now, job kinds (which build a shell-script
name) get the same guard, and the OpenViking wiring creates the profile `.env` at `0600`
instead of the umask default. `install-manager.ps1` also says *right-click → Run with
PowerShell*, because double-clicking a `.ps1` opens an editor and the install never begins.

**0.5.616–0.5.617 are Linux-shaped and stay out of the Windows column.** The Chat-launch fix
was a systemd/Plasma environment race for a spawned Electron desktop; Windows does not have
that failure mode, and nothing in it was re-proved there. 0.5.617 corrected the README
where it still called OpenViking unported. The Windows-only consequence worth carrying:
`hermes update` is still skipped on Windows (Pass 12), and Pass 15 below is what the guest
found the first time the whole route surface was swept after these thirteen releases.

---

## Pass 15 — 0.5.618: the guest comes back up to date, 80 routes swept, and the Chat button's last 500

The VM had not been opened since Pass 13 (0.5.603, `ae1101c-202612201205`) while thirteen
releases went past it. Booting it and updating it is the only gate item on the list that
needs neither a GPU nor a Store account, so it ran first.

**Upgrade path re-proved across thirteen releases.** `install-manager.ps1 -Tag v0.5.617`
into the existing tree: rc 0, backend and frontend tasks `Running`, ports 9000/3000
listening, "LLM Manager 0.5.617 installed at
`C:\Users\mgrtest\AppData\Local\Programs\llm-manager`". Config, `.venv` and OpenViking state
survived, as Pass 13 established; nothing new broke across the Docker card, the autostart
guard, the liveness fix or the profile-seam work.

**Route sweep, not spot checks.** The GET surface was harvested from `app.py`'s decorators
(80 paths) and called against the installed backend over loopback. 79 answered something,
11 with a non-200: `400 /api/basalt/options`, `400 /api/benchmarks/results`,
`500 /api/hermes/webapp-link`, `404 /api/installer/logs`,
`400 /api/installer/media/models`, `400 /api/installer/searxng/engines`,
`400 /api/media/backend/logs`, `404 /api/media/gallery/file`,
`404 /api/media/gallery/thumb`, `400 /api/media/logs`,
`404 /api/model-access/friend/script`. Every one of those but one is a route that wants
parameters the sweep does not send (a 400 for a missing body) or a sub-path with nothing
behind it (a 404 for a file id). Diffed against the 0.5.597 sweep, exactly one had
**drifted**: `/api/hermes/webapp-link` went 400 → 500 — 400 when Hermes was not installed,
500 now that it is.

**Root cause: the CLI's refusal became the route's crash.** The Chat button mints a one-use
link with `hermes webapp --no-open --skip-build`. `--skip-build` refuses outright when the
Webapp renderer (`<hermes home>/hermes-agent/apps/desktop/dist-webapp`) does not exist, and
on Windows it never does: `scripts/install_hermes.sh` runs `hermes webapp --build-only`
during a Linux install, while the Windows box got Hermes from `install.ps1`, which does not
build it. The route pasted that refusal into a 500 body. `installer.hermes_webapp_renderer()`
now answers the state (absent, or present-but-empty, resolved through `hermes_root()` via
the new `hermes_install_tree()`), and the route answers **503 + `needs_build: true`** naming
`hermes webapp --build-only` instead of spawning a CLI that is certain to refuse. The probe
beside it was lying in the same direction: `_hermes_win_built()` globbed
`Path.home()/.hermes/...`, and a real Windows home is `%LOCALAPPDATA%\hermes` — so a Desktop
build that exists there is invisible. Same class as the 0.5.614/0.5.615 profile-home seam:
code that assumes the POSIX home layout on a box that does not have it.

**Proved by overlay, before releasing.** `app.py` and `installer.py` were copied into the
installed 0.5.617 tree (the pre-overlay files saved to `out617\*.bak617`), `py_compile`
clean, backend restarted with `windows\manager.ps1 restart -Component backend`. The same
request that had returned 500 returned **503** with
`{"needs_build": true, "message": "… hermes webapp --build-only …"}`.

**And then the next wall, measured rather than assumed.** Running the fix's own advice on
the guest worked: `hermes webapp --build-only` returned 0 in **193 s** and produced a
15-file renderer. With that in place the pre-flight stops firing (correctly) and the route
went back to a 500 — now `{"message": "Timed out minting the webapp link"}`, i.e. the CLI
call itself outlives `_HERMES_CLI_T` (60 s). So on Windows the Chat button is *honest* and
still not *working*: the mint call needs either a longer ceiling or the same cold-start
treatment 0.5.616 gave Linux (`cli_cold`, background repair at backend start). Direct CLI
timings — first call after the build vs a warm second call — are what decide which, and that
probe is the first thing to run in Pass 16.

---

## Pass 16 — the timings Pass 15 asked for, and a renderer count to correct

Run on the guest (`10.66.0.45`, `mgrtest`) with the Manager at **0.5.617 plus the 0.5.618
overlay Pass 15 left in place**, and **Hermes v1.0.7** at `%LOCALAPPDATA%\hermes`.
Read the numbers below as describing that mix, not a clean 0.5.620 tree; taking the guest back
to the tag is the first item for the next pass. The overlay is worth spelling out, because the
"rollback copy" Pass 15 wrote down does not roll anything back: the installed
`Programs\llm-manager` reports `VERSION` 0.5.617, but its `app.py` and `installer.py` hash
identical to **v0.5.618's** blobs (`bc101a5f…`, `aa0e7070…`), and the file Pass 15 called
`out617\installer.py.bak617` is byte-identical to the installed one — the *new* content, not
the old. There was never an `app.py` backup at all. A Windows install has no second copy of
those files to fall back to, so undoing an overlay means reinstalling the tag
(`windows\install-manager.ps1 -Tag v0.5.617`), not restoring a `.bak`. (Harness note: the
guest's SSH key trust had rotted since Pass 15 — `Permission denied (publickey)`.
`pwrunc.sh` + `srv/keys3.ps1` re-armed it over the winrm-era bootstrap in ~90 s; key auth is
back and `winsh` needs no password again.)

**The mint call is not slow.** `hermes webapp --no-open --skip-build`, with the `:9120`
listener killed first so the first call paid for a fresh webapp server:

| call | result |
| --- | --- |
| cold, no listener | rc 0, **16.7 s**, `http://127.0.0.1:9120/webapp/launch#ticket=…` |
| warm, same session | rc 0, **2.6 s** |
| the Manager's own `GET /api/hermes/webapp-link` | **200 in 2.5 s**, `{"success":true,"url":…}` |
| `GET http://127.0.0.1:9120/webapp/` | 200, 4596 bytes of shell |

`_HERMES_CLI_T` is 60 s. Neither the cold nor the warm mint comes near it, and the route that
500ed in Pass 15 now returns a working link. So the choice Pass 15 set up — longer ceiling or
the 0.5.616 cold-start treatment — **has nothing to choose between**: the slowness is gone,
and I could not bring it back. What Pass 15 measured once (a mint past 60 s, immediately after
the build) stays unexplained. The plausible difference is a renderer that had just been written
and was still stale against the installed tip, since the CLI re-enters the build path for a
renderer it does not trust; the tree now holds a renderer whose `hermes-build.json` reports
`platform: win32`, `arch: x64`, `node: 26.15.1` with a `sourceHash`/`outputHash` pair. That is
a hypothesis about one sample, not a result, and it is the thing to re-test on a clean tree.

**"15-file renderer" was a counting error.** `apps/desktop/dist-webapp` has 15 *top-level
entries*; the renderer is **619 files / 33,536,898 bytes**, and it was built **on the guest**:
`hermes-build.json` names node 26.15.1, which is that box's node, and a successful CLI build
cleans up after itself — no `node_modules`, no `.next` — so their absence means "already
finished", not "never happened". 0.5.618's 503 body points at a command that genuinely works
there (193 s).

**What is left for Chat on Windows, narrowed.** The route is correct in all three states now:
200 with a link, 503 + `needs_build` naming `hermes webapp --build-only`, 400 for an unusable
profile. The only real gap is the **first** build: `install.ps1` hands over a Hermes with no
renderer, and nothing in the Manager runs that 193-second build for the user — the card tells
them to run a command. Whether to (a) have the card start the build itself with progress,
(b) build during `install_hermes.ps1`, or (c) leave the instruction is a product decision, and
the measurement meant to decide it says the timeout ceiling is not the constraint.

**Owed after Pass 16.** Take the guest to `v0.5.620` (`install-manager.ps1 -Tag`) and re-run
both the 80-route sweep and these timings on a clean tree. The gate's third item — a human at
a real desktop — still stands for everything hardware-shaped: KoboldCpp and llama.cpp against
a real GPU, a Store/Microsoft-account check, Tailscale on a box that can join the tailnet, the
Bench center running a committed suite (Sections 2, 5, 7). And Section 8's assumptions are
unchanged because they need backends the VM does not have: LocalAI's
`%LOCALAPPDATA%\local-ai\models` gallery path, Basalt's `bin\basalt.exe` layout, the unread
`.minisig`, and `LongPathsEnabled` surviving a `Copy-Item` over `frontend\node_modules`.

## Pass 17 — 0.5.626/0.5.628: the password wall holds, and the diagnostics bundle reports nothing

Guest (`10.66.0.45`, `mgrtest`), taken **0.5.617 → 0.5.626** by the published one-liner
(`windows\install-manager.ps1`, in place, ~2 min; re-confirmed this pass: `VERSION` on disk reads
`0.5.626`). Everything the upgrade was supposed to keep did: `config/`, `.venv`, `node_modules`,
both scheduled tasks, the network token, the Hermes install, and the OpenViking install +
`ov.conf`; the backend came back on `:9000` with a new PID and `GET /api/manager/version`
agreeing with the `VERSION` file.

**The 0.5.626 locality wall, re-proved on real Windows rather than in tests**
(`srv/wall626_host.sh`, run from the Linux host against the guest's NAT address, plus
`srv/wall626_guest.ps1` / `srv/walllocal626.ps1` run on the box itself). Every caller-written
locality shape 403'd with the pairing page — bare, `X-Forwarded-For: 127.0.0.1`, XFF plus a
forged `X-Manager-Remote`/`X-Manager-Proxy: 1`, the chain `127.0.0.1, 192.168.1.9`, and
`X-Forwarded-Host: 127.0.0.1:9000`, at both `:3000` and `:9000` (8 probes); `:3100`, the
AppImage-only frontend port, answered nothing at all, which is correct on a Windows install.
Every authorized path stayed 200 — token in the header at both ports, token in the query string,
tokened page navigation, and the gate-exempt `/api/auth/status` at both ports (6 probes). On the
box, genuine loopback stayed exempt and the 0.5.602 **local-browser switch** flipped correctly
both ways (`wall-local` on → `:3000` api unpaired still 403 while `:9000` and page nav answer
200; off → `:3000` unpaired 200). So the header-walk fixed in 0.5.626 is closed on the platform
it was reported from.

**Then the diagnostics bundle was opened instead of just downloaded, and it was hollow.**
`GET /api/diagnostics/bundle` on Windows answers a redacted 2.4 KB zip whose member list looks
right; its contents do not:

| member | on the guest | why |
| --- | --- | --- |
| `config/generated-scripts.txt` | `(none)` | the glob was `*.sh`; the card's generated scripts are `mgr_..._start.ps1` / `_stop.ps1` (`loaders/base.py`: `ext = '.ps1' if IS_WINDOWS else '.sh'`) |
| `system/meminfo.txt` | **member absent** | read from `/proc/meminfo` inside `except Exception: pass` — no such file on Windows, no error surfaces |
| `meta.json` → `services[]` | every card `{"kind": null, "state": null, "port": null}` | those keys do not exist on a generated row, which carries `loader`, `default_params.port`, `model` and keeps state in runtime |

That is the third time this pattern bit: a route that is **green by status code** and empty by
content, invisible from Linux. Fixed in **0.5.628** — glob takes `.sh` and `.ps1` (generated
`.key`/`.pid` still excluded), `_diag_memory_text()` prefers `/proc/meminfo` and falls back to
psutil so exactly one member is written, and the summary reports `loader`/`port`/`model` plus
`status`/`pid` from `check_service_status()`. `meta.json` now also carries `executable` and
`prefix`, which is how the report distinguishes the uv venv trampoline the scheduled task
launches from the base-Python child that actually owns `:9000` — a fact that made this session's
own `Get-NetTCPConnection` readings confusing until it was written down.
5 tests in `tests/test_diagnostics_bundle_windows.py`; 813 pass locally, 108 skipped.

**Done inside this same pass — the bundle re-fetched on 0.5.628, and the contents hold.**
The guest was taken **0.5.626 → 0.5.628** in place with the tagged one-liner
(`releases/download/v0.5.628/install-manager.ps1`, spawned through the detached runner pair,
`ReturnValue=0`), then `GET /api/diagnostics/bundle` was fetched and **opened**, not just
downloaded: 3,367 bytes, 8 members, and every claim from the fix is true on Windows now —

- `config/generated-scripts.txt` is 1,635 chars naming `..._start.ps1` and `..._stop.ps1`
  (was `(none)`), and the member list contains **no `.key` and no `.pid`** entries;
- `system/meminfo.txt` exists with real numbers: `total=7.9 GiB`, `available=5.2 GiB`,
  `used_percent=34.7`, `swap_total=1.9 GiB` — the psutil fallback replacing `/proc/meminfo`;
- `meta.json` reports `"version": "0.5.628"`, `"build": "7494858-202612232036"` (the tag commit),
  `"executable": "...\\.venv\\Scripts\\python.exe"`, `"prefix": "...\\.venv"`, and its service
  entry carries `loader`/`port`/`model`/`status` — `llama_cpp`, `8010`,
  `Ivonnet-0.8B-Q4_K_M.gguf`, `stopped` — with no `kind`/`state` nulls left.

Post-upgrade readback: `Get-NetTCPConnection` shows `python` on `0.0.0.0:9000` and `node` on
`0.0.0.0:3000`, the dashboard answers 200 from the host, and an unpaired remote call to
`:9000/api/manager/version` answers **403** — the password wall surviving an upgrade.

**Task names are not what the probe scripts assumed.** `Get-ScheduledTask -TaskName
ManagerStartup` / `ManagerWatchdog` returns **MISSING** on this guest: what the installer
registers is **`LLM-Manager Backend`** and **`LLM-Manager Frontend`** (both `Running`, next run
`N/A` while running). Re-check with `schtasks /Query /FO CSV` piped through a name filter rather
than trusting one guessed `-TaskName`.

**Owed after Pass 17.**
- Boot persistence of **0.5.628** specifically: the guest booted at 13:00, the upgrade landed at
  13:41, so the tasks proving `Running` afterwards says nothing about a cold boot on this build.
  Reboot and re-check before Pass 18.
- The Pass 16 sweep numbers were taken on an overlaid tree. 0.5.628 is installed in place now, so
  the 80-route sweep and the Chat timings are re-runnable on a clean tree.
- Still hardware-gated, unchanged: real-GPU KoboldCpp/llama.cpp, a Store/Microsoft-account box,
  Tailscale on a joinable tailnet, Bench center with a committed suite, and Section 8's
  backend-specific paths.

