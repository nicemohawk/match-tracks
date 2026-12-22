"""App routes authenticate by X-Device-ID + X-Device-Secret alone.

Admin API keys belong to operator routes; legacy shared keys only stand in for
the secret while DEVICE_SECRET_DUAL_ACCEPT is on and never become admin.
"""

import uuid

import pytest

from match_tracks.models import DeviceSecret
from tests.conftest import STANDARD_DEVICE_ID

DEVICE = STANDARD_DEVICE_ID
OTHER_DEVICE = '33333333-3333-4333-8333-333333333333'
LEGACY_KEY = 'legacy-shared-key'


@pytest.fixture()
def legacy_headers(app):
    app.config['LEGACY_SHARED_API_KEYS'] = {LEGACY_KEY}
    return {'Authorization': f'APIKey {LEGACY_KEY}', 'X-Device-ID': DEVICE}


# --- secret authentication ------------------------------------------------------

def test_device_id_and_secret_without_authorization_header(bare_client, device_secret_headers):
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers=device_secret_headers(DEVICE))
    assert response.status_code == 200


def test_no_credentials_is_401_device_auth_required(bare_client):
    response = bare_client.get(f'/devices/{DEVICE}/teams')
    assert response.status_code == 401
    assert response.get_json() == {'reason': 'device_auth_required'}


def test_device_id_without_secret_is_401(bare_client):
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers={'X-Device-ID': DEVICE})
    assert response.status_code == 401
    assert response.get_json() == {'reason': 'device_auth_required'}


def test_wrong_secret_is_403_invalid(bare_client):
    response = bare_client.get(f'/devices/{DEVICE}/teams',
                               headers={'X-Device-ID': DEVICE, 'X-Device-Secret': 'nope'})
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'device_secret_invalid'}


def test_revoked_secret_is_403_revoked(bare_client, device_secret_headers, admin_headers):
    headers = device_secret_headers(DEVICE)
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=headers).status_code == 200
    assert bare_client.delete(f'/devices/{DEVICE}/secret', headers=admin_headers).status_code == 204
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers=headers)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'device_secret_revoked'}


def test_secret_of_another_device_does_not_authenticate(bare_client, device_secret_headers):
    headers = {**device_secret_headers(DEVICE), 'X-Device-ID': OTHER_DEVICE}
    response = bare_client.get(f'/devices/{OTHER_DEVICE}/teams', headers=headers)
    assert response.status_code == 403


def test_authenticated_device_cannot_act_for_another_path_device(bare_client, device_secret_headers):
    response = bare_client.get(f'/devices/{OTHER_DEVICE}/teams', headers=device_secret_headers(DEVICE))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_your_device'}


# --- admin keys are not device credentials -------------------------------------

APP_ROUTES = [
    ('get', f'/devices/{DEVICE}/teams'),
    ('post', f'/devices/{DEVICE}/teams'),
    ('get', f'/devices/{DEVICE}/sessions/'),
    ('post', f'/devices/{DEVICE}/sessions/'),
    ('get', f'/devices/{DEVICE}/matches'),
    ('get', f'/devices/{DEVICE}/export'),
    ('delete', f'/devices/{DEVICE}'),
    ('post', '/devices/'),
    ('post', '/teams'),
    ('get', '/teams/ANYCODE/stats'),
    ('get', '/teams/ANYCODE/live'),
    ('patch', '/teams/ANYCODE'),
    ('post', '/teams/ANYCODE/claim'),
    ('post', '/fields/seed-request'),
    ('get', '/teams/ANYCODE/events'),
    ('get', '/teams/ANYCODE/formation'),
    ('get', '/matches/some-match/comments'),
    ('delete', f'/devices/{DEVICE}/teams/ANYCODE'),
    ('post', f'/devices/{DEVICE}/fields/'),
    ('post', f'/devices/{DEVICE}/live'),
    ('get', f'/devices/{DEVICE}/blocks'),
    ('post', f'/devices/{DEVICE}/blocks'),
    ('post', f'/devices/{DEVICE}/reports'),
]


@pytest.mark.parametrize('method,path', APP_ROUTES)
def test_admin_key_alone_is_426_on_app_routes(bare_client, admin_headers, method, path):
    response = getattr(bare_client, method)(path, headers=admin_headers, json={})
    assert response.status_code == 426, path
    assert response.get_json() == {'reason': 'upgrade_required'}


def test_admin_key_with_valid_device_secret_acts_as_that_device(
        bare_client, admin_headers, device_secret_headers):
    headers = {**admin_headers, **device_secret_headers(DEVICE)}
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=headers).status_code == 200
    # ...and only as that device.
    assert bare_client.get(f'/devices/{OTHER_DEVICE}/teams', headers=headers).status_code == 403
    created = bare_client.post('/teams', json={'name': 'Hawks'}, headers=headers)
    assert created.status_code == 201
    from match_tracks.models import Team
    assert Team.objects(code=created.get_json()['team']['code']).first().owner_device_id == DEVICE


# --- legacy shared key (dual-accept window) ---------------------------------------

def test_legacy_key_with_device_id_accepted_when_dual_accept_on(app, bare_client, legacy_headers):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=legacy_headers).status_code == 200


def test_legacy_key_rejected_when_dual_accept_off(app, bare_client, legacy_headers):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = False
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers=legacy_headers)
    assert response.status_code == 426
    assert response.get_json() == {'reason': 'upgrade_required'}


def test_legacy_key_without_device_id_is_426(app, bare_client, legacy_headers):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    response = bare_client.get(f'/devices/{DEVICE}/teams',
                               headers={'Authorization': legacy_headers['Authorization']})
    assert response.status_code == 426


def test_unlisted_key_is_not_a_legacy_key(app, bare_client):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    response = bare_client.get(f'/devices/{DEVICE}/teams',
                               headers={'Authorization': 'APIKey whatever', 'X-Device-ID': DEVICE})
    assert response.status_code == 426


def test_legacy_key_cannot_act_as_a_different_path_device(app, bare_client, legacy_headers):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    response = bare_client.get(f'/devices/{OTHER_DEVICE}/teams', headers=legacy_headers)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_your_device'}


def test_legacy_key_is_never_admin(app, bare_client, legacy_headers):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    assert bare_client.get('/reports', headers=legacy_headers).status_code == 401
    assert bare_client.post('/reports/x/review', headers=legacy_headers).status_code == 401
    assert bare_client.delete(f'/devices/{DEVICE}/secret', headers=legacy_headers).status_code == 401


def test_legacy_key_denied_for_revoked_device(app, bare_client, legacy_headers, issue_device_secret):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    issue_device_secret(DEVICE)
    DeviceSecret.objects(device_id=DEVICE).update_one(set__revoked_at=__import__('datetime').datetime.utcnow())
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers=legacy_headers)
    assert response.status_code == 401
    assert response.get_json() == {'reason': 'device_secret_required'}


def test_legacy_key_denied_for_a_device_that_has_a_secret(app, bare_client, legacy_headers,
                                                          issue_device_secret):
    """S09-02: registering a secret protects the device during the window."""
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    issue_device_secret(DEVICE)
    for path in (f'/devices/{DEVICE}/teams', f'/devices/{DEVICE}/export'):
        response = bare_client.get(path, headers=legacy_headers)
        assert response.status_code == 401, path
        assert response.get_json() == {'reason': 'device_secret_required'}
    # The device itself still gets in with its secret.
    own = {'X-Device-ID': DEVICE, 'X-Device-Secret': issue_device_secret(DEVICE)}
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=own).status_code == 200


def test_per_device_key_denied_for_a_device_that_has_a_secret(app, bare_client, device_key,
                                                              issue_device_secret):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    device_key('own-device-key', DEVICE)
    issue_device_secret(DEVICE)
    response = bare_client.get(f'/devices/{DEVICE}/teams',
                               headers={'Authorization': 'APIKey own-device-key'})
    assert response.status_code == 401
    assert response.get_json() == {'reason': 'device_secret_required'}


def test_per_device_key_accepted_only_for_its_own_device(app, bare_client, device_key):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    device_key('own-device-key', DEVICE)
    own = {'Authorization': 'APIKey own-device-key'}
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=own).status_code == 200
    assert bare_client.get(f'/devices/{DEVICE}/teams',
                           headers={**own, 'X-Device-ID': DEVICE}).status_code == 200
    assert bare_client.get(f'/devices/{OTHER_DEVICE}/teams',
                           headers={**own, 'X-Device-ID': OTHER_DEVICE}).status_code == 426


# --- operator routes ---------------------------------------------------------

def test_operator_routes_accept_admin_key(bare_client, admin_headers):
    assert bare_client.get('/reports', headers=admin_headers).status_code == 200


def test_operator_routes_reject_device_secret_only_callers(bare_client, device_secret_headers):
    headers = device_secret_headers(DEVICE)
    assert bare_client.get('/reports', headers=headers).status_code == 401
    assert bare_client.post('/reports/x/review', headers=headers).status_code == 401
    assert bare_client.delete(f'/devices/{DEVICE}/secret', headers=headers).status_code == 401


# --- bootstrap routes -----------------------------------------------------------

def test_challenge_and_secret_issue_need_no_authorization(bare_client):
    challenge = bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE})
    assert challenge.status_code == 200
    assert challenge.get_json()['challenge']

    issued = bare_client.post(f'/devices/{DEVICE}/secret', headers={'X-Device-ID': DEVICE}, json={})
    assert issued.status_code == 201
    secret = issued.get_json()['secret']

    # The freshly issued secret authenticates, again with no Authorization.
    response = bare_client.get(f'/devices/{DEVICE}/teams',
                               headers={'X-Device-ID': DEVICE, 'X-Device-Secret': secret})
    assert response.status_code == 200


def test_challenge_requires_a_device_id(bare_client):
    assert bare_client.get('/devices/challenge').status_code == 400
    assert bare_client.get('/devices/challenge',
                           headers={'X-Device-ID': 'not-a-uuid'}).status_code == 400


def test_secret_issue_path_must_match_header(bare_client):
    response = bare_client.post(f'/devices/{DEVICE}/secret',
                                headers={'X-Device-ID': OTHER_DEVICE}, json={})
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_your_device'}


def test_rotate_with_secret_needs_no_authorization(bare_client, device_secret_headers):
    headers = device_secret_headers(DEVICE)
    response = bare_client.post(f'/devices/{DEVICE}/secret/rotate', headers=headers)
    assert response.status_code == 200
    assert response.get_json()['secret'] != headers['X-Device-Secret']


def test_rotate_with_wrong_secret_is_403(bare_client, device_secret_headers):
    device_secret_headers(DEVICE)
    response = bare_client.post(f'/devices/{DEVICE}/secret/rotate',
                                headers={'X-Device-ID': DEVICE, 'X-Device-Secret': 'nope'})
    assert response.status_code == 403


def test_challenge_is_rate_limited_per_ip_in_the_bootstrap_scope(app, bare_client):
    app.config['RATE_LIMIT_BOOTSTRAP_PER_MINUTE'] = 2
    app.config['RATE_LIMIT_READ_PER_MINUTE'] = 1  # the read scope must not apply
    environ = {'REMOTE_ADDR': '198.51.100.7'}
    statuses = [bare_client.get('/devices/challenge', headers={'X-Device-ID': device_id},
                                environ_overrides=environ).status_code
                for device_id in (DEVICE, OTHER_DEVICE, '44444444-4444-4444-8444-444444444444')]
    assert statuses == [200, 200, 429]


def test_bootstrap_has_no_per_claimed_device_bucket(app, bare_client):
    """S09-04: an attacker hammering a victim's id from one IP must not lock the
    victim out when it asks from its own IP."""
    app.config['RATE_LIMIT_BOOTSTRAP_PER_MINUTE'] = 2
    attacker = {'REMOTE_ADDR': '198.51.100.66'}
    victim = {'REMOTE_ADDR': '198.51.100.7'}
    attacks = [bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE},
                               environ_overrides=attacker).status_code for _ in range(4)]
    assert attacks == [200, 200, 429, 429]
    assert bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE},
                           environ_overrides=victim).status_code == 200
    # Issuance for the same claimed id is likewise only limited per IP.
    app.config['RATE_LIMIT_BOOTSTRAP_PER_MINUTE'] = 1
    assert bare_client.post(f'/devices/{OTHER_DEVICE}/secret', json={},
                            environ_overrides={'REMOTE_ADDR': '203.0.113.1'}).status_code != 429
    assert bare_client.post(f'/devices/{OTHER_DEVICE}/secret', json={},
                            environ_overrides={'REMOTE_ADDR': '203.0.113.2'}).status_code != 429


def test_secret_issue_is_rate_limited_per_ip(app, bare_client):
    app.config['RATE_LIMIT_BOOTSTRAP_PER_MINUTE'] = 2
    statuses = [bare_client.post(f'/devices/{device_id}/secret', json={},
                                 environ_overrides={'REMOTE_ADDR': '203.0.113.9'}).status_code
                for device_id in (DEVICE, OTHER_DEVICE, '44444444-4444-4444-8444-444444444444')]
    assert statuses[-1] == 429 and 429 not in statuses[:2]


def test_bootstrap_default_limit_is_twenty_per_minute_per_ip(app, bare_client):
    app.config.pop('RATE_LIMIT_BOOTSTRAP_PER_MINUTE', None)
    # A fresh device id each time, so only the per-IP limit (not the per-device
    # challenge cap) can refuse.
    statuses = [bare_client.get('/devices/challenge', headers={'X-Device-ID': str(uuid.uuid4())},
                                environ_overrides={'REMOTE_ADDR': '198.51.100.9'}).status_code
                for _ in range(21)]
    assert statuses[:20] == [200] * 20 and statuses[20] == 429


def test_outstanding_challenges_are_capped_per_device(bare_client):
    """S14-4: the 6th live challenge is refused; none is evicted, so another
    caller can't destroy a challenge the device is about to use."""
    from datetime import datetime, timedelta

    from match_tracks.models import DeviceChallenge
    challenges = [bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE})
                  .get_json()['challenge'] for _ in range(5)]
    refused = bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE})
    assert refused.status_code == 429
    assert refused.get_json()['reason'] == 'too_many_outstanding_challenges'
    assert 0 < int(refused.headers['Retry-After']) <= 5 * 60 + 1
    remaining = {row.challenge for row in DeviceChallenge.objects(device_id=DEVICE)}
    assert remaining == set(challenges)
    # An expired challenge no longer counts toward the cap.
    DeviceChallenge.objects(challenge=challenges[0]).update(
        set__created_at=datetime.utcnow() - timedelta(minutes=6))
    assert bare_client.get('/devices/challenge',
                           headers={'X-Device-ID': DEVICE}).status_code == 200
    # Another device's challenges are unaffected.
    bare_client.get('/devices/challenge', headers={'X-Device-ID': OTHER_DEVICE})
    assert DeviceChallenge.objects(device_id=OTHER_DEVICE).count() == 1


def test_challenge_cap_is_per_client_ip(bare_client):
    """S17-1: filling a device id's cap from one IP does not block the device elsewhere."""
    attacker = {'REMOTE_ADDR': '198.51.100.7'}
    for _ in range(5):
        assert bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE},
                               environ_overrides=attacker).status_code == 200
    assert bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE},
                           environ_overrides={'REMOTE_ADDR': '203.0.113.20'}).status_code == 200
    assert bare_client.get('/devices/challenge', headers={'X-Device-ID': DEVICE},
                           environ_overrides=attacker).status_code == 429


def test_authenticated_requests_are_limited_per_device(app, bare_client, device_secret_headers):
    app.config['RATE_LIMIT_READ_PER_MINUTE'] = 2
    headers = device_secret_headers(DEVICE)
    statuses = [bare_client.get(f'/devices/{DEVICE}/teams', headers=headers,
                                environ_overrides={'REMOTE_ADDR': f'192.0.2.{index}'}).status_code
                for index in range(3)]
    assert statuses == [200, 200, 429]
    # A different device from the same IP has its own budget.
    other = device_secret_headers(OTHER_DEVICE)
    assert bare_client.get(f'/devices/{OTHER_DEVICE}/teams', headers=other).status_code == 200


# --- pre-1.0 apps -------------------------------------------------------------

def test_an_api_key_alone_gets_the_same_answer_whatever_the_key(app, bare_client, admin_headers,
                                                                 legacy_headers):
    answers = set()
    for headers in (admin_headers, legacy_headers, {'Authorization': 'APIKey wrong'},
                    {**admin_headers, 'X-Device-ID': OTHER_DEVICE}):
        response = bare_client.get('/teams/ANYCODE/stats', headers=headers)
        answers.add((response.status_code, response.data, response.headers.get('WWW-Authenticate')))
    assert answers == {(426, b'{"reason":"upgrade_required"}\n', None)}


def test_an_api_key_beside_a_wrong_secret_is_still_a_wrong_secret(bare_client, admin_headers,
                                                                  issue_device_secret):
    issue_device_secret(DEVICE)
    headers = {**admin_headers, 'X-Device-ID': DEVICE, 'X-Device-Secret': 'wrong'}
    response = bare_client.get(f'/devices/{DEVICE}/teams', headers=headers)
    assert (response.status_code, response.get_json()) == (403, {'reason': 'device_secret_invalid'})
