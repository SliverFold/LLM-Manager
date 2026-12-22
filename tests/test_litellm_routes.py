"""Gateway route freshness (the Model Access card's silent failure class).

The LiteLLM proxy reads its route table when it STARTS, and it will not add or
drop models on a live proxy without a database (POST /model/new answers "Set
`STORE_MODEL_IN_DB='True'`"), so applying a changed cast means restarting the
proxy. These tests pin both halves of that contract: a Start/Stop MUST reach a
running gateway (a dead svc-<key> route falls through to the cloud chain, and a
card started after the proxy has no route at all), and a gateway that is
already correct must NOT be bounced out from under the chats using it.
"""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as appmod

# Captured before any test stubs it (see _fake_stack): the rail keepalive is
# stubbed out everywhere by default so no test can launch a real proxy.
REAL_KEEPALIVE = appmod._gateway_keepalive


@pytest.fixture(autouse=True)
def _drain_route_threads():
    """No test here may leave a debounced refresh thread alive: it wakes after
    monkeypatch has undone the stubs and then mutates the next test's globals."""
    yield
    for th in list(threading.enumerate()):
        if th.name.startswith('litellm-routes'):
            th.join(10)


def _fake_stack(tmp_path, monkeypatch, services=None, ports_up=(8000,),
                cloud=None, gateway_up=True, friends=None, pairing=None):
    """Cards + gateway as pure state: no processes, no proxy, no HTTP."""
    services = services if services is not None else {
        'k1': {'port': 8000, 'default_params': {'port': 8000}, 'model': 'm-A',
               'api_key': 'card-key'},
    }
    monkeypatch.setattr(appmod, 'SERVICES', services)
    monkeypatch.setitem(appmod.installer.MEDIA_BACKENDS['litellm'], 'dir',
                        str(tmp_path / 'gw'))
    monkeypatch.setattr(appmod.installer, 'detect_media_backend',
                        lambda slug: {'installed': True})
    up = {int(p) for p in ports_up} | ({4000} if gateway_up else set())
    monkeypatch.setattr(appmod.installer, '_port_listening',
                        lambda port, ttl=0: int(port) in up)
    monkeypatch.setattr(appmod, '_port_listening', lambda port, ttl=30: int(port) in up)
    monkeypatch.setattr(appmod, '_litellm_served_models',
                        lambda port, api_key='': [])
    monkeypatch.setattr(appmod, '_cloud_load', lambda: dict(cloud or {}))
    monkeypatch.setattr(appmod, '_find_media_backend_pids', lambda slug: [4242])
    # Fresh sync memory per test (module globals, so replace + auto-restore).
    monkeypatch.setattr(appmod, '_LITELLM_SYNC', {'hash': '', 'at': 0.0, 'action': '',
                                                  'reason': '', 'pending': False})
    monkeypatch.setattr(appmod, '_LITELLM_SYNC_TABLE', {'local': [], 'cloud': []})

    bounces = []
    monkeypatch.setattr(appmod, '_litellm_bounce',
                        lambda reason='': (bounces.append(reason) or (True, 'ok')))
    # Shrink the debounce so the refresh thread this helper spawns finishes
    # INSIDE the test. Left running, it wakes after monkeypatch has undone the
    # stubs and hits the real sync + real keepalive — which in a full-suite run
    # polluted a later test's launch recorder and cooldown clock.
    monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 0.05)
    # The rail keepalive must never be able to launch a real proxy from a test:
    # the demand files (friends.json / pairing.json) are real host state, so pin
    # them and stub the keepalive itself. Tests that WANT the real keepalive
    # re-patch it away from this stub.
    pair = tmp_path / 'model-access-pairing.json'
    pair.write_text(json.dumps(pairing or {}), encoding='utf-8')
    monkeypatch.setattr(appmod, 'MA_PAIR_FILE', pair)
    monkeypatch.setattr(appmod, '_friends_load', lambda: list(friends or []))
    monkeypatch.setattr(appmod, '_GATEWAY_KEEP',
                        {'fails': 0, 'attempts': 0, 'last_try': 0.0,
                         'suppressed': False, 'reason': ''})
    monkeypatch.setattr(appmod, '_gateway_keepalive',
                        lambda reason='': ('stub', reason))
    return bounces


def test_first_sync_restarts_a_running_gateway(tmp_path, monkeypatch):
    _fake_stack(tmp_path, monkeypatch)
    action, info = appmod._litellm_sync_routes('service start: k1')
    assert action == 'restarted'
    cfg = (tmp_path / 'gw' / 'config.yaml').read_text()
    assert 'svc-k1' in cfg and 'http://127.0.0.1:8000/v1' in cfg


def test_second_sync_does_not_bounce_a_working_gateway(tmp_path, monkeypatch):
    bounces = _fake_stack(tmp_path, monkeypatch)
    assert appmod._litellm_sync_routes('start')[0] == 'restarted'
    # Nothing about the cast changed: a second Start/Stop must NOT restart a
    # proxy that is already routing correctly — chats are using it.
    for _ in range(3):
        assert appmod._litellm_sync_routes('stop')[0] == 'unchanged'
    assert len(bounces) == 1
    assert appmod._LITELLM_SYNC['action'] == 'unchanged'


def test_changed_port_bounces_once_more(tmp_path, monkeypatch):
    bounces = _fake_stack(tmp_path, monkeypatch)
    appmod._litellm_sync_routes('start')
    # Same card, new port, and that port is the one actually answering.
    monkeypatch.setattr(appmod, 'SERVICES', {
        'k1': {'port': 8001, 'default_params': {'port': 8001}, 'model': 'm-A',
               'api_key': 'card-key'}})
    monkeypatch.setattr(appmod.installer, '_port_listening',
                        lambda port, ttl=0: int(port) in {8001, 4000})
    action, _ = appmod._litellm_sync_routes('service start: k1')
    assert action == 'restarted' and len(bounces) == 2
    cfg = (tmp_path / 'gw' / 'config.yaml').read_text()
    assert 'http://127.0.0.1:8001/v1' in cfg and '8000' not in cfg


def test_manager_restart_adopts_the_config_on_disk(tmp_path, monkeypatch):
    """A backend restart forgets the remembered hash, but the file on disk IS
    what the running proxy loaded — re-bouncing then would be a self-inflicted
    outage on every backend restart."""
    bounces = _fake_stack(tmp_path, monkeypatch)
    summary, err = appmod._litellm_write_router(tmp_path / 'gw')
    assert err is None
    monkeypatch.setattr(appmod, '_LITELLM_SYNC', {'hash': '', 'at': 0.0, 'action': '',
                                                  'reason': '', 'pending': False})
    action, _ = appmod._litellm_sync_routes('boot')
    assert action == 'unchanged'
    assert not bounces


def test_gateway_down_writes_without_bouncing(tmp_path, monkeypatch):
    bounces = _fake_stack(tmp_path, monkeypatch, gateway_up=False)
    action, info = appmod._litellm_sync_routes('service start: k1')
    assert action == 'written' and not bounces
    assert (tmp_path / 'gw' / 'config.yaml').exists()
    assert info['local'] == ['svc-k1', 'm-a']  # internal name + readable alias


def test_stopped_cast_leaves_the_route_table(tmp_path, monkeypatch):
    """A Stop must take the route away: a svc-<key> whose api_base is dead does
    not just error, it trips the cloud fallback chain and spends quota."""
    _fake_stack(tmp_path, monkeypatch, gateway_up=True)
    appmod._litellm_sync_routes('start')
    # Card stopped (port no longer answering) but a cloud endpoint saved, so a
    # cloud-only table is still valid.
    _fake_stack(tmp_path, monkeypatch, ports_up=(), gateway_up=True,
                cloud={'e1': {'name': 'anthropic', 'model': 'claude-x',
                              'base_url': 'https://api.anthropic.com/v1',
                              'api_key': 'sk-ant'}})
    action, info = appmod._litellm_sync_routes('service stop: k1')
    assert action == 'restarted' and info['local'] == [] and info['cloud']
    cfg = (tmp_path / 'gw' / 'config.yaml').read_text()
    assert 'svc-k1' not in cfg and 'cloud-e1' in cfg


def test_nothing_to_route_leaves_the_gateway_alone(tmp_path, monkeypatch):
    bounces = _fake_stack(tmp_path, monkeypatch, ports_up=(), gateway_up=True)
    action, info = appmod._litellm_sync_routes('service stop: k1')
    assert action == 'skip' and 'Nothing to route' in info
    assert not bounces  # a proxy with no models cannot start; don't kill it


def test_bounce_failure_is_an_alert_not_a_silent_thread(tmp_path, monkeypatch):
    """The failure mode that matters: routes changed, the proxy refused to
    restart, so what it serves is NOT the cast. Someone has to be told."""
    _fake_stack(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, '_litellm_bounce',
                        lambda reason='': (False, 'ignored SIGTERM and SIGKILL'))
    issues = []
    monkeypatch.setattr(appmod, 'log_issue',
                        lambda *a, **k: issues.append((a, k)))
    action, info = appmod._litellm_sync_routes('service stop: k1')
    assert action == 'skip' and 'SIGTERM' in info
    assert any('litellm-routes' in str(i) for i in issues)
    assert appmod._LITELLM_SYNC['action'] == 'stale'


def test_debounce_collapses_a_burst(tmp_path, monkeypatch):
    """Stop->Start (or a watchdog restart storm) must produce ONE sync, and the
    work must never sit on a card's request path."""
    _fake_stack(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 0.05)
    calls = []
    monkeypatch.setattr(appmod, '_litellm_sync_routes',
                        lambda reason='': (calls.append(reason), ('unchanged', {}))[1])
    for _ in range(6):
        appmod._litellm_routes_may_have_changed('flip')
    deadline = time.time() + 3
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.15)
    assert len(calls) == 1
    # The debounce flag must clear, or the NEXT real change would be lost.
    assert appmod._LITELLM_SYNC['pending'] is False


def test_status_exposes_the_route_state_without_keys(tmp_path, monkeypatch):
    """The card needs to know what the gateway is actually routing (and whether
    a refresh failed) — without the generated config's api keys escaping."""
    _fake_stack(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    monkeypatch.setattr(appmod, '_litellm_admin_api', lambda *a, **k: ({'keys': []}, ''))
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: {
        'installed': False, 'serve_possible': False, 'serve': []})
    appmod._litellm_sync_routes('service start: k1')
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    sync = j['route_sync']
    # names only — the legend (and the generated keys) stay out of this
    assert sync['local'] == ['svc-k1', 'm-a'] and sync['stale'] is False
    assert sync['action'] in ('restarted', 'written')
    assert 'card-key' not in json.dumps(j)


def test_boot_profile_sweep_touches_existing_profiles_only(tmp_path, monkeypatch):
    """Chat profiles go stale while the Manager is down; the sweep re-points the
    ones that exist and never invents or repairs the rest. The profile name is
    the real derived one (a vllm_<model> card -> vllm-<model-slug>)."""
    services = {
        'vllm_m_a': {'port': 8000, 'loader': 'vllm', 'model': 'm A', 'api_key': 'card-key'},
        'vllm_m_b': {'port': 8001, 'loader': 'vllm', 'model': 'm B'},   # no profile yet
        'vllm_m_c': {'port': 0, 'loader': 'vllm', 'model': 'm C', 'api_key': 'x'},
        'big': {'port': 8002},  # maps to '' = the user's own default profile
    }
    monkeypatch.setattr(appmod, 'SERVICES', services)
    monkeypatch.setattr(appmod, '_service_api_port', lambda k, s: int(s.get('port') or 0))
    monkeypatch.setattr(appmod, '_hermes_env', lambda: {})
    (tmp_path / 'vllm-m-a').mkdir()
    (tmp_path / 'vllm-m-a' / 'config.yaml').write_text('model:\n  base_url: old\n')
    (tmp_path / 'vllm-m-c').mkdir()
    (tmp_path / 'vllm-m-c' / 'config.yaml').write_text('model: {}\n')
    applied, envs = [], []
    monkeypatch.setattr(appmod, '_apply_profile_settings',
                        lambda profile, pdir, settings, env: applied.append(
                            (profile, dict(settings))))
    monkeypatch.setattr(appmod, '_write_profile_env',
                        lambda pdir, name, value: envs.append((pdir.name, name, value)))
    appmod._hermes_profiles_boot_check(profiles_root=tmp_path)
    assert [p for p, _ in applied] == ['vllm-m-a']
    settings = dict(applied[0][1])
    assert settings['model.base_url'] == 'http://127.0.0.1:8000/v1'
    assert settings['model.api_key'] == 'card-key'
    assert envs == [('vllm-m-a', 'HERMES_MODEL_API_KEY', 'card-key')]
    assert not (tmp_path / 'vllm-m-b').exists()  # never created a profile


def test_boot_profile_sweep_survives_one_bad_card(tmp_path, monkeypatch):
    """One broken card must not end the sweep for the rest."""
    monkeypatch.setattr(appmod, 'SERVICES', {
        'vllm_bad': {'port': 8000, 'loader': 'vllm', 'model': 'bad'},
        'vllm_good': {'port': 8001, 'loader': 'vllm', 'model': 'good'},
    })
    for name in ('vllm-bad', 'vllm-good'):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'config.yaml').write_text('model: {}\n')
    monkeypatch.setattr(appmod, '_service_api_port', lambda k, s: int(s.get('port') or 0))
    monkeypatch.setattr(appmod, '_hermes_env', lambda: {})
    monkeypatch.setattr(appmod, '_write_profile_env', lambda *a: None)
    issues = []
    monkeypatch.setattr(appmod, 'log_issue', lambda *a, **k: issues.append(a))

    def _apply(profile, pdir, settings, env):
        if profile == 'vllm-bad':
            raise RuntimeError('hermes config set exploded')
    monkeypatch.setattr(appmod, '_apply_profile_settings', _apply)
    appmod._hermes_profiles_boot_check(profiles_root=tmp_path)
    assert any('vllm-bad' in str(i) for i in issues)


def test_gateway_profile_refresh_repoints_only_the_unambiguous_case(tmp_path, monkeypatch):
    """A gw_<card> chat profile names its model literally, so when the gateway
    stops publishing that name the chat cannot start at all — not a stale label.
    The refresh repairs the case that has exactly one answer (the profile is named
    after a card that has a route) and reports the case that has none, instead of
    picking a model for someone."""
    _fake_stack(tmp_path, monkeypatch)  # card k1 is running -> svc-k1 is published
    root = tmp_path / 'profiles'
    (root / 'gw_k1').mkdir(parents=True)
    (root / 'gw_k1' / 'config.yaml').write_text('model:\n  default: svc-old-name\n')
    (root / 'gw_gone').mkdir(parents=True)
    (root / 'gw_gone' / 'config.yaml').write_text('model:\n  default: svc-gone\n')
    (root / 'vllm-m-a').mkdir()
    (root / 'vllm-m-a' / 'config.yaml').write_text('model:\n  default: m-A\n')
    applied = []
    monkeypatch.setattr(appmod, '_apply_profile_settings',
                        lambda profile, pdir, settings, env, force=False:
                        applied.append((profile, dict(settings))))
    monkeypatch.setattr(appmod, '_hermes_env', lambda: {})
    monkeypatch.setattr(appmod, '_GATEWAY_PROFILE_WARNED', set())
    issues = []
    monkeypatch.setattr(appmod, 'log_issue', lambda *a, **k: issues.append(a))

    fixed = appmod._gateway_profile_routes_refresh(profiles_root=root, reason='test')
    assert fixed == ['gw_k1']
    assert applied == [('gw_k1', {'model.default': 'svc-k1'})]
    assert len(issues) == 1 and 'svc-gone' in issues[0][1]
    assert not (root / 'vllm-m-a' / 'config.yaml').read_text().startswith('gw')  # untouched

    # A permanently orphaned profile alerts once, not on every route bounce.
    appmod._gateway_profile_routes_refresh(profiles_root=root, reason='test again')
    assert len(issues) == 1


def test_gateway_profile_refresh_is_quiet_while_nothing_routes(tmp_path, monkeypatch):
    """An empty route table proves nothing: an engine restart mid-boot must not
    rewrite every gateway profile or spam the alert bell."""
    _fake_stack(tmp_path, monkeypatch, ports_up=(), cloud={})
    root = tmp_path / 'profiles'
    (root / 'gw_k1').mkdir(parents=True)
    (root / 'gw_k1' / 'config.yaml').write_text('model:\n  default: svc-k1\n')
    applied, issues = [], []
    monkeypatch.setattr(appmod, '_apply_profile_settings',
                        lambda *a, **k: applied.append(a))
    monkeypatch.setattr(appmod, 'log_issue', lambda *a, **k: issues.append(a))
    assert appmod._gateway_profile_routes_refresh(profiles_root=root, reason='boot') == []
    assert not applied and not issues


# --- rail keepalive: the gateway exists for OTHER people's chats -------------
# A solo box never notices whether :4000 is up, because every locally bound
# Hermes profile dials its engine port. A friend's Hermes or a paired phone has
# only the tailnet rail, so a reboot used to leave them a bare 502 while the
# dashboard looked perfectly healthy.

def _keep_stack(tmp_path, monkeypatch, gateway_up=False, friends=None, pairing=None):
    """Same fake cast, but with the real keepalive and a launch recorder."""
    _fake_stack(tmp_path, monkeypatch, gateway_up=gateway_up, friends=friends,
                pairing=pairing)
    launches = []
    monkeypatch.setattr(appmod, '_gateway_keepalive', REAL_KEEPALIVE)
    monkeypatch.setattr(appmod, '_litellm_ensure_running',
                        lambda: (launches.append('launch') or (True, 'started')))
    return launches


def test_no_demand_never_launches_the_proxy(tmp_path, monkeypatch):
    """A machine nobody else chats through keeps its ~800 MB."""
    launches = _keep_stack(tmp_path, monkeypatch)
    action, note = appmod._gateway_keepalive('watchdog')
    assert action == 'off' and launches == []
    assert appmod._gateway_demand() == (False, '')


def test_friend_or_paired_device_keeps_the_rail_up(tmp_path, monkeypatch):
    for kwargs in ({'friends': [{'alias': 'pal'}]},
                   {'pairing': {'x': {'alias': 'Pixel9a'}}}):
        launches = _keep_stack(tmp_path, monkeypatch, **kwargs)
        want, why = appmod._gateway_demand()
        assert want is True and why
        action, note = appmod._gateway_keepalive('boot')
        assert action == 'started' and launches == ['launch']
        assert why in note


def test_running_gateway_is_left_alone(tmp_path, monkeypatch):
    launches = _keep_stack(tmp_path, monkeypatch, gateway_up=True,
                           friends=[{'alias': 'pal'}])
    assert appmod._gateway_keepalive('watchdog')[0] == 'up'
    assert launches == []


def test_cooldown_stops_a_launch_loop(tmp_path, monkeypatch):
    """A proxy that will not come up must not be relaunched every tick."""
    launches = _keep_stack(tmp_path, monkeypatch, friends=[{'alias': 'pal'}])
    monkeypatch.setattr(appmod, '_litellm_ensure_running',
                        lambda: (launches.append('launch') or (False, 'boom')))
    issues = []
    monkeypatch.setattr(appmod, 'log_issue', lambda *a, **k: issues.append(a))
    assert appmod._gateway_keepalive('watchdog')[0] == 'failed'
    for _ in range(5):
        assert appmod._gateway_keepalive('watchdog')[0] == 'cooldown'
    assert launches == ['launch'] and len(issues) == 1
    assert 'model rail is down' in str(issues[0])


def test_manual_stop_is_not_fought(tmp_path, monkeypatch):
    """Stop means stop for the rest of the session — the watchdog re-arms it at
    the next boot, it does not wrestle the operator for the port."""
    _keep_stack(tmp_path, monkeypatch, friends=[{'alias': 'pal'}])
    appmod._GATEWAY_KEEP['suppressed'] = True
    assert appmod._gateway_keepalive('watchdog')[0] == 'suppressed'
    assert appmod._gateway_keepalive_view()['suppressed'] is True


def test_backend_stop_endpoint_suppresses_the_rail(tmp_path, monkeypatch):
    """The wire that makes the above true from the UI's Stop button."""
    _fake_stack(tmp_path, monkeypatch, gateway_up=False)
    killed = []
    monkeypatch.setattr(appmod.os, 'kill',
                        lambda pid, sig: killed.append((pid, sig)))
    assert appmod._GATEWAY_KEEP['suppressed'] is False
    j = appmod.app.test_client().post('/api/media/backend/stop',
                                      json={'slug': 'litellm'}).get_json()
    assert j['success'] and appmod._GATEWAY_KEEP['suppressed'] is True
    assert killed, 'the Stop must actually TERM the proxy'
    # Another backend's Stop must not silence the model rail.
    appmod._GATEWAY_KEEP['suppressed'] = False
    appmod.app.test_client().post('/api/media/backend/stop', json={'slug': 'invokeai'})
    assert appmod._GATEWAY_KEEP['suppressed'] is False


def test_status_explains_the_rail_decision(tmp_path, monkeypatch):
    """'Do I even need the gateway?' has to be answerable from the card."""
    _fake_stack(tmp_path, monkeypatch, gateway_up=True, friends=[{'alias': 'pal'}])
    monkeypatch.setattr(appmod, '_ma_db_state', lambda: (False, False))
    monkeypatch.setattr(appmod, '_litellm_admin_api', lambda *a, **k: ({'keys': []}, ''))
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: {
        'installed': False, 'serve_possible': False, 'serve': []})
    j = appmod.app.test_client().get('/api/model-access/status').get_json()
    ka = j['keepalive']
    assert ka['demand'] is True and ka['reason'] == '1 friend'
    assert ka['listening'] is True and ka['suppressed'] is False
