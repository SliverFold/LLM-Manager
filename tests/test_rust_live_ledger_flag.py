"""rust-live.sh set_ledger_flag (F.1c cutover codified in the trial toggle).

The block is extracted from rust-live.sh by text and run in a sandboxed
bash with LIVE pointed at a tmp dir and systemctl stubbed. Contract:
  - add appends the marked MANAGER_LEDGER_OWNER=shell pair once, 0600,
    user lines untouched, and restarts the backend ONLY on real change;
  - a pre-existing MANAGER_LEDGER_OWNER (any value) is respected as-is;
  - drop removes the key (marked or hand-set — with the shell off, a
    shell-owned flag would freeze the ledger) and restarts once;
  - repeat calls are no-ops.
"""
import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "rust-live.sh"


def _block() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("# F.1c ledger ownership")
    end = text.index("\ncase \"${1:-status}\" in")
    block = text[start:end]
    assert "set_ledger_flag()" in block and "LIVE_SEC=" in block
    return block


def _run(tmp: Path, calls: list[str]) -> tuple[str, str]:
    script = (
        "set -uo pipefail\n"
        f'LIVE="{tmp}"\n'
        'systemctl() { echo "STUB: systemctl $*"; }\n'
        + _block() + "\n"
        + "".join(f"set_ledger_flag {c}\n" for c in calls)
    )
    env = {k: v for k, v in os.environ.items() if k != "MANAGER_LEDGER_OWNER"}
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    f = tmp / "config" / "security.env"
    return (r.stdout, f.read_text() if f.exists() else None)


def test_add_then_drop_roundtrip(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "security.env").write_text("HOST=0.0.0.0\nMK=mk-x\n")
    os.chmod(tmp_path / "config" / "security.env", 0o600)

    out, body = _run(tmp_path, ["add", "add"])
    assert out.count("STUB: systemctl --user restart vllm-manager-backend") == 1
    assert body == ("HOST=0.0.0.0\nMK=mk-x\n"
                    "# rust-live: the Rust shell owns the totals ledger\n"
                    "MANAGER_LEDGER_OWNER=shell\n")
    assert stat.S_IMODE((tmp_path / "config" / "security.env").stat().st_mode) == 0o600

    out, body = _run(tmp_path, ["drop", "drop"])
    assert out.count("STUB: systemctl --user restart vllm-manager-backend") == 1
    assert body == "HOST=0.0.0.0\nMK=mk-x\n"


def test_existing_value_respected(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "security.env").write_text("MANAGER_LEDGER_OWNER=backend\n")
    out, body = _run(tmp_path, ["add"])
    assert out == ""                      # no write, no backend restart
    assert body == "MANAGER_LEDGER_OWNER=backend\n"


def test_drop_clears_hand_set_flag(tmp_path):
    # The live box's flag was hand-written WITHOUT the marker; 'off' must
    # still roll it back — otherwise the backend's poller stays silenced
    # with no shell to grow the ledger.
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "security.env").write_text("HOST=0.0.0.0\nMANAGER_LEDGER_OWNER=shell\n")
    out, body = _run(tmp_path, ["drop"])
    assert "STUB: systemctl" in out
    assert "MANAGER_LEDGER_OWNER" not in body
    assert "HOST=0.0.0.0" in body
