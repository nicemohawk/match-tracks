"""Tests for match_tracks.entitlements: receipt verification, entitlement
summaries and the default (unverified-friendly) JWS decoder. Team gating,
attach rules and App Store notifications live in test_entitlements_v4.py.

Device identifiers in this file are prefixed with ``enttest-`` to avoid
colliding with fixtures created by other test files running in the same
process.
"""

import base64
import importlib.util
import json
from datetime import datetime, timedelta

import pytest
from match_tracks.entitlements import (InvalidReceipt, VerifierUnavailable,
                                      default_jws_verifier)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
TEAM_PRODUCT_ID = 'com.nicemohawk.MatchTracker.team.monthly'
CRYPTOGRAPHY_AVAILABLE = importlib.util.find_spec('cryptography') is not None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _build_fake_jws(product_id=TEAM_PRODUCT_ID, expires_at=None, environment='Sandbox'):
    """An unsigned StoreKit-shaped JWS: fake x5c leaf, arbitrary signature."""
    if expires_at is None:
        expires_at = datetime.utcnow() + timedelta(days=30)
    # expires_at is a naive UTC datetime; .timestamp() would misinterpret it as
    # local time, so compute the epoch offset from 1970-01-01 explicitly.
    epoch_ms = int((expires_at - datetime(1970, 1, 1)).total_seconds() * 1000)
    header = {'alg': 'ES256', 'x5c': ['ZmFrZQ==']}
    payload = {
        'productId': product_id,
        'originalTransactionId': '1000000123456789',
        'bundleId': 'com.nicemohawk.MatchTracker',
        'expiresDate': epoch_ms,
        'environment': environment,
    }
    header_segment = _b64url(json.dumps(header).encode())
    payload_segment = _b64url(json.dumps(payload).encode())
    return f'{header_segment}.{payload_segment}.c2ln'


# --- POST /devices/<id>/receipt ---------------------------------------------

def test_receipt_with_active_fake_verifier_returns_active_entitlement(client, app, device_key):
    device_uuid = '1b7cd6de-a4a1-5f50-b2b6-d68179f40ddf'
    headers = device_key('enttest-active-key', device_uuid)
    future = datetime.utcnow() + timedelta(days=30)

    app.config['ENTITLEMENT_VERIFIER'] = lambda jws_string: {
        'product_id': TEAM_PRODUCT_ID, 'original_transaction_id': 'otid-1',
        'expires_at': future, 'environment': 'Production'}  # uncapped (D14)

    response = client.post(f'/devices/{device_uuid}/receipt', json={'jws': 'whatever'}, headers=headers)
    assert response.status_code == 200
    assert response.get_json()['team']['active'] is True

    get_response = client.get(f'/devices/{device_uuid}/entitlements', headers=headers)
    assert get_response.status_code == 200
    team = get_response.get_json()['team']
    assert team['active'] is True
    assert team['expires_at'] == future.strftime(TIMESTAMP_FORMAT)


def test_receipt_with_expired_fake_verifier_returns_inactive(client, app, device_key):
    device_uuid = 'e1d6be70-f548-5cfb-9eb3-928a40cb7eef'
    headers = device_key('enttest-expired-key', device_uuid)
    past = datetime.utcnow() - timedelta(days=1)

    app.config['ENTITLEMENT_VERIFIER'] = lambda jws_string: {
        'product_id': TEAM_PRODUCT_ID, 'original_transaction_id': 'otid-2',
        'expires_at': past, 'environment': 'Sandbox'}

    response = client.post(f'/devices/{device_uuid}/receipt', json={'jws': 'x'}, headers=headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body['team']['active'] is False
    assert body['team_subscriptions'][0]['status'] == 'expired'


def test_receipt_invalid_receipt_returns_400(client, app, device_key):
    device_uuid = 'cc328a66-4fd3-5c8f-8fb6-eb119ce73e26'
    headers = device_key('enttest-invalid-key', device_uuid)

    def raising_verifier(jws_string):
        raise InvalidReceipt('bad receipt')

    app.config['ENTITLEMENT_VERIFIER'] = raising_verifier

    response = client.post(f'/devices/{device_uuid}/receipt', json={'jws': 'x'}, headers=headers)
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_receipt'}


def test_receipt_verifier_unavailable_returns_503(client, app, device_key):
    device_uuid = 'c01303c7-4e3c-5e0a-be87-e5febe8071d7'
    headers = device_key('enttest-unavailable-key', device_uuid)

    def unavailable_verifier(jws_string):
        raise VerifierUnavailable('no verifier configured')

    app.config['ENTITLEMENT_VERIFIER'] = unavailable_verifier

    response = client.post(f'/devices/{device_uuid}/receipt', json={'jws': 'x'}, headers=headers)
    assert response.status_code == 503
    assert response.get_json() == {'reason': 'verifier_unavailable'}


def test_receipt_missing_jws_returns_400(client, device_key):
    device_uuid = '36a5fadd-72a7-5b72-9812-2a8f6a12a581'
    headers = device_key('enttest-missing-jws-key', device_uuid)

    response = client.post(f'/devices/{device_uuid}/receipt', json={}, headers=headers)
    assert response.status_code == 400


# --- default_jws_verifier ----------------------------------------------------

def test_default_jws_verifier_with_fake_certificate(app):
    future = datetime.utcnow() + timedelta(days=30)
    jws_string = _build_fake_jws(expires_at=future)

    with app.app_context():
        # Strict mode never trusts sender-supplied certs: with cryptography
        # but no pinned Apple roots configured, and without cryptography at
        # all, the verifier must refuse rather than pseudo-verify.
        app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
        with pytest.raises(VerifierUnavailable):
            default_jws_verifier(jws_string)

        app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True
        result = default_jws_verifier(jws_string)
        assert result['product_id'] == TEAM_PRODUCT_ID
        assert abs((result['expires_at'] - future).total_seconds()) < 1


def test_unverified_receipts_hard_disabled_in_prod(app, monkeypatch):
    jws_string = _build_fake_jws(expires_at=datetime.utcnow() + timedelta(days=30))
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True
    monkeypatch.setenv('ENV', 'prod')
    with app.app_context(), pytest.raises(VerifierUnavailable):
        default_jws_verifier(jws_string)


def test_default_jws_verifier_malformed_jws_raises_invalid_receipt(app):
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True  # bypass availability, isolate parsing
    with app.app_context():
        with pytest.raises(InvalidReceipt):
            default_jws_verifier('only-one-segment.two-segments')


# --- actor rule --------------------------------------------------------------

def test_receipt_actor_rule_forbids_other_device(client, device_key):
    device_a_headers = device_key('enttest-actor-a-key', '083d8c70-d447-5dba-b951-895a081ca150')

    response = client.post('/devices/c2fc97a6-0431-5151-9ea7-cc0daa266a54/receipt', json={'jws': 'x'},
                            headers=device_a_headers)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_your_device'}


def test_entitlements_get_actor_rule_forbids_other_device(client, device_key):
    device_a_headers = device_key('enttest-actor-get-a-key', '45608e83-ddf5-5892-a1a7-ae27377134ce')

    response = client.get('/devices/00fcc9b7-1401-550d-878a-1fa40724c10c/entitlements', headers=device_a_headers)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_your_device'}
