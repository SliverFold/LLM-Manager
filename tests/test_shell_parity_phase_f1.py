"""Phase F.1: the totals ledger is SHELL-owned (MANAGER_LEDGER_OWNER=shell).

Oracle = app.py get_totals / reset_totals / clear_totals_archives /
delete_totals_archive (app.py:13603-13857) transcribed by hand. The fixture is
a sandbox config tree (totals.json + power_usage.json + services.json);
BACKEND_ORIGIN is a port nothing listens on, so any route the shell tried to
RELAY instead of serve dies loudly — and the owner-off control test proves the
relay path itself is untouched.

install_date is 'fresh' so every install-gated average lands on the
day/week/month span floors and days rounds to 0.0 on both sides regardless of
the milliseconds between fixture write and request.
"""

import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


def flask_body(payload) -> str:
    """What Flask's jsonify sends: sorted keys, compact, ASCII-escaped, newline."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def iso(ts=None):
    return (datetime.fromtimestamp(ts) if ts else datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


class Shell:
    def __init__(self, config_dir, owner=True):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_LEDGER_OWNER"):
            env.pop(k, None)
        env.update(
            {
                "SHELL_HOST": "127.0.0.1",
                "SHELL_PORT": str(self.port),
                "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
                "LLM_MANAGER_CONFIG_DIR": str(config_dir),
                "MANAGER_REPO_DIR": str(config_dir),
                # Empty HOME: the F.1c media tails must not add this box's
                # real installed backends (localai/litellm) to the seeded
                # mb.seen map this test asserts exactly.
                "HOME": str(Path(config_dir).parent / "home"),
            }
        )
        if owner:
            env["MANAGER_LEDGER_OWNER"] = "shell"
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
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

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"


def seed(cfg):
    """Fixed ledger state; source mtimes pinned so copy2 backups are checkable."""
    totals = {
        "install_date": iso(),
        "totals": {"input": 1000, "output": 200, "wh": 12.3456, "cached": 300, "input_ca": 600},
        "baselines": {"svc_b": {}, "svc_a": {}},
        "last_updated": "2026-12-27T12:00:00",
        "archives": [
            {"start": "2026-01-01T00:00:00", "end": "2026-01-02T00:00:00",
             "input": 10, "output": 5, "cached": 1, "ica": 2, "wh": 3.456,
             "ci": 1, "cv": 0, "ca": 0, "aw": 10},
            {"start": "x", "end": "y", "input": 0, "output": 0},
        ],
        "comfyui": {"images": 2, "videos": 1, "audio": 0, "seen": {"k": 1}, "baselined": True},
        "mb": {"images": 3, "videos": 0, "audio": 4, "seen": {"m": 2}, "baselined": True},
        "svc": {"svc_a": {"wh": 5.0}},
    }
    power = {
        "svc_a": {"wh": 5.0, "last_ts": 1.0, "session_start_ts": 0.0,
                  "live_secs": 100.0, "banked_secs": 500.0, "prev_running": 1},
        "svc_b": {"wh": 0.0, "last_ts": 1.0, "session_start_ts": 0.0,
                  "live_secs": 0.0, "banked_secs": 250.0, "prev_running": 0},
        # not a services.json key: banked counts, live_secs=40 must NOT
        "ghost": {"wh": 9.0, "live_secs": 40.0, "banked_secs": 70.0, "prev_running": 1},
    }
    services = {"svc_a": {"name": "A"}, "svc_b": {"name": "B"}}
    for name, data in (("totals.json", totals), ("power_usage.json", power),
                       ("services.json", services)):
        p = cfg / name
        p.write_text(json.dumps(data, indent=2))
        os.utime(p, (1_000_000.0, 1_000_000.0))
    return totals


def test_f1_get_is_local_and_byte_exact(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    totals = seed(cfg)
    sh = Shell(cfg)
    try:
        tin, tout = 1000, 200
        expected = {
            "success": True,
            "install_date": totals["install_date"],
            "input_tokens": tin,
            "output_tokens": tout,
            "total_tokens": 1200,
            "cached_tokens": 300,
            "input_tokens_cache_aware": 600,
            "cache_hit_pct": 50.0,
            "watt_hours": 12.35,
            "comfyui_images": 5,
            "comfyui_videos": 1,
            "comfyui_audio": 4,
            "avg_tokens_per_day": 1200,
            "avg_tokens_per_week": 8400,
            "avg_input_per_day": 1000,
            "avg_output_per_day": 200,
            "avg_input_per_week": 7000,
            "avg_output_per_week": 1400,
            "avg_input_per_month": 30000,
            "avg_output_per_month": 6000,
            "active_seconds": 920,  # 500 + 100 (svc_a live) + 250 + 70 (ghost banked only)
            "avg_input_per_active_day": 1000,
            "avg_output_per_active_day": 200,
            "avg_input_per_active_week": 7000,
            "avg_output_per_active_week": 1400,
            "avg_input_per_active_month": 30000,
            "avg_output_per_active_month": 6000,
            "days": 0.0,
            "services_tracked": ["svc_a", "svc_b"],
            "last_updated": "2026-12-27T12:00:00",
            "archives": [
                {"start": "2026-01-01T00:00:00", "end": "2026-01-02T00:00:00",
                 "input": 10, "output": 5, "total": 15, "wh": 3.46,
                 "ci": 1, "cv": 0, "ca": 0},
                {"start": "x", "end": "y", "input": 0, "output": 0, "total": 0,
                 "wh": 0.0, "ci": 0, "cv": 0, "ca": 0},
            ],
        }
        r = requests.get(sh.url("/api/totals"), timeout=10)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/json")
        got = r.content.decode()
        # 'days' may tick to 0.0 within the fixture->request gap either side
        want = flask_body(expected)
        if got != want:
            m = re.search(r'"days": ([0-9.]+),', got)
            if not m or float(m.group(1)) > 0.001:
                raise AssertionError(f"byte mismatch\n got={got}\nwant={want}")
            want = want.replace('"days": 0.0,', f'"days": {m.group(1)},')
            assert got == want, f"byte mismatch\n got={got}\nwant={want}"
        # a read must not rewrite the store (not dirty: pinned mtime survives)
        assert abs((cfg / "totals.json").stat().st_mtime - 1_000_000.0) < 0.5
    finally:
        sh.close()


def test_f1_reset_archives_and_power(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    totals = seed(cfg)
    before_files = {n: (cfg / n).read_bytes() for n in ("totals.json", "power_usage.json")}
    sh = Shell(cfg)
    try:
        r = requests.post(sh.url("/api/totals/reset"), timeout=10)
        assert r.status_code == 200
        body = r.json()
        assert body["success"] is True
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", body["install_date"])
        assert flask_body(body) == r.content.decode()

        after = json.loads((cfg / "totals.json").read_text())
        assert after["totals"] == {"input": 0, "output": 0, "wh": 0.0, "cached": 0, "input_ca": 0}
        assert after["svc"] == {}
        assert after["comfyui"]["images"] == 0 and after["comfyui"]["seen"] == {"k": 1}
        assert after["comfyui"]["baselined"] is True  # only the three counters zero
        assert after["mb"]["audio"] == 0 and after["mb"]["seen"] == {"m": 2}
        assert after["install_date"] == body["install_date"]
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", after["last_updated"])
        assert len(after["archives"]) == 3  # 2 fixture + 1 appended
        ent = after["archives"][2]
        assert ent["start"] == totals["install_date"]
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$", ent["end"])
        assert {k: ent[k] for k in ("input", "output", "cached", "ica", "wh", "ci", "cv", "ca", "aw")} \
            == {"input": 1000, "output": 200, "cached": 300, "ica": 600,
                "wh": 12.35, "ci": 5, "cv": 1, "ca": 4, "aw": 920}

        pwr = json.loads((cfg / "power_usage.json").read_text())
        for svc in ("svc_a", "svc_b", "ghost"):
            assert pwr[svc]["banked_secs"] == 0.0 and pwr[svc]["live_secs"] == 0.0
            assert pwr[svc]["prev_running"] == 0
        assert pwr["ghost"]["wh"] == 9.0  # wh itself is not zeroed

        # snapshot pair via shutil.copy2 semantics: '<stem>-<stamp>.json',
        # bytes and mtime of the PRE-reset source.
        # (F.1b: a flag-on shell also snapshots the pair on its FIRST poller
        # cycle — '<name>-<minute>' names, source mtime copied — so the exact
        # count is not the invariant; the reset pair is.)
        bdir = cfg / "backups"
        names = sorted(os.listdir(bdir))
        resets = [n for n in names
                  if re.match(r"(totals|power_usage)-\d{8}T\d{6}\.json$", n)]
        assert len(resets) == 2, names
        tb = [n for n in names if n.startswith("totals-")][0]
        pb = [n for n in names if n.startswith("power_usage-")][0]
        for n in names:
            assert abs((bdir / n).stat().st_mtime - 1_000_000.0) < 0.5, n
        assert (bdir / tb).read_bytes() == before_files["totals.json"]
        assert json.loads((bdir / pb).read_text())["ghost"]["banked_secs"] == 70.0

        # --- archives DELETE paths ---
        assert len(requests.get(sh.url("/api/totals"), timeout=10).json()["archives"]) == 3
        r = requests.delete(sh.url("/api/totals/archives/0"), timeout=10)
        assert r.status_code == 200
        assert r.content.decode() == flask_body({"success": True})
        after = json.loads((cfg / "totals.json").read_text())
        assert len(after["archives"]) == 2 and after["archives"][0]["start"] == "x"
        r = requests.delete(sh.url("/api/totals/archives/99"), timeout=10)
        assert r.json() == {"error": "archive not found", "success": False}
        r = requests.delete(sh.url("/api/totals/archives"), timeout=10)
        assert r.json() == {"removed": 2, "success": True}
        assert json.loads((cfg / "totals.json").read_text())["archives"] == []
        assert requests.delete(sh.url("/api/totals/archives"), timeout=10).json() \
            == {"removed": 0, "success": True}
        # every write flushed: the file mtime is fresh now
        assert (cfg / "totals.json").stat().st_mtime > time.time() - 30
    finally:
        sh.close()


def test_f1_owner_off_still_relays(tmp_path):
    """Without the env switch the shell must not touch the ledger files."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    seed(cfg)
    before = (cfg / "totals.json").read_bytes()
    sh = Shell(cfg, owner=False)
    try:
        r = requests.get(sh.url("/api/totals"), timeout=10)
        assert r.status_code == 502  # relay to the dead port, like every non-owned route
        assert (cfg / "totals.json").read_bytes() == before
        assert not (cfg / "backups").exists()
    finally:
        sh.close()
