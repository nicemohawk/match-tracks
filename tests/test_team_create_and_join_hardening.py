"""Team creation (S05-4, J12-02) and join/decision hardening (J12-03, -04, -06)."""

import pytest
from mongoengine import NotUniqueError

from match_tracks import memberships, privacy
from match_tracks.models import (ContentReport, DeviceTeamMembership, IdempotencyRecord,
                                 JoinDecline, JoinRequest, Team)
from tests.helpers import create_team, new_uuid


def _headers(device_id=None):
    device_id = device_id or new_uuid()
    return device_id, {'X-Device-ID': device_id}


def _join(client, device_id, headers, code):
    return client.post(f'/devices/{device_id}/teams', json={'team_code': code}, headers=headers)


def test_code_collision_never_replaces_an_existing_team(client, monkeypatch):
    first_id, first_headers = _headers()
    existing_code = create_team(client, first_headers, name='Original')

    candidates = iter([existing_code, 'FRESH234'])
    monkeypatch.setattr(privacy, 'generate_unique_team_code', lambda: next(candidates))
    second_id, second_headers = _headers()
    response = client.post('/teams', json={'name': 'Newcomer'}, headers=second_headers)

    assert response.status_code == 201
    assert response.get_json()['team']['code'] == 'FRESH234'
    original = Team.objects(code=existing_code).first()
    assert original.name == 'Original'
    assert original.owner_device_id == first_id
    assert Team.objects(code='FRESH234').first().owner_device_id == second_id


def test_creator_is_captain_member_immediately(client):
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='approval')

    membership = DeviceTeamMembership.objects(device_id=owner_id, team_code=code).first()
    assert membership.role == 'captain' and membership.member_id and membership.removed_at is None

    # A stranger holding the code can no longer capture captaincy by joining first.
    stranger_id, stranger = _headers()
    assert _join(client, stranger_id, stranger, code).status_code == 202
    assert DeviceTeamMembership.objects(device_id=stranger_id, team_code=code).count() == 0
    assert DeviceTeamMembership.objects(team_code=code, role='captain').count() == 1

    # The owner's own later join is a no-op.
    again = _join(client, owner_id, owner, code)
    assert again.status_code == 200 and again.get_json()['joined'] is False
    assert DeviceTeamMembership.objects(team_code=code, device_id=owner_id).count() == 1


def test_idempotent_create_replay_does_not_duplicate_the_membership(client):
    owner_id, owner = _headers()
    headers = dict(owner, **{'Idempotency-Key': 'create-once'})
    first = client.post('/teams', json={'name': 'Once'}, headers=headers)
    replay = client.post('/teams', json={'name': 'Once'}, headers=headers)

    assert (first.status_code, replay.status_code) == (201, 200)
    code = first.get_json()['team']['code']
    assert replay.get_json()['team']['code'] == code
    assert DeviceTeamMembership.objects(device_id=owner_id).count() == 1
    assert Team.objects.count() == 1
    assert IdempotencyRecord.objects.count() == 1


def test_decline_cooldown_applies_on_open_teams(client):
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='open')
    declined_id, declined = _headers()
    JoinDecline(device_id=declined_id, team_code=code).save()

    response = _join(client, declined_id, declined, code)
    assert response.status_code == 429
    assert response.get_json()['reason'] == 'join_declined_recently'
    assert DeviceTeamMembership.objects(device_id=declined_id).count() == 0


def test_pending_request_stays_pending_after_team_goes_open(client):
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='approval')
    pending_id, pending = _headers()
    assert _join(client, pending_id, pending, code).status_code == 202

    assert client.put(f'/teams/{code}/join-policy', json={'join_policy': 'open'},
                      headers=owner).status_code == 200
    retry = _join(client, pending_id, pending, code)
    assert retry.status_code == 202 and retry.get_json()['pending'] is True
    assert DeviceTeamMembership.objects(device_id=pending_id).count() == 0
    assert JoinRequest.objects(device_id=pending_id, team_code=code).count() == 1

    # A device with no request still joins an open team at once.
    newcomer_id, newcomer = _headers()
    assert _join(client, newcomer_id, newcomer, code).status_code == 201


@pytest.mark.parametrize('body', [{}, {'accept': 'false'}, {'accept': 'true'}, {'accept': 1},
                                  {'accept': None}, {'accept': []}, [True]])
def test_decision_requires_a_json_boolean(client, body):
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='approval')
    pending_id, pending = _headers()
    assert _join(client, pending_id, pending, code).status_code == 202
    member_id = JoinRequest.objects(device_id=pending_id).first().member_id

    response = client.post(f'/teams/{code}/requests/{member_id}', json=body, headers=owner)
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'accept_required'}
    assert JoinRequest.objects(device_id=pending_id).count() == 1  # still pending
    assert JoinDecline.objects(device_id=pending_id).count() == 0
    assert DeviceTeamMembership.objects(device_id=pending_id).count() == 0


def test_decision_accepts_real_booleans(client):
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='approval')
    accepted_id, accepted = _headers()
    declined_id, declined = _headers()
    for device_id, headers in ((accepted_id, accepted), (declined_id, declined)):
        _join(client, device_id, headers, code)
    for device_id, verdict in ((accepted_id, True), (declined_id, False)):
        member_id = JoinRequest.objects(device_id=device_id).first().member_id
        assert client.post(f'/teams/{code}/requests/{member_id}', json={'accept': verdict},
                           headers=owner).status_code == 204
    assert DeviceTeamMembership.objects(device_id=accepted_id).count() == 1
    assert JoinDecline.objects(device_id=declined_id).count() == 1


def test_join_request_is_unique_per_device_and_team(app):
    JoinRequest.ensure_indexes()  # conftest drops the DB between tests, indexes included
    JoinRequest(member_id=new_uuid(), team_code='T', device_id='d').save()
    with pytest.raises(NotUniqueError):
        JoinRequest(member_id=new_uuid(), team_code='T', device_id='d').save()


def test_concurrent_join_does_not_duplicate_the_request(client, monkeypatch):
    JoinRequest.ensure_indexes()
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='approval')
    racer_id, racer = _headers()
    JoinRequest(member_id=new_uuid(), team_code=code, device_id=racer_id).save()

    class _NoRows:
        def first(self):
            return None

    # Simulate the lost race: the "is there a live request?" read misses it.
    monkeypatch.setattr(memberships, 'live_join_requests', lambda **filters: _NoRows())
    response = _join(client, racer_id, racer, code)

    assert response.status_code == 202
    assert JoinRequest.objects(device_id=racer_id, team_code=code).count() == 1


# --- M-7: removal survives leave + rejoin ------------------------------------

def test_removed_member_cannot_leave_and_rejoin(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open')
    member_id_device, member = _headers()
    assert _join(client, member_id_device, member, code).status_code == 201
    row = DeviceTeamMembership.objects(device_id=member_id_device, team_code=code).first()

    assert client.delete(f'/teams/{code}/members/{row.member_id}',
                         headers=captain).status_code == 204
    assert _join(client, member_id_device, member, code).status_code == 403

    leave = client.delete(f'/devices/{member_id_device}/teams/{code}', headers=member)
    assert leave.status_code == 204
    rejoin = _join(client, member_id_device, member, code)
    assert rejoin.status_code == 403
    assert rejoin.get_json() == {'reason': 'removed'}
    kept = DeviceTeamMembership.objects(device_id=member_id_device, team_code=code).first()
    assert kept.member_id == row.member_id and kept.removed_at is not None


def test_active_member_can_still_leave(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open')
    leaver_id, leaver = _headers()
    _join(client, leaver_id, leaver, code)
    assert client.delete(f'/devices/{leaver_id}/teams/{code}', headers=leaver).status_code == 204
    assert DeviceTeamMembership.objects(device_id=leaver_id, team_code=code).count() == 0


# --- M-15: only the captain grants coach -------------------------------------

def test_player_cannot_make_themselves_coach_but_can_step_down(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open')
    player_id, player = _headers()
    _join(client, player_id, player, code)
    player_member_id = DeviceTeamMembership.objects(device_id=player_id).first().member_id
    url = f'/teams/{code}/members/{player_member_id}/role'

    promote = client.put(url, json={'role': 'coach'}, headers=player)
    assert promote.status_code == 403 and promote.get_json() == {'reason': 'not_allowed'}
    assert DeviceTeamMembership.objects(device_id=player_id).first().role == 'player'
    # ...so coach-only writes stay closed to them.
    assert client.put(f'/teams/{code}/lineup', json={'slots': []},
                      headers=player).status_code == 403

    assert client.put(url, json={'role': 'coach'}, headers=captain).status_code == 204
    assert client.put(url, json={'role': 'player'}, headers=player).status_code == 204
    assert DeviceTeamMembership.objects(device_id=player_id).first().role == 'player'


def test_removed_member_with_legacy_player_team_stays_out(client, device_key):
    """Peer audit item 3: a legacy Player.team_code must not re-admit a removed member."""
    from match_tracks.memberships import is_member
    from match_tracks.models import DeviceTeamMembership, Player

    captain_id, member_id = new_uuid(), new_uuid()
    captain = device_key('legacy-captain-key', captain_id)
    member = device_key('legacy-member-key', member_id)
    code = create_team(client, captain, join_policy='open')
    assert client.post(f'/devices/{member_id}/teams', json={'team_code': code},
                       headers=member).status_code in (200, 201)
    Player(device_id=member_id, team_code=code).save()
    member_row = DeviceTeamMembership.objects(device_id=member_id, team_code=code).first()

    assert client.delete(f'/teams/{code}/members/{member_row.member_id}',
                         headers=captain).status_code == 204
    assert Player.objects(device_id=member_id).first().team_code is None

    # Even if an old Player row still names the team, the removed row wins.
    Player.objects(device_id=member_id).update(team_code=code)
    assert is_member(member_id, code) is False
    assert client.get(f'/teams/{code}', headers=member).status_code == 403


def test_join_and_team_routes_accept_a_lower_case_code(client):
    """S05-5: server codes are upper case; a code typed in lower case (with
    stray whitespace) still joins and resolves on path routes."""
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='open')
    joiner_id, joiner = _headers()

    response = _join(client, joiner_id, joiner, '  %s ' % code.lower())
    assert response.status_code == 201
    assert response.get_json()['team_code'] == code
    assert client.get(f'/teams/{code.lower()}', headers=joiner).status_code == 200
    patched = client.patch(f'/teams/{code.lower()}', json={'name': 'Renamed'}, headers=owner)
    assert patched.status_code == 200
    assert Team.objects(code=code).first().name == 'Renamed'
    report = client.post(f'/devices/{joiner_id}/reports', headers=joiner, json={
        'target_type': 'team_name', 'reason': 'spam', 'team_code': code.lower()})
    assert ContentReport.objects(report_id=report.get_json()['report_id']).first().team_code == code


def test_legacy_mixed_case_code_still_resolves_exactly(client):
    """A pre-server-generated team keeps its mixed-case code: the exact code
    resolves first, so upper-casing never hides it."""
    Team(code='Rovers9', current_code='Rovers9', join_policy='open').save()
    joiner_id, joiner = _headers()

    assert memberships.canonical_team_code('Rovers9') == 'Rovers9'
    assert _join(client, joiner_id, joiner, 'Rovers9').status_code == 201
    assert memberships.canonical_team_code('ROVERS9') is None
