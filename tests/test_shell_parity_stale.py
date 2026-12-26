"""Phase D.10 parity: the shell replays the backend's last real answer.

/api/models, /api/totals and /api/loaders are payloads the shell cannot honestly
rebuild from the machine: 42 of this host's 96 models come from Strata's catalog
table (`loaders/strata.py:get_catalog`) and the token/energy ledger lives in the
backend's memory. Reimplementing them in Rust would be a second copy of data
that has to agree with the first — the trap `docs/replacement-map.md` names. So
the shell keeps the last 200/JSON answer it **relayed** and serves that, marked
stale, and only when nothing is listening on the backend's port.

The backend here is an in-test stub rather than live :9000, because the point of
the test is to take a working backend away mid-session. The dashboard's :3000 is
never touched and nothing here writes.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

requests = pytest.importorskip("requests")

from test_shell_parity_phase_d1 import Shell, free_port  # noqa: E402

MODELS = [
    {
        "name": "Qwen3.8-27B-IQ3_XXS.gguf",
        "path": "/home/j/models/Qwen3.8-27B-IQ3_XXS.gguf",
        "size_gb": 12.4,
        "format": "gguf",
        "source": "gguf_dir",
        "loader": "llama_cpp",
    },
    {
        "name": "gemma4:31b",
        "path": "registry.ollama.ai/library/gemma4/31b",
        "size_gb": 19.0,
        "format": "safetensors",
        "source": "ollama_store",
        "loader": "ollama",
    },
]
TOTALS = {"input": 3_000_000, "output": 1_121_900, "total_tokens": 4_121_900, "wh": 812.5}
LOADERS = [{"id": "lmstudio", "installed": True, "name": "LM Studio"}]
PEERS = [{"id": "peer-1", "name": "other box"}]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's name
        n = int(self.headers.get("content-length") or 0)
        if n:
            self.rfile.read(n)
        self.server.hits[self.path] = self.server.hits.get(self.path, 0) + 1
        payload, status = self.server.routes.get(
            self.path, ({"error": "no stub route"}, 404)
        )
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # keep pytest output clean
        pass


class Stub:
    """The backend, with a switch to stop existing."""

    def __init__(self, routes):
        self.port = free_port()
        self.srv = HTTPServer(("127.0.0.1", self.port), _Handler)
        self.srv.routes = dict(routes)
        self.srv.hits = {}
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set(self, path, payload, status=200):
        self.srv.routes[path] = (payload, status)

    def go_dark(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def harness():
    stub = Stub(
        {
            "/api/models": (MODELS, 200),
            "/api/totals": (TOTALS, 200),
            "/api/loaders": (LOADERS, 200),
            "/api/peers": (PEERS, 200),
        }
    )
    shell = Shell(backend=stub.origin, require_live_backend=False)
    try:
        yield shell, stub
    finally:
        shell.stop()
        try:
            stub.go_dark()
        except Exception:
            pass


def test_relay_is_untouched_while_the_backend_answers(harness):
    """A live backend gets the normal relay: its bytes, no stale marker, and
    proof the call actually left the shell."""
    shell, stub = harness
    r = requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5)
    assert r.status_code == 200, r.status_code
    assert r.json() == MODELS, r.text[:200]
    assert "x-manager-stale" not in r.headers, dict(r.headers)
    assert stub.srv.hits.get("/api/models") == 1, stub.srv.hits


def test_an_object_relay_carries_no_marker_either(harness):
    shell, _ = harness
    r = requests.get(f"http://127.0.0.1:{shell.port}/api/totals", timeout=5)
    assert r.status_code == 200, r.status_code
    assert r.json() == TOTALS, r.text[:200]
    assert "stale" not in r.json()


def test_the_array_replay_is_the_backends_own_bytes(harness):
    """/api/models is jsonify([...]) — a top-level array — so the replay must be
    byte-identical to what the backend said, with the marker in the headers
    only (no key can be added without changing the shape the frontend parses)."""
    shell, stub = harness
    warm = requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5)
    assert warm.status_code == 200
    stub.go_dark()

    r = requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5)
    assert r.status_code == 200, (r.status_code, r.text[:200])
    assert r.json() == MODELS, r.text[:200]
    age = r.headers.get("x-manager-stale")
    assert age is not None and int(age) >= 0, dict(r.headers)
    at = r.headers.get("x-manager-stale-at") or ""
    assert len(at) == 20 and at.endswith("Z"), at
    assert r.headers.get("content-type", "").startswith("application/json")
    # And the upstream really is gone: the stub got exactly one hit, the warm-up.
    assert stub.srv.hits.get("/api/models") == 1, stub.srv.hits


def test_an_object_replay_says_so_inside_too(harness):
    shell, stub = harness
    assert requests.get(f"http://127.0.0.1:{shell.port}/api/totals", timeout=5).ok
    stub.go_dark()

    r = requests.get(f"http://127.0.0.1:{shell.port}/api/totals", timeout=5)
    assert r.status_code == 200, (r.status_code, r.text[:200])
    body = r.json()
    for key, want in TOTALS.items():
        assert body[key] == want, body
    assert body["stale"] is True, body
    assert int(body["stale_age_s"]) >= 0, body


def test_a_backend_error_is_never_snapshotted(harness):
    """The tee only keeps 200s. A backend that answered 500 must not buy a
    confident replay after it dies — there is no fact to remember."""
    shell, stub = harness
    stub.set("/api/loaders", {"error": "detect blew up"}, status=500)
    bad = requests.get(f"http://127.0.0.1:{shell.port}/api/loaders", timeout=5)
    assert bad.status_code == 500, bad.status_code
    stub.go_dark()

    r = requests.get(f"http://127.0.0.1:{shell.port}/api/loaders", timeout=5)
    assert r.status_code >= 500, (r.status_code, r.text[:200])


def test_off_allowlist_routes_still_fail(harness):
    """No blanket safety net: a route with no shell answer is still a 5xx when
    the backend is gone, so the stale payload stays scoped to the three cards
    that asked for it."""
    shell, stub = harness
    assert requests.get(f"http://127.0.0.1:{shell.port}/api/peers", timeout=5).ok
    stub.go_dark()
    r = requests.get(f"http://127.0.0.1:{shell.port}/api/peers", timeout=5)
    assert r.status_code >= 500, (r.status_code, r.text[:200])


def test_a_shell_that_never_relayed_anything_has_nothing_to_say():
    """Cold start with a dead backend: no snapshot exists, so the honest answer
    is still the 502. The replay is memory of a real answer, not a fallback
    invented at failure time."""
    dead = free_port()
    shell = Shell(backend=f"http://127.0.0.1:{dead}", require_live_backend=False)
    try:
        for path in ("/api/models", "/api/totals", "/api/loaders"):
            r = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=5)
            assert r.status_code >= 500, (path, r.status_code, r.text[:200])
    finally:
        shell.stop()


def test_the_replay_ages_rather_than_refreshing(harness):
    """Two replays in a row both come from the same snapshot: the age grows and
    nothing new is claimed."""
    shell, stub = harness
    assert requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5).ok
    stub.go_dark()
    first = requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5)
    time.sleep(1.2)
    second = requests.get(f"http://127.0.0.1:{shell.port}/api/models", timeout=5)
    assert first.json() == second.json() == MODELS
    assert first.headers["x-manager-stale-at"] == second.headers["x-manager-stale-at"]
    assert int(second.headers["x-manager-stale"]) >= int(first.headers["x-manager-stale"])
    assert int(second.headers["x-manager-stale"]) >= 1, dict(second.headers)
