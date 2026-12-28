"""Phase F.1c: the shell's media tails (media_track.rs).

The same owner-shell from F.1b, now with the two diffs that ride the 5-s
loop:

  ComfyUI history  — a REAL subprocess whose cmdline matches
                     _comfyui_cmdline_match (python3 .../ComfyUI/main.py)
                     LISTENs on a free port; the shell finds it via
                     /proc/net/tcp inodes + /proc/<pid>/fd and GETs
                     /api/history?max_items=200. Cycle 1 BASELINES all
                     seen pids (payload pids 111/222); pid 333 landing
                     later must be counted (A.PNG/B.jpg/STR.JPG/123/no-ext
                     images, V.MP4 + video-flag image, s.mp3/t.flac audio).
  media backends   — fake HOME with koboldcpp + llamafile installed. A
                     process named 'koboldcpp' (exec -a) gives the run
                     baseline; one.png predates the loop, two.png lands
                     mid-window -> the 10-s stats cache must refresh and
                     the mb diff count exactly +1 image. llamafile is
                     installed but not running -> zero-count sample.

  restart leg      — SIGTERM flushes; a fresh shell on the same config dir
                     must NOT recount 333 or the two.png diff (seen maps
                     reloaded from disk) while pid 444's one image adds on.

Machine noise: this test reads the WHOLE machine's listener table, so real
ComfyUI servers would join the fold. It takes a start-of-run snapshot of
every reachable /api/history and assumes no NEW real entries land during the
~40 s window (the entries it adds are deterministic); it skips outright if a
real koboldcpp/llamafile process is running, since the fake slugs' run
baseline would mix with it.
"""

import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

COMFY_STUB = '''
import http.server, json, sys
P = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        raw = json.dumps(json.load(open(P))).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
http.server.HTTPServer(("127.0.0.1", int(sys.argv[2])), H).serve_forever()
'''


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _atomic_json(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def real_proc_running(sub):
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            cmd = open(f"/proc/{d}/cmdline", "rb").read().replace(b"\0", b" ").decode()
        except OSError:
            continue
        if d == str(os.getpid()):
            continue
        if sub in cmd.split(" ")[0] and "exec -a" not in cmd:
            return True
    return False


class Shell:
    def __init__(self, config_dir, home, log_path):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        self.port = free_port()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_LEDGER_OWNER"):
            env.pop(k, None)
        env.update({
            "HOME": str(home),
            "SHELL_HOST": "127.0.0.1",
            "SHELL_PORT": str(self.port),
            # nothing listens here: every service probe fails, which is the
            # per-service `except: continue` path — the tails still run.
            "BACKEND_ORIGIN": "http://127.0.0.1:1",
            "LLM_MANAGER_CONFIG_DIR": str(config_dir),
            "MANAGER_REPO_DIR": str(config_dir),
            "MANAGER_LEDGER_OWNER": "shell",
        })
        self.log = open(log_path, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=subprocess.STDOUT
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        self.close()
        raise RuntimeError("shell did not come up on its port")

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def payload_base():
    return {
        "111": {"outputs": {
            "n": {"images": [{"filename": "one.png"}],
                  "videos": [], "audio": []}},
        },
        "222": {"outputs": {"n": {"images": [], "videos": [], "audio": []}}},
    }


def payload_with_333():
    p = payload_base()
    p["333"] = {"outputs": {
        "nodeA": {
            "images": [{"filename": "A.PNG"}, {"filename": "B.jpg"}, "STR.JPG", 123,
                       {"filename": "V.MP4"}, {"filename": "flag.png", "video": True}],
            "audio": [{"filename": "s.mp3"}, {"filename": "t.flac"}],
        },
        "nodeB": "not a dict",
        "nodeC": {"images": None},
        "nodeD": {"images": [{"filename": "no ext"}]},
    }}
    return p  # nodeA: 4 img / 2 vid / 2 aud; nodeD: +1 img


def test_f1c_media_tails(tmp_path):
    if real_proc_running("koboldcpp") or real_proc_running("llamafile"):
        pytest.skip("a real koboldcpp/llamafile process would skew the baseline")

    cfg = tmp_path / "config"
    cfg.mkdir()
    home = tmp_path / "home"
    (home / "koboldcpp" / "out").mkdir(parents=True)
    (home / "llamafile").mkdir(parents=True)
    (home / "koboldcpp" / "koboldcpp-linux-x64-nocuda").write_text("")
    (home / "llamafile" / "llamafile").write_text("")
    (cfg / "totals.json").write_text(json.dumps({
        "install_date": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "totals": {"input": 0, "output": 0, "wh": 0.0, "cached": 0},
        "baselines": {},
    }, indent=2))
    (cfg / "services.json").write_text(json.dumps(
        {"big": {"name": "Big", "loader": "vllm"}}, indent=2))

    # Installed-dir media predates the run baseline only for one.png? NO —
    # one.png must be NEWER than the fake koboldcpp process start: start the
    # process first, then write the files.
    kproc = subprocess.Popen(
        ["bash", "-c", "exec -a koboldcpp sleep 600"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    (home / "koboldcpp" / "out" / "one.png").write_bytes(b"\x89PNG")
    (home / "koboldcpp" / "old.png").write_bytes(b"\x89PNG")
    old_t = time.time() - 3600
    os.utime(home / "koboldcpp" / "old.png", (old_t, old_t))  # mtime < start -> never counts

    # Fake ComfyUI: a real process under a ComfyUI path so the cmdline rule
    # matches, LISTENing on a free port.
    comfy_dir = tmp_path / "ComfyUI"
    comfy_dir.mkdir()
    (comfy_dir / "main.py").write_text(COMFY_STUB)
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(payload_base()))
    comfy_port = free_port()
    comfy = subprocess.Popen(
        [sys.executable, str(comfy_dir / "main.py"), str(payload), str(comfy_port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if requests.get(f"http://127.0.0.1:{comfy_port}/api/history", timeout=1).ok:
                break
        except requests.RequestException:
            time.sleep(0.2)
    else:
        raise RuntimeError("fake ComfyUI never answered")

    # Noise guard: real ComfyUI servers (if any) join the fold too — their
    # first sightings baseline at 0 on cycle 1, which is fine as long as no
    # NEW real history entries land inside the window (an idle desktop is
    # assumed; the fake 333/444 additions are deterministic).
    sh = None
    try:
        sh = Shell(cfg, home, tmp_path / "shell.log")
        # Cycle 1 (immediate): 111/222 + any real pids baseline; the media
        # sample baselines at one.png. At +2 s two.png lands and 333 joins
        # the payload: 333 folds on the next cycle (+5 s), the media diff
        # needs the 10-s stats cache to expire (next fresh sample at +10 s).
        time.sleep(2.0)
        (home / "koboldcpp" / "out" / "two.png").write_bytes(b"\x89PNG")
        _atomic_json(payload, payload_with_333())
        time.sleep(18)  # three more poll cycles, one past the cache window
        sh.close()
        sh = None
        totals = json.loads((cfg / "totals.json").read_text())

        cu = totals["comfyui"]
        mb = totals["mb"]
        # ComfyUI: 333's outputs only (111/222 baselined, real pids baselined).
        assert cu["images"] == 5, cu
        assert cu["videos"] == 2, cu
        assert cu["audio"] == 2, cu
        assert cu["baselined"] is True
        for pid in ("111", "222", "333"):
            assert pid in cu["seen"], cu["seen"]
        # media backends: one.png baselines, two.png is the +1; llamafile
        # sampled zeros (installed, not running).
        assert mb["images"] == 1 and mb["videos"] == 0 and mb["audio"] == 0, mb
        assert mb["seen"]["koboldcpp"]["images"] == 2, mb["seen"]
        assert mb["seen"]["llamafile"] == {"images": 0, "videos": 0, "audio": 0}, mb["seen"]

        # Restart leg: seen maps reload -> only NEW pid 444 counts, and the
        # two.png diff is NOT re-counted.
        p = payload_with_333()
        p["444"] = {"outputs": {"n": {"images": [{"filename": "z.png"}]}}}
        _atomic_json(payload, p)
        sh = Shell(cfg, home, tmp_path / "shell2.log")
        time.sleep(12)
        sh.close()
        sh = None
        t2 = json.loads((cfg / "totals.json").read_text())
        assert t2["comfyui"]["images"] == 6, t2["comfyui"]
        assert t2["comfyui"]["videos"] == 2 and t2["comfyui"]["audio"] == 2, t2["comfyui"]
        assert "444" in t2["comfyui"]["seen"]
        assert t2["mb"]["images"] == 1, t2["mb"]  # no double count
    finally:
        if sh:
            sh.close()
        for p in (comfy, kproc):
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
