"""Phase E.3: POST /api/settings, answered by the shell.

  POST /api/settings      app.py:13839 `update_settings`

The dashboard's settings save. Like the E.2 writes, the file is the thing under
test, not only the response: `_save_settings` (app.py:13827) rewrites the whole
`dashboard-settings.json`, so a shell that sorts the file, drops a key it does
not model, changes the indent, or un-escapes a non-ASCII string fails here. The
expected bytes come from Python itself — `json.dumps(…, indent=2,
ensure_ascii=True)`, which is what that call site passes to `_write_json_atomic`
(app.py:13830) — and the expected dict is a second implementation of the merge
rules, written out from app.py line by line.

The response is also unusual: app.py returns `jsonify(settings)`, the merged
settings themselves, with no `success` key. `flask_body` below is what that puts
on the wire (sorted keys, compact, ASCII-escaped, trailing newline).

The shell runs against a temp config tree with BACKEND_ORIGIN pointed at a port
nothing listens on, so every answer here is the shell's own. Nothing touches the
live config/ or the live :3000.
"""

import json
import os
import socket
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

SEED = {
    "welcome_shown": True,
    "cost_per_kwh": 0.11,
    # Everything below is a key the shell has no rule for. It must come back out
    # untouched, in this order, with its unicode still escaped the way Python
    # wrote it.
    "theme": "dark",
    "nested": {"deep": [1, 2, 3], "note": "café ☕ \U0001F600"},
    "model_map_expanded": ["home/office"],
}


def py_file(payload) -> str:
    """What app.py's `_write_json_atomic(SETTINGS_FILE, s, indent=2)` writes
    (indent=2, ensure_ascii left at json.dump's default of True)."""
    return json.dumps(payload, indent=2, ensure_ascii=True)


def flask_body(payload) -> str:
    """What Flask's jsonify sends: sorted keys, compact, ASCII-escaped, newline."""
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    )


class Shell:
    def __init__(self, config_dir):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT"):
            env.pop(k, None)
        env.update(
            {
                "SHELL_HOST": "127.0.0.1",
                "SHELL_PORT": str(self.port),
                "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
                "LLM_MANAGER_CONFIG_DIR": str(config_dir),
                "MANAGER_REPO_DIR": str(config_dir),
            }
        )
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

    def post(self, payload=None, raw=None, **kw):
        url = f"http://127.0.0.1:{self.port}/api/settings"
        if raw is not None:
            return requests.post(
                url,
                data=raw,
                headers={"Content-Type": "application/json"},
                timeout=30,
                **kw,
            )
        return requests.post(url, json=payload, timeout=30, **kw)

    def get(self):
        return requests.get(f"http://127.0.0.1:{self.port}/api/settings", timeout=30)


@pytest.fixture()
def cfg(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    (d / "dashboard-settings.json").write_text(py_file(SEED), encoding="utf-8")
    return d


def read_raw(cfg):
    return (cfg / "dashboard-settings.json").read_text(encoding="utf-8")


def no_litter(cfg):
    assert not [p for p in cfg.iterdir() if p.name.endswith(".tmp")]


def test_save_matches_app_py_bytes_and_response(cfg):
    """The five known keys merge; the response is the merged settings."""
    shell = Shell(cfg)
    try:
        r = shell.post(
            {
                "welcome_shown": False,
                "child_care_on_stop": 1,  # bool(1) -> True
                "cost_per_kwh": "0.25",  # float("0.25") -> 0.25
                "currency": "EUR",
                "model_map_expanded": ["a", "b"],
                "unheard_of": {"still": "ignored"},
            }
        )
        assert r.status_code == 200, r.text
        expected = dict(SEED)
        expected["welcome_shown"] = False
        expected["child_care_on_stop"] = True
        expected["cost_per_kwh"] = 0.25
        expected["currency"] = "EUR"
        expected["model_map_expanded"] = ["a", "b"]
        assert r.text == flask_body(expected), r.text
        assert read_raw(cfg) == py_file(expected)
        no_litter(cfg)
    finally:
        shell.close()


def test_unmodelled_keys_survive_byte_for_byte(cfg):
    """A write that touches one key must not reformat or drop the rest."""
    shell = Shell(cfg)
    try:
        r = shell.post({"welcome_shown": False})
        assert r.status_code == 200, r.text
        got = read_raw(cfg)
        expected = {**SEED, "welcome_shown": False}
        assert got == py_file(expected)
        # Order on disk is insertion order, not sorted: the updated key stayed
        # where it was and nothing else moved.
        assert list(json.loads(got)) == list(SEED)
        # The nested unicode note is still escaped the way Python wrote it.
        assert "\\u2615" in got and "\\ud83d\\ude00" in got
    finally:
        shell.close()


def test_coercion_and_ignored_values_match_app_py(cfg):
    """bool()/float() semantics, and the two rules that IGNORE rather than 400."""
    shell = Shell(cfg)
    try:
        r = shell.post(
            {
                "welcome_shown": "no",  # bool("no") -> True
                "cost_per_kwh": 0,  # float(0) -> 0.0
                "currency": "usd",  # case-sensitive list -> ignored
                "model_map_expanded": ["ok", 3],  # one non-string -> ignored whole
            }
        )
        assert r.status_code == 200, r.text
        got = json.loads(read_raw(cfg))
        assert got["welcome_shown"] is True
        assert got["cost_per_kwh"] == 0
        assert "currency" not in got
        assert got["model_map_expanded"] == ["home/office"]
    finally:
        shell.close()


def test_rejected_requests_are_app_pys_400s_and_change_nothing(cfg):
    before = read_raw(cfg)
    shell = Shell(cfg)
    try:
        for raw, want in (
            (b"this is not json", {"success": False, "error": "invalid JSON body"}),
            (b"[1,2]", {"success": False, "error": "invalid JSON body"}),
            (
                json.dumps({"cost_per_kwh": {"a": 1}}).encode(),
                {"success": False, "error": "cost_per_kwh must be a number"},
            ),
        ):
            r = shell.post(raw=raw)
            assert r.status_code == 400, (raw, r.text)
            assert r.text == flask_body(want), r.text
        assert read_raw(cfg) == before
        no_litter(cfg)
    finally:
        shell.close()


def test_a_file_only_python_can_read_stays_the_backends(cfg):
    """json.dump writes bare NaN for a non-finite float; nothing else parses it.

    The shell must not re-read that as `{}` (app.py's own fallback, which here
    would delete settings it cannot see) — it relays. BACKEND_ORIGIN points at a
    dead port in this fixture, so a relay shows up as the relay's own failure,
    never a 200, and the file is untouched either way.
    """
    (cfg / "dashboard-settings.json").write_text(
        '{\n  "cost_per_kwh": NaN\n}', encoding="utf-8"
    )
    before = read_raw(cfg)
    shell = Shell(cfg)
    try:
        r = shell.post({"welcome_shown": False})
        assert r.status_code != 200, r.text
        assert read_raw(cfg) == before
        no_litter(cfg)
    finally:
        shell.close()


def test_a_caller_the_gate_refuses_leaves_the_file_alone(cfg):
    """The gate runs before the disk: a refused write must not touch settings."""
    before = read_raw(cfg)
    shell = Shell(cfg)
    try:
        r = shell.post({"welcome_shown": False}, headers={"X-Forwarded-For": "8.8.8.8"})
        assert r.status_code == 403, r.text
        assert read_raw(cfg) == before
        no_litter(cfg)
        # The same shell still answers the GET side locally.
        g = shell.get()
        assert g.status_code == 200 and json.loads(g.text) == SEED
    finally:
        shell.close()
