"""The front door's locality stamps (regression, 2027-01-01).

The day the Rust shell took :3000 from Next, `rust-live.sh verify` went red: an
unpaired caller on the LAN got 200 from the shell where Next had answered 403.

Cause: app.py's gate decides LOCALITY from the socket peer plus
X-Forwarded-For, and Next's rewrite appended the caller's peer to XFF on every
hop. The Rust relay forwarded a client's XFF but never appended itself, so
every caller looked like the loopback hop between the shell and Flask. With no
network password configured this box's gate falls back to "localhost only",
which is decided from socket + XFF alone — so routes the shell answers from its
own state (/api/services, /api/peers, /api/installer/status, /api/autostart)
answered the LAN, and routes it relays did too.

This file pins both halves: the relay writes the chain, and a locally answered
route asks the backend before it answers. It needs the live backend (the gate
under test is app.py's), and it never writes: the four routes below are reads.
"""

import os
import socket
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")
BACKEND = os.environ.get("PARITY_BACKEND", "http://127.0.0.1:9000")
CONFIG_DIR = os.environ.get(
    "PARITY_CONFIG_DIR", os.path.expanduser("~/LLM-Manager/config")
)

# A non-local address in XFF marks the caller remote: it is the only way to be
# a "remote caller" from this machine, and app.py treats XFF in one direction
# only (it can mark remote, never local), so this cannot buy locality.
REMOTE = {"X-Forwarded-For": "192.168.1.99"}


def backend_up() -> bool:
    host, port = BACKEND.rsplit("//", 1)[-1].split(":")
    try:
        with socket.create_connection((host, int(port)), timeout=2):
            return True
    except OSError:
        return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


BACKEND_REPO = os.environ.get(
    "PARITY_BACKEND_REPO", os.path.expanduser("~/LLM-Manager")
)

# Ownership flags the shell would act on if inherited from the unit's env: a
# test shell must not start a second crash supervisor, peer poller or job
# engine beside the live one. They are dropped, not blanked.
INHERITED_OWNERSHIP = [
    "MANAGER_WATCHDOG_OWNER", "MANAGER_PEERS_OWNER", "MANAGER_JOBS_OWNER",
    "MANAGER_LEDGER_OWNER", "MANAGER_COMFYUI_OWNER", "MANAGER_GALLERY_OWNER",
    "MANAGER_LAUNCHER_OWNER", "MANAGER_MODELMAP_OWNER", "MANAGER_OPENVIKING_OWNER",
    # The Paiton/Radiance media routes answer with docker commands the moment
    # this is set, and this box serves traffic: never let it come from the dev
    # environment. The one test that wants it sets it deliberately, with docker
    # off PATH.
    "MANAGER_MEDIA_OWNER",
]


@pytest.fixture(scope="module")
def shell():
    if not os.access(BIN, os.X_OK):
        pytest.skip(f"no release shell at {BIN} — cargo build --release -p manager first")
    if not backend_up():
        pytest.skip(f"the gate under test lives in the backend ({BACKEND})")
    port = free_port()
    env = dict(os.environ)
    for key in INHERITED_OWNERSHIP:
        env.pop(key, None)
    env.update(
        {
            "SHELL_PORT": str(port),
            "SHELL_HOST": "127.0.0.1",
            "BACKEND_ORIGIN": BACKEND,
            "STATIC_DIR": os.path.join(REPO, "frontend", "out"),
            "MANAGER_REPO_DIR": BACKEND_REPO,
            "LLM_MANAGER_CONFIG_DIR": CONFIG_DIR,
            "LLM_MANAGER_DASHBOARD_PORT": "3000",
        }
    )
    log = open(os.devnull, "w")
    proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if requests.get(f"{base}/.shell/info", timeout=1).ok:
                break
        except requests.RequestException:
            time.sleep(0.25)
    else:
        proc.terminate()
        pytest.skip("shell did not come up")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.mark.parametrize(
    "route",
    [
        "/api/services",
        "/api/installer/status",
        "/api/autostart",
        "/api/peers",
        # The second sweep (2027-01-02): the routes the shell answers from
        # their own state with no gate call in the handler at all. Python's
        # before_request covers every /api/ path, so relaying them was enough
        # to gate them — answering them was not.
        "/api/watchdog",
        "/api/models/map",
        "/api/models/map/system",
        "/api/models/scan",
        "/api/tailscale/status",
        "/api/installer/searxng/engines",
        "/api/installer/openviking/mode",
        # third sweep, same day: a read the shell answers from its own state
        "/api/alerts",
    ],
)
def test_owner_machine_still_sees_everything(shell, route):
    """The fix must not lock the box out of its own dashboard."""
    r = requests.get(f"{shell}{route}", timeout=10)
    assert r.status_code == 200, (route, r.status_code, r.text[:200])


@pytest.mark.parametrize(
    "route",
    [
        "/api/services",
        "/api/installer/status",
        "/api/autostart",
        "/api/peers",
        "/api/alerts",
        "/api/watchdog",
        "/api/models/map",
        "/api/models/map/system",
        "/api/models/scan",
        "/api/tailscale/status",
        "/api/installer/searxng/engines",
        "/api/installer/openviking/mode",
    ],
)
def test_remote_caller_is_refused(shell, route):
    """A caller the gate marks remote gets the backend's 403, whether the route
    was relayed or answered from the shell's own state."""
    r = requests.get(f"{shell}{route}", headers=REMOTE, timeout=10)
    assert r.status_code == 403, (route, r.status_code, r.text[:300])


def test_remote_caller_cannot_start_a_write(shell):
    """The writes the sweep found unguarded (plan §10): refused before any of
    them touch a container or a service. The body is empty on purpose — if the
    gate ever opened, the handler's own validation would stop it, so this
    assertion cannot be satisfied by a side effect."""
    r = requests.post(f"{shell}/api/media/stop", headers=REMOTE, json={}, timeout=10)
    assert r.status_code == 403, (r.status_code, r.text[:300])


@pytest.fixture(scope="module")
def shell_media_owner():
    """The shell WITH the media owner flag on and docker off PATH.

    The Paiton Stop/Restart routes cannot be probed on a running box: with the
    flag off they relay and Flask runs the sweep, with it on the shell runs the
    sweep. Hiding docker makes both paths safe, and the answer identifies which
    one answered: the shell says 'docker not found', Flask would say 'no running
    paiton containers' or 'stopped N container(s)' because docker is on its PATH.
    """
    if not os.access(BIN, os.X_OK):
        pytest.skip(f"no release shell at {BIN} — cargo build --release -p manager first")
    if not backend_up():
        pytest.skip(f"the gate under test lives in the backend ({BACKEND})")
    port = free_port()
    env = dict(os.environ)
    for key in INHERITED_OWNERSHIP:
        env.pop(key, None)
    env.update(
        {
            "SHELL_PORT": str(port),
            "SHELL_HOST": "127.0.0.1",
            "BACKEND_ORIGIN": BACKEND,
            "STATIC_DIR": os.path.join(REPO, "frontend", "out"),
            "MANAGER_REPO_DIR": BACKEND_REPO,
            "LLM_MANAGER_CONFIG_DIR": CONFIG_DIR,
            "LLM_MANAGER_DASHBOARD_PORT": "3000",
            "MANAGER_MEDIA_OWNER": "shell",
            "PATH": "/nonexistent",
        }
    )
    log = open(os.devnull, "w")
    proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if requests.get(f"{base}/.shell/info", timeout=1).ok:
                break
        except requests.RequestException:
            time.sleep(0.25)
    else:
        proc.terminate()
        pytest.skip("shell did not come up")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


PAITON_ENDPOINTS = ("/api/installer/paiton/stop", "/api/installer/paiton/restart")
# update joins the refusal list but not the local-answer list: its local half
# would run a real 'git pull --ff-only' against the plugin repo this box serves
# inference from, so that half is pinned by unit tests instead.
PAITON_WRITE_ENDPOINTS = PAITON_ENDPOINTS + ("/api/installer/paiton/update",)


@pytest.mark.parametrize("route", PAITON_WRITE_ENDPOINTS)
def test_paiton_endpoint_write_refused_before_any_docker(shell_media_owner, route):
    """Registered locally, so Flask's before_request is no longer in the path:
    the handler has to gate itself, and a remote caller must never reach the
    docker sweep or the git pull. PATH is off in this fixture, so even a gate
    regression answers at home instead of relaying to Flask."""
    r = requests.post(f"{shell_media_owner}{route}", headers=REMOTE, json={}, timeout=10)
    assert r.status_code == 403, (route, r.status_code, r.text[:300])


@pytest.mark.parametrize("route", PAITON_ENDPOINTS)
def test_paiton_endpoint_answered_locally_when_owner(shell_media_owner, route):
    """Owner + media owner => the shell answers (here: 'docker not found').
    A relay would carry Flask's wording, so this pins the flip itself."""
    r = requests.post(f"{shell_media_owner}{route}", json={}, timeout=10)
    assert r.status_code == 200, (route, r.status_code, r.text[:300])
    body = r.json()
    assert body == {"success": False, "message": "docker not found"}, (route, body)


def test_vcc_engine_write_is_gated(shell):
    """A route whose gate is the older serve_local_write_choice helper still has
    to refuse a remote caller before the hermes CLI subprocess. The engine value
    is deliberately invalid: even if the wall ever opened, no profile config is
    written and nothing on this box changes."""
    r = requests.post(
        f"{shell}/api/installer/vcc/engine", headers=REMOTE, json={"engine": "nope"}, timeout=10
    )
    assert r.status_code == 403, (r.status_code, r.text[:300])


def test_vcc_engine_owner_answer_matches_python_byte_for_byte(shell):
    """The shell answers this one from its own CLI port: Flask's reject text,
    including the Python repr of the bad value."""
    r = requests.post(f"{shell}/api/installer/vcc/engine", json={"engine": "nope"}, timeout=10)
    assert r.status_code == 400, (r.status_code, r.text[:300])
    assert r.json() == {
        "success": False,
        "message": "unknown engine: 'nope' (vcc | compressor)",
    }, r.text[:300]


def test_exempt_route_stays_open(shell):
    """The login screen reads /api/auth/status before anyone has a password, so
    app.py exempts it; the shell must not gate it into an unusable first run."""
    r = requests.get(f"{shell}/api/auth/status", headers=REMOTE, timeout=10)
    assert r.status_code == 200, (r.status_code, r.text[:200])
    assert r.json().get("success") is True


def test_bearer_download_route_stays_open(shell):
    """/api/fs/<slug>/<token> carries its credential in the path (app.py exempts
    it from the token wall and checks the token in the handler); the shell must
    not add a gate that the Python stack never had."""
    r = requests.get(f"{shell}/api/fs/nosuchslug/nosuchtoken", headers=REMOTE, timeout=10)
    assert r.status_code != 403, r.text[:300]
