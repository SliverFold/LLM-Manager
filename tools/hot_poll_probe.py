#!/usr/bin/env python3
"""Phase E.5 probe: are the hot polled GETs answered locally, and what did that
save on THIS machine?

Nothing here is mocked — it reads the live backend (:9000) and the live shell
(:3000) and counts the backend's own CPU from /proc, so the numbers describe the
box, not a fixture:

  1. ownership: same route through both ports. A route the shell now answers
     itself still has to look like the backend's answer (same keys, same card
     names), so the comparison is per-field, with the volatile values allowed to
     differ because two reads of a live GPU are not the same read.
  2. cost: N sequential polls of each route, wall latency at :3000 plus the CPU
     seconds the PYTHON backend spent serving them. A promoted route should cost
     the backend ~one /api/authorize probe per poll instead of a payload build.

    ./tools/hot_poll_probe.py            # defaults: 60 polls
    ./tools/hot_poll_probe.py -n 200
"""
import argparse
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

import requests

BACKEND = "http://127.0.0.1:9000"
SHELL = "http://127.0.0.1:3000"
ROUTES = ["/api/gpu", "/api/system", "/api/services"]
# Values that move between any two reads of a live machine.
VOLATILE = {
    "utilization", "memory_used", "temperature", "memory_temperature",
    "power_draw", "clock_mhz", "cpu_percent", "cpu_temp_c", "ram_temp_c",
    "memory_percent", "memory_used_gb", "disk_percent", "disk_used_gb",
    "power_limit", "mem_clock_mhz",
}


def backend_pid():
    out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if ":9000" in line and "pid=" in line:
            return int(line.split("pid=")[1].split(",")[0])
    raise SystemExit("no backend listening on :9000")


def cpu_secs(pid):
    f = open(f"/proc/{pid}/stat").read().split()
    return (int(f[13]) + int(f[14])) / os.sysconf("SC_CLK_TCK")


def shape(v):
    """Type-level shape of a payload, so structure drift is caught even when the
    numbers legitimately differ."""
    if isinstance(v, dict):
        return {k: shape(v[k]) for k in sorted(v)}
    if isinstance(v, list):
        return [shape(x) for x in v]
    return type(v).__name__


def drift(a, b, path="$", out=None):
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append(f"{path}.{k}: shell answer has NO such key")
            elif k not in b:
                out.append(f"{path}.{k}: extra key in shell answer")
            else:
                drift(a[k], b[k], f"{path}.{k}", out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} entries vs {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            drift(x, y, f"{path}[{i}]", out)
    elif type(a) is not type(b):
        out.append(f"{path}: {type(a).__name__} vs {type(b).__name__}")
    elif a != b and path.rsplit(".", 1)[-1].rsplit("]", 1)[-1] not in VOLATILE:
        out.append(f"{path}: {a!r} vs {b!r}")
    return out


def bench(url, n):
    lat = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = requests.get(url, timeout=30)
        lat.append((time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            raise SystemExit(f"{url} -> {r.status_code}")
    lat.sort()
    return lat[len(lat) // 2], lat[int(len(lat) * 0.95)], lat[-1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=60, help="polls per route")
    a = ap.parse_args()
    pid = backend_pid()

    for route in ROUTES:
        py = requests.get(BACKEND + route, timeout=60).json()
        sh = requests.get(SHELL + route, timeout=60).json()
        same_shape = shape(py) == shape(sh)
        d = drift(sh, py)
        print(f"=== {route}: structure {'identical' if same_shape else 'DIFFERS'}, "
              f"{len(d)} value/key differences")
        for line in d[:20]:
            print("   ", line)

    print(f"\n=== {a.n} sequential polls per route (backend pid {pid})")
    total_saved = 0.0
    for route in ROUTES:
        c0 = cpu_secs(pid)
        p50, p95, mx = bench(SHELL + route, a.n)
        c1 = cpu_secs(pid)
        print(f"  {route:14} via :3000  p50={p50:6.2f} p95={p95:6.2f} max={mx:7.2f} ms"
              f"   backend CPU {c1 - c0:5.2f} s ({1000 * (c1 - c0) / a.n:4.2f} ms/poll)")
        total_saved += c1 - c0
    print(f"\nbackend CPU for {a.n * len(ROUTES)} dashboard polls: {total_saved:.2f} s")
    print("compare against the same run before promotion by checking out the "
          "previous release build.")


main()
