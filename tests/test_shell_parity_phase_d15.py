"""Phase D.15 parity: the Networking card's GETs answered by the shell.

  GET /api/auth/status    (gate-exempt booleans: source, local, chat_pw_set)
  GET /api/phone-access   (security.env facts + systemd unit check)
  GET /api/network-info   (lan_ip via getifaddrs, subnet, ufw/firewalld view)

Same contract as D.1: a throwaway-port shell in front of the LIVE backend
on :9000; parsed-JSON equality is the contract (key order is not; the data
is). These three read this box's real files and sockets from both sides —
the same security.env (the live unit pins LLM_MANAGER_SECURITY_ENV; the
harness passes it too), the same interface table, the same host firewall —
so any disagreement means the port read the wrong file or the wrong flags.

auth/status is fetched WITHOUT any gate token: app.py exempts the route,
and the shell must answer it the same way (header walls only, no probe).
"""

import os

import pytest

requests = pytest.importorskip("requests")

from tests.test_shell_parity_phase_d1 import BACKEND, Shell  # reuse harness

# The LIVE backend reads security.env relative to ITS repo dir. The harness
# shell runs from the port clone, whose tracked config/security.env is a
# DIFFERENT file (different token) — without pinning LLM_MANAGER_SECURITY_ENV
# to the live path this leg would correctly fail on the token/pairing_url.
# The live systemd unit gets the same pin via a drop-in.
_SECURITY_ENV = next(
    (p for p in (
        os.environ.get("LLM_MANAGER_SECURITY_ENV"),
        os.path.expanduser("~/LLM-Manager/config/security.env"),
    ) if p and os.path.exists(p)),
    None,
)

PATHS = [
    "/api/auth/status",
    "/api/phone-access",
    "/api/network-info",
]


@pytest.fixture(scope="module")
def shell():
    extra = {}
    if _SECURITY_ENV:
        extra["LLM_MANAGER_SECURITY_ENV"] = _SECURITY_ENV
        # The live unit ALSO loads that file into the process env, and
        # auth/status's 'source' answers 'env' iff MANAGER_TOKEN is in the
        # environment — replicate the unit, or this leg compares 'env'
        # (backend, env-loaded) against 'stored' (harness shell, file-only).
        for line in open(_SECURITY_ENV):
            k, _, v = line.strip().partition("=")
            if k == "MANAGER_TOKEN" and v:
                extra["MANAGER_TOKEN"] = v.strip()
    s = Shell(**extra)
    yield s
    s.stop()


@pytest.mark.parametrize("path", PATHS)
def test_d15_shell_answers_like_backend(shell, path):
    r_be = requests.get(f"{BACKEND}{path}", timeout=10)
    r_sh = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=10)
    assert r_sh.status_code == r_be.status_code, path
    assert r_sh.headers.get("content-type", "").startswith("application/json"), path
    assert r_sh.json() == r_be.json(), f"{path} body mismatch:\n{r_sh.text}\n{r_be.text}"


def test_auth_status_carries_no_secrets(shell):
    """Gate-exempt route: booleans and the port only — no hashes, no tokens."""
    data = requests.get(f"http://127.0.0.1:{shell.port}/api/auth/status", timeout=10).json()
    for value in data.values():
        assert not isinstance(value, str) or value in (
            "env", "stored", "none",
        ) or (isinstance(value, str) and len(value) < 64)
    assert "token" not in data and "token_hash" not in data
