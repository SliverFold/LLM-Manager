"""P.3 gate (Python half): with MANAGER_JOBS_OWNER=shell this process must NOT
start an install/update job behind the Rust shell's back — two ledgers means
nobody knows what is running. The Rust side answers those 25 routes wall-side
when the flag is on, so reaching here means something bypassed the wall; the
gate makes it answer instead of starting.

Windows keeps its jobs in Python (the shell's engine is POSIX-only), so the gate
is branched off there and never trips.
"""
from __future__ import annotations

import pathlib
import sys

repo = pathlib.Path(__file__).resolve().parents[1]
if str(repo) not in sys.path:
    sys.path.insert(0, str(repo))

import installer  # noqa: E402


def test_flag_on_gates_posix(monkeypatch):
    if installer.pc.IS_WINDOWS:
        return
    # installer.JOBS is a module-level ledger and other suites leave finished
    # entries in it; the point here is that THIS call touches nothing.
    monkeypatch.setattr(installer, "JOBS", {})
    monkeypatch.setenv("MANAGER_JOBS_OWNER", "shell")
    assert installer._shell_owns_jobs() is True
    for operation in ("install", "update"):
        job_id, err = installer._start_install_like_job(
            "model", {"url": "https://example.invalid/x.gguf"}, operation)
        assert job_id is None
        assert err == installer.SHELL_OWNS_JOBS_MSG
    assert not installer.JOBS, "the gate must answer BEFORE the ledger is touched"


def test_blank_flag_does_not_gate(monkeypatch):
    # The shell reads blank/unset as "not shell" too (flag_or_relay), so both
    # sides agree on who runs the engine.
    monkeypatch.setenv("MANAGER_JOBS_OWNER", "  ")
    assert installer._shell_owns_jobs() is False
    monkeypatch.delenv("MANAGER_JOBS_OWNER", raising=False)
    assert installer._shell_owns_jobs() is False
    monkeypatch.setenv("MANAGER_JOBS_OWNER", "Shell")
    assert installer._shell_owns_jobs() is (not installer.pc.IS_WINDOWS)


def test_windows_never_gates(monkeypatch):
    monkeypatch.setenv("MANAGER_JOBS_OWNER", "shell")
    monkeypatch.setattr(installer.pc, "IS_WINDOWS", True)
    assert installer._shell_owns_jobs() is False
