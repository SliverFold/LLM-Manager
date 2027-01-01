"""J.1 parity: the Tailscale rail answered by the shell.

  GET  /api/tailscale/status   app.py l.7049 tailscale_status_get -> _ts_state
  POST /api/tailscale/serve    app.py l.7055 tailscale_serve_post

Nothing here touches the machine: every `tailscale` call lands on a stub
script that logs its argv and replays a canned `status --json` /
`serve status`, the same fixtures tests/test_tailscale.py holds the Python
parsers to. The `daemon` field comes from the REAL `systemctl is-active
tailscaled`, which both engines ask the same way on the same box, so it
agrees without being stubbed.

Two engines, one stub: for each call the response bytes are compared, and the
two argv logs are compared too — a shell that picked a different
`tailscale serve` command would pass a response-only test if the stub echoed
success, so the command itself is the assertion.

Stores are pinned so nothing can touch the live Manager:
`LLM_MANAGER_AUTH_FILE` (and appmod.AUTH_FILE) for the network-password gate,
`LLM_MANAGER_SECURITY_ENV` (and appmod.MANAGER_TOKEN) for the env half of
that gate.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_j1.py
"""
import json
import os
import stat
import sys

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# The port constants the password gate compares against are read at import
# time in BOTH engines, so they are pinned before `import app` — and restored
# right after. Writing them into the parent env and leaving them there poisons
# every other parity file collected in the same run (collection imports all
# files before the first test runs, so an earlier file's tests then spawn their
# engines with THIS file's ports: that is what broke three D.15 matrix cases).
# The engines get the pin again per-subprocess through Shell.extra_env.
for _pin, _val in (("LLM_MANAGER_DASHBOARD_PORT", "3100"), ("PORT", "9100")):
    os.environ.setdefault("_J1_SAVED_" + _pin, os.environ.get(_pin, "__UNSET__"))
    os.environ[_pin] = _val

import app as appmod  # noqa: E402

for _pin in ("LLM_MANAGER_DASHBOARD_PORT", "PORT"):
    _old = os.environ.pop("_J1_SAVED_" + _pin)
    if _old == "__UNSET__":
        os.environ.pop(_pin, None)
    else:
        os.environ[_pin] = _old
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402

BOX = "box.example.ts.net"
_ENV_AT_IMPORT = {k: os.environ.get(k)
                  for k in ("LLM_MANAGER_DASHBOARD_PORT", "PORT")}

STATUS_JSON = (
    '{"Version":"STUB-1","BackendState":"Running",'
    '"Self":{"HostName":"box","DNSName":"box.example.ts.net."},'
    '"TailscaleIPs":["100.64.0.1"],"CertDomains":["box.example.ts.net"]}'
)

# Bare route (front 443, target :4000), a proxy-port route, and the
# dashboard's own route already parked on 9443.
SERVE_TXT = f"""# tailscale serve configuration:

https://{BOX}
    proxies http://127.0.0.1:4000
        enabled by: tailscale serve --bg 4000

https://{BOX}:9120
    proxies http://127.0.0.1:9120

https://{BOX}:9443
    proxies http://127.0.0.1:3100
"""

STUB = """#!/bin/bash
echo "$*" >> "$TS_STUB_LOG"
case "$1|$2" in
  status\\|--json)
    # A rotating Version field so a cached probe and a forced probe differ.
    n=$(cat "$TS_STUB_LOG.count" 2>/dev/null || echo 0)
    n=$((n+1)); echo "$n" > "$TS_STUB_LOG.count"
    sed "s/STUB-1/STUB-$n/" "$TS_STUB_DIR/status.json"
    exit 0 ;;
  serve\\|status)
    cat "$TS_STUB_DIR/serve.txt"
    exit 0 ;;
esac
# Any mutation naming port 9999 replays the cert-approval failure shape.
for a in "$@"; do
  if [ "$a" = "9999" ]; then
    echo "Failed to configure HTTPS: certificates are not enabled on your tailnet." >&2
    echo "Enable them here: https://login.tailscale.com/a/fakeapproval" >&2
    exit 1
  fi
done
echo "https://box.example.ts.net now serves this port (tailnet only)"
exit 0
"""


def make_stub(tmp_path):
    """Stub bin dir: PATH shadows the real tailscale (/usr/sbin here)."""
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir(exist_ok=True)  # both fixtures build the same canned stub
    (stub_dir / "status.json").write_text(STATUS_JSON)
    (stub_dir / "serve.txt").write_text(SERVE_TXT)
    script = stub_dir / "tailscale"
    script.write_text(STUB)
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return stub_dir


class Engine:
    """One engine's endpoint pair + its own stub argv log."""

    def __init__(self, stub_dir, log_path):
        self.log_path = log_path
        self.stub_dir = stub_dir

    def argv(self):
        if not os.path.exists(self.log_path):
            return []
        return [l for l in open(self.log_path).read().splitlines() if l]

    def clear_argv(self):
        open(self.log_path, "w").close()


@pytest.fixture()
def oracle(tmp_path, monkeypatch):
    """The real app.py in-process, with its stores pinned to the fixture."""
    stub_dir = make_stub(tmp_path)
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TS_STUB_DIR", str(stub_dir))
    eng = Engine(stub_dir, str(tmp_path / "oracle.argv"))
    monkeypatch.setenv("TS_STUB_LOG", eng.log_path)
    # Pin the password gate: no env token, auth.json in the fixture.
    # MANAGER_TOKEN / AUTH_FILE / DASHBOARD_PORT are all read at CALL time, but
    # app.py is imported ONCE per pytest process — whichever collected file
    # imports it first freezes DASHBOARD_PORT at that moment, and any earlier
    # file that re-points AUTH_FILE without restoring it leaks a password into
    # this gate. Pin all three here (monkeypatch restores them) and name the
    # leaker if the precondition still fails: in the first whole-suite run the
    # dashboard arm returned 200 instead of the 409 password gate.
    monkeypatch.setattr(appmod, "MANAGER_TOKEN", "")
    monkeypatch.setattr(appmod, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(appmod, "DASHBOARD_PORT", 3100)
    assert not appmod._net_key_active(), (
        "the in-process oracle already holds a network password, so the "
        f"password gate cannot fire: MANAGER_TOKEN={appmod.MANAGER_TOKEN!r} "
        f"AUTH_FILE={appmod.AUTH_FILE} hash={appmod._auth_hash()!r}")
    appmod._ts_cache["t"] = 0.0
    appmod._ts_cache.pop("data", None)
    return eng


@pytest.fixture()
def shell(tmp_path):
    """The release shell, same stub, its own argv log, its own stores."""
    stub_dir = make_stub(tmp_path)
    log = str(tmp_path / "shell.argv")
    auth = tmp_path / "auth.json"
    sec = tmp_path / "security.env"
    sec.write_text("")
    be = FakeBackend()
    sh = Shell(be.origin, str(tmp_path / "home"), False, str(tmp_path / "cfg"),
               watchdog_owner=False,
               extra_env={"PATH": str(stub_dir) + os.pathsep + os.environ["PATH"],
                          "TS_STUB_DIR": str(stub_dir),
                          "TS_STUB_LOG": log,
                          "LLM_MANAGER_AUTH_FILE": str(auth),
                          "LLM_MANAGER_SECURITY_ENV": str(sec),
                          "LLM_MANAGER_DASHBOARD_PORT": "3100",
                          "PORT": "9100"})
    sh.auth_file = auth
    yield Engine(stub_dir, log), sh
    sh.proc.terminate()


def oget(path):
    r = appmod.app.test_client().get(path)
    return r.status_code, r.get_data()


def sget(sh, path):
    r = requests.get(sh.origin + path, timeout=10)
    return r.status_code, r.content


def opos(sh, payload, raw=None):
    if raw is not None:
        r = requests.post(sh.origin + "/api/tailscale/serve", data=raw,
                          headers={"Content-Type": "application/json"}, timeout=15)
        o = appmod.app.test_client().post("/api/tailscale/serve", data=raw,
                                          content_type="application/json")
    else:
        r = requests.post(sh.origin + "/api/tailscale/serve", json=payload, timeout=15)
        o = appmod.app.test_client().post("/api/tailscale/serve", json=payload)
    return (o.status_code, o.get_data()), (r.status_code, r.content)


def compare_pair(o_res, s_res, eng_o, eng_s, note, expect_argv=None):
    assert o_res == s_res, f"{note}: oracle {o_res!r} != shell {s_res!r}"
    a_o, a_s = eng_o.argv(), eng_s.argv()
    assert a_o == a_s, f"{note}: stub argv differs\n oracle={a_o}\n shell ={a_s}"
    if expect_argv is not None:
        assert a_s[-len(expect_argv):] == expect_argv, (
            f"{note}: expected {expect_argv}, tail was {a_s[-len(expect_argv):]}")
    eng_o.clear_argv()
    eng_s.clear_argv()


def test_status_probe_bytes_and_memo(oracle, shell):
    eng_o, (eng_s, sh) = oracle, shell
    # Forced first probe: identical bytes, same two CLI calls.
    for path, tail in (("/api/tailscale/status?refresh=1",
                        ["status --json", "serve status"]),
                       # A plain GET inside the TTL must replay the memo: the
                       # stub would have bumped Version, so a re-probe would
                       # change the body. '0' is truthy in Python, so
                       # ?refresh=0 forces, and the version DOES move.
                       ("/api/tailscale/status", None),
                       ("/api/tailscale/status?refresh=0",
                        ["status --json", "serve status"])):
        o = oget(path)
        s = sget(sh, path)
        body = json.loads(o[1])
        assert body["installed"] is True and body["logged_in"] is True
        assert body["tailnet_host"] == BOX
        assert body["daemon"] in ("active", "inactive")
        assert len(body["serve"]) == 3
        assert body["serve"][0]["port"] == "" and \
            body["serve"][0]["target"] == "http://127.0.0.1:4000"
        assert body["setup_commands"] == []
        if tail is not None:
            compare_pair(o, s, eng_o, eng_s, f"GET {path}",
                         ["status --json", "serve status"])
        else:
            compare_pair(o, s, eng_o, eng_s, f"GET {path}")


def test_serve_validation_errors(oracle, shell):
    eng_o, (eng_s, sh) = oracle, shell
    eng_o.clear_argv()
    eng_s.clear_argv()
    # (payload, note, status). A falsy https_port (empty list, 0, "") is
    # SKIPPED, not a 400 — Python's `if raw_hp:` — while a truthy one that
    # int() chokes on is.
    cases = [
        ({"enabled": True}, "missing port and url", 400),
        ({"port": "not-a-port", "enabled": True}, "port not an int", 400),
        ({"port": 0, "enabled": True}, "port below range", 400),
        ({"port": 70000, "enabled": True}, "port above range", 400),
        ({"port": 9121, "enabled": True, "https_port": "0"}, "https_port 0 string", 400),
        ({"port": 9121, "enabled": True, "https_port": [1]}, "https_port list", 400),
        ({"port": 9121, "enabled": True, "https_port": []}, "falsy https_port list", 200),
    ]
    for payload, note, want in cases:
        o_res, s_res = opos(sh, payload)
        assert o_res[0] == want, (note, o_res)
        compare_pair(o_res, s_res, eng_o, eng_s, f"POST {note}")
    # A body that is not JSON at all is {} on both sides.
    o_res, s_res = opos(sh, None, raw="definitely not json")
    assert o_res[0] == 400
    compare_pair(o_res, s_res, eng_o, eng_s, "POST non-json body")
    assert eng_o.argv() == [] and eng_s.argv() == []


def test_serve_password_gate_then_open(oracle, shell, monkeypatch):
    """The dashboard/API route cannot go public before a network password."""
    eng_o, (eng_s, sh) = oracle, shell
    # PORT is read at CALL time by both engines (unlike DASHBOARD_PORT, which
    # is an import-time constant), so the in-process oracle needs it in the
    # test's env; the shell already gets it through extra_env.
    monkeypatch.setenv("PORT", "9100")
    eng_o.clear_argv()
    eng_s.clear_argv()
    for port, note in ((3100, "dashboard port"), (9100, "backend port")):
        o_res, s_res = opos(sh, {"port": port, "enabled": True})
        assert o_res[0] == 409, (note, o_res)
        assert json.loads(o_res[1])["code"] == "password_required"
        compare_pair(o_res, s_res, eng_o, eng_s, f"POST gate {note}")
    # Seed the password the way the Networking card does (sha256 in auth.json).
    import hashlib
    sh.auth_file.write_text(json.dumps(
        {"token_hash": hashlib.sha256(b"net-pass").hexdigest(),
         "updated": "2027-01-01T00:00:00+00:00"}))
    o_res, s_res = opos(sh, {"port": 3100, "enabled": True})
    assert o_res[0] == 200
    # 443 is taken by the bare route, so the dashboard lands on 9443.
    compare_pair(o_res, s_res, eng_o, eng_s, "POST dashboard serve",
                 ["serve --https=9443 --bg 3100"])
    # An explicit https_port wins over the 9443 fallback; a falsy 0 is skipped.
    o_res, s_res = opos(sh, {"port": 9121, "enabled": True, "https_port": "8443"})
    compare_pair(o_res, s_res, eng_o, eng_s, "POST explicit https_port",
                 ["serve --https=8443 --bg 9121"])
    o_res, s_res = opos(sh, {"port": 9121, "enabled": True, "https_port": 0})
    compare_pair(o_res, s_res, eng_o, eng_s, "POST falsy https_port",
                 ["serve --bg 9121"])
    # A truthy non-bool 'enabled' is enabled in Python, and so here.
    o_res, s_res = opos(sh, {"port": 9122, "enabled": "no"})
    compare_pair(o_res, s_res, eng_o, eng_s, "POST truthy string enabled",
                 ["serve --bg 9122"])


def test_serve_remove_resolution(oracle, shell):
    eng_o, (eng_s, sh) = oracle, shell
    eng_o.clear_argv()
    eng_s.clear_argv()
    cases = [
        ({"url": f"https://{BOX}:9120", "enabled": False},
         "serve --https=9120 off", "remove by url"),
        ({"port": 4000, "enabled": False},
         # The bare route's parsed port is '', so the target suffix resolves
         # its front to 443.
         "serve --https=443 off", "remove by target suffix"),
        ({"url": f"https://{BOX}", "enabled": False},
         "serve --https=443 off", "remove bare by url"),
        ({"port": 6543, "enabled": False},
         # Not in the table: best-effort direct removal of the requested port.
         "serve --https=6543 off", "remove unknown port"),
    ]
    for payload, expected, note in cases:
        o_res, s_res = opos(sh, payload)
        assert o_res[0] == 200, (note, o_res)
        compare_pair(o_res, s_res, eng_o, eng_s, f"POST {note}", [expected])


def test_serve_cli_failure_surfaces_approval_link(oracle, shell):
    eng_o, (eng_s, sh) = oracle, shell
    eng_o.clear_argv()
    eng_s.clear_argv()
    o_res, s_res = opos(sh, {"port": 9999, "enabled": True})
    assert o_res[0] == 502, o_res
    body = json.loads(o_res[1])
    assert body["success"] is False
    assert body["approval_url"] == "https://login.tailscale.com/a/fakeapproval"
    compare_pair(o_res, s_res, eng_o, eng_s, "POST cli failure",
                 ["serve --bg 9999"])
    # The failure still invalidated both memos, so the next plain GET
    # re-probes: the argv log is the proof a cached reply would leave blank.
    o = oget("/api/tailscale/status")
    s = sget(sh, "/api/tailscale/status")
    compare_pair(o, s, eng_o, eng_s, "GET after failure",
                 ["status --json", "serve status"])


def test_tailscale_absent(oracle, shell, tmp_path, monkeypatch):
    """No binary: installed=false + the copy-paste setup lines, and the POST
    is a 409 that never reaches the CLI."""
    eng_o = oracle
    eng_o.clear_argv()
    monkey_auth = tmp_path / "auth.json"
    monkey_auth.write_text('{"token_hash": "' + "0" * 64 + '"}')
    monkeypatch.setattr(appmod, "_ts_exe", lambda: "")  # the "not found" arm
    o_res = oget("/api/tailscale/status?refresh=1")
    o_post = appmod.app.test_client().post(
        "/api/tailscale/serve", json={"port": 3100, "enabled": True})
    assert o_post.status_code == 409

    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    be = FakeBackend()
    sh = Shell(be.origin, str(tmp_path / "home2"), False, str(tmp_path / "cfg2"),
               watchdog_owner=False,
               extra_env={"PATH": str(empty_bin),
                          "TS_STUB_DIR": str(tmp_path),
                          "TS_STUB_LOG": str(tmp_path / "absent.argv"),
                          "LLM_MANAGER_AUTH_FILE": str(monkey_auth),
                          "LLM_MANAGER_SECURITY_ENV": str(tmp_path / "sec2.env"),
                          "LLM_MANAGER_DASHBOARD_PORT": "3100",
                          "PORT": "9100"})
    try:
        s_res = sget(sh, "/api/tailscale/status?refresh=1")
        s_post = requests.post(sh.origin + "/api/tailscale/serve",
                              json={"port": 3100, "enabled": True}, timeout=15)
        assert s_post.status_code == 409
        assert json.loads(s_post.content)["message"] == \
            "tailscale is not installed on this machine"
        body = json.loads(s_res[1])
        assert body["installed"] is False and body["daemon"] == ""
        assert body["serve_possible"] is False
        assert body["setup_commands"], "setup lines must appear when uninstalled"
        assert (o_res[0], o_res[1]) == s_res, (
            f"oracle {o_res!r} != shell {s_res!r}")
        assert json.loads(o_post.get_data()) == json.loads(s_post.content)
        assert not os.path.exists(str(tmp_path / "absent.argv")), \
            "the not-installed arm must not shell out"
    finally:
        sh.proc.terminate()


def test_j1_left_the_parent_env_clean():
    """The import-time port pins must not outlive `import app`.

    pytest imports every collected file before its first test runs, so a pin
    left in the parent env is inherited by the engines OTHER files' tests
    spawn afterwards — that is how three D.15 matrix cases (auth/status,
    phone-access, network-info, all of which carry the dashboard port) broke
    the first time this file existed.
    """
    for key, was in _ENV_AT_IMPORT.items():
        assert os.environ.get(key) == was, key
    assert not [k for k in os.environ if k.startswith("_J1_SAVED_")]
