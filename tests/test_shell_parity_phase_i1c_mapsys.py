"""Phase I.1c part 3 parity: GET /api/models/map/system + map/reveal.

app.py's map-system block answers the Model Map page's own footprint panel:
docker images/containers/volumes via the CLI (app.py's exact parsers), the
HOME pyvenv.cfg walk (depth-4 descent stop, _PRUNE_DIRS, .hermes/installs
appended), Hermes profile + LM Studio session counts, OpenViking du trees
with remembered sizes for zero du's, a 60 s TTL cache with
stale-while-revalidate, and config/model-map-system.json (indent=2) as the
cross-restart seed. Reveal = expanduser/realpath/exists + finder cascade.

Fixture half asserts the deterministic parts EXACTLY against in-test oracle
computations (du is run the same way both sides), leaves the docker section
shape-checked only (it reflects the box, not the fixture), and proves the
results-file seed round trip + the TTL cache (a second call inside 60 s
re-emits byte-identical content including computed_at). Live half compares
both engines on this box: docker section bytes (uptime tails normalized —
chats/venvs/OpenViking legitimately move while the rig works),
top-level shape, section membership, and the reveal error bytes.

Drift guards fail this file if app.py's TTL / prune set / regex literals
change out from under map_system.rs.
"""

import json
import os
import re
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    Shell,
    StubBackend,
    home_env,
)

APP_SRC = os.path.normpath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "LLM-Manager", "app.py"))
RS_SYS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "crates", "manager-server", "src", "map_system.rs")
GIB = 1024**3


def _src(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# Drift guards.
# ---------------------------------------------------------------------------

def test_prune_dirs_and_ttl_have_not_drifted():
    app, rs = _src(APP_SRC), _src(RS_SYS)
    m = re.search(r"\n    PRUNE = \{(.*?)\}", app, re.S)
    assert m, "app.py's venv-walk PRUNE set no longer matches — update map_system.rs"
    py = set(re.findall(r"'([^']+)'", m.group(1)))
    rs_set = set(re.findall(r'"([^"]+)"', rs.split("const PRUNE")[1].split("];")[0]))
    assert py == rs_set, f"prune drift: py-only={py - rs_set} rs-only={rs_set - py}"
    assert re.search(r"MAP_SYSTEM_TTL\s*=\s*60(\.0)?\b", app), "app.py's TTL changed"
    assert "const TTL: f64 = 60.0;" in rs, "map_system.rs's TTL drifted"


def test_size_regexes_have_not_drifted():
    app, rs = _src(APP_SRC), _src(RS_SYS)
    for literal in (r"^([\d.]+)\s*([BKMGT]?)[Bb]?(?:\s|$)",
                    r"^([\d.]+\s*[BKMGT]?B?)"):
        assert literal in app, f"app.py's size regex {literal!r} drifted — port it"
        assert literal in rs, f"map_system.rs lost the size regex {literal!r}"


# ---------------------------------------------------------------------------
# Fixture tree.
# ---------------------------------------------------------------------------

def _du_gb(path):
    out = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0
    return round(int(out.stdout.split()[0]) / GIB, 3)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("i1c-mapsys")
    home, cfg = root / "home", root / "config"
    cfg.mkdir(parents=True)

    def file(p, size):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as fh:
            fh.truncate(size)

    # venvs: found at depth 1 and 2; depth-4 dir must NOT be scanned;
    # prune dirs must not descend even shallowly.
    file(home / "venvs" / "a" / "pyvenv.cfg", 20)
    file(home / "venvs" / "a" / "lib" / "x.py", 50)
    file(home / "w" / "x" / "y" / "pyvenv.cfg", 20)
    file(home / "d0" / "d1" / "d2" / "d3" / "d4" / "pyvenv.cfg", 20)
    file(home / "node_modules" / "z" / "pyvenv.cfg", 20)
    (home / ".hermes" / "installs").mkdir(parents=True)
    file(home / ".hermes" / "installs" / "h.bin", 1024)

    # chats: profile alpha has two session files, beta has none (no entry),
    # the legacy default dir has one (files OR bytes keep it).
    file(home / ".hermes" / "profiles" / "alpha" / "sessions" / "s1.jsonl", 400)
    file(home / ".hermes" / "profiles" / "alpha" / "sessions" / "s2.jsonl", 600)
    (home / ".hermes" / "profiles" / "beta" / "sessions").mkdir(parents=True)
    file(home / ".hermes" / "sessions" / "old.jsonl", 800)

    # OpenViking: root + workspace + models trees.
    file(home / ".openviking" / "state.json", 100)
    file(home / ".openviking" / "workspace" / "note.md", 2000)
    file(home / ".openviking" / "models" / "w.bin", 5000)
    return home, cfg


def _get_system(home, cfg, refresh=True):
    q = "?refresh=1" if refresh else ""
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={
                **home_env(home),
                "MANAGER_MODELMAP_OWNER": "shell",
                "HERMES_HOME": "",  # keep the walk inside the fixture home
        }) as sh:
            r = requests.get(f"{sh.base}/api/models/map/system{q}", timeout=120)
            assert r.status_code == 200
            seen = list(stub.seen)
            r2 = requests.get(f"{sh.base}/api/models/map/system", timeout=30)
            assert r2.status_code == 200
    # the footprint scan makes no relayed calls at all
    assert seen == [], seen
    return r.json(), r.content, r2.content


def test_system_fixture_sections(env):
    home, cfg = env
    body, raw, raw_cached = _get_system(home, cfg)
    assert set(body) == {"docker", "venvs", "chats", "memory", "computed_at"}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", body["computed_at"])

    # TTL 60: the second (non-forced) call serves the cached body byte-identically.
    assert raw_cached == raw

    # docker: box state, not fixture state — shape only.
    assert set(body["docker"]) == {"images", "images_total_gb", "containers",
                                   "containers_total_gb", "volumes",
                                   "volumes_total_gb"}

    # venvs: exact paths (sorted, depth-4 and pruned dirs absent) + du sizes.
    want_paths = sorted([str(home / ".hermes" / "installs"),
                         str(home / "venvs" / "a"),
                         str(home / "w" / "x" / "y")])
    got = body["venvs"]
    assert [v["path"] for v in got] == want_paths, got
    for v in got:
        assert v["size_gb"] == _du_gb(v["path"]), v
    # ... and the display sort is size-descending.
    assert [v["size_gb"] for v in got] == sorted((v["size_gb"] for v in got), reverse=True)

    # chats: EVERY profile dir gets an entry (beta is empty but present),
    # names carry the 'Hermes \u00b7 ' prefix; sorted size-desc.
    want = [
        {"name": "Hermes \u00b7 alpha", "files": 2, "size_gb": round(1000 / GIB, 3)},
        {"name": "Hermes \u00b7 beta", "files": 0, "size_gb": 0.0},
        {"name": "Hermes \u00b7 default", "files": 1, "size_gb": round(800 / GIB, 3)},
    ]
    assert sorted(body["chats"], key=lambda c: c["name"]) == want, body["chats"]
    assert [c["size_gb"] for c in body["chats"]] == sorted(
        (c["size_gb"] for c in body["chats"]), reverse=True)

    # OpenViking: FLAT du keys (path, size_gb, workspace_gb, models_gb).
    ov = body["memory"]["openviking"]
    assert ov["path"] == str(home / ".openviking")
    assert ov["size_gb"] == _du_gb(home / ".openviking")
    assert ov["workspace_gb"] == _du_gb(home / ".openviking" / "workspace")
    assert ov["models_gb"] == _du_gb(home / ".openviking" / "models")

    # the results file persisted and re-reads as a valid seed shape.
    seed = json.loads((cfg / "model-map-system.json").read_text(encoding="utf-8"))
    assert seed["docker"] is not None and seed["venvs"] is not None
    assert seed["venvs"] == body["venvs"]


def test_reveal_missing_path(env):
    home, cfg = env
    with StubBackend() as stub:
        with Shell(stub.url, str(cfg), extra_env={
                **home_env(home), "MANAGER_MODELMAP_OWNER": "shell"}) as sh:
            r = requests.post(f"{sh.base}/api/models/map/reveal",
                              json={"path": str(home / "nope")}, timeout=10)
            assert r.status_code == 200
            assert r.json() == {"error": "path does not exist", "success": False}
            assert list(stub.seen) == []


# ---------------------------------------------------------------------------
# Live half.
# ---------------------------------------------------------------------------

def test_live_system_docker_section_bytes():
    try:
        a = requests.get(f"{BACKEND}/api/models/map/system?refresh=1", timeout=120)
        b = requests.get("http://127.0.0.1:3000/api/models/map/system?refresh=1",
                         timeout=120)
    except requests.RequestException as exc:
        pytest.skip(f"backend or shell unreachable: {exc}")
    assert a.status_code == 200 and b.status_code == 200
    da, db = a.json(), b.json()
    assert set(da) == set(db)
    # computed_at differs by design; docker is the box-static section —
    # EXCEPT the container status strings carry an uptime clock that can
    # tick between the two live scans ("Up 15 minutes" vs "Up 14 minutes").
    # Normalize the moving tail to the state word; names, sizes and states
    # still compare byte-exact, so the engines are still held to the same
    # containers, sizes and states.
    def _docker_norm(d):
        s = json.dumps(d, sort_keys=True)
        return re.sub(r'"(Up|Exited|Created|Restarting|Removing|Paused|Dead)[^"]*"',
                      r'"\1"', s)
    assert _docker_norm(da["docker"]) == _docker_norm(db["docker"]), \
        "docker sections diverged"
    # venvs/chats: same MEMBERSHIP (sizes legitimately move while the rig works).
    assert [v["path"] for v in da["venvs"]] or [v["path"] for v in db["venvs"]]
    for x, y in zip(sorted(da["venvs"], key=lambda v: v["path"]),
                    sorted(db["venvs"], key=lambda v: v["path"])):
        assert x["path"] == y["path"]
    assert sorted(c["name"] for c in da["chats"]) == sorted(c["name"] for c in db["chats"])
    # OpenViking exists on both engines.
    assert da["memory"]["openviking"]["path"] == db["memory"]["openviking"]["path"]

    for base in (BACKEND, "http://127.0.0.1:3000"):
        r = requests.post(f"{base}/api/models/map/reveal",
                          json={"path": "/nonexistent-reveal-parity-probe"}, timeout=10)
        assert r.status_code == 200
        assert r.content == b'{"error":"path does not exist","success":false}\n', r.content


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
