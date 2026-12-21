"""Apple environments: which ones grant entitlements (T11-02)."""

from datetime import timedelta

from match_tracks.models import AppStoreNotification
from tests import test_entitlements_v4 as v4
from tests.test_entitlements_v4 import (  # noqa: F401  (autouse fixture)
    NOW, entitlement_for, notify, submit_receipt, unsigned_receipts)
from tests.helpers import new_uuid


def _jws_with_environment(environment, original='otid-1'):
    payload = {'productId': v4.TEAM_YEARLY, 'originalTransactionId': original,
               'transactionId': f'{original}-tx', 'bundleId': v4.BUNDLE,
               'environment': environment,
               'expiresDate': v4._milliseconds(NOW + timedelta(days=30)),
               'signedDate': v4._milliseconds(NOW)}
    return v4._jws(payload)


def _notify_in(client, environment, notification_type='SUBSCRIBED', original='otid-1',
               signed=None):
    payload = v4.notification_payload(notification_type, original=original, signed=signed)
    payload['data']['environment'] = environment
    payload['data']['signedTransactionInfo'] = _jws_with_environment(environment, original)
    return client.post('/appstore/notifications', json={'signedPayload': v4._jws(payload)})


def test_default_allows_production_and_sandbox_receipts(client):
    for original, environment in (('prod-1', 'Production'), ('sand-1', 'Sandbox')):
        device_id = new_uuid()
        response = client.post(
            f'/devices/{device_id}/receipt',
            json={'jws': _jws_with_environment(environment, original)},
            headers={'X-Device-ID': device_id})
        assert response.status_code == 200, environment
        assert entitlement_for(original) is not None


def test_receipt_from_a_disallowed_environment_is_400(client, app):
    app.config['ENTITLEMENT_ALLOWED_ENVIRONMENTS'] = {'Production'}
    device_id = new_uuid()
    response = client.post(f'/devices/{device_id}/receipt',
                           json={'jws': _jws_with_environment('Sandbox')},
                           headers={'X-Device-ID': device_id})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'environment_not_allowed'
    assert entitlement_for() is None


def test_receipt_with_unknown_environment_is_400_by_default(client):
    device_id = new_uuid()
    response = client.post(f'/devices/{device_id}/receipt',
                           json={'jws': _jws_with_environment('Xcode')},
                           headers={'X-Device-ID': device_id})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'environment_not_allowed'


def test_notification_from_a_disallowed_environment_is_recorded_not_applied(client, app):
    app.config['ENTITLEMENT_ALLOWED_ENVIRONMENTS'] = {'Production'}
    response = _notify_in(client, 'Sandbox')
    assert response.status_code == 200
    assert response.get_json()['status'] == 'environment_not_allowed'
    assert entitlement_for() is None
    assert AppStoreNotification.objects.count() == 1


def test_notification_never_changes_a_row_of_another_environment(client):
    device_id = new_uuid()
    assert client.post(f'/devices/{device_id}/receipt',
                       json={'jws': _jws_with_environment('Production')},
                       headers={'X-Device-ID': device_id}).status_code == 200
    before = entitlement_for()
    assert before.status == 'active'

    response = _notify_in(client, 'Sandbox', notification_type='REVOKE',
                          signed=NOW + timedelta(minutes=5))
    assert response.status_code == 200
    assert response.get_json()['status'] == 'environment_mismatch'
    after = entitlement_for()
    assert after.status == 'active' and after.environment == 'Production'
    assert AppStoreNotification.objects.count() == 1
