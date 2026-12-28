"""Phase D.6 parity: the shell answers GET /api/gpu ONLY when the backend is not
listening at all (crashed / restarting / half-upgraded).

That qualifier changes what "parity" can mean. While the backend answers, this
route is relayed untouched, so there is no byte-comparison to win — the backend's
rocm-smi card names, its 1 h name cache and its 2 s poll caching all stay in
charge. What has to be true is narrower and harder to see: when the backend is
gone, the numbers the shell puts on screen must be the numbers the same Python
would have read from the same sysfs tree. So:

A. SEMANTICS, BYTE FOR BYTE. app.py's `_gpu_amd_sysfs` + `_hwmon_sensors` +
   `_amd_power_avg` are lifted out of app.py by AST and run against a fabricated
   drm tree (their `/sys/class/drm` literal rewritten to the fixture); the shell,
   pointed at the same fixture through MANAGER_DRM_DIR with no backend in front
   of it, must answer with exactly Flask's bytes for that answer. This is the
   test that catches a wrong unit (MiB vs bytes), `card1-DP-1` counted as a
   card, edge instead of junction, or `power1_input` (empty on gfx12xx) used
   instead of `power1_average`.

B. RELAY UNTOUCHED while a backend is up, and a backend that answers with a 500
   KEEPS its 500 — the fallback is for "nothing listening", not for "the backend
   is broken", and papering over the second is how a dead manager becomes
   invisible.

C. THE REAL MACHINE: shell-vs-live-:9000 on fields that cannot move between two
   reads (card count, index, vendor, total VRAM).
"""

import ast
import json
import os
import pathlib
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

requests = pytest.importorskip("requests")

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REPO,
    Shell,
    StubBackend,
    envelope,
    free_port,
)

# Values copied from this box (gfx12xx: no mclk freq sensor, power1_input empty,
# sysfs cards start at 1, junction is temp2).
CARDS = [
    ("card1", "22", "33206595584", "34208743424", "64000", "68000", "829000000", "89500000"),
    ("card2", "0", "1073741824", "17179869184", "45000", "51000", "2204000000", "4990000"),
]


def build_fixture(root: pathlib.Path) -> pathlib.Path:
    for card, busy, used, total, edge, junction, sclk, avg in CARDS:
        d = root / card / "device"
        (d / "hwmon" / "hwmon2").mkdir(parents=True)
        (d / "gpu_busy_percent").write_text(busy + "\n")
        (d / "mem_info_vram_used").write_text(used + "\n")
        (d / "mem_info_vram_total").write_text(total + "\n")
        h = d / "hwmon" / "hwmon2"
        for label, val in (("freq1", "sclk"), ("power1", "PPT"), ("temp1", "edge"),
                           ("temp2", "junction")):
            (h / f"{label}_label").write_text(val + "\n")
        (h / "freq1_input").write_text(sclk + "\n")
        (h / "power1_input").write_text("\n")       # gfx12xx leaves this empty
        (h / "power1_average").write_text(avg + "\n")
        (h / "power1_cap").write_text("300000000\n")
        (h / "temp1_input").write_text(edge + "\n")
        (h / "temp2_input").write_text(junction + "\n")
    (root / "card1-DP-1").mkdir()
    (root / "renderD128").mkdir()
    return root


def gpu_reader_py(fixture: pathlib.Path):
    """app.py's own GPU reader, run against `fixture` instead of /sys/class/drm.

    Lifted by AST rather than re-typed so it cannot quietly disagree with the
    file it is supposed to describe. Since E.5 (4d0cdc8) the shell pays the
    SAME rocm-smi name call app.py pays (hourly cache), so the name chain is
    lifted too rather than stubbed — both sides then resolve rocm-smi through
    the same PATH the fixture inherited and get the same names. Card names
    only change at reboot, so the two calls cannot race each other.
    """
    tree = ast.parse(open(os.path.join(REPO, "app.py"), encoding="utf-8").read())
    want = {"_gpu_amd_sysfs", "_hwmon_sensors", "_amd_power_avg",
            "_rocm_smi", "_gpu_names_rocm", "_gpu_names_cached"}
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in want]
    assert len(funcs) == 6, "app.py renamed a GPU helper; the oracle is stale"

    # Redirect at the literal, not by subclassing Path: 3.13 rewrote pathlib and
    # a custom __new__ is no longer a reliable seam. The only absolute path these
    # three functions start from is '/sys/class/drm'.
    for f in funcs:
        for node in ast.walk(f):
            if isinstance(node, ast.Constant) and node.value == "/sys/class/drm":
                node.value = str(fixture)
    mod = ast.Module(body=funcs, type_ignores=[])

    import json as _json, shutil, subprocess as _sp, time as _t
    ns = {"Path": pathlib.Path, "shutil": shutil,
          "json": _json, "subprocess": _sp, "time": _t, "os": os,
          "_GPU_NAMES_CACHE": {"ts": 0.0, "names": {}}, "_GPU_NAMES_TTL": 3600.0}
    exec(compile(ast.fix_missing_locations(mod), "<app.py gpu>", "exec"), ns)
    return ns["_gpu_amd_sysfs"]


def dead_backend() -> str:
    p = free_port()
    socket.socket().close()
    return f"http://127.0.0.1:{p}"


@pytest.fixture(scope="module")
def drm(tmp_path_factory):
    return build_fixture(tmp_path_factory.mktemp("drm"))


@pytest.fixture(scope="module")
def orphan_shell(tmp_path_factory, drm):
    """A shell with nobody behind it — the state a crashed backend leaves."""
    cfg = tmp_path_factory.mktemp("gpu-cfg")
    with Shell(dead_backend(), str(cfg), extra_env={"MANAGER_DRM_DIR": str(drm)}) as sh:
        yield sh


def test_fallback_matches_app_py_byte_for_byte(orphan_shell, drm):
    want = envelope(gpu_reader_py(drm)())
    got = requests.get(f"{orphan_shell.base}/api/gpu", timeout=10)
    assert got.status_code == 200, got.text[:200]
    assert got.content == want, (got.content, want)
    cards = json.loads(got.content)
    assert len(cards) == 2, "connector dirs are not cards"
    assert cards[0]["memory_used"] == pytest.approx(33206595584 / 1024**2), "MiB, not bytes"
    assert cards[0]["temperature"] == 68.0, "junction (hotspot), not edge"
    assert cards[0]["power_draw"] == pytest.approx(89.5), "power1_average, uW -> W"
    assert cards[0]["clock_mhz"] == 829.0
    assert cards[0]["mem_clock_mhz"] == 0.0, "gfx12xx has no mclk sensor"


def test_answered_locally_even_while_the_backend_answers():
    """E.5 (4d0cdc8) superseded the D.6 relay-first rule for /api/gpu: the
    two-second poll must not wake the Python backend to re-read sysfs, so the
    shell answers even when a healthy backend is listening."""
    with StubBackend() as stub:
        cfg = os.path.join("/nonexistent-config-is-fine-here")
        with Shell(stub.url, cfg) as sh:  # real sysfs: gpus non-empty, answered here
            r = requests.get(f"{sh.base}/api/gpu", timeout=10)
            assert r.status_code == 200, r.text[:200]
            assert json.loads(r.content)  # our envelope, not the stub's 418
            assert not any("/api/gpu" in s["path"] for s in stub.seen)


class _Broken(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(500)
        self.send_header("content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"backend exploded")

    def log_message(self, *a):
        pass


def test_a_broken_backend_keeps_its_500(tmp_path, drm):
    """'Nothing listening' gets a fallback; 'the backend answered badly' does
    not, or a manager that is failing every poll becomes invisible."""
    httpd = HTTPServer(("127.0.0.1", free_port()), _Broken)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        with Shell(f"http://{httpd.server_address[0]}:{httpd.server_address[1]}",
                   str(tmp_path), extra_env={"MANAGER_DRM_DIR": str(drm)}) as sh:
            r = requests.get(f"{sh.base}/api/gpu", timeout=10)
            assert r.status_code == 500, r.text[:200]
            assert r.text.strip() == "backend exploded"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def _live_backend_up():
    try:
        return requests.get(f"{BACKEND}/api/manager/version", timeout=3).ok
    except requests.RequestException:
        return False


def test_real_machine_agrees_on_fields_that_cannot_move(tmp_path):
    if not _live_backend_up():
        pytest.skip(f"no live backend at {BACKEND}")
    # No MANAGER_DRM_DIR: the shell reads the same /sys/class/drm the backend does.
    with Shell(dead_backend(), str(tmp_path)) as sh:
        mine = json.loads(requests.get(f"{sh.base}/api/gpu", timeout=10).content)
    theirs = requests.get(f"{BACKEND}/api/gpu", timeout=10).json()
    assert len(mine) == len(theirs), (mine, theirs)
    for a, b in zip(mine, theirs):
        assert a["index"] == b["index"]
        assert a["vendor"] == b["vendor"]
        assert a["memory_total"] == pytest.approx(b["memory_total"], rel=1e-9)
        for k in ("utilization", "temperature", "power_draw", "clock_mhz"):
            assert isinstance(a[k], float) and a[k] >= 0.0, (k, a[k])