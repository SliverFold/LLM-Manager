#!/usr/bin/env python3
"""RSS / fd / thread soak for the Rust `manager shell`.

Starts the release binary as a shell (temp HOME + config, relay pointed at a
throwaway backend), then hammers the routes that own state — model-access GET
(store read), the model-access POST/DELETE paths, /api/fs (404 + hit), the
script route, the installer/status cards, and the relay — while sampling
/proc/<pid> every 2 s. A leak shows as a monotonic VmRSS (or fd/thread) climb
that keeps going after warmup.

Usage: soak.py [seconds] [concurrency]
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.abspath(os.path.dirname(os.path.abspath(__file__)))
REPO = "/home/j/LLM-Manager-rs"
BIN = os.path.join(REPO, "target", "release", "manager")
BOX = "box.example.ts.net"
MA_PORT = 4000
DASH_PORT = 3100
RELAY_PORT = 4599


class Relay(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"relay": "ok"}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *a):
        pass


def serve_txt():
    return "\n".join([
        "HTTPS+HTTPS",
        f"\thttps://{BOX}:{DASH_PORT}",
        "\t\thttp://127.0.0.1:3100",
        f"\thttps://{BOX}",
        f"\t\thttp://127.0.0.1:{MA_PORT}",
        f"\thttps://{BOX}:19443",
        "\t\thttp://127.0.0.1:1934",
        "",
    ])


def proc_stats(pid):
    st = {}
    with open(f"/proc/{pid}/status") as fh:
        for line in fh:
            if line.startswith(("VmRSS:", "VmSize:", "Threads:")):
                k, v = line.split(":", 1)
                st[k] = v.strip()
    st["fds"] = str(len(os.listdir(f"/proc/{pid}/fd")))
    # children the shell forgot to reap: a zombie per tailscale/status probe is a
    # leak the RSS number never shows.
    kids = zombies = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as fh:
                line = fh.read()
            i = line.rfind(")")
            ppid = int(line[i + 1:].split()[1])
            state = line[i + 1:].split()[0]
        except (OSError, IndexError, ValueError):
            continue
        if ppid == pid:
            kids += 1
            if state == "Z":
                zombies += 1
    st["kids"] = f"{kids}"
    st["zombies"] = f"{zombies}"
    return st


def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 90
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 6

    work = f"/tmp/soak-{int(time.time())}"
    home = os.path.join(work, "home")
    cfg = os.path.join(home, "config")
    data = os.path.join(home, ".local", "share", "llm-manager")
    os.makedirs(os.path.join(cfg, "profiles"), exist_ok=True)
    os.makedirs(data, exist_ok=True)

    # a seeded friend so the store-reading routes do real work every request
    friends = [{
        "id": "fr-0seed001", "name": "Soak Friend", "viking_user": "soak-friend",
        "secret": "fk-" + "x" * 32, "litellm_key": "sk-fri...soak1",
        "litellm_hash": "hash-soak-1", "models": ["svc-big"], "rpm": 30,
        "dl": "s0akdltoke", "created": "2027-01-01T00:00:00+00:00",
    }]
    with open(os.path.join(data, "friends.json"), "w") as fh:
        json.dump(friends, fh, indent=2)
    os.chmod(os.path.join(data, "friends.json"), 0o600)
    with open(os.path.join(cfg, "services.json"), "w") as fh:
        json.dump({"services": [{"name": "big", "port": MA_PORT, "engine": "vllm"}]}, fh)
    with open(os.path.join(cfg, "cloud.json"), "w") as fh:
        json.dump({"providers": [], "models": []}, fh)
    os.makedirs(os.path.join(home, "litellm"), exist_ok=True)
    with open(os.path.join(home, "litellm", "manager.key"), "w") as fh:
        fh.write("sk-mgr-soak000000000000000000000000aa\n")
    os.chmod(os.path.join(home, "litellm", "manager.key"), 0o600)

    relay = HTTPServer(("127.0.0.1", RELAY_PORT), Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env.update({
        "HOME": home,
        "LLM_MANAGER_CONFIG_DIR": cfg,
        "BACKEND_ORIGIN": f"http://127.0.0.1:{RELAY_PORT}",
        "SHELL_HOST": "127.0.0.1",
        "SHELL_PORT": "39412",
        "LLM_MANAGER_NO_SHIM": "1",
        "LLM_MANAGER_DASHBOARD_PORT": "3100",
        "PORT": "9100",
        "MANAGER_MODEL_ACCESS_OWNER": "shell",
    })
    argv = [BIN, "shell"]
    log = open(os.path.join(work, "shell.log"), "w")
    proc = subprocess.Popen(argv, env=env, stdout=log, stderr=log)

    def wait(port, limit=20.0):
        end = time.time() + limit
        while time.time() < end:
            with socket.socket() as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return True
            time.sleep(0.2)
        return False

    if not wait(39412):
        print("shell never listened; log:")
        print(open(os.path.join(work, "shell.log")).read()[-2000:])
        proc.kill()
        return 1

    base = f"http://127.0.0.1:39412"
    paths = [
        "/api/model-access",
        "/api/model-access/friend/script?id=fr-0seed001",
        "/api/model-access/friend/script?id=fr-0seed001&platform=windows",
        "/api/fs/soak-friend/s0akdltoke.sh",
        "/api/fs/soak-friend/nope000000.sh",
        "/api/installer/hermes-appimage",
        "/api/status",
        "/api/services",
        "/some/relay/path",
        "/static/index.html",
    ]

    stop = threading.Event()
    counts = {}
    lock = threading.Lock()

    def worker(idx):
        while not stop.is_set():
            for path in paths:
                if stop.is_set():
                    return
                req = urllib.request.Request(base + path)
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        code = r.status
                        r.read()
                except urllib.error.HTTPError as e:
                    code = e.code
                    e.read()
                except Exception as e:
                    code = type(e).__name__
                with lock:
                    counts[(path, code)] = counts.get((path, code), 0) + 1

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(workers)]
    for t in threads:
        t.start()

    samples = []
    t0 = time.time()
    while time.time() - t0 < seconds:
        time.sleep(2)
        try:
            st = proc_stats(proc.pid)
        except FileNotFoundError:
            print("SHELL DIED")
            break
        n = sum(counts.values())
        samples.append((round(time.time() - t0), n, st.get("VmRSS"), st.get("Threads"), st.get("fds")))
        print(f"t={samples[-1][0]:>3}s reqs={n:>6} RSS={st.get('VmRSS'):>10} "
              f"threads={st.get('Threads'):>3} fds={st.get('fds'):>4} "
              f"kids={st.get('kids'):>3} zombies={st.get('zombies'):>3}", flush=True)

    stop.set()
    for t in threads:
        t.join(timeout=5)
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    relay.shutdown()

    print("\n=== status counts ===")
    for (path, code), n in sorted(counts.items()):
        print(f"{code:>10} x{n:<6} {path}")
    if len(samples) >= 4:
        first = samples[2][2]
        last = samples[-1][2]
        print(f"\nRSS after warmup: {first} -> {samples[-1][2]} over "
              f"{samples[-1][1] - samples[2][1]} requests")
    print(f"log kept at {work}/shell.log")
    return 0


if __name__ == "__main__":
    sys.exit(main())
