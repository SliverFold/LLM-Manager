# Phase Q.12 — `POST /api/media/backend/start` answered in the shell

Owner flag: `MANAGER_MEDIA_OWNER=shell` — the same flag as Q.11's Stop, because
Start and Stop are one card. `litellm` **relays even with the flag on**: that
Start regenerates the router file and re-arms the keepalive poller rail, both of
which live inside Flask (`media_run.rs`, `MEDIA_START_RELAY_SLUG`). Windows never
registers the route.

Ledger after this phase: **138 routes · SHELL 119 · RELAY 19** (Q.11 was 118/20).

## Traps this phase turned up

1. **The arg-tell guard is a two-branch thing.** `app.py:17582` checks the
   "is the tell a directory?" question *only* for `slug in ("basalt",
   "localai")`. Basalt's tell is `<dir>/bin/basalt`, so under a
   `~/basalt-install` that is not actually Basalt's directory the guard would
   block a start python allows. The generator (`tools/gen_media_backends.py`)
   emits `MEDIA_BACKEND_ARG_TELL` for exactly those two slugs and the harness
   plants the trap slug on purpose.
2. **`list_media_models(slug)["models"]` is unguarded in python**, so an
   unhashable slug — `{"slug": ["invokeai"]}` — raises `TypeError` *inside the
   route*, and Flask answers its 500 HTML crash page. The shell matches the
   status and `text/html`; the bodies cannot be byte-equal (one is a traceback),
   so the test pins status + content-type and that both sides failed on the same
   word. Same class for the body itself: `{"slug": {"a": 1}}` is a TypeError
   before any message is built.
3. **An installed but non-executable binary is not a 400.** python's `Popen`
   raises `PermissionError`, which the route turns into
   `Failed to launch InvokeAI: [Errno 13] Permission denied: '<path>'` — a 500.
   The Rust side must use `io_error.raw_os_error()` (the number), not `Display`
   (`Os { code: 13, kind: PermissionDenied }`), and the path in the message is
   `argv[0]`, never the log file.
4. **The port answer is cached with absolute timestamps** — `_port_listening`
   ttl 3 in the request path and ttl 60 in the poller. A harness that binds and
   releases a port must call with `ttl=0` and sleep past the window in *both*
   directions, or the next request answers from a stale "in use"/"free".
5. **`localai` has no `llm` flag** (it auto-loads whatever sits in its models
   dir), so it never emits "needs a model". That message test has to use a real
   llm-flagged slug — `koboldcpp` — and the model check runs *before* the port
   check (`app.py:17594` before `17616`), so a backend with its port taken still
   says "needs a model".
6. **Zombie leak — a real bug, fixed here.** python drops its `Popen` object and
   CPython's finalizer reaps the child; a dropped Rust `Child` stays in the
   process table as a zombie for the whole life of the shell, one per
   Start/Stop cycle. `MEDIA_CHILDREN` keeps the handles; every Start drains
   finished ones with `try_wait` and every Stop drains after the SIGTERMs.
   Bounded by the number of backends.
7. Because of (6), a harness liveness check cannot use `kill(pid, 0)` alone — a
   zombie answers for it. Read state field 3 in `/proc/<pid>/stat`; `Z` is dead.
8. Per-slug argv comes from the generated `MEDIA_LAUNCH_ARGV`
   (`tools/gen_media_backends.py` mirrors `_media_backend_cmd`): portless backends
   (`fugue`) return `url: None` and carry the pid only in the message and
   `LAUNCHED_MEDIA_PIDS`, and `--listen` is appended only when the host is not
   `127.0.0.1`.

## Verification

* `cargo test -p manager-server --lib media_run::` — 29 passed (28 + the
  no-zombie test).
* `tests/test_shell_parity_phase_q12.py` — 12 tests, real Flask oracle against a
  real shell: unknown slug, unhashable slug ×2, non-string body, not-installed ×3
  backends (one deliberately trapped), model-needs-model before the port check,
  port-in-use refuses before anything launches, DiffRhythm refusal, gpu:0 vs
  gpu:"auto" argv, portless launch, execve refusal → 500 with python's errno text,
  start → `LAUNCHED_MEDIA_PIDS` → Stop pair.
* Windows gate `cargo check -p manager -p manager-server --target
  x86_64-pc-windows-gnu`.
