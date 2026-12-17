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

## Section 1 — LiteLLM gateway (Model access, LAN/remote chat) — DONE pending CI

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
- The friend-access download (`_friend_script_text`) is bash; a Windows friend
  gets a script that cannot run. Belongs with Section 3.

## Section 2 — Tailscale rail (remote access) — DONE pending CI + hardware check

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

## Section 3 — Manager-to-Manager peers + LAN access — NOT STARTED

`peers.py` has no platform branch (zeroconf is pure Python), so announce/browse
probably work; nothing proves it. Needs: a Windows test that announces and
discovers, and the Windows firewall rules for 3000/9000 in the LAN-access
section (today the copy-paste commands are ufw-only). The network password gate
already restarts the Manager through `pc.restart_manager_windows`.

## Section 4 — Honest cards on Windows — PARTLY ALREADY DONE (claim corrected)

Correction to the first draft of this plan: it claimed `windows_kinds` was sent
but unused. It is used. `app.py` adds `windows_kinds` (=`WIN_INSTALLER_KINDS`) to
`/api/installer/status` when `IS_WINDOWS`, and `installer-section.tsx` prunes to
it: `allowedKey()` hides the Linux-only installer cards, the list is cached in
`dashboard.windowsKinds` so they do not flash up before the first status lands,
the llama.cpp card swaps to `inst.llamacppDescWin`, and the `frontend` build card
is dropped from the card order. That part is fine.

The real remaining gap is the **media backends**: `media_backends_status()` has
no platform flag, so on Windows the Media Generation picker lists every slug
(invokeai, koboldcpp, llamafile, localai, sglang, tensorrt, musicgpt, acestep,
wangp, diffrhythm, fugue) and picking one opens a card whose Install job answers
`_windows_unsupported()` with a 400. Fix in one place — put an `installable`
boolean on each media row server-side (derived from `_windows_job_cmd`/
`WIN_INSTALLER_KINDS`, not a second hand-maintained list) and let the picker
filter or badge it; the card should stay visible when the backend IS installed
(update/uninstall still make sense).

While doing that, audit the detection tells: `installer.detect_media_backend`'s
tell dict is POSIX-layout (`.venv/bin/<cli>`, `d/local-ai`). Only litellm
(`litellm_binary`) and basalt (`basalt.exe`) branch today, which is correct *as
long as* no other media backend is installable on Windows — Section 5 changes
that per backend, and each one needs its tell branched in the same breath as its
`.ps1`.

## Section 5 — Hermes / OpenViking / Training Center — DECISION PENDING

`launch_hermes_desktop` refuses outright ("POSIX-only — use the Start menu
entry"), `install_openviking.sh` and the Training Center (Unsloth,
LLaMA-Factory) assume POSIX + CUDA-only wheels. Decide per item: port, or hide
the card with a one-line reason (Section 4 makes hiding cheap).

## Section 6 — Packaging ("the AppImage for Windows") — LAST

AppImage has no Windows counterpart, so this is its own design step, not a
port. Options to weigh when we get here:
- zip of repo + built frontend + `windows\setup.ps1` (what exists now) — zero
  new tooling, but "install" is a terminal command;
- Inno Setup (or MSIX) wrapping the same layout + Scheduled Tasks + a Start Menu
  shortcut — closest to a real installer, needs a build job on
  `windows-latest` in `appimage.yml`'s sibling workflow;
- PyInstaller/embedded venv — biggest lift, buys a single-file `.exe`.
Also needed either way: a Windows release asset the in-app self-update can
point at (today `appimage.yml` publishes only the AppImage), and code signing
(or accept SmartScreen).

## Section 7 — Benchmarks + GPU probes — VERIFY ONLY

`windows_disks`, cpu/RAM probes and the `nvidia-smi` field fallbacks
(`clocks.gr`, no `power.limit`) are already in `platform_compat.py`; the Dec 7
finding that `/api/gpu` came back empty on Windows was that field list. Confirm
the Bench center runs a committed suite there before calling this closed.
