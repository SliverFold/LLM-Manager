"""Phase D.5 parity: three more shell-answered reads — the two ~/logs tails and
the friends store.

Same two-proof shape as the D.4 log parity, for the same reason (all three are
polled by the dashboard, and a subtle difference shows up as a panel that
quietly lies):

A. SEMANTICS against a throwaway HOME. The shell runs on a throwaway port with
   a stub backend behind it and HOME pointed at a temp tree this test wrote, so
   the fixtures are fixed bytes, and every answer is compared to the Python the
   route mirrors — `loaders.base.tail_file` for the tails, an in-file
   re-implementation of app.py's friends projection — as BYTES.

B. BYTE EQUALITY against the live backend for the real files on this box, with
   the shell pointed at the real HOME/config on a throwaway port. A log that is
   being appended to between the two fetches is detected (shell fetched twice)
   and skipped rather than flaked.

Plus a drift guard: the shell hardcodes installer.MEDIA_BACKENDS's keys to
answer the slug whitelist, so the test fails the day installer.py adds a
backend, instead of the shell 400-ing a card the dashboard can launch.
"""

import json
import os
import re
import sys

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loaders.base import tail_file  # noqa: E402  the oracle itself
from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REAL_CONFIG_DIR,
    REPO,
    Shell,
    StubBackend,
    envelope,
)

# app.py:get_comfyui_logs — byte-for-byte, em-dash included; it is the text the
# log panel shows when ComfyUI has never been launched from a card.
COMFYUI_MISSING = (
    "No log file yet — launch ComfyUI via the Start button on the ComfyUI card "
    "(or ~/Desktop/AI/comfyui-9070.sh / -9700.sh); output is captured there"
)

FRIENDS_FIXTURE = json.dumps(
    [
        {"id": "f1", "name": "Ana", "models": None, "litellm_key": "", "rpm": 0,
         "created": "2026-12-01", "viking_user": "ana"},
        {"name": "Bo", "models": ["m2"], "litellm_key": "k", "extra": "not projected"},
    ]
)


def friends_oracle(raw):
    """app.py:model_access_friends_list over _friends_load()."""
    try:
        d = json.loads(raw)
        friends = d if isinstance(d, list) else []
    except Exception:  # noqa: BLE001 - mirrors _friends_load's bare except
        friends = []
    return envelope({
        "success": True,
        "friends": [
            {
                "id": f.get("id"),
                "name": f.get("name"),
                "viking_user": f.get("viking_user"),
                "models": f.get("models") or [],
                "rpm": f.get("rpm"),
                "created": f.get("created"),
                "has_key": bool(f.get("litellm_key")),
            }
            for f in friends
        ],
    })


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    h = tmp_path_factory.mktemp("d5-home")
    (h / "logs").mkdir()
    (h / "logs" / "comfyui.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    # CRLF, a bare CR (a progress line, which splitlines ends there), and an
    # invalid UTF-8 byte — the three things a naive tail gets wrong.
    (h / "logs" / "invokeai.log").write_bytes(b"a\r\nb\rc\nd\xfff\xe9\n")
    store = h / ".local" / "share" / "llm-manager"
    store.mkdir(parents=True)
    (store / "friends.json").write_text(FRIENDS_FIXTURE, encoding="utf-8")
    return h


@pytest.fixture(scope="module")
def bare_home(tmp_path_factory):
    h = tmp_path_factory.mktemp("d5-bare")
    (h / "logs").mkdir()
    return h


@pytest.fixture(scope="module")
def shell(home):
    with StubBackend() as stub, Shell(stub.url, str(home), extra_env={"HOME": str(home)}) as sh:
        sh.stub = stub
        yield sh


@pytest.fixture(scope="module")
def bare_shell(bare_home):
    with StubBackend() as stub, Shell(
        stub.url, str(bare_home), extra_env={"HOME": str(bare_home)}
    ) as sh:
        sh.stub = stub
        yield sh


# ---------------------------------------------------------------- leg A: tails
def test_comfyui_log_tail(shell, home):
    r = requests.get(f"{shell.base}/api/comfyui/logs", timeout=5)
    want = envelope({"success": True, "logs": tail_file(str(home / "logs" / "comfyui.log"), 200)})
    assert r.content == want, (r.content, want)
    assert r.headers["content-type"].startswith("application/json")


def test_comfyui_lines_param(shell, home):
    for q in ("lines=2", "lines=0", "lines=abc", "lines=-3"):
        r = requests.get(f"{shell.base}/api/comfyui/logs?{q}", timeout=5)
        n = {"lines=2": 2, "lines=0": 1, "lines=abc": 200, "lines=-3": 1}[q]
        want = envelope({"success": True, "logs": tail_file(str(home / "logs" / "comfyui.log"), n)})
        assert r.content == want, (q, r.content, want)


def test_comfyui_missing_is_a_200_with_the_launch_hint(bare_shell):
    r = requests.get(f"{bare_shell.base}/api/comfyui/logs", timeout=5)
    assert r.status_code == 200
    assert r.content == envelope({"success": False, "message": COMFYUI_MISSING})


def test_media_backend_tail_keeps_cr_and_bad_bytes(shell, home):
    r = requests.get(f"{shell.base}/api/media/backend/logs?slug=invokeai", timeout=5)
    want = envelope({"success": True, "logs": tail_file(str(home / "logs" / "invokeai.log"), 300)})
    assert r.content == want, (r.content, want)
    # the fixture's CR really is in there (otherwise this test proves nothing)
    assert b"\\r" in r.content


def test_media_backend_missing_log_is_an_empty_success(shell):
    r = requests.get(f"{shell.base}/api/media/backend/logs?slug=wangp", timeout=5)
    assert r.content == envelope({"success": True, "logs": ""})


def test_media_backend_slug_whitelist_never_touches_disk(shell):
    for q in ("slug=not-a-backend", "slug=..%2F..%2Fetc%2Fpasswd", "", "slug="):
        r = requests.get(f"{shell.base}/api/media/backend/logs?{q}", timeout=5)
        assert r.status_code == 400, (q, r.status_code)
        assert r.content == envelope({"success": False, "message": "unknown media backend"})
    assert not [s for s in shell.stub.seen if "/api/media/backend/logs" in s["path"]]


def test_media_backend_lines_default_is_300_not_100(shell, home):
    """The two log routes disagree on the default; a rewrite that shares one
    helper silently changes how much of the log the panel shows."""
    big = home / "logs" / "litellm.log"
    big.write_text("".join(f"L{i}\n" for i in range(1, 401)), encoding="utf-8")
    r = requests.get(f"{shell.base}/api/media/backend/logs?slug=litellm", timeout=5)
    want = envelope({"success": True, "logs": tail_file(str(big), 300)})
    assert r.content == want
    assert want.count(b"\nL".replace(b"\n", b"\\n")) >= 299


# ------------------------------------------------------------- leg A: friends
def test_friends_projection(shell, home):
    r = requests.get(f"{shell.base}/api/model-access/friends", timeout=5)
    want = friends_oracle((home / ".local/share/llm-manager/friends.json").read_text())
    assert r.content == want, (r.content, want)
    got = json.loads(r.content)
    assert "extra" not in got["friends"][0]
    assert got["friends"][0]["models"] == []          # null -> []
    assert got["friends"][0]["has_key"] is False       # "" -> False
    assert got["friends"][1]["id"] is None             # absent -> null, not omitted
    assert got["friends"][1]["has_key"] is True


def test_friends_broken_store_is_an_empty_list(tmp_path):
    h = tmp_path / "h"
    store = h / ".local/share/llm-manager"
    store.mkdir(parents=True)
    for content in ("", "not json at all", '{"friends": []}', "[]"):
        (store / "friends.json").write_text(content, encoding="utf-8")
        with StubBackend() as stub, Shell(stub.url, str(h), extra_env={"HOME": str(h)}) as sh:
            r = requests.get(f"{sh.base}/api/model-access/friends", timeout=5)
            assert r.content == envelope({"success": True, "friends": []}), content


def test_friends_missing_store_is_an_empty_list(tmp_path):
    """`_friends_load`'s bare except makes a missing file the same answer as a
    broken one. The shell must not turn it into a relay or an error."""
    h = tmp_path / "no-store-home"
    (h / "logs").mkdir(parents=True)
    with StubBackend() as stub, Shell(stub.url, str(h), extra_env={"HOME": str(h)}) as sh:
        r = requests.get(f"{sh.base}/api/model-access/friends", timeout=5)
        assert r.content == envelope({"success": True, "friends": []}), r.content


def test_unresolvable_home_relays(shell, home):
    """No HOME/USERPROFILE means the shell cannot know which store it would be
    reading — so it forwards rather than answering about a directory it never
    resolved."""
    with StubBackend() as stub, Shell(stub.url, str(home), drop_env=("HOME", "USERPROFILE")) as sh:
        r = requests.get(f"{sh.base}/api/model-access/friends", timeout=5)
        assert r.status_code == 418, r.content
        assert any("/api/model-access/friends" in s["path"] for s in stub.seen)


# --------------------------------------------------------- GET-only + live leg
def test_writes_still_relay(shell):
    """The shell answers GETs on these paths and nothing else, so there is
    still exactly one writer of friends.json."""
    for method, path in (("POST", "/api/model-access/friends"),
                         ("PUT", "/api/model-access/friends"),
                         ("POST", "/api/comfyui/logs")):
        r = requests.request(method, f"{shell.base}{path}", timeout=5)
        assert r.status_code == 418, (method, path, r.status_code)


def _live_backend_up():
    try:
        return requests.get(f"{BACKEND}/api/manager/version", timeout=3).ok
    except requests.RequestException:
        return False


@pytest.mark.parametrize("path", [
    "/api/comfyui/logs",
    "/api/comfyui/logs?lines=25",
    "/api/media/backend/logs?slug=litellm",
    "/api/model-access/friends",
])
def test_live_backend_byte_equality(path):
    if not _live_backend_up():
        pytest.skip(f"no live backend at {BACKEND}")
    with Shell(BACKEND, REAL_CONFIG_DIR) as sh:
        a = requests.get(f"{sh.base}{path}", timeout=10)
        b = requests.get(f"{BACKEND}{path}", timeout=10)
        c = requests.get(f"{sh.base}{path}", timeout=10)
        if a.content != c.content:
            pytest.skip("the log grew between fetches; not a parity failure")
        assert a.status_code == b.status_code, (path, a.status_code, b.status_code)
        assert a.content == b.content, (
            path, a.content[:240], b.content[:240], len(a.content), len(b.content)
        )


# ---------------------------------------------------------------- drift guard
def test_media_backends_literals_match_installer():
    src = open(os.path.join(REPO, "crates/manager-server/src/home_logs.rs"), encoding="utf-8").read()
    m = re.search(r"const MEDIA_BACKENDS: \[&str; \d+\] = \[(.*?)\];", src, re.S)
    assert m, "MEDIA_BACKENDS literal not found in home_logs.rs"
    rust = set(re.findall(r'"([a-z0-9]+)"', m.group(1)))

    sys.path.insert(0, REPO)
    import installer

    py = set(installer.MEDIA_BACKENDS)
    assert rust == py, (
        f"installer.MEDIA_BACKENDS changed ({sorted(py ^ rust)}); the shell's slug "
        "whitelist must be updated with it or it 400s a card the dashboard can launch"
    )
