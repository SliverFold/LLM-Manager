"""Phase G.3a: the installer detection sweep, answered by the shell.

  GET /.shell/probes/installer-status   (Rust, 31 host probes + merges)
  vs app._installer_detect_snapshot     (the Flask oracle's probe core,
                                         in-process — same host, same args)

/api/installer/status itself stays relayed until G.3b: its 'jobs' key is
backend memory and its cache is stale-while-revalidate. This endpoint
answers the SAME sweep so the two can be compared directly.

Host observation is not byte-stable: the sweeps run seconds apart and some
values legitimately drift (docker/container state, live health round-trips,
process snapshots...). The test discovers drift itself: it runs the Python
sweep TWICE, marks every dotted path that differs between the two Python
runs as volatile, then requires the Rust sweep to match the second Python
sweep at every remaining path (keys, types, values). If Python never
drifts, nothing is exempt.
"""

import json
import os
import socket
import subprocess
import sys
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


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
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "OPENCODE_CONFIG"):
            env.pop(k, None)
        # The probes read the config tree (services.json for
        # service_profiles, openviking/vcc state...). Pin it to the SAME
        # directory the Flask oracle's CONFIG_DIR uses, or the two sides
        # answer from different trees.
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{dead_port}"
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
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

    def get(self, path):
        return requests.get(f"http://127.0.0.1:{self.port}{path}", timeout=60)

    def kill(self):
        self.proc.kill()


@pytest.fixture()
def oracle():
    sys.path.insert(0, REPO)
    app = pytest.importorskip("app")
    # The route's defaults (guidellm/intel stay '~/...': CodeQL 116/117
    # removed the request override; the probes expanduser them themselves).
    args = dict(
        venv=os.path.expanduser("~/vllm-venv"),
        comfy_dir=os.path.expanduser("~/ComfyUI-plain"),
        tools_venv=os.path.expanduser("~/vllm-venv"),
        vcc_profile="",
        ov_profile="",
        guidellm_venv="~/guidellm-venv",
        intel_venv="~/.eval-venv",
    )
    return {"app": app, "args": args, "config_dir": str(app.CONFIG_DIR)}


def sweep(oracle):
    return oracle["app"]._installer_detect_snapshot(**oracle["args"])


def diff_paths(a, b, path=""):
    """Dotted-path mismatches between two JSON trees (keys, types, values)."""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append((f"{path}.{k}", "<missing>", json.dumps(b[k])[:120]))
            elif k not in b:
                out.append((f"{path}.{k}", json.dumps(a[k])[:120], "<missing>"))
            else:
                out.extend(diff_paths(a[k], b[k], f"{path}.{k}"))
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(diff_paths(x, y, f"{path}[{i}]"))
    elif a != b:
        out.append((path, json.dumps(a)[:120], json.dumps(b)[:120]))
    return out


def test_installer_probe_sweep_parity(oracle, monkeypatch):
    # The Shell starts with a clean env (no HERMES_HOME/OPENCODE_CONFIG);
    # match the oracle to it so hermes_root()/vcc state resolve identically
    # on both sides (an agent session exports HERMES_HOME for its profile).
    for k in ("HERMES_HOME", "OPENCODE_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    # Two Python sweeps back to back: whatever differs between the oracle's
    # own runs is host drift, not a porting bug — those paths are exempt.
    py1 = sweep(oracle)
    py2 = sweep(oracle)
    drift = {p for p, _, _ in diff_paths(py1, py2)}

    sh = Shell(oracle["config_dir"])
    try:
        r = sh.get("/.shell/probes/installer-status")
        assert r.status_code == 200
        rs = r.json()
    finally:
        sh.kill()

    # Same probe keys on both sides (the merged shape, no 'jobs').
    assert set(rs) == set(py2)

    mismatches = [
        (p, x, y) for p, x, y in diff_paths(py2, rs)
        if not any(p == d or p.startswith(d + ".") or p.startswith(d + "[")
                   for d in drift)
    ]
    assert not mismatches, "\n".join(f"{p}: py={x} rust={y}" for p, x, y in mismatches[:40])


def test_probe_endpoint_shape(oracle):
    # The Rust endpoint answers the documented shape: the 31 probe keys,
    # profiles merged, no 'jobs' (the ledger stays on the backend in G.3a).
    sh = Shell(oracle["config_dir"])
    try:
        rs = sh.get("/.shell/probes/installer-status").json()
    finally:
        sh.kill()
    assert "jobs" not in rs
    assert "profiles" in rs["openviking"]
    assert "profiles" in rs["vcc"] and "service_profiles" in rs["vcc"]
    for key in ("system", "docker", "vllm", "paiton", "qwen", "qwen_tools",
                "codex", "aider", "opencode", "openclaw", "localai", "litellm",
                "openhands", "paiton_docker", "strata", "radiance", "hermes",
                "comfyui", "lmstudio", "llamacpp", "unsloth", "llamafactory",
                "ollama", "guidellm", "intel", "openviking", "searxng", "vcc"):
        assert key in rs
    assert "openviking_profiles" not in rs and "vcc_profiles" not in rs
    assert "service_profiles" not in rs  # merged into vcc, not top-level
