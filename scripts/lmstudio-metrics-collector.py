#!/usr/bin/env python3
"""LM Studio metrics collector.

Streams `lms log stream --source model --stats --json` (LM Studio's own
developer-mode logging, works with the GUI app and headless llmster) and
appends one compact record per prediction to:

    ~/logs/lmstudio_requests.jsonl

    {"ts": <ms>, "event": "input"|"output", "model": "<id>",
     "stats": {"tokensPerSecond": ..., "timeToFirstTokenSec": ...,
               "promptTokensCount": ..., "predictedTokensCount": ...,
               "totalTimeSec": ..., "stopReason": ...}}   (output only)

The big input/output text is dropped — the manager's throughput card only
needs the timestamps and stats. The manager reads a recent time window of
this file in `_lmstudio_metrics` (app.py).

Runs forever, reconnecting if the lms process exits (app restart, model
unload, LM Studio stopped/started). Installed as the systemd user service
`lmstudio-metrics-collector` by scripts/install_lmstudio.sh.
"""
import json
import os
import subprocess
import time

LOG_DIR = os.path.expanduser("~/logs")
OUT_FILE = os.path.join(LOG_DIR, "lmstudio_requests.jsonl")
MAX_BYTES = 10 * 1024 * 1024  # rotate at ~10 MB (keep .old)
KEEP_EVENTS = {"llm.prediction.input", "llm.prediction.output"}


def find_lms():
    cands = [
        os.environ.get("LMS_BIN"),
        os.path.expanduser("~/.lmstudio/bin/lms"),
    ]
    for c in cands:
        if c and os.path.exists(c) and os.access(c, os.X_OK):
            return c
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, "lms")
        if os.path.exists(p) and os.access(p, os.X_OK):
            return p
    return None


def rotate():
    try:
        if os.path.exists(OUT_FILE):
            os.replace(OUT_FILE, OUT_FILE + ".old")
    except OSError:
        pass


def make_entry(line):
    """Parse one stream line into a compact record, or None if not a
    prediction event. Raises RotateNeeded when the file grew past MAX_BYTES."""
    line = line.strip()
    if not line.startswith("{"):
        return None  # header line ("Streaming logs from LM Studio") or noise
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    data = rec.get("data")
    if not isinstance(data, dict):
        return None
    etype = data.get("type")
    if etype not in KEEP_EVENTS:
        return None
    if os.path.exists(OUT_FILE) and os.path.getsize(OUT_FILE) > MAX_BYTES:
        raise RotateNeeded
    entry = {
        "ts": rec.get("timestamp"),
        "event": etype.split(".")[-1],
        "model": data.get("modelIdentifier") or data.get("modelPath") or "",
    }
    stats = data.get("stats")
    if isinstance(stats, dict):
        # Keep only the short fields the card uses.
        entry["stats"] = {k: stats[k] for k in (
            "tokensPerSecond", "timeToFirstTokenSec", "totalTimeSec",
            "promptTokensCount", "predictedTokensCount", "totalTokensCount",
            "stopReason") if k in stats}
    return entry


class RotateNeeded(Exception):
    pass


def server_running(lms):
    """True only when an LM Studio API server is ALREADY up. `lms server
    status` never spawns anything. The collector must not let `lms log
    stream` auto-launch llmster on reconnect: an llmster spawned by the
    collector races the manager's start script for port 45987 and multiplies
    daemons on every unload ('port in use', dead servers). There is nothing
    to stream while no server runs anyway — sleep instead."""
    try:
        r = subprocess.run([lms, "server", "status"], capture_output=True,
                           text=True, timeout=10)
        # The lms CLI may print the status line on stderr instead of stdout
        # (varies by version) — check both or we never see a running server.
        return "running on port" in ((r.stdout or "") + (r.stderr or ""))
    except Exception:
        return False


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    while True:
        lms = find_lms()
        if not lms:
            print("[collector] lms CLI not found yet — retrying in 30s", flush=True)
            time.sleep(30)
            continue
        if not server_running(lms):
            time.sleep(5)
            continue
        cmd = [lms, "log", "stream", "--json", "--stats", "--source", "model"]
        try:
            with open(OUT_FILE, "a", buffering=1) as out:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, bufsize=1)
                if proc.stdout is None:
                    proc.wait(timeout=10)
                    continue
                while True:
                    if proc.poll() is not None:
                        break  # lms exited — outer loop restarts it
                    line = proc.stdout.readline()
                    if not line:
                        break
                    try:
                        entry = make_entry(line)
                    except RotateNeeded:
                        out.flush()
                        break
                    if entry is not None:
                        out.write(json.dumps(entry) + "\n")
                proc.wait(timeout=10)
        except RotateNeeded:
            rotate()
        except Exception as e:
            print(f"[collector] error: {e} — retrying in 5s", flush=True)
        time.sleep(5)


if __name__ == "__main__":
    main()
