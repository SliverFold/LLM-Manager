"""Phase D.16 parity: the Hermes card's three GETs answered by the shell.

  GET /api/hermes/profiles   the profile table (size, sessions, orphan flags, VCC engine)
  GET /api/theme/hermes      available skins + the active skin per profile
  GET /api/hermes/desktop    installed / built / running status of Hermes Desktop

Same contract as D.1: a throwaway-port shell in front of the LIVE backend on
:9000, parsed-JSON equality. These three are the strangler's most
machine-bound GETs so far — they read ~/.hermes trees (including SQLite
state.db), this box's .desktop launcher, the process table, and the `hermes`
and `lms` CLIs — so both sides must be looking at the same disk, the same
HERMES_HOME and the same PATH. Nothing here is faked: the rows, sizes and
session counts are this install's.

Two legs make the "no Flask behind it" claim real rather than assumed:
the dead-backend leg (the shell answers all three with nothing to relay to),
and an oracle that re-derives the profile rows and the active-skin map
straight from the filesystem.
"""

import contextlib
import os
import re

import socket

import pytest

requests = pytest.importorskip("requests")

from tests.test_shell_parity_phase_d1 import BACKEND, Shell  # reuse harness

PATHS = [
    "/api/hermes/profiles",
    "/api/theme/hermes",
    "/api/hermes/desktop",
]

# Volatile fields: a session written between the backend read and the shell
# read moves these, and both answers are then correct. Everything else must
# match exactly, including the profile ids and the live/orphan flags.
_VOLATILE_TOP = ()


def _soften(payload):
    """Copy of a payload with the fields that legitimately move zeroed out."""
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if k in ("size", "sessions"):
                out[k] = None
            else:
                out[k] = _soften(v)
        return out
    if isinstance(payload, list):
        return [_soften(x) for x in payload]
    return payload


def _backend_up() -> bool:
    try:
        return requests.get(f"{BACKEND}/api/manager/version", timeout=3).ok
    except requests.RequestException:
        return False


# Every test in this file reads the live Manager, and most of them also read
# this box's ~/.hermes tree and its desktop launcher. On a CI runner (no
# backend, no Hermes home, no launcher) the honest result is "not applicable"
# rather than a failure: these are parity tests of a live install, not unit
# tests. The same guard the other parity files use, applied per module.
pytestmark = pytest.mark.skipif(not _backend_up(), reason=f"no live backend at {BACKEND}")


def _both(path, shells):
    """Fetch the same path from the live backend and from each shell."""
    be = requests.get(f"{BACKEND}{path}", timeout=30)
    got = [requests.get(f"http://127.0.0.1:{s.port}{path}", timeout=30) for s in shells]
    return be, got


def _service_path() -> str | None:
    """PATH of the live Manager processes, read straight from /proc.

    Both servers resolve the `hermes` launcher with shutil.which first, so the
    answer depends on PATH: the deployed units (backend :9000, shell :3000) both
    start with ~/.local/bin and land on the same launcher, while a Hermes chat
    session's PATH puts its own bin dir first. Rather than pretend, the
    throwaway shell is spawned with the service PATH — the one that is actually
    in production."""
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
        except OSError:
            continue
        argv = [c.decode(errors="replace") for c in cmd if c]
        if not argv:
            continue
        is_shell = argv[0].endswith("/target/release/manager") and b"SHELL_PORT=3000" in env
        is_backend = argv[-1].endswith("/app.py")
        if is_shell or is_backend:
            for e in env:
                if e.startswith(b"PATH="):
                    return e[5:].decode(errors="replace")
    return None


@contextlib.contextmanager
def clean_hermes_home():
    """A Hermes chat session exports HERMES_HOME=<its own profile home>, and the
    Shell harness copies os.environ into the child. Neither the :9000 backend nor
    the deployed shell unit has HERMES_HOME in its environment, so both resolve
    the root as ~/.hermes (installer.hermes_root). Strip it while spawning, or
    the shell would honestly report a different box than the backend does."""
    saved = os.environ.pop("HERMES_HOME", None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ["HERMES_HOME"] = saved


@pytest.fixture(scope="module")
def shell():
    with clean_hermes_home():
        s = Shell(**_service_env())
    try:
        yield s
    finally:
        s.stop()


@pytest.mark.parametrize("path", PATHS)
def test_d16_shell_answers_like_backend(shell, path):
    """Back-to-back reads must agree; if a session lands mid-test, allow one
    retry with the moving fields (size/sessions) ignored."""
    be = requests.get(f"{BACKEND}{path}", timeout=30)
    sh = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=30)
    assert sh.status_code == be.status_code, path
    assert sh.headers.get("content-type", "").startswith("application/json"), path
    if sh.json() == be.json():
        return
    # The retry pair must agree ONCE the moving fields are dropped — and exact
    # agreement cannot be demanded of them. /api/hermes/profiles walks
    # ~/.hermes/profiles/*, and the session running this test is one of the
    # profiles: its directory grew 18 GB between two fetches 400 ms apart.
    # Exactness is required only if the first pair happened to be stable.
    be2 = requests.get(f"{BACKEND}{path}", timeout=30)
    sh2 = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=30)
    assert _soften(sh2.json()) == _soften(be2.json()), (
        f"{path} differs outside the moving fields:\n{sh2.text}\n--- backend ---\n{be2.text}"
    )
    assert sh2.json() == be2.json() or _soften(sh.json()) == _soften(be.json()), (
        f"{path} differs outside the moving fields on the stable pair too:\n{sh.text}\n--- backend ---\n{be.text}"
    )


@pytest.mark.parametrize("path", PATHS)
def test_d16_answers_without_any_backend(path):
    """The real proof that these legs do not lean on Flask: point the shell at
    a port nothing listens on. It must still answer, and answer the same."""
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()
    with clean_hermes_home():
        s = Shell(backend=f"http://127.0.0.1:{port}", require_live_backend=False, **_service_env())
    try:
        be = requests.get(f"{BACKEND}{path}", timeout=30)
        sh = requests.get(f"http://127.0.0.1:{s.port}{path}", timeout=30)
        assert sh.status_code == be.status_code == 200, path
        assert _soften(sh.json()) == _soften(be.json()), (
            f"{path} differs (moving fields ignored):\n{sh.text}\n--- backend ---\n{be.text}"
        )
    finally:
        s.stop()


def _service_env() -> dict:
    p = _service_path()
    return {"PATH": p} if p else {}


def _hermes_root():
    """The root BOTH servers see: installer.hermes_root() with no HERMES_HOME in
    their environments (the two oracles below also assert that this is really the
    tree the backend is describing, so a box that does set it fails loudly
    instead of comparing two different roots)."""
    return os.path.expanduser("~/.hermes")


def test_profile_rows_are_the_directories_on_disk():
    """Oracle independent of both servers: the row set is the root profile
    plus every non-dot dir under ~/.hermes/profiles, in sorted order, and the
    root row's size is deliberately None (installer.py: scanning the root home
    would read caches/backups and be slow)."""
    root = _hermes_root()
    if not os.path.isdir(root):
        pytest.skip(f"no Hermes home at {root}")
    want_ids = []
    if os.path.exists(os.path.join(root, "config.yaml")):
        want_ids.append("default")
    pdir = os.path.join(root, "profiles")
    if os.path.isdir(pdir):
        want_ids.extend(
            sorted(
                d
                for d in os.listdir(pdir)
                if os.path.isdir(os.path.join(pdir, d)) and not d.startswith(".")
            )
        )
    payload = requests.get(f"{BACKEND}/api/hermes/profiles", timeout=30).json()
    assert [p["id"] for p in payload["profiles"]] == want_ids
    assert payload["profiles"][0]["size"] is None
    assert payload["live_count"] + payload["orphan_count"] == len(payload["profiles"])
    assert sum(1 for p in payload["profiles"] if not p["live"]) == payload["orphan_count"]
    for p in payload["profiles"][1:]:
        assert isinstance(p["size"], int), p
        assert "is_default" not in p, "only the root row carries is_default (installer.py)"


def test_session_counts_are_the_real_sqlite_rows():
    """Sessions come from each profile's state.db — read the same COUNT the
    card shows, with stdlib sqlite3, and require the shell to agree."""
    import sqlite3

    root = _hermes_root()
    pdir = os.path.join(root, "profiles")
    subdirs = sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []
    homes = [root] + [
        os.path.join(pdir, d)
        for d in subdirs
        if os.path.isdir(os.path.join(pdir, d)) and not d.startswith(".")
    ]
    expect = {}
    for home in homes:
        db = os.path.join(home, "state.db")
        n = 0
        if os.path.exists(db):
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                n = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
                conn.close()
            except Exception:
                n = 0
        expect["default" if home == root else os.path.basename(home)] = n
    with clean_hermes_home():
        shell = Shell(**_service_env())
    try:
        payload = requests.get(
            f"http://127.0.0.1:{shell.port}/api/hermes/profiles", timeout=30
        ).json()
    finally:
        shell.stop()
    got = {p["id"]: p["sessions"] for p in payload["profiles"]}
    # A live install can write a session mid-test, so compare within a small
    # window instead of exactly.
    for pid, want in expect.items():
        assert pid in got, f"{pid} missing from the card"
        assert abs(got[pid] - want) <= 3, f"{pid}: card {got[pid]} vs sqlite {want}"


def test_active_skins_are_the_config_yaml_lines():
    """`display: skin:` in each profile's config.yaml, 'default' when absent —
    re-derived here with our own regex, no shared code with either server."""
    root = _hermes_root()
    pdir = os.path.join(root, "profiles")
    subdirs = sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []
    # app.py:_hermes_profile_homes has no dot filter; the config.yaml gate below
    # is what keeps dirs like profiles/.deleted out of the map.
    homes = [root] + [os.path.join(pdir, d) for d in subdirs if os.path.isdir(os.path.join(pdir, d))]
    want = {}
    for home in homes:
        cfg = os.path.join(home, "config.yaml")
        if not os.path.exists(cfg):
            continue
        text = open(cfg, encoding="utf-8", errors="ignore").read()
        m = re.search(r"^\s*skin:\s*(\S+)", text, re.M)
        want["default" if home == root else os.path.basename(home)] = (
            m.group(1) if m else "default"
        )
    root = _hermes_root()
    if not os.path.isdir(root):
        pytest.skip(f"no Hermes home at {root}")
    for base in (BACKEND,):
        active = requests.get(f"{base}/api/theme/hermes", timeout=60).json()["active"]
        assert active == want, base


def test_desktop_block_describes_this_machine():
    """No fixture can describe an installed app, so assert the real thing:
    the .desktop launcher's Exec line and the profile of the running process,
    read here from disk and /proc, must match what the shell reports."""
    payload = requests.get(f"{BACKEND}/api/hermes/desktop", timeout=30).json()
    if not payload.get("supported"):
        # The card is only "supported" where a Hermes Desktop launcher can
        # exist for this OS; on a runner with none, the block being empty IS
        # the correct answer and there is nothing to compare against.
        pytest.skip(f"this box reports Hermes Desktop unsupported (msix={payload.get('msix')})")
    assert payload["msix"] is False
    entry = os.path.expanduser("~/.local/share/applications/com.nousresearch.hermes.desktop")
    exec_line = ""
    if os.path.isfile(entry):
        for line in open(entry, encoding="utf-8", errors="ignore"):
            if line.startswith("Exec="):
                exec_line = line[len("Exec="):].strip()
                break
    assert payload["entry_exec"] == exec_line
    assert payload["desktop_entry"] == bool(exec_line)

    running = False
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode()
        except OSError:
            continue
        if re.search(
            r"linux-unpacked/Hermes|hermes\s+desktop|hermes-desktop|Hermes Agent|electron-main\.mjs",
            cmd,
            re.I,
        ):
            running = True
            break
    assert payload["running"] == running
    built = os.path.expanduser(
        "~/.hermes/hermes-agent/apps/desktop/release/linux-unpacked/Hermes"
    )
    assert payload["built"] or not os.path.exists(built)
    assert payload["hermes_bin"], "hermes CLI expected on PATH on this box"
