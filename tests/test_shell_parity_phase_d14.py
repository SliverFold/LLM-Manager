"""Phase D.14 parity: service config, installer last-logs, benchmark results.

Three more shell-answered GETs joined the wall in D.14:
  GET /api/service/<key>/config   (services.json)
  GET /api/installer/last-logs    (~/logs mtime scan)
  GET /api/benchmarks/results     (~/logs/benchmarks reports + sidecars)

Same contract as the D.1 tests: a throwaway-port shell against the LIVE
backend on :9000, read-only paths only, parsed-JSON equality (key order is
not the contract; the data is). Paths are discovered from the live box —
service keys from /api/services, benchmark prefixes from the real
~/logs/benchmarks filenames — so the comparison covers the JSON that is
actually on disk, including the .suite/.preset sidecar arms when they exist.
A key that is NOT in services.json is included too: the 404 arm must match.
"""

import glob
import os
from urllib.parse import quote

import pytest

requests = pytest.importorskip("requests")

from tests.test_shell_parity_phase_d1 import BACKEND, Shell  # reuse harness


def _paths() -> list[str]:
    paths = ["/api/installer/last-logs", "/api/service/__definitely_not_a_key__/config"]
    try:
        data = requests.get(f"{BACKEND}/api/services", timeout=5).json()
        keys = list(data.get("services", data).keys())[:3] if isinstance(data, dict) else []
        for k in keys:
            paths.append(f"/api/service/{quote(k, safe='')}/config")
    except Exception:
        pass
    prefixes: list[str] = []
    for f in sorted(glob.glob(os.path.expanduser("~/logs/benchmarks/*.json"))):
        name = os.path.basename(f)
        stem = name[: -len(".json")]
        # glob is {service}_*.json with a trailing _<digits> from the writer;
        # the longest split keeps services whose names contain underscores.
        idx = stem.rfind("_")
        if idx > 0:
            p = stem[:idx]
            if p not in prefixes:
                prefixes.append(p)
        if len(prefixes) >= 3:
            break
    if not prefixes:  # fresh box: still proves the empty-list answer matches
        prefixes = ["vllm"]
    for p in prefixes:
        paths.append(f"/api/benchmarks/results?service={quote(p, safe='')}&limit=3")
    return paths


@pytest.fixture(scope="module")
def shell():
    s = Shell()
    yield s
    s.stop()


@pytest.mark.parametrize("path", _paths())
def test_shell_answer_matches_backend_json(shell, path):
    got = requests.get(f"http://127.0.0.1:{shell.port}{path}", timeout=10)
    want = requests.get(f"{BACKEND}{path}", timeout=10)
    assert got.status_code == want.status_code, path
    assert got.headers.get("content-type", "").startswith("application/json"), path
    assert got.json() == want.json(), path
