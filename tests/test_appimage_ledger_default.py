"""AppRun ensure_ledger_owner_default (packaging F.1c default).

The helper is extracted from scripts/appimage/AppRun by text (the script
is not sourceable) and run in a sandboxed bash with CFG pointed at a tmp
dir. Contract:
  - shell mode ON + own backend  => MANAGER_LEDGER_OWNER=shell exported
    and written to security.env under our marker (0600);
  - a user-set MANAGER_LEDGER_OWNER is never overwritten;
  - shell mode OFF again removes ONLY the marked pair (user lines stay);
  - attach mode touches nothing.
"""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

APPRUN = Path(__file__).resolve().parent.parent / "scripts" / "appimage" / "AppRun"


def _helper() -> str:
    text = APPRUN.read_text(encoding="utf-8")
    m = re.search(r"(?ms)^ensure_ledger_owner_default\(\) \{.*?^\}$", text)
    assert m, "ensure_ledger_owner_default not found in AppRun"
    return m.group(0)


def _run(tmp: Path, env_extra: dict, arg: str) -> dict:
    script = _helper() + f"\nset -euo pipefail\nensure_ledger_owner_default {arg}\n" \
        "echo \"env=${MANAGER_LEDGER_OWNER:-}\"\n"
    env = {**os.environ, "CFG": str(tmp)}
    env = {k: v for k, v in env.items() if k != "MANAGER_LEDGER_OWNER"}
    env.update(env_extra)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    f = tmp / "security.env"
    return {
        "env": dict(kv.split("=", 1) for kv in r.stdout.strip().splitlines() if "=" in kv)["env"],
        "file": f.read_text() if f.exists() else None,
        "mode": (stat.S_IMODE(f.stat().st_mode) if f.exists() else None),
    }


def test_default_added_in_shell_mode(tmp_path):
    out = _run(tmp_path, {"MANAGER_SHELL": "1"}, "own")
    assert out["env"] == "shell"
    body = out["file"]
    assert "MANAGER_LEDGER_OWNER=shell" in body
    assert "# AppImage default: the Rust shell owns the totals ledger" in body
    assert out["mode"] == 0o600


def test_existing_file_preserved(tmp_path):
    (tmp_path / "security.env").write_text("HOST=0.0.0.0\nMK_TOKEN=mk-abc\n")
    out = _run(tmp_path, {"MANAGER_SHELL": "1"}, "own")
    assert "HOST=0.0.0.0" in out["file"] and "MK_TOKEN=mk-abc" in out["file"]
    assert "MANAGER_LEDGER_OWNER=shell" in out["file"]


def test_user_setting_wins(tmp_path):
    (tmp_path / "security.env").write_text("MANAGER_LEDGER_OWNER=backend\n")
    out = _run(tmp_path, {"MANAGER_SHELL": "1"}, "own")
    assert out["env"] == ""            # not injected into this shell
    assert out["file"] == "MANAGER_LEDGER_OWNER=backend\n"


def test_retire_on_shell_mode_off(tmp_path):
    _run(tmp_path, {"MANAGER_SHELL": "1"}, "own")
    f = tmp_path / "security.env"
    f.write_text(f.read_text() + "HOST=0.0.0.0\n")
    out = _run(tmp_path, {"MANAGER_SHELL": "0"}, "own")
    assert "MANAGER_LEDGER_OWNER" not in out["file"]
    assert "# AppImage default" not in out["file"]
    assert "HOST=0.0.0.0" in out["file"]


def test_unmarked_line_never_removed(tmp_path):
    (tmp_path / "security.env").write_text("MANAGER_LEDGER_OWNER=shell\n")
    out = _run(tmp_path, {"MANAGER_SHELL": "0"}, "own")
    assert out["file"] == "MANAGER_LEDGER_OWNER=shell\n"


def test_attach_mode_untouched(tmp_path):
    (tmp_path / "security.env").write_text("HOST=0.0.0.0\n")
    out = _run(tmp_path, {"MANAGER_SHELL": "1"}, "attach")
    assert out["file"] == "HOST=0.0.0.0\n"
    assert out["env"] == ""
