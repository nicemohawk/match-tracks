"""Registration of pre-1.0 devices closes on a configured date; registrations are audited."""

import json
from datetime import datetime, timedelta

import mongoengine
import pytest

from match_tracks import attest, legacy_registration, memberships
from match_tracks.legacy_registration import DEVICE_ID_FIELDS
from match_tracks.migrate_v3 import _no_index_builds, short_hash
from match_tracks.models import (AuditLog, CommunityField, Device, DeviceChallenge, DeviceSecret,
                                 DeviceTeamMembership, Entitlement, LiveStatus, Match, Player,
                                 SeedRequest, Team)
from tests.helpers import new_uuid
from tests.test_legacy_teams import dry_run_hash

CLOSED = {'reason': 'legacy_registration_closed'}
CLOSES_AT = datetime(2027, 1, 20)


@pytest.fixture()
def closing(app, monkeypatch):
    """``closing(timedelta)`` puts the closing date that far from now."""
    def set_closing_date(from_now):
        monkeypatch.setitem(app.config, 'LEGACY_REGISTRATION_CLOSES_AT',
                            datetime.utcnow() + from_now)
    return set_closing_date


def _register(client, device_id, **body):
    return client.post(f'/devices/{device_id}/secret', json=body,
                       headers={'X-Device-ID': device_id})


def _registrations():
    return AuditLog.objects(action='legacy_device_registered')


@pytest.mark.parametrize('now, closed', (
    (CLOSES_AT - timedelta(microseconds=1), False), (CLOSES_AT, True),
    (CLOSES_AT + timedelta(days=1), True)))
def test_registration_closes_exactly_at_the_date(app, monkeypatch, now, closed):
    monkeypatch.setitem(app.config, 'LEGACY_REGISTRATION_CLOSES_AT', CLOSES_AT)
    with app.app_context():
        assert legacy_registration.registration_closed(now) is closed


@pytest.mark.parametrize('from_now', (None, timedelta(hours=1)))
def test_a_pre_1_0_device_registers_before_the_date_and_is_audited(
        bare_client, closing, monkeypatch, from_now):
    if from_now:
        closing(from_now)
    device_id = new_uuid()
    Player(device_id=device_id, name='Robin Doe').save()
    verified = attest.VerifiedAttestation('pem', 'production', 1, '42')
    monkeypatch.setattr(memberships, '_verified_attestation',
                        lambda device, body: ('key-one', verified, None))

    assert _register(bare_client, device_id).status_code == 201

    entry = _registrations().get()
    assert entry.subject_device_id == device_id
    assert json.loads(entry.detail) == {'attest_key_id': 'key-one', 'app_version': '42'}


@pytest.mark.parametrize('stored', (
    lambda device_id: Device(vendor_identifier=device_id),
    lambda device_id: Player(device_id=device_id),
    lambda device_id: Match(uuid=new_uuid(), device_id=device_id),
    lambda device_id: DeviceTeamMembership(device_id=device_id, team_code='OTTERS'),
    lambda device_id: Team(code='OTTERS', owner_device_id=device_id),
    lambda device_id: LiveStatus(device_id=device_id),
    lambda device_id: SeedRequest(uuid=new_uuid(), device_id=device_id, latitude=0, longitude=0),
    lambda device_id: CommunityField(uuid=new_uuid(), device_id=device_id),
    lambda device_id: Entitlement(product_id='team', device_id=device_id),
))
def test_after_the_date_a_pre_1_0_device_is_refused_and_keeps_its_challenge(
        bare_client, closing, stored):
    closing(timedelta(0))
    device_id = new_uuid()
    stored(device_id).save()
    challenge = bare_client.get('/devices/challenge',
                                headers={'X-Device-ID': device_id}).get_json()['challenge']

    response = _register(bare_client, device_id, key_id='k', attestation='x', challenge=challenge)

    assert (response.status_code, response.get_json()) == (409, CLOSED)
    assert DeviceChallenge.objects(challenge=challenge).count() == 1
    assert DeviceSecret.objects.count() == _registrations().count() == 0


def test_after_the_date_an_unknown_device_registers_unaudited(bare_client, closing):
    closing(timedelta(0))
    assert _register(bare_client, new_uuid()).status_code == 201
    assert _registrations().count() == 0


def test_after_the_date_a_registered_device_still_gets_secret_already_issued(
        bare_client, closing, issue_device_secret):
    closing(timedelta(0))
    device_id = new_uuid()
    Player(device_id=device_id).save()
    issue_device_secret(device_id)
    response = _register(bare_client, device_id)
    assert (response.status_code, response.get_json()) == (409, {'reason': 'secret_already_issued'})


def test_an_erased_device_registers_as_a_new_one(client, bare_client, closing, membership):
    closing(timedelta(0))
    device_id = new_uuid()
    membership(device_id, 'OTTERS')
    Team.objects(code='OTTERS').update_one(set__owner_device_id=device_id)
    Player(device_id=device_id).save()
    Entitlement(product_id='team', original_transaction_id='1', device_id=device_id).save()
    assert client.delete(f'/devices/{device_id}').status_code == 202

    assert _register(bare_client, device_id).status_code == 201
    assert _registrations().count() == 0


def test_an_erasure_that_failed_part_way_can_be_sent_again(client, membership, monkeypatch):
    device_id = new_uuid()
    membership(device_id, 'OTTERS')
    Player(device_id=device_id).save()

    def fail(team_code):
        raise RuntimeError('database went away')

    with monkeypatch.context() as patched:
        patched.setattr(memberships, 'reassign_captain', fail)
        with pytest.raises(RuntimeError):
            client.delete(f'/devices/{device_id}')
    assert DeviceSecret.objects(device_id=device_id).count() == 1

    assert client.delete(f'/devices/{device_id}').status_code == 202
    assert DeviceSecret.objects.count() == Player.objects.count() == 0


def test_a_subscription_moved_by_an_operator_does_not_make_a_device_pre_1_0(
        bare_client, closing, admin_headers):
    closing(timedelta(0))
    device_id = new_uuid()
    Entitlement(product_id='team', original_transaction_id='1', device_id=new_uuid()).save()
    moved = bare_client.post('/operator/entitlements/1/payer', headers=admin_headers,
                             json={'device_id': device_id, 'reason': 'new phone'})
    assert moved.status_code == 200
    assert _register(bare_client, device_id).status_code == 201


def test_a_registration_that_loses_a_race_is_not_audited(bare_client, monkeypatch):
    device_id = new_uuid()
    Player(device_id=device_id).save()
    real_verification = memberships._verified_attestation

    def verification_during_which_another_request_wins(identifier_device_id, body):
        monkeypatch.setattr(memberships, '_verified_attestation', real_verification)
        assert _register(bare_client, device_id).status_code == 201
        return real_verification(identifier_device_id, body)

    monkeypatch.setattr(memberships, '_verified_attestation',
                        verification_during_which_another_request_wins)
    assert _register(bare_client, device_id).get_json() == {'reason': 'secret_already_issued'}
    assert _registrations().count() == 1


def test_a_registration_whose_audit_fails_is_withdrawn_and_can_be_retried(
        bare_client, issue_device_secret, monkeypatch):
    device_id, other_device = new_uuid(), new_uuid()
    Player(device_id=device_id).save()
    issue_device_secret(other_device)

    def register_with_a_new_challenge():
        challenge = bare_client.get('/devices/challenge', headers={
            'X-Device-ID': device_id}).get_json()['challenge']
        return _register(bare_client, device_id, key_id='abcd', attestation='x',
                         challenge=challenge)

    def fail(*args, **kwargs):
        raise RuntimeError('database went away')

    with monkeypatch.context() as patched:
        patched.setattr(memberships, 'log_audit', fail)
        with pytest.raises(RuntimeError):
            register_with_a_new_challenge()
    assert list(DeviceSecret.objects.scalar('device_id')) == [other_device]
    assert _registrations().count() == 0

    assert register_with_a_new_challenge().status_code == 201
    assert _registrations().count() == 1


# --- GET /operator/legacy-devices -------------------------------------------

def test_operator_route_lists_registered_and_unregistered_devices(
        app, bare_client, admin_headers, monkeypatch, issue_device_secret):
    monkeypatch.setitem(app.config, 'LEGACY_REGISTRATION_CLOSES_AT', datetime(2099, 1, 20))
    captain, owner, payer, registered, plain_member = (new_uuid() for _ in range(5))
    Team(code='OTTERS', name='Otters', owner_device_id=owner).save()
    DeviceTeamMembership(device_id=captain, team_code='OTTERS', role='captain').save()
    DeviceTeamMembership(device_id=plain_member, team_code='OTTERS').save()
    Team(code='VOLES', name='Voles', owner_device_id=registered).save()
    Player(device_id=captain, name='Robin Doe', initials_only=True).save()
    Entitlement(product_id='plus', device_id=payer).save()
    assert _register(bare_client, registered, key_id='abcd').status_code == 201

    response = bare_client.get('/operator/legacy-devices', headers=admin_headers)

    assert response.status_code == 200
    body = response.get_json()
    assert (body['closes_at'], body['closed'], body['registered_kept_days']) == (
        '2099-01-20T00:00:00Z', False, 90)
    assert body['days_remaining'] == legacy_registration.days_remaining(datetime(2099, 1, 20))
    [entry] = body['registered']
    assert entry.pop('registered_at').endswith('Z')
    assert entry == {'device_id': registered, 'attest_key_id': 'abcd', 'app_version': None}
    otters = {'team_code': 'OTTERS', 'team_name': 'Otters'}
    assert {row['device_id']: (row['player_name'], row['holds'])
            for row in body['unregistered']} == {
        captain: ('R. D.', [{'role': 'captain', **otters}]),
        owner: (None, [{'role': 'owner', **otters}]),
        payer: (None, [{'role': 'subscription', 'team_code': None, 'team_name': None}]),
    }


@pytest.mark.parametrize('from_now, remaining', (
    (timedelta(days=-3), 0), (timedelta(hours=1), 1), (timedelta(days=5), 5)))
def test_operator_route_counts_the_days_remaining(
        bare_client, admin_headers, closing, from_now, remaining):
    closing(from_now)
    body = bare_client.get('/operator/legacy-devices', headers=admin_headers).get_json()
    assert (body['days_remaining'], body['closed']) == (remaining, remaining == 0)


def test_operator_route_refuses_everyone_but_operators(bare_client, device_secret_headers):
    for headers in ({}, {'Authorization': 'APIKey wrong'}, device_secret_headers()):
        response = bare_client.get('/operator/legacy-devices', headers=headers)
        assert response.status_code == 401
        assert b'registered' not in response.data


# --- migrate_v3 --dry-run ---------------------------------------------------

def test_dry_run_lists_teams_with_irregular_codes_without_printing_them(app, capsys):
    Team(code='REGULAR1', name='Regular', current_code='NEWER234').save()
    Team(code='old-team', name='Typed').save()
    Team(code='ROTATED1', name='Rotated', current_code='CURRENT1', previous_code='B team').save()

    _, output = dry_run_hash(capsys)

    irregular = output.split('capital letters and digits:\n')[1].split('\ncurrent_code_')[0]
    assert irregular == (f"  'Rotated' [{short_hash('ROTATED1')}]\n"
                         f"  'Typed' [{short_hash('old-team')}]")
    assert 'old-team' not in output and 'B team' not in output


def test_dry_run_lists_captains_and_unregistered_holders_and_writes_nothing(
        app, capsys, monkeypatch):
    elected, existing = new_uuid(), new_uuid()
    Team(code='OTTERS', name='Otters', owner_device_id=elected).save()
    DeviceTeamMembership(device_id=elected, team_code='OTTERS').save()
    Player(device_id=elected, name='Robin\nDoe').save()
    Team(code='VOLES', name='Voles', join_policy='approval', current_code='VOLES').save()
    DeviceTeamMembership(device_id=existing, team_code='VOLES', role='captain').save()
    Team(code='EMPTY1', name='Empty').save()
    database = mongoengine.get_db()
    database.drop_collection('device_secrets')  # as before the first deploy
    collections_before = sorted(database.list_collection_names())
    built = []
    for model in (*(model for model, _ in DEVICE_ID_FIELDS), DeviceSecret, Entitlement):
        monkeypatch.setattr(model, '_collection', None)
        monkeypatch.setattr(model, 'ensure_indexes',
                            classmethod(lambda cls: built.append(cls.__name__)))

    plan, output = dry_run_hash(capsys)

    assert built == []
    assert sorted(database.list_collection_names()) == collections_before
    otters, voles = f"'Otters' [{short_hash('OTTERS')}]", f"'Voles' [{short_hash('VOLES')}]"
    robin = f"device {short_hash(elected)} 'Robin\\nDoe'"
    other = f'device {short_hash(existing)} (no player name)'
    for line in (f'{otters}: {robin}, elected', f'{voles}: {other}, existing',
                 f"'Empty' [{short_hash('EMPTY1')}]: none (no active member)",
                 f'{robin}: captain of {otters}, owner of {otters}', f'{other}: captain of {voles}'):
        assert f'\n  {line}\n' in output
    assert not any(secret in output for secret in ('OTTERS', 'VOLES', elected, existing))

    assert 'capital letters and digits:\n  none\n' in output

    # What the run doesn't write is outside the plan hash.
    with _no_index_builds():
        Player.objects(device_id=elected).update_one(set__name='Robin')
        DeviceSecret(device_id=elected, secret_hash='hash').save()
    changed_plan, changed_output = dry_run_hash(capsys)
    assert changed_plan == plan
    assert f'{robin}: captain' not in changed_output
