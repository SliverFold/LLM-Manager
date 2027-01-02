"""Phase Q.10 contract: the Hermes Desktop card's Launch button runs in the Rust shell.

  * POST /api/hermes/desktop/launch (app.py 18021 -> installer.launch_hermes_desktop
    1940): probe the install ('Hermes CLI is not installed' / 'Hermes Desktop is
    not built yet — use Build first'), build the command from the user's own
    desktop-entry Exec line with the field codes (%U, %f, ...) dropped — else
    `<hermes_bin> desktop --skip-build` — spawn it in its own session (setsid)
    with stdout AND stderr appended to ~/logs/hermes-desktop-launch.log, wait
    1.5 s for a fast death, then explain that death from what THIS launch
    appended to that log (installer._desktop_death_reason) and answer 409.

This route carries no owner flag (same as the E.7/E.8 Hermes writers): the shell
answers it whenever the wall lets the caller in, so every case below asserts the
fake backend was never contacted.

Nothing real is touched: HOME is the fixture sandbox, so the desktop package
(~/.hermes/hermes-agent/apps/desktop/...), the bundles marker
(~/.local/share/hermes/bundles/) and the desktop entry
(~/.local/share/applications/com.nousresearch.hermes.desktop) are all sandbox
files; PATH is ONLY the stub dir, so this host's real `hermes` (and `systemctl`,
which would otherwise fill DISPLAY into the child's environment) is invisible.
The launched children are sandbox scripts that exit at once or sleep 2 s, and
the survivor is killed before the test returns.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q10.py
(from the repo root — tests/conftest.py's autouse fixture imports app.)
"""
import json
import os
import time
from pathlib import Path

import pytest
import requests

from test_shell_parity_phase_q4 import Shell, flask_body

REPO = Path(__file__).resolve().parent.parent
ENTRY_NAME = "com.nousresearch.hermes.desktop"
LOG_NAME = "hermes-desktop-launch.log"


def script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


def mark_built(home: Path) -> None:
    """detect_hermes_desktop's other `built` source: a bundle install."""
    bundles = home / ".local/share/hermes/bundles/v1"
    bundles.mkdir(parents=True)
    (bundles / "index.json").write_text("{}\n")


def write_entry(home: Path, exec_line: str) -> None:
    d = home / ".local/share/applications"
    d.mkdir(parents=True, exist_ok=True)
    (d / ENTRY_NAME).write_text(
        "[Desktop Entry]\nName=Hermes\nType=Application\n" + f"Exec={exec_line}\n"
    )


@pytest.fixture()
def shell(tmp_path, monkeypatch):
    stub = tmp_path / "pathstub"
    stub.mkdir()
    monkeypatch.setenv("PATH", str(stub))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    sh = Shell(tmp_path, "q10", jobs_owner=False)
    sh.stub = stub
    try:
        yield sh
    finally:
        sh.close()


def launch(sh):
    return requests.post(sh.url("/api/hermes/desktop/launch"), json={}, timeout=30)


def assert_no_relay(sh):
    assert [p for p, _ in sh.backend.seen] == [], sh.backend.seen


def test_cli_missing_is_409_before_any_spawn(shell):
    r = launch(shell)
    assert r.status_code == 409, r.text
    assert r.text == flask_body({"success": False, "message": "Hermes CLI is not installed"})
    assert r.headers["Content-Type"] == "application/json"
    assert_no_relay(shell)
    # No log file either: the probe stopped before the spawn.
    assert not (shell.home / "logs" / LOG_NAME).exists()


def test_built_gate_comes_before_the_command_line(shell):
    script(shell.stub / "hermes", "exit 0\n")  # on PATH, so hermes_bin resolves
    r = launch(shell)
    assert r.status_code == 409, r.text
    assert r.text == flask_body({
        "success": False,
        "message": "Hermes Desktop is not built yet — use Build first",
    })
    assert_no_relay(shell)


def test_entry_line_is_used_field_codes_dropped_death_explained(shell):
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    argv = shell.root / "argv.txt"
    child = script(shell.root / "child.sh", f'echo "$*" > "{argv}"\n' 'echo "launch line from the child"\n' "exit 3\n")
    write_entry(shell.home, f"{child} %U --from-entry %f")
    r = launch(shell)
    assert r.status_code == 409, r.text
    assert r.text == flask_body({
        "success": False,
        "message": "Hermes Desktop exited at once (code 3); see the launch log",
    })
    assert_no_relay(shell)
    # The field codes went; the words around them did not, in order.
    assert argv.read_text() == "--from-entry\n", argv.read_text()
    log = shell.home / "logs" / LOG_NAME
    assert log.is_file() and "launch line from the child" in log.read_text()


def test_single_instance_lock_is_a_success_not_a_failure(shell):
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    child = script(shell.root / "child.sh", 'echo "waiting for the single-instance lock"\n' "exit 0\n")
    write_entry(shell.home, f"{child} %U")
    r = launch(shell)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True and isinstance(body["pid"], int) and body["pid"] > 0
    assert r.text == json.dumps({"pid": body["pid"], "success": True},
                                sort_keys=True, separators=(",", ":")) + "\n"
    assert_no_relay(shell)


def test_surviving_child_answers_with_its_pid(shell):
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    child = script(shell.root / "child.sh", "/usr/bin/sleep 2\n")
    write_entry(shell.home, f"{child} %U")
    t0 = time.monotonic()
    r = launch(shell)
    elapsed = time.monotonic() - t0
    assert r.status_code == 200, r.text
    pid = r.json()["pid"]
    # The 1.5 s death window was spent, not a full wait() on the 2 s sleep.
    assert 1.3 < elapsed < 2.6, elapsed
    assert Path(f"/proc/{pid}").exists(), pid
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        pass


def test_empty_exec_after_the_field_codes_is_409(shell):
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    write_entry(shell.home, "%U")
    r = launch(shell)
    assert r.status_code == 409, r.text
    assert r.text == flask_body({"success": False, "message": "desktop entry Exec is empty"})
    assert_no_relay(shell)


def test_without_a_desktop_entry_the_cli_line_is_used(shell):
    # No entry file in the sandbox and none in /usr/share/applications on this
    # host, so entry_exec is empty and installer falls back to the CLI.
    argv = shell.root / "argv.txt"
    script(shell.stub / "hermes", f'echo "$*" > "{argv}"\nexit 7\n')
    mark_built(shell.home)
    r = launch(shell)
    assert r.status_code == 409, r.text
    assert r.text == flask_body({
        "success": False,
        "message": "Hermes Desktop exited at once (code 7); see the launch log",
    })
    assert_no_relay(shell)
    assert argv.read_text() == "desktop --skip-build\n", argv.read_text()


def test_a_failing_line_inside_the_child_is_quoted(shell):
    # installer._desktop_death_reason's 'command not found' branch: the answer
    # quotes the launch log's last line instead of reporting a bare exit code.
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    child = script(shell.root / "child.sh", "not_a_real_command_xyz\n")
    write_entry(shell.home, f"{child} %U")
    r = launch(shell)
    assert r.status_code == 409, r.text
    msg = r.json()["message"]
    assert msg.startswith("the desktop launch command failed: "), msg
    assert "not_a_real_command_xyz" in msg and "command not found" in msg
    assert_no_relay(shell)


def test_launch_log_is_restarted_past_a_quarter_megabyte(shell):
    script(shell.stub / "hermes", "exit 0\n")
    mark_built(shell.home)
    log = shell.home / "logs" / LOG_NAME
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"x" * 300_000)
    child = script(shell.root / "child.sh", 'echo "fresh line"\nexit 4\n')
    write_entry(shell.home, f"{child} %U")
    r = launch(shell)
    assert r.status_code == 409, r.text
    text = log.read_text()
    # The old 300 KB was dropped (python's write_bytes(b'')), so the tail this
    # launch reads holds only the new line — no 'x' run anywhere.
    assert text == "fresh line\n", text[:80]
    assert_no_relay(shell)
