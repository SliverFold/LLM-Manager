"""Port-conflict diagnosis and self-heal (app.py _port_holder_report,
_clear_stale_container, _purge_strays).

The 2026-12-19 incident: Strata's :8080 stayed bound for two hours after a
clean stop. The card read as stopped, 'Unload all' succeeded, and every Start
answered 'Port 8080 is already in use — stop whatever holds it' — with nothing
nameable, because the listener is a root-owned socket and psutil reports
pid=None for another user's sockets. These tests pin the three fixes: name the
holder without root (docker ps -a + docker-proxy command lines), clear
leftover containers that no card owns, and let 'Unload all' admit which ports
it could not free.
"""
import subprocess  # noqa: F401  (app patches app.subprocess.run; keep the import real)
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app  # noqa: E402

PORT = 8080

# docker ps -a output shape: name|state|ports. searxng is the trap — its
# CONTAINER side is 8080 while the host port is 8899, so it must not match.
PS_TEXT = (
    'strata_qwen3_8_flash_next_iq3_s|running|127.0.0.1:8080->8080/tcp\n'
    'llm-manager-searxng|running|127.0.0.1:8899->8080/tcp\n'
    'mgr_orphan_9f2|exited|0.0.0.0:8080->8080/tcp\n'
    'llm-manager-keys|running|127.0.0.1:5434->5432/tcp\n'
)

PROXY_8080 = {'pid': 7385, 'name': 'docker-proxy', 'username': 'root',
              'cmdline': ['/usr/bin/docker-proxy', '-proto', 'tcp',
                          '-host-ip', '127.0.0.1', '-host-port', '8080',
                          '-container-ip', '172.17.0.5', '-container-port', '8080',
                          '-use-listen-fd']}
PROXY_8899 = {'pid': 2390, 'name': 'docker-proxy', 'username': 'root',
              'cmdline': ['/usr/bin/docker-proxy', '-proto', 'tcp',
                          '-host-ip', '127.0.0.1', '-host-port', '8899',
                          '-container-ip', '172.17.0.2', '-container-port', '8080']}


class FakeDocker:
    """Records every docker call; answers `ps -a` with PS_TEXT (or nothing).

    inspect_rc=1 models 'no such container' — the state that used to end the
    stale-clear immediately and fall through to the bare 409.
    """

    def __init__(self, ps_text=PS_TEXT, inspect_rc=1):
        self.ps_text, self.inspect_rc, self.calls = ps_text, inspect_rc, []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        if 'ps' in cmd:
            return types.SimpleNamespace(returncode=0, stdout=self.ps_text, stderr='')
        if 'inspect' in cmd:
            return types.SimpleNamespace(returncode=self.inspect_rc, stdout='', stderr='No such object')
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    def rms(self):
        return [c[3] for c in self.calls if 'rm' in c and '-f' in c]


class _Proc:
    def __init__(self, info):
        self.info = info


def _fake_process_iter(infos):
    def run(attrs=None):
        return [_Proc(i) for i in infos]
    return run


@pytest.fixture
def card_services(monkeypatch):
    monkeypatch.setattr(app, 'SERVICES', {
        'card_a': {'container_name': 'card_a_ctr', 'loader': 'strata',
                   'default_params': {'port': PORT, 'gpus': [0, 1]}},
        'card_b': {'container_name': 'card_b_ctr', 'loader': 'vllm',
                   'default_params': {'port': 8003, 'gpus': [0]}},
    })


def test_published_port_match_ignores_the_container_side_of_the_mapping(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(app.subprocess, 'run', fake)
    assert app._docker_containers_on_port(PORT) == {
        'strata_qwen3_8_flash_next_iq3_s': 'running', 'mgr_orphan_9f2': 'exited'}
    assert app._docker_containers_on_port(8899) == {'llm-manager-searxng': 'running'}
    assert app._docker_containers_on_port(59999) == {}


def test_docker_proxy_holders_names_a_root_listener_the_manager_cannot_see(monkeypatch):
    monkeypatch.setattr(app.psutil, 'process_iter', _fake_process_iter([PROXY_8080, PROXY_8899]))
    hits = app._docker_proxy_holders(PORT)
    assert hits == [{'pid': 7385, 'user': 'root', 'host_ip': '127.0.0.1', 'daemon_socket': True}]


def test_report_of_a_proxy_with_no_container_behind_it_says_restart_docker(monkeypatch):
    monkeypatch.setattr(app.subprocess, 'run', FakeDocker(ps_text=''))
    monkeypatch.setattr(app.psutil, 'process_iter', _fake_process_iter([PROXY_8080]))
    rep = app._port_holder_report(PORT)
    assert 'docker-proxy pid 7385 (root) on 127.0.0.1:8080' in rep['text']
    assert 'systemctl restart docker' in rep['advice']


def test_report_of_a_container_names_it_and_how_to_clear_it(monkeypatch, card_services):
    monkeypatch.setattr(app.subprocess, 'run', FakeDocker(
        ps_text='card_a_ctr|running|127.0.0.1:8080->8080/tcp\n'
                'mgr_orphan_9f2|exited|0.0.0.0:8080->8080/tcp\n'))
    monkeypatch.setattr(app.psutil, 'process_iter', _fake_process_iter([]))
    rep = app._port_holder_report(PORT)
    assert "container 'mgr_orphan_9f2' [exited, no card (leftover)]" in rep['text']
    assert "container 'card_a_ctr' [running, card card_a]" in rep['text']
    assert 'stop the card that owns it first' in rep['advice']


def test_report_when_only_a_root_socket_is_visible_gives_the_ss_command(monkeypatch):
    monkeypatch.setattr(app.subprocess, 'run', FakeDocker(ps_text=''))
    monkeypatch.setattr(app.psutil, 'process_iter', _fake_process_iter([]))
    monkeypatch.setattr(app, '_port_holder_pids', lambda port: set())
    rep = app._port_holder_report(PORT)
    assert rep['holders'] == []
    assert "sudo ss -ltnp '( sport = :8080 )'" in rep['advice']


def test_stale_clear_removes_an_untracked_leftover_then_starts(monkeypatch, card_services):
    """The 2026-12-19 shape: this card has no container, a leftover does.

    It used to return False (→ 409 forever, reboot required). Now the leftover
    is force-cleared and the port wait runs, so Start proceeds.
    """
    fake = FakeDocker()
    monkeypatch.setattr(app.subprocess, 'run', fake)
    monkeypatch.setattr(app, '_port_in_use', lambda port: False)
    assert app._clear_stale_container(app.SERVICES['card_a'], PORT, 'card_a') is True
    assert 'mgr_orphan_9f2' in fake.rms()


def test_stale_clear_never_touches_another_cards_container(monkeypatch, card_services):
    fake = FakeDocker(ps_text='card_b_ctr|running|127.0.0.1:8080->8080/tcp\n')
    monkeypatch.setattr(app.subprocess, 'run', fake)
    monkeypatch.setattr(app, '_port_in_use', lambda port: True)
    assert app._clear_stale_container(app.SERVICES['card_a'], PORT, 'card_a') is False
    assert fake.rms() == []


def test_purge_removes_stopped_containers_and_reports_ports_it_could_not_free(monkeypatch, card_services):
    fake = FakeDocker()
    monkeypatch.setattr(app.subprocess, 'run', fake)
    monkeypatch.setattr(app, '_port_in_use', lambda port: port == PORT)
    # No host process scan: a non-dry purge would SIGKILL whatever matches the
    # cards' patterns on the machine running the tests.
    monkeypatch.setattr(app, '_proc_snapshot', lambda: [])
    monkeypatch.setattr(app, '_purge_keep_pids', lambda: set())
    monkeypatch.setattr(app, '_port_holder_report',
                        lambda port: {'holders': [], 'advice': '',
                                      'text': 'held by docker-proxy pid 7385 (root) — restart docker'})
    out = app._purge_strays()
    assert sorted(out['containers']) == ['card_a_ctr', 'card_b_ctr']
    assert set(fake.rms()) >= {'card_a_ctr', 'card_b_ctr'}  # stop alone leaves the allocation
    assert out['ports_still_held'] == {str(PORT): 'held by docker-proxy pid 7385 (root) — restart docker'}
    assert all(k['dry'] for k in app._purge_strays(dry_run=True)['killed'])
    assert app._purge_strays(dry_run=True)['ports_still_held'] == {}
