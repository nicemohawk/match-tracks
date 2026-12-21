"""Failed authentication is rate limited per client IP (the ``auth_failure`` bucket).

Trade-off: the bucket is per IP, not per claimed identity (a claimed device id is
attacker-supplied, so keying on it would let anyone lock a victim out). A valid
device behind the same IP (e.g. shared carrier NAT) is therefore refused with 429
for as long as the bucket is empty, and recovers as it refills.
"""

import pytest

from match_tracks import rate_limit as rate_limit_module
from tests.conftest import ADMIN_API_KEY, STANDARD_DEVICE_ID

DEVICE_ROUTE = f'/devices/{STANDARD_DEVICE_ID}/teams'
OPERATOR_ROUTE = '/devices/22222222-2222-4222-8222-222222222222/secret'  # DELETE: operator only


@pytest.fixture()
def tight_limit(app, monkeypatch):
    monkeypatch.setitem(app.config, 'RATE_LIMIT_AUTH_FAILURES_PER_MINUTE', 3)


def _wrong_secret_headers():
    return {'X-Device-ID': STANDARD_DEVICE_ID, 'X-Device-Secret': 'wrong'}


def test_failed_device_auth_gets_429_once_the_bucket_is_empty(
        tight_limit, bare_client, issue_device_secret):
    issue_device_secret()
    statuses = [bare_client.get(DEVICE_ROUTE, headers=_wrong_secret_headers()).status_code
                for _ in range(5)]
    assert statuses == [403, 403, 403, 429, 429]


def test_blocked_ip_is_refused_before_any_credential_lookup(
        tight_limit, bare_client, monkeypatch):
    for _ in range(3):
        assert bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID}
                               ).status_code == 401

    def fail_if_looked_up(*_args, **_kwargs):
        raise AssertionError('credential lookup ran for a blocked IP')
    monkeypatch.setattr('match_tracks.auth._authenticate_device', fail_if_looked_up)
    assert bare_client.get(DEVICE_ROUTE, headers=_wrong_secret_headers()).status_code == 429


def test_successful_device_auth_does_not_consume_the_bucket(
        tight_limit, bare_client, device_secret_headers):
    for _ in range(10):
        assert bare_client.get(DEVICE_ROUTE, headers=device_secret_headers()).status_code == 200
    # The bucket is still full: three failures are answered 403/401, not 429.
    for _ in range(3):
        assert bare_client.get(DEVICE_ROUTE, headers=_wrong_secret_headers()).status_code == 403


def test_valid_device_on_a_blocked_ip_waits_for_the_refill(
        tight_limit, bare_client, device_secret_headers, monkeypatch):
    fake_now = [1000.0]
    monkeypatch.setattr(rate_limit_module.time, 'monotonic', lambda: fake_now[0])
    for _ in range(3):
        bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID})
    assert bare_client.get(DEVICE_ROUTE, headers=device_secret_headers()).status_code == 429
    fake_now[0] += 21  # 3/min refills one token every 20 s
    assert bare_client.get(DEVICE_ROUTE, headers=device_secret_headers()).status_code == 200


def test_failed_operator_auth_counts_and_blocks(tight_limit, bare_client, admin_headers):
    wrong = {'Authorization': 'APIKey nope'}
    statuses = [bare_client.delete(OPERATOR_ROUTE, headers=wrong).status_code for _ in range(4)]
    assert statuses == [401, 401, 401, 429]
    # While the bucket is empty even the real operator key is refused.
    assert bare_client.delete(OPERATOR_ROUTE, headers=admin_headers).status_code == 429


def test_device_and_operator_failures_share_the_ip_bucket(tight_limit, bare_client):
    bare_client.delete(OPERATOR_ROUTE, headers={'Authorization': 'APIKey nope'})
    bare_client.delete(OPERATOR_ROUTE, headers={'Authorization': 'APIKey nope'})
    bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID})
    assert bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID}
                           ).status_code == 429


def test_successful_operator_auth_does_not_consume_the_bucket(tight_limit, bare_client):
    # 404 (no row) is past auth: the operator key was accepted.
    for _ in range(10):
        assert bare_client.delete(OPERATOR_ROUTE,
                                  headers={'Authorization': f'APIKey {ADMIN_API_KEY}'}
                                  ).status_code == 404


def test_other_ips_are_not_affected(tight_limit, app, bare_client, device_secret_headers):
    for _ in range(4):
        bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID})
    other = app.test_client(use_cookies=False)
    response = other.get(DEVICE_ROUTE, headers=device_secret_headers(),
                         environ_overrides={'REMOTE_ADDR': '203.0.113.9'})
    assert response.status_code == 200


def test_limit_defaults_to_30_per_minute(app, bare_client):
    statuses = [bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID}
                                ).status_code for _ in range(32)]
    assert statuses[:30] == [401] * 30 and statuses[30:] == [429, 429]


def test_rate_limiting_disabled_bypasses_the_failure_bucket(tight_limit, app, bare_client):
    app.config['RATE_LIMIT_ENABLED'] = False
    for _ in range(6):
        assert bare_client.get(DEVICE_ROUTE, headers={'X-Device-ID': STANDARD_DEVICE_ID}
                               ).status_code == 401
