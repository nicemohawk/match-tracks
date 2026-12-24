"""Racing requests against a real MongoDB.

Each test releases several threads at once (own Flask client per thread) at an
endpoint whose correctness depends on a unique index plus NotUniqueError
handling. mongomock cannot interleave writes, so none of this is covered there.
"""

from collections import Counter
from datetime import datetime, timedelta

import pytest

from match_tracks.models import (AuditLog, DeviceSecret, DeviceTeamMembership, Entitlement,
                                 IdempotencyRecord, JoinRequest, Player, Team)
from tests.helpers import create_team, new_uuid
from tests.test_entitlements_v4 import TEAM_YEARLY, transaction_jws

pytestmark = pytest.mark.integration

RACERS = 8


def status_counts(responses):
    return Counter(response.status_code for response in responses)


def test_same_idempotency_key_creates_exactly_one_team(run_in_parallel, device_headers_for):
    device_id = new_uuid()
    headers = {**device_headers_for(device_id), 'Idempotency-Key': 'create-once'}

    responses = run_in_parallel([
        lambda client: client.post('/teams', json={'name': 'Racers', 'join_policy': 'open'},
                                   headers=headers)
        for _ in range(RACERS)])

    counts = status_counts(responses)
    assert counts[201] == 1, counts          # one creator...
    assert counts[200] == RACERS - 1, counts  # ...everyone else is a replay
    assert len({response.get_json()['team']['code'] for response in responses}) == 1
    assert Team.objects(owner_device_id=device_id).count() == 1
    assert IdempotencyRecord.objects(scope=f'device:{device_id}', key='create-once').count() == 1
    # No orphaned memberships from the losers' discarded teams.
    assert DeviceTeamMembership.objects(device_id=device_id).count() == 1


def test_secret_issuance_race_has_one_winner(run_in_parallel):
    device_id = new_uuid()

    responses = run_in_parallel([
        lambda client: client.post(f'/devices/{device_id}/secret',
                                   json={'key_id': 'key'}, headers={'X-Device-ID': device_id})
        for _ in range(RACERS)])

    counts = status_counts(responses)
    assert counts[201] == 1, counts
    assert counts[409] == RACERS - 1, counts
    assert DeviceSecret.objects(device_id=device_id).count() == 1
    winner = next(response for response in responses if response.status_code == 201)
    assert winner.get_json()['secret']


def test_pre_1_0_devices_register_until_the_closing_date(run_in_parallel, app, monkeypatch):
    early, late = new_uuid(), new_uuid()
    for device_id in (early, late):
        Player(device_id=device_id).save()

    def race_to_register(device_id, closes_in):
        monkeypatch.setitem(app.config, 'LEGACY_REGISTRATION_CLOSES_AT',
                            datetime.utcnow() + closes_in)
        return status_counts(run_in_parallel([
            lambda client: client.post(f'/devices/{device_id}/secret', json={'key_id': 'key'},
                                       headers={'X-Device-ID': device_id})
            for _ in range(RACERS)]))

    assert race_to_register(early, timedelta(hours=1)) == {201: 1, 409: RACERS - 1}
    assert race_to_register(late, timedelta(0)) == {409: RACERS}

    assert list(DeviceSecret.objects.scalar('device_id')) == [early]
    audited = AuditLog.objects(action='legacy_device_registered')
    assert list(audited.scalar('subject_device_id')) == [early]  # the winner alone


def test_same_device_joining_concurrently_files_one_pending_request(
        run_in_parallel, client, device_headers_for):
    captain = new_uuid()
    code = create_team(client, headers=device_headers_for(captain), join_policy='approval')
    joiner = new_uuid()
    headers = device_headers_for(joiner)

    responses = run_in_parallel([
        lambda thread_client: thread_client.post(
            f'/devices/{joiner}/teams', json={'team_code': code}, headers=headers)
        for _ in range(RACERS)])

    assert status_counts(responses) == {202: RACERS}, status_counts(responses)
    assert JoinRequest.objects(device_id=joiner, team_code=code).count() == 1
    assert DeviceTeamMembership.objects(device_id=joiner, team_code=code).count() == 0


def test_same_device_joining_an_open_team_concurrently_is_one_membership(
        run_in_parallel, client, device_headers_for):
    code = create_team(client)  # unowned, memberless, open
    joiner = new_uuid()
    headers = device_headers_for(joiner)

    responses = run_in_parallel([
        lambda thread_client: thread_client.post(
            f'/devices/{joiner}/teams', json={'team_code': code}, headers=headers)
        for _ in range(RACERS)])

    counts = status_counts(responses)
    assert counts[201] <= 1 and counts[201] + counts[200] == RACERS, counts
    assert DeviceTeamMembership.objects(device_id=joiner, team_code=code).count() == 1


def test_many_devices_joining_an_open_team_leave_exactly_one_captain(
        run_in_parallel, client, device_headers_for):
    # A team nobody has joined yet: every racer sees "no active members" and
    # tries to become the first member (captain). The server must converge on one.
    code = create_team(client)
    joiners = [new_uuid() for _ in range(RACERS)]
    headers = {joiner: device_headers_for(joiner) for joiner in joiners}

    responses = run_in_parallel([
        (lambda thread_client, joiner=joiner: thread_client.post(
            f'/devices/{joiner}/teams', json={'team_code': code}, headers=headers[joiner]))
        for joiner in joiners])

    assert status_counts(responses) == {201: RACERS}, status_counts(responses)
    memberships = list(DeviceTeamMembership.objects(team_code=code))
    assert len(memberships) == RACERS
    assert len({membership.device_id for membership in memberships}) == RACERS  # no duplicates
    assert len({membership.member_id for membership in memberships}) == RACERS
    assert sum(1 for membership in memberships if membership.role == 'captain') == 1


def test_concurrent_receipts_for_one_subscription_make_one_entitlement(
        run_in_parallel, app, device_headers_for):
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True
    app.config['ENTITLEMENTS_ENFORCED'] = True
    device_id = new_uuid()
    headers = device_headers_for(device_id)
    body = {'jws': transaction_jws(original='otid-race', product=TEAM_YEARLY, token=device_id)}

    responses = run_in_parallel([
        lambda client: client.post(f'/devices/{device_id}/receipt', json=body, headers=headers)
        for _ in range(RACERS)])

    assert status_counts(responses) == {200: RACERS}, status_counts(responses)
    rows = Entitlement.objects(original_transaction_id='otid-race')
    assert rows.count() == 1
    assert rows.first().device_id == device_id
