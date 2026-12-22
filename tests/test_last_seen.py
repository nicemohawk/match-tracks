"""``DeviceSecret.last_seen``: when a device last made an authenticated request."""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import DeviceSecret
from tests.conftest import STANDARD_DEVICE_ID, ensure_device_secret

TEAMS_PATH = f'/devices/{STANDARD_DEVICE_ID}/teams'


def _last_seen():
    return DeviceSecret.objects(device_id=STANDARD_DEVICE_ID).first().last_seen


def test_any_authenticated_request_is_recorded_at_most_once_an_hour(client, device_headers):
    started_at = datetime.utcnow() - timedelta(seconds=1)
    assert client.get(TEAMS_PATH, headers=device_headers).status_code == 200  # a read is enough
    first_seen = _last_seen()
    assert first_seen >= started_at
    client.get(TEAMS_PATH, headers=device_headers)
    assert _last_seen() == first_seen

    DeviceSecret.objects(device_id=STANDARD_DEVICE_ID).update(
        set__last_seen=datetime.utcnow() - timedelta(minutes=61))
    client.get(TEAMS_PATH, headers=device_headers)
    assert _last_seen() >= first_seen


@pytest.mark.parametrize('case', ['wrong secret', 'no secret', 'revoked', 'challenge'])
def test_a_request_that_does_not_authenticate_is_not_recorded(bare_client, case):
    headers = {'X-Device-ID': STANDARD_DEVICE_ID}
    secret = ensure_device_secret(STANDARD_DEVICE_ID)
    if case == 'revoked':
        DeviceSecret.objects.update(set__revoked_at=datetime.utcnow())
    if case in ('wrong secret', 'revoked'):
        headers['X-Device-Secret'] = secret if case == 'revoked' else 'wrong'
    bare_client.get('/devices/challenge' if case == 'challenge' else TEAMS_PATH, headers=headers)
    assert _last_seen() is None


def test_a_failed_write_does_not_fail_the_request(client, device_headers, monkeypatch):
    def fail(*_arguments, **_options):
        raise RuntimeError('database unavailable')

    ensure_device_secret(STANDARD_DEVICE_ID)
    monkeypatch.setattr('mongoengine.queryset.QuerySet.update_one', fail)
    assert client.get(TEAMS_PATH, headers=device_headers).status_code == 200
    assert _last_seen() is None


def test_last_seen_is_exported_and_erased(client, device_headers):
    export = client.get(f'/devices/{STANDARD_DEVICE_ID}/export', headers=device_headers).get_json()
    assert export['last_seen'] == _last_seen().strftime('%Y-%m-%dT%H:%M:%SZ')
    client.delete(f'/devices/{STANDARD_DEVICE_ID}', headers=device_headers)
    assert DeviceSecret.objects(device_id=STANDARD_DEVICE_ID).count() == 0
