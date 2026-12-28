"""Phase D.13 parity: the shell re-runs app.py's front door for its OWN answers.

The hole this closes was measured on the live deployment while auditing D.11:
a plain LAN curl of /api/backups and /api/settings on :3000 returned full
data with no token, and a cross-site browser fetch passed straight through —
because app.py's gate only runs inside the Flask process, and Phases D.2-D.12
moved those routes INTO the shell.

Two proofs:

A. LIVE FRONT DOOR. For each wall variant (plain, cross-site, evil Origin,
   rebinding Host, XFF-marked remote) the SAME GET goes to the live backend
   and through the shell; status and body bytes must agree. Whatever the
   gate decides, the shell must reflect — denies byte-for-byte, allows
   byte-for-byte.

B. BACKEND-DOWN FALLBACK. With nothing behind it the shell decides alone:
   loopback callers get the local answers (that is why they exist), and any
   caller XFF marks remote gets the gate's wall text — exact flask-json
   bytes — with the message chosen by whether a network key exists.
"""

import json
import os
import socket
import subprocess
import tempfile
import time

import pytest

requests = pytest.importorskip("requests")


def home_keys(path):
    """HOME on POSIX, USERPROFILE on Windows — the variable the OS's expanduser
    actually reads (ntpath never consults HOME)."""
    return {"USERPROFILE": str(path)} if os.name == "nt" else {"HOME": str(path)}

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")
BACKEND = os.environ.get("PARITY_BACKEND", "http://127.0.0.1:9000")
REAL_CONFIG_DIR = os.environ.get(
    "PARITY_CONFIG_DIR", os.path.expanduser("~/.local/share/llm-manager/config")
)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Shell:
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


def flask_bytes(payload) -> bytes:
    """The exact bytes Flask's jsonify sends (sorted keys, compact separators,
    ensure_ascii) — same oracle the D.x parity tests use."""
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    ).encode()


# ---------------------------------------------------------------------------
# A. the live gate and the shell must say the same thing
# ---------------------------------------------------------------------------

VARIANTS = {
    "plain": {},
    "cross-site": {"Sec-Fetch-Site": "cross-site"},
    "evil-origin": {"Origin": "http://evil.example"},
    "rebinding-host": {"Host": "evil.example:9000"},
    # NOTE: no xff variant here. A direct-to-backend XFF and a shell-relayed
    # one are DIFFERENT trust contexts by design: the relay adds the
    # x-manager-proxy/x-manager-remote stamps the gate reads (app.py:314),
    # so 'XFF marks the caller remote' fires on the proxied path only. The
    # shell's XFF behaviour is pinned exactly in the backend-down tests below.
}


@pytest.mark.parametrize("variant", sorted(VARIANTS))
@pytest.mark.parametrize("path", ["/api/backups", "/api/settings"])
def test_front_door_agrees_with_live_gate(variant, path):
    """Same GET to the backend and through the shell: same status, same bytes.

    A deny must match exactly (message text is user-facing), and an allow
    must too (the shell answers some of these locally with flask_json).
    """
    hdrs = dict(VARIANTS[variant])
    try:
        direct = requests.get(BACKEND + path, headers=hdrs, timeout=5)
    except requests.RequestException as exc:
        pytest.skip(f"backend not answering: {exc}")

    with Shell(BACKEND, REAL_CONFIG_DIR, drop_env=("MANAGER_TOKEN",)) as sh:
        # the shell's Host override must name ITS port, not the backend's —
        # the rebinding guard compares against the receiver either way.
        sh_hdrs = dict(hdrs)
        if "Host" in sh_hdrs:
            sh_hdrs["Host"] = f"evil.example:{sh.port}"
        through = requests.get(sh.base + path, headers=sh_hdrs, timeout=10)

    assert through.status_code == direct.status_code, (
        f"{variant} {path}: shell {through.status_code} vs gate "
        f"{direct.status_code}: {through.text[:200]!r} vs {direct.text[:200]!r}"
    )
    assert through.content == direct.content, (
        f"{variant} {path}: body bytes differ\nshell: {through.content[:300]!r}\n"
        f"gate:  {direct.content[:300]!r}"
    )


def test_plain_loopback_allow_untouched():
    """The dashboard's own polls (loopback, same-origin) must keep working."""
    with Shell(BACKEND, REAL_CONFIG_DIR, drop_env=("MANAGER_TOKEN",)) as sh:
        for path in ("/api/backups", "/api/settings", "/api/services", "/api/system"):
            r = requests.get(sh.base + path, timeout=10)
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:200]}"


# ---------------------------------------------------------------------------
# B. backend down: the shell decides alone, localhost only for remote-ish
# ---------------------------------------------------------------------------

def closed_port() -> int:
    p = free_port()  # bound, then released: nothing listens
    return p


def test_backend_down_local_still_served():
    with tempfile.TemporaryDirectory() as tmp:
        with Shell(
            f"http://127.0.0.1:{closed_port()}",
            tmp,
            drop_env=("MANAGER_TOKEN", "MANAGER_WALL_LOCAL_BROWSER"),
        ) as sh:
            r = requests.get(sh.base + "/api/backups", timeout=10)
            assert r.status_code == 200, r.text[:200]


def test_backend_down_xff_remote_denied_no_key():
    with tempfile.TemporaryDirectory() as tmp:
        # HOME=tmp: no auth.json. MANAGER_REPO_DIR=tmp: the real repo's
        # config/security.env (gitignored, holds this box's live token) must
        # not make a key look active in a test that pins the NO-key wording.
        # HOME on POSIX, USERPROFILE on Windows: the key the shell's home rule
        # actually reads (ntpath.expanduser never looks at HOME).
        env = dict(home_keys(tmp), MANAGER_REPO_DIR=tmp)
        with Shell(
            f"http://127.0.0.1:{closed_port()}",
            tmp,
            extra_env=env,
            drop_env=("MANAGER_TOKEN", "MANAGER_WALL_LOCAL_BROWSER"),
        ) as sh:
            r = requests.get(
                sh.base + "/api/backups",
                headers={"X-Forwarded-For": "8.8.8.8"},
                timeout=10,
            )
            assert r.status_code == 403
            assert r.content == flask_bytes(
                {
                    "success": False,
                    "message": (
                        "This Manager has no network password set, so it only "
                        "serves localhost. Set one (Networking card) to allow "
                        "LAN/tailnet access."
                    ),
                }
            ), r.content


def test_backend_down_xff_remote_denied_with_key():
    with tempfile.TemporaryDirectory() as tmp:
        with Shell(
            f"http://127.0.0.1:{closed_port()}",
            tmp,
            extra_env={"MANAGER_TOKEN": "let-test-token"},
            drop_env=("MANAGER_WALL_LOCAL_BROWSER",),
        ) as sh:
            r = requests.get(
                sh.base + "/api/backups",
                headers={"X-Forwarded-For": "8.8.8.8"},
                timeout=10,
            )
            assert r.status_code == 403
            # app.py's prompt is STATIC: literal <host>/<dashboard-port>
            # placeholders, never the shell's own address interpolated in.
            assert r.content == flask_bytes(
                {
                    "success": False,
                    "message": (
                        "Manager password required \u2014 open the dashboard "
                        "once as http://<host>:<dashboard-port>/?token="
                        "<password> (set one under Networking \u2192 Tailscale)"
                    ),
                }
            ), r.content


def test_backend_down_cross_site_denied_exact_bytes():
    with tempfile.TemporaryDirectory() as tmp:
        with Shell(
            f"http://127.0.0.1:{closed_port()}",
            tmp,
            drop_env=("MANAGER_TOKEN", "MANAGER_WALL_LOCAL_BROWSER"),
        ) as sh:
            r = requests.get(
                sh.base + "/api/services",
                headers={"Sec-Fetch-Site": "cross-site"},
                timeout=10,
            )
            assert r.status_code == 403
            assert r.content == flask_bytes(
                {"success": False, "message": "blocked: cross-site browser request"}
            ), r.content
