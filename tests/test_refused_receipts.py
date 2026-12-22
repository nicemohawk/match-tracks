"""Signed receipts refused because the subscription is another device's, and the
operator payer route that shows them (docs/SUPPORT_RECOVERY.md)."""

from datetime import timedelta

import pytest

from match_tracks import entitlements
from match_tracks.models import AuditLog, Entitlement, RefusedReceipt
from tests.helpers import new_uuid
from tests.test_entitlements_v4 import (NOW, captain_of_new_team, headers_for, join,
                                        submit_receipt, unsigned_receipts)  # noqa: F401


def _move_payer(bare_client, admin_headers, device_id, **body):
    return bare_client.post('/operator/entitlements/otid-1/payer', headers=admin_headers,
                            json={'device_id': device_id, 'reason': 'ticket 1', **body})


@pytest.mark.parametrize('first_token,second_token,reason', [
    ('first', 'first', 'account_token_mismatch'),
    ('first', 'second', 'account_token_conflict'),
    ('', '', 'subscription_claimed'),
])
def test_a_refusal_is_recorded_once_with_its_latest_time(
        client, first_token, second_token, reason):
    devices = {'first': new_uuid(), 'second': new_uuid(), '': ''}
    submit_receipt(client, devices['first'], token=devices[first_token])
    assert RefusedReceipt.objects.count() == 0
    for _ in range(2):
        refused = submit_receipt(client, devices['second'], token=devices[second_token])
        assert refused.get_json() == {'reason': reason}
        record = RefusedReceipt.objects.get()
        assert record.refused_at > NOW - timedelta(minutes=1)
        RefusedReceipt.objects.update(set__refused_at=NOW - timedelta(days=5))
    assert set(record.to_mongo()) == {
        '_id', 'original_transaction_id', 'device_id', 'reason', 'refused_at'}
    assert (record.original_transaction_id, record.device_id, record.reason) == (
        'otid-1', devices['second'], reason)


def test_receipts_refused_for_any_other_reason_are_not_recorded(app, client):
    owner, other = new_uuid(), new_uuid()
    submit_receipt(client, owner)
    for options in ({'product': 'com.example.other'}, {'ownership': 'FAMILY_SHARED'},
                    {'environment': 'Xcode'}):
        assert submit_receipt(client, other, token=owner, **options).status_code in (400, 403)
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False  # the signature is now checked, and fails
    assert submit_receipt(client, other, token=owner).get_json()['reason'] in (
        'invalid_receipt', 'verifier_unavailable')
    assert RefusedReceipt.objects.count() == 0


def test_payer_dry_run_shows_the_refusal_and_the_detach_and_writes_nothing(
        client, bare_client, admin_headers):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain)
    new_phone = new_uuid()
    before = Entitlement.objects.get().to_mongo(), AuditLog.objects.count()

    unproven = _move_payer(bare_client, admin_headers, new_phone, dry_run=True)
    assert unproven.status_code == 200
    assert unproven.get_json() == {
        'dry_run': True, 'original_transaction_id': 'otid-1',
        'previous_device_id': captain, 'device_id': new_phone,
        'team_code': None, 'detaches_team': True, 'refused_receipts': []}
    submit_receipt(client, new_phone, token=captain)
    submit_receipt(client, new_uuid(), token=captain)  # another device's refusal isn't shown
    proven = _move_payer(bare_client, admin_headers, new_phone, dry_run=True).get_json()
    assert [row['reason'] for row in proven['refused_receipts']] == ['account_token_mismatch']
    assert proven['refused_receipts'][0]['refused_at']
    assert (Entitlement.objects.get().to_mongo(), AuditLog.objects.count()) == before

    moved = _move_payer(bare_client, admin_headers, new_phone).get_json()
    assert moved == {**proven, 'dry_run': False}
    audited = AuditLog.objects(action='subscription_payer_reassigned').get()
    assert f'from_device_id={captain}' in audited.detail
    assert Entitlement.objects.get().team_code is None


def test_moving_the_payer_after_the_captain_keeps_the_team_plan(
        client, bare_client, admin_headers):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain)
    new_phone = join(client, new_uuid(), code)
    member_id = client.get(f'/teams/{code}', headers=headers_for(new_phone)).get_json()['my_member_id']
    assert bare_client.post(f'/operator/teams/{code}/captain', headers=admin_headers,
                            json={'member_id': member_id, 'reason': 'ticket 1',
                                  'force': True}).status_code == 200
    for dry_run in (True, False):
        answer = _move_payer(bare_client, admin_headers, new_phone, dry_run=dry_run).get_json()
        assert (answer['team_code'], answer['detaches_team']) == (code, False)
    row = Entitlement.objects.get()
    assert row.device_id == new_phone and row.team_code == code


@pytest.mark.parametrize('dry_run', ['yes', 1, None])
def test_payer_dry_run_must_be_a_boolean(client, bare_client, admin_headers, dry_run):
    owner = new_uuid()
    submit_receipt(client, owner)
    response = _move_payer(bare_client, admin_headers, new_uuid(), dry_run=dry_run)
    assert (response.status_code, response.get_json()) == (400, {'reason': 'invalid_dry_run'})
    assert Entitlement.objects.get().device_id == owner


def test_refused_receipts_are_exported_to_their_device_and_erased_with_it(client):
    owner, other = new_uuid(), new_uuid()
    submit_receipt(client, owner)
    submit_receipt(client, other, token=owner)

    def exported(device_id):
        return client.get(f'/devices/{device_id}/export',
                          headers=headers_for(device_id)).get_json()['refused_receipts']

    row, = exported(other)
    assert row.pop('refused_at')
    assert row == {'original_transaction_id': 'otid-1', 'reason': 'account_token_mismatch'}
    assert exported(owner) == []
    client.delete(f'/devices/{other}', headers=headers_for(other))
    assert RefusedReceipt.objects.count() == 0


def test_an_erasure_during_the_refusal_leaves_no_record(client, monkeypatch):
    owner, other = new_uuid(), new_uuid()
    submit_receipt(client, owner)
    apply_receipt = entitlements._apply_receipt

    def erase_before_the_record(*arguments):
        outcome = apply_receipt(*arguments)
        client.delete(f'/devices/{other}', headers=headers_for(other))
        return outcome

    monkeypatch.setattr(entitlements, '_apply_receipt', erase_before_the_record)
    assert submit_receipt(client, other, token=owner).status_code == 403
    assert RefusedReceipt.objects.count() == 0
