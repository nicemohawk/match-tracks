"""Purchase binding: a StoreKit transaction only links to the device whose id is
its ``appAccountToken``; legacy token-less purchases go to the first claimer.
Also the device-to-device transfer and the operator payer reassignment.
"""

from datetime import timedelta

import pytest

from match_tracks.models import AuditLog, DeviceSecret, RefusedReceipt
from tests.conftest import ensure_device_secret
from tests.helpers import new_uuid
from tests.test_entitlements_v4 import (NOW, captain_of_new_team, entitlement_for,
                                        headers_for, submit_receipt, unsigned_receipts)  # noqa: F401

CONNECTED = 'otid-1'


def transfer(client, new_device, original=CONNECTED, **body):
    return client.post(f'/devices/{new_device}/entitlements/{original}/transfer',
                       json=body, headers=headers_for(new_device))


def proof(old_device, secret=None):
    return {'from_device_id': old_device,
            'from_device_secret': secret or ensure_device_secret(old_device)}


# --- receipts with an appAccountToken ----------------------------------------------

def test_token_equal_to_device_links_and_is_stored_lowercase(client):
    device = new_uuid()
    response = submit_receipt(client, device, token=device.upper())
    assert response.status_code == 200
    row = entitlement_for()
    assert row.device_id == device and row.app_account_token == device


def test_token_mismatch_is_403_and_links_nothing(client):
    owner, intruder = new_uuid(), new_uuid()
    response = submit_receipt(client, intruder, token=owner)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'account_token_mismatch'}
    assert entitlement_for() is None


def test_replay_of_another_devices_transaction_keeps_payer_and_team(client):
    captain, code = captain_of_new_team(client)
    assert submit_receipt(client, captain).status_code == 200
    assert entitlement_for().team_code == code
    thief = new_uuid()
    response = submit_receipt(client, thief, token=captain, signed=NOW + timedelta(minutes=1))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'account_token_mismatch'}
    row = entitlement_for()
    assert row.device_id == captain and row.team_code == code


def test_refresh_by_linked_device_is_ok(client):
    device = new_uuid()
    submit_receipt(client, device)
    assert submit_receipt(client, device, signed=NOW + timedelta(minutes=1)).status_code == 200


def test_conflicting_token_on_same_original_transaction_is_409(client):
    device, other = new_uuid(), new_uuid()
    submit_receipt(client, device)
    response = submit_receipt(client, other, signed=NOW + timedelta(minutes=1))
    assert response.status_code == 409
    assert response.get_json() == {'reason': 'account_token_conflict'}
    row = entitlement_for()
    assert row.device_id == device and row.app_account_token == device


def test_row_moved_by_operator_goes_back_only_when_an_operator_moves_it_again(
        client, admin_headers):
    purchaser, other = new_uuid(), new_uuid()

    def move_payer(device_id):
        assert client.post(f'/operator/entitlements/{CONNECTED}/payer', headers=admin_headers,
                           json={'device_id': device_id, 'reason': 'support case'}
                           ).status_code == 200

    submit_receipt(client, purchaser)
    move_payer(other)
    refused = submit_receipt(client, purchaser, signed=NOW + timedelta(minutes=1))
    assert (refused.status_code, refused.get_json()) == (403, {'reason': 'account_token_mismatch'})
    assert entitlement_for().device_id == other
    # Recorded, so support can see the purchaser's claim and undo a wrong move.
    assert RefusedReceipt.objects.get().device_id == purchaser
    assert submit_receipt(client, other, token=purchaser,
                          signed=NOW + timedelta(minutes=2)).status_code == 200

    move_payer(purchaser)
    assert submit_receipt(client, purchaser, signed=NOW + timedelta(minutes=3)).status_code == 200
    # As if never moved: erased and reinstalled with the same id, it can restore.
    client.delete(f'/devices/{purchaser}', headers=headers_for(purchaser))
    assert submit_receipt(client, purchaser, signed=NOW + timedelta(minutes=4)).status_code == 200
    assert entitlement_for().device_id == purchaser


def test_moved_row_cannot_be_taken_by_a_third_device(client, admin_headers):
    purchaser, other, thief = new_uuid(), new_uuid(), new_uuid()
    submit_receipt(client, purchaser)
    client.post(f'/operator/entitlements/{CONNECTED}/payer',
                json={'device_id': other, 'reason': 'support case'}, headers=admin_headers)
    response = submit_receipt(client, thief, token=purchaser)
    assert response.status_code == 403
    assert entitlement_for().device_id == other


# --- legacy token-less purchases ------------------------------------------------------

def test_legacy_first_claim_wins_and_second_device_gets_403(client):
    first, second = new_uuid(), new_uuid()
    assert submit_receipt(client, first, token='').status_code == 200
    row = entitlement_for()
    assert row.device_id == first and row.app_account_token is None
    assert row.claimed_without_token is True
    response = submit_receipt(client, second, token='', signed=NOW + timedelta(minutes=1))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'subscription_claimed'}
    assert entitlement_for().device_id == first
    assert submit_receipt(client, first, token='',
                          signed=NOW + timedelta(minutes=2)).status_code == 200


def test_racing_token_less_claims_link_only_the_first(client, monkeypatch):
    """S12B-3: the other submitter claimed the row after this request read it."""
    from match_tracks import entitlements
    from match_tracks.models import Entitlement
    winner, loser = new_uuid(), new_uuid()
    read_row = entitlements._entitlement_for

    def read_then_winner_claims(*arguments, **options):
        row = read_row(*arguments, **options)
        Entitlement.objects(pk=row.pk).update_one(set__device_id=winner,
                                                  set__claimed_without_token=True)
        return row

    monkeypatch.setattr(entitlements, '_entitlement_for', read_then_winner_claims)
    response = submit_receipt(client, loser, token='')
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'subscription_claimed'}
    assert entitlement_for().device_id == winner


def test_legacy_denied_claim_keeps_team_attachment(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, token='')
    assert entitlement_for().team_code == code
    submit_receipt(client, new_uuid(), token='')
    assert entitlement_for().team_code == code


def test_stripping_the_token_does_not_open_a_claim(client):
    owner, thief = new_uuid(), new_uuid()
    submit_receipt(client, owner)
    response = submit_receipt(client, thief, token='', signed=NOW + timedelta(minutes=1))
    assert response.status_code == 403
    assert entitlement_for().device_id == owner


# --- notifications ---------------------------------------------------------------------

def test_notification_created_row_binds_receipt_to_token_device(client):
    purchaser, wrong = new_uuid(), new_uuid()
    from tests import test_entitlements_v4 as v4
    payload = v4.notification_payload('SUBSCRIBED')
    transaction = v4.transaction_jws(token=purchaser, signed=NOW)
    payload['data']['signedTransactionInfo'] = transaction
    assert client.post('/appstore/notifications',
                       json={'signedPayload': v4._jws(payload)}).status_code == 200
    row = entitlement_for()
    assert row.device_id is None and row.app_account_token == purchaser

    denied = submit_receipt(client, wrong, token=purchaser)
    assert denied.status_code == 403
    assert denied.get_json() == {'reason': 'account_token_mismatch'}
    assert entitlement_for().device_id is None

    assert submit_receipt(client, purchaser).status_code == 200
    assert entitlement_for().device_id == purchaser


def _notify_with_token(client, token, **options):
    from tests import test_entitlements_v4 as v4
    payload = v4.notification_payload('DID_RENEW', **options)
    payload['data']['signedTransactionInfo'] = v4.transaction_jws(
        token=token, expires=NOW + timedelta(days=90), signed=options.get('signed') or NOW)
    return client.post('/appstore/notifications', json={'signedPayload': v4._jws(payload)})


def test_notification_with_conflicting_token_is_recorded_not_applied(client):
    from match_tracks.models import AppStoreNotification
    device = new_uuid()
    submit_receipt(client, device)
    before = entitlement_for().expires_at
    response = _notify_with_token(client, new_uuid(), signed=NOW + timedelta(minutes=5))
    assert response.status_code == 200
    assert response.get_json() == {'status': 'token_conflict'}
    assert entitlement_for().expires_at == before
    assert AppStoreNotification.objects.count() == 1


def test_notification_never_changes_the_payer(client):
    device = new_uuid()
    submit_receipt(client, device)
    response = _notify_with_token(client, device, signed=NOW + timedelta(minutes=5))
    assert response.get_json() == {'status': 'applied'}
    assert entitlement_for().device_id == device


# --- transfer ---------------------------------------------------------------------------

def test_transfer_happy_path_moves_payer_audits_and_keeps_token(client):
    old = new_uuid()
    submit_receipt(client, old)
    new = new_uuid()
    response = transfer(client, new, **proof(old))
    assert response.status_code == 200
    assert response.get_json()['team_subscriptions'][0]['original_transaction_id'] == CONNECTED
    row = entitlement_for()
    assert row.device_id == new and row.app_account_token == old
    entry = AuditLog.objects(action='subscription_transferred').first()
    assert entry.subject_device_id == new and old in entry.detail
    assert ensure_device_secret(old) not in entry.detail
    # Later receipts from the new device succeed (row linked to it).
    assert submit_receipt(client, new, token=old,
                          signed=NOW + timedelta(minutes=1)).status_code == 200


def test_old_device_cannot_claim_back_a_transferred_subscription(client):
    """S12B-1: the old device keeps its Keychain and resubmits after the transfer."""
    old, new = new_uuid(), new_uuid()
    submit_receipt(client, old)
    assert transfer(client, new, **proof(old)).status_code == 200
    response = submit_receipt(client, old, signed=NOW + timedelta(minutes=1))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'account_token_mismatch'}
    assert entitlement_for().device_id == new
    assert submit_receipt(client, new, token=old,
                          signed=NOW + timedelta(minutes=2)).status_code == 200


def test_transfer_of_an_unknown_subscription_reveals_nothing(client):
    """S12B-2: junk proof gets the same 403 whether or not the id exists."""
    payer, prober = new_uuid(), new_uuid()
    submit_receipt(client, payer)
    junk = {'from_device_id': new_uuid(), 'from_device_secret': 'junk'}
    known = transfer(client, prober, **junk)
    unknown = transfer(client, prober, original='otid-unknown', **junk)
    assert known.status_code == unknown.status_code == 403
    assert known.get_json() == unknown.get_json() == {'reason': 'transfer_proof_invalid'}
    # With valid proof, an unknown id reads like someone else's subscription.
    response = transfer(client, prober, original='otid-unknown', **proof(new_uuid()))
    assert response.status_code == 403 and response.get_json() == {'reason': 'not_payer'}


def test_transfer_wrong_secret(client):
    old = new_uuid()
    submit_receipt(client, old)
    new = new_uuid()
    response = transfer(client, new, **proof(old, secret='nope'))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'transfer_proof_invalid'}
    assert entitlement_for().device_id == old


def test_transfer_revoked_old_secret(client):
    old = new_uuid()
    submit_receipt(client, old)
    secret = ensure_device_secret(old)
    DeviceSecret.objects(device_id=old).update_one(set__revoked_at=NOW)
    response = transfer(client, new_uuid(), **proof(old, secret))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'device_secret_revoked'}
    assert entitlement_for().device_id == old


def test_transfer_requires_old_device_to_be_payer(client):
    payer, bystander = new_uuid(), new_uuid()
    submit_receipt(client, payer)
    response = transfer(client, new_uuid(), **proof(bystander))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_payer'}
    assert entitlement_for().device_id == payer


def test_transfer_detaches_team_new_device_cannot_manage(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain)
    assert entitlement_for().team_code == code
    new = new_uuid()
    assert transfer(client, new, **proof(captain)).status_code == 200
    row = entitlement_for()
    assert row.device_id == new and row.team_code is None
    assert AuditLog.objects(team_code=code, action='team_subscription_detached').count() == 1


def test_transfer_requires_caller_to_be_the_new_device(client):
    old = new_uuid()
    submit_receipt(client, old)
    new, someone_else = new_uuid(), new_uuid()
    response = client.post(f'/devices/{new}/entitlements/{CONNECTED}/transfer',
                           json=proof(old), headers=headers_for(someone_else))
    assert response.status_code == 403


# --- operator reassignment -----------------------------------------------------------------

def test_operator_reassigns_payer_with_audit_and_detach(client, bare_client, admin_headers):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, token='')
    target = new_uuid()
    response = bare_client.post(f'/operator/entitlements/{CONNECTED}/payer',
                                json={'device_id': target, 'reason': 'wrong claimant'},
                                headers=admin_headers)
    assert response.status_code == 200
    row = entitlement_for()
    assert row.device_id == target and row.team_code is None
    entry = AuditLog.objects(action='subscription_payer_reassigned').first()
    assert 'wrong claimant' in entry.detail and entry.subject_device_id == target


@pytest.mark.parametrize('body,reason', [
    ({'device_id': 'nope', 'reason': 'x'}, 'invalid_device_id'),
    ({'device_id': new_uuid()}, 'reason_required'),
])
def test_operator_reassign_validates_body(bare_client, client, admin_headers, body, reason):
    submit_receipt(client, new_uuid())
    response = bare_client.post(f'/operator/entitlements/{CONNECTED}/payer',
                                json=body, headers=admin_headers)
    assert response.status_code == 400 and response.get_json() == {'reason': reason}


def test_operator_reassign_unknown_entitlement_is_404(bare_client, admin_headers):
    response = bare_client.post('/operator/entitlements/missing/payer',
                                json={'device_id': new_uuid(), 'reason': 'x'},
                                headers=admin_headers)
    assert response.status_code == 404


def test_device_credential_cannot_reassign_payer(client, bare_client):
    device = new_uuid()
    submit_receipt(client, device)
    response = bare_client.post(
        f'/operator/entitlements/{CONNECTED}/payer',
        json={'device_id': device, 'reason': 'x'},
        headers={'X-Device-ID': device, 'X-Device-Secret': ensure_device_secret(device)})
    assert response.status_code in (401, 403)
    response = bare_client.post(f'/operator/entitlements/{CONNECTED}/payer',
                                json={'device_id': device, 'reason': 'x'})
    assert response.status_code == 401


# --- export -----------------------------------------------------------------------------------

def test_export_includes_token_for_own_rows_only(client):
    device = new_uuid()
    submit_receipt(client, device)
    other = new_uuid()
    submit_receipt(client, other, original='otid-2')
    body = client.get(f'/devices/{device}/export', headers=headers_for(device)).get_json()
    rows = body['entitlements']
    assert len(rows) == 1 and rows[0]['app_account_token'] == device
    assert other not in str(body)
