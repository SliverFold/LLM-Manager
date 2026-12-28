"""Phase D.17 parity: the manual model picker's directory listing.

`GET /api/models/browse?dir=<abs path>` (app.py:browse_models). The picker is the
one card whose whole job is to reach directories the automatic model scan
missed, and it does that by having *no* path containment at all — which is
precisely why it is worth pinning to bytes here: a shell that "improves" the
route with a whitelist, or that resolves `..`, or that rounds `size_gb`
differently, is a card that quietly stops listing the folder the user aimed at.

Same two-leg shape as the other Phase-D parity files:

A. SEMANTICS against a fixture HOME the test wrote, with a stub backend behind
   the shell, compared to an in-file re-implementation of app.py's own code path
   (posixpath + os.path calls, not a summary of them) as BYTES — including the
   `[Errno 13] Permission denied: '<path>'` body an unreadable directory
   produces, which is Python's OSError text handed straight to the browser.

B. BYTE EQUALITY against the live backend on this box, listing the real HOME and
   the repo directory. A directory whose contents change between the fetches is
   detected (shell fetched twice) and skipped rather than flaked.

Plus a drift guard: the shell hardcodes the three model suffixes, the 4096 cap
and the control-character rule, so this file fails the day app.py changes them
instead of the two servers disagreeing in production.
"""

import json
import os
import re
import sys

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REPO,
    REAL_CONFIG_DIR,
    Shell,
    StubBackend,
    envelope,
    home_env,
)

GIB = 1024**3

# Filled in by the `tree` fixture: which POSIX conveniences this runner allows.
# Collection-time guards use the OS facts directly; this is for assertions inside
# a test, where the fixture has already run.
CAPS = {"symlinks": True, "deny": True}


def browse_oracle(home, dir_param):
    """app.py:browse_models, line for line, with `~` resolved through the
    fixture home instead of the process's. Returns (status, bytes)."""

    def expanduser(p):
        if p == "~":
            return home
        if p.startswith("~/"):
            return home + p[1:]
        return p

    d = dir_param if dir_param else home
    d = expanduser(d.strip())
    if len(d) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in d):
        return 400, envelope({"success": False, "message": "Invalid directory."})
    if not os.path.isdir(d):
        return 400, envelope({"success": False, "message": f"Not a directory: {d}"})
    try:
        names = sorted(os.listdir(d))
    except Exception as e:  # noqa: BLE001 - app.py catches Exception too
        return 400, envelope({"success": False, "message": str(e)})
    files, dirs = [], []
    for name in names:
        p = os.path.join(d, name)
        if os.path.isdir(p):
            dirs.append({"name": name, "path": p})
        elif name.endswith((".gguf", ".safetensors", ".bin")):
            try:
                size = os.path.getsize(p)
            except Exception:  # noqa: BLE001 - the app.py `except Exception`
                size = 0
            files.append({"name": name, "path": p, "size_gb": round(size / GIB, 2)})
    parent = None if d == home else os.path.dirname(d)
    return 200, envelope({
        "success": True, "dir": d, "parent": parent, "files": files, "dirs": dirs,
    })


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """A model directory with everything the route's branches care about."""
    root = tmp_path_factory.mktemp("d17-browse")
    (root / "models" / "nested").mkdir(parents=True)
    (root / "models" / "nested" / "one.safetensors").write_bytes(b"x" * 128)
    (root / "not.a.model.dir").mkdir()
    (root / "locked").mkdir()

    def file(name, size):
        with open(root / name, "wb") as fh:
            fh.truncate(size)

    # A real LM Studio model-folder name shape, then the rounding traps.
    file("qwen3.8-27b.IQ3_XXS.gguf", 16_212_866_062)
    file("tie.gguf", 134_217_728)          # exactly 0.125 GiB -> Python round -> 0.12
    file("half.gguf", 1_610_612_736)       # 1.5 GiB -> 1.5
    file("tiny.gguf", 5_261_332)           # 0.0049 GiB -> 0.0
    file("empty.gguf", 0)                  # 0.0, not 0 and not missing
    file("weights.bin", 2048)
    (root / "notes.txt").write_text("not a model", encoding="utf-8")
    (root / "archive.gguf.zip").write_bytes(b"z" * 10)
    (root / "café.gguf").write_bytes(b"c" * 10)  # ensure_ascii escapes in the bytes
    # What this OS will actually let us build. Windows runners without developer
    # mode refuse os.symlink, and chmod(0) on a directory is not a denial there
    # (it toggles the read-only bit, not traversal) — so the fixture records what
    # it managed to create and the two dependent assertions say so too, instead of
    # the whole file erroring at collection like it did on the first CI run.
    try:
        os.symlink(root / "models", root / "linked-dir.gguf")  # dir with a model suffix
        os.symlink(root / "gone.gguf", root / "broken.gguf")   # dangling -> size 0
    except (OSError, AttributeError):
        CAPS["symlinks"] = False
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        os.chmod(root / "locked", 0)
    else:
        CAPS["deny"] = False
    yield root
    if CAPS["deny"]:
        os.chmod(root / "locked", 0o755)


@pytest.fixture(scope="module")
def shell(tree):
    with StubBackend() as stub, Shell(stub.url, str(tree), extra_env=home_env(tree)) as sh:
        sh.stub = stub
        yield sh


def get(sh, query):
    return requests.get(f"{sh.base}/api/models/browse{query}", timeout=5)


# ------------------------------------------------------------------- leg A
def test_the_whole_listing_is_app_py_s_bytes(tree, shell):
    """Sorted dirs, sorted files, only .gguf/.safetensors/.bin as models, and a
    dangling symlink listed with size 0 rather than dropping out."""
    status, want = browse_oracle(str(tree), str(tree))
    r = get(shell, f"?dir={tree}")
    assert r.status_code == 200
    assert r.content == want, (r.content, want)
    got = json.loads(r.content)
    names = [f["name"] for f in got["files"]]
    assert names == sorted(names)
    assert "notes.txt" not in names and "archive.gguf.zip" not in names
    sizes = {f["name"]: f["size_gb"] for f in got["files"]}
    if not CAPS["symlinks"]:  # a runner that refused os.symlink has nothing to check
        assert "broken.gguf" not in names and "linked-dir.gguf" not in [d["name"] for d in got["dirs"]]
    # app.py never calls isfile, so a dangling link is listed with size 0 rather
    # than dropping out of the picker.
    assert ("broken.gguf" in names) is CAPS["symlinks"]
    assert sizes["tie.gguf"] == 0.12, "Python's round() is banker's, not half-up"
    assert sizes["half.gguf"] == 1.5
    assert sizes["empty.gguf"] == 0.0
    if CAPS["symlinks"]:
        assert sizes["broken.gguf"] == 0
    # The backslash has to be spelled in the literal: app.py's jsonify emitted the
    # eleven ASCII characters of caf\u00e9.gguf for a non-ASCII name, and a bytes
    # literal's bare \u escape is deprecated (SyntaxWarning now, error later).
    assert b"caf\\u00e9.gguf" in r.content, "ensure_ascii is part of the bytes"
    assert any(d["name"] == "linked-dir.gguf" for d in got["dirs"]) is CAPS["symlinks"], \
        "a symlinked directory is a directory, even with a model suffix"


def test_no_dir_param_lists_the_home_shell_was_started_with(tree, shell):
    status, want = browse_oracle(str(tree), "")
    r = get(shell, "")
    assert r.status_code == 200
    assert r.content == want
    assert json.loads(r.content)["parent"] is None, "d == expanduser('~') has no parent"


def test_an_empty_dir_param_is_the_same_request(tree, shell):
    a = get(shell, "?dir=")
    b = get(shell, "")
    assert a.content == b.content


def test_tilde_is_expanded_after_strip_but_before_the_listing(tree, shell):
    status, want = browse_oracle(str(tree), "  ~/models  ")
    r = get(shell, "?dir=%20%20~/models%20%20")
    assert r.status_code == 200
    assert r.content == want, (r.content, want)
    assert json.loads(r.content)["dir"] == f"{tree}/models"


def test_a_trailing_slash_is_a_different_request_and_gets_a_parent(tree, shell):
    status, want = browse_oracle(str(tree), str(tree) + "/")
    r = get(shell, f"?dir={tree}/")
    assert r.content == want, (r.content, want)
    assert json.loads(r.content)["parent"] == str(tree)


def test_parent_is_dirname_not_a_resolved_parent(tree, shell):
    status, want = browse_oracle(str(tree), f"{tree}/models/nested")
    r = get(shell, f"?dir={tree}/models/nested")
    assert r.content == want
    assert json.loads(r.content)["parent"] == f"{tree}/models"


def test_the_escape_this_route_deliberately_allows(tree, shell):
    """No containment by design ("it must reach any drive the auto-scan
    missed"), so `..` is a listing, not a rejection."""
    status, want = browse_oracle(str(tree), f"{tree}/models/../")
    r = get(shell, f"?dir={tree}/models/../")
    assert r.status_code == 200
    assert r.content == want


def test_validation_is_sanity_only(tree, shell):
    for q, why in (
        (f"?dir={tree}%00x", "NUL is a control character"),
        (f"?dir={tree}%7Fx", "DEL is not stripped by strip()"),
        (f"?dir={'a' * 4097}", "over the 4096 cap"),
    ):
        r = get(shell, q)
        assert r.status_code == 400, (why, q, r.status_code)
        assert r.content == envelope({"success": False, "message": "Invalid directory."}), why


def test_a_missing_directory_says_so(tree, shell):
    r = get(shell, "?dir=/nope/not-here")
    assert r.status_code == 400
    assert r.content == envelope({"success": False, "message": "Not a directory: /nope/not-here"})


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs POSIX directory modes as a non-root user",
)
def test_an_unreadable_directory_returns_pythons_oserror_text(tree, shell):
    """app.py's `except Exception as e: jsonify(...str(e)...), 400` shows the
    browser the OSError line. The shell has to produce the same characters —
    Errno number, strerror wording and the quoted path — or the picker shows a
    different error for the same folder."""
    status, want = browse_oracle(str(tree), f"{tree}/locked")
    r = get(shell, f"?dir={tree}/locked")
    assert r.status_code == 400
    assert r.content == want, (r.content, want)
    assert b"[Errno 13] Permission denied:" in r.content


def test_a_home_expansion_the_shell_cannot_resolve_relay(tree, shell):
    """`~otheruser` needs a passwd lookup app.py can do and a shell should not
    invent an answer for — so the request goes to the backend untouched."""
    shell.stub.seen.clear()
    r = get(shell, "?dir=~root")
    assert any("/api/models/browse" in s["path"] for s in shell.stub.seen), \
        "the shell answered a directory it cannot resolve instead of relaying"
    assert r.status_code == 418, r.status_code          # the stub's answer
    assert json.loads(r.content)["stub"] is True


# ------------------------------------------------------------------- leg B
def _live_backend_up():
    try:
        return requests.get(f"{BACKEND}/api/manager/version", timeout=3).ok
    except requests.RequestException:
        return False


@pytest.mark.parametrize("path", [
    "/api/models/browse",                       # real HOME
    f"/api/models/browse?dir={REPO}",           # the repo itself: churns rarely
    f"/api/models/browse?dir={REPO}%2Fstatic",  # a directory that usually exists
    "/api/models/browse?dir=/nope/not-here",    # the 400 wording
    "/api/models/browse?dir=%2Fhome%2Fj%2F%2E%2E",  # an escape both must allow
])
def test_live_backend_byte_equality(path):
    if not _live_backend_up():
        pytest.skip(f"no live backend at {BACKEND}")
    with Shell(BACKEND, REAL_CONFIG_DIR) as sh:
        a = requests.get(f"{sh.base}{path}", timeout=10)
        b = requests.get(f"{BACKEND}{path}", timeout=10)
        c = requests.get(f"{sh.base}{path}", timeout=10)
        if a.content != c.content:
            pytest.skip("the directory changed between fetches")
        assert a.status_code == b.status_code, (path, a.status_code, b.status_code)
        assert a.content == b.content, (path, a.content[:300], b.content[:300])


# --------------------------------------------------------------- drift guard
def test_the_rules_the_shell_hardcodes_are_still_app_pys_rules():
    src = open(os.path.join(REPO, "app.py"), encoding="utf-8").read()
    start = src.find("def browse_models():")
    assert start >= 0, "browse_models not found in app.py — the drift guard needs updating"
    nxt = re.compile(r"\n(?:@app\.|def |async def )").search(src, start + 1)
    body = src[start: nxt.start() if nxt else len(src)]
    assert "os.listdir(d)" in body, "browse_models no longer lists a directory"
    assert "len(d) > 4096" in body, "the length cap moved"
    assert "ord(c) < 32 or ord(c) == 0x7f" in body, "the control-character rule moved"
    assert "('.gguf', '.safetensors', '.bin')" in body, "the model suffixes moved"
    assert "round(size / 1024 ** 3, 2)" in body, "size_gb stopped being a 2-dp round"
    assert "d != os.path.expanduser('~')" in body, "the parent=null rule moved"
    assert "no containment" in body, "browse_models grew a path whitelist"
    rust = open(
        os.path.join(REPO, "crates/manager-server/src/model_browse.rs"), encoding="utf-8"
    ).read()
    assert 'MAX_DIR_LEN: usize = 4096' in rust
    for suffix in ('".gguf"', '".safetensors"', '".bin"'):
        assert suffix in rust, suffix
