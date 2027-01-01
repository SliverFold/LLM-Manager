"""Phase I.1c part 2 parity: GET /api/models/map answered by the shell.

app.py's models_map() composes the flat _collect_all_models() sweep into the
Model Map card payload: roots (config dirs + drive mounts + service model
dirs) deepest-first, (name, path) dedupe merging from_service/size, size fill
for service entries (single file or dir of MODEL_SCAN_SUFFIXES weights),
scan_model_map_dirs merge (shard groups rolled into one entry, generic stems
prefixed by parent), _mm_match four-step claiming of path-less store/service
refs onto disk candidates ('_claimed' lands on the CANDIDATE), the final
installed-only pass (size>0, downloaded!=False, model-ignore.json, one entry
per physical path), and location rollup with stable sort by total_gb.

Two layers of guard, per this repo's convention:

* fixture half — every branch of that composition on an in-test tree with
  scan_drive_mounts OFF (hf repo-dir entry + name rewrite + weightless-repo
  skip, lmstudio dir with mmproj sidecar skip, gguf dir with mtp sidecar
  skip, map-dir shard pair merged + generic-stem display, service with a
  model_path (size filled) and one without (token-subset claim marks the
  disk candidate _claimed and its from_service merges in), ignore file
  hiding an entry). Machine-derived loader probes (a running ollama daemon
  answers on :11434 regardless of HOME) can only ADD entries, so the
  fixture assertions demand the fixture entries EXACTLY and demand that
  nothing unexpected appears UNDER the fixture home;

* live half — this box's real config dir against the real Flask backend,
  full bytes, one retry (the whole model map can legitimately move while
  a download runs; two consecutive mismatches are the failure signal).

Drift guards fail this file (not production) if app.py/base.py constants
that model_map.rs mirrors change.
"""

import json
import os
import re
import time

import pytest

requests = pytest.importorskip("requests")

import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REAL_CONFIG_DIR,
    Shell,
    StubBackend,
    home_env,
)

APP_SRC = os.path.normpath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "LLM-Manager", "app.py"))
BASE_SRC = os.path.normpath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "LLM-Manager", "loaders", "base.py"))
RS_MAP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "crates", "manager-server", "src", "model_map.rs")
GIB = 1024**3

try:
    import requests as _rq

    def _backend_up() -> bool:
        try:
            return _rq.get(f"{BACKEND}/api/manager/version", timeout=3).ok
        except _rq.RequestException:
            return False
except ImportError:  # pragma: no cover
    def _backend_up() -> bool:
        return False


def _src(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _py_block(src, pattern, why):
    m = re.search(pattern, _src(src), re.S)
    assert m, f"{why} no longer matches /{pattern}/ — update model_map.rs too"
    return m.group(1)


# ---------------------------------------------------------------------------
# Drift guards.
# ---------------------------------------------------------------------------

def test_model_map_skip_set_has_not_drifted():
    py = set(re.findall(r"'([^']+)'",
                        _py_block(BASE_SRC, r"MODEL_MAP_SKIP_DIRS = \{(.*?)\}", "base.py")))
    rs = set(re.findall(r'"([^"]+)"',
                        _src(RS_MAP).split("const MODEL_MAP_SKIP_DIRS")[1].split("];")[0]))
    assert py == rs, f"skip-set drift: py-only={py - rs} rs-only={rs - py}"


def test_weight_exts_and_generic_prefixes_have_not_drifted():
    py_ext = tuple(re.findall(r"'([^']+)'",
                              _py_block(BASE_SRC, r"MODEL_MAP_WEIGHT_EXTS = \((.*?)\)", "base.py")))
    rs_ext = tuple(re.findall(r'"([^"]+)"',
                              _src(RS_MAP).split("const MODEL_MAP_WEIGHT_EXTS")[1].split("];")[0]))
    assert py_ext == rs_ext
    py_gen = tuple(re.findall(r"'([^']+)'",
                              _py_block(BASE_SRC, r"_GENERIC_WEIGHT_PREFIXES = \((.*?)\)", "base.py")))
    rs_gen = tuple(re.findall(r'"([^"]+)"',
                              _src(RS_MAP).split("const GENERIC_WEIGHT_PREFIXES")[1].split("];")[0]))
    assert py_gen == rs_gen


def test_mm_match_regexes_have_not_drifted():
    app, rs = _src(APP_SRC), _src(RS_MAP)
    for literal in ("^(iq|q|nf|bf|fp|nvfp|mxfp|w)[0-9]",
                    "[^a-z0-9]+",
                    "\\s*\\([^()]*\\)$"):
        assert literal in app, f"app.py's _mm regex literal {literal!r} drifted — port it"
        assert literal in rs, f"model_map.rs lost the _mm regex literal {literal!r}"


# ---------------------------------------------------------------------------
# Fixture tree + assertions.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("i1c-map")
    home, cfg = root / "home", root / "config"
    cfg.mkdir(parents=True)

    def file(p, size):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as fh:
            fh.truncate(size)

    # 1) HF cache: one repo with weights, one weightless (skipped entirely).
    file(home / "hfc" / "hub" / "models--org--repo" / "snapshots" / "aaa" / "model.safetensors", GIB)
    file(home / "hfc" / "hub" / "models--org--repo" / "snapshots" / "aaa" / "config.json", 10)
    file(home / "hfc" / "hub" / "models--org--gone" / "snapshots" / "bbb" / "config.json", 10)
    # 2) lmstudio dir: sidecar must be skipped, real gguf kept.
    file(home / ".lmstudio" / "models" / "Qwen Test.gguf", 2 * GIB)
    file(home / ".lmstudio" / "models" / "mmproj-mm.gguf", 5 * GIB)
    # 3) configured gguf dir: mtp- sidecar skipped.
    file(home / "models" / "gguf" / "qwen-claim.gguf", 2 * GIB)
    file(home / "models" / "gguf" / "mtp-decoder.gguf", 3 * GIB)
    # 4) model-map dir: a shard PAIR (merged to one entry) + a plain weight
    #    with a generic stem (display gains the parent).
    file(home / "mapdir" / "model-00001-of-00002.safetensors", GIB)
    file(home / "mapdir" / "model-00002-of-00002.safetensors", GIB)
    file(home / "mapdir" / "weights.gguf", GIB)
    # 5) a served model file (service entry gets its size from here).
    file(home / "served" / "m.gguf", 4 * GIB)
    # 6) ignored: an entry that must NOT surface in the map body.
    file(home / "models" / "gguf" / "hidden.gguf", GIB)

    (cfg / "platform.json").write_text(json.dumps({
        "hf_cache": "~/hfc",
        "gguf_dirs": ["~/models/gguf"],
        "extra_model_dirs": [],
        "model_map_dirs": ["~/mapdir"],
        "scan_drive_mounts": False,
    }, indent=4), encoding="utf-8")
    (cfg / "services.json").write_text(json.dumps({
        "svc-1": {"name": "svc-1", "loader": "llama_cpp",
                  "model_path": str(home / "served" / "m.gguf"), "command": "x", "port": 8081},
        "svc-2": {"name": "Qwen Test", "loader": "lmstudio",
                  "command": "y", "port": 8082},
    }, indent=2), encoding="utf-8")
    (cfg / "model-ignore.json").write_text(json.dumps(
        {"ignored": [str(home / "models" / "gguf" / "hidden.gguf")]}, indent=2),
        encoding="utf-8")
    return home, cfg


def _get_map(home, cfg):
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={
                **home_env(home), "MANAGER_MODELMAP_OWNER": "shell"}) as sh:
            r = requests.get(f"{sh.base}/api/models/map", timeout=30)
            assert r.status_code == 200
            seen = list(stub.seen)
    # the ONLY relayed call is /installer/jobs — Python reads the installer
    # store in-process; the shell must ask the backend for the same rows.
    assert [s["path"] for s in seen] == ["/api/installer/jobs"], seen
    return r.json(), r.content


def _all_models(body):
    return [m for loc in body["locations"] for m in loc["models"]] + body["store"]


def test_map_fixture_branches(env):
    home, cfg = env
    body, raw = _get_map(home, cfg)
    assert set(body) == {"locations", "store", "total_models", "total_gb"}

    under = str(home) + os.sep
    mine = [m for m in _all_models(body) if (m.get("path") or "").startswith(under)]

    # hf: ONE entry per repo dir, name rewritten ('org/repo'), not the snapshot dir.
    hf = [m for m in mine if "/hfc/" in m["path"]]
    assert [m["name"] for m in hf] == ["org/repo"], hf
    assert hf[0]["source"] == "hf_cache" and hf[0]["size_gb"] == 1.0
    assert hf[0]["format"] == "weights"
    assert "models--org--gone" not in json.dumps(body)  # weightless repo skipped

    # lmstudio: real file present with BOTH loader tags; sidecar absent.
    lm = [m for m in mine if ".lmstudio" in m["path"]]
    assert [m["name"] for m in lm] == ["Qwen Test.gguf"], lm
    assert lm[0]["source"] == "lmstudio_models" and lm[0]["size_gb"] == 2.0
    assert "mmproj-mm.gguf" not in json.dumps(body)

    # gguf dir: mtp sidecar absent, real file present.
    gg = [m for m in mine if m["path"].startswith(str(home / "models" / "gguf"))]
    names = {m["name"] for m in gg}
    assert "mtp-decoder.gguf" not in names and "qwen-claim.gguf" in names
    assert "hidden.gguf" not in names  # model-ignore.json applied

    # map dir: the shard pair merged into ONE entry; generic stems (groups AND
    # singles) gain the parent prefix.
    md = [m for m in mine if m["path"].startswith(str(home / "mapdir"))]
    mdn = {m["name"]: m for m in md}
    assert "mapdir/model.safetensors" in mdn, mdn
    assert mdn["mapdir/model.safetensors"]["size_gb"] == 2.0
    assert mdn["mapdir/model.safetensors"]["path"].endswith("model-00001-of-00002.safetensors")
    assert not any(n.startswith("model-0000") for n in mdn), mdn
    assert "mapdir/weights.gguf" in mdn, mdn

    # service WITH model_path: entry under the service dir, size filled.
    sv = [m for m in mine if m["path"] == str(home / "served" / "m.gguf")]
    assert len(sv) == 1, sv  # one entry per physical path (service+disk merged)
    assert sv[0]["size_gb"] == 4.0
    assert sv[0].get("from_service") == "svc-1"

    # service WITHOUT model_path: token-subset claim resolved it onto the
    # lmstudio file — the CANDIDATE carries _claimed, and the merged entry
    # keeps from_service.
    claimed = [m for m in mine if m["path"] == str(home / ".lmstudio" / "models" / "Qwen Test.gguf")]
    assert len(claimed) == 1 and claimed[0]["_claimed"] is True
    assert claimed[0].get("from_service") == "svc-2"

    # nothing unexpected lives under the fixture home (machine loader probes
    # may add entries elsewhere; they may not fork the fixture's).
    assert {m["path"] for m in mine} == {
        str(home / "hfc" / "hub" / "models--org--repo"),
        str(home / ".lmstudio" / "models" / "Qwen Test.gguf"),
        str(home / "models" / "gguf" / "qwen-claim.gguf"),
        str(home / "mapdir" / "model-00001-of-00002.safetensors"),
        str(home / "mapdir" / "weights.gguf"),
        str(home / "served" / "m.gguf"),
    }, sorted(m["path"] for m in mine)

    # location rollup: labels are the configured roots, not per-repo dirs.
    labels = {loc["path"] for loc in body["locations"]}
    for want in (str(home / "hfc"), str(home / ".lmstudio" / "models"),
                 str(home / "models" / "gguf"), str(home / "mapdir"), str(home / "served")):
        assert want in labels, labels
    for loc in body["locations"]:
        assert loc["count"] == len(loc["models"])
        assert loc["total_gb"] == round(sum(m.get("size_gb") or 0 for m in loc["models"]), 1)


def test_map_fixture_is_cached_bytes(env):
    home, cfg = env
    _, a = _get_map(home, cfg)
    _, b = _get_map(home, cfg)
    assert a == b  # the 15 s TTL cache must not change a single byte


# ---------------------------------------------------------------------------
# Live half: this rig's real map, Python vs Rust, byte for byte.
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _backend_up(), reason=f"no live backend at {BACKEND}")
def test_live_map_bytes_match():
    for attempt in (1, 2):
        with Shell(BACKEND, REAL_CONFIG_DIR,
                   extra_env={"MANAGER_MODELMAP_OWNER": "shell"}) as sh:
            py = requests.get(f"{BACKEND}/api/models/map", timeout=60).content
            rs = requests.get(f"{sh.base}/api/models/map", timeout=60).content
        if py == rs:
            return
        time.sleep(1.0)  # model dirs can legitimately move mid-test; retry once
    pytest.fail("live map bytes differ twice: Rust shell vs Flask backend")
