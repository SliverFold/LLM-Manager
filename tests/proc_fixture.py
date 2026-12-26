"""Cross-check fixture for `procs::tests::procs_match_psutil`.

Spawns a sleeper and a busy loop, samples them with the SAME psutil calls
app.py's check_service_status uses, writes the numbers to JSON, and holds the
processes alive so a Rust test can read the same pids afterwards:

    .venv/bin/python tests/proc_fixture.py /tmp/proccheck.json 90 &
    PROC_CHECK=/tmp/proccheck.json cargo test -p manager-server procs_match_psutil -- --exact

The Rust side may only run LATER than this sample, so it asserts monotonicity
and a bounded rate rather than equality — a wrong CLK_TCK or a vsize-for-rss
field mix-up fails loudly.
"""

import json
import subprocess
import sys
import time

import psutil

out = sys.argv[1]
hold = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0

procs = [
    ("sleeper", subprocess.Popen(["sleep", "35"])),
    ("busy", subprocess.Popen(["/bin/sh", "-c", "while :; do :; done"])),
]

entries = []
try:
    for name, p in procs:
        ps = psutil.Process(p.pid)
        ps.cpu_percent(None)                      # prime the window
        time.sleep(0.4)
        ct = ps.cpu_times()
        entries.append({
            "name": name,
            "pid": p.pid,
            # app.py reads exactly these two:
            "rss_bytes": ps.memory_info().rss,
            "create_time": ps.create_time(),
            # what cpu_percent(None) is a ratio of:
            "cpu_secs_total": ct.user + ct.system,
            "cpu_percent": ps.cpu_percent(None),
            "sampled_at": time.time(),
        })
    with open(out, "w") as fh:
        json.dump({"processes": entries, "boot_time": psutil.boot_time()}, fh, indent=1)
    print(f"wrote {out}: " + ", ".join(f"{e['name']}={e['pid']}" for e in entries))
    time.sleep(hold)
finally:
    for _, p in procs:
        p.terminate()
    for _, p in procs:
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
