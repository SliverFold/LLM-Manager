"""Phase Q.12 contract: the media cards' Start button runs in the Rust shell.

  * POST /api/media/backend/start (app.py:17560) for the 13 web-UI backend cards
    — resolve the slug, require the install, refuse DiffRhythm (no server), pick
    the GPU, hand the backend its catalog port, and for the LLM-serving backends
    require a downloaded catalog model;
  * the order of the refusals is the contract, because every one of them is a
    different message on the card: slug -> installed -> DiffRhythm -> litellm
    router -> gpu coercion -> port -> model -> Basalt-on-Windows venv -> launch
    command -> LISTENING port -> spawn. `gpu` is coerced, never rejected: a
    missing, string, negative or `True` gpu becomes 0 (app.py:17584
    `not isinstance(gpu, int) or isinstance(gpu, bool) or gpu < 0`), and the
    coerced value is what the response echoes AND what CUDA/HIP_VISIBLE_DEVICES
    carries;
  * the success body is {success, pid, gpu, url, message}: `url` is
    http://127.0.0.1:<port>/ or None for a portless backend, and the message
    names the stack the box really has — "GPU 0" only while
    `installer.host_gpu_vendor()` says amd/nvidia/intel, else "CPU" (the row a
    Windows guest with only a basic display adapter used to show "GPU 0" next to
    a status row that said vendor cpu);
  * a launch failure is a 500 whose text is python's OSError form,
    `[Errno N] <strerror>: '<path>'` — the path is the log file when the log
    could not be opened and argv[0] when execve itself failed, because both
    happen inside the same `try` (app.py:17625);
  * LAUNCHED_MEDIA_PIDS and MEDIA_RUN_SINCE are written at the same moment, so
    the paired Stop (phase Q.11) can find a backend that never opens a port;
  * MANAGER_MEDIA_OWNER off/unset relays byte-for-byte, and the `litellm` slug
    relays EVEN with the flag on: python's Start re-arms `_GATEWAY_KEEP
    ['suppressed'] = False` and regenerates config.yaml from live Manager state
    (app.py:17578), and that state lives in the Flask process.

Everything runs against a sandbox HOME: MEDIA_BACKENDS[*]['dir'] is `~/...` and
`installer.detect_media_backend` expandusers it, so HOME decides the install
check, the launch cwd, the model dirs and ~/logs/<slug>.log for BOTH sides. A
successful Start really does launch — the executable is a shell script that
sits still, named exactly the tell the installer detects, and it is killed in
the test that made it. `litellm` is never handed to either side: this box runs
the real gateway.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q12.py
(from the repo root — tests/conftest.py's autouse fixture imports app.)
"""
import json
import os
import socket
import stat
import subprocess
import time
from pathlib import Path

import pytest

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent
START = "/api/media/backend/start"
STOP = "/api/media/backend/stop"


def make_shell(tmp_path, monkeypatch, media_owner):
    if media_owner:
        monkeypatch.setenv("MANAGER_MEDIA_OWNER", "shell")
    else:
        monkeypatch.delenv("MANAGER_MEDIA_OWNER", raising=False)
    return Shell(tmp_path, f"q12-{tmp_path.name[-8:]}", jobs_owner=False, scripts={})


def sandbox_home(sh, monkeypatch):
    """Point the in-process Flask oracle at the same HOME the shell process got,
    so expanduser resolves one sandbox on both sides."""
    monkeypatch.setenv("HOME", str(sh.home))
    monkeypatch.setenv("USERPROFILE", str(sh.home))  # pc.home_dir() on Windows
    return sh.home


def install(sh, rel, name, body=None):
    """Create the tell `detect_media_backend` looks for under the sandbox HOME.
    `body=None` leaves a plain empty file (installed, but execve will fail);
    `body` writes an executable script that stays alive."""
    p = sh.home / rel / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if body is None:
        p.write_bytes(b"")
    else:
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return p


def free_port(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def hold_port(port):
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


def py_start(appmod, payload):
    return appmod.app.test_client().post(
        START, data=json.dumps(payload), content_type="application/json")


def py_stop(appmod, payload):
    return appmod.app.test_client().post(
        STOP, data=json.dumps(payload), content_type="application/json")


def app_module():
    return pytest.importorskip("app")


@pytest.fixture(autouse=True)
def _py_launch_records_stay_in_this_file(monkeypatch):
    """app.py:17631 writes every Python-side launch into
    installer.LAUNCHED_MEDIA_PIDS, a module dict that outlives this file in a
    whole-suite run. A portless slug left there with a live pid answers
    installer._media_backend_running -> True, so test_windows_port_probe's
    "exactly one media backend is running" counted this file's leftover
    `sleep 300` as a second backend. Swap in a per-test dict and reap what lands
    in it (the child is the test process's own, so nobody else waits on it)."""
    appmod = app_module()
    launched = {}
    monkeypatch.setattr(appmod.installer, "LAUNCHED_MEDIA_PIDS", launched)
    yield
    for pid in list(launched.values()):
        _kill_by_pid(pid)
    launched.clear()


def settle_port(port):
    """`installer._port_listening` answers from a shared listener snapshot that
    lives 3 s (app.py:5130 ttl), and app.py's own pollers ask about every
    backend port every cycle — so an answer about to be used may be three
    seconds old on BOTH sides. Re-ask with ttl=0, then wait the cache out."""
    import installer as _i
    _i._port_listening(port, ttl=0)
    time.sleep(4.0)


def digits_stripped(text):
    out, run = [], ""
    for ch in text:
        if ch.isdigit():
            run += ch
        else:
            if run:
                out.append("#")
                run = ""
            out.append(ch)
    if run:
        out.append("#")
    return "".join(out)


# --- relay halves ------------------------------------------------------------

def test_flag_off_relays_the_start_byte_for_byte(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=False)
    try:
        r = sh.post(START, {"slug": "invokeai", "gpu": 1})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), r.text
        assert sh.backend.seen == [(START, b'{"slug": "invokeai", "gpu": 1}')], sh.backend.seen
    finally:
        sh.close()


def test_the_gateway_slug_relays_even_with_the_flag_on(tmp_path, monkeypatch):
    """Not laziness: Start re-arms the keep-alive rail and rewrites the router
    from live Manager state, and both of those live in the Flask process."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    try:
        r = sh.post(START, {"slug": "litellm"})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({
            "success": True, "job": "vllm-model-1767000000",
            "log_file": "/home/j/logs/vllm_model_1767000000.log",
        }), r.text
        assert sh.backend.seen == [(START, b'{"slug": "litellm"}')], sh.backend.seen
    finally:
        sh.close()


# --- the 400 halves, against app.py's own route ------------------------------

def test_unknown_slug_matches_pythons_400_byte_for_byte(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    appmod = app_module()
    try:
        for payload in ({"slug": "nope"}, {}, {"slug": None}, {"slug": ""}):
            pr = py_start(appmod, payload)
            sr = sh.post(START, payload)
            assert pr.status_code == 400, pr.get_data(as_text=True)
            assert sr.status_code == 400, sr.text
            assert sr.text == pr.get_data(as_text=True), payload
    finally:
        sh.close()


def test_a_slug_that_is_not_a_string_crashes_like_python(tmp_path, monkeypatch):
    """`or ''` swallows falsy values, but a truthy list/dict reaches
    `installer.MEDIA_BACKENDS.get(...)` and raises TypeError (unhashable) before
    any message exists, and app.py's error handler turns that into its JSON
    crash envelope. A number is hashable, so it survives to the 400 with the
    number printed in the message."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    appmod = app_module()
    try:
        for payload in ({"slug": 5}, {"slug": True}, {"slug": ["invokeai"]},
                        {"slug": {"slug": "invokeai"}}):
            pr = py_start(appmod, payload)
            sr = sh.post(START, payload)
            assert sr.status_code == pr.status_code, (
                payload, pr.get_data(as_text=True), sr.text)
            if pr.status_code == 500:
                assert "TypeError" in sr.text, (payload, sr.text[:400])
                assert sr.text == pr.get_data(as_text=True), payload
            else:
                assert sr.text == pr.get_data(as_text=True), payload
    finally:
        sh.close()


def test_not_installed_names_the_installer_card(tmp_path, monkeypatch):
    """No sandbox dir, no tell: python's message names the card, and the
    refusal comes before any port or model question."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    sandbox_home(sh, monkeypatch)
    appmod = app_module()
    try:
        specs = appmod.installer.MEDIA_BACKENDS
        for slug in ("invokeai", "koboldcpp", "llamafile", "localai"):
            pr = py_start(appmod, {"slug": slug})
            sr = sh.post(START, {"slug": slug})
            assert pr.status_code == 400, pr.get_data(as_text=True)
            assert sr.status_code == 400, sr.text
            assert sr.text == pr.get_data(as_text=True), slug
            assert specs[slug]["name"] in pr.get_data(as_text=True), slug
            assert "not installed" in pr.get_data(as_text=True), slug
    finally:
        sh.close()


def test_diffrhythm_is_installed_but_has_no_server(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    home = sandbox_home(sh, monkeypatch)
    appmod = app_module()
    try:
        rel = appmod.installer.MEDIA_BACKENDS["diffrhythm"]["dir"].replace("~/", "")
        install(sh, f"{rel}/infer", "infer.py")  # detect_media_backend's tell
        assert (home / rel / "infer" / "infer.py").exists()
        pr = py_start(appmod, {"slug": "diffrhythm"})
        sr = sh.post(START, {"slug": "diffrhythm"})
        assert pr.status_code == 400, pr.get_data(as_text=True)
        assert sr.status_code == 400, sr.text
        assert sr.text == pr.get_data(as_text=True)
        assert "no server" in pr.get_data(as_text=True)
    finally:
        sh.close()


def test_an_llm_backend_needs_a_downloaded_model(tmp_path, monkeypatch):
    """The binary is there, the model catalog is empty: the refusal is the model
    card, and it comes BEFORE the port check (app.py:17594 runs before 17616) —
    a backend whose port is already taken still says "needs a model". LocalAI is
    deliberately NOT used here: it has no `llm` flag, since it auto-loads
    whatever sits in its models dir, so it never asks this question. The oracle
    process shares this box's real catalog through app.py's pollers, so the empty
    answer is pinned by patching the listing on that side; the shell needs no
    patch — it resolves the same question under the sandbox HOME."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    sandbox_home(sh, monkeypatch)
    appmod = app_module()
    holder = None
    try:
        install(sh, "koboldcpp", "koboldcpp")  # detect_media_backend's first name
        monkeypatch.setattr(appmod.installer, "list_media_models",
                            lambda slug, params=None: {"models": []})
        port = appmod.installer.MEDIA_BACKENDS["koboldcpp"]["port"]
        holder = hold_port(port)
        settle_port(port)
        pr = py_start(appmod, {"slug": "koboldcpp"})
        sr = sh.post(START, {"slug": "koboldcpp"})
        assert pr.status_code == 400, pr.get_data(as_text=True)
        assert sr.status_code == 400, sr.text
        assert sr.text == pr.get_data(as_text=True)
        assert "needs a model" in pr.get_data(as_text=True)
    finally:
        if holder:
            holder.close()
        sh.close()


def test_port_in_use_is_named_before_anything_launches(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    sandbox_home(sh, monkeypatch)
    appmod = app_module()
    holder = None
    try:
        install(sh, "invokeai/.venv/bin", "invokeai-web")  # detect tell == launch target
        port = appmod.installer.MEDIA_BACKENDS["invokeai"]["port"]
        if not free_port(port) and holder is None:
            pytest.skip(f"port {port} is already held by something on this box")
        holder = hold_port(port)
        settle_port(port)
        pr = py_start(appmod, {"slug": "invokeai"})
        sr = sh.post(START, {"slug": "invokeai"})
        assert pr.status_code == 400, pr.get_data(as_text=True)
        assert sr.status_code == 400, sr.text
        assert sr.text == pr.get_data(as_text=True)
        assert f"Port {port} is already in use" in pr.get_data(as_text=True)
    finally:
        if holder:
            holder.close()
        sh.close()


def test_gpu_is_coerced_and_the_child_sees_the_coerced_index(tmp_path, monkeypatch):
    """python coerces rather than validates (app.py:17584), echoes the coerced
    value in the body, and exports it as CUDA/HIP_VISIBLE_DEVICES. `True` is a
    bool, not a count, so it becomes 0; so does a string, a negative, a float, a
    dict and a list."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    sandbox_home(sh, monkeypatch)
    appmod = app_module()
    port = appmod.installer.MEDIA_BACKENDS["invokeai"]["port"]
    if not free_port(port):
        sh.close()
        pytest.skip(f"port {port} is already held by something on this box")
    pids = []
    try:
        settle_port(port)
        install(sh, "invokeai/.venv/bin", "invokeai-web", body=SLEEP_SCRIPT)
        for gpu in ("2", -1, True, None):
            pr = py_start(appmod, {"slug": "invokeai", "gpu": gpu})
            sr = sh.post(START, {"slug": "invokeai", "gpu": gpu})
            assert pr.status_code == 200, pr.get_data(as_text=True)
            assert sr.status_code == 200, sr.text
            pbody, sbody = pr.get_json(), json.loads(sr.text)
            pids += [pbody["pid"], sbody["pid"]]
            assert pbody["gpu"] == sbody["gpu"] == 0, gpu
            assert digits_stripped(sbody["message"]) == digits_stripped(pbody["message"]), gpu
        # what the shell actually exported to the child
        env = _environ(pids[-1])
        assert env.get("CUDA_VISIBLE_DEVICES") == "0", env
        assert env.get("HIP_VISIBLE_DEVICES") == "0", env
    finally:
        for pid in pids:
            _kill_by_pid(pid)
        sh.close()


def _environ(pid):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out = {}
    for kv in raw.split(b"\0"):
        if b"=" in kv:
            k, v = kv.split(b"=", 1)
            out[k.decode()] = v.decode(errors="replace")
    return out


# --- a real launch, both sides ----------------------------------------------

SLEEP_SCRIPT = "#!/bin/sh\nsleep 300\n"


def test_a_start_launches_and_matches_pythons_body(tmp_path, monkeypatch):
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    home = sandbox_home(sh, monkeypatch)
    appmod = app_module()
    proc = None
    port = appmod.installer.MEDIA_BACKENDS["invokeai"]["port"]
    if not free_port(port):
        sh.close()
        pytest.skip(f"port {port} is already held by something on this box")
    try:
        settle_port(port)
        install(sh, "invokeai/.venv/bin", "invokeai-web", body=SLEEP_SCRIPT)
        pr = py_start(appmod, {"slug": "invokeai", "gpu": 0})
        assert pr.status_code == 200, pr.get_data(as_text=True)
        pbody = pr.get_json()
        proc = _adopt(pbody["pid"])
        sr = sh.post(START, {"slug": "invokeai", "gpu": 0})
        assert sr.status_code == 200, sr.text
        sbody = json.loads(sr.text)
        # every field but the pid is identical, and the message is the same
        # sentence with a different number in it
        assert sbody["success"] is True and pbody["success"] is True
        assert sbody["gpu"] == pbody["gpu"] == 0
        assert sbody["url"] == pbody["url"] == f"http://127.0.0.1:{port}/"
        assert digits_stripped(sbody["message"]) == digits_stripped(pbody["message"])
        assert sbody["message"].startswith(pbody["message"].split("(pid")[0])
        # the shell's own pid is alive and it is the script we wrote
        assert _alive(sbody["pid"]), sbody
        assert str(home / "invokeai" / ".venv" / "bin" / "invokeai-web") in _cmdline(sbody["pid"])
        # ... and the launch is recorded where the paired Stop reads it
        assert (home / "logs" / "invokeai.log").exists()
        st = sh.post(STOP, {"slug": "invokeai"})
        assert st.status_code == 200, st.text
        assert f"[{sbody['pid']}]" in st.text, st.text  # "stopped (pids [N])"
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and _alive(sbody["pid"]):
            time.sleep(0.15)
        assert not _alive(sbody["pid"]), "the paired Stop did not stop what Start launched"
    finally:
        if proc:
            _kill(proc)
        sh.close()


def test_a_start_for_a_portless_backend_returns_url_none(tmp_path, monkeypatch):
    """The portless slugs answer with url: None and put the pid only in the
    message and LAUNCHED_MEDIA_PIDS — the paired Stop must still find them."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    home = sandbox_home(sh, monkeypatch)
    appmod = app_module()
    portless = [s for s, spec in appmod.installer.MEDIA_BACKENDS.items()
                if not spec.get("port") and s not in ("litellm", "diffrhythm")]
    if not portless:
        sh.close()
        pytest.skip("no portless startable backend on this box")
    launched = []
    try:
        for slug in portless:
            tell = _tell_for(appmod, slug)
            if tell is None:
                continue
            p = home / tell
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(SLEEP_SCRIPT)
            p.chmod(p.stat().st_mode | 0o111)
            sr = sh.post(START, {"slug": slug})
            pr = py_start(appmod, {"slug": slug})
            assert sr.status_code == pr.status_code, (slug, pr.get_data(as_text=True), sr.text)
            if sr.status_code == 200:
                sbody = json.loads(sr.text)
                assert sbody["url"] is None, slug
                assert digits_stripped(sbody["message"]) == digits_stripped(pr.get_json()["message"])
                launched.append(sbody["pid"])
                st = sh.post(STOP, {"slug": slug})
                assert st.status_code == 200, st.text
                assert f"[{sbody['pid']}]" in st.text, st.text
            else:
                assert sr.text == pr.get_data(as_text=True), slug
        assert launched, f"nothing portless launched: {portless}"
    finally:
        for pid in launched:
            _kill_by_pid(pid)
        sh.close()


def test_a_launch_that_execve_refuses_is_a_500_with_pythons_errno_text(tmp_path, monkeypatch):
    """An installed tell that execve cannot run (here: an empty file, so ENOEXEC
    / EACCES) is python's OSError text, not a stack trace of our own."""
    sh = make_shell(tmp_path, monkeypatch, media_owner=True)
    sandbox_home(sh, monkeypatch)
    appmod = app_module()
    port = appmod.installer.MEDIA_BACKENDS["invokeai"]["port"]
    if not free_port(port):
        sh.close()
        pytest.skip(f"port {port} is already held by something on this box")
    try:
        settle_port(port)
        install(sh, "invokeai/.venv/bin", "invokeai-web")  # installed, not runnable
        pr = py_start(appmod, {"slug": "invokeai"})
        sr = sh.post(START, {"slug": "invokeai"})
        assert pr.status_code == 500, pr.get_data(as_text=True)
        assert sr.status_code == 500, sr.text
        pb = json.loads(pr.get_data(as_text=True)) if pr.get_data().startswith(b"{") else None
        if pb is None:
            # Flask's crash page: html, not json. Pin the shape of the failure
            # rather than the html.
            assert "Failed to launch" in pr.get_data(as_text=True) or "Traceback" in pr.get_data(as_text=True)
            assert "Failed to launch" in sr.text
        else:
            assert sr.text == pr.get_data(as_text=True)
        assert "[Errno" in sr.text, sr.text
    finally:
        sh.close()


# --- little /proc helpers ----------------------------------------------------

def _alive(pid):
    """A launched backend is a child of the shell (or of this test process) and
    neither waits on it eagerly, so a stopped one sits in the process table as a
    zombie. pc.pid_alive() is the legal probe: it answers False for a zombie
    (psutil.pid_exists and not _zombie) and never goes through os.kill, which on
    Windows is TerminateProcess — the probe would kill what it asked about."""
    import platform_compat as pc
    return pc.pid_alive(pid)


def _cmdline(pid):
    """A shebang script runs as `/bin/sh <path>`, so argv carries the path in
    the second slot -- join it all and look for the script."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return "\0".join(a.decode(errors="replace") for a in raw.split(b"\0") if a)


def _adopt(pid):
    """A handle on a process this test caused but did not spawn."""
    class Adopted:
        def __init__(self, pid):
            self.pid = pid

        def poll(self):
            return None if _alive(self.pid) else 0

    return Adopted(pid)


def _kill(proc):
    _kill_by_pid(proc.pid)


def _kill_by_pid(pid):
    try:
        os.kill(pid, 9)
    except OSError:
        return
    for _ in range(80):
        if not _alive(pid):
            return
        time.sleep(0.1)


def _tell_for(appmod, slug):
    """The path detect_media_backend uses for `slug`, relative to HOME, when one
    plain file is enough to claim the install."""
    spec = appmod.installer.MEDIA_BACKENDS[slug]
    rel = spec["dir"].replace("~/", "")
    # one plain file is enough to claim these installs; `fugue` is the AppImage
    # itself (our installer saves it under that bare name, app.py:17425)
    single = {"wangp": "wgp.py", "musicgpt": "musicgpt", "llamafile": "llamafile",
              "fugue": "fugue"}
    if slug in single:
        from installer import pc
        name = single[slug]
        return f"{rel}/{name if slug == 'fugue' else pc.exe_name(name)}"
    return None
