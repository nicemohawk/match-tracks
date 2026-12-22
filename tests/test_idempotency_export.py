"""Idempotency-Key on POST /teams and the per-device data export."""

import json
from datetime import datetime

import pytest

from match_tracks import privacy
from match_tracks.models import (ContentReport, Device, DeviceBlock, DeviceSecret,
                                 DeviceTeamMembership, Entitlement, IdempotencyRecord,
                                 Match, MatchComment, MatchEvent, Player, Team)

from tests.conftest import ensure_device_secret

DEVICE_A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
DEVICE_B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'


@pytest.fixture()
def headers(device_key):
    return {'a': device_key('key-a', DEVICE_A), 'b': device_key('key-b', DEVICE_B)}


def create_team(client, request_headers, key=None):
    request_headers = dict(request_headers)
    if key is not None:
        request_headers['Idempotency-Key'] = key
    return client.post('/teams', json={'name': 'Hawks'}, headers=request_headers)


# --- idempotency ---------------------------------------------------------

def test_retry_with_same_key_returns_same_team(client, headers):
    first = create_team(client, headers['a'], 'key-1')
    second = create_team(client, headers['a'], 'key-1')
    assert first.status_code == 201
    assert second.status_code == 200
    assert first.get_json()['team']['code'] == second.get_json()['team']['code']
    assert Team.objects.count() == 1


def test_different_keys_create_different_teams(client, headers):
    first = create_team(client, headers['a'], 'key-1')
    second = create_team(client, headers['a'], 'key-2')
    assert first.get_json()['team']['code'] != second.get_json()['team']['code']


def test_same_key_from_different_device_is_independent(client, headers):
    first = create_team(client, headers['a'], 'shared-key')
    second = create_team(client, headers['b'], 'shared-key')
    assert second.status_code == 201
    assert first.get_json()['team']['code'] != second.get_json()['team']['code']


def test_no_header_creates_new_team_each_time(client, headers):
    first = create_team(client, headers['a'])
    second = create_team(client, headers['a'])
    assert first.status_code == second.status_code == 201
    assert first.get_json()['team']['code'] != second.get_json()['team']['code']
    assert IdempotencyRecord.objects.count() == 0


@pytest.mark.parametrize('key', ['', 'k' * 129])
def test_invalid_idempotency_key_is_400(client, headers, key):
    response = create_team(client, headers['a'], key)
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_idempotency_key'
    assert Team.objects.count() == 0


def test_replay_after_team_deleted_is_409(client, headers):
    code = create_team(client, headers['a'], 'key-1').get_json()['team']['code']
    Team.objects(code=code).delete()
    response = create_team(client, headers['a'], 'key-1')
    assert response.status_code == 409
    assert response.get_json()['reason'] == 'idempotency_key_reused'


def test_idempotency_scope_is_the_acting_device(client, headers):
    first = create_team(client, headers['a'], 'scope-key')
    second = create_team(client, headers['a'], 'scope-key')
    assert second.status_code == 200
    assert first.get_json()['team']['code'] == second.get_json()['team']['code']
    assert IdempotencyRecord.objects.first().scope == f'device:{DEVICE_A}'


def test_admin_key_cannot_create_teams(bare_client, admin_headers):
    assert create_team(bare_client, admin_headers, 'admin-key').status_code == 401


def test_create_race_returns_the_winning_team(client, headers, monkeypatch):
    IdempotencyRecord.ensure_indexes()  # the per-test DB drop removes cached indexes
    winner = Team(code='WINNER01', name='Hawks')
    winner.save()
    IdempotencyRecord(scope=f'device:{DEVICE_A}', key='race', team_code='WINNER01').save()
    # Simulate the first lookup missing the record (race); later lookups are real.
    lookups = {'count': 0}

    class RacingLookup:
        def __call__(self, *args, **kwargs):
            lookups['count'] += 1
            if lookups['count'] == 1:
                return IdempotencyRecord.objects(scope='nobody', key='nobody')
            return IdempotencyRecord.objects(*args, **kwargs)

    class RacingRecord:
        objects = RacingLookup()

        def __new__(cls, *args, **kwargs):
            return IdempotencyRecord(*args, **kwargs)

    monkeypatch.setattr(privacy, 'IdempotencyRecord', RacingRecord)
    response = create_team(client, headers['a'], 'race')
    assert response.status_code == 200
    assert response.get_json()['team']['code'] == 'WINNER01'
    assert Team.objects.count() == 1


# --- export --------------------------------------------------------------

def seed(device_id, label):
    Device(vendor_identifier=device_id, name=f'{label} watch').save()
    Player(device_id=device_id, name=f'{label} Player', team_code='TEAM1').save()
    Team(code='TEAM1', name='Hawks', current_code='ADVERT01').save()
    DeviceTeamMembership(device_id=device_id, team_code='TEAM1',
                         member_id=f'member-{label}', role='player').save()
    Match(uuid=f'match-{label}', device_id=device_id, team_code='TEAM1',
          recorded_at=datetime(2026, 1, 2, 3, 4, 5), track={'coordinates': [[1, 2]]},
          events=[{'kind': 'goal'}], stats={'distance': 5}).save()
    MatchEvent(event_uuid=f'event-{label}', match_uuid=f'match-{label}', team_code='TEAM1',
               device_id=device_id, kind='goal', date=datetime(2026, 1, 2, 3, 5)).save()
    MatchComment(uuid=f'comment-{label}', match_uuid=f'match-{label}', team_code='TEAM1',
                 author_device=device_id, author_name=label, body=f'hi from {label}').save()
    ContentReport(report_id=f'report-{label}', reporter_device_id=device_id,
                  target_type='other', reason='bad').save()
    Entitlement(device_id=device_id, product_id='prod', environment='test').save()
    ensure_device_secret(device_id)
    DeviceSecret.objects(device_id=device_id).update(
        set__attest_key_id=f'kid-{label}', set__attest_public_key='PUBKEY')


def test_export_returns_own_data_and_excludes_others_and_secrets(client, headers):
    seed(DEVICE_A, 'A')
    seed(DEVICE_B, 'B')
    DeviceBlock(blocker_device_id=DEVICE_A, blocked_member_id='member-B',
                blocked_device_id=DEVICE_B, team_code='TEAM1').save()
    # A comment by B must not show up in A's export.
    response = client.get(f'/devices/{DEVICE_A}/export', headers=headers['a'])
    assert response.status_code == 200
    body = response.get_json()

    assert body['device_id'] == DEVICE_A
    assert body['exported_at'].endswith('Z')
    assert body['device']['name'] == 'A watch'
    assert body['player']['name'] == 'A Player'
    assert body['memberships'] == [{'team_code': 'TEAM1', 'member_id': 'member-A',
                                    'role': 'player', 'joined_at': body['memberships'][0]['joined_at'],
                                    'removed_at': None}]
    assert [match['id'] for match in body['matches']] == ['match-A']
    assert body['matches'][0]['recorded_at'] == '2026-01-02T03:04:05Z'
    assert 'track' not in body['matches'][0]  # stored by an older build
    assert [event['id'] for event in body['events']] == ['event-A']
    assert [comment['id'] for comment in body['comments']] == ['comment-A']
    assert [report['id'] for report in body['reports']] == ['report-A']
    assert [block['member_id'] for block in body['blocks']] == ['member-B']
    assert [entitlement['product_id'] for entitlement in body['entitlements']] == ['prod']

    text = json.dumps(body)
    for forbidden in ('secret_hash', DeviceSecret.objects(device_id=DEVICE_A).first().secret_hash, 'attest_public_key', 'PUBKEY',
                      'attest_key_id', DEVICE_B, 'member-A-secret', 'hi from B'):
        assert forbidden not in text


def test_export_requires_device_secret(bare_client, device_key):
    request_headers = device_key('key-a', DEVICE_A)
    response = bare_client.get(f'/devices/{DEVICE_A}/export', headers=request_headers)
    assert response.status_code in (401, 403)


def test_export_denied_for_another_device(client, headers):
    response = client.get(f'/devices/{DEVICE_B}/export', headers=headers['a'])
    assert response.status_code == 403


def test_admin_key_cannot_export_a_device(bare_client, admin_headers):
    seed(DEVICE_B, 'B')
    response = bare_client.get(f'/devices/{DEVICE_B}/export', headers=admin_headers)
    assert response.status_code == 401


def test_device_exports_its_own_data(client, headers):
    seed(DEVICE_B, 'B')
    response = client.get(f'/devices/{DEVICE_B}/export', headers=headers['b'])
    assert response.status_code == 200
    assert [match['id'] for match in response.get_json()['matches']] == ['match-B']


def test_export_of_unknown_device_is_empty(client, headers):
    body = client.get(f'/devices/{DEVICE_A}/export', headers=headers['a']).get_json()
    assert body['device'] is None and body['player'] is None
    assert body['matches'] == [] and body['memberships'] == []
