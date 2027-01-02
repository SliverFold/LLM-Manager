# Phase Q.11 — the media cards' Stop button (2027-01-02)

One ledger row flipped: **138 routes · 118 SHELL / 20 RELAY** (18 real left, 2
by-design loopback callbacks).

| route | python | shell handler |
|---|---|---|
| `POST /api/media/backend/stop` | app.py 17738 (`media_backend_stop`) → `_find_media_backend_pids` 17524, `installer.tell_matches` 7067 | `media_run::handle_media_backend_stop` |

Owner flag: **`MANAGER_MEDIA_OWNER=shell`** — the same flag Q.9 put the Paiton
and Radiance Uninstalls on. Flag off/unset/Windows ⇒ relay untouched. The route
is registered in the `#[cfg(unix)]` media group and the module is `#[cfg(unix)]`
too: the discovery half reads `/proc` and calls `libc::kill`, so Windows keeps
relaying rather than growing a second process model.

## The one deliberate relay-through

`slug == "litellm"` relays **even with the flag on** (`MEDIA_STOP_RELAY_SLUG`).
Python's Stop sets `_GATEWAY_KEEP['suppressed'] = True` (app.py:17761) so the
poller rail does not relaunch the proxy on its next tick, and that rail still
runs inside Flask. A shell-side kill would leave the rail armed and the gateway
back within a minute — the exact complaint the suppression exists for. The
branch disappears when the rail moves. Nothing else about the route is relayed,
and the harness asserts the relay path (`sh.backend.seen`) rather than trusting
the constant.

## What "this backend is running" actually means

Three terms, in python's order (app.py:17524):

1. every **LISTEN socket** whose owning pid's *joined* cmdline contains a tell as
   a plain substring — loose on purpose, and it is not limited to the backend's
   own port;
2. every process `installer.tell_matches(argv, slug)` accepts, excluding our own
   pid — the strict half;
3. `installer.LAUNCHED_MEDIA_PIDS[slug]`, if that pid still exists.

Only if 1–3 come up empty and the spec port is answering does python fall back to
**whoever holds the port** (app.py:17555). That fallback is the dangerous branch
(a foreign process on koboldcpp's 5001 would be SIGTERMed) and the harness
proves it is reached only with both scans empty.

`tell_matches` (installer.py:7067) is where the previous attempts to port this
route went wrong, so it is pinned element-by-element:

* a **one-word** tell must be a substring of `argv[0]` only — a terminal whose
  command merely mentions `fugue` is not Fugue;
* a **two-word** tell needs its head to EQUAL `argv[0]`'s basename (after
  `\\`→`/`) **and** its rest to appear as a contiguous slice of `argv[1:]`. With
  a one-word rest — both two-word tells in the table have one — that slice may
  sit anywhere after the exe, so `sglang --flag serve` matches; the exe-name
  equality carries the precision, not adjacency. `bash -c "basalt serve"` matches
  nothing, which is why the old `'basalt serve'` tell could not see anything at
  all;
* `MEDIA_PROCESS_ARG_TELL` (Basalt only) adds `basalt_config.json` — matched as
  the exact argument or a path ending in `/basalt_config.json` — so a Basalt the
  user started by hand is in **neither** the card's "running" set nor Stop's
  reach. The harness starts one by hand and asserts it survives.

## Body handling worth the three tests it got

`body = request.get_json(silent=True) or {}` then `slug = body.get('slug') or ''`:

* falsy slugs (missing, null, `false`, `0`, `""`, `[]`, `{}`) all collapse to the
  empty string → `'unknown media backend: '`;
* a truthy scalar keeps its python `str()` in the message (`5` → `…: 5`,
  `true` → `…: True`);
* a truthy **list or dict** never reaches a message: it goes into
  `MEDIA_BACKENDS.get(...)` and raises `TypeError: unhashable type`, so the shell
  answers the crash envelope (`slug_key` returns `Err`), not a 400;
* a body that parses to a truthy **non-dict** (`5`, `"x"`, `[1]`) is left as-is by
  `or {}` and dies on `.get` → `AttributeError` envelope. A body that is not JSON
  at all is `None` → `{}`.

## What the shell still cannot see

`LAUNCHED_MEDIA_PIDS` (term 3) is written by `/api/media/backend/start`, which is
still RELAY, so the dict lives in the Flask process and the shell's Stop has no
copy of it — nor does it do python's `LAUNCHED_MEDIA_PIDS.pop(slug)` on a
successful stop. Consequence is narrow: a backend that the Manager launched, that
holds no port, and whose argv matches no tell (diffrhythm is the only such card)
reads "not running" to a shell-side Stop while Flask would have killed it. Every
other slug is found by term 1 or 2 with the same rule the status card uses, so
"running" and "stoppable" stay one set. Start's own commit pairs the maps.

## Verification

* `cargo +1.101.0 test -p manager-server --lib media_run` — **12 passed**: the
  tell rules (one-word, two-word, arg-tell, no-tell slugs, `\\` separators, the
  `sglangctl` near-miss), the spec table (port-less cards answer 0, `litellm` =
  4000), slug truthiness incl. the unhashable `Err`, and discovery against real
  processes (a copy of `yes` named `koboldcpp` is found; a `basalt` without the
  config flag is not).
* `tests/test_shell_parity_phase_q11.py` — **8 passed**: flag-off relay
  byte-for-byte, the litellm relay-through with the flag ON, unknown/empty slug
  400s compared against app.py's own test client, the non-string slug crash,
  "not running" compared byte-for-byte, a real SIGTERM of a fake KoboldCpp with
  the pid list in the message, the hand-started Basalt surviving a Stop that
  kills the Manager's own, and the port-holder last resort.
* Windows gate: `cargo +1.101.0 check -p manager -p manager-server
  --target x86_64-pc-windows-gnu` — clean, 0 warnings.
* Q.9 + Q.10 harnesses re-run green (19 passed) after the route registration.
