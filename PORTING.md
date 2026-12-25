# Rust port — strangler plan

This repo is a **separate clone** of `~/LLM-Manager` (remote: `manager-main`, a
local path — nothing here is pushed to GitHub until we deliberately promote it).
The Python stack stays exactly where it is; we test the Rust pieces beside it.

## Where the RAM actually goes (measured 2026-12-25, GUI closed)

| Piece | Runtime | RSS |
|---|---|---|
| Backend `:9000` (app.py + loaders) | Flask/Python | 114 MB |
| Frontend `:3000` (next-server) | Node | 78 MB |
| shim.py metrics | Python | 11 MB |
| **manager-server shell (this crate, debug)** | Rust | **10 MB** |

Engines (llmster/vLLM, multi-GB) are out of scope — no Manager rewrite touches them.

## Phases

- **A — kill next-server.** `crates/manager-server` owns the public port:
  serves the baked frontend statically, proxies everything else to the Python
  backend. Done: static serve + proxy + graceful shutdown, verified against the
  live `:9000` backend (shell on `:3010` during tests).
- **B — Tauri window shell** to replace pywebview+QtWebEngine (the GUI is the
  single biggest RAM item when open: Qt ships its own Chromium).
- **C — shim + metrics polling + static serving** as one small Rust binary.
- **D — (optional) read-only endpoints** moved behind the shell, Flask keeps
  write paths. This needs locking discipline on `services.json` first.

## Verified against the live stack (shell :3010 → backend :9000)

- `/api/health` served by Rust. `/index.html` served from `STATIC_DIR`.
- `/api/services` proxied: **200**, auth wall behaved correctly — the wall
  takes locality from the backend's own socket, so a localhost proxy reads
  as local exactly like the Next server did.
- Debug-build RSS: 10 MB.

## Known Phase-A gotcha (found during testing)

`reqwest` rewrites `Host:` to the upstream (`127.0.0.1:9000`). The backend has
host-based checks keyed on `DASHBOARD_PORT` (`:3000`) — e.g.
`request.host.endswith(':3000')` in the wall helpers. They didn't fire for
`/api/services` (socket locality carried it), but when the shell takes over
`:3000` for real it must either **preserve the original Host header** in
`proxy.rs` or launch the backend with `LLM_MANAGER_DASHBOARD_PORT` matching.
Do this before anyone points a browser at the shell.

Also not handled yet, by design: WebSocket/log-tail streaming upgrades (the
proxy buffers whole bodies, 64 MB cap), and any non-localhost remote access —
the mk- token wall and X-Manager-Remote stamping stay Python-side until D.

## Running the shell

```sh
cargo build
SHELL_PORT=3010 BACKEND_ORIGIN=http://127.0.0.1:9000 \
STATIC_DIR=frontend/static-shell ./target/debug/manager-server
```

`STATIC_DIR` will point at the baked Next export once Phase A bakes it
(`frontend/out`); today it's a placeholder page.
