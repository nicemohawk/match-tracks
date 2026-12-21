"""Plus/Team subscriptions: receipts, attaching a Team subscription to a team,
server-side Team gating, App Store Server Notifications V2, deletion + export.

Receipts and notifications are exercised through the real default verifier in
``ENTITLEMENT_ALLOW_UNVERIFIED`` mode with unsigned JWS strings, plus one test
with a real x5c chain and pinned root to prove signatures are enforced.
"""

import base64
import json
from datetime import datetime, timedelta

import pytest

from match_tracks import app as flask_app
from match_tracks.entitlements import (is_active, product_kind, team_features)
from match_tracks.models import (AppStoreNotification, AuditLog, Entitlement, MatchEvent, Team)
from tests.conftest import ensure_device_secret
from tests.helpers import create_team, grant_team_features, new_uuid

BUNDLE = 'com.nicemohawk.MatchTracker'
PLUS_YEARLY = f'{BUNDLE}.plus.yearly'
PLUS_MONTHLY = f'{BUNDLE}.plus.monthly'
TEAM_YEARLY = f'{BUNDLE}.team.yearly'
TEAM_MONTHLY = f'{BUNDLE}.team.monthly'
NOW = datetime.utcnow()


# --- builders -----------------------------------------------------------------

def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _milliseconds(moment):
    return int((moment - datetime(1970, 1, 1)).total_seconds() * 1000)


def _jws(payload):
    header = _b64url(json.dumps({'alg': 'ES256', 'x5c': ['ZmFrZQ==']}).encode())
    return f'{header}.{_b64url(json.dumps(payload).encode())}.c2ln'


def transaction_jws(original='otid-1', product=TEAM_YEARLY, expires=None, signed=None,
                    revoked=False, bundle=BUNDLE, token=None, transaction=None,
                    ownership=None, environment='Sandbox'):
    payload = {
        'productId': product, 'originalTransactionId': original,
        'transactionId': transaction or f'{original}-tx', 'bundleId': bundle,
        'environment': environment,
        'expiresDate': _milliseconds(expires or NOW + timedelta(days=30)),
        'signedDate': _milliseconds(signed or NOW),
    }
    if revoked:
        payload['revocationDate'] = _milliseconds(NOW)
    if token:
        payload['appAccountToken'] = token
    if ownership:
        payload['inAppOwnershipType'] = ownership
    return _jws(payload)


def notification_payload(notification_type, subtype=None, original='otid-1', product=TEAM_YEARLY,
                         expires=None, signed=None, uuid=None, bundle=BUNDLE, grace_until=None,
                         auto_renew=None, with_transaction=True, transaction=None,
                         ownership=None):
    signed = signed or NOW
    data = {'bundleId': bundle, 'environment': 'Sandbox'}
    if with_transaction:
        data['signedTransactionInfo'] = transaction_jws(
            original, product, expires, signed, revoked=notification_type in ('REFUND', 'REVOKE'),
            transaction=transaction, ownership=ownership)
    renewal = {}
    if grace_until:
        renewal['gracePeriodExpiresDate'] = _milliseconds(grace_until)
    if auto_renew is not None:
        renewal['autoRenewStatus'] = int(auto_renew)
    if renewal:
        data['signedRenewalInfo'] = _jws(renewal)
    payload = {'notificationType': notification_type, 'notificationUUID': uuid or new_uuid(),
               'signedDate': _milliseconds(signed), 'data': data}
    if subtype:
        payload['subtype'] = subtype
    return payload


def notify(client, notification_type, **options):
    payload = notification_payload(notification_type, **options)
    return client.post('/appstore/notifications', json={'signedPayload': _jws(payload)})


@pytest.fixture(autouse=True)
def unsigned_receipts(app, monkeypatch):
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True
    app.config['ENTITLEMENTS_ENFORCED'] = True
    # These tests' transactions are Sandbox; the D14 cap has its own tests.
    monkeypatch.setitem(app.config, 'ENTITLEMENT_SANDBOX_MAX_DAYS', 3650)


def headers_for(device_id):
    return {'X-Device-ID': device_id}


def submit_receipt(client, device_id, **options):
    # The app passes its device id as appAccountToken at purchase.
    options.setdefault('token', device_id)
    return client.post(f'/devices/{device_id}/receipt', json={'jws': transaction_jws(**options)},
                       headers=headers_for(device_id))


def entitlement_for(original='otid-1'):
    return Entitlement.objects(original_transaction_id=original).first()


def captain_of_new_team(client):
    """(device_id, canonical team code): the owner creates and joins its own team."""
    device_id = new_uuid()
    code = create_team(client, headers=headers_for(device_id))  # creator is captain
    return device_id, code


def join(client, device_id, code):
    response = client.post(f'/devices/{device_id}/teams', json={'team_code': code},
                           headers=headers_for(device_id))
    assert response.status_code in (200, 201)  # 200: already a member (e.g. creator)
    return device_id


def put_team(client, device_id, original, team_code):
    return client.put(f'/devices/{device_id}/entitlements/{original}/team',
                      json={'team_code': team_code}, headers=headers_for(device_id))


# --- products and status model ---------------------------------------------------

def test_product_kinds_and_override(app):
    with app.app_context():
        assert product_kind(PLUS_YEARLY) == product_kind(PLUS_MONTHLY) == 'plus'
        assert product_kind(TEAM_YEARLY) == product_kind(TEAM_MONTHLY) == 'team'
        assert product_kind('com.attacker.team.yearly') is None
        app.config['ENTITLEMENT_ALLOWED_TEAM_PRODUCT_IDS'] = ['com.example.only.team']
        assert product_kind('com.example.only.team') == 'team'
        assert product_kind(TEAM_YEARLY) is None
        assert product_kind(PLUS_YEARLY) == 'plus'
        app.config['ENTITLEMENT_ALLOWED_TEAM_PRODUCT_IDS'] = None


@pytest.mark.parametrize('fields,expected', [
    ({'status': 'active', 'expires_at': NOW + timedelta(days=1)}, True),
    ({'status': 'active', 'expires_at': NOW - timedelta(days=1)}, False),
    ({'status': 'active', 'expires_at': None}, True),
    ({'status': 'grace', 'expires_at': NOW - timedelta(days=1),
      'grace_until': NOW + timedelta(days=1)}, True),
    ({'status': 'grace', 'expires_at': NOW + timedelta(days=9),
      'grace_until': NOW - timedelta(days=1)}, False),
    ({'status': 'billing_retry', 'expires_at': NOW + timedelta(days=9)}, False),
    ({'status': 'expired', 'expires_at': NOW + timedelta(days=9)}, False),
    ({'status': 'refunded', 'expires_at': NOW + timedelta(days=9)}, False),
    ({'status': 'revoked', 'expires_at': NOW + timedelta(days=9)}, False),
])
def test_is_active(fields, expected):
    assert is_active(Entitlement(product_id=TEAM_YEARLY, **fields), datetime.utcnow()) is expected


def test_legacy_row_without_status_reads_active_until_expiry(client):
    device_id = new_uuid()
    Entitlement(device_id=device_id, product_id=TEAM_MONTHLY,
                expires_at=datetime.utcnow() + timedelta(days=5), environment='Production').save()
    body = client.get(f'/devices/{device_id}/entitlements', headers=headers_for(device_id)).get_json()
    [subscription] = body['team_subscriptions']
    assert subscription['status'] == 'active'
    assert subscription['team_code'] is None
    assert subscription['original_transaction_id'].startswith('legacy-')
    assert body['team']['active'] is True


def test_legacy_row_can_be_attached_by_its_legacy_reference(client):
    device_id, code = captain_of_new_team(client)
    legacy = Entitlement(device_id=device_id, product_id=TEAM_MONTHLY,
                         expires_at=datetime.utcnow() + timedelta(days=5)).save()
    response = put_team(client, device_id, f'legacy-{legacy.pk}', code)
    assert response.status_code == 200
    assert team_features_active(code)


def test_receipt_absorbs_the_payers_legacy_row_and_carries_its_team(client):
    device_id, code_x = captain_of_new_team(client)
    legacy = Entitlement(device_id=device_id, product_id=TEAM_YEARLY, team_code=code_x,
                         expires_at=datetime.utcnow() + timedelta(days=5)).save()
    other_product = Entitlement(device_id=device_id, product_id=TEAM_MONTHLY,
                                expires_at=datetime.utcnow() + timedelta(days=5)).save()
    assert submit_receipt(client, device_id).status_code == 200
    assert Entitlement.objects(pk=legacy.pk).first() is None
    assert Entitlement.objects(pk=other_product.pk).first() is not None  # different product
    assert entitlement_for().team_code == code_x
    assert Entitlement.objects(team_code=code_x).count() == 1  # one subscription, one team

    # The coach cannot now use the same subscription for a second team.
    code_y = create_team(client, headers=headers_for(device_id))
    assert put_team(client, device_id, 'otid-1', code_y).status_code == 200
    assert Entitlement.objects(team_code=code_x).count() == 0
    assert team_features_active(code_y) and not team_features_active(code_x)


def test_absorbing_a_legacy_row_of_another_team_audits_the_detach(client):
    """S14-5: team X loses its legacy coverage; that must leave an audit entry."""
    device_id, code_x = captain_of_new_team(client)
    code_y = create_team(client, headers=headers_for(device_id))
    Entitlement(device_id=device_id, product_id=TEAM_YEARLY, team_code=code_x,
                expires_at=datetime.utcnow() + timedelta(days=5)).save()
    Entitlement(original_transaction_id='otid-1', product_id=TEAM_YEARLY, kind='team',
                status='active', team_code=code_y, device_id=device_id,
                app_account_token=device_id,
                expires_at=datetime.utcnow() + timedelta(days=5)).save()
    assert submit_receipt(client, device_id).status_code == 200
    assert AuditLog.objects(team_code=code_x, action='team_subscription_detached').count() == 1


@pytest.mark.parametrize('receipt', [
    {'expires': NOW - timedelta(days=1)},                   # expired transaction
    {'signed': NOW - timedelta(days=1), 'stale': True},     # older than the row
])
def test_expired_or_stale_receipt_keeps_the_legacy_row(client, receipt):
    """S14-5: a receipt leaving the row lapsed may not delete a working legacy row."""
    device_id, code_x = captain_of_new_team(client)
    legacy = Entitlement(device_id=device_id, product_id=TEAM_YEARLY, team_code=code_x,
                         expires_at=datetime.utcnow() + timedelta(days=5)).save()
    if receipt.pop('stale', False):
        Entitlement(original_transaction_id='otid-1', product_id=TEAM_YEARLY, kind='team',
                    status='expired', device_id=device_id, app_account_token=device_id,
                    last_signed_at=NOW, expires_at=NOW - timedelta(days=1)).save()
    assert submit_receipt(client, device_id, **receipt).status_code == 200
    assert Entitlement.objects(pk=legacy.pk).first() is not None
    assert team_features_active(code_x)


def test_receipt_beaten_by_a_notification_still_absorbs_the_legacy_row(client):
    """S20B-1: DID_RENEW reached the server first, so the receipt is stale, but
    the row is active: the legacy row must still fold in, or one subscription
    could cover two teams (T11-04)."""
    device_id, code_x = captain_of_new_team(client)
    legacy = Entitlement(device_id=device_id, product_id=TEAM_YEARLY, team_code=code_x,
                         expires_at=datetime.utcnow() + timedelta(days=5)).save()
    notify(client, 'DID_RENEW', signed=NOW)
    assert submit_receipt(client, device_id, signed=NOW - timedelta(seconds=5)).status_code == 200
    assert Entitlement.objects(pk=legacy.pk).first() is None
    assert entitlement_for().team_code == code_x

    code_y = create_team(client, headers=headers_for(device_id))
    assert put_team(client, device_id, 'otid-1', code_y).status_code == 200
    assert team_features_active(code_y) and not team_features_active(code_x)


def test_receipt_keeps_its_own_team_when_absorbing_a_legacy_row(client):
    device_id, code_x = captain_of_new_team(client)
    code_y = create_team(client, headers=headers_for(device_id))
    Entitlement(device_id=device_id, product_id=TEAM_YEARLY, team_code=code_x,
                expires_at=datetime.utcnow() + timedelta(days=5)).save()
    Entitlement(original_transaction_id='otid-1', product_id=TEAM_YEARLY, kind='team',
                status='active', team_code=code_y, device_id=device_id,
                app_account_token=device_id,
                expires_at=datetime.utcnow() + timedelta(days=5)).save()
    assert submit_receipt(client, device_id).status_code == 200
    assert entitlement_for().team_code == code_y
    assert Entitlement.objects(device_id=device_id).count() == 1


def team_features_active(code):
    with flask_app.app_context():
        return team_features(code)[0]


# --- receipts: Plus and Team ---------------------------------------------------------

def test_plus_receipt_is_recorded_and_gates_nothing(client):
    device_id, code = captain_of_new_team(client)
    response = submit_receipt(client, device_id, original='plus-1', product=PLUS_YEARLY)
    assert response.status_code == 200
    body = response.get_json()
    assert body['plus']['product_id'] == PLUS_YEARLY
    assert body['plus']['status'] == 'active'
    assert body['team_subscriptions'] == []

    # Plus is device-level only: the team is still paywalled.
    assert client.get(f'/teams/{code}/live', headers=headers_for(device_id)).status_code == 402
    assert client.get(f'/teams/{code}', headers=headers_for(device_id)).get_json()[
        'team_features'] is False
    assert entitlement_for('plus-1').team_code is None


def test_plus_monthly_and_get_entitlements_shape(client):
    device_id = new_uuid()
    submit_receipt(client, device_id, original='plus-2', product=PLUS_MONTHLY)
    body = client.get(f'/devices/{device_id}/entitlements', headers=headers_for(device_id)).get_json()
    assert set(body['plus']) == {'product_id', 'status', 'expires_at', 'environment'}
    assert body['team_subscriptions'] == []


def test_team_receipt_auto_attaches_to_single_captained_team(client):
    device_id, code = captain_of_new_team(client)
    response = submit_receipt(client, device_id)
    assert response.status_code == 200
    [subscription] = response.get_json()['team_subscriptions']
    assert subscription['team_code'] == code
    assert subscription['original_transaction_id'] == 'otid-1'
    assert subscription['status'] == 'active'
    assert entitlement_for().team_code == code
    assert AuditLog.objects(action='team_subscription_attached', team_code=code).count() == 1


def test_team_receipt_does_not_auto_attach_with_two_teams_or_none(client):
    device_id, first_code = captain_of_new_team(client)
    second_code = create_team(client, headers=headers_for(device_id))
    join(client, device_id, second_code)  # a player of the second team, owner of both
    submit_receipt(client, device_id)
    assert entitlement_for().team_code is None  # owns/captains two teams: ambiguous

    lone_device = new_uuid()
    submit_receipt(client, lone_device, original='otid-2')
    assert entitlement_for('otid-2').team_code is None


def test_legacy_team_monthly_receipt_still_works(client):
    device_id, code = captain_of_new_team(client)
    submit_receipt(client, device_id, original='old-1', product=TEAM_MONTHLY)
    assert entitlement_for('old-1').team_code == code
    assert team_features_active(code)


def test_receipt_rejects_foreign_product_and_missing_original_id(client, app):
    device_id = new_uuid()
    assert submit_receipt(client, device_id, product='com.attacker.team.yearly').status_code == 400
    payload = json.loads(base64.urlsafe_b64decode(
        transaction_jws().split('.')[1] + '=='))
    payload.pop('originalTransactionId')
    response = client.post(f'/devices/{device_id}/receipt', json={'jws': _jws(payload)},
                           headers=headers_for(device_id))
    assert response.status_code == 400


def test_receipt_for_other_bundle_rejected(client):
    device_id = new_uuid()
    assert submit_receipt(client, device_id, bundle='com.other.app').status_code == 400


def test_older_receipt_does_not_overwrite_newer_state(client):
    device_id = new_uuid()
    submit_receipt(client, device_id, expires=NOW + timedelta(days=60), signed=NOW)
    submit_receipt(client, device_id, expires=NOW + timedelta(days=1), signed=NOW - timedelta(days=10))
    assert entitlement_for().expires_at > NOW + timedelta(days=50)


# --- attach / move / detach ---------------------------------------------------------------

def test_attach_rules_and_errors(client):
    payer, team_a = captain_of_new_team(client)
    submit_receipt(client, payer)  # unattached? -> auto-attached to team_a; detach first
    assert client.delete(f'/devices/{payer}/entitlements/otid-1/team',
                         headers=headers_for(payer)).status_code == 204
    assert entitlement_for().team_code is None

    # Unknown entitlement.
    assert put_team(client, payer, 'nope', team_a).status_code == 404

    # Not the payer.
    stranger, stranger_team = captain_of_new_team(client)
    forbidden = put_team(client, stranger, 'otid-1', stranger_team)
    assert forbidden.status_code == 403 and forbidden.get_json() == {'reason': 'not_payer'}

    # Payer is only a player of someone else's team.
    player_of = join(client, payer, stranger_team)
    not_captain = put_team(client, player_of, 'otid-1', stranger_team)
    assert not_captain.status_code == 403
    assert not_captain.get_json() == {'reason': 'not_team_captain'}

    # A Plus subscription cannot be attached.
    submit_receipt(client, payer, original='plus-1', product=PLUS_YEARLY)
    assert put_team(client, payer, 'plus-1', team_a).status_code == 400

    # Missing team_code / unknown team.
    assert client.put(f'/devices/{payer}/entitlements/otid-1/team', json={},
                      headers=headers_for(payer)).status_code == 400
    # Answered as for a team the payer does not captain (no existence oracle).
    assert put_team(client, payer, 'otid-1', 'NOSUCHTEAM').status_code == 403

    # Happy path, idempotent.
    assert put_team(client, payer, 'otid-1', team_a).status_code == 200
    assert put_team(client, payer, 'otid-1', team_a).status_code == 200
    # One audit row for the auto-attach on receipt, one for this manual attach.
    assert AuditLog.objects(action='team_subscription_attached', team_code=team_a).count() == 2


def test_attach_requires_active_and_uncovered_team(client):
    payer, team_a = captain_of_new_team(client)
    submit_receipt(client, payer, original='lapsed', expires=NOW - timedelta(days=1))
    inactive = put_team(client, payer, 'lapsed', team_a)
    assert inactive.status_code == 409
    assert inactive.get_json() == {'reason': 'entitlement_inactive'}

    grant_team_features(team_a)  # another active subscription already covers team_a
    submit_receipt(client, payer, original='second')
    covered = put_team(client, payer, 'second', team_a)
    assert covered.status_code == 409
    assert covered.get_json() == {'reason': 'team_already_covered'}


def test_move_to_another_team_audits_old_team_and_detach(client):
    payer, team_a = captain_of_new_team(client)
    team_b = create_team(client, headers=headers_for(payer))
    join(client, payer, team_b)
    submit_receipt(client, payer)
    assert put_team(client, payer, 'otid-1', team_a).status_code == 200
    moved = put_team(client, payer, 'otid-1', team_b)
    assert moved.status_code == 200
    assert moved.get_json()['team_subscriptions'][0]['team_code'] == team_b
    assert not team_features_active(team_a) and team_features_active(team_b)
    moved_row = AuditLog.objects(action='team_subscription_moved').first()
    assert moved_row.team_code == team_b and f'from={team_a}' in moved_row.detail

    assert client.delete(f'/devices/{payer}/entitlements/otid-1/team',
                         headers=headers_for(payer)).status_code == 204
    assert not team_features_active(team_b)
    assert AuditLog.objects(action='team_subscription_detached', team_code=team_b).count() == 1
    # Detaching again is an idempotent 204 with no second audit row.
    assert client.delete(f'/devices/{payer}/entitlements/otid-1/team',
                         headers=headers_for(payer)).status_code == 204
    assert AuditLog.objects(action='team_subscription_detached').count() == 1


def test_detach_requires_payer(client):
    payer, _ = captain_of_new_team(client)
    submit_receipt(client, payer)
    other, _ = captain_of_new_team(client)
    response = client.delete(f'/devices/{other}/entitlements/otid-1/team', headers=headers_for(other))
    assert response.status_code == 403 and response.get_json() == {'reason': 'not_payer'}


def test_attach_accepts_rotated_advertised_code(client):
    payer, team_code = captain_of_new_team(client)
    Team.objects(code=team_code).update_one(set__current_code='ADVERTISD')
    submit_receipt(client, payer, original='otid-9')
    entitlement_for('otid-9').update(unset__team_code=True)
    assert put_team(client, payer, 'otid-9', 'ADVERTISD').status_code == 200
    body = client.get(f'/devices/{payer}/entitlements', headers=headers_for(payer)).get_json()
    assert body['team_subscriptions'][0]['team_code'] == 'ADVERTISD'
    assert entitlement_for('otid-9').team_code == team_code  # stored by immutable code


# --- gating by the team's subscription -------------------------------------------------------

def _gated_requests(client, device_id, code, match_uuid, event_id):
    headers = headers_for(device_id)
    return {
        'live_get': client.get(f'/teams/{code}/live', headers=headers),
        'live_post': client.post(f'/devices/{device_id}/live', headers=headers,
                                 json={'team_code': code, 'match_uuid': match_uuid, 'sequence': 1}),
        'formation': client.get(f'/teams/{code}/formation', headers=headers),
        'events': client.get(f'/teams/{code}/events', headers=headers),
        'annotation': client.post(f'/matches/{match_uuid}/events/{event_id}/annotation',
                                  json={'label': 'nice'}, headers=headers),
        'comments_get': client.get(f'/matches/{match_uuid}/comments', headers=headers),
        'comments_post': client.post(f'/matches/{match_uuid}/comments', headers=headers,
                                     json={'id': new_uuid(), 'body': 'hi'}),
        'coach_stats': client.get(f'/teams/{code}/matches', headers=headers),
    }


def _seed_match(code, device_id):
    from match_tracks.models import Match
    match_uuid = new_uuid()
    Match(uuid=match_uuid, device_id=device_id, team_code=code,
          recorded_at=datetime.utcnow()).save()
    event_id = new_uuid()
    MatchEvent(event_uuid=event_id, match_uuid=match_uuid, team_code=code, device_id=device_id,
               kind='goalMine', date=datetime.utcnow(), provisional=False).save()
    return match_uuid, event_id


def test_every_member_of_attached_team_passes_gates_and_other_teams_get_402(client):
    from match_tracks.models import DeviceTeamMembership
    captain, code = captain_of_new_team(client)
    teammate = join(client, new_uuid(), code)
    # A coach, so the annotation write (coach or captain only) reaches the paywall.
    DeviceTeamMembership.objects(device_id=teammate, team_code=code).update(set__role='coach')
    other_captain, other_code = captain_of_new_team(client)
    match_uuid, event_id = _seed_match(code, captain)
    other_match, other_event = _seed_match(other_code, other_captain)

    # Before any subscription everything team-scoped is paywalled.
    for name, response in _gated_requests(client, teammate, code, match_uuid, event_id).items():
        if name == 'events':  # free for members; note/coach_label are gated instead
            assert response.status_code == 200
            continue
        assert response.status_code == 402, name
        assert response.get_json() == {'reason': 'team_subscription_required', 'paywall': 'team'}, name

    submit_receipt(client, captain)  # payer = captain, auto-attached to `code`

    for who in (captain, teammate):
        for name, response in _gated_requests(client, who, code, match_uuid, event_id).items():
            # formation answers 404 until matches exist; anything but 402/403 passed the gate
            assert response.status_code in (200, 201, 204, 404), (who, name, response.status_code)
            assert response.status_code != 404 or name == 'formation'

    # The other team is unaffected.
    for name, response in _gated_requests(client, other_captain, other_code,
                                          other_match, other_event).items():
        assert response.status_code == (200 if name == 'events' else 402), name


def test_gate_order_non_member_gets_403_not_402(client):
    captain, code = captain_of_new_team(client)
    match_uuid, event_id = _seed_match(code, captain)
    outsider = new_uuid()
    for name, response in _gated_requests(client, outsider, code, match_uuid, event_id).items():
        assert response.status_code == 403, name
        assert response.get_json()['reason'] == 'not_a_member', name


def test_free_routes_stay_free_without_a_team_subscription(client):
    captain, code = captain_of_new_team(client)
    headers = headers_for(captain)
    for path in (f'/teams/{code}', f'/teams/{code}/stats', f'/devices/{captain}/entitlements',
                 f'/devices/{captain}/export', f'/devices/{captain}/teams'):
        assert client.get(path, headers=headers).status_code == 200, path
    # lineup/next answer 404 until the captain sets them, but are never paywalled.
    for path in (f'/teams/{code}/lineup', f'/teams/{code}/next'):
        assert client.get(path, headers=headers).status_code in (200, 404), path


def test_team_view_reports_team_features(client):
    captain, code = captain_of_new_team(client)
    headers = headers_for(captain)
    before = client.get(f'/teams/{code}', headers=headers).get_json()
    assert before['team_features'] is False and before['team_features_until'] is None

    expires = datetime.utcnow() + timedelta(days=40)
    submit_receipt(client, captain, expires=expires)
    after = client.get(f'/teams/{code}', headers=headers).get_json()
    assert after['team_features'] is True
    assert after['team_features_until'] == expires.strftime('%Y-%m-%dT%H:%M:%SZ')

    # With enforcement disabled (dev) every team shows features.
    other_captain, other_code = captain_of_new_team(client)
    client.application.config['ENTITLEMENTS_ENFORCED'] = False
    assert client.get(f'/teams/{other_code}',
                      headers=headers_for(other_captain)).get_json()['team_features'] is True


def test_live_post_without_team_in_body_is_unchanged(client):
    device_id = new_uuid()
    response = client.post(f'/devices/{device_id}/live', headers=headers_for(device_id),
                           json={'match_uuid': new_uuid(), 'sequence': 1})
    assert response.status_code == 403  # as before: no team, no membership
    assert response.get_json() == {'reason': 'not_a_member'}


# --- App Store Server Notifications V2 ---------------------------------------------------

def test_notification_endpoint_is_public_and_validates_body(client):
    assert client.post('/appstore/notifications', json={}).status_code == 400
    assert client.post('/appstore/notifications', json={'signedPayload': 'garbage'}).status_code == 400


def test_subscribed_creates_unlinked_row_that_a_later_receipt_links(client):
    response = notify(client, 'SUBSCRIBED', subtype='INITIAL_BUY')
    assert response.status_code == 200
    row = entitlement_for()
    assert row.device_id is None and row.team_code is None
    assert row.status == 'active' and row.kind == 'team'
    assert row.environment == 'Sandbox' and row.last_signed_at is not None

    device_id, code = captain_of_new_team(client)
    submit_receipt(client, device_id, signed=NOW + timedelta(seconds=5))
    row = entitlement_for()
    assert row.device_id == device_id and row.team_code == code
    assert Entitlement.objects(original_transaction_id='otid-1').count() == 1


def test_unknown_product_is_recorded_without_creating_entitlement(client):
    uuid = new_uuid()
    response = notify(client, 'SUBSCRIBED', product='com.attacker.team.yearly', uuid=uuid)
    assert response.status_code == 200
    assert Entitlement.objects.count() == 0
    assert AppStoreNotification.objects(notification_uuid=uuid).count() == 1


def test_wrong_bundle_is_rejected_and_not_applied(client):
    response = notify(client, 'SUBSCRIBED', bundle='com.other.app')
    assert response.status_code == 400
    assert Entitlement.objects.count() == 0
    assert AppStoreNotification.objects.count() == 0


def test_duplicate_notification_uuid_is_a_noop(client):
    uuid = new_uuid()
    assert notify(client, 'SUBSCRIBED', uuid=uuid, signed=NOW).status_code == 200
    again = notify(client, 'EXPIRED', uuid=uuid, signed=NOW + timedelta(seconds=30))
    assert again.status_code == 200 and again.get_json() == {'status': 'duplicate'}
    assert entitlement_for().status == 'active'
    assert AppStoreNotification.objects.count() == 1


def test_older_signed_date_is_ignored(client):
    notify(client, 'DID_RENEW', signed=NOW, expires=NOW + timedelta(days=30))
    stale = notify(client, 'EXPIRED', signed=NOW - timedelta(minutes=5))
    assert stale.status_code == 200 and stale.get_json() == {'status': 'stale'}
    assert entitlement_for().status == 'active'
    assert AppStoreNotification.objects.count() == 2  # still recorded


def test_receipt_racing_a_newer_refund_cannot_restore_the_row(client, monkeypatch):
    """T11-08: the receipt read the row before a newer REFUND landed; its write
    must not overwrite the refund."""
    from match_tracks import entitlements
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10),
                   expires=NOW - timedelta(hours=1))  # stored as expired
    read_row = entitlements._entitlement_for

    def read_then_refund_lands(*arguments, **options):
        row = read_row(*arguments, **options)
        Entitlement.objects(pk=row.pk).update_one(
            set__status='refunded', set__last_signed_at=NOW + timedelta(minutes=1))
        return row

    monkeypatch.setattr(entitlements, '_entitlement_for', read_then_refund_lands)
    assert submit_receipt(client, captain, signed=NOW).status_code == 200
    row = entitlement_for()
    assert row.status == 'refunded' and not team_features_active(code)
    assert abs((row.last_signed_at - (NOW + timedelta(minutes=1))).total_seconds()) < 1

    # The same guard covers a notification that read the row before the refund.
    response = notify(client, 'DID_RENEW', signed=NOW + timedelta(seconds=30))
    assert response.get_json() == {'status': 'stale'}
    assert entitlement_for().status == 'refunded'


def test_stale_receipt_does_not_overwrite_product_or_kind(client):
    """T11-09: an older cached transaction must not undo a newer product change."""
    captain, _ = captain_of_new_team(client)
    notify(client, 'DID_RENEW', product=TEAM_YEARLY, signed=NOW)
    submit_receipt(client, captain, product=TEAM_MONTHLY, signed=NOW - timedelta(days=1))
    row = entitlement_for()
    assert row.product_id == TEAM_YEARLY and row.kind == 'team'
    assert row.device_id == captain  # the link itself still happens


def _status_after(client, notification_type, subtype=None, **options):
    notify(client, 'SUBSCRIBED', signed=NOW - timedelta(minutes=10))
    response = notify(client, notification_type, subtype=subtype, signed=NOW, **options)
    assert response.status_code == 200
    return entitlement_for()


def test_notification_transitions(client):
    row = _status_after(client, 'EXPIRED', 'VOLUNTARY', expires=NOW - timedelta(days=1))
    assert row.status == 'expired'


@pytest.mark.parametrize('notification_type,subtype,expected_status', [
    ('DID_RENEW', None, 'active'),
    ('DID_FAIL_TO_RENEW', None, 'billing_retry'),
    ('GRACE_PERIOD_EXPIRED', None, 'expired'),
    ('EXPIRED', 'BILLING_RETRY', 'expired'),
    ('EXPIRED', 'PRODUCT_NOT_FOR_SALE', 'expired'),
    ('REFUND', None, 'refunded'),
    ('REVOKE', None, 'revoked'),
])
def test_status_transitions(client, notification_type, subtype, expected_status):
    row = _status_after(client, notification_type, subtype)
    assert row.status == expected_status
    assert is_active(row) is (expected_status == 'active')
    if expected_status in ('refunded', 'revoked'):
        assert row.revoked_at is not None


def test_did_renew_extends_expiry(client):
    renewed_until = NOW + timedelta(days=365)
    row = _status_after(client, 'DID_RENEW', expires=renewed_until)
    assert abs((row.expires_at - renewed_until).total_seconds()) < 1


def test_grace_period_keeps_access_until_grace_ends(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10),
                   expires=NOW - timedelta(hours=1))
    # The receipt is already past expiry: attach manually wouldn't be allowed (inactive),
    # so the grace notification arrives for a team-attached subscription instead.
    entitlement_for().update(set__team_code=code)
    assert not team_features_active(code)

    grace_until = NOW + timedelta(days=6)
    notify(client, 'DID_FAIL_TO_RENEW', subtype='GRACE_PERIOD', signed=NOW,
           expires=NOW - timedelta(hours=1), grace_until=grace_until)
    row = entitlement_for()
    assert row.status == 'grace'
    assert abs((row.grace_until - grace_until).total_seconds()) < 1
    assert team_features_active(code)  # access continues during grace

    notify(client, 'GRACE_PERIOD_EXPIRED', signed=NOW + timedelta(days=7),
           expires=NOW - timedelta(hours=1))
    assert entitlement_for().status == 'expired'
    assert not team_features_active(code)


def test_billing_retry_without_grace_removes_access(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    assert team_features_active(code)
    notify(client, 'DID_FAIL_TO_RENEW', signed=NOW)
    assert entitlement_for().status == 'billing_retry'
    assert not team_features_active(code)


def test_refund_removes_access_and_reversal_restores_it(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    notify(client, 'REFUND', signed=NOW)
    assert entitlement_for().status == 'refunded' and not team_features_active(code)
    notify(client, 'REFUND_REVERSED', signed=NOW + timedelta(minutes=1),
           expires=NOW + timedelta(days=20))
    assert entitlement_for().status == 'active' and team_features_active(code)
    # A reversal of an already-lapsed term restores the row only as expired.
    notify(client, 'REFUND', signed=NOW + timedelta(minutes=2))
    notify(client, 'REFUND_REVERSED', signed=NOW + timedelta(minutes=3),
           expires=NOW - timedelta(days=2))
    assert entitlement_for().status == 'expired'


def test_refund_of_an_earlier_period_keeps_the_current_period(client):
    """T11-11: Apple refunded a past renewal, not the transaction granting access."""
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    response = notify(client, 'REFUND', signed=NOW, transaction='otid-1-earlier',
                      expires=NOW - timedelta(days=20))
    assert response.get_json() == {'status': 'earlier_transaction_refunded'}
    row = entitlement_for()
    assert row.status == 'active' and row.transaction_id == 'otid-1-tx'
    assert team_features_active(code)
    assert AppStoreNotification.objects(notification_type='REFUND').count() == 1

    # A refund naming another transaction that runs at least as long still revokes.
    notify(client, 'REFUND', signed=NOW + timedelta(seconds=1), transaction='otid-1-other',
           expires=NOW + timedelta(days=30))
    assert entitlement_for().status == 'refunded' and not team_features_active(code)


@pytest.mark.parametrize('notification_type, outcome', [
    ('REFUND_REVERSED', 'earlier_transaction_reversed'),
    ('REVOKE', 'earlier_transaction_revoked'),
])
def test_reversal_or_revoke_of_an_earlier_period_keeps_the_current_period(
        client, notification_type, outcome):
    """S20A-1: reversing a past period's refund must not restore that period."""
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    current = entitlement_for()
    notify(client, 'REFUND', signed=NOW, transaction='otid-1-earlier',
           expires=NOW - timedelta(days=20))
    response = notify(client, notification_type, signed=NOW + timedelta(minutes=1),
                      transaction='otid-1-earlier', expires=NOW - timedelta(days=20))
    assert response.get_json() == {'status': outcome}
    row = entitlement_for()
    assert row.status == 'active' and row.transaction_id == 'otid-1-tx'
    assert row.expires_at == current.expires_at
    assert team_features_active(code)


@pytest.mark.parametrize('revoked', [True, False])
def test_receipt_for_an_earlier_period_keeps_the_current_period(client, revoked):
    """S20A-2: a freshly signed older transaction, refunded or not, posted by
    the app never revokes the current period or moves its expiry back."""
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    current = entitlement_for()
    response = submit_receipt(client, captain, signed=NOW, transaction='otid-1-earlier',
                              expires=NOW - timedelta(days=20), revoked=revoked)
    assert response.status_code == 200
    row = entitlement_for()
    assert row.status == 'active' and row.transaction_id == 'otid-1-tx'
    assert row.expires_at == current.expires_at and row.revoked_at is None
    assert team_features_active(code)


def test_resubscribing_after_a_refund_applies_even_with_a_shorter_first_period(client):
    """S22-1: a refunded row keeps the refunded transaction's future expiry; a
    new purchase ending before it (offer code, monthly after yearly) must still
    restore the subscription."""
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10),
                   expires=NOW + timedelta(days=300))
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=5),
                   expires=NOW + timedelta(days=300), revoked=True)
    assert not team_features_active(code)
    submit_receipt(client, captain, signed=NOW, transaction='otid-1-resubscribe',
                   expires=NOW + timedelta(days=30))
    row = entitlement_for()
    assert row.status == 'active' and row.transaction_id == 'otid-1-resubscribe'
    assert team_features_active(code)


def test_receipt_for_a_newer_or_the_current_transaction_still_applies(client):
    """S20A-2 keeps Apple's semantics: a later period renews, and a revoked
    current transaction revokes."""
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    renewed_until = NOW + timedelta(days=60)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=5),
                   transaction='otid-1-renewal', expires=renewed_until)
    row = entitlement_for()
    assert row.transaction_id == 'otid-1-renewal'
    assert abs((row.expires_at - renewed_until).total_seconds()) < 1
    submit_receipt(client, captain, signed=NOW, transaction='otid-1-renewal',
                   expires=renewed_until, revoked=True)
    assert entitlement_for().status == 'revoked' and not team_features_active(code)


def test_renewal_status_and_extension(client):
    notify(client, 'SUBSCRIBED', signed=NOW - timedelta(minutes=10))
    notify(client, 'DID_CHANGE_RENEWAL_STATUS', subtype='AUTO_RENEW_DISABLED', signed=NOW)
    assert entitlement_for().auto_renew is False
    notify(client, 'DID_CHANGE_RENEWAL_STATUS', subtype='AUTO_RENEW_ENABLED',
           signed=NOW + timedelta(seconds=1))
    assert entitlement_for().auto_renew is True

    extended = NOW + timedelta(days=90)
    notify(client, 'RENEWAL_EXTENDED', signed=NOW + timedelta(seconds=2), expires=extended)
    assert abs((entitlement_for().expires_at - extended).total_seconds()) < 1


@pytest.mark.parametrize('notification_type', [
    'TEST', 'DID_CHANGE_RENEWAL_PREF', 'OFFER_REDEEMED', 'PRICE_INCREASE', 'SOMETHING_NEW'])
def test_record_only_notifications_change_nothing(client, notification_type):
    uuid = new_uuid()
    response = notify(client, notification_type, uuid=uuid)
    assert response.status_code == 200
    assert Entitlement.objects.count() == 0
    assert AppStoreNotification.objects(notification_uuid=uuid).first().notification_type == notification_type


def test_summary_notification_is_acknowledged_and_changes_nothing(client, caplog):
    """T11-13: RENEWAL_EXTENSION/SUMMARY carries ``summary``, not ``data``."""
    notify(client, 'SUBSCRIBED', signed=NOW - timedelta(minutes=10))
    before = entitlement_for().to_mongo().to_dict()
    uuid = new_uuid()
    payload = {'notificationType': 'RENEWAL_EXTENSION', 'subtype': 'SUMMARY',
               'notificationUUID': uuid, 'signedDate': _milliseconds(NOW),
               'summary': {'bundleId': BUNDLE, 'environment': 'Sandbox',
                           'requestIdentifier': new_uuid(), 'succeededCount': 1}}
    with caplog.at_level('INFO'):
        response = client.post('/appstore/notifications', json={'signedPayload': _jws(payload)})
    assert response.status_code == 200
    assert entitlement_for().to_mongo().to_dict() == before
    assert AppStoreNotification.objects(notification_uuid=uuid).count() == 1
    assert 'RENEWAL_EXTENSION/SUMMARY is not handled' in caplog.text

    payload.update(notificationUUID=new_uuid(), summary={'bundleId': 'com.other.app'})
    assert client.post('/appstore/notifications',
                       json={'signedPayload': _jws(payload)}).status_code == 400


def test_upgrade_preference_change_is_acknowledged_and_logged(client, caplog):
    """T11-10 (decision: acknowledge, do not apply): the row is left unchanged."""
    notify(client, 'SUBSCRIBED', product=TEAM_MONTHLY, signed=NOW - timedelta(minutes=10))
    before = entitlement_for().to_mongo().to_dict()
    with caplog.at_level('INFO'):
        response = notify(client, 'DID_CHANGE_RENEWAL_PREF', subtype='UPGRADE',
                          product=TEAM_YEARLY, expires=NOW + timedelta(days=365))
    assert response.status_code == 200
    assert entitlement_for().to_mongo().to_dict() == before
    assert 'DID_CHANGE_RENEWAL_PREF/UPGRADE is not handled' in caplog.text


def test_family_shared_transactions_grant_nothing(client):
    """T11-12: Family Sharing is off for 1.0."""
    captain, code = captain_of_new_team(client)
    response = submit_receipt(client, captain, ownership='FAMILY_SHARED')
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'family_shared_not_supported'}
    assert Entitlement.objects.count() == 0 and not team_features_active(code)

    uuid = new_uuid()
    response = notify(client, 'SUBSCRIBED', ownership='FAMILY_SHARED', uuid=uuid)
    assert response.status_code == 200
    assert response.get_json() == {'status': 'family_shared_not_supported'}
    assert Entitlement.objects.count() == 0
    assert AppStoreNotification.objects(notification_uuid=uuid).count() == 1

    # The purchaser's own transaction still grants.
    assert submit_receipt(client, captain, ownership='PURCHASED').status_code == 200
    assert team_features_active(code)


def test_test_notification_without_data_is_rejected(client):
    # data.bundleId is required on every notification, TEST included.
    payload = {'notificationType': 'TEST', 'notificationUUID': new_uuid(),
               'signedDate': _milliseconds(NOW)}
    assert client.post('/appstore/notifications',
                       json={'signedPayload': _jws(payload)}).status_code == 400


def test_notification_updates_a_linked_attached_subscription(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, signed=NOW - timedelta(minutes=10))
    assert team_features_active(code)
    notify(client, 'EXPIRED', signed=NOW, expires=NOW - timedelta(minutes=1))
    assert not team_features_active(code)
    row = entitlement_for()
    assert row.device_id == captain and row.team_code == code  # link untouched


def test_bad_signature_is_rejected_and_good_one_accepted(client, app, tmp_path):
    cryptography = pytest.importorskip('cryptography')
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.x509.oid import NameOID

    def make_certificate(subject_name, signing_key, public_key, issuer_name, is_ca,
                         marker_oid=None):
        builder = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_name)]))
                .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
                .public_key(public_key).serial_number(x509.random_serial_number())
                .not_valid_before(datetime.utcnow() - timedelta(days=1))
                .not_valid_after(datetime.utcnow() + timedelta(days=30))
                .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True))
        if marker_oid:
            builder = builder.add_extension(
                x509.UnrecognizedExtension(x509.ObjectIdentifier(marker_oid), b'\x05\x00'),
                critical=False)
        return builder.sign(signing_key, hashes.SHA256())

    root_key = ec.generate_private_key(ec.SECP256R1())
    intermediate_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    root = make_certificate('Test Root', root_key, root_key.public_key(), 'Test Root', True)
    intermediate = make_certificate('Test Intermediate', root_key, intermediate_key.public_key(),
                                    'Test Root', True, '1.2.840.113635.100.6.2.1')
    leaf = make_certificate('Test Leaf', intermediate_key, leaf_key.public_key(),
                            'Test Intermediate', False, '1.2.840.113635.100.6.11.1')
    roots_path = tmp_path / 'root.pem'
    roots_path.write_bytes(root.public_bytes(serialization.Encoding.PEM))

    def sign(payload):
        header = _b64url(json.dumps({'alg': 'ES256', 'x5c': [
            base64.b64encode(leaf.public_bytes(serialization.Encoding.DER)).decode(),
            base64.b64encode(intermediate.public_bytes(serialization.Encoding.DER)).decode(),
            base64.b64encode(root.public_bytes(serialization.Encoding.DER)).decode()]}).encode())
        body = _b64url(json.dumps(payload).encode())
        r, s = decode_dss_signature(leaf_key.sign(f'{header}.{body}'.encode(),
                                                  ec.ECDSA(hashes.SHA256())))
        return f'{header}.{body}.{_b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}'

    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
    app.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = str(roots_path)
    try:
        # Nested JWS strings are only checked by the same verifier, so sign every layer.
        payload = notification_payload('SUBSCRIBED', with_transaction=False)
        payload['data']['signedTransactionInfo'] = sign(json.loads(base64.urlsafe_b64decode(
            transaction_jws().split('.')[1] + '==')))
        good = sign(payload)
        assert client.post('/appstore/notifications',
                           json={'signedPayload': good}).status_code == 200
        assert entitlement_for().status == 'active'

        tampered_payload = notification_payload('REVOKE', with_transaction=False)
        tampered_payload['data']['signedTransactionInfo'] = payload['data']['signedTransactionInfo']
        header, _, signature = good.split('.')
        tampered = f'{header}.{_b64url(json.dumps(tampered_payload).encode())}.{signature}'
        assert client.post('/appstore/notifications',
                           json={'signedPayload': tampered}).status_code == 400
        assert entitlement_for().status == 'active'

        # A payload signed by an untrusted key (not chaining to the pinned root) is refused too.
        rogue_key = ec.generate_private_key(ec.SECP256R1())
        rogue = make_certificate('Rogue', rogue_key, rogue_key.public_key(), 'Rogue', True)
        header = _b64url(json.dumps({'alg': 'ES256', 'x5c': [
            base64.b64encode(rogue.public_bytes(serialization.Encoding.DER)).decode()]}).encode())
        body = _b64url(json.dumps(payload).encode())
        r, s = decode_dss_signature(rogue_key.sign(f'{header}.{body}'.encode(),
                                                   ec.ECDSA(hashes.SHA256())))
        forged = f'{header}.{body}.{_b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}'
        assert client.post('/appstore/notifications',
                           json={'signedPayload': forged}).status_code == 400
    finally:
        app.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = None


def test_notification_without_pinned_roots_is_503_so_apple_retries(client, app):
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
    payload = notification_payload('SUBSCRIBED')
    assert client.post('/appstore/notifications',
                       json={'signedPayload': _jws(payload)}).status_code == 503


# --- device deletion and export -------------------------------------------------------------

def test_device_deletion_removes_plus_and_detaches_team_subscription(client):
    captain, code = captain_of_new_team(client)
    teammate = join(client, new_uuid(), code)
    submit_receipt(client, captain)
    submit_receipt(client, captain, original='plus-1', product=PLUS_YEARLY)
    assert client.get(f'/teams/{code}/events', headers=headers_for(teammate)).status_code == 200

    assert client.delete(f'/devices/{captain}', headers=headers_for(captain)).status_code == 202
    assert Entitlement.objects(device_id=captain).count() == 0
    assert Entitlement.objects(app_account_token=captain).count() == 0
    for original in ('otid-1', 'plus-1'):  # Apple's state stays, unlinked (S28-2)
        row = entitlement_for(original)
        assert row.device_id is None and row.team_code is None
        assert row.device_erased_at is not None
    assert not team_features_active(code)
    assert client.get(f'/teams/{code}/events', headers=headers_for(teammate)).status_code == 200
    assert client.get(f'/teams/{code}/live', headers=headers_for(teammate)).status_code == 402
    assert AuditLog.objects(action='team_subscription_detached', team_code=code).count() == 1


def _notify_with_token(client, notification_type, token, **options):
    payload = notification_payload(notification_type, **options)
    payload['data']['signedTransactionInfo'] = transaction_jws(
        options.get('original', 'otid-1'), expires=options.get('expires'),
        signed=options.get('signed'), token=token)
    return client.post('/appstore/notifications', json={'signedPayload': _jws(payload)})


@pytest.mark.parametrize('claimed', [True, False], ids=['claimed', 'notification-only'])
def test_notification_after_erasure_does_not_relink_the_erased_device(client, claimed):
    device_id = new_uuid()
    if claimed:
        submit_receipt(client, device_id, product=PLUS_YEARLY)
    else:
        ensure_device_secret(device_id)
        _notify_with_token(client, 'SUBSCRIBED', device_id)
    assert entitlement_for().app_account_token == device_id

    assert client.delete(f'/devices/{device_id}', headers=headers_for(device_id)).status_code == 202
    response = _notify_with_token(client, 'DID_RENEW', device_id,
                                  expires=NOW + timedelta(days=60),
                                  signed=NOW + timedelta(minutes=1))
    assert response.get_json()['status'] == 'applied'

    row = entitlement_for()
    assert row.device_id is None and row.app_account_token is None
    assert row.expires_at > NOW + timedelta(days=59)  # Apple's state still applied
    assert Entitlement.objects(app_account_token=device_id).count() == 0


def test_receipt_after_erasure_does_not_store_the_erased_token(client):
    device_id = new_uuid()
    submit_receipt(client, device_id, product=PLUS_YEARLY)
    assert client.delete(f'/devices/{device_id}', headers=headers_for(device_id)).status_code == 202
    # Another device restoring the purchase is still bound by the token...
    other = new_uuid()
    assert submit_receipt(client, other, product=PLUS_YEARLY,
                          token=device_id).status_code == 403
    # ...and the token's own device restoring it links it again by choice,
    # but the erased id is not written back as the binding token.
    assert submit_receipt(client, device_id, product=PLUS_YEARLY,
                          signed=NOW + timedelta(minutes=1)).status_code == 200
    assert entitlement_for().app_account_token is None


def test_reinstalled_erased_device_restoring_its_purchase_links_it_again(client):
    """Intended (S32-L4): erasure unlinks the row; the same device id restoring
    the purchase is the user asking for it back, so the row is linked to that
    device again. It stays marked erased, so its token is never written back."""
    device_id = new_uuid()
    submit_receipt(client, device_id, product=PLUS_YEARLY)
    assert client.delete(f'/devices/{device_id}', headers=headers_for(device_id)).status_code == 202
    assert entitlement_for().device_id is None

    ensure_device_secret(device_id)  # the reinstalled app registers the same id again
    assert submit_receipt(client, device_id, product=PLUS_YEARLY,
                          signed=NOW + timedelta(minutes=1)).status_code == 200

    row = entitlement_for()
    assert row.device_id == device_id
    assert row.device_erased_at is not None and row.app_account_token is None
    listed = client.get(f'/devices/{device_id}/entitlements',
                        headers=headers_for(device_id)).get_json()
    assert listed['plus']['product_id'] == PLUS_YEARLY and listed['plus']['status'] == 'active'


def test_token_less_purchase_is_not_claimable_after_erasure(client, admin_headers):
    """S32-2: with no appAccountToken nothing ties an erased row to a device, so
    no device may claim it by receipt; the operator payer route restores it."""
    payer, other = new_uuid(), new_uuid()
    submit_receipt(client, payer, product=PLUS_YEARLY, token=None)
    assert submit_receipt(client, other, product=PLUS_YEARLY, token=None).status_code == 403
    assert client.delete(f'/devices/{payer}', headers=headers_for(payer)).status_code == 202

    for device_id in (other, payer):  # not even the erased id, reinstalled
        ensure_device_secret(device_id)
        response = submit_receipt(client, device_id, product=PLUS_YEARLY, token=None,
                                  signed=NOW + timedelta(minutes=1))
        assert response.status_code == 403
        assert response.get_json()['reason'] == 'subscription_claimed'
    assert entitlement_for().device_id is None

    response = client.post('/operator/entitlements/otid-1/payer', headers=admin_headers,
                           json={'device_id': payer, 'reason': 'restore after erasure'})
    assert response.status_code == 200
    assert entitlement_for().device_id == payer


def test_export_includes_reworked_entitlements(client):
    captain, code = captain_of_new_team(client)
    Team.objects(code=code).update_one(set__current_code='ADVERTISD')
    submit_receipt(client, captain)
    submit_receipt(client, captain, original='plus-1', product=PLUS_MONTHLY)
    export = client.get(f'/devices/{captain}/export', headers=headers_for(captain)).get_json()
    by_id = {row['original_transaction_id']: row for row in export['entitlements']}
    assert by_id['otid-1']['kind'] == 'team' and by_id['otid-1']['team_code'] == 'ADVERTISD'
    assert by_id['otid-1']['status'] == 'active' and by_id['otid-1']['device_id'] == captain
    assert by_id['plus-1']['kind'] == 'plus' and by_id['plus-1'].get('team_code') is None


def test_restore_on_new_device_detaches_team_it_cannot_manage(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain)
    assert entitlement_for().team_code == code
    reinstalled = new_uuid()
    response = client.post(
        f'/devices/{reinstalled}/entitlements/otid-1/transfer',
        json={'from_device_id': captain, 'from_device_secret': ensure_device_secret(captain)},
        headers=headers_for(reinstalled))
    assert response.status_code == 200
    row = entitlement_for()
    assert row.device_id == reinstalled and row.team_code is None
    assert not team_features_active(code)
