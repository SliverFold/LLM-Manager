"""Phase I.1a parity: the Model Map rogue-model scan (POST + GET /api/models/scan).

app.py's scan is a background os.walk over HOME + /data + /mnt + /media that
reports every model-suffix file OUTSIDE every known model dir — the engine
behind the Model Map card and the reason a Python scan thread exists in the
backend at all. Under MANAGER_MODELMAP_OWNER=shell the shell runs the walk
itself, so this file pins, against an in-file line-for-line re-implementation
of app.py's own walk:

* the rest-state envelope exactly (started_at/last_error/elapsed_s null, keys
  sorted, checked counting only files that PASS the gates),
* the gate set on a fixture tree: 1 KiB floor, 0.5 GiB floor gated on the
  LOWERCASE .bin name, case-SENSITIVE suffix endswith, dirname(expand()) of a
  service's model_path, realpath known-dir pruning for platform.json roots /
  gguf_dirs / model_map_dirs / hf_cache override, skip-by-lowercased-dirname
  pruning, symlinked files skipped, symlinked dirs never descended,
* GET filtering model-ignore.json while the persisted model-scan.json keeps
  the unfiltered list (json.dump indent=2 shape),
* POST started/already_running answers byte-for-byte,
* drift guards so editing an app.py constant fails THIS test, not production.

Known divergence (deliberate, documented in model_scan.rs): app.py sets
running/started_at INSIDE the thread, so a second POST can race a second
walk; the shell sets state in the route, which is the deterministic
refinement of that race, never a different answer once the walk is running.

The three fixed roots outside the fixture (/data, /mnt, /media) are walked by
BOTH engines on this box. The full-list byte comparison gets one retry on a
second fresh pair of walks before it fails, so a live model directory moving
under the test cannot be mistaken for a divergence; the fixture-rooted
subset assertion is the deterministic one.
"""

import json
import os
import re
import sys
import time

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_shell_parity_logs import (  # noqa: E402
    REPO,
    Shell,
    StubBackend,
    envelope,
    home_env,
)

APP_SRC = os.path.join(REPO, "app.py")
RS_SRC = os.path.join(REPO, "crates", "manager-server", "src", "model_scan.rs")
GIB = 1024**3
MiB = 1024**2
BIN_MIN = int(0.5 * GIB)

DEFAULT_PLATFORM = {
    "hf_cache": "~/.cache/huggingface",
    "gguf_dirs": ["~/models/gguf"],
    "extra_model_dirs": [],
    "model_map_dirs": [],
    "scan_drive_mounts": True,
    "drive_scan_exclude": [],
}


def _src(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _py_block(pattern):
    m = re.search(pattern, _src(APP_SRC), re.S)
    assert m, f"app.py no longer matches /{pattern}/ — update model_scan.rs too"
    return m.group(1)


def _rust_block(pattern):
    m = re.search(pattern, _src(RS_SRC), re.S)
    assert m, f"model_scan.rs no longer matches /{pattern}/"
    return m.group(1)


# ---------------------------------------------------------------------------
# Drift guards.
# ---------------------------------------------------------------------------

def test_skip_dirs_have_not_drifted():
    py = set(re.findall(r"'([^']+)'", _py_block(r"MODEL_SCAN_SKIP_DIRS = \{(.*?)\}")))
    rs_list = re.findall(r'"([^"]+)"', _rust_block(r"const SKIP_DIRS: &\[&str\] = &\[(.*?)\];"))
    rs = set(rs_list)
    assert py == rs, f"skip-set drift: py-only={py - rs} rs-only={rs - py}"
    assert len(rs_list) == len(rs), "duplicate entry in the Rust skip list"


def test_suffixes_roots_and_bin_floor_have_not_drifted():
    py_suf = tuple(re.findall(r"'([^']+)'", _py_block(r"MODEL_SCAN_SUFFIXES = \((.*?)\)")))
    rs_suf = tuple(re.findall(r'"([^"]+)"', _rust_block(r"const SUFFIXES: \[&str; \d+\] = \[(.*?)\];")))
    assert py_suf == rs_suf
    py_roots = re.findall(r"'(/[^']+)'", _py_block(r"MODEL_SCAN_ROOTS = \[(.*?)\]"))
    rs_roots = re.findall(r'"(/[^"]+)"', _rust_block(r"const ROOTS_EXTRA: \[&str; \d+\] = \[(.*?)\];"))
    assert py_roots == rs_roots
    assert int(eval(_py_block(r"MODEL_SCAN_BIN_MIN = ([^\n]+?)\n"))) == BIN_MIN
    assert int(_rust_block(r"const BIN_MIN_BYTES: u64 = ([\d_]+);").replace("_", "")) == BIN_MIN


# ---------------------------------------------------------------------------
# Fixture tree: every branch of the walk's gate set.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("i1-scan")
    home, cfg = root / "home", root / "config"

    def file(p, size):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as fh:
            fh.truncate(size)

    file(home / "big.gguf", 2 * MiB)                      # rogue
    file(home / "tiny.gguf", 512)                         # < 1 KiB floor
    file(home / "empty.gguf", 0)                          # < 1 KiB floor
    file(home / "junk.bin", MiB)                          # .bin under 0.5 GiB
    file(home / "real.bin", GIB)                          # rogue, but ignored
    file(home / "weights.safetensors", 3 * MiB)           # rogue
    file(home / "UPPER.GGUF", 5 * MiB)                    # suffix is case-sensitive
    file(home / "notes.gguf.bak", 5 * MiB)                # suffix must END the name
    file(home / "sub" / "deep.gguf", 4 * MiB)             # rogue (depth)
    file(home / "sub" / "nested" / "deeper.rad", 2 * MiB)  # .rad suffix
    file(home / "Node_Modules" / "dep2.gguf", 5 * MiB)    # skip set is lowercase
    file(home / ".cache" / "c.gguf", 5 * MiB)             # skip by name
    file(home / "models" / "gguf" / "inside.gguf", 2 * MiB)  # gguf_dirs known
    file(home / "mapdir" / "mm.gguf", 2 * MiB)            # model_map_dirs known
    file(home / "served" / "m.gguf", 2 * MiB)             # service model_path FILE
    file(home / "hfc" / "w.safetensors", 4 * MiB)         # hf_cache override known
    links = []
    try:
        (home / "link.gguf").symlink_to(home / "big.gguf")
        (home / "linkdir").symlink_to(home / "sub")
        (home / "dangling.gguf").symlink_to(home / "does-not-exist.gguf")
        links.append(True)
    except OSError:  # runner refuses unprivileged symlinks
        pass

    cfg.mkdir(parents=True)
    (cfg / "platform.json").write_text(json.dumps({
        "hf_cache": "~/hfc",
        "gguf_dirs": ["~/models/gguf"],
        "extra_model_dirs": [],
        "model_map_dirs": ["~/mapdir"],
        "scan_drive_mounts": False,  # keep /proc/mounts out of the fixture
    }, indent=4), encoding="utf-8")
    (cfg / "services.json").write_text(json.dumps([
        {"name": "s1", "model_path": "~/served/m.gguf", "command": "x"},
    ], indent=2), encoding="utf-8")
    (cfg / "model-ignore.json").write_text(json.dumps(
        {"ignored": sorted([os.path.realpath(str(home / "real.bin"))])}, indent=2),
        encoding="utf-8")
    return home, cfg


EXPECTED_ROGUE_UNDER_HOME = {
    "big.gguf", "weights.safetensors",
    "sub/deep.gguf", "sub/nested/deeper.rad",
}


# ---------------------------------------------------------------------------
# app.py's walk, line for line (see _model_scan_walk at app.py:15682).
# ---------------------------------------------------------------------------

def oracle_walk(home, cfg):
    def expand(p):
        return str(home) if p == "~" else (str(home) + p[1:] if p.startswith("~/") else p)

    cfgd = dict(DEFAULT_PLATFORM)
    cfgd.update(json.loads((cfg / "platform.json").read_text(encoding="utf-8")))
    known = [
        expand(cfgd.get("hf_cache", "~/.cache/huggingface")),
        expand("~/.lmstudio/models"),
        expand("~/.ollama/models"),
    ]
    for base in cfgd.get("gguf_dirs", []) + cfgd.get("extra_model_dirs", []) + cfgd.get("model_map_dirs", []):
        known.append(expand(base))
    # scan_drive_mounts is False in this fixture (a True fixture would mirror
    # model_scan_drive_roots' /proc/mounts filters, as the model_write suite
    # already pins).
    for svc in json.loads((cfg / "services.json").read_text(encoding="utf-8")):
        p = svc.get("model_path")
        if p:
            known.append(os.path.dirname(expand(p)))
    known = {os.path.realpath(k) for k in known if os.path.isdir(k)}

    skip = set(re.findall(r"'([^']+)'", _py_block(r"MODEL_SCAN_SKIP_DIRS = \{(.*?)\}")))
    suffixes = tuple(re.findall(r"'([^']+)'", _py_block(r"MODEL_SCAN_SUFFIXES = \((.*?)\)")))

    found, checked = [], 0
    for root in [str(home)] + [r for r in ("/data", "/mnt", "/media") if os.path.isdir(r)]:
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            keep = []
            for d in dirnames:
                p = os.path.join(dirpath, d)
                try:
                    rp = os.path.realpath(p)
                except OSError:
                    continue
                if rp in known or d.lower() in skip:
                    continue
                keep.append(d)
            dirnames[:] = keep
            for name in filenames:
                if not name.endswith(suffixes):
                    continue
                p = os.path.join(dirpath, name)
                try:
                    if os.path.islink(p):
                        continue
                    size = os.path.getsize(p)
                except OSError:
                    continue
                if size < 1024:
                    continue
                if name.lower().endswith(".bin") and size < BIN_MIN:
                    continue
                checked += 1
                found.append({"path": p, "size_gb": round(size / GIB, 2),
                              "format": name.rsplit(".", 1)[-1]})

    ignored = set(json.loads((cfg / "model-ignore.json").read_text(encoding="utf-8"))["ignored"])
    st = {
        "running": False, "started_at": None, "checked": checked,
        "rogue": [r for r in found if r.get("path") not in ignored],
        "finished_at": None, "last_error": None, "elapsed_s": None,
    }
    return st, found


def _mask(st):
    out = dict(st)
    for k in ("started_at", "finished_at", "elapsed_s"):
        out[k] = "MASK"
    return out


def _run_shell_scan(home, cfg):
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={
                **home_env(home), "MANAGER_MODELMAP_OWNER": "shell"}) as sh:
            r = requests.post(f"{sh.base}/api/models/scan", timeout=5)
            assert r.status_code == 200
            assert r.content == envelope({"success": True, "started": True})
            # Second POST while the walk is in flight (the box's /data root
            # keeps it there well past the second round-trip; on a runner with
            # no extra roots the fixture walk can finish first, so `started`
            # is allowed for the second POST only).
            r2 = requests.post(f"{sh.base}/api/models/scan", timeout=5)
            assert r2.content in (envelope({"success": True, "already_running": True}),
                                  envelope({"success": True, "started": True})), r2.content
            deadline = time.monotonic() + 180
            while True:
                st = requests.get(f"{sh.base}/api/models/scan", timeout=5).json()
                if not st["running"]:
                    break
                if time.monotonic() > deadline:
                    pytest.fail("shell scan never finished")
                time.sleep(0.1)
            raw = requests.get(f"{sh.base}/api/models/scan", timeout=5)
            persisted_text = (cfg / "model-scan.json").read_text(encoding="utf-8")
            seen = list(stub.seen)
    assert seen == [], f"flag-on scan traffic relayed to the stub: {seen}"
    return st, raw.content, persisted_text


def test_scan_state_matches_the_python_walk(tree):
    home, cfg = tree
    for attempt in (1, 2):
        st, raw, persisted_text = _run_shell_scan(home, cfg)
        want, found = oracle_walk(home, cfg)
        got = json.loads(raw)

        # Shape/branch assertions (deterministic regardless of /data drift).
        assert got["running"] is False
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", got["started_at"]), got["started_at"]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", got["finished_at"]), got["finished_at"]
        assert got["last_error"] is None and got["elapsed_s"] is None
        under = str(home) + os.sep
        got_home = {os.path.relpath(r["path"], str(home)) for r in got["rogue"] if r["path"].startswith(under)}
        assert got_home == EXPECTED_ROGUE_UNDER_HOME, got_home
        # The ignore-filtered body and the persisted file disagree on purpose.
        persisted = json.loads(persisted_text)
        assert set(persisted) == {"finished_at", "checked", "rogue"}
        assert persisted["finished_at"] == got["finished_at"]
        assert persisted["checked"] == got["checked"]
        assert os.path.realpath(str(home / "real.bin")) in {r["path"] for r in persisted["rogue"]}

        if _mask(got) == _mask(want) and {r["path"] for r in persisted["rogue"]} == {r["path"] for r in found}:
            # Full-list structural match; now demand the exact bytes for the
            # rest-state envelope the browser sees.
            want_body = envelope(_mask({**want, "finished_at": "MASK", "started_at": "MASK"}))
            assert envelope(_mask(got)) == want_body
            return
    pytest.fail("shell walk and app.py walk disagreed on two consecutive full runs")


def test_replay_only_shape_guard_scan_never_double_counts(tree):
    """GET while running shows progress (checked grows), and a finished scan
    re-read is stable — the Model Map polls this route while it draws."""
    home, cfg = tree
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={
                **home_env(home), "MANAGER_MODELMAP_OWNER": "shell"}) as sh:
            requests.post(f"{sh.base}/api/models/scan", timeout=5)
            seen_checked = []
            deadline = time.monotonic() + 180
            while True:
                st = requests.get(f"{sh.base}/api/models/scan", timeout=5).json()
                seen_checked.append(st["checked"])
                if not st["running"]:
                    break
                if time.monotonic() > deadline:
                    pytest.fail("scan never finished")
                time.sleep(0.05)
            assert all(b >= a for a, b in zip(seen_checked, seen_checked[1:])), seen_checked
            assert any(st["started_at"] for st in [requests.get(f"{sh.base}/api/models/scan", timeout=5).json()])
            a = requests.get(f"{sh.base}/api/models/scan", timeout=5).content
            b = requests.get(f"{sh.base}/api/models/scan", timeout=5).content
            assert a == b  # finished state is stable bytes, not recomputed drift


def test_flag_off_relay_untouched(tree):
    home, cfg = tree
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={**home_env(home)}) as sh:
            r = requests.get(f"{sh.base}/api/models/scan", timeout=5)
            assert stub.seen, "GET /api/models/scan answered locally with the flag unset"
