"""Phase F.1b: the shell-owned ACCUMULATOR (poller.rs).

The shell, with MANAGER_LEDGER_OWNER=shell, runs the 5-s sampling loop that
app.py's _totals_background_poller used to run. Its data source is the
BACKEND'S routes: a fake backend on shell_port+1 answers
/api/service/<key>/power and /api/service/<key>/metrics with scripted
payloads (the F.1 off-switch makes those pure reads on the real backend too).

Script (cycles are 5 s apart; the loop's first pass runs immediately):
  big   (vllm)   : always running; metrics 100/50/c10 -> 130/70/c25 ->
                   200/100/c30. First poll BASELINES without counting, so
                   the ledger must hold exactly 100 in / 50 out / 20 cached
                   / 100 input_ca after two folds.
  gone  (vllm)   : running for the first ~10 s (its power card is created,
                   live_secs accrues), then stopped -> bank_stopped must
                   move live time into banked_secs.
  quiet (ollama) : running but has no poller branch in Python -> never
                   sampled, never gets a power card.

The RAM ledger only reaches disk on the 300-s flush timer or on the
graceful-shutdown flush — the wait window is well under 300 s, so a nonzero
totals.json after SIGTERM proves the shutdown flush. A backup PAIR must
appear under backups/ (snapshot fires on the first cycle: _LEDGER_SNAPSHOT_NEXT
starts at 0). Journal lines are asserted for the change-only hygiene.

Owner-off control: without the flag the poller never starts, totals.json is
untouched, no power_usage.json appears, and no poller line hits the log.
"""

import json
import os
import socket
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


class FakeBackend:
    """The two routes the poller reads. 'gone' flips to stopped after
    GONE_RUNS_S; big's metrics step per CALL (like an engine counter)."""

    GONE_RUNS_S = 10.0
    STEPS = [(100, 50, 10), (130, 70, 25), (200, 100, 30)]

    def __init__(self, port):
        self.t0 = time.time()
        self.calls = {}
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                parts = self.path.strip("/").split("/")
                if len(parts) != 4 or parts[0] != "api" or parts[1] != "service":
                    self.send_response(404)
                    self.end_headers()
                    return
                key, what = parts[2], parts[3]
                t = time.time() - outer.t0
                with outer.lock:
                    n = outer.calls.get((key, what), 0)
                    outer.calls[(key, what)] = n + 1
                running = (t < outer.GONE_RUNS_S) if key == "gone" else True
                if what == "power":
                    body = {
                        "success": True,
                        "running": running,
                        "watts": 200.0 if running else 0.0,
                        "uptime_seconds": t + 120.0,
                        "gpus": [0],
                        "per_gpu": [],
                        "gpu_watts": 180.0,
                        "cpu_watts": 20.0,
                        "cpu_pkg_watts": None,
                        "cpu_note": None,
                        "cpu_setup_cmd": None,
                        "watt_hours": 0.0,
                        "session_start_ts": None,
                        "gen_secs": 0.0,
                    }
                elif what == "metrics":
                    if not running:
                        body = {"success": False, "message": "Service is not running"}
                    elif key == "big":
                        p, g, c = outer.STEPS[min(n, len(outer.STEPS) - 1)]
                        body = {"success": True, "loader": "vllm",
                                "prompt_tokens": p, "generation_tokens": g,
                                "cached": c, "requests_running": 1}
                    elif key == "gone":
                        # Constant counters: first sighting baselines, every
                        # later delta is zero -> no token folds, but the
                        # work signal (requests_running=1) drives its
                        # live_secs -> banked_secs transition.
                        body = {"success": True, "loader": "vllm",
                                "prompt_tokens": 100, "generation_tokens": 50,
                                "cached": 10, "requests_running": 1}
                    else:
                        body = {"success": True, "models": []}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def free_port_pair():
    """p such that BOTH p and p+1 are bindable at pick time. The F.1 harness
    convention puts the fake backend at exactly port+1, but free_port only
    ever proves p is free — a listener leaked by an earlier failed iteration
    on p+1 turns that into a suite flake (2026-12-31 overnight run).
    Probe the pair, retry, never assume adjacency."""
    for _ in range(20):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        a = socket.socket()
        b = socket.socket()
        try:
            a.bind(("127.0.0.1", p))
            b.bind(("127.0.0.1", p + 1))
            return p
        except OSError:
            continue
        finally:
            a.close()
            b.close()
    raise OSError("no free adjacent port pair on 127.0.0.1")


class Shell:
    """port=None picks one freely; pass an explicit port when a fake backend
    must sit at exactly port+1 (the F.1 harness convention)."""

    def __init__(self, config_dir, owner, log_path, port=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        self.port = port if port is not None else free_port()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_LEDGER_OWNER"):
            env.pop(k, None)
        env.update({
            "SHELL_HOST": "127.0.0.1",
            "SHELL_PORT": str(self.port),
            "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
            "LLM_MANAGER_CONFIG_DIR": str(config_dir),
            "MANAGER_REPO_DIR": str(config_dir),
        })
        if owner:
            env["MANAGER_LEDGER_OWNER"] = "shell"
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
        # SIGTERM on purpose: the graceful-shutdown ledger flush is under test.
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def seed(cfg):
    totals = {
        "install_date": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "totals": {"input": 0, "output": 0, "wh": 0.0, "cached": 0},
        "baselines": {},
    }
    services = {
        "big": {"name": "Big", "loader": "vllm"},
        "gone": {"name": "Gone", "loader": "vllm"},
        "quiet": {"name": "Quiet", "loader": "ollama"},
    }
    (cfg / "totals.json").write_text(json.dumps(totals, indent=2))
    (cfg / "services.json").write_text(json.dumps(services, indent=2))


def test_f1b_shell_accumulator(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    seed(cfg)
    log_path = tmp_path / "shell.log"

    shell_port = free_port_pair()
    fake = FakeBackend(shell_port + 1)
    sh = None
    try:
        sh = Shell(cfg, owner=True, log_path=log_path, port=shell_port)
        # totals.json is throttled (300-s flush budget) so it will NOT update
        # during this window — power_usage.json is the live witness: written
        # fresh every integrate. Wait until the gone-flip has banked time
        # (flip at fake t+10 s, one more poll after), then SIGTERM flushes.
        deadline = time.monotonic() + 40
        banked = False
        while time.monotonic() < deadline:
            try:
                power = json.loads((cfg / "power_usage.json").read_text())
            except (json.JSONDecodeError, FileNotFoundError):
                time.sleep(1)
                continue
            if (power.get("gone", {}).get("banked_secs", 0) > 0
                    and power.get("big", {}).get("live_secs", 0) > 0):
                banked = True
                break
            time.sleep(1)
        if not banked:
            pytest.fail(
                "never saw banked+live; power=%s\nshell log:\n%s\nfake calls=%s"
                % (
                    (cfg / "power_usage.json").read_text()
                    if (cfg / "power_usage.json").exists() else None,
                    log_path.read_text()[-3000:],
                    fake.calls,
                )
            )

        # The RAM ledger reaches disk only via SIGTERM's flush in this window.
        sh.close()
        sh = None
        totals = json.loads((cfg / "totals.json").read_text())
        power = json.loads((cfg / "power_usage.json").read_text())

        tt = totals["totals"]
        assert tt["input"] == 100 and tt["output"] == 50, tt
        assert tt["cached"] == 20 and tt["input_ca"] == 100, tt
        assert totals["svc"]["big"]["input"] == 100 and totals["svc"]["big"]["output"] == 50, totals.get("svc")
        # energy folded from the 200 W payload across the sampling gaps
        assert tt["wh"] > 0.0, tt
        # power_usage cards: big live (work-gated, requests_running=1),
        # gone banked after the flip; quiet never sampled -> no card.
        assert power["big"]["live_secs"] > 0.0, power["big"]
        assert power["big"]["wh"] > 0.0
        assert power["gone"]["banked_secs"] > 0.0, power["gone"]
        assert "quiet" not in power

        # First-cycle snapshot pair under backups/.
        snaps = os.listdir(cfg / "backups")
        assert any(n.startswith("totals.json-") for n in snaps), snaps
        assert any(n.startswith("power_usage.json-") for n in snaps), snaps

        # Journal hygiene: boot line + change-only sampling lines. (The boot
        # eprintln can interleave with tracing's stderr writer, so match the
        # contiguous prefix only.)
        log = log_path.read_text()
        assert "totals poller: sampling running services every" in log, log[-4000:]
        assert "sampling 2 running service(s)" in log, log[-4000:]
        assert "sampling 1 running service(s)" in log, log[-4000:]
    finally:
        if sh:
            sh.close()
        fake.stop()


def test_f1b_owner_off_poller_never_starts(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    seed(cfg)
    log_path = tmp_path / "shell.log"
    before = (cfg / "totals.json").read_text()

    shell_port = free_port_pair()
    fake = FakeBackend(shell_port + 1)
    sh = None
    try:
        sh = Shell(cfg, owner=False, log_path=log_path, port=shell_port)
        time.sleep(12)  # two poll intervals would have run
        assert (cfg / "totals.json").read_text() == before
        assert not (cfg / "power_usage.json").exists()
    finally:
        if sh:
            sh.close()
        fake.stop()
    assert "totals poller" not in log_path.read_text()
