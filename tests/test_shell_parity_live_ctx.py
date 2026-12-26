"""Phase D.7 groundwork parity: the engine context probe (`app.py:live_context`).

`/api/services` cannot be answered from settings files alone. One question per
card needs the machine: *what context window is that engine actually running?*
Python answers it by probing the engine (llama.cpp `/props` -> `n_ctx`, then any
OpenAI-compatible `/v1/models` -> `max_model_len` / `max_context_length`), and
only falls back to the configured launch value when nothing answers. The Rust
shell mirrors that probe once, up front, in
`crates/manager-server/src/live_ctx.rs` — before `/api/services` is assembled on
top of it (D.8) — because almost every remaining live-state read needs it.

There is no route to hit yet, so this is a RULES test rather than a byte test:
the Python is lifted out of app.py/installer.py by AST (so it cannot quietly
disagree with the files it describes), driven against canned engine servers on
real loopback ports, and asserted against the same case table
`live_ctx.rs::tests` asserts. Both files carry the same case names; when either
side's rules drift, one of them starts failing on the case that drifted.

The port-listening side is lifted from installer.py for real (snapshot ->
per-port cache -> connect fallback), so the probe only runs when Python thinks
something is listening — the same gate the Rust has.
"""

import ast
import pathlib
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

requests = pytest.importorskip("requests")

from test_shell_parity_logs import REPO  # noqa: E402


# ---------------------------------------------------------------- oracle ----

def _lift(filename: str, names: set):
    """Function definitions from `filename`, by AST, so the oracle IS the file."""
    tree = ast.parse(open(pathlib.Path(REPO) / filename, encoding="utf-8").read())
    found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    missing = names - {f.name for f in found}
    assert not missing, f"{filename} renamed {missing}; the oracle is stale"
    mod = ast.Module(body=found, type_ignores=[])
    return compile(ast.fix_missing_locations(mod), f"<{filename}>", "exec")


def context_probe_py():
    """(live_context, caches) — app.py's probe with installer's port gate."""
    import urllib3  # noqa: F401  (requests' dep; proves the probe's imports exist)

    ns = {"time": time}
    exec(_lift("installer.py", {"_port_listening", "_port_connect", "_listening_ports"}), ns)
    ns["_PORT_CACHE"] = {}
    ns["_LISTENER_SNAPSHOT"] = {"ports": None, "ts": 0.0}
    exec(_lift("app.py", {"live_context"}), ns)
    ns["_LIVE_CTX_CACHE"] = {}
    return ns["live_context"], ns


# ------------------------------------------------------------- stub engine ---

class StubEngine:
    """A canned engine endpoint on a real loopback port.

    Unlisted paths get 404, like an engine that does not implement that route.
    Per-path hit counts let a test see whether a probe was actually paid for.
    """

    def __init__(self, routes: dict):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits[self.path] = outer.hits.get(self.path, 0) + 1
                status, body = outer.routes.get(self.path, (404, "{}"))
                body = body.encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):  # silence
                pass

        self.routes = routes
        self.hits = {}
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def hits_for(self, path: str) -> int:
        return self.hits.get(path, 0)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture()
def probe():
    live_context, ns = context_probe_py()
    yield live_context, ns
    ns["_LIVE_CTX_CACHE"].clear()
    ns["_PORT_CACHE"].clear()
    ns["_LISTENER_SNAPSHOT"]["ports"] = None


# --------------------------------------------------------------- the cases ---

def test_llama_cpp_props_wins_and_the_models_probe_is_never_paid_for(probe):
    live_context, _ = probe
    eng = StubEngine({"/props": (200, '{"n_ctx": 131072}')})
    try:
        assert live_context("big", eng.port, {}) == 131072
        assert eng.hits_for("/props") == 1
        assert eng.hits_for("/v1/models") == 0
    finally:
        eng.close()


def test_openai_models_is_the_second_probe(probe):
    live_context, _ = probe
    eng = StubEngine({"/v1/models": (200, '{"data":[{"max_model_len": 32768},'
                                              '{"max_context_length": 4096}]}'
                                              )})
    try:
        # No /props here (404), so the per-model field answers; within one model
        # max_model_len beats max_context_length.
        assert live_context("a", eng.port, {}) == 32768
    finally:
        eng.close()


def test_a_zero_props_falls_through_to_the_models_probe(probe):
    live_context, _ = probe
    eng = StubEngine({
        "/props": (200, '{"n_ctx": 0}'),
        "/v1/models": (200, '{"data":[{"max_model_len": 8192}]}'),
    })
    try:
        assert live_context("a", eng.port, {}) == 8192
        assert eng.hits_for("/props") == 1
        assert eng.hits_for("/v1/models") == 1, "0 means nothing learned, so ask again"
    finally:
        eng.close()


def test_a_non_json_props_body_is_not_an_answer(probe):
    live_context, _ = probe
    eng = StubEngine({
        "/props": (200, 'not json at all'),
        "/v1/models": (200, '{"data":[{"max_model_len": 16384}]}'),
    })
    try:
        assert live_context("a", eng.port, {}) == 16384
    finally:
        eng.close()


def test_a_numeric_string_is_accepted_but_a_float_string_is_not(probe):
    live_context, _ = probe
    eng = StubEngine({"/props": (200, '{"n_ctx": "4096"}')})
    try:
        assert live_context("a", eng.port, {}) == 4096
    finally:
        eng.close()

    live_context, _ = probe
    eng = StubEngine({"/props": (200, '{"n_ctx": "12.5"}')})
    try:
        # int("12.5") raises, so the card's configured launch value is reported.
        # A fresh key, because the previous answer lives in the 10 s cache.
        assert live_context("b", eng.port, {"max_model_len": 102400}) == 102400
    finally:
        eng.close()


def test_configured_keys_are_tried_in_pythons_order(probe):
    live_context, _ = probe
    port = closed_port()
    assert live_context("a", port, {"context_length": 65536,
                                    "max_context_length": 4096}) == 65536

    # A present-but-unparseable config value stops the search rather than
    # falling through to the next key (the `break` is inside the `if v:`).
    assert live_context("b", port, {"max_model_len": "lots",
                                    "context_length": 65536}) is None

    assert live_context("c", port, {}) is None, "no number rather than an invented one"


def test_the_answer_is_cached_per_key_for_a_poll_cycle(probe):
    live_context, _ = probe
    eng = StubEngine({"/props": (200, '{"n_ctx": 4096}')})
    try:
        assert live_context("a", eng.port, {}) == 4096
        assert live_context("a", eng.port, {}) == 4096
        assert eng.hits_for("/props") == 1, "second poll inside the TTL is free"
        assert live_context("b", eng.port, {}) == 4096
        assert eng.hits_for("/props") == 2, "another card is its own key"
    finally:
        eng.close()


def test_the_port_gate_decides_whether_the_engine_is_bothered_at_all(probe):
    live_context, _ = probe
    port = closed_port()
    # Nothing listening: both HTTP probes are skipped, so a stopped card costs a
    # table read instead of two 1.2 s timeouts. That gate is why /api/services
    # stays cheap, and the Rust mirrors it (listener table -> connect fallback).
    t0 = time.monotonic()
    assert live_context("a", port, {"max_model_len": 4096}) == 4096
    assert time.monotonic() - t0 < 1.0
