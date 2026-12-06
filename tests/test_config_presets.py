"""Configuration persistence and API controls, using no exchange connection."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

import pytest

from trenddesk.configuration import default_config
from trenddesk.runtime import Runtime
from test_app import app_client, sign_in, HEADERS, NoNetworkClient


def test_live_defaults_and_original_research_are_distinct(app_client):
    from trenddesk.strategy import StrategyConfig
    client, runtime = app_client
    sign_in(client)
    cfg = client.get('/api/config').json()['config']
    assert cfg['maker_wait_seconds'] == 3600
    assert cfg['retry_enabled'] is True
    assert cfg['retry_interval_minutes'] == 15
    assert cfg['retry_direction_mode'] == 'cancel_on_change'
    assert cfg['stop_anchor_mode'] == 'eth_1m'
    assert cfg['hold_clock'] == 'fill_time'
    assert cfg['notional_cap'] == 20
    assert cfg['exit_order_mode'] == 'maker_then_market'
    assert cfg['exit_maker_wait_seconds'] == 900
    assert cfg['stop_order_mode'] == 'market'
    assert cfg['hold_minutes'] == StrategyConfig().hold_minutes == 4320
    assert 'retry_enabled' not in StrategyConfig().to_dict()
    assert runtime.execution['live_enabled'] is False


def test_saved_configs_roundtrip_never_apply_or_activate(app_client):
    client, runtime = app_client
    sign_in(client)
    before_config, before_execution = deepcopy(runtime.config), deepcopy(runtime.execution)
    cfg = default_config() | {'risk_fraction': .005, 'retry_interval_minutes': 30}
    created = client.post('/api/config-presets', json={'name': '  Conservative  ', 'config': cfg}, headers=HEADERS)
    assert created.status_code == 201
    preset = created.json()['preset']
    assert preset['name'] == 'Conservative' and preset['revision'] == 1
    assert preset['config'] == cfg
    assert client.get('/api/config-presets').json()['presets'] == [preset]
    assert runtime.config == before_config and runtime.execution == before_execution
    restarted = Runtime(runtime.settings, client=NoNetworkClient())
    try:
        assert restarted.store.config_presets() == [preset]
        assert restarted.config == before_config and restarted.execution == before_execution
    finally:
        restarted.store.close()
    applied = client.put('/api/config', json=cfg | {'expected_version': before_config['version']}, headers=HEADERS)
    assert applied.status_code == 200
    assert runtime.config['risk_fraction'] == .005
    assert runtime.execution['entries_paused'] is True and runtime.execution['live_enabled'] is False


def test_preset_revision_and_name_conflicts_do_not_overwrite(app_client):
    client, runtime = app_client
    sign_in(client)
    body = {'name': 'Maker', 'config': default_config()}
    preset = client.post('/api/config-presets', json=body, headers=HEADERS).json()['preset']
    assert client.post('/api/config-presets', json=body | {'name': ' maker '}, headers=HEADERS).status_code == 409
    url = '/api/config-presets/' + preset['id']
    update = body | {'name': 'Renamed', 'expected_revision': 1}
    result = client.put(url, json=update, headers=HEADERS)
    assert result.status_code == 200 and result.json()['preset']['revision'] == 2
    assert client.put(url, json=update | {'name': 'Stale'}, headers=HEADERS).status_code == 409
    assert client.request('DELETE', url, json={'expected_revision': 1}, headers=HEADERS).status_code == 409
    assert runtime.store.config_presets()[0]['name'] == 'Renamed'
    assert client.request('DELETE', url, json={'expected_revision': 2}, headers=HEADERS).status_code == 200
    assert runtime.store.config_presets() == []


def test_preset_mutations_require_auth_and_origin(app_client):
    client, runtime = app_client
    payload = {'name': 'Sample', 'config': default_config()}
    assert client.get('/api/config-presets').status_code == 401
    assert client.post('/api/config-presets', json=payload, headers=HEADERS).status_code == 401
    sign_in(client)
    assert client.post('/api/config-presets', json=payload).status_code == 403
    assert client.post('/api/config-presets', json=payload, headers=HEADERS | {'Origin': 'https://elsewhere.invalid'}).status_code == 403
    assert runtime.store.config_presets() == []


@pytest.mark.parametrize('changes', [
    {'maker_wait_seconds': 0}, {'maker_wait_seconds': 86401}, {'maker_wait_seconds': 60.5},
    {'retry_enabled': 'true'}, {'retry_interval_minutes': 7}, {'retry_direction_mode': 'random'},
    {'exit_order_mode': 'maker_forever'}, {'exit_maker_wait_seconds': 0}, {'exit_maker_wait_seconds': 3601},
    {'stop_anchor_mode': 'ticker'}, {'hold_clock': 'submission_time'},
    {'stop_order_mode': 'maker'}, {'live_enabled': True}, {'api_secret': 'not-allowed'},
    {'risk_fraction': True}, {'notional_cap': 21},
])
def test_invalid_presets_cannot_store_controls_credentials_or_unsafe_parameters(app_client, changes):
    client, runtime = app_client
    sign_in(client)
    response = client.post('/api/config-presets', json={'name': 'Invalid', 'config': default_config() | changes}, headers=HEADERS)
    assert response.status_code == 422
    assert runtime.store.config_presets() == []


@pytest.mark.parametrize('name', ['', '   ', 'x' * 81, 'line\nbreak', 'control\x00'])
def test_preset_name_validation(app_client, name):
    client, runtime = app_client
    sign_in(client)
    assert client.post('/api/config-presets', json={'name': name, 'config': default_config()}, headers=HEADERS).status_code in (409, 422)
    assert runtime.store.config_presets() == []


def test_only_one_concurrent_preset_update_wins(app_client):
    _, runtime = app_client
    preset = runtime.store.save_preset('Original', default_config())
    def update(name):
        try:
            return runtime.store.save_preset(name, default_config(), preset_id=preset['id'], expected_revision=1)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, ['Session A', 'Session B']))
    assert len([r for r in results if r is not None]) == 1
    assert runtime.store.config_presets()[0]['revision'] == 2


def test_config_change_freezes_open_position_exit_policy_and_clears_retry(app_client):
    client, runtime = app_client
    sign_in(client)
    position = {'exit_order_mode': 'market', 'exit_maker_wait_seconds': 60, 'deadline': 123456789}
    runtime.execution.update(position=deepcopy(position), retry={'signal_time': 1234}, live_enabled=False)
    response = client.put('/api/config', json={'expected_version': 1, 'exit_order_mode': 'maker_then_market',
                                             'exit_maker_wait_seconds': 900}, headers=HEADERS)
    assert response.status_code == 200
    assert runtime.execution['position'] == position
    assert runtime.execution['live_enabled'] is False
    assert runtime.execution.get('retry') is None


def test_old_stored_config_and_presets_keep_original_anchor_and_clock(app_client):
    import json
    client, runtime = app_client
    old = {k: v for k, v in default_config().items() if k not in ('stop_anchor_mode', 'hold_clock')}
    old['retry_direction_mode'] = 'latest'
    runtime.store.set('config', old | {'version': 7})
    with runtime.store.lock, runtime.store.db:
        runtime.store.db.execute('INSERT INTO config_presets VALUES(?,?,?,?,?,?,?)',
                                 ('legacy', 'Old snapshot', 'old snapshot', json.dumps(old), 1, 1, 1))
    restarted = Runtime(runtime.settings, client=NoNetworkClient())
    try:
        assert restarted.config['stop_anchor_mode'] == 'eth_4h'
        assert restarted.config['hold_clock'] == 'entry_minute'
        assert restarted.config['retry_direction_mode'] == 'latest'
        assert restarted.config['version'] == 7
        preset = restarted.store.config_presets()[0]
        assert preset['config']['stop_anchor_mode'] == 'eth_4h'
        assert preset['config']['hold_clock'] == 'entry_minute'
        assert preset['config']['retry_direction_mode'] == 'latest'
        assert preset['revision'] == 1
        assert not restarted.execution['live_enabled']
    finally:
        restarted.store.close()
