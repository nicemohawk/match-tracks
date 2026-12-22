"""Hotfix: no built-in admin key; prod reads API_TOKENS from env JSON and fails closed."""

import os
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _import_app(env):
    full_env = {key: value for key, value in os.environ.items()
                if key not in ('ENV', 'API_TOKENS', 'MONGO_URL')}
    full_env.update(env)
    full_env['PYTHONPATH'] = REPO_ROOT
    return subprocess.run(
        [sys.executable, '-c',
         'import match_tracks, json; print(json.dumps(sorted(match_tracks.app.config["API_TOKENS"])))'],
        cwd=REPO_ROOT, env=full_env, capture_output=True, text=True)


def test_prod_without_api_tokens_refuses_to_start():
    result = _import_app({'ENV': 'prod', 'MONGO_URL': 'mongodb://127.0.0.1:1/matchdb'})
    assert result.returncode != 0
    assert 'ENV=prod requires API_TOKENS' in result.stderr


def test_prod_reads_api_tokens_from_env_json():
    result = _import_app({'ENV': 'prod', 'MONGO_URL': 'mongodb://127.0.0.1:1/matchdb',
                          'API_TOKENS': '{"new-operator-key": "operator"}'})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == '["new-operator-key"]'


def test_malformed_api_tokens_fails_boot():
    result = _import_app({'ENV': 'prod', 'MONGO_URL': 'mongodb://127.0.0.1:1/matchdb',
                          'API_TOKENS': 'not-json'})
    assert result.returncode != 0


def test_legacy_default_key_is_not_accepted(app, client):
    app.config['API_TOKENS'] = {'new-operator-key': 'operator'}
    assert client.post('/devices/', json={},
                       headers={'Authorization': 'APIKey hi-bob'}).status_code == 426
    # The configured key authenticates (the empty body is then rejected, not 401).
    assert client.post('/devices/', json={},
                       headers={'Authorization': 'APIKey new-operator-key'}).status_code != 401


def test_no_api_tokens_configured_accepts_no_admin_key(app, client):
    app.config.pop('API_TOKENS', None)
    assert client.post('/devices/', json={},
                       headers={'Authorization': 'APIKey hi-bob'}).status_code == 426


def test_an_unaccepted_key_gets_426_on_every_authenticated_route(app, client):
    """Installed apps read 401 as "removed from the team"; the key's value never shows."""
    app.config['API_TOKENS'] = {'new-operator-key': 'operator'}
    device = '11111111-1111-4111-8111-111111111111'
    routes = [('get', '/teams/T/stats'), ('get', '/teams/T/live'), ('get', '/teams/T/events'),
              ('get', '/teams/T/formation'), ('get', '/matches/m/comments'),
              ('post', f'/devices/{device}/sessions'), ('post', f'/devices/{device}/fields'),
              ('post', f'/devices/{device}/live'), ('post', f'/devices/{device}/teams'),
              ('delete', f'/devices/{device}/teams/T'), ('delete', f'/devices/{device}')]
    for method, path in routes:
        answers = set()
        for key in ('an-old-key', 'nonsense'):
            response = getattr(client, method)(path, headers={'Authorization': f'APIKey {key}',
                                                              'X-Device-ID': device})
            answers.add((response.status_code, response.data))
        assert answers == {(426, b'{"reason":"upgrade_required"}\n')}, path
        assert getattr(client, method)(path).status_code == 401, path


def test_an_accepted_key_is_unaffected(app, client):
    app.config['API_TOKENS'] = {'new-operator-key': 'operator'}
    response = client.get('/teams/T/stats', headers={'Authorization': 'APIKey new-operator-key'})
    assert response.status_code not in (401, 426)
