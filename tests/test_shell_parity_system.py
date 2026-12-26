"""Phase D.9 parity: `GET /api/system` answered by the Rust shell.

The stat bar has to survive a dead backend, because every number on it is about
the *machine* (CPU load, RAM, per-drive free space, RAM+VRAM capacity) and not
about the manager's own state. So the shell relays Flask's answer while the
backend listens, and only when nothing answers on the backend's port does it
read /proc and /sys itself. Same rule, same trigger as /api/gpu (D.6) and
/api/services (D.8).

Live counters move between two reads, so the checks split by how much a value is
allowed to change:

  STRUCTURE — key sets, one entry per whole drive, mount/fstype provenance,
              sort order, label rule: exact.
  HARDWARE  — RAM, per-card VRAM, CPU model/threads/avx2, render group: exact
              (both sides cache the probe for 300 s).
  COUNTERS  — CPU %, RAM/disk GB and %: same units and rounding, compared with a
              drift allowance, because two reads seconds apart differ.
  cpu_percent on the first read is 0.0 on both sides — psutil's non-blocking
  delta has no previous sample, and the shell copies that rather than inventing
  a load figure.

Run: .venv/bin/python -m pytest tests/test_shell_parity_system.py -q
"""
from __future__ import annotations

import json
import sys
import time

import pytest

requests = pytest.importorskip("requests")

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    BIN,
    REAL_CONFIG_DIR,
    REPO,
    Shell,
)

STAT_KEYS = {
    "boot_time", "cpu_percent", "cpu_name", "cpu_mhz", "cpu_temp_c", "ram_temp_c",
    "memory_percent", "memory_used_gb", "memory_total_gb",
    "disk_percent", "disk_used_gb", "disk_total_gb", "disks", "hardware",
}
DISK_KEYS = {
    "device", "model", "size_gb", "mount", "fstype",
    "used_gb", "total_gb", "percent", "label",
}
HW_KEYS = {
    "checked", "ram_gb", "vram_gb", "capacity_gb", "cards",
    "method", "cpu", "render_gid", "errors",
}

# A port nothing can listen on: the relay's connect fails, which is the one
# condition under which the shell is allowed to answer for itself.
DEAD = "http://127.0.0.1:1"


def dead_shell() -> Shell:
    return Shell(DEAD, REAL_CONFIG_DIR)


def live_system():
    """The real backend's answer, or None when the backend is down."""
    try:
        r = requests.get(f"{BACKEND}/api/system", timeout=8)
        return r.json() if r.status_code == 200 else None
    except requests.RequestException:
        return None


def round1(x):
    return float(f"{x:.1}")


def test_the_shell_answers_when_no_backend_listens():
    with dead_shell() as sh:
        r = requests.get(f"{sh.base}/api/system", timeout=25)
        assert r.status_code == 200, r.status_code
        data = r.json()
        assert set(data) == STAT_KEYS, sorted(data.keys() ^ STAT_KEYS)
        # Flask's json.dumps: sorted keys, tight separators, trailing newline.
        assert r.content.endswith(b"\n")
        assert (json.dumps(json.loads(r.content), sort_keys=True,
                           separators=(",", ":")).encode() + b"\n") == r.content


def test_disks_match_the_backends_drive_list_entry_for_entry():
    live = live_system()
    if live is None:
        pytest.skip(f"no live backend at {BACKEND}")
    with dead_shell() as sh:
        mine = requests.get(f"{sh.base}/api/system", timeout=25).json()
    assert [d["device"] for d in mine["disks"]] == [d["device"] for d in live["disks"]]
    for a, b in zip(mine["disks"], live["disks"]):
        assert set(a) == DISK_KEYS, sorted(a)
        for key in ("model", "mount", "fstype", "label"):
            assert a[key] == b[key], (a["device"], key, a[key], b[key])
        assert round1(a["size_gb"]) == round1(b["size_gb"])
        if a["percent"] is not None:
            # used% divides by used+f_bavail (root's reserved blocks are not
            # usable); a difference here means the formula drifted.
            assert abs(a["percent"] - b["percent"]) <= 0.3, (a["device"], a, b)
            assert abs(a["used_gb"] - b["used_gb"]) <= 0.5
            assert abs(a["total_gb"] - b["total_gb"]) <= 0.05


def test_hardware_block_is_byte_identical():
    live = live_system()
    if live is None:
        pytest.skip(f"no live backend at {BACKEND}")
    with dead_shell() as sh:
        mine = requests.get(f"{sh.base}/api/system", timeout=25).json()["hardware"]
    assert set(mine) == HW_KEYS, sorted(mine)
    a = json.dumps(mine, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
    b = json.dumps(live["hardware"], sort_keys=True, separators=(",", ":"),
                   ensure_ascii=True).encode() + b"\n"
    assert a == b, f"\n shell: {a[:700]!r}\n live : {b[:700]!r}"


def test_summary_counters_agree_within_drift():
    live = live_system()
    if live is None:
        pytest.skip(f"no live backend at {BACKEND}")
    with dead_shell() as sh:
        mine = requests.get(f"{sh.base}/api/system", timeout=25).json()
    for key, tol in (("memory_total_gb", 0.05), ("memory_used_gb", 0.8),
                     ("disk_total_gb", 0.05), ("disk_used_gb", 0.8)):
        assert abs(mine[key] - live[key]) <= tol, (key, mine[key], live[key])
    for key in ("memory_percent", "disk_percent"):
        assert abs(mine[key] - live[key]) <= 1.0, (key, mine[key], live[key])
    assert mine["cpu_name"] == live["cpu_name"]
    assert abs(mine["cpu_temp_c"] - live["cpu_temp_c"]) <= 6.0, (
        mine["cpu_temp_c"], live["cpu_temp_c"])
    # The RAM+VRAM figure is what the download card gates on; it must agree.
    assert mine["hardware"]["capacity_gb"] == live["hardware"]["capacity_gb"]


def test_first_cpu_percent_is_zero_like_psutil_then_a_real_delta():
    with dead_shell() as sh:
        first = requests.get(f"{sh.base}/api/system", timeout=25).json()
        assert first["cpu_percent"] == 0.0, first["cpu_percent"]
        time.sleep(1.5)
        second = requests.get(f"{sh.base}/api/system", timeout=25).json()
        assert 0.0 <= second["cpu_percent"] <= 100.0
        assert second["cpu_mhz"] > 0.0


def test_disk_list_is_whole_drives_sorted_mounted_first():
    with dead_shell() as sh:
        disks = requests.get(f"{sh.base}/api/system", timeout=25).json()["disks"]
    assert disks, "this machine has at least one whole drive"
    names = [d["device"] for d in disks]
    assert not any(n.startswith(("loop", "zram", "dm-", "ram")) for n in names), names
    mounted = [d["mount"] is not None for d in disks]
    assert mounted == sorted(mounted, reverse=True), names
    for a, b in zip(disks, disks[1:]):
        if a["mount"] is not None and b["mount"] is not None:
            assert a["size_gb"] >= b["size_gb"], (a["device"], b["device"])
    for d in disks:
        assert d["size_gb"] > 0
        assert d["label"] == (d["model"] or d["device"])


def test_relay_passes_the_backends_answer_through_untouched():
    live = live_system()
    if live is None:
        pytest.skip(f"no live backend at {BACKEND}")
    with Shell(BACKEND, REAL_CONFIG_DIR) as sh:
        mine = requests.get(f"{sh.base}/api/system", timeout=15).json()
    assert set(mine) == set(live), sorted(mine.keys() ^ live.keys())
    assert [d["device"] for d in mine["disks"]] == [d["device"] for d in live["disks"]]
    # The hardware probe is cached for 300 s on both sides, so a relayed answer
    # carries Flask's block, not a fresh probe.
    assert mine["hardware"] == live["hardware"]


def main():
    for fn in [test_the_shell_answers_when_no_backend_listens,
               test_disks_match_the_backends_drive_list_entry_for_entry,
               test_hardware_block_is_byte_identical,
               test_summary_counters_agree_within_drift,
               test_first_cpu_percent_is_zero_like_psutil_then_a_real_delta,
               test_disk_list_is_whole_drives_sorted_mounted_first,
               test_relay_passes_the_backends_answer_through_untouched]:
        try:
            fn()
        except Exception as exc:
            print(f"FAIL {fn.__name__}: {exc.__class__.__name__}: {exc}")
        else:
            print(f"ok   {fn.__name__}")


if __name__ == "__main__":
    main()
    sys.exit(0)
