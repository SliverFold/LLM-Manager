"""Phase D parity: the Rust shell's own answers vs app.py's.

Four GETs (/api/card-order, /api/chat-order, /api/manager/version,
/api/settings) are now answered by the shell from the shared config tree, so
the only thing that matters is that the JSON is IDENTICAL to what the Python
backend answers for the same files on this box. Those are checked against the
live backend (:9000) with a shell on a THROWAWAY PORT — the dashboard's :3000
is never touched, and nothing here writes: POST /api/card-order rewrites
card_order.json wholesale, so the relay leg is proven against an in-test
stub backend instead of the live one.
"""

import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")
BACKEND = os.environ.get("PARITY_BACKEND", "http://127.0.0.1:9000")
CONFIG_DIR = os.environ.get(
    "PARITY_CONFIG_DIR", os.path.expanduser("~/.local/share/llm-manager/config")
)


def backend_repo_dir() -> str:
    """The repo the BACKEND on :9000 runs from — the tree /api/manager/version
    and the updater's git probes describe. The shell must read VERSION from THAT
    directory: an earlier draft pointed MANAGER_REPO_DIR at the port clone, and
    the footer answered the clone's source version (0.5.633) while the live
    install had released 0.5.634. Found via the process holding :9000 (cwd),
    else the backend unit's ExecStart; only then as a last resort the clone."""
    env = os.environ.get("PARITY_BACKEND_REPO")
    if env:
        return env
    try:
        out = subprocess.run(
            ["ss", "-ltnp"], capture_output=True, text=True, timeout=5
        ).stdout
        port = BACKEND.rsplit(":", 1)[-1]
        for line in out.splitlines():
            if f":{port} " in line:
                pid = line.split("pid=", 1)[1].split(",", 1)[0]
                cwd = os.readlink(f"/proc/{pid}/cwd")
                if os.path.isfile(os.path.join(cwd, "app.py")):
                    return cwd
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "vllm-manager-backend",
             "-p", "ExecStart", "--value"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        for tok in out.split():
            if tok.endswith("app.py"):
                return os.path.dirname(os.path.realpath(tok))
    except Exception:
        pass
    return REPO


BACKEND_REPO = backend_repo_dir()

PATHS = [
    "/api/card-order",
    "/api/chat-order",
    "/api/manager/version",
    "/api/settings",
    "/api/updater/mode",
    "/api/backups",
]


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _StubHandler(BaseHTTPRequestHandler):
    """Echoes what the shell forwarded, and never writes anything."""

    def _answer(self):
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        # J.1 gave the shell a gate probe: before it answers a write locally it
        # asks the backend GET /api/authorize, and any non-2xx there means "the
        # gate refused this caller", which the shell passes straight back. So a
        # stub that 418s the probe behaves like a backend that HAS a gate and
        # refuses everyone -- not a backend that exists. Answer the probe like
        # app.py does (its before_request gate already cleared the caller by the
        # time the handler runs: `return jsonify({'success': True})`) and leave
        # the 418+echo for the request actually under test.
        if self.command == "GET" and self.path == "/api/authorize":
            ok = json.dumps({"success": True}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)
            return
        self.server.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "proxy": self.headers.get("x-manager-proxy"),
                "remote": self.headers.get("x-manager-remote"),
                "host": self.headers.get("host"),
            }
        )
        body = json.dumps({"stub": True, **self.server.seen[-1]}).encode()
        self.send_response(418)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, *a):  # keep pytest output clean
        pass


class StubBackend:
    def __init__(self):
        self.port = free_port()
        self.srv = HTTPServer(("127.0.0.1", self.port), _StubHandler)
        self.srv.seen = []
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class Shell:
    """`manager shell` on a throwaway port."""

    def __init__(self, backend: str | None = None, require_live_backend: bool = True, **env_extra):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        backend = backend or BACKEND
        if require_live_backend:
            try:
                requests.get(f"{BACKEND}/api/card-order", timeout=2).raise_for_status()
            except Exception as e:  # the control arm of the parity legs
                pytest.skip(f"backend not answering at {BACKEND}: {e}")
        self.port = free_port()
        env = dict(os.environ)
        env.update(
            {
                "SHELL_PORT": str(self.port),
                "SHELL_HOST": "127.0.0.1",
                "BACKEND_ORIGIN": backend,
                "STATIC_DIR": os.path.join(REPO, "frontend", "out"),
                "MANAGER_REPO_DIR": BACKEND_REPO,
                "LLM_MANAGER_CONFIG_DIR": CONFIG_DIR,
            }
        )
        env.update(env_extra)
        self.log = open(os.devnull, "w")
        self.p = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.p.poll() is not None:
                pytest.fail(f"shell exited early (rc={self.p.returncode})")
            try:
                if requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1).ok:
                    return
            except Exception:
                time.sleep(0.15)
        self.stop()
        pytest.fail("shell did not come up on its port")

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.p.kill()
        self.log.close()


@pytest.fixture(scope="module")
def shell():
    s = Shell()
    yield s
    s.stop()


@pytest.mark.parametrize("path", PATHS)
def test_shell_answer_matches_backend_json(shell, path):
    got = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=5)
    want = requests.get(f"{BACKEND}{path}", timeout=5)
    assert got.status_code == want.status_code, path
    assert got.headers.get("content-type", "").startswith("application/json"), path
    # Parse before comparing: key order is not the contract, the data is.
    assert got.json() == want.json(), path


def test_rust_leg_actually_answers_live_config(shell):
    """Guard against a silent fallthrough: the migrated GET must be served by
    the shell, and it must name the same card set the backend sees."""
    info = requests.get(f"http://127.0.0.1:{shell.port}/.shell/info", timeout=5).json()
    assert "GET /api/card-order" in info["answered_by_rust"]
    order = requests.get(f"http://127.0.0.1:{shell.port}/api/card-order", timeout=5).json()
    assert set(order) == {"order"} and set(order["order"]) == {"left", "right"}, order


def test_write_methods_relay_with_the_stamps_on_migrated_paths():
    """A write the shell does NOT answer still relays with its stamps intact.

    This used to use POST /api/card-order. In Phase E.1 the shell answers that
    one itself (tests/test_shell_parity_card_chat_write.py), which is exactly
    what the old docstring said it must not do -- writing the live sidebar
    order from a test. It then rode on POST /api/settings until Phase E.3, when
    the shell took that one too (tests/test_shell_parity_settings_write.py),
    and then on POST /api/phone-access until J.2 took that one
    (tests/test_shell_parity_phase_j2.py) and the stub was answering the shell's
    /api/authorize gate probe with its own 418, which the shell correctly reads
    as "the gate refused this caller" (the stub now answers that probe the way
    app.py does). So the relay leg is proven on POST /api/alerts/raise: its
    sibling GET is the shell's, the raise is still app.py's -- deliberately,
    since alert delivery and its cooldown live in the backend and this is the
    bell the shell itself rings -- and the stub sees the original method and
    path plus the X-Manager-Proxy stamp and the socket-peer stamp."""
    stub = StubBackend()
    s = Shell(backend=stub.origin, require_live_backend=False)
    try:
        r = requests.post(
            f"http://127.0.0.1:{s.port}/api/alerts/raise",
            json={},
            timeout=5,
        )
        assert r.status_code == 418, r.status_code
        echo = r.json()
        assert echo["method"] == "POST" and echo["path"] == "/api/alerts/raise", echo
        assert echo["proxy"] == "1", echo  # X-Manager-Proxy stamp survived
        assert echo["remote"], echo  # socket-peer stamp was attached
    finally:
        s.stop()
        stub.stop()


def test_missing_config_dir_relays_instead_of_guessing():
    """The Phase D safety rule: with no config tree in its env the shell must
    hand the GET to the backend rather than answer {'left': [], 'right': []}
    from a directory it invented — the failure mode of a misconfigured unit."""
    stub = StubBackend()
    s = Shell(
        backend=stub.origin,
        require_live_backend=False,
        LLM_MANAGER_CONFIG_DIR="",
        MANAGER_REPO_DIR="",
    )
    try:
        for path in ("/api/card-order", "/api/chat-order", "/api/manager/version",
                 "/api/settings", "/api/updater/mode", "/api/backups"):
            r = requests.get(f"http://127.0.0.1:{s.port}{path}", timeout=5)
            assert r.status_code == 418, (path, r.status_code, r.text[:120])
            assert r.json()["stub"] is True, path
    finally:
        s.stop()
        stub.stop()


def test_trailing_slash_still_redirects_on_migrated_paths(shell):
    """The 308 middleware has to win before the migrated GETs, exactly as it
    did under Next for /api/peers/."""
    r = requests.get(
        f"http://127.0.0.1:{shell.port}/api/card-order/",
        timeout=5,
        allow_redirects=False,
    )
    assert r.status_code == 308, r.status_code
    assert r.headers["location"] == "/api/card-order", r.headers.get("location")
    assert (r.text or "").strip() == "", r.text

def test_migrated_gets_survive_a_dead_backend():
    """Hard proof the Rust leg is really answering: with BACKEND_ORIGIN
    pointing at a port nobody owns, the migrated GETs still return the live
    config's JSON while a still-pure-relay route fails.

    The dead-proof route used to be /api/services. Since D.8 the shell answers
    that one itself (200, the same shape the backend gives) precisely so the
    cards keep rendering, so it proves the opposite of what it used to.
    /api/peers is a
    route with no shell answer of any kind: not answered from config, not
    probed from the machine, not on the D.10 replay allowlist -- with nobody
    listening upstream it can only be a 5xx."""
    s = Shell(backend=f"http://127.0.0.1:{free_port()}", require_live_backend=False)
    try:
        for path in ("/api/card-order", "/api/chat-order", "/api/settings",
                     "/api/updater/mode", "/api/backups"):
            got = requests.get(f"http://127.0.0.1:{s.port}{path}", timeout=5)
            want = requests.get(f"{BACKEND}{path}", timeout=5)
            assert got.status_code == 200, (path, got.status_code, got.text[:120])
            assert got.json() == want.json(), path
        rel = requests.get(f"http://127.0.0.1:{s.port}/api/peers", timeout=5)
        assert rel.status_code >= 500, rel.status_code  # proof the backend is dead
    finally:
        s.stop()
