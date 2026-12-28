"""Phase D.4 parity: GET /api/service/<key>/logs answered by the shell.

Two independent proofs, because this route is read by a polling UI and the cost
of a subtle difference is a log panel that lies:

A. SEMANTICS against a throwaway tree. A temp config dir holds a services.json
   whose cards point at log files this test wrote, the shell runs on a
   throwaway port with a stub backend behind it, and the answer is compared to
   the Python it mirrors (`loaders.base.tail_file` + app.py:get_logs' envelope)
   run in-process. This is the test that catches a wrong line boundary, a
   forward read, or a missing `?lines` clamp.

B. BYTE EQUALITY against the live backend for the real cards on this box, with
   the shell pointed at the real config tree on a throwaway port. Guarded: if a
   service appends between the two fetches the sizes differ and the case is
   skipped rather than flaked.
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
REAL_CONFIG_DIR = os.environ.get(
    "PARITY_CONFIG_DIR", os.path.expanduser("~/.local/share/llm-manager/config")
)

import sys

sys.path.insert(0, REPO)
from loaders.base import tail_file  # noqa: E402  the oracle itself


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _StubHandler(BaseHTTPRequestHandler):
    """Records what the shell forwarded; answers with something the shell never
    produces, so a relay is unmistakable."""

    def _answer(self):
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        if self.path == "/api/authorize":
            # D.13: the shell probes the gate before answering locally. The
            # stub models a backend WHOSE GATE ALLOWS — answering 200 without
            # recording keeps "the backend was not consulted" assertions
            # meaningful (the probe never supplies the response body).
            body = json.dumps({"success": True}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.server.seen.append({"method": self.command, "path": self.path})
        body = json.dumps({"stub": True, "path": self.path}).encode()
        self.send_response(418)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, *a):
        pass


class StubBackend:
    def __init__(self):
        self.httpd = HTTPServer(("127.0.0.1", free_port()), _StubHandler)
        self.httpd.seen = []
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def seen(self):
        """What the shell forwarded (the inner HTTPServer keeps the list)."""
        return self.httpd.seen

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class Shell:
    """`manager shell` on a throwaway port (same wiring as the D.1 tests)."""

    def __init__(self, backend_url: str, config_dir: str, extra_env=None, drop_env=()):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        env = dict(
            os.environ,
            SHELL_PORT=str(self.port),
            SHELL_HOST="127.0.0.1",
            BACKEND_ORIGIN=backend_url,
            STATIC_DIR=os.path.join(REPO, "frontend", "out"),
            MANAGER_REPO_DIR=REPO,
            LLM_MANAGER_CONFIG_DIR=config_dir,
        )
        for key in drop_env:
            env.pop(key, None)
        env.update(extra_env or {})
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
        )

    def __enter__(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                pytest.fail(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(f"{self.base}/.shell/info", timeout=1).ok:
                    return self
            except requests.RequestException:
                time.sleep(0.15)
        self.__exit__()
        pytest.fail("shell did not come up on its port")

    def __exit__(self, *exc):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def home_env(path):
    """The environment variable this OS's path module actually consults.

    posixpath.expanduser reads HOME (then falls back to pwd); ntpath.expanduser
    reads USERPROFILE, then HOMEDRIVE+HOMEPATH, and NEVER HOME. Overriding the
    wrong key on a Windows runner puts the shell and the Python oracle in two
    different homes, and every ~-based assertion then fails for a reason that has
    nothing to do with the route under test.
    """
    return {"USERPROFILE": str(path)} if os.name == "nt" else {"HOME": str(path)}


def envelope(payload) -> bytes:  # dict OR list — Flask jsonify's either
    """The exact bytes Flask's `jsonify` sends for this payload: compact
    separators, sorted keys, ensure_ascii, trailing newline. The shell is
    compared against THAT, not against a parsed-JSON equality, because a
    one-byte difference is invisible to the browser and is exactly what a
    cut-over would have to chase later."""
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """Throwaway config tree + log files, with paths the shell can read."""
    root = tmp_path_factory.mktemp("logs-tree")
    cfg = root / "config"
    cfg.mkdir()
    log = root / "big.log"
    log.write_text("".join(f"line {i:04d}\n" for i in range(1, 401)))
    crlf = root / "crlf.log"
    crlf.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    prog = root / "progress.log"
    prog.write_bytes(b"boot\n50%\r75%\r100%\n")
    uni = root / "unicode.log"
    # ensure_ascii is part of jsonify's bytes: a log with non-ASCII must come
    # back as \uXXXX escapes, not raw UTF-8, or the two servers differ in bytes.
    # encoding is explicit on purpose: Path.write_text() without it uses the
    # LOCALE codec, which on Windows is cp1252 and dies on '中' before the test
    # even starts. The fixture must be UTF-8 bytes on disk — that is the whole
    # point of the case (the shell and app.py both read bytes and re-encode with
    # ensure_ascii, so the two servers must be fed the same bytes).
    uni.write_text("café 中 — ok\n🙂 emoji\n", encoding="utf-8")
    services = {
        "tailcard": {"name": "Tail", "log_file": str(log)},
        "crlfcard": {"name": "CRLF", "log_file": str(crlf)},
        "progcard": {"name": "Progress", "log_file": str(prog)},
        "unicard": {"name": "Unicode", "log_file": str(uni)},
        "nolog": {"name": "NoLog", "loader": "vllm", "log_file": str(root / "gone.log")},
    }
    (cfg / "services.json").write_text(json.dumps(services), encoding="utf-8")
    return {"root": root, "cfg": str(cfg), "services": services, "log": str(log)}


@pytest.mark.parametrize(
    "key,query",
    [
        ("tailcard", ""),
        ("tailcard", "?lines=1"),
        ("tailcard", "?lines=3"),
        ("tailcard", "?lines=200"),
        ("tailcard", "?lines=0"),
        ("tailcard", "?lines=-4"),
        ("tailcard", "?lines=notanumber"),
        ("crlfcard", "?lines=2"),
        ("crlfcard", "?lines=50"),
        ("progcard", "?lines=1"),
        ("progcard", "?lines=5"),
        ("unicard", ""),
        ("unicard", "?lines=1"),
        ("unicard", "?lines=2"),
    ],
)
def test_shell_tail_equals_the_python_oracle(tree, key, query):
    """Every byte the log panel shows, compared to loaders/base.py:tail_file."""
    with StubBackend() as stub, Shell(stub.url, tree["cfg"]) as sh:
        r = requests.get(f"{sh.base}/api/service/{key}/logs{query}", timeout=5)
        assert r.status_code == 200, r.text
        assert r.headers.get("content-type", "").startswith("application/json")
        lines = 100
        if "lines=" in query:
            raw = query.split("=", 1)[1]
            try:
                lines = int(raw)
            except ValueError:
                lines = 100
        want = {
            "success": True,
            "logs": tail_file(tree["services"][key]["log_file"], lines),
        }
        # bytes, not parsed equality: key order, \uXXXX escaping and Flask's
        # trailing newline are part of the answer.
        assert r.content == envelope(want), f"{key}{query}"
        assert not stub.httpd.seen, "answered locally; the backend was not consulted"


def test_card_without_a_readable_log_is_a_200_not_a_404(tree):
    with StubBackend() as stub, Shell(stub.url, tree["cfg"]) as sh:
        r = requests.get(f"{sh.base}/api/service/nolog/logs", timeout=5)
        assert r.status_code == 200, r.text
        assert r.content == envelope(
            {"success": False, "message": "Log file does not exist"}
        )
        assert not stub.httpd.seen


def test_unknown_card_is_a_404(tree):
    with StubBackend() as stub, Shell(stub.url, tree["cfg"]) as sh:
        r = requests.get(f"{sh.base}/api/service/nope-not-here/logs", timeout=5)
        assert r.status_code == 404, r.text
        assert r.content == envelope(
            {"success": False, "message": "Service not found"}
        )
        assert not stub.httpd.seen


def test_unusable_card_table_relays_instead_of_anserving_404(tmp_path):
    """The Phase D rule, checked on the route where a wrong guess is worst:
    a missing or torn services.json must NOT become 'Service not found'."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    for broken in (None, "{ trunca", "[]"):
        if broken is None:
            if (cfg / "services.json").exists():
                (cfg / "services.json").unlink()
        else:
            (cfg / "services.json").write_text(broken)
        with StubBackend() as stub, Shell(stub.url, str(cfg)) as sh:
            r = requests.get(f"{sh.base}/api/service/anything/logs", timeout=5)
            assert r.status_code == 418, r.text
            assert stub.httpd.seen, "the shell answered out of a tree that has no cards"


def test_only_get_is_answered_locally(tree):
    """The card's log is written by the backend's subprocess; the shell must
    stay a reader. POST to the same path relays, exactly like /api/settings."""
    with StubBackend() as stub, Shell(stub.url, tree["cfg"]) as sh:
        r = requests.post(f"{sh.base}/api/service/tailcard/logs", json={}, timeout=5)
        assert r.status_code == 418, r.text
        assert stub.httpd.seen[-1]["method"] == "POST"


def test_live_backend_byte_equality_for_real_cards():
    """Same tree, same cards, two servers: the dashboard's backend (:9000) and
    a throwaway shell. Skips when this box has no live backend.

    /api/services returns the card table as an object keyed by card key, and
    `log_file` in it is null — the path is resolved per request by
    _resolve_log_file — so there is nothing to stat. Instead each card is
    bracketed by two backend reads: if the backend's own two answers disagree
    the log is live and the card is set aside rather than allowed to flake.
    """
    if not os.path.isdir(REAL_CONFIG_DIR):
        pytest.skip(f"no config tree at {REAL_CONFIG_DIR}")
    try:
        table = requests.get(f"{BACKEND}/api/services", timeout=3).json()
    except Exception:
        pytest.skip(f"backend not answering at {BACKEND}")
    if not isinstance(table, dict) or not table:
        pytest.skip("backend has no cards to compare")
    checked = skipped_live = 0
    with Shell(BACKEND, REAL_CONFIG_DIR) as sh:
        for key in sorted(table)[:12]:
            url = f"/api/service/{key}/logs"
            theirs_first = requests.get(f"{BACKEND}{url}", timeout=10)
            mine = requests.get(f"{sh.base}{url}?lines=200", timeout=10)
            theirs = requests.get(f"{BACKEND}{url}?lines=200", timeout=10)
            assert mine.status_code == theirs.status_code, key
            if theirs_first.status_code != theirs.status_code:
                skipped_live += 1
                continue
            if theirs_first.status_code == 200:
                try:
                    live = theirs_first.json() != theirs.json()
                except ValueError:
                    live = True
                if live:
                    skipped_live += 1  # the log moved between reads
                    continue
            a, b = mine.headers.get("content-type"), theirs.headers.get("content-type")
            assert a and b and a.split(";")[0] == b.split(";")[0], key
            assert mine.content == theirs.content, f"{key}: tail bytes differ"
            checked += 1
    # A non-empty card table has to produce at least one fully byte-compared
    # answer; "everything was set aside as live" would hide a broken shell.
    assert checked, f"nothing compared (cards={len(table)}, set-aside={skipped_live})"
