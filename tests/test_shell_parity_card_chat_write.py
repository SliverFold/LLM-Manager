"""Phase E.1: the two config writes the shell answers itself.

  POST /api/card-order   app.py:1525 -> config/card_order.json
  POST /api/chat-order   app.py:1465 -> config/chat_order.json

The D-phase tests put a throwaway shell in front of the LIVE backend, because
their whole point is the same bytes from the same disk. That harness cannot be
used here: a POST would reorder j's real dashboard. So both sides get their own
temp config tree and the file on disk is the thing under test.

What the test asserts:

  * the body the caller gets back (Flask bytes: sorted keys, ensure_ascii,
    trailing newline), and
  * the FILE the shell left behind — compared to what Python's own
    `json.dumps(payload, indent=4, ensure_ascii=False)` writes for the payload
    app.py's validators would have produced. Python's json module is the
    oracle for the file format; nothing about the layout is style, because
    `config_read` (the shell) and app.py both read these files.
  * app.py's pruning rules: unknown ids and repeats dropped, order preserved,
    a non-list treated as empty, `order` that is not a list -> 400.
  * the wall: a remote-marked caller with no token gets 403 and the file is
    NOT created. A write is where a missing gate becomes damage.

A throwaway shell only: MANAGER_CONFIG_DIR points at a temp tree, so nothing
here touches the live config/ or the live :3000.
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


def py_file(payload) -> str:
    """What app.py's `_write_json_atomic` writes for this payload."""
    return json.dumps(payload, indent=4, ensure_ascii=False)


class Shell:
    """`manager shell` on a throwaway port with a throwaway config tree.

    BACKEND_ORIGIN points at a port nothing listens on: the write then goes
    through the degraded-wall branch, which is also the branch that runs the
    moment the engine unit is stopped. A backend is not needed for these two
    writes, and pointing at the live :9000 would put the live config tree back
    in play.
    """

    def __init__(self, config_dir):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT"):
            env.pop(k, None)
        env.update(
            {
                "SHELL_HOST": "127.0.0.1",
                "SHELL_PORT": str(self.port),
                "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
                "LLM_MANAGER_CONFIG_DIR": str(config_dir),
                "MANAGER_REPO_DIR": str(config_dir),
            }
        )
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log)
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


@pytest.fixture()
def cfg(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    (d / "services.json").write_text(
        json.dumps(
            {
                "strata_qwen3_8": {"name": "Strata", "port": 45987},
                "comfyui": {"name": "ComfyUI", "port": 8180},
            }
        ),
        encoding="utf-8",
    )
    return d


def test_card_order_round_trip_and_file(cfg):
    shell = Shell(cfg)
    try:
        payload = {"left": ["comfy", "backend", "system"], "right": ["totals", "benchmark"]}
        r = requests.post(f"http://127.0.0.1:{shell.port}/api/card-order", json=payload, timeout=30)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/json"
        assert r.text == json.dumps(
            {"order": {"left": ["comfy", "backend", "system"], "right": ["totals", "benchmark"]}, "success": True},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ) + "\n", r.text
        body = r.json()
        assert body["success"] is True

        written = (cfg / "card_order.json").read_text(encoding="utf-8")
        assert written == py_file({"left": ["comfy", "backend", "system"], "right": ["totals", "benchmark"]})
        assert written.endswith("}"), "python writes no trailing newline"

        # The GET side reads back what the write side wrote (app.py's GET
        # wraps the list/object under 'order'; the POST answer carries it bare).
        g = requests.get(f"http://127.0.0.1:{shell.port}/api/card-order", timeout=30)
        assert g.status_code == 200 and g.json() == {"order": body["order"]}, g.text

        # No litter: the temp file must have been renamed away.
        assert not [p for p in cfg.iterdir() if p.name.endswith(".tmp")]
    finally:
        shell.close()


def test_card_order_prunes_unknown_repeats_and_accepts_garbage_as_empty(cfg):
    shell = Shell(cfg)
    try:
        posted = {"left": ["system", "comfy", "comfy", "not-a-card", 7], "right": ["totals", "nope"]}
        r = requests.post(f"http://127.0.0.1:{shell.port}/api/card-order", json=posted, timeout=30)
        assert r.status_code == 200, r.text
        assert r.json()["order"] == {"left": ["system", "comfy"], "right": ["totals"]}
        assert (cfg / "card_order.json").read_text(encoding="utf-8") == py_file(
            {"left": ["system", "comfy"], "right": ["totals"]}
        )

        # `request.get_json(silent=True) or {}`: a body that is not JSON at all
        # is the empty object, so the saved order is empty -- not an error.
        r = requests.post(
            f"http://127.0.0.1:{shell.port}/api/card-order",
            data="<html>proxy error</html>",
            headers={"content-type": "text/html"},
            timeout=30,
        )
        assert r.status_code == 200, r.text
        assert r.json()["order"] == {"left": [], "right": []}
        assert (cfg / "card_order.json").read_text(encoding="utf-8") == py_file({"left": [], "right": []})
    finally:
        shell.close()


def test_chat_order_validates_against_services(cfg):
    shell = Shell(cfg)
    try:
        posted = ["strata_qwen3_8", "comfyui", "paiton-a.b", "gone-card", "comfyui", 5]
        r = requests.post(f"http://127.0.0.1:{shell.port}/api/chat-order", json={"order": posted}, timeout=30)
        assert r.status_code == 200, r.text
        # services.json keys, plus media rows accepted by shape; unknown and
        # repeated drop; the number is not a string and goes.
        assert r.json()["order"] == ["strata_qwen3_8", "comfyui", "paiton-a.b"]
        assert (cfg / "chat_order.json").read_text(encoding="utf-8") == py_file(
            ["strata_qwen3_8", "comfyui", "paiton-a.b"]
        )

        r = requests.post(f"http://127.0.0.1:{shell.port}/api/chat-order", json={"order": "not-a-list"}, timeout=30)
        assert r.status_code == 400, r.text
        assert r.text == json.dumps(
            {"message": "order must be a list", "success": False},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ) + "\n", r.text
        # The 400 left the good file alone.
        assert (cfg / "chat_order.json").read_text(encoding="utf-8") == py_file(
            ["strata_qwen3_8", "comfyui", "paiton-a.b"]
        )
    finally:
        shell.close()


def test_a_remote_caller_is_refused_and_nothing_is_written(cfg):
    """Backend down + a caller no local browser could be: no write, period.

    X-Forwarded-For is the header that marks a caller remote (one direction:
    it can mark remote, never local). An inbound X-Manager-Remote is NOT that
    signal -- it is the stamp this shell itself writes when relaying, so the
    shell ignores it from callers and a test that sent it would prove nothing.
    """
    shell = Shell(cfg)
    try:
        for path, payload in (
            ("/api/card-order", {"left": ["comfy"], "right": []}),
            ("/api/chat-order", {"order": ["comfyui"]}),
        ):
            r = requests.post(
                f"http://127.0.0.1:{shell.port}{path}",
                json=payload,
                headers={"X-Forwarded-For": "203.0.113.9"},
                timeout=30,
            )
            assert r.status_code == 403, (path, r.status_code, r.text)
        # The gate ran before the disk: neither file exists.
        assert not (cfg / "card_order.json").exists(), "the gate must run before the file"
        assert not (cfg / "chat_order.json").exists()

        # The front door, before any backend is consulted: a cross-site browser
        # request is refused outright.
        r = requests.post(
            f"http://127.0.0.1:{shell.port}/api/card-order",
            json={"left": ["comfy"], "right": []},
            headers={"Sec-Fetch-Site": "cross-site"},
            timeout=30,
        )
        assert r.status_code == 403, r.text
        assert not (cfg / "card_order.json").exists()
    finally:
        shell.close()
