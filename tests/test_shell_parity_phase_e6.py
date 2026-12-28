"""Phase E.6: the Model Card and alert card plain-file writes, answered by the shell.

  POST /api/models/map/ignore  app.py `model_map_ignore`
  POST /api/models/scan-roots  app.py `model_scan_roots_update`
  POST /api/alerts             app.py `set_alerts` (config half; test/clear_history relay)

Like E.3, the FILES are the thing under test: three different dump shapes meet
here — model-ignore.json (indent=2, NO trailing newline), platform.json
(indent=4, create-with-defaults side effect first), alerts.json (indent=2 +
trailing newline, mode 0600). The goldens below are CPython's own json.dumps
calls, written out from the app.py call sites.

The shell runs against a temp config tree with BACKEND_ORIGIN pointed at a
port nothing listens on, so every answered here is the shell's own. The one
deliberate exception: an alerts POST carrying `test`/`clear_history` must
NOT be answered locally — with no backend it must fall over as a relay
(a 5xx) while leaving alerts.json never written, which is exactly what the
assertion below pins. Nothing touches the live config/ or the live :3000.
"""

import json
import os
import socket
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

# loaders/base.py DEFAULT_PLATFORM_CONFIG, transcribed from the source.
DEFAULTS = {
    "hf_cache": "~/.cache/huggingface",
    "gguf_dirs": ["~/models/gguf"],
    "vcc_auto_engine": "",
    "extra_model_dirs": [],
    "model_map_dirs": [],
    "scan_drive_mounts": True,
    "drive_scan_exclude": [],
    "media_gallery_dirs": [],
    "port_base": 8000,
    "reserved_ports": [3000, 9000, 11434, 45987, 8188],
    "generated_scripts_dir": "scripts/generated",
}


def py_file(payload, indent=2, newline=False) -> str:
    """json.dump at each call site: ensure_ascii left at its default True."""
    text = json.dumps(payload, indent=indent, ensure_ascii=True)
    return text + "\n" if newline else text


def flask_body(payload) -> str:
    """Flask's jsonify on the wire: sorted keys, compact, newline."""
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


class Shell:
    def __init__(self, config_dir):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  # an inherited drm override would defeat the fixture's own
                  # config tree expectations:
                  "MANAGER_DRM_DIR"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        self.backend_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{self.backend_port}"
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["MANAGER_REPO_DIR"] = REPO
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell fixture did not come up")

    def post(self, path, payload):
        return requests.post(
            f"http://127.0.0.1:{self.port}{path}", json=payload, timeout=5
        )

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=5)


@pytest.fixture()
def shell(tmp_path):
    sh = Shell(tmp_path)
    yield sh
    sh.kill()


def read(path):
    with open(path, "rb") as f:
        return f.read().decode()


# ---------- POST /api/models/map/ignore ----------

def test_ignore_add_and_remove_round_trip(shell, tmp_path):
    f = tmp_path / "model-ignore.json"
    r = shell.post("/api/models/map/ignore", {"path": " /data/models/private/ "})
    assert r.status_code == 200, r.text
    assert r.text == flask_body({"success": True, "ignored": ["/data/models/private/"]})
    # indent=2, NO trailing newline — and strip() trimmed ONLY the whitespace:
    assert read(f) == py_file({"ignored": ["/data/models/private/"]})

    r = shell.post("/api/models/map/ignore", {"path": "/mnt/two"})
    assert r.status_code == 200, r.text
    assert read(f) == py_file({"ignored": ["/data/models/private/", "/mnt/two"]})

    r = shell.post("/api/models/map/ignore", {"path": "/mnt/two", "remove": True})
    assert r.status_code == 200, r.text
    assert read(f) == py_file({"ignored": ["/data/models/private/"]})


def test_ignore_validation_matches_app_py(shell, tmp_path):
    f = tmp_path / "model-ignore.json"
    for body in [{"path": "nope"}, {}, {"path": ""}, {"path": None}]:
        r = shell.post("/api/models/map/ignore", body)
        assert r.status_code == 400, r.text
        assert r.text == flask_body({"success": False, "error": "absolute path required"})
    assert not f.exists()


# ---------- POST /api/models/scan-roots ----------

def test_scan_roots_create_side_effect_then_toggle(shell, tmp_path):
    f = tmp_path / "platform.json"
    r = shell.post("/api/models/scan-roots", {"auto": False})
    assert r.status_code == 200, r.text
    assert r.text == flask_body({"success": True})
    # indent=4; defaults merged with the toggle, nothing else:
    want = dict(DEFAULTS)
    want["scan_drive_mounts"] = False
    assert read(f) == py_file(want, indent=4)

    r = shell.post("/api/models/scan-roots", {"auto": True})
    assert r.status_code == 200, r.text
    want["scan_drive_mounts"] = True
    assert read(f) == py_file(want, indent=4)


def test_scan_roots_rejects_undiscovered_mount(shell, tmp_path):
    f = tmp_path / "platform.json"
    r = shell.post("/api/models/scan-roots", {"path": "/no/such/drive/mount"})
    assert r.status_code == 400, r.text
    assert r.text == flask_body({"success": False, "message": "not a discovered drive mount"})
    # the load_platform_config create side effect ran BEFORE validation,
    # exactly like app.py — and the rejected write left the defaults intact:
    assert read(f) == py_file(DEFAULTS, indent=4)
    stray = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert stray == []


# ---------- POST /api/alerts ----------

def test_alerts_save_matches_app_py(shell, tmp_path):
    f = tmp_path / "alerts.json"
    r = shell.post("/api/alerts", {"enabled": True, "webhook_url": "https://ntfy.sh/x",
                                   "disk_min_gb": 42, "log_errors": False})
    assert r.status_code == 200, r.text
    assert r.text == flask_body({
        "success": True,
        "config": {"enabled": True, "webhook_url": "https://ntfy.sh/x",
                   "disk_min_gb": 42.0, "log_errors": False},
        "test_sent": False,
        "cleared": False,
    })
    # indent=2 WITH trailing newline:
    assert read(f) == py_file(
        {"enabled": True, "webhook_url": "https://ntfy.sh/x",
         "disk_min_gb": 42.0, "log_errors": False},
        indent=2, newline=True,
    )
    if hasattr(f.stat(), "st_mode"):
        assert f.stat().st_mode & 0o777 == 0o600

    # clamp and bad-number pass, one round trip:
    r = shell.post("/api/alerts", {"disk_min_gb": 900})
    assert r.status_code == 200, r.text
    assert '"disk_min_gb": 500.0' in read(f)
    r = shell.post("/api/alerts", {"disk_min_gb": "not a number"})
    assert r.status_code == 200, r.text
    assert '"disk_min_gb": 500.0' in read(f)  # except: keep old


def test_alerts_validation_and_relay_flags(shell, tmp_path):
    f = tmp_path / "alerts.json"
    r = shell.post("/api/alerts", {"webhook_url": "ntfy://x"})
    assert r.status_code == 400, r.text
    assert r.text == flask_body(
        {"success": False, "message": "webhook_url must start with http:// or https://"}
    )
    assert not f.exists()

    # a test/clear_history request must NEVER be half-applied by the shell:
    # it relays, so with no backend it 5xx's AND leaves no file at all.
    r = shell.post("/api/alerts", {"enabled": True, "test": True})
    assert r.status_code >= 500, r.text
    assert not f.exists()
