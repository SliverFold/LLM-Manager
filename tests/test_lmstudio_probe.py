"""The lmstudio metrics path must never be what STARTS LM Studio.

Every `lms` CLI command auto-starts the llmster daemon when it is down, so
the status-blind polls (dashboard metrics endpoint, and the background
work-timer that calls _lmstudio_metrics for every lmstudio card) resurrected
a stopped card ~20 s after Stop — ~1 GiB of daemon, silently, reborn inside
the backend's own cgroup (proven 2026-12-24). The gate: ask psutil whether
the daemon exists BEFORE any `lms` argv is built.

Platform is pinned in every test — the gate exists only on the non-Windows
arm, and a test that read the host's real IS_WINDOWS would prove nothing on
the other shard (skill rule for this repo).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psutil

import app as appmod  # noqa: E402  (module-level only: routes, no threads)
import platform_compat as pc  # noqa: E402


class _FakeOut:
    stdout = '[]'
    stderr = ''


def _fake_process_iter(names):
    def process_iter(attrs=None):
        for n in names:
            yield type('_P', (), {'info': {'name': n}})()
    return process_iter


def _pin(monkeypatch, windows=False):
    monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
    monkeypatch.setattr(appmod, '_lmstudio_lms_bin', lambda: '/usr/bin/lms')


def test_down_daemon_is_never_asked(monkeypatch):
    """No llmster on the host -> the gate answers; the CLI is not invoked,
    not even 'to check'."""
    _pin(monkeypatch)
    monkeypatch.setattr(psutil, 'process_iter', _fake_process_iter(
        ['python3', 'next-server', 'docker']))
    calls = []

    def spy_run(argv, **kw):
        calls.append(argv)
        raise AssertionError(f'lms CLI invoked on a downed daemon: {argv}')

    monkeypatch.setattr(appmod.subprocess, 'run', spy_run)
    assert appmod._lmstudio_ps_json() is None
    assert calls == []


def test_up_daemon_still_gets_real_metrics(monkeypatch):
    """The gate must not cost a running card anything: llmster present ->
    exactly the old `lms ps --json` call."""
    _pin(monkeypatch)
    monkeypatch.setattr(psutil, 'process_iter',
                        _fake_process_iter(['llmster']))
    seen = []
    monkeypatch.setattr(appmod.subprocess, 'run',
                        lambda argv, **kw: seen.append(argv) or _FakeOut())
    assert appmod._lmstudio_ps_json() == []
    assert seen == [['/usr/bin/lms', 'ps', '--json']]


def test_gui_only_host_counts_as_a_daemon(monkeypatch):
    """LM Studio open as the GUI (no headless llmster) still answers the
    CLI path — the gate counts the GUI binary as the daemon."""
    _pin(monkeypatch)
    monkeypatch.setattr(psutil, 'process_iter',
                        _fake_process_iter(['lm-studio']))
    seen = []
    monkeypatch.setattr(appmod.subprocess, 'run',
                        lambda argv, **kw: seen.append(argv) or _FakeOut())
    assert appmod._lmstudio_ps_json() == []
    assert len(seen) == 1


def test_windows_arm_untouched(monkeypatch):
    """Windows probes over its own module; the psutil gate must not change
    its behaviour (it has its own auto-start semantics)."""
    _pin(monkeypatch, windows=True)
    monkeypatch.setattr(psutil, 'process_iter', _fake_process_iter([]))
    seen = []
    monkeypatch.setattr(appmod.subprocess, 'run',
                        lambda argv, **kw: seen.append(argv) or _FakeOut())
    assert appmod._lmstudio_ps_json() == []
    assert len(seen) == 1


def test_enumeration_failure_falls_open(monkeypatch):
    """If the process walk itself breaks, do not suppress metrics: fall
    back to the old CLI-probe behaviour rather than go dark."""
    _pin(monkeypatch)

    def boom(attrs=None):
        raise RuntimeError('process table unreadable')

    monkeypatch.setattr(psutil, 'process_iter', boom)
    seen = []
    monkeypatch.setattr(appmod.subprocess, 'run',
                        lambda argv, **kw: seen.append(argv) or _FakeOut())
    assert appmod._lmstudio_ps_json() == []
    assert len(seen) == 1
