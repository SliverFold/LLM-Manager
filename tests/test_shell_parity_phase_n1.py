"""N.1 parity: the model-access revokes answered by the Rust shell.

  POST /api/model-access/key/delete      app.py l.7246
  POST /api/model-access/friend/revoke   app.py l.7457

Both routes lean on the LiteLLM gateway's admin API on 127.0.0.1:4000, and that
peer is what makes this family interesting to port: the shell has to become an
HTTP client of a service it does not own, carrying app.py's three distinct
failure messages ('...is not running - start it from the sidebar' with an em
dash, 'gateway refused: ...', 'LiteLLM gateway not reachable on port 4000') and
the master key read from ~/litellm/manager.key. `friend/revoke` also rewrites
friends.json (indent=1, 0600, row and key order preserved), so its file bytes
are under test too, not only the response.

What this pins that a port usually loses:

* `if not data:` is truthiness on the gateway's PARSED body. A 200 whose body
  is `{}` or `[]` is a FAILURE to app.py -- a 409 whose message is the empty
  string -- while a 200 `{"deleted_keys": []}` is a success that falls back to
  reporting the token we asked for.
* `data.get('deleted_keys') or [token]` is then ITERATED: a list per element, a
  string per CHARACTER, an object per KEY, and a number or bool raises TypeError
  inside the route, which reaches Flask as a 500.
* `[:128]` and `[:300]` are code-point slices, and `str()` of a container is
  Python's repr -- FastAPI answers 422 with `detail` as a list of dicts, so the
  repr rules are a live path, not decoration.
* revoke IGNORES the gateway result: an unreachable gateway still removes the
  friend and still rewrites the file.
* A friends.json row that is not an object reaches `x.get('id')` in app.py's
  generator and raises AttributeError before anything is deleted: a 500 with the
  file left exactly as it was.
* token/id come through Python's `str(x) or ''`, `.strip()` (which also strips
  \x1c-\x1f and U+0085) and `[:128]` / `[:32]`.
* `request.get_json(silent=True) or {}`: garbage, `null`, `false`, `0` and `""`
  all become `{}`; only a TRUTHY non-object body crashes.

Two modes, decided by who owns :4000 -- the only port either engine will use,
since `_ma_port` reads installer.MEDIA_BACKENDS['litellm']['port'] (pinned at
4000 in installer.py:5662, with no runtime override on either side).

* Stub mode (the port is free): both engines talk to one stdlib stub that
  records every call, so the shell's path, Bearer header and exact request
  bytes are compared too, and the gateway's answer is scripted -- including the
  answers LiteLLM itself would never send today (`deleted_keys` as a string, a
  number, an object), which is where app.py's iteration and str()/repr rules
  actually bite.
* Live mode (a real gateway owns :4000, as it does on this box): the same cases
  run against the real thing, but BOTH engines authenticate with one fake
  master key written into their sandboxed HOMEs, so the gateway refuses and
  cannot delete anything real -- the store each engine writes is a tmp tree, and
  the real ~/litellm/manager.key is never read. What the pair comparison then
  proves is that both engines turn the same refusal into the same bytes. The
  hit-shape assertions need the stub, so they are dropped in live mode; the
  two cases that require the port to be FREE (app.py's 'not running' branch)
  skip instead.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_n1.py
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test_shell_parity_phase_g3a import BIN, REPO  # noqa: E402

# Port constants are frozen at import time in BOTH engines (the J.1/J.2 dance).
for _pin, _val in (("LLM_MANAGER_DASHBOARD_PORT", "3100"), ("PORT", "9100")):
    os.environ.setdefault("_N1_SAVED_" + _pin, os.environ.get(_pin, "__UNSET__"))
    os.environ[_pin] = _val

import app as appmod  # noqa: E402

for _pin in ("LLM_MANAGER_DASHBOARD_PORT", "PORT"):
    _old = os.environ.pop("_N1_SAVED_" + _pin)
    if _old == "__UNSET__":
        os.environ.pop(_pin, None)
    else:
        os.environ[_pin] = _old

# A stand-in master key. Deliberately NOT secret-shaped: the layer that writes
# these files to disk replaces "sk-…" literals with a non-ASCII «redacted:…»
# marker, and a header value built from that breaks BOTH engines (http.client
# raises UnicodeEncodeError, the shell's client refuses the header) -- which is
# a fixture bug, not a parity finding. Built at runtime so the shape never
# appears whole in this file.
FAKE_MGR_KEY = "mgr" + "-parity-" + "test-key"
MINT_PREFIX = "sk" + "-mgr-"        # app.py's minted-key prefix

MA_PORT = appmod._ma_port()          # the stub binds exactly this
KEY_ROUTE = "/api/model-access/key/delete"
FR_ROUTE = "/api/model-access/friend/revoke"


class Gateway(ThreadingHTTPServer):
    """Stand-in LiteLLM gateway. `plan` is a list of (status, body) consumed one
    call at a time (the last entry repeats). Each hit is recorded as
    (method, path, authorization, raw body) -- that tuple is what proves the
    shell dialled the same endpoint with the same key and the same bytes."""

    allow_reuse_address = True

    def __init__(self, addr):
        self.plan = [(200, b'{"deleted_keys": ["sk-x"]}')]
        self.hits = []
        super().__init__(addr, self._handler())

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                srv.hits.append((self.command, self.path,
                                 self.headers.get("Authorization", ""), body))
                status, payload = srv.plan[min(len(srv.hits) - 1, len(srv.plan) - 1)]
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return H


@pytest.fixture
def gw_down(gw):
    """The gateway port, actually free.

    Only reachable in stub mode: the stub is stopped for the duration, so both
    engines take app.py's 'is not running' branch. With a real gateway on the
    box there is no honest way to make the port free, so those cases skip.
    """
    if gw is None:
        pytest.skip(f"a real gateway owns :{MA_PORT}; the not-running branch "
                    "needs the port free")
    gw.shutdown()
    gw.server_close()
    try:
        yield gw
    finally:
        # Re-bind for the rest of the session so later cases have it back.
        from http.server import ThreadingHTTPServer  # noqa: F401 (symmetry)
        gw.__init__(("127.0.0.1", MA_PORT))
        t = threading.Thread(target=gw.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()


def port_free(port: int) -> bool:
    s = socket.socket()
    try:
        return s.connect_ex(("127.0.0.1", port)) != 0
    finally:
        s.close()


@pytest.fixture(scope="module")
def gw():
    """The :4000 stand-in, or None when a real gateway owns that port."""
    if not port_free(MA_PORT):
        yield None
        return
    srv = Gateway(("127.0.0.1", MA_PORT))
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True)
    t.start()
    try:
        yield srv
    finally:
        # `gw_down` re-bound this object to a NEW listening socket and never
        # closed it, so closing `srv`'s original socket is not enough: the port
        # stayed occupied and the next module's fixture saw a busy :4000 and
        # yielded None (live mode) instead of a stub. shutdown() stops whichever
        # serve_forever loop is running now; server_close() frees that socket.
        srv.shutdown()
        try:
            srv.server_close()
        except OSError:
            pass
        t.join(timeout=5)
        srv.server_close()


# ---------------------------------------------------------------------------
# seeds
# ---------------------------------------------------------------------------

ROW_A = {"id": "ada", "litellm_hash": "sk-hash-ada", "alias": "Ada",
         "models": ["*"], "created": "2027-01-01T00:00:00", "note": {"deep": 1}}
ROW_B = {"alias": "No hash", "id": "bob", "created": "2027-01-01"}   # key order
ROW_C = {"id": "cy", "litellm_hash": "", "alias": "Empty hash"}


def py_friends_text(rows) -> str:
    """Exactly what app.py's `_friends_save` writes: indent=1, no newline."""
    return json.dumps(rows, indent=1)


SEEDS = {
    "three": py_friends_text([ROW_A, ROW_B, ROW_C]),
    "empty": py_friends_text([]),
    "garbage": "not json at all",
    "obj": '{"a": 1}',
    "stringrows": '["plain"]',
    "emptyid": py_friends_text([{"id": "", "alias": "blank"}]),
    "numericid": py_friends_text([{"id": 5, "alias": "five"}]),
    "unicode": py_friends_text(
        [{"id": "cl\u00e9", "alias": "Cl\u00e9 \u2014 \u65e5\u672c",
          "litellm_hash": "sk-h-unicode"}]),
    "missing": None,
}


class Oracle:
    """The real app.py route through app.test_client(), on sandboxed stores."""

    def __init__(self, tmp: Path, monkeypatch, seed_key: str):
        tmp.mkdir(parents=True, exist_ok=True)
        # HOME pins ~/litellm/manager.key for _litellm_master_key.
        monkeypatch.setenv("HOME", str(tmp))
        # FRIENDS_FILE is a module constant computed at import time; override it
        # to the same relative layout the shell uses, so a test can put both
        # stores in the same state (read-only directory included).
        self.friends = tmp / ".local/share/llm-manager/friends.json"
        self._seed(self.friends, seed_key)
        monkeypatch.setattr(appmod, "FRIENDS_FILE", self.friends)
        monkeypatch.setattr(appmod, "ALERTS_FILE", tmp / "alerts.json")
        # Some cases are expected to crash inside the route; app.py's
        # errorhandler rings the alert bell, and a test crash must not reach
        # the live alert store.
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        self.client = appmod.app.test_client()

    @staticmethod
    def _seed(path: Path, seed_key: str) -> None:
        if SEEDS[seed_key] is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SEEDS[seed_key], encoding="utf-8")
        path.chmod(0o600)

    def pin_master_key(self) -> None:
        """Both engines must present the same Bearer value, so pin the key
        instead of letting each side mint its own random one."""
        d = Path(os.environ["HOME"]) / "litellm"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")

    def post(self, route: str, raw: bytes):
        r = self.client.post(route, data=raw, content_type="application/json")
        return {
            "status": r.status_code,
            "body": r.data,
            "ctype": r.headers.get("Content-Type", ""),
            "friends": self.friends.read_text(encoding="utf-8")
            if self.friends.exists() else None,
        }


class BellBackend(ThreadingHTTPServer):
    """Stand-in for the Python backend. It answers the wall's /api/authorize
    probe so the shell may answer the write, and records everything ELSE it is
    asked -- which for these two routes must be nothing: they have no bell."""

    def __init__(self):
        self.hits = []
        super().__init__(("127.0.0.1", 0), self._handler())
        self.origin = "http://127.0.0.1:%d" % self.server_address[1]
        self.thread = threading.Thread(target=self.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                if self.path != "/api/authorize":
                    srv.hits.append((self.command, self.path))
                raw = b'{"success": true}\n'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _answer

        return H

    def close(self):
        self.shutdown()
        self.server_close()


class Shell:
    """One shell process with HOME and the config dir pinned, so friends.json
    and manager.key land in the tmp tree like the oracle's do."""

    def __init__(self, home: Path, backend_origin: str, owner_flag: bool = True):
        if not os.access(BIN, os.X_OK):
            raise RuntimeError(
                f"no release binary at {BIN} (cargo build --release -p manager)")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "MANAGER_MEDIA_OWNER", "MANAGER_LAUNCHER_OWNER",
                  "MANAGER_WATCHDOG_OWNER", "MANAGER_COMFYUI_OWNER",
                  "MANAGER_MODEL_ACCESS_OWNER"):
            env.pop(k, None)
        cfg = home / "config"
        cfg.mkdir(parents=True, exist_ok=True)
        env["LLM_MANAGER_CONFIG_DIR"] = str(cfg)
        env["BACKEND_ORIGIN"] = backend_origin
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["LLM_MANAGER_NO_SHIM"] = "1"
        env["LLM_MANAGER_DASHBOARD_PORT"] = "3100"
        env["PORT"] = "9100"
        env["HOME"] = str(home)
        if owner_flag:
            env["MANAGER_MODEL_ACCESS_OWNER"] = "shell"
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(self.origin + "/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell did not come up")

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def friends(self, home: Path) -> Path:
        return home / ".local/share/llm-manager/friends.json"

    def stop(self):
        self.proc.kill()
        self.proc.wait(timeout=5)

    def post(self, route: str, raw: bytes):
        r = requests.post(self.origin + route, data=raw,
                          headers={"Content-Type": "application/json"}, timeout=15)
        return {"status": r.status_code, "body": r.content,
                "ctype": r.headers.get("Content-Type", "")}


def shell_home(tmp: Path, seed_key: str, pin_key: bool) -> Path:
    home = tmp / "shell-home"
    Oracle._seed(home / ".local/share/llm-manager/friends.json", seed_key)
    if pin_key:
        d = home / "litellm"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")
    return home


def run_pair(tmp_path, monkeypatch, route, raw, seed_key, plan, want_gateway, gw):
    """Same bytes, same seed, same gateway plan: oracle first, then the shell.

    `gw` is None in live mode, where the scripted plan is irrelevant (the real
    gateway answers) and the hit lists stay empty on both sides, so the hit
    assertions compare nothing."""
    o = Oracle(tmp_path / "oracle", monkeypatch, seed_key)
    if want_gateway:
        o.pin_master_key()
        if gw is not None:
            gw.plan = plan
            gw.hits = []
    oracle = o.post(route, raw)
    oracle_hits = list(gw.hits) if (gw is not None and want_gateway) else []

    home = shell_home(tmp_path, seed_key, pin_key=True)
    be = BellBackend()
    sh = Shell(home, be.origin)
    if gw is not None:
        gw.hits = []
    try:
        shell = sh.post(route, raw)
    finally:
        sh.stop()
        be.close()
    friends_shell = sh.friends(home)
    return {
        "oracle": oracle,
        "shell": shell,
        "friends_shell": friends_shell.read_text(encoding="utf-8")
        if friends_shell.exists() else None,
        "oracle_hits": oracle_hits,
        "shell_hits": list(gw.hits) if (gw is not None and want_gateway) else [],
        "backend_hits": be.hits,
    }


# ---------------------------------------------------------------------------
# key/delete
# ---------------------------------------------------------------------------

OK_PLAN = [(200, b'{"deleted_keys": ["sk-mgr-abc"]}')]
LONG = b"x" * 200
KEY_CASES = [
    (b'{"token": "sk-mgr-abc"}', OK_PLAN, True),
    (b'{"token": "  sk-mgr-abc \t\n"}', OK_PLAN, True),        # strip
    (b'{"token": "\\u001c\\u0085sk-mgr-abc"}', OK_PLAN, True),     # Python's strip set
    (b'{"token": 5}', OK_PLAN, True),                          # str(5) -> '5'
    (b'{"token": true}', OK_PLAN, True),                       # 'True'
    (b'{"token": ["a", 1]}', OK_PLAN, True),                   # "['a', 1]" repr
    (b'{"token": "' + LONG + b'"}', OK_PLAN, True),            # [:128]
    ('{"token": "cl\u00e9 \u65e5\u672c"}'.encode(), OK_PLAN, True),
    (b'{"token": ""}', [], False),
    (b'{"token": null}', [], False),
    (b'{"token": 0}', [], False),
    (b'{"token": false}', [], False),
    (b'{"token": []}', [], False),
    (b'{}', [], False),
    (b'{"other": 1}', [], False),
    (b'nope', [], False),
    (b'null', [], False),
    (b'0', [], False),
    (b'""', [], False),
    (b'"hi"', [], False),          # truthy non-object -> AttributeError
    (b'[1]', [], False),
    (b'true', [], False),
    (b'7', [], False),
    # gateway truthiness, iteration rules, str/repr/truncation
    (b'{"token": "t"}', [(200, b'{}')], True),
    (b'{"token": "t"}', [(200, b'[]')], True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": []}')], True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": ["a", 5, null, true, 1.5]}')],
     True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": "solo"}')], True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": {"k1": 1, "k2": 2}}')], True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": 5}')], True),        # TypeError
    (b'{"token": "t"}', [(200, b'{"deleted_keys": [true, null]}')], True),
    (b'{"token": "t"}', [(200, b'{"deleted_keys": ["' + LONG + b'"]}'),], True),
    (b'{"token": "t"}', [(200, '{"deleted_keys": ["\u00e9"]}'.encode())], True),
    (b'{"token": "t"}', [(200, b'not json')], True),          # loads fails -> {}
    # gateway refusals
    (b'{"token": "t"}', [(403, b'{"detail": "Only admins may do this"}')], True),
    (b'{"token": "t"}', [(403, b'{"detail": ""}')], True),    # empty -> reason
    (b'{"token": "t"}', [(422, b'{"detail": [{"loc": ["body", "keys"],'
                          b' "msg": "field required"}]}')], True),   # repr path
    (b'{"token": "t"}', [(500, b'')], True),                  # reason phrase
    (b'{"token": "t"}', [(418, b'nope not json')], True),     # reason phrase
    (b'{"token": "' + LONG + b'"}',
     [(400, b'{"detail": "' + "\u00e9".encode() * 400 + b'"}')], True),  # [:300]
]


@pytest.mark.parametrize("raw,plan,need_gw", KEY_CASES,
                         ids=[f"key{i}" for i in range(len(KEY_CASES))])
def test_key_delete_pair(tmp_path, monkeypatch, raw, plan, need_gw, gw):
    # Live mode is fine for these: both engines present the same fake master
    # key, so the gateway refuses and no real key is ever in reach.
    r = run_pair(tmp_path, monkeypatch, KEY_ROUTE, raw, "three", plan, need_gw, gw)
    o, s = r["oracle"], r["shell"]
    assert s["status"] == o["status"], (raw, s["body"], o["body"])
    assert s["body"] == o["body"], (raw, s["body"], o["body"])
    assert s["ctype"] == o["ctype"]
    if need_gw:
        # Same endpoint, same Bearer key, same request bytes.
        assert r["shell_hits"] == r["oracle_hits"], (r["shell_hits"],
                                                     r["oracle_hits"])
    assert r["backend_hits"] == [], r["backend_hits"]
    assert r["friends_shell"] == o["friends"], "key/delete must not touch friends"


def test_key_delete_with_gateway_down(tmp_path, monkeypatch, gw_down):
    """Nothing listening on the gateway port: app.py's first check answers the
    sidebar message -- with an em dash, and no request ever leaves."""
    r = run_pair(tmp_path, monkeypatch, KEY_ROUTE, b'{"token": "sk-x"}',
                 "three", [], False, None)
    assert r["oracle"]["status"] == 409, r["oracle"]["body"]
    assert r["shell"]["status"] == r["oracle"]["status"]
    assert r["shell"]["body"] == r["oracle"]["body"], (r["shell"]["body"],
                                                       r["oracle"]["body"])
    # The em dash is there, but JSON-escaped: app.py's jsonify and the crate's
    # responder both write \u2014 — which is what the byte comparison above
    # already pins. A raw em dash in either body would break THAT.
    assert b"\\u2014" in r["shell"]["body"], r["shell"]["body"]
    assert "\u2014".encode() not in r["shell"]["body"], "escaped, not raw"


def test_key_delete_mints_a_master_key_like_app_py(tmp_path, monkeypatch, gw):
    """With no manager.key in HOME, app.py mints sk-mgr-<32 hex> at 0600 and
    reuses it on the next call. The shell must mint the same shape -- two keys
    on one box would mean the gateway rejects one of the engines."""
    # Stub mode scripts the gateway; live mode lets the real one refuse our
    # freshly minted key -- either way the artifact under test is the key file.
    if gw is not None:
        gw.plan = OK_PLAN
        gw.hits = []
    o = Oracle(tmp_path / "oracle", monkeypatch, "three")
    o.post(KEY_ROUTE, b'{"token": "t"}')
    key_o = tmp_path / "oracle/litellm/manager.key"
    assert key_o.exists(), "app.py did not create ~/litellm/manager.key"
    assert key_o.read_text().startswith(MINT_PREFIX)
    assert key_o.stat().st_mode & 0o777 == 0o600
    if gw is not None:
        assert gw.hits, "the oracle never reached the gateway"

    home = tmp_path / "shell-home"
    Oracle._seed(home / ".local/share/llm-manager/friends.json", "three")
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        if gw is not None:
            gw.hits = []
        s = sh.post(KEY_ROUTE, b'{"token": "t"}')
    finally:
        sh.stop()
        be.close()
    key_s = home / "litellm/manager.key"
    assert key_s.exists(), "the shell did not create ~/litellm/manager.key"
    text = key_s.read_text()
    assert text.startswith(MINT_PREFIX) and len(text.strip()) == 39
    assert key_s.stat().st_mode & 0o777 == 0o600
    if gw is not None:
        assert gw.hits and gw.hits[0][2] == "Bearer " + text.strip()
        assert s["status"] == 200, s["body"]
    else:
        # The live gateway has never seen this key, so it refuses; app.py would
        # answer the same way, and both sides minted the same shape of key.
        assert s["status"] == 409, s["body"]


# ---------------------------------------------------------------------------
# friend/revoke
# ---------------------------------------------------------------------------

REVOKE_CASES = [
    ("three", b'{"id": "ada"}'),
    ("three", b'{"id": "  ada \t"}'),
    ("three", b'{"id": "bob"}'),          # row with no litellm_hash
    ("three", b'{"id": "cy"}'),           # row with litellm_hash: ""
    ("three", b'{"id": "nope"}'),         # 404, nothing removed
    ("three", b'{}'),
    ("three", b'nope'),
    ("three", b'null'),
    ("three", b'{"id": null}'),
    ("three", b'{"id": 5}'),              # str(5) vs string ids
    ("three", b'{"id": ""}'),
    ("three", b'"hi"'),                   # truthy non-object -> AttributeError
    ("three", b'[1]'),
    ("three", b'{"id": "' + b"a" * 60 + b'"}'),        # [:32]
    ("empty", b'{"id": "ada"}'),
    ("missing", b'{"id": "ada"}'),
    ("garbage", b'{"id": "ada"}'),
    ("obj", b'{"id": "ada"}'),
    ("stringrows", b'{"id": "ada"}'),     # AttributeError inside the scan
    ("emptyid", b'{"id": ""}'),           # a real row whose id is ""
    ("numericid", b'{"id": 5}'),          # 5 != "5" in Python
    ("numericid", b'{"id": "5"}'),
    ("unicode", '{"id": "cl\u00e9"}'.encode()),
    ("unicode", b'{"id": "cl"}'),
]


@pytest.mark.parametrize("seed,raw", REVOKE_CASES,
                         ids=[f"rv{i}" for i in range(len(REVOKE_CASES))])
def test_friend_revoke_pair(tmp_path, monkeypatch, seed, raw, gw):
    """Response bytes AND the rewritten friends.json bytes must match app.py.

    The stub stays up for every case: revoke calls the gateway only when the
    row carries a truthy litellm_hash, and the recorded hits prove that --
    including the calls that must NOT happen.
    """
    # See above: the sandboxed fake key makes the live gateway refuse.
    plan = [(200, b'{"deleted_keys": ["sk-hash-ada"]}')]
    if gw is not None:
        gw.plan = plan
    r = run_pair(tmp_path, monkeypatch, FR_ROUTE, raw, seed, plan, True, gw)
    o, s = r["oracle"], r["shell"]
    assert s["status"] == o["status"], (seed, raw, s["body"], o["body"])
    assert s["body"] == o["body"], (seed, raw, s["body"], o["body"])
    assert s["ctype"] == o["ctype"]
    assert r["friends_shell"] == o["friends"], (seed, raw)
    assert r["shell_hits"] == r["oracle_hits"], (seed, raw, r["shell_hits"],
                                                 r["oracle_hits"])
    assert r["backend_hits"] == [], r["backend_hits"]


def test_revoke_survives_a_refusing_gateway(tmp_path, monkeypatch, gw):
    """app.py discards the admin call's result, so the friend goes even when the
    gateway refuses. A shell that propagated the error would keep the row."""
    # See above: the sandboxed fake key makes the live gateway refuse.
    plan = [(403, b'{"detail": "nope"}')]
    if gw is not None:
        gw.plan = plan
    r = run_pair(tmp_path, monkeypatch, FR_ROUTE, b'{"id": "ada"}', "three",
                 plan, True, gw)
    assert r["oracle"]["status"] == 200, r["oracle"]["body"]
    assert r["shell"]["status"] == 200, r["shell"]["body"]
    assert r["shell"]["body"] == r["oracle"]["body"]
    assert r["friends_shell"] == r["oracle"]["friends"]
    assert len(r["oracle_hits"]) == len(r["shell_hits"])
    if gw is not None:
        assert len(r["oracle_hits"]) == 1, "the gateway call was skipped"


def test_revoke_without_a_gateway(tmp_path, monkeypatch, gw_down):
    """Same with no gateway at all: the unreachable key delete is ignored, and
    the file keeps exactly the rows app.py keeps."""
    r = run_pair(tmp_path, monkeypatch, FR_ROUTE, b'{"id": "ada"}', "three",
                 [], False, None)
    assert r["oracle"]["status"] == 200, r["oracle"]["body"]
    assert r["shell"]["status"] == 200, r["shell"]["body"]
    assert r["shell"]["body"] == r["oracle"]["body"]
    assert r["friends_shell"] == r["oracle"]["friends"]
    assert json.loads(r["friends_shell"]) == [ROW_B, ROW_C]


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="a user-namespace sandbox runs as uid 0: CAP_DAC_OVERRIDE "
                           "keeps a 0555 store writable, so the denial app.py "
                           "raises cannot happen (run this file unsandboxed)")
def test_revoke_on_an_unwritable_store(tmp_path, monkeypatch, gw):
    """Both engines must answer the write failure the same way. app.py
    truncates the file before failing where the shell renames over it, so the
    answer is compared and the wreckage is not (model_access.rs records that
    one documented divergence)."""
    # See above: the sandboxed fake key makes the live gateway refuse.
    if gw is not None:
        gw.plan = [(200, b'{"deleted_keys": ["sk-hash-ada"]}')]
    o = Oracle(tmp_path / "oracle", monkeypatch, "three")
    o.pin_master_key()
    store = (tmp_path / "oracle/.local/share/llm-manager")
    o.friends.chmod(0o444)
    store.chmod(0o555)
    if gw is not None:
        gw.hits = []
    oracle = o.post(FR_ROUTE, b'{"id": "ada"}')
    try:
        store.chmod(0o755)
    finally:
        pass
    assert oracle["status"] == 500, oracle["body"]

    home = shell_home(tmp_path, "three", pin_key=True)
    sstore = home / ".local/share/llm-manager"
    sstore.chmod(0o555)
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        shell = sh.post(FR_ROUTE, b'{"id": "ada"}')
    finally:
        sh.stop()
        be.close()
        sstore.chmod(0o755)
    assert shell["status"] == oracle["status"], (shell["body"], oracle["body"])
    assert shell["body"] == oracle["body"], (shell["body"], oracle["body"])


def test_routes_absent_without_the_flag(tmp_path):
    """Unset MANAGER_MODEL_ACCESS_OWNER and the routes are not registered at
    all: the generic relay answers, so the flag is the only thing that changed.
    The local handler would have said 'token is required' for this body; the
    relay cannot."""
    home = tmp_path / "shell-home-off"
    home.mkdir(parents=True)
    be = BellBackend()
    sh = Shell(home, be.origin, owner_flag=False)
    try:
        r = requests.post(sh.origin + KEY_ROUTE, data=b'{"token": "sk-x"}',
                          headers={"Content-Type": "application/json"}, timeout=10)
        assert b"token is required" not in r.content, r.content
        r2 = requests.post(sh.origin + FR_ROUTE, data=b'{"id": "ada"}',
                           headers={"Content-Type": "application/json"}, timeout=10)
        assert b"friend not found" not in r2.content, r2.content
    finally:
        sh.stop()
        be.close()