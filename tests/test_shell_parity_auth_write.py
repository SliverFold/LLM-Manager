"""Phase E.4: the three password-wall writes, answered by the shell.

  POST /api/auth/set-token    app.py:437  `auth_set_token_post`
  POST /api/auth/clear-token  app.py:452  `auth_clear_token_post`
  POST /api/auth/wall-local   app.py:462  `auth_wall_local_post`

Until now the shell read both of its wall's stores (auth.json, security.env) but
could not write either: the Networking card's password box, its clear button and
the "ask for the password on this machine too" switch all needed the Python
backend, which is exactly the process a degraded shell has by definition.

Like the E.2/E.3 write tests, the file is the thing under test, not only the
response:

* `auth.json` is written by `_auth_set` (app.py:88) with `json.dumps` and **no
  indent** — so `, ` / `: ` separators, keys in call order, no trailing newline,
  `chmod 600`, and only `sha256(token)` in the file. `py_auth_json` below is that
  call, and the digest is `hashlib`'s, which is what the backend verifies against
  on every gated request.
* `security.env` is rewritten wholesale by `_write_security_env` (app.py:6360):
  first-occurrence key order, unknown keys kept, comments dropped (the parser
  never saw them), `KEY=value` lines. `py_env` below is the same rewrite.

The shell runs with BACKEND_ORIGIN on a port nothing listens on, so every answer
is the shell's own, and both stores are pointed at temp paths
(`LLM_MANAGER_AUTH_FILE`, `LLM_MANAGER_SECURITY_ENV`) — nothing here can touch
`~/.local/share/llm-manager/auth.json`, the live `config/security.env`, or the
live :3000.
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


def flask_body(payload) -> str:
    """What Flask's jsonify sends: sorted keys, compact, ASCII-escaped, newline.
    The en/em dashes in these messages are non-ASCII, so they go on the wire as
    `\\u2013` / `\\u2014` escapes — the same bytes app.py produces."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def py_auth_json(token_hash: str, updated: str | None = None) -> str:
    """`json.dumps({'token_hash': ..., 'updated': ...})` — no indent, so Python
    keeps the default separators and the call-order keys."""
    if updated is None:
        updated = "2026-12-27T20:15:04+00:00"
    return json.dumps({"token_hash": token_hash, "updated": updated})


class Shell:
    def __init__(self, tmp_path, manager_token=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.auth = tmp_path / "auth.json"
        self.env_file = tmp_path / "security.env"
        cfg = tmp_path / "config"
        cfg.mkdir(exist_ok=True)
        env = dict(os.environ)
        for k in (
            "BACKEND_ORIGIN",
            "LLM_MANAGER_CONFIG_DIR",
            "SHELL_PORT",
            "MANAGER_TOKEN",
            "MANAGER_WALL_LOCAL_BROWSER",
            "LLM_MANAGER_SECURITY_ENV",
            "LLM_MANAGER_AUTH_FILE",
        ):
            env.pop(k, None)
        env.update(
            {
                "SHELL_HOST": "127.0.0.1",
                "SHELL_PORT": str(self.port),
                "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
                "LLM_MANAGER_CONFIG_DIR": str(cfg),
                "MANAGER_REPO_DIR": str(cfg),
                "LLM_MANAGER_SECURITY_ENV": str(self.env_file),
                "LLM_MANAGER_AUTH_FILE": str(self.auth),
            }
        )
        if manager_token:
            env["MANAGER_TOKEN"] = manager_token
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        self.close()
        raise RuntimeError("shell did not come up on its port")

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def post(self, route, payload=None, raw=None):
        url = f"http://127.0.0.1:{self.port}{route}"
        if raw is not None:
            return requests.post(
                url, data=raw, headers={"Content-Type": "application/json"}, timeout=30
            )
        return requests.post(url, json=payload, timeout=30)

    def get(self, route="/api/phone-access", headers=None):
        return requests.get(f"http://127.0.0.1:{self.port}{route}", timeout=30, headers=headers or {})


def auth_text(shell):
    return shell.auth.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# POST /api/auth/set-token
# --------------------------------------------------------------------------


def test_set_token_writes_hash_not_password(tmp_path):
    shell = Shell(tmp_path)
    try:
        r = shell.post("/api/auth/set-token", {"token": "hunter22"})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({"success": True})
        text = auth_text(shell)
        # Exactly app.py's shape: 64 hex digest, a Python-shaped UTC stamp with
        # second precision, ", " separator, no trailing newline.
        m = re.fullmatch(
            r'\{"token_hash": "([0-9a-f]{64})", '
            r'"updated": "(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00)"\}',
            text,
        )
        assert m, repr(text)
        assert m.group(1) == hashlib.sha256(b"hunter22").hexdigest(), text
        assert "hunter22" not in text, "the store holds a digest, never the password"
        if os.name != "nt":
            assert (os.stat(shell.auth).st_mode & 0o777) == 0o600, oct(os.stat(shell.auth).st_mode)
    finally:
        shell.close()


def test_token_validation_matches_app_py(tmp_path):
    """`len(tok) < 8 or len(tok) > 128 or any(ord(c) < 32 for c in tok)` after
    `.strip()` — and a body with no `token` key, or no parseable body at all,
    lands in the same 400 because `get_json(silent=True) or {}` gives ''."""
    shell = Shell(tmp_path)
    want = flask_body({"success": False, "message": "password must be 8\u2013128 printable characters"})
    try:
        for raw in [
            b'{"token":"short"}',
            b'{"token":""}',
            b'{"token":"   seven   "}',
            b'{"token":"tab\tinside1"}',
            b'{"other":"012345678"}',
            b"not json at all",
            json.dumps({"token": "x" * 129}).encode(),
        ]:
            r = shell.post("/api/auth/set-token", raw=raw)
            assert r.status_code == 400, (raw, r.text)
            assert r.text == want, (raw, r.text)
        assert not shell.auth.exists(), "a rejected password must not touch the store"
        # The two ends of the range, accepted.
        assert shell.post("/api/auth/set-token", {"token": "12345678"}).status_code == 200
        assert shell.post("/api/auth/set-token", {"token": "y" * 128}).status_code == 200
    finally:
        shell.close()


def test_a_container_token_is_str_the_way_python_strs_it(tmp_path):
    """`str(body.get('token') or '')`: falsy becomes '', a container becomes
    Python's repr. Nobody sends this, but the answer is the password, so the
    stored digest has to be the digest of the same text app.py would store."""
    shell = Shell(tmp_path)
    try:
        for body, expect_hash_of in [
            ({"token": ["a", "bcdefg"]}, "['a', 'bcdefg']"),
            ({"token": 12345678}, "12345678"),
        ]:
            r = shell.post("/api/auth/set-token", body)
            assert r.status_code == 200, (body, r.text)
            assert hashlib.sha256(expect_hash_of.encode()).hexdigest() in auth_text(shell), body
        for falsy in [None, False, 0, ""]:
            r = shell.post("/api/auth/set-token", {"token": falsy})
            assert r.status_code == 400, (falsy, r.text)
    finally:
        shell.close()


# --------------------------------------------------------------------------
# POST /api/auth/clear-token
# --------------------------------------------------------------------------


def test_clear_token_blanks_the_hash(tmp_path):
    shell = Shell(tmp_path)
    try:
        assert shell.post("/api/auth/set-token", {"token": "0123456789"}).status_code == 200
        r = shell.post("/api/auth/clear-token", {})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({"success": True})
        # `_auth_clear` (app.py:95) writes exactly this — the file stays, the
        # hash goes empty, and no `updated` key: the second dict has one entry.
        assert auth_text(shell) == json.dumps({"token_hash": ""})
        assert shell.get().status_code == 200
    finally:
        shell.close()


# --------------------------------------------------------------------------
# both routes when the token is environment-managed
# --------------------------------------------------------------------------


def test_env_manager_token_locks_both_writes_out(tmp_path):
    """app.py refuses to write a file store while `MANAGER_TOKEN` decides the
    password, so the file never appears and the answer is a 409."""
    shell = Shell(tmp_path, manager_token="mk-env-wins")
    want = flask_body(
        {
            "success": False,
            "message": "a MANAGER_TOKEN environment variable is set \u2014 manage the password there instead",
        }
    )
    try:
        for route in ("/api/auth/set-token", "/api/auth/clear-token"):
            r = shell.post(route, {"token": "0123456789"})
            assert r.status_code == 409, (route, r.text)
            assert r.text == want, (route, r.text)
        assert not shell.auth.exists()
    finally:
        shell.close()


# --------------------------------------------------------------------------
# POST /api/auth/wall-local
# --------------------------------------------------------------------------


ENV_SEED = (
    "# written by the Settings card\n"
    "HOST=0.0.0.0\n"
    "\n"
    "MANAGER_TOKEN=mk-unrelated-line-kept\n"
    "not-a-pair\n"
    "HOSTNAME=0.0.0.0\n"
)


def py_env(kv):
    """`_write_security_env`: one `KEY=value` line per key, in first-occurrence
    order. Comments and bare lines are gone because `_read_security_env` never
    put them in the dict — Python's behaviour, not a choice made here."""
    return "".join(f"{k}={v}\n" for k, v in kv.items())


def test_wall_local_on_rewrites_security_env(tmp_path):
    shell = Shell(tmp_path)
    shell.env_file.write_text(ENV_SEED, encoding="utf-8")
    try:
        # A password has to exist first, or this switch would 403 every browser
        # on the box with nothing to type into the unlock card.
        assert shell.post("/api/auth/set-token", {"token": "0123456789"}).status_code == 200
        r = shell.post("/api/auth/wall-local", {"enabled": True})
        assert r.status_code == 200, r.text
        body = json.loads(r.text)
        assert body["success"] is True and body["wall_local_browser"] is True
        assert body["message"].startswith("This machine's dashboards ask for the password now too")
        got = shell.env_file.read_text(encoding="utf-8")
        assert got == py_env(
            {
                "HOST": "0.0.0.0",
                "MANAGER_TOKEN": "mk-unrelated-line-kept",
                "HOSTNAME": "0.0.0.0",
                "MANAGER_WALL_LOCAL_BROWSER": "1",
            }
        ), repr(got)
        if os.name != "nt":
            assert (os.stat(shell.env_file).st_mode & 0o777) == 0o600
        # The state the shell serves now says so, and the switch has teeth on
        # the line app.py draws: a BROWSER on this machine (Sec-Fetch-* is what
        # makes a caller tellable) is stopped, a script is not.
        state = shell.get().json()
        assert state.get("wall_local_browser") is True, state
        browser = shell.get("/api/phone-access", headers={"Sec-Fetch-Mode": "navigate"})
        assert browser.status_code == 403, browser.text
        assert "password" in browser.text, browser.text
        assert shell.get().status_code == 200, "local scripts and CLIs keep working"
    finally:
        shell.close()


def test_wall_local_off_removes_only_its_own_key(tmp_path):
    shell = Shell(tmp_path)
    shell.env_file.write_text(ENV_SEED, encoding="utf-8")
    try:
        assert shell.post("/api/auth/set-token", {"token": "0123456789"}).status_code == 200
        assert shell.post("/api/auth/wall-local", {"enabled": True}).status_code == 200
        r = shell.post("/api/auth/wall-local", {"enabled": False})
        assert r.status_code == 200, r.text
        body = json.loads(r.text)
        assert body["wall_local_browser"] is False
        assert body["message"] == (
            "This machine's dashboards are password-free again; "
            "phones, LAN and tailnet devices still need it."
        )
        got = shell.env_file.read_text(encoding="utf-8")
        assert got == py_env(
            {
                "HOST": "0.0.0.0",
                "MANAGER_TOKEN": "mk-unrelated-line-kept",
                "HOSTNAME": "0.0.0.0",
            }
        ), repr(got)
        assert shell.get().json().get("wall_local_browser") is False
        assert shell.get("/api/services").status_code == 200
    finally:
        shell.close()


def test_wall_local_needs_a_password_and_the_key(tmp_path):
    shell = Shell(tmp_path)
    shell.env_file.write_text("HOST=127.0.0.1\n", encoding="utf-8")
    try:
        r = shell.post("/api/auth/wall-local", {"enabled": True})
        assert r.status_code == 409, r.text
        body = json.loads(r.text)
        assert body["success"] is False and body["wall_local_browser"] is False
        assert body["message"].startswith("No Manager password is set yet")
        assert "MANAGER_WALL_LOCAL_BROWSER" not in shell.env_file.read_text()
        # A body without `enabled` is a 400 that reports the current state, so a
        # half-built client cannot silently flip the wall.
        r = shell.post("/api/auth/wall-local", {"other": 1})
        assert r.status_code == 400, r.text
        assert r.text == flask_body(
            {"success": False, "wall_local_browser": False, "message": 'expected {"enabled": true|false}'}
        )
        assert shell.env_file.read_text(encoding="utf-8") == "HOST=127.0.0.1\n"
    finally:
        shell.close()
