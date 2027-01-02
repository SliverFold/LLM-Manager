# Phase Q.13 — `POST /api/service/<key>/shim` answered in the shell

No owner flag: the throughput card's enrol/withdraw toggle is a pure
`services.json` edit (`metrics_shim` set to a JSON boolean). The shim *process*
stays in Flask — `_ensure_shim` (app.py:1831) reaps the listener by **port**,
writes `config/shim_config.json` with the card-derived targets, debounces
spawns by 6 s and stands down entirely under `LLM_MANAGER_NO_SHIM` or
`LLM_MANAGER_RUST_SHIM=external`. A shell that reimplemented that would take a
live listener down or spawn a second one, so the shell saves the flag and rings
a new backend bell, `POST /api/shim/ensure-from-shell` (loopback-only, same
rule as `/api/alerts/raise` and `/api/gateway/routes-changed`).

Ledger after this phase: **139 routes · SHELL 120 · RELAY 19** (Q.12 was
138/119/19). Of the 19 RELAY rows, three are the by-design bells
(`gateway/routes-changed`, `service/<key>/stop-harness`, `shim/ensure-from-shell`);
**16 are real work**.

## Traps this phase turned up

1. **The 404 sentence here is not the family's sentence.** app.py:13096 answers
   `unknown service`; the rest of the card routes answer `Service not found`.
   Reusing `edit_card` would have changed the wording and any caller keying off
   it. `shim_toggle` therefore re-walks the same primitives and keeps the local
   message.
2. **A broken card is a crash, not a 404.** app.py checks
   `service_key not in SERVICES` first, so a hand-edited
   `"card": 5` passes the check and then dies on
   `SERVICES[key]['metrics_shim'] = on` — a `TypeError` the global errorhandler
   answers as the 500 envelope, nothing written, no bell. `edit_card` calls the
   same card a 404, so the port keeps a separate arm
   (`crash_envelope("TypeError")`). Verified against app.py's own handler:
   both the truthy (`5`) and falsy (`0`) broken cards answer
   `{"message":"Internal error (TypeError) — details in the manager log and alerts","success":false}`.
3. **`bool(data.get('on'))` is not JSON truthiness.** Absent, `null`, `0`,
   `""`, `[]`, `{}` all mean *off*, while `"false"` — a non-empty string —
   means *on*. `py_truth` is reused; a Rust `as_bool()` would have answered the
   string case wrongly in both directions.
4. **The bell rings AFTER the save, and that is the opposite of the neighbour.**
   `/api/services/<key>/chat-harness` (M.2) tears the old harness down *before*
   it writes, so its bell rings first; `_ensure_shim`'s whole job is to re-read
   the targets file, so it must ring after. The parity test snapshots the flag
   map from `services.json` **at the moment the bell arrives**
   (`test_bell_rings_after_the_write`), which is the only way an inverted order
   shows up — the response bytes and the final file are identical either way.
5. **Turning a card off keeps the key.** app.py assigns, never pops; deleting
   the entry would make the card read as *unset*, which the throughput card
   renders as the loader default rather than as off, and would move the key to
   the end of the block on the next toggle. Pinned by
   `test_toggling_off_keeps_the_key_in_place` against app.py's file bytes.
6. **Which loopback gate answers first depends on pairing.** A REMOTE_ADDR fake
   aimed at the bell hits `require_local_or_pair` (message: "This Manager has
   no network password set…") before the route's own `loopback only` refusal.
   `tests/test_shim_bell.py` therefore asserts the status, like
   `test_launcher_hooks.py::test_hooks_are_loopback_only`, and asserts the
   supervisor never ran — the message difference is a property of the wall, not
   of this route.
7. **Do not let a test call the real `_ensure_shim`.** It SIGTERMs whatever
   listens on the shim port and rewrites `config/shim_config.json`. The oracle
   stubs it with a recorder (which doubles as the ordering proof), pins
   `CONFIG_DIR`/`CONFIG_FILE`/`ALERTS_FILE` and no-ops `log_issue`, so the live
   Manager's shim, services.json and alert store stay out of it.

## Tests

- `tests/test_shell_parity_phase_q13.py` — **29 passed** (3.98 s):
  24 request bodies (each with status, exact response bytes, Content-Type,
  resulting `services.json` bytes and bell count) against `app.test_client()`,
  plus registration, ordering both sides, no-bell-on-no-write, and the
  keep-the-key byte pin.
- `tests/test_shim_bell.py` — **4 passed** in each tree: the bell runs the
  supervisor, survives a failing supervisor (app.py's own `try/except` shape),
  refuses non-loopback callers, and the Python route still ensures after its
  own save.
- Windows gate clean: `cargo +1.101.0 check -p manager -p manager-server
  --target x86_64-pc-windows-gnu`, no warnings. `release -p manager` built.
