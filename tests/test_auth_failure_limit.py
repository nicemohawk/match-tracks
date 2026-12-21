"""Failed authentication is rate limited per client IP (the ``auth_failure`` bucket).

Only a presented-but-wrong credential spends the bucket: a wrong device secret
for a device id (registered or not, so the answer reveals nothing), or a wrong
operator key. Missing credentials and revoked devices do not. Credentials are checked first,
so an empty bucket turns wrong credentials into 429 while valid ones proceed.
The bucket is per IP, not per claimed identity (a claimed device id is
attacker-supplied, so keying on it would let anyone lock a victim out).
"""

from datetime import datetime

import pytest

from match_tracks.models import DeviceSecret
from tests.conftest import ADMIN_API_KEY, STANDARD_DEVICE_ID

DEVICE_ROUTE = f'/devices/{STANDARD_DEVICE_ID}/teams'
OPERATOR_ROUTE = '/devices/22222222-2222-4222-8222-222222222222/secret'  # DELETE: operator only
UNKNOWN_DEVICE_ID = '44444444-4444-4444-8444-444444444444'


@pytest.fixture()
def tight_limit(app, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_AUTH_FAILURES_PER_MINUTE', 3)


@pytest.fixture()
def wrong_secret_headers(issue_device_secret):
    issue_device_secret()  # the device has a secret row, so 'wrong' is a wrong guess
    return {'X-Device-ID': STANDARD_DEVICE_ID, 'X-Device-Secret': 'wrong'}


def test_failed_device_auth_gets_429_once_the_bucket_is_empty(
        tight_limit, bare_client, wrong_secret_headers):
    statuses = [bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code
                for _ in range(5)]
    assert statuses == [403, 403, 403, 429, 429]


def test_valid_device_on_an_exhausted_ip_is_not_refused(
        tight_limit, bare_client, wrong_secret_headers, device_secret_headers):
    for _ in range(4):
        bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers)
    assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 429
    assert bare_client.get(DEVICE_ROUTE, headers=device_secret_headers()).status_code == 200


@pytest.mark.parametrize('headers', (
    {},
    {'X-Device-ID': STANDARD_DEVICE_ID},
    {'X-Device-Secret': 'orphan'},
), ids=('no_credentials', 'device_id_only', 'secret_without_device_id'))
def test_requests_without_a_wrong_credential_do_not_spend_the_bucket(
        tight_limit, bare_client, wrong_secret_headers, headers):
    for _ in range(10):
        assert bare_client.get(DEVICE_ROUTE, headers=headers).status_code in (401, 403)
    assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 403


def test_unknown_device_answers_like_a_registered_one(tight_limit, bare_client, wrong_secret_headers):
    # A secret for an unregistered device id spends the budget too, so once it
    # is empty both get 429 and the answer can't reveal which ids registered.
    unknown_headers = {'X-Device-ID': UNKNOWN_DEVICE_ID, 'X-Device-Secret': 'no-row'}
    statuses = [bare_client.get(DEVICE_ROUTE, headers=unknown_headers).status_code
                for _ in range(4)]
    assert statuses == [403, 403, 403, 429]
    assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 429


def test_revoked_device_does_not_spend_the_bucket(
        tight_limit, bare_client, device_secret_headers, wrong_secret_headers):
    headers = device_secret_headers()
    DeviceSecret.objects(device_id=STANDARD_DEVICE_ID).update(set__revoked_at=datetime.utcnow())
    for _ in range(10):
        response = bare_client.get(DEVICE_ROUTE, headers=headers)
        assert response.get_json()['reason'] == 'device_secret_revoked'
    assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 403


def test_successful_device_auth_does_not_consume_the_bucket(
        tight_limit, bare_client, device_secret_headers, wrong_secret_headers):
    for _ in range(10):
        assert bare_client.get(DEVICE_ROUTE, headers=device_secret_headers()).status_code == 200
    for _ in range(3):
        assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 403


def test_failed_operator_auth_counts_but_never_blocks_the_real_key(
        tight_limit, bare_client, admin_headers):
    wrong = {'Authorization': 'APIKey nope'}
    statuses = [bare_client.delete(OPERATOR_ROUTE, headers=wrong).status_code for _ in range(4)]
    assert statuses == [401, 401, 401, 429]
    # 404 (no row) is past auth: the real key is checked first and proceeds.
    assert bare_client.delete(OPERATOR_ROUTE, headers=admin_headers).status_code == 404


def test_missing_operator_key_does_not_spend_the_bucket(tight_limit, bare_client):
    for _ in range(10):
        assert bare_client.delete(OPERATOR_ROUTE).status_code == 401
    assert bare_client.delete(OPERATOR_ROUTE, headers={'Authorization': 'APIKey nope'}
                              ).status_code == 401


def test_device_and_operator_failures_share_the_ip_bucket(
        tight_limit, bare_client, wrong_secret_headers):
    bare_client.delete(OPERATOR_ROUTE, headers={'Authorization': 'APIKey nope'})
    bare_client.delete(OPERATOR_ROUTE, headers={'Authorization': 'APIKey nope'})
    bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers)
    assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 429


def test_successful_operator_auth_does_not_consume_the_bucket(tight_limit, bare_client):
    for _ in range(10):
        assert bare_client.delete(OPERATOR_ROUTE,
                                  headers={'Authorization': f'APIKey {ADMIN_API_KEY}'}
                                  ).status_code == 404


def test_other_ips_are_not_affected(tight_limit, app, bare_client, wrong_secret_headers):
    for _ in range(4):
        bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers)
    other = app.test_client(use_cookies=False)
    response = other.get(DEVICE_ROUTE, headers=wrong_secret_headers,
                         environ_overrides={'REMOTE_ADDR': '203.0.113.9'})
    assert response.status_code == 403


def test_limit_defaults_to_30_per_minute(app, bare_client, wrong_secret_headers):
    statuses = [bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code
                for _ in range(32)]
    assert statuses[:30] == [403] * 30 and statuses[30:] == [429, 429]


def test_rate_limiting_disabled_bypasses_the_failure_bucket(
        tight_limit, app, bare_client, wrong_secret_headers):
    app.config['RATE_LIMIT_ENABLED'] = False
    for _ in range(6):
        assert bare_client.get(DEVICE_ROUTE, headers=wrong_secret_headers).status_code == 403
