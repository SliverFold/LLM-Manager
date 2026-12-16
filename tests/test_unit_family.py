# Unit-family resolution (0.5.520): repo/installer units are vllm-manager-*,
# AppImage install-service units are llm-manager-*. Every restart, autostart
# and log-tail path must aim at the family that actually exists — the old
# hardcoded vllm- names silently no-oped (and marked phone access
# "unsupported") on pure AppImage service installs.
import app as appmod


class _R:
    def __init__(self, stdout):
        self.stdout = stdout


def _fake_run(active_names):
    def run(cmd, **kw):
        assert cmd[:3] == ['systemctl', '--user', 'is-active']
        name = cmd[-1].removesuffix('.service')
        return _R('active\n' if name in active_names else 'inactive\n')
    return run


def test_appimage_family_detected(monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod.subprocess, 'run',
                        _fake_run({'llm-manager-backend'}))
    assert appmod._active_unit_family() == 'llm-manager'
    assert appmod._systemd_units_active() is True
    assert appmod._unit_names('backend', 'frontend') == [
        'llm-manager-backend', 'llm-manager-frontend']


def test_repo_family_preferred_when_both(monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod.subprocess, 'run',
                        _fake_run({'vllm-manager-backend'}))
    assert appmod._active_unit_family() == 'vllm-manager'


def test_adhoc_run_falls_back_to_installer_names(monkeypatch):
    monkeypatch.setattr(appmod.pc, 'IS_WINDOWS', False)
    monkeypatch.setattr(appmod.subprocess, 'run', _fake_run(set()))
    assert appmod._active_unit_family() == ''
    assert appmod._systemd_units_active() is False
    assert appmod._unit_names('backend') == ['vllm-manager-backend']
