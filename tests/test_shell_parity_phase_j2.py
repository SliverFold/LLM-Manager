"""J.2 parity: the Networking toggle and the token rotation, answered by the shell.

  POST /api/phone-access         app.py l.6636 phone_access_set
  POST /api/phone-access/rotate  app.py l.6709 phone_access_rotate

The card behind these is the one that turns the Manager into something a phone
can reach: it writes HOST/HOSTNAME/MANAGER_TOKEN into config/security.env, hands
back a pairing URL, and restarts the Manager's own two units so the sockets
re-bind. Until now every one of those steps needed the Python backend.

Two engines, one `systemctl` shim: the response bytes must match, the
security.env each engine leaves behind must match (that file is the whole state
of the feature), and the restart command must match — a shell that restarted the
wrong unit family would pass a response-only test while the dashboard it just
paired to stayed bound to loopback. The shim never execs anything, so no test
here can restart the live Manager. Which units count as active lives in a file
the test rewrites, so the same fixtures cover both the installed and the
ad-hoc-host answer.

One known, deliberate difference: app.py resolves the unit family twice per
request (`_systemd_units_active`, then `_unit_names` resolving it again inside
the restart line); the shell resolves it once. Both are read-only `is-active`
probes, so this compares the DISTINCT probe lines plus every mutation in order.

Stores are pinned so nothing here can touch the live Manager: SECURITY_ENV_FILE
(and LLM_MANAGER_SECURITY_ENV for the shell) points at the fixture,
AUTH_FILE/LLM_MANAGER_AUTH_FILE at a throwaway, and the shim answers the unit
probes.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_j2.py
"""
import json
import os
import re
import stat
import sys
import time

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# Same dance as J.1: the gate's port constants are read at import time in BOTH
# engines, so pin them around `import app`, restore right after, and hand the
# same values to the shell per-subprocess. Leaving them in the parent env
# poisons every other parity file collected in the same run.
for _pin, _val in (("LLM_MANAGER_DASHBOARD_PORT", "3100"), ("PORT", "9100")):
    os.environ.setdefault("_J2_SAVED_" + _pin, os.environ.get(_pin, "__UNSET__"))
    os.environ[_pin] = _val

import app as appmod  # noqa: E402

for _pin in ("LLM_MANAGER_DASHBOARD_PORT", "PORT"):
    _old = os.environ.pop("_J2_SAVED_" + _pin)
    if _old == "__UNSET__":
        os.environ.pop(_pin, None)
    else:
        os.environ[_pin] = _old
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402

SEEDED = "mk-" + "seed" + "0" * 28          # mk- + 32 chars, like token_urlsafe(24)
TOKEN_RE = re.compile(r"mk-[A-Za-z0-9_-]{32}")
assert len(SEEDED) == 35, "the seeded token must be a VALID one, or both engines " \
                          "silently regenerate and the raw-byte compare is a lie"

SHIM = """#!/bin/bash
echo "$*" >> "$SYSCTL_STUB_LOG"
case "$1 $2" in
  "--user is-active")
    if [ -f "$SYSCTL_STUB_ACTIVE_FILE" ]; then
      while read -r u; do
        if [ "$u" = "$3" ]; then echo active; exit 0; fi
      done < "$SYSCTL_STUB_ACTIVE_FILE"
    fi
    echo inactive
    exit 3 ;;
esac
exit 0
"""


def make_stub(tmp_path, name, active_file):
    """Shim bin dir for one engine: PATH shadows the real systemctl, and both
    engines read the same 'which units are active' file the test rewrites."""
    stub_dir = tmp_path / name
    stub_dir.mkdir(exist_ok=True)
    script = stub_dir / "systemctl"
    script.write_text(SHIM)
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return stub_dir


class Engine:
    """One engine's fixture store + its own shim argv log."""

    def __init__(self, env_file, log_path):
        self.env_file = env_file
        self.log_path = log_path

    def argv(self):
        if not os.path.exists(self.log_path):
            return []
        return [l for l in open(self.log_path).read().splitlines() if l]

    def store(self):
        return self.env_file.read_text(encoding="utf-8")

    def clear(self):
        open(self.log_path, "w").close()


@pytest.fixture()
def active_file(tmp_path):
    """The live unit list. Default: the repo/installer family is installed."""
    path = tmp_path / "active-units"
    path.write_text("vllm-manager-backend\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def restore_token():
    """phone_access_set mutates app.py's MANAGER_TOKEN global; put it back."""
    before = appmod.MANAGER_TOKEN
    yield
    appmod.MANAGER_TOKEN = before


@pytest.fixture()
def oracle(tmp_path, monkeypatch, active_file):
    """The real app.py in-process, its security.env pinned to the fixture."""
    stub_dir = make_stub(tmp_path, "oracle-bin", active_file)
    log = str(tmp_path / "oracle.argv")
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SYSCTL_STUB_LOG", log)
    monkeypatch.setenv("SYSCTL_STUB_ACTIVE_FILE", str(active_file))
    sec = tmp_path / "oracle.security.env"
    monkeypatch.setattr(appmod, "SECURITY_ENV_FILE", sec)
    monkeypatch.setattr(appmod, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(appmod, "MANAGER_TOKEN", "")
    # The pairing URL embeds DASHBOARD_PORT, which app.py froze at import —
    # pin it so this file's answer does not depend on which collected file won
    # the `import app` race.
    monkeypatch.setattr(appmod, "DASHBOARD_PORT", 3100)
    return Engine(sec, log)


@pytest.fixture()
def shell(tmp_path, active_file):
    """The release shell: same shim shape, its own log and store."""
    stub_dir = make_stub(tmp_path, "shell-bin", active_file)
    log = str(tmp_path / "shell.argv")
    sec = tmp_path / "shell.security.env"
    be = FakeBackend()
    sh = Shell(be.origin, str(tmp_path / "home"), False, str(tmp_path / "cfg"),
               watchdog_owner=False,
               extra_env={"PATH": str(stub_dir) + os.pathsep + os.environ["PATH"],
                          "SYSCTL_STUB_LOG": log,
                          "SYSCTL_STUB_ACTIVE_FILE": str(active_file),
                          "LLM_MANAGER_SECURITY_ENV": str(sec),
                          "LLM_MANAGER_AUTH_FILE": str(tmp_path / "auth.json"),
                          "LLM_MANAGER_DASHBOARD_PORT": "3100",
                          "PORT": "9100"})
    yield Engine(sec, log), sh
    sh.proc.terminate()


def seed(eng, text):
    """Both engines start from byte-identical fixture files."""
    eng.env_file.write_text(text, encoding="utf-8")


def post_pair(sh, route, payload):
    """One POST to each engine; returns (oracle, shell) as (status, bytes)."""
    o = appmod.app.test_client().post(route, json=payload)
    r = requests.post(sh.origin + route, json=payload, timeout=30)
    return (o.status_code, o.get_data()), (r.status_code, r.content)


def wait_for_restart(eng, timeout=12.0):
    """The restart is detached behind `sleep 1.5`, so its log line lands after
    the response — wait it out on each side before comparing."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any("restart" in l for l in eng.argv()):
            return True
        time.sleep(0.2)
    return False


def compare_pair(o_res, s_res, eng_o, eng_s, note, restarts=True, norm_bodies=False):
    """Raw bytes by default. `norm_bodies` is for the arms where each engine
    mints its own token: the token is the ONLY thing allowed to differ, and the
    compare still pins status, shape, message and every other byte."""
    if norm_bodies:
        assert o_res[0] == s_res[0], f"{note}: status {o_res[0]} != {s_res[0]}"
        assert norm(o_res[1].decode()) == norm(s_res[1].decode()), (
            f"{note}: bodies differ beyond the generated token\n"
            f" oracle={o_res[1]!r}\n shell ={s_res[1]!r}")
    else:
        assert o_res == s_res, f"{note}: oracle {o_res!r} != shell {s_res!r}"
    if restarts:
        assert wait_for_restart(eng_o), f"{note}: oracle never fired the restart"
        assert wait_for_restart(eng_s), f"{note}: shell never fired the restart"
    a_o, a_s = eng_o.argv(), eng_s.argv()
    probes_o = sorted({l for l in a_o if "is-active" in l})
    probes_s = sorted({l for l in a_s if "is-active" in l})
    assert probes_o == probes_s, (
        f"{note}: probe set differs\n oracle={probes_o}\n shell ={probes_s}")
    muts_o = [l for l in a_o if "is-active" not in l]
    muts_s = [l for l in a_s if "is-active" not in l]
    assert muts_o == muts_s, (
        f"{note}: mutations differ\n oracle={muts_o}\n shell ={muts_s}")
    return json.loads(o_res[1])


def norm(text):
    """Blank out the generated token so two engines' answers compare."""
    return TOKEN_RE.sub("mk-RANDOM", text)


# --------------------------------------------------------------------------


def test_enable_with_an_existing_token_is_byte_identical(oracle, shell):
    """`tok = cur_tok or 'mk-' + secrets.token_urlsafe(24)` — a token already in
    the file survives, so nothing is random here: the bodies and the resulting
    security.env compare as raw bytes."""
    eng_o, (eng_s, sh) = oracle, shell
    start = "OTHER=keep\nMANAGER_TOKEN=%s\n" % SEEDED
    seed(eng_o, start)
    seed(eng_s, start)
    appmod.MANAGER_TOKEN = SEEDED
    o, s = post_pair(sh, "/api/phone-access", {"enabled": True})
    body = compare_pair(o, s, eng_o, eng_s, "enable (seeded token)")
    assert body["success"] is True and body["enabled"] is True
    assert body["token"] == SEEDED, "already-paired phones survive"
    assert body["restarting"] is True
    assert body["message"].startswith("Networking on \u2014 scan the QR")
    assert body["pairing_url"].endswith(f"/?token={SEEDED}")
    assert ":3100/" in body["pairing_url"], body["pairing_url"]
    # The file is the feature's whole state. `_write_security_env` re-emits the
    # keys in the file's original `order` first (MANAGER_TOKEN keeps line 2 even
    # though this route stripped and re-set it), then the keys that were never
    # there.
    want = ("OTHER=keep\nMANAGER_TOKEN=%s\nHOST=0.0.0.0\nHOSTNAME=0.0.0.0\n" % SEEDED)
    assert eng_o.store() == want, repr(eng_o.store())
    assert eng_o.store() == eng_s.store(), (
        f"oracle={eng_o.store()!r}\nshell ={eng_s.store()!r}")


def test_enable_from_scratch_agrees_once_the_random_token_is_blanked(oracle, shell):
    """No token in the file: each engine generates its own. Blank it and the two
    answers are still the same bytes, and both files keep the same shape."""
    eng_o, (eng_s, sh) = oracle, shell
    seed(eng_o, "OTHER=keep\n")
    seed(eng_s, "OTHER=keep\n")
    o, s = post_pair(sh, "/api/phone-access", {"enabled": True})
    assert o[0] == s[0] == 200, (o, s)
    assert norm(o[1].decode()) == norm(s[1].decode()), (o[1], s[1])
    body = json.loads(o[1])
    assert TOKEN_RE.fullmatch(body["token"]), body["token"]
    assert body["pairing_url"].endswith("?token=" + body["token"])
    t_o = TOKEN_RE.search(eng_o.store())
    t_s = TOKEN_RE.search(eng_s.store())
    assert t_o and t_s, (eng_o.store(), eng_s.store())
    assert eng_o.store().replace(t_o.group(0), "T") == \
        eng_s.store().replace(t_s.group(0), "T")
    assert wait_for_restart(eng_o) and wait_for_restart(eng_s), "both restart"
    assert muts(eng_o) == muts(eng_s) == [
        "--user restart vllm-manager-backend vllm-manager-frontend"], muts(eng_o)


def test_already_on_touches_nothing_at_all(oracle, shell):
    """`want and cur_enabled` short-circuits before systemd is asked: same token,
    no restart, and neither engine runs `systemctl` even once."""
    eng_o, (eng_s, sh) = oracle, shell
    start = "HOST=0.0.0.0\nHOSTNAME=0.0.0.0\nMANAGER_TOKEN=%s\n" % SEEDED
    seed(eng_o, start)
    seed(eng_s, start)
    appmod.MANAGER_TOKEN = SEEDED
    o, s = post_pair(sh, "/api/phone-access", {"enabled": True})
    body = compare_pair(o, s, eng_o, eng_s, "already on", restarts=False)
    assert body == {"success": True, "enabled": True, "token": SEEDED,
                    "pairing_url": body["pairing_url"],
                    "message": "Networking was already on."}, body
    assert eng_o.argv() == [] and eng_s.argv() == [], (eng_o.argv(), eng_s.argv())
    assert eng_o.store() == eng_s.store() == start


def test_disable_strips_the_three_keys_and_restarts(oracle, shell):
    eng_o, (eng_s, sh) = oracle, shell
    start = "OTHER=keep\nHOST=0.0.0.0\nHOSTNAME=0.0.0.0\nMANAGER_TOKEN=%s\n" % SEEDED
    seed(eng_o, start)
    seed(eng_s, start)
    appmod.MANAGER_TOKEN = SEEDED
    o, s = post_pair(sh, "/api/phone-access", {"enabled": False})
    body = compare_pair(o, s, eng_o, eng_s, "disable")
    assert body["success"] is True and body["enabled"] is False
    assert body["token"] == "" and body["pairing_url"] == ""
    assert body["message"].startswith("Networking off \u2014 LAN callers are refused")
    assert eng_o.store() == "OTHER=keep\n", repr(eng_o.store())
    assert eng_o.store() == eng_s.store()
    # The restart names both units of the live family, in one command.
    assert muts(eng_o) == muts(eng_s) == [
        "--user restart vllm-manager-backend vllm-manager-frontend"], muts(eng_o)


def test_rotate_needs_networking_on_and_then_replaces_the_token(oracle, shell):
    """Off -> the plain 400. On -> a fresh `mk-` token written in place (the key
    keeps its line position, because app.py assigns into an existing `kv`), and
    neither engine restarts anything."""
    eng_o, (eng_s, sh) = oracle, shell
    seed(eng_o, "OTHER=keep\n")
    seed(eng_s, "OTHER=keep\n")
    o, s = post_pair(sh, "/api/phone-access/rotate", {})
    assert o == s, (o, s)
    assert o[0] == 400 and json.loads(o[1])["message"] == "Networking is off.", o[1]
    assert eng_o.store() == eng_s.store() == "OTHER=keep\n"
    assert eng_o.argv() == eng_s.argv() == [], (eng_o.argv(), eng_s.argv())

    start = "HOST=0.0.0.0\nHOSTNAME=0.0.0.0\nMANAGER_TOKEN=%s\n" % SEEDED
    seed(eng_o, start)
    seed(eng_s, start)
    appmod.MANAGER_TOKEN = SEEDED
    o, s = post_pair(sh, "/api/phone-access/rotate", {})
    assert o[0] == s[0] == 200, (o, s)
    body = compare_pair(o, s, eng_o, eng_s, "rotate", restarts=False, norm_bodies=True)
    fresh = body["token"]
    assert TOKEN_RE.fullmatch(fresh) and fresh != SEEDED, fresh
    assert body["pairing_url"].endswith("?token=" + fresh)
    assert body["message"].startswith("New token issued \u2014 old pairings stop")
    want = "HOST=0.0.0.0\nHOSTNAME=0.0.0.0\nMANAGER_TOKEN=T\n"
    assert eng_o.store().replace(fresh, "T") == want, repr(eng_o.store())
    assert eng_s.store().replace(json.loads(s[1])["token"], "T") == want
    assert eng_o.argv() == eng_s.argv() == [], (eng_o.argv(), eng_s.argv())


def muts(eng):
    """The shim log without the read-only probes."""
    return [l for l in eng.argv() if "is-active" not in l]


def test_without_a_service_install_the_toggle_refuses_the_same_way(
        oracle, shell, active_file):
    """`_systemd_units_active()` is False when no `<fam>-backend` unit is active
    (an ad-hoc run, an AppImage that never installed services): both engines
    probe both families, answer the same 400, and leave the file alone."""
    eng_o, (eng_s, sh) = oracle, shell
    active_file.write_text("", encoding="utf-8")
    seed(eng_o, "OTHER=keep\n")
    seed(eng_s, "OTHER=keep\n")
    o, s = post_pair(sh, "/api/phone-access", {"enabled": True})
    body = compare_pair(o, s, eng_o, eng_s, "no units", restarts=False)
    assert o[0] == s[0] == 400, (o, s)
    assert body["success"] is False
    assert body["message"].startswith("Networking needs the service install"), o[1]
    assert eng_o.store() == eng_s.store() == "OTHER=keep\n"
    assert eng_o.argv() == eng_s.argv() == [
        "--user is-active vllm-manager-backend",
        "--user is-active llm-manager-backend",
    ], (eng_o.argv(), eng_s.argv())


def test_garbage_body_asks_for_nothing(oracle, shell):
    """`request.get_json(silent=True) or {}` then `bool(body.get('enabled'))`: a
    body that is not an object enables nothing, and with the toggle already off
    that lands on the disable arm — same 200, nothing bound, both units
    restarted because app.py restarts on that path too."""
    eng_o, (eng_s, sh) = oracle, shell
    seed(eng_o, "OTHER=keep\n")
    seed(eng_s, "OTHER=keep\n")
    o = appmod.app.test_client().post("/api/phone-access", data="nope",
                                      content_type="application/json")
    r = requests.post(sh.origin + "/api/phone-access", data="nope",
                      headers={"Content-Type": "application/json"}, timeout=30)
    body = compare_pair((o.status_code, o.get_data()), (r.status_code, r.content),
                        eng_o, eng_s, "garbage body")
    assert body["enabled"] is False and body["token"] == ""
    assert eng_o.store() == eng_s.store() == "OTHER=keep\n"
