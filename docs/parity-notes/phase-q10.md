# Phase Q.10 — the Hermes Desktop Launch button (2027-01-02)

One ledger row flipped: **138 routes · 117 SHELL / 21 RELAY** (19 real left, 2
by-design loopback callbacks).

| route | python | shell handler |
|---|---|---|
| `POST /api/hermes/desktop/launch` | app.py 18021 → `installer.launch_hermes_desktop` 1940 | `hermes_write::handle_desktop_launch` |

No owner flag: like the E.7/E.8 Hermes writers (`/api/frontends/compaction`,
`/api/hermes/profiles/vcc`, `/api/hermes/context` …) the shell answers whenever
the wall admits the caller. That is safe here because the route reads no config
and holds no state — it probes the filesystem, spawns, and reports. Supporting
helpers: `hermes_card::probe_desktop()` (the three `detect_hermes_desktop`
fields without building the card's Response) and `openviking::shlex_posix`
(promoted to `pub(crate)` — the same POSIX lexer the OpenViking unit ExecStart
lines are parsed with).

## Facts pinned

* **CLI lookup order**: `which hermes`, then `<home>/.local/bin/hermes`,
  `<home>/.hermes/bin/hermes`, `<home>/.hermes/hermes-agent/.hermes/bin/hermes`
  (`installer._hermes_bin`). No CLI → `'Hermes CLI is not installed'` before any
  other check.
* **`built` has two sources** and the launch gate needs either: the release
  package `~/.hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes`
  (file + executable bit) **or** a non-empty `hermes/bundles` under
  `$XDG_DATA_HOME` (else `~/.local/share`). An *empty* bundles dir does not
  count — python's check iterates the entries.
* **The user's own launcher line wins**: `entry_exec` comes from
  `~/.local/share/applications/com.nousresearch.hermes.desktop`, shadowing
  `/usr/share/applications`, and the first directory that *has* the file decides
  even if it holds no `Exec=` line. Only then the fallback
  `<hermes_bin> desktop --skip-build`.
* **Field codes are dropped, not substituted**: the desktop-entry spec's
  `%[a-zA-Z@fFuUdDnNickvm]` tokens go (the class' only non-letter member is
  `@`), everything else stays in order — a bare `%`, `%%` or `%1` survives. An
  entry whose whole Exec is field codes leaves an empty argv →
  `'desktop entry Exec is empty'` (409), not a spawn of `argv[0]`.
* **The session env is filled, never overridden**: `systemctl --user
  show-environment` supplies only the 15 keys the process is missing (DISPLAY,
  WAYLAND_DISPLAY, XAUTHORITY, XDG_SESSION_TYPE, XDG_CURRENT_DESKTOP, XDG_SEAT,
  XDG_VTNR, DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR, XKB_DEFAULT_{LAYOUT,MODEL,
  VARIANT}, GDK_BACKEND, QT_QPA_PLATFORM, MOZ_ENABLE_WAYLAND). Values are
  unquoted the way systemd writes them (`"\$HOME/.Xauthority"` →
  `$HOME/.Xauthority`, `\"` → `"`, `\\` → `\`, a trailing lone `\` survives);
  an empty value is never set, and an inherited-but-**empty** value counts as
  missing (`not env.get(key)`). rc≠0, a missing systemctl or the 4 s ceiling all
  mean "inherit as before" — the same `except Exception: pass`.
* **One descriptor for stdout and stderr**: python passes the same fd twice, so
  the child's interleaved output keeps one offset stream; `File::try_clone` dups
  that same open file description (a second `open()` would be a second
  description). Log: `~/logs/hermes-desktop-launch.log`, restarted past 262144
  bytes, and the death explanation reads only what *this* launch appended
  (offset captured before spawn) up to 4000 bytes.
* **A fast death is explained from the log, in a fixed order**: `'single-instance
  lock'` anywhere in the tail means the existing window was focused → success.
  Otherwise the lines are examined **reversed** (last line first) and within a
  line: `missing x server`/`$display` → no-display-with-a-restart-hint;
  `wayland` + (`display`|`connect`) → the Wayland line; `platform failed to
  initialize` → the Qt line; `no such file or directory`/`command not found` →
  `the desktop launch command failed: <that line>` quoted. Only then the exit
  code: `Hermes Desktop exited at once (code N); see the launch log`, and `if
  code:` means exit 0 with nothing suspicious is a **success**.
* **A signal death must read negative.** python's `returncode` is `-N`; Rust's
  `ExitStatus::code()` is `None`, so `ExitStatusExt::signal()` is mapped to
  `-signal` before the message is built, or the code column would lie.
* **Detached means `setsid`** (`start_new_session=True`), done in
  `pre_exec` — the same call `installer_jobs` uses for job children — not
  `setpgid`.

## Deviations

* Spawn failure text reproduces python's `str(OSError)` shape
  (`launch failed: [Errno 2] No such file or directory: '/path'`) by rebuilding
  it from `raw_os_error` + the strerror text Rust already carries; an io::Error
  with no raw errno falls back to Rust's own text.
* `session_environment()` returns only the keys it **adds**. The shell's
  `Command` inherits this process's environment, and python's merged dict
  differs from it by exactly those keys.
* Windows keeps relaying: `installer.py`'s branch is MSIX + `explorer.exe`, and
  the `.exe` is not deployed — the desktop *card* itself relays there too
  (`hermes_card::hermes_desktop`'s windows arm).

## Tests

* `crates/manager-server/src/hermes_write.rs` — 4 unit tests, 9 assertions
  groups: `unquote_unit_value` (quoting/escaping edges), `session_env_additions`
  (fill-only + key whitelist + empty value), `is_field_code`, and the
  `_desktop_death_reason` table including the reversed-line order and the
  negative-signal code.
* `tests/test_shell_parity_phase_q10.py` — **9 passed** against the release
  shell: CLI missing (409, no log file created), built gate, entry line used
  with `%U`/`%f` dropped (argv file proves the surviving words and their order)
  and exit-3 explanation quoting the launch log, single-instance-lock →
  `{"pid":N,"success":true}`, a surviving child → 200 after ~1.5 s with
  `/proc/<pid>` alive, entry that is only field codes → `'desktop entry Exec is
  empty'`, no entry → `hermes … desktop --skip-build` (argv file), a failing
  line inside the child → the `command not found` quote, and the 300 KB log
  restart (`log == "fresh line\n"`). Every case asserts the fake backend got no
  request.
