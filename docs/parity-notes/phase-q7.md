# Phase Q.7 — the card's readable name, and the gateway restart

Landed in `crates/manager-server/src/gateway_routes.rs` behind
`MANAGER_MODEL_ACCESS_OWNER=shell` — the same switch that already decides who
speaks for the gateway table (keys, friends, mints), because the alias a card is
published under is part of that table. Gate: `tests/test_shell_parity_phase_q7.py`
(25 passed); unit tests in the module (13).

| Route | python | what it writes | what it answers |
|---|---|---|---|
| `POST /api/gateway/name` | `gateway_name_set` (app.py:9341) | `services.json` → `services[card].gateway_name` (empty name = `pop`) | `{card, name, derived, internal, bounce, bounce_reason}` |
| `POST /api/installer/gateway/restart` | `restart_hermes_gateway` (app.py:19664) | nothing | spawns `<hermes> gateway restart` detached |

The table sync itself stays app.py's (debounced, with the proxy bounce and the
rail keepalive) — the shell only rings `/api/gateway/routes-changed`. What Q.7
adds is that the bell now **answers**: `scheduled`/`reason` come back and become
the route's `bounce`/`bounce_reason`, so the shell cannot guess them.

## The order of the checks is observable

`gateway_name_set` raises its two 400s **before** it consults the route table,
and the 409 after. A shell that built the taken-name set first would reach for
the gateway (and the cloud file) on a request that was already refused, and —
see the crash note below — would crash on a different line. So `precheck_slug`
(reserved prefix, then empty) runs, then `taken_names`, then `write_name`.

## `gateway_name or model or key` cuts both ways

The taken-name walk takes the **first** truthy of alias, model, card key:

* an **unaliased** card reserves its derived model name, so a second card cannot
  take `gpt-oss-120b` even while the first is stopped;
* an **aliased** card stops reserving its derived name — alpha with
  `gateway_name: "main"` leaves `qwen3.8-flash-next-iq3_s` free for beta.

Both halves are pinned: pinning only the refusal would let a shell that always
added the derived name pass.

The reserved prefix is `slug.startswith('svc-' | 'cloud-')` — a hyphen rule, so
`CLOUD_x` slugs to `cloud_x` and is **accepted**. Refusing it would reject a name
app.py allows.

## Where a broken card crashes is part of the answer

`_litellm_taken_names` has no `isinstance` guard, so a hand-edited
`services.json` with a card that isn't a mapping makes the route crash, and the
class in the 500 body depends on **which card is being renamed**:

| request | crash |
|---|---|
| rename a dict card, another card is a list | `AttributeError` (`s.get('gateway_name')` in the walk) |
| rename the list card itself | `TypeError` (`s['gateway_name'] = slug` — the walk skipped it) |
| clear the name of a list card | `TypeError` (`.pop` exists, takes an index) |
| clear the name of a string/number card | `AttributeError` (no `.pop`) |

That is why `taken_names` returns `Result<BTreeSet<String>, &'static str>`
instead of quietly skipping non-objects: skipping would answer 200 where python
answers 500, and the app-wide errorhandler's envelope
(`Internal error (<class>) — details in the manager log and alerts`) is what the
body has to carry.

## A non-JSON body stays Flask's

app.py reads `request.json`; werkzeug raises on a non-JSON body or a non-JSON
`Content-Type` and Flask answers with its own **HTML** error page. The shell does
not reproduce that page, so it relays the request — the gate asserts the relay
(stub's 418) and that the card table was never touched.

## The restart

`_hermes_bin` is `shutil.which('hermes')` first, then `pc.hermes_bin_candidates()`
(`~/.hermes/hermes-agent/.hermes/bin`, `~/.local/bin`, `~/.hermes/bin`; on Windows
`%LOCALAPPDATA%\hermes\bin` first). The spawn is one program plus arguments — no
shell wrapper, which does not exist on a Windows box — with `process_group(0)`
for python's `pc.detached_kwargs()`, so the gateway outlives the shell.
The success message carries an em dash, which Flask escapes as `\u2014` on the
wire; the gate compares the raw bytes with app.py's response rather than the
decoded text. The `hermes not found — install Hermes first` 400 is not reachable
on this box (a candidate exists), so it stays a code path only.

## Harness shape

Unlike the D-phase suites, this one does not POST at the live :3000: the route
**writes** `services.json`, and a POST through the deployed shell would rename a
real card on j's dashboard. So it is the E.1 shape — `manager shell` on a
throwaway port over a temp config tree, plus a stub backend that records the bell
and answers it, plus app.py itself as the oracle through a Flask test client over
the same card table (`CONFIG_DIR`/`CONFIG_FILE`/`SERVICES` patched, ports down,
`_litellm_routes_may_have_changed` replaced by the harness verdict so no debounce
thread runs). The restart is tested against a recording `hermes` stub on the
shell's `PATH`, never the real gateway.
