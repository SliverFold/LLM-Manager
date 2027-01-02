"""Phase Q.11 contract: the media cards' Stop button runs in the Rust shell.

  * POST /api/media/backend/stop (app.py:17738) for the 13 web-UI backend cards
    — resolve the slug in the body, find the backend's pids the way the status
    card finds "running", SIGTERM them, wait out the port, and name the pids in
    the message;
  * discovery is argv-based (app.py:17524 `_find_media_backend_pids`): a LISTEN
    socket whose cmdline contains a tell, plus any process `installer
    .tell_matches` accepts, plus — only when both came up empty and the port is
    answering — whoever holds the port. `tell_matches` (installer.py:7067) is
    the strict half: a one-word tell must be in argv[0], a two-word tell needs
    its head to EQUAL argv[0]'s basename and its rest to appear as a contiguous
    slice of argv[1:], and for Basalt the manager's own `basalt_config.json`
    flag has to be in the argv too. That last rule is why a Basalt the user
    started by hand is invisible to both the card and Stop;
  * unknown slug and "not running" are 400s with python's message text, and a
    slug that is a truthy list/dict is a CRASH (`MEDIA_BACKENDS.get(['a'])` is
    a TypeError), not a 400;
  * MANAGER_MEDIA_OWNER off/unset relays byte-for-byte, and the `litellm` slug
    relays EVEN with the flag on: python's Stop sets `_GATEWAY_KEEP
    ['suppressed'] = True` (app.py:17761) so the poller rail does not relaunch
    the proxy a minute later, and that rail still runs inside Flask.

Nothing real is touched. The "backends" are copies of coreutils `yes` under the
backend's own name — the tell lives in argv, so a uniquely named process is the
only honest fixture — and every test first proves no OTHER process on this box
matches the tell it is about to exercise, because a Stop is a real SIGTERM.
`litellm` is never handed to either side: this box runs the real gateway.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q11.py
(from the repo root — tests/conftest.py's autouse fixture imports app.)
"""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import requests

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent
STOP = "/api/media/backend/stop"

# app.py:17524 loop 1 matches a tell as a substring of the JOINED cmdline, so
# this scan over /proc is the same question the box would answer.
def live_tell_pids(tell):
    out = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if tell in raw.decode("utf-8", "replace"):
            out.append(pid)
    return out


def require_box_clear(*tells):
    """A Stop kills whatever it finds, so refuse to run if the box already has
    a process that answers to this backend's name."""
    busy = {t: live_tell_pids(t) for t in tells if live_tell_pids(t)}
    if busy:
        pytest.skip(f"box already runs a process matching {busy}; a Stop here would touch it")


def make_shell(tmp_path, monkeypatch, media_owner):
    if media_owner:
        monkeypatch.setenv("MANAGER_MEDIA_OWNER", "shell")
    else:
        monkeypatch.delenv("MANAGER_MEDIA_OWNER", raising=False)
    return Shell(tmp_path, f"q11-{tmp_path.name[-8:]}", jobs_owner=False, scripts={})


_fake_seq = iter(range(1, 1000))


def spawn_backend(sh, name, extra=()):
    """A copy of `yes` — ignores its arguments, never exits — under the
    backend's own name, so argv carries exactly the tell being tested. One
    directory per fake: rewriting a running exe is ETXTBSY, and the tell only
    looks at argv[0]'s basename, so the path prefix is free."""
    bin_dir = sh.root / "fakebin" / str(next(_fake_seq))
    bin_dir.mkdir(parents=True)
    exe = bin_dir / name
    shutil.copy("/usr/bin/yes", exe)
    proc = subprocess.Popen(
        [str(exe), *extra],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.2)  # let it appear in /proc before either side scans
    if proc.poll() is not None:
        pytest.fail(f"fake {name} exited at once")
    return proc


def wait_dead(proc, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return proc.returncode
        time.sleep(0.15)
    return None


def kill(proc):
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=10)


# --- relay halves ------------------------------------------------------------

def test_flag_off_relays_the_stop_byte_for_byte(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=False)
    try:
        r = sh.post(STOP, {"slug": "koboldcpp"})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), r.text
        assert sh.backend.seen == [(STOP, b'{"slug": "koboldcpp"}')], sh.backend.seen
    finally:
        sh.close()


def test_the_gateway_slug_relays_even_with_the_flag_on(tmp_path, monkeypatch):
    """Not laziness: the rail suppression that keeps the proxy down lives in the
    Flask process, so a shell-side kill would bring it straight back."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    try:
        r = sh.post(STOP, {"slug": "litellm"})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), r.text
        assert sh.backend.seen == [(STOP, b'{"slug": "litellm"}')], sh.backend.seen
    finally:
        sh.close()


# --- the 400 halves, compared against app.py's own route ---------------------

def py_oracle(tmp_path, monkeypatch):
    """app.py's media_backend_stop through Flask's test client. Every payload
    here resolves to 'unknown backend' or 'not running', so the oracle never
    reaches os.kill and cannot touch a real process."""
    appmod = pytest.importorskip("app")
    monkeypatch.setattr(appmod, "_GATEWAY_KEEP", {"suppressed": False, "last_try": 0.0})
    return appmod


def py_stop(appmod, payload):
    return appmod.app.test_client().post(
        STOP, data=json.dumps(payload), content_type="application/json")


def test_unknown_slug_matches_pythons_400_byte_for_byte(tmp_path, monkeypatch):
    require_box_clear("koboldcpp", "llamafile")
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    appmod = py_oracle(tmp_path, monkeypatch)
    try:
        for payload in ({"slug": "nope"}, {}, {"slug": None}, {"slug": []}):
            pr = py_stop(appmod, payload)
            sr = sh.post(STOP, payload)
            assert pr.status_code == 400, pr.get_data(as_text=True)
            assert sr.status_code == 400, sr.text
            assert sr.text == pr.get_data(as_text=True), payload
    finally:
        sh.close()


def test_a_slug_that_is_not_a_string_crashes_like_python(tmp_path, monkeypatch):
    """`or ''` swallows falsy values, but a truthy list/dict reaches
    `MEDIA_BACKENDS.get(...)` and raises TypeError before any message exists."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    appmod = py_oracle(tmp_path, monkeypatch)
    try:
        for payload in ({"slug": 5}, {"slug": True}, {"slug": ["a"]},
                        {"slug": {"slug": "koboldcpp"}}):
            pr = py_stop(appmod, payload)
            sr = sh.post(STOP, payload)
            assert sr.status_code == pr.status_code, (payload, pr.get_data(as_text=True), sr.text)
            if pr.status_code == 500:
                assert "TypeError" in sr.text, (payload, sr.text[:400])
            else:
                assert sr.text == pr.get_data(as_text=True), (payload, sr.text)
    finally:
        sh.close()


def test_nothing_running_is_a_400_from_both_sides(tmp_path, monkeypatch):
    require_box_clear("llamafile")
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    appmod = py_oracle(tmp_path, monkeypatch)
    try:
        pr = py_stop(appmod, {"slug": "llamafile"})
        sr = sh.post(STOP, {"slug": "llamafile"})
        assert pr.status_code == 400, pr.get_data(as_text=True)
        assert sr.status_code == 400, sr.text
        assert sr.text == pr.get_data(as_text=True)
        assert json.loads(sr.text)["message"] == "Llamafile is not running"
    finally:
        sh.close()


# --- the kill halves ---------------------------------------------------------

def test_stop_kills_the_backend_and_names_the_pid(tmp_path, monkeypatch):
    require_box_clear("koboldcpp")
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    victim = oracle_victim = None
    try:
        # The template is proven against python on ONE process, then against the
        # shell on another: the message carries the pid list, and each side
        # would find every fake that is alive, so they cannot share a victim.
        appmod = py_oracle(tmp_path, monkeypatch)
        oracle_victim = spawn_backend(sh, "koboldcpp", ["run"])
        pr = py_stop(appmod, {"slug": "koboldcpp"})
        assert pr.status_code == 200, pr.get_data(as_text=True)
        assert json.loads(pr.get_data(as_text=True))["message"] == (
            f"KoboldCpp stopped (pids [{oracle_victim.pid}])"
        ), pr.get_data(as_text=True)
        assert wait_dead(oracle_victim) is not None, "python's Stop did not kill its own victim"

        require_box_clear("koboldcpp")
        victim = spawn_backend(sh, "koboldcpp", ["run"])
        sr = sh.post(STOP, {"slug": "koboldcpp"})
        body = json.loads(sr.text)
        assert sr.status_code == 200, sr.text
        assert body["success"] is True
        assert body["message"] == f"KoboldCpp stopped (pids [{victim.pid}])", sr.text
        assert wait_dead(victim) is not None, "the shell's Stop did not kill its victim"
        assert sh.backend.seen == [], "a shell-owned Stop must not touch Flask"
    finally:
        for p in (victim, oracle_victim):
            if p:
                kill(p)
        sh.close()


def test_a_hand_started_backend_is_invisible_to_stop(tmp_path, monkeypatch):
    """MEDIA_PROCESS_ARG_TELL: Basalt is the backend the user runs by hand too,
    so only the manager's own `basalt_config.json` flag makes it stoppable."""
    require_box_clear("basalt")
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    hand = owned = None
    try:
        hand = spawn_backend(sh, "basalt", ["serve"])
        owned = spawn_backend(sh, "basalt", ["serve", str(sh.root / "basalt_config.json")])
        r = sh.post(STOP, {"slug": "basalt"})
        assert r.status_code == 200, r.text
        body = json.loads(r.text)
        assert body["message"] == f"Basalt stopped (pids [{owned.pid}])", r.text
        assert wait_dead(owned) is not None
        assert hand.poll() is None, "the hand-started Basalt must not be touched"

        r = sh.post(STOP, {"slug": "basalt"})
        assert r.status_code == 400, r.text
        assert json.loads(r.text)["message"] == "Basalt is not running", r.text
        assert hand.poll() is None
    finally:
        for p in (hand, owned):
            if p:
                kill(p)
        sh.close()


def test_the_port_holder_is_the_last_resort(tmp_path, monkeypatch):
    """Both scans empty but the port is answering: python falls back to the LISTEN
    holder (app.py:17555), which is how a backend with an unusual argv still
    gets stopped."""
    require_box_clear("koboldcpp")
    holder = subprocess.Popen(
        ["python3", "-c",
         "import socket,time;"
         "s=socket.socket();"
         "s.bind(('127.0.0.1',5001));s.listen(1);time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if holder.poll() is not None:
            pytest.skip("port 5001 is not free on this box")
        time.sleep(0.2)
        if subprocess.run(["bash", "-c", f"(exec 3<>/dev/tcp/127.0.0.1/5001) 2>/dev/null"],
                          timeout=5).returncode == 0:
            break
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    try:
        r = sh.post(STOP, {"slug": "koboldcpp"})
        assert r.status_code == 200, r.text
        assert json.loads(r.text)["message"] == f"KoboldCpp stopped (pids [{holder.pid}])", r.text
        assert wait_dead(holder) is not None, "the port holder was not stopped"
    finally:
        kill(holder)
        sh.close()
