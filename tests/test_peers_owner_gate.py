"""P0 contract: the MANAGER_PEERS_OWNER=shell gate in app.py.

The Rust shell's peers port (peers.rs) only becomes safe to run when the
Python backend stops polling and stops writing config/peers.json. This test
pins the three wiring points so a refactor can't quietly re-arm the Python
peers module while the shell owns the store:

  * the flag helper itself (truth table),
  * the boot wiring — configure/start guarded by the flag,
  * the phone-access disable path — configure('')+stop guarded.

The SERVING routes (/api/peer/hello, /api/peer/services) must stay UNGATED:
inbound probes answer from this process's live identity and service rows.
"""
import ast
import os
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app.py"
SRC = APP.read_text(encoding="utf-8")


def _flag_fn(env):
    """exec just the helper's body with a fake environment."""
    tree = ast.parse(SRC)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef)
              and n.name == "_peers_owner_is_shell")
    ns = {"os": os}
    os.environ.pop("MANAGER_PEERS_OWNER", None)
    for k, v in env.items():
        os.environ[k] = v
    try:
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<gate>", "exec"), ns)
        return ns["_peers_owner_is_shell"]()
    finally:
        os.environ.pop("MANAGER_PEERS_OWNER", None)


def test_flag_truth_table():
    assert _flag_fn({}) is False
    assert _flag_fn({"MANAGER_PEERS_OWNER": ""}) is False
    assert _flag_fn({"MANAGER_PEERS_OWNER": "0"}) is False
    assert _flag_fn({"MANAGER_PEERS_OWNER": "shell"}) is True
    assert _flag_fn({"MANAGER_PEERS_OWNER": " SHELL "}) is True


def test_boot_wiring_guarded():
    # the boot configure/start block sits in the else-arm of the gate
    marker = "_peers_owner_is_shell():"
    assert SRC.count(marker) >= 2  # boot + disable path
    i = SRC.index("boot wiring failed")
    window = SRC[max(0, i - 1400):i]
    assert "if _peers_owner_is_shell():" in window
    assert "not started" in window
    assert "gpu_fn=get_gpu_info" in window  # the real call, inside else


def test_disable_path_guarded():
    i = SRC.index("_peers_mod.stop()")
    window = SRC[max(0, i - 700):i]
    assert "if not _peers_owner_is_shell():" in window


def test_serving_routes_ungated():
    # inbound peer probes must keep answering from the backend regardless
    tree = ast.parse(SRC)
    for name in ("/api/peer/hello", "/api/peer/services"):
        # decorators carry the route string; find the function it decorates
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for d in node.decorator_list:
                    if isinstance(d, ast.Call) and any(
                        isinstance(a, ast.Constant) and a.value == name
                        for a in d.args
                    ):
                        body = ast.dump(node)
                        assert "_peers_owner_is_shell" not in body
                        break
                else:
                    continue
                break
        else:
            pytest.fail(f"no route function found for {name}")
