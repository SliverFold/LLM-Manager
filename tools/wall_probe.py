"""Wall probe: every GET the shell's own wall recognizes, shell vs backend.

Read-only. Used on the live box after a restart: it is the fast answer to "is the
deployed shell agreeing with the backend on every card route?", and it names the
route when it doesn't.
"""
import concurrent.futures as cf
import json
import os
import subprocess
import sys

SHELL = os.environ.get("SHELL_URL", "http://127.0.0.1:3000")
BACKEND = os.environ.get("BACKEND_URL", "http://127.0.0.1:9000")

import requests  # noqa: E402

# The wall table in the shell source, read as data (path strings only).
src = subprocess.run(
    ["git", "-C", os.environ.get("REPO", "/home/j/wt-port"),
     "show", "HEAD:crates/manager-server/src/lib.rs"],
    capture_output=True, text=True, check=True).stdout
paths = []
for line in src.splitlines():
    s = line.strip()
    if s.startswith('"GET /api/') or s.startswith('"GET /"'):
        p = s.strip('",').split(" ", 1)[1].split(" ")[0]
        if "<" not in p and p not in paths:
            paths.append(p)
# Parameterized routes get the shapes the frontend actually sends.
paths += [
    "/api/benchmarks/results?service=strata_qwen3_8_flash_next_iq3_s",
    "/api/models/browse?dir=" + os.path.expanduser("~"),
    "/api/service/strata_qwen3_8_flash_next_iq3_s/config",
    "/api/service/strata_qwen3_8_flash_next_iq3_s/logs",
]
paths = [p for p in dict.fromkeys(paths)]

skip = {"/api/models", "/api/totals", "/api/loaders"}  # replay set: may be cold


def one(p):
    try:
        a = requests.get(SHELL + p, timeout=30)
        b = requests.get(BACKEND + p, timeout=30)
    except Exception as e:  # noqa: BLE001
        return (p, "ERROR", repr(e))
    if a.status_code != b.status_code:
        return (p, "STATUS", f"shell {a.status_code} backend {b.status_code}")
    if a.status_code >= 400:
        return (p, f"both {a.status_code}", "")
    if a.content == b.content:
        return (p, "identical", f"{len(a.content)} B")
    # Live values cannot match across two processes: each samples at its own
    # instant and keeps its own previous sample (cpu_percent is a delta). Say so
    # by refetching each side — if either moved on its own, the difference is
    # churn, not a wrong answer.
    try:
        a2 = requests.get(SHELL + p, timeout=30)
        b2 = requests.get(BACKEND + p, timeout=30)
        if a2.content != a.content or b2.content != b.content:
            return (p, "live-churn", f"{len(a.content)} B; self-refetch differs")
    except Exception:  # noqa: BLE001
        pass
    # Live directories move between two fetches; say how different it is.
    try:
        ja, jb = a.json(), b.json()
        if ja == jb:
            return (p, "equal-parsed", f"{len(a.content)}/{len(b.content)} B")
        return (p, "DIFF-json", f"{len(a.content)}/{len(b.content)} B")
    except ValueError:
        return (p, "DIFF-bytes", f"{len(a.content)}/{len(b.content)} B")


with cf.ThreadPoolExecutor(max_workers=4) as ex:
    rows = list(ex.map(one, [p for p in paths if p not in skip]))

bad = [r for r in rows if r[1] not in ("identical", "equal-parsed", "live-churn")
       and not r[1].startswith("both ")]
# '/' is the one route where a difference is the design: the shell serves the
# built frontend, the backend has no business serving it.
bad = [r for r in bad if r[0] != "/"]
for r in rows:
    print(f"{r[1]:<12} {r[0]:<58} {r[2]}")
print(f"\n{len(rows) - len(bad)}/{len(rows)} agree", end="")
if bad:
    print(" -- MISMATCHES:")
    for r in bad:
        print("  ", r[1], r[0], r[2])
    sys.exit(1)
print(" (replay trio skipped)")
