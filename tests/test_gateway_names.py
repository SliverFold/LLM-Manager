"""Readable model names at the gateway — and the metadata that has to travel
with them.

The route names LiteLLM publishes used to be only `svc-<card key>`, which is
accurate and unreadable: 'svc-strata_qwen3_8_flash_next_iq3_s' is what a friend
types into a chat client, and the quant, the file and the port stay behind on my
machine. The card is now published under a second, readable name derived from its
own model string (so the quant token survives), while `svc-<key>` stays for every
key and Hermes profile already spelling it. These tests pin the three things that
make that safe: the alias never shadows another route, it points at the SAME
engine, and the metadata is still legible where a person reads it.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as appmod


def _stack(monkeypatch, services=None, ports_up=(8000,), cloud=None):
    services = services if services is not None else {
        'k1': {'port': 8000, 'default_params': {'port': 8000},
               'model': 'Qwen3.8-Flash-Next IQ3_S', 'name': 'Qwen3.8 (Strata)',
               'loader': 'strata', 'api_key': 'card-key'},
    }
    monkeypatch.setattr(appmod, 'SERVICES', services)
    up = {int(p) for p in ports_up}
    monkeypatch.setattr(appmod.installer, '_port_listening',
                        lambda port, ttl=0: int(port) in up)
    monkeypatch.setattr(appmod, '_port_listening', lambda port, ttl=30: int(port) in up)
    # A llama.cpp-style engine answers /v1/models with the FILE it loaded — that
    # is the metadata worth keeping, so the fake answers the way that engine does.
    monkeypatch.setattr(appmod, '_litellm_served_models',
                        lambda port, api_key='': ['qwen3.8-27b-iq3_xxs.gguf'])
    monkeypatch.setattr(appmod, '_cloud_load', lambda: dict(cloud or {}))
    return services


def test_slug_keeps_the_quant_token_it_is_supposed_to_show():
    assert appmod._gateway_slug('Qwen3.8-Flash-Next IQ3_S') == 'qwen3.8-flash-next-iq3_s'
    assert appmod._gateway_slug('main') == 'main'
    assert appmod._gateway_slug('DeepSeek R1!!') == 'deepseek-r1'
    assert appmod._gateway_slug('  ///  ') == ''
    assert len(appmod._gateway_slug('x' * 200)) == 48


def test_running_card_is_published_under_both_names_pointing_at_one_engine(monkeypatch):
    _stack(monkeypatch)
    local, cloud, meta = appmod._litellm_router_config()
    names = [e['model_name'] for e in local]
    assert names == ['svc-k1', 'qwen3.8-flash-next-iq3_s']
    by_name = {e['model_name']: e['litellm_params'] for e in local}
    # The whole point: a shorter name, never a different target.
    assert by_name['qwen3.8-flash-next-iq3_s'] == by_name['svc-k1']
    assert by_name['svc-k1']['api_base'] == 'http://127.0.0.1:8000/v1'
    assert meta['qwen3.8-flash-next-iq3_s']['alias_of'] == 'svc-k1'
    assert meta['svc-k1']['internal'] is True


def test_a_cards_own_gateway_name_wins_over_the_derived_one(monkeypatch):
    _stack(monkeypatch, services={'k1': {
        'port': 8000, 'default_params': {'port': 8000}, 'model': 'Qwen3.8 IQ3_S',
        'gateway_name': 'main'}})
    local, _, meta = appmod._litellm_router_config()
    names = [e['model_name'] for e in local]
    assert names == ['svc-k1', 'main']
    assert meta['main']['model'] == 'Qwen3.8 IQ3_S'  # the quant stays documented


def test_two_cards_that_would_share_a_name_do_not_split_traffic(monkeypatch):
    """LiteLLM treats duplicate model_name entries as a load-balancing pair, so a
    colliding alias must be dropped rather than silently sending half of someone's
    chat to the other card."""
    _stack(monkeypatch, services={
        'k1': {'port': 8000, 'default_params': {'port': 8000}, 'model': 'Same Model IQ3'},
        'k2': {'port': 8001, 'default_params': {'port': 8001}, 'model': 'Same Model IQ3'},
    }, ports_up=(8000, 8001))
    local, _, meta = appmod._litellm_router_config()
    names = [e['model_name'] for e in local]
    assert names == ['svc-k1', 'same-model-iq3', 'svc-k2']
    assert 'same-model-iq3' not in {k for k, m in meta.items() if m.get('card') == 'k2'}


def test_alias_never_shadows_a_cloud_route(monkeypatch):
    """`cloud-<id>` is a route name, so a hand-typed name in that shape must be
    dropped by the collision rule rather than published next to it."""
    _stack(monkeypatch, services={'k1': {'port': 8000, 'default_params': {'port': 8000},
                                         'gateway_name': 'cloud-e1'}},
           cloud={'e1': {'name': 'anthropic', 'model': 'claude-x',
                         'base_url': 'https://api.anthropic.com/v1', 'api_key': 'sk'}})
    local, cloud, _ = appmod._litellm_router_config()
    assert [e['model_name'] for e in local] == ['svc-k1']
    assert [c['model_name'] for c in cloud] == ['cloud-e1']


def test_legend_names_the_model_the_file_and_the_port(monkeypatch):
    _stack(monkeypatch)
    note = appmod._model_legend_for(['qwen3.8-flash-next-iq3_s'])
    assert 'Qwen3.8-Flash-Next IQ3_S' in note          # quant still legible
    assert 'qwen3.8-27b-iq3_xxs.gguf' in note          # the file, from the engine
    assert 'port 8000' in note
    assert '\n' not in note                            # it lands in a # comment


def test_legend_star_lists_the_public_names_only(monkeypatch):
    _stack(monkeypatch)
    note = appmod._model_legend_for(['*'])
    assert 'qwen3.8-flash-next-iq3_s = ' in note
    assert 'svc-k1' not in note  # '*' means what a person may actually call


def test_friend_script_ships_the_legend_next_to_the_name_it_bakes(monkeypatch):
    """The script is the copy that leaves the machine, so the readable name has
    to arrive with the quant and the file, not instead of them."""
    _stack(monkeypatch)
    f = {'name': 'F', 'litellm_key': 'sk-f', 'secret': 'vk', 'viking_user': 'friend',
         'models': ['qwen3.8-flash-next-iq3_s']}
    bash = appmod._friend_script_text(f, 'host', 'linux')
    ps = appmod._friend_script_text(f, 'host', 'windows')
    for out in (bash, ps):
        assert '__MODEL_NOTE__' not in out
        assert 'Qwen3.8-Flash-Next IQ3_S' in out
        assert 'qwen3.8-27b-iq3_xxs.gguf' in out
    assert 'export FM_MODEL_NAME="qwen3.8-flash-next-iq3_s"' in bash
    assert "$ModelName  = 'qwen3.8-flash-next-iq3_s'" in ps


def test_rename_endpoint_is_additive_and_refuses_a_taken_name(tmp_path, monkeypatch):
    services = _stack(monkeypatch)
    monkeypatch.setattr(appmod, 'CONFIG_FILE', tmp_path / 'services.json')
    monkeypatch.setattr(appmod, '_litellm_routes_may_have_changed',
                        lambda reason='': (False, 'suppressed for the test'))
    c = appmod.app.test_client()

    j = c.post('/api/gateway/name', json={'card': 'k1', 'name': 'main'}).get_json()
    assert j['success'] and j['name'] == 'main' and j['internal'] == 'svc-k1'
    assert services['k1']['gateway_name'] == 'main'  # written to the card
    import json
    assert json.loads((tmp_path / 'services.json').read_text())['k1']['gateway_name'] == 'main'

    # Reserved prefixes would collide with the internal naming scheme.
    bad = c.post('/api/gateway/name', json={'card': 'k1', 'name': 'svc-k2'})
    assert bad.status_code == 400 and 'reserved' in bad.get_json()['message']

    # Another card's route is spoken for.
    services['k2'] = {'port': 8001, 'default_params': {'port': 8001}, 'model': 'Other'}
    taken = c.post('/api/gateway/name', json={'card': 'k1', 'name': 'other'})
    assert taken.status_code == 409 and 'already a route' in taken.get_json()['message']

    # Clearing returns the card to the derived name.
    j = c.post('/api/gateway/name', json={'card': 'k1', 'name': ''}).get_json()
    assert j['success'] and 'gateway_name' not in services['k1']
    assert j['derived'] == 'qwen3.8-flash-next-iq3_s'

    missing = c.post('/api/gateway/name', json={'card': 'nope', 'name': 'x'})
    assert missing.status_code == 404


def test_rename_reports_the_real_bounce_verdict(tmp_path, monkeypatch):
    """The endpoint unpacks `_litellm_routes_may_have_changed`'s return value, so
    a helper that falls off the end and answers None makes EVERY rename a
    `TypeError: cannot unpack non-iterable NoneType object` — 500, with the name
    already written to the card. The test above hides it behind a stubbed helper,
    so this one keeps the production helper and stills only the sync BODY.
    """
    services = _stack(monkeypatch)
    monkeypatch.setattr(appmod, 'CONFIG_FILE', tmp_path / 'services.json')
    monkeypatch.setattr(appmod, '_litellm_sync_routes', lambda reason='': ('skip', 'test'))
    monkeypatch.setattr(appmod, '_gateway_keepalive', lambda reason='': None)
    monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 0.0)
    appmod._LITELLM_SYNC['pending'] = False
    c = appmod.app.test_client()

    j = c.post('/api/gateway/name', json={'card': 'k1', 'name': 'main'}).get_json()
    assert j and j['success'] and j['name'] == 'main', j
    assert j['bounce'] is True, j
    assert j['bounce_reason'] == 'gateway name for k1', j
    assert services['k1']['gateway_name'] == 'main'  # the write happened first


def test_the_bell_collapses_a_burst_into_one_sync(monkeypatch):
    """`(scheduled, reason)` is the caller's answer to 'will the table be
    re-read?': the first flip schedules, a second inside the debounce window
    folds into it instead of queueing a second sync."""
    monkeypatch.setattr(appmod, '_litellm_sync_routes', lambda reason='': ('skip', 'test'))
    monkeypatch.setattr(appmod, '_gateway_keepalive', lambda reason='': None)
    monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 60.0)
    appmod._LITELLM_SYNC['pending'] = False
    try:
        assert appmod._litellm_routes_may_have_changed('first') == (True, 'first')
        assert appmod._litellm_routes_may_have_changed('second') == (False, 'second')
    finally:
        appmod._LITELLM_SYNC['pending'] = False


def test_a_stale_sync_worker_cannot_release_a_newer_schedule(monkeypatch):
    """The debounce worker clears only ITS OWN schedule.

    A worker left over from an earlier flip can still be inside its debounce
    when a newer schedule starts — an earlier test's teardown releasing
    `pending`, or a real flip that raced one. If that worker is allowed to
    clear `pending`, the newer schedule's next flip queues a SECOND sync inside
    the window, which is exactly the burst the collapse exists to prevent, and
    the test above turns into a timing coin flip between shards."""
    import time
    monkeypatch.setattr(appmod, '_litellm_sync_routes', lambda reason='': ('skip', 'test'))
    monkeypatch.setattr(appmod, '_gateway_keepalive', lambda reason='': None)
    appmod._LITELLM_SYNC['pending'] = False
    try:
        monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 0.4)
        assert appmod._litellm_routes_may_have_changed('stale') == (True, 'stale')
        appmod._LITELLM_SYNC['pending'] = False     # what a teardown does
        monkeypatch.setattr(appmod, '_LITELLM_SYNC_DEBOUNCE_S', 60.0)
        assert appmod._litellm_routes_may_have_changed('fresh') == (True, 'fresh')
        time.sleep(0.6)                             # the stale worker wakes here
        assert appmod._litellm_routes_may_have_changed('folded') == (False, 'folded')
    finally:
        appmod._LITELLM_SYNC['pending'] = False


def _chat_models(monkeypatch, services=None, ports_up=(8000,), cloud=None):
    _stack(monkeypatch, services=services, ports_up=ports_up, cloud=cloud)
    import json
    return json.loads(appmod.app.test_client().get('/api/chat/models').get_data()), services


def test_chat_models_lists_one_row_per_card_with_its_metadata(monkeypatch):
    j, _ = _chat_models(monkeypatch)
    assert j['success'] and j['gateway']['base_url'].endswith('/v1')
    assert len(j['models']) == 1
    row = j['models'][0]
    # Readable name as the id, the internal name kept beside it, and the detail
    # that turns the name back into a machine: quant, file, port.
    assert row['id'] == 'qwen3.8-flash-next-iq3_s' and row['internal'] == 'svc-k1'
    assert row['model'] == 'Qwen3.8-Flash-Next IQ3_S'
    assert row['served'] == 'qwen3.8-27b-iq3_xxs.gguf'
    assert row['port'] == 8000 and row['loader'] == 'strata' and row['running'] is True
    assert j['stopped'] == []


def test_chat_models_shows_a_stopped_card_instead_of_hiding_it(monkeypatch):
    j, _ = _chat_models(monkeypatch, ports_up=())
    assert j['models'] == []
    assert [s['internal'] for s in j['stopped']] == ['svc-k1']
    assert j['stopped'][0]['running'] is False
    assert 'IQ3_S' in j['stopped'][0]['model']


def test_chat_models_keeps_both_cards_when_their_names_collide(monkeypatch):
    """The alias rule drops a colliding name, so the second card would vanish
    from the picker unless the internal row is allowed through."""
    j, _ = _chat_models(monkeypatch, services={
        'k1': {'port': 8000, 'default_params': {'port': 8000}, 'model': 'Same IQ3'},
        'k2': {'port': 8001, 'default_params': {'port': 8001}, 'model': 'Same IQ3'},
    }, ports_up=(8000, 8001))
    assert sorted(m['id'] for m in j['models']) == ['same-iq3', 'svc-k2']


def test_chat_models_never_leaks_a_key(monkeypatch):
    j, _ = _chat_models(monkeypatch, cloud={'e1': {'name': 'anthropic', 'model': 'claude-x',
                                                   'base_url': 'https://api.anthropic.com/v1',
                                                   'api_key': 'sk-ant-secret'}})
    ids = {m['id'] for m in j['models']}
    assert 'cloud-e1' in ids
    row = [m for m in j['models'] if m['id'] == 'cloud-e1'][0]
    assert row['kind'] == 'cloud' and row['model'] == 'claude-x'
    assert 'sk-ant-secret' not in str(j)  # card keys and cloud keys stay backend-side


def test_a_key_allows_both_names_of_a_card_however_it_was_asked(monkeypatch):
    """The allowlist and the typed name have to agree. Keys minted before readable
    names existed spell svc-<key> and the setup script now bakes the readable one,
    so a key must carry both or a working key starts answering 'model not
    allowed'."""
    _stack(monkeypatch)
    assert appmod._model_name_siblings(['svc-k1']) == ['qwen3.8-flash-next-iq3_s', 'svc-k1']
    assert appmod._model_name_siblings(['qwen3.8-flash-next-iq3_s']) == ['qwen3.8-flash-next-iq3_s', 'svc-k1']
    assert appmod._model_name_siblings(['*']) == ['*']
    assert appmod._model_name_siblings(['svc-nope']) == ['svc-nope']  # never invent one
