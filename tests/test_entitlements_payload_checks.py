"""JWS payload bundle binding and environment reporting."""

from datetime import timedelta

import pytest

from match_tracks.entitlements import InvalidReceipt, decode_verified_jws
from tests import test_entitlements_v4 as v4
from tests.helpers import new_uuid
from tests.test_entitlements_v4 import (  # noqa: F401  (autouse fixture)
    NOW, entitlement_for, notify, submit_receipt, unsigned_receipts)


def _transaction_payload(**overrides):
    payload = {'productId': v4.TEAM_YEARLY, 'originalTransactionId': 'otid-1',
               'transactionId': 'otid-1-tx', 'bundleId': v4.BUNDLE, 'environment': 'Sandbox',
               'expiresDate': v4._milliseconds(NOW + timedelta(days=30)),
               'signedDate': v4._milliseconds(NOW)}
    payload.update(overrides)
    return {key: value for key, value in payload.items() if value is not None}


def test_receipt_without_a_bundle_id_is_rejected(app):
    with app.app_context(), pytest.raises(InvalidReceipt):
        decode_verified_jws(v4._jws(_transaction_payload(bundleId=None)))


def test_receipt_for_another_bundle_is_rejected(app):
    with app.app_context(), pytest.raises(InvalidReceipt):
        decode_verified_jws(v4._jws(_transaction_payload(bundleId='com.attacker.app')))


def test_receipt_endpoint_rejects_a_missing_bundle_id(client):
    device_id = new_uuid()
    response = client.post(f'/devices/{device_id}/receipt',
                           json={'jws': v4._jws(_transaction_payload(bundleId=None))},
                           headers={'X-Device-ID': device_id})
    assert response.status_code == 400
    assert entitlement_for() is None


def _notification(client, **data_overrides):
    payload = v4.notification_payload('SUBSCRIBED')
    payload['data'].update(data_overrides)
    payload['data'] = {key: value for key, value in payload['data'].items() if value is not None}
    return client.post('/appstore/notifications', json={'signedPayload': v4._jws(payload)})


def test_notification_without_a_bundle_id_is_rejected(client):
    response = _notification(client, bundleId=None)
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'wrong_bundle'
    assert entitlement_for() is None


def test_notification_with_a_wrong_bundle_id_is_rejected(client):
    assert _notification(client, bundleId='com.attacker.app').status_code == 400


def test_test_notification_with_the_right_bundle_is_acknowledged(client):
    payload = {'notificationType': 'TEST', 'notificationUUID': new_uuid(),
               'signedDate': v4._milliseconds(NOW),
               'data': {'bundleId': v4.BUNDLE, 'environment': 'Sandbox'}}
    response = client.post('/appstore/notifications', json={'signedPayload': v4._jws(payload)})
    assert response.status_code == 200


def test_renewal_info_does_not_need_a_bundle_id(client):
    # JWSRenewalInfoDecodedPayload has no bundleId; the notification's data carries it.
    response = notify(client, 'DID_CHANGE_RENEWAL_STATUS', auto_renew=False)
    assert response.status_code == 200


def test_entitlement_json_reports_the_environment(client):
    device_id = new_uuid()
    assert submit_receipt(client, device_id, product=v4.PLUS_YEARLY, original='plus-1'
                          ).status_code == 200
    body = submit_receipt(client, device_id, original='team-1').get_json()
    assert body['plus']['environment'] == 'Sandbox'
    assert [row['environment'] for row in body['team_subscriptions']] == ['Sandbox']
    assert entitlement_for('team-1').environment == 'Sandbox'

    fetched = client.get(f'/devices/{device_id}/entitlements',
                         headers=v4.headers_for(device_id)).get_json()
    assert fetched['plus']['environment'] == 'Sandbox'


def test_production_receipt_is_reported_as_production(client):
    device_id = new_uuid()
    jws_string = v4._jws(_transaction_payload(environment='Production', originalTransactionId='p-1'))
    response = client.post(f'/devices/{device_id}/receipt', json={'jws': jws_string},
                           headers=v4.headers_for(device_id))
    assert response.get_json()['team_subscriptions'][0]['environment'] == 'Production'
