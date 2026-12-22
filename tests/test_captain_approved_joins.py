"""Captain-approved joins (docs/CAPTAIN_APPROVED_JOINS.md).

New teams default to ``approval``; legacy rows with no ``join_policy`` stay
``open``; ``requires_consent`` always forces approval. A pending device holds no
membership, so it sees no team data and is invisible to members.
"""

from datetime import datetime, timedelta

from match_tracks.models import (AuditLog, DeviceTeamMembership, JoinDecline,
                                 JoinRequest, Team)
from tests.helpers import create_team, new_uuid


def _headers(device_id=None):
    device_id = device_id or new_uuid()
    return device_id, {'X-Device-ID': device_id}


def _join(client, device_id, headers, team_code):
    return client.post(f'/devices/{device_id}/teams',
                       json={'team_code': team_code}, headers=headers)


def _approval_team(client):
    """(code, captain_id, captain_headers) for an approval team with its captain joined."""
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='approval')
    return code, captain_id, captain


def _request_join(client, code):
    """A new device requests to join; returns (device_id, headers, response)."""
    device_id, headers = _headers()
    return device_id, headers, _join(client, device_id, headers, code)


def _pending_member_id(device_id, code):
    return JoinRequest.objects(device_id=device_id, team_code=code).first().member_id


def _decide(client, code, member_id, headers, accept):
    return client.post(f'/teams/{code}/requests/{member_id}',
                       json={'accept': accept}, headers=headers)


def _audit_actions(code):
    return [row.action for row in AuditLog.objects(team_code=code)]


# --- policy defaults -------------------------------------------------------

def test_new_team_defaults_to_approval(client):
    _, headers = _headers()
    response = client.post('/teams', json={'name': 'Default'}, headers=headers)
    assert response.status_code == 201
    assert response.get_json()['team']['join_policy'] == 'approval'
    assert Team.objects(code=response.get_json()['team']['code']).first().join_policy == 'approval'


def test_new_team_can_opt_in_to_open(client):
    _, headers = _headers()
    response = client.post('/teams', json={'join_policy': 'open'}, headers=headers)
    assert response.status_code == 201
    assert response.get_json()['team']['join_policy'] == 'open'


def test_create_team_rejects_invalid_join_policy(client):
    _, headers = _headers()
    response = client.post('/teams', json={'join_policy': 'whatever'}, headers=headers)
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_join_policy'}


def test_open_team_admits_second_device_immediately(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open')
    _, _, response = _request_join(client, code)
    assert response.status_code == 201


def test_legacy_team_without_join_policy_is_open(client):
    # Until migrate_v3 moves it to approval. A memberless legacy team holds
    # joins instead (tests/test_legacy_teams.py), so seed its existing member.
    Team(code='legacy-open-team').save()
    assert Team.objects(code='legacy-open-team').first().join_policy is None
    first_id, first = _headers()
    DeviceTeamMembership(device_id=first_id, team_code='legacy-open-team').save()
    _, _, response = _request_join(client, 'legacy-open-team')
    assert response.status_code == 201
    body = client.get('/teams/legacy-open-team', headers=first).get_json()
    assert body['join_policy'] == 'open'


def test_requires_consent_forces_approval_even_when_open(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open', requires_consent=True)
    _, _, response = _request_join(client, code)
    assert response.status_code == 202
    assert client.get(f'/teams/{code}', headers=captain).get_json()['join_policy'] == 'approval'


# --- join flow -------------------------------------------------------------

def test_first_joiner_becomes_captain_immediately(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='approval')
    membership = DeviceTeamMembership.objects(device_id=captain_id, team_code=code).first()
    assert membership.role == 'captain'  # made captain by POST /teams itself
    # Joining its own team later is a no-op.
    again = _join(client, captain_id, captain, code)
    assert again.status_code == 200
    assert again.get_json()['joined'] is False
    assert DeviceTeamMembership.objects(device_id=captain_id, team_code=code).count() == 1


def test_second_joiner_is_pending_with_202(client):
    code, _, _ = _approval_team(client)
    device_id, _, response = _request_join(client, code)
    assert response.status_code == 202
    assert response.get_json() == {'pending': True, 'team_code': code, 'join_code': code,
                                   'member_id': _pending_member_id(device_id, code)}
    assert DeviceTeamMembership.objects(device_id=device_id, team_code=code).first() is None
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 1


def test_repeated_join_keeps_one_request(client):
    code, _, _ = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    assert _join(client, device_id, headers, code).status_code == 202
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 1


def test_pending_device_sees_no_team_data(client):
    code, _, _ = _approval_team(client)
    _, pending, _ = _request_join(client, code)
    for path in ('', '/stats', '/live', '/events', '/formation', '/matches',
                 '/lineup', '/next'):
        response = client.get(f'/teams/{code}{path}', headers=pending)
        assert response.status_code == 403, path
        assert response.get_json() == {'reason': 'not_a_member'}, path


def test_pending_device_invisible_to_members(client):
    code, _, captain = _approval_team(client)
    pending_id, _, _ = _request_join(client, code)
    pending_member_id = _pending_member_id(pending_id, code)

    members = client.get(f'/teams/{code}', headers=captain).get_json()['members']
    assert len(members) == 1
    assert pending_member_id not in {member['member_id'] for member in members}
    stats = client.get(f'/teams/{code}/stats', headers=captain).get_json()
    assert pending_id not in str(stats) and pending_member_id not in str(stats)
    for path in ('/live', '/events'):
        body = client.get(f'/teams/{code}{path}', headers=captain)
        assert body.status_code == 200
        assert pending_id not in body.get_data(as_text=True)
        assert pending_member_id not in body.get_data(as_text=True)


# --- captain decisions -----------------------------------------------------

def test_captain_lists_and_accepts_request(client):
    code, _, captain = _approval_team(client)
    device_id, pending, _ = _request_join(client, code)

    requests_list = client.get(f'/teams/{code}/requests', headers=captain).get_json()['requests']
    assert len(requests_list) == 1
    member_id = requests_list[0]['member_id']

    assert _decide(client, code, member_id, captain, True).status_code == 204
    membership = DeviceTeamMembership.objects(device_id=device_id, team_code=code).first()
    assert membership.role == 'player' and membership.member_id == member_id
    assert JoinRequest.objects(team_code=code).count() == 0
    assert 'join_request_accepted' in _audit_actions(code)
    assert client.get(f'/teams/{code}', headers=pending).status_code == 200


def test_decline_records_cooldown_and_blocks_rerequest(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    member_id = _pending_member_id(device_id, code)

    assert _decide(client, code, member_id, captain, False).status_code == 204
    assert JoinRequest.objects(team_code=code).count() == 0
    assert DeviceTeamMembership.objects(device_id=device_id, team_code=code).first() is None
    assert JoinDecline.objects(device_id=device_id, team_code=code).count() == 1
    assert 'join_request_declined' in _audit_actions(code)

    response = _join(client, device_id, headers, code)
    assert response.status_code == 429
    body = response.get_json()
    assert body['reason'] == 'join_declined_recently'
    assert 0 < body['retry_after'] <= 7 * 24 * 3600
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 0


def test_decline_cooldown_expires_after_seven_days(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    _decide(client, code, _pending_member_id(device_id, code), captain, False)

    JoinDecline.objects(device_id=device_id, team_code=code).update(
        set__declined_at=datetime.utcnow() - timedelta(days=7, seconds=1))
    response = _join(client, device_id, headers, code)
    assert response.status_code == 202
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 1


def test_second_decline_updates_single_decline_row(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    _decide(client, code, _pending_member_id(device_id, code), captain, False)
    JoinDecline.objects(device_id=device_id).update(
        set__declined_at=datetime.utcnow() - timedelta(days=8))
    _join(client, device_id, headers, code)
    _decide(client, code, _pending_member_id(device_id, code), captain, False)
    assert JoinDecline.objects(device_id=device_id, team_code=code).count() == 1
    assert _join(client, device_id, headers, code).status_code == 429


def test_request_older_than_14_days_is_ignored_and_replaceable(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    old_member_id = _pending_member_id(device_id, code)
    JoinRequest.objects(member_id=old_member_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=14, seconds=1))

    assert client.get(f'/teams/{code}/requests', headers=captain).get_json()['requests'] == []
    assert _decide(client, code, old_member_id, captain, True).status_code == 404
    assert DeviceTeamMembership.objects(device_id=device_id, team_code=code).first() is None
    devices_teams = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert [entry['status'] for entry in devices_teams] == ['expired']

    assert _join(client, device_id, headers, code).status_code == 202
    new_member_id = _pending_member_id(device_id, code)
    assert new_member_id != old_member_id
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 1


def test_accept_racing_a_code_rotation_admits_nobody(client, monkeypatch):
    from match_tracks import memberships
    code, _, captain = _approval_team(client)
    device_id, _, _ = _request_join(client, code)
    member_id = _pending_member_id(device_id, code)
    original_live_join_requests = memberships.live_join_requests

    class _RotatedAfterRead:
        """The request is read, then a rotation clears it before the decision lands."""
        def __init__(self, **filters):
            self.filters = filters

        def first(self):
            row = original_live_join_requests(**self.filters).first()
            JoinRequest.objects(team_code=code).delete()
            return row

    monkeypatch.setattr(memberships, 'live_join_requests', _RotatedAfterRead)
    response = _decide(client, code, member_id, captain, accept=True)

    assert response.status_code == 404
    assert response.get_json()['reason'] == 'unknown_request'
    assert DeviceTeamMembership.objects(device_id=device_id, team_code=code).count() == 0
    assert 'join_request_accepted' not in _audit_actions(code)


def test_unknown_request_decision_is_404(client):
    code, _, captain = _approval_team(client)
    assert _decide(client, code, 'no-such-request', captain, True).status_code == 404


def test_coach_cannot_list_or_decide_requests(client):
    code, _, captain = _approval_team(client)
    coach_id, coach = _headers()
    DeviceTeamMembership(device_id=coach_id, team_code=code, member_id=new_uuid(),
                         role='coach').save()
    device_id, _, _ = _request_join(client, code)
    member_id = _pending_member_id(device_id, code)

    assert client.get(f'/teams/{code}/requests', headers=coach).status_code == 403
    response = _decide(client, code, member_id, coach, True)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_captain'}
    assert JoinRequest.objects(team_code=code).count() == 1


# --- policy switch ---------------------------------------------------------

def test_captain_switches_policy_with_audit_and_does_not_admit_pending(client):
    code, _, captain = _approval_team(client)
    device_id, _, _ = _request_join(client, code)

    response = client.put(f'/teams/{code}/join-policy', json={'join_policy': 'open'},
                          headers=captain)
    assert response.status_code == 200
    assert response.get_json() == {'code': code, 'team_code': code, 'join_code': code,
                                   'join_policy': 'open'}
    assert 'join_policy_changed' in _audit_actions(code)
    assert DeviceTeamMembership.objects(device_id=device_id, team_code=code).first() is None
    assert JoinRequest.objects(device_id=device_id, team_code=code).count() == 1

    _, _, new_joiner = _request_join(client, code)
    assert new_joiner.status_code == 201  # open now


def test_policy_switch_back_to_approval(client):
    captain_id, captain = _headers()
    code = create_team(client, captain, join_policy='open')
    _join(client, captain_id, captain, code)
    response = client.put(f'/teams/{code}/join-policy', json={'join_policy': 'approval'},
                          headers=captain)
    assert response.get_json()['join_policy'] == 'approval'
    assert _request_join(client, code)[2].status_code == 202


def test_policy_switch_rejects_invalid_value_and_non_captains(client):
    code, _, captain = _approval_team(client)
    assert client.put(f'/teams/{code}/join-policy', json={'join_policy': 'x'},
                      headers=captain).status_code == 400
    assert client.put(f'/teams/{code}/join-policy', json={},
                      headers=captain).get_json() == {'reason': 'invalid_join_policy'}

    player_id, player = _headers()
    DeviceTeamMembership(device_id=player_id, team_code=code, member_id=new_uuid(),
                         role='player').save()
    denied = client.put(f'/teams/{code}/join-policy', json={'join_policy': 'open'},
                        headers=player)
    assert denied.status_code == 403
    assert denied.get_json() == {'reason': 'not_captain'}

    _, outsider = _headers()
    denied = client.put(f'/teams/{code}/join-policy', json={'join_policy': 'open'},
                        headers=outsider)
    assert denied.status_code == 403
    assert denied.get_json() == {'reason': 'not_a_member'}
    assert Team.objects(code=code).first().join_policy == 'approval'


# --- rotation --------------------------------------------------------------

def test_rotation_clears_pending_requests_with_audit(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    _request_join(client, code)
    assert JoinRequest.objects(team_code=code).count() == 2

    assert client.post(f'/teams/{code}/code', headers=captain).status_code == 200
    assert JoinRequest.objects(team_code=code).count() == 0
    rows = AuditLog.objects(team_code=code, action='join_requests_cleared_on_rotation')
    assert rows.count() == 1 and rows.first().detail == '2'

    # The requester can re-request with the new code.
    new_code = Team.objects(code=code).first().current_code
    assert _join(client, device_id, headers, new_code).status_code == 202


def test_rotation_without_pending_requests_writes_no_clear_audit(client):
    code, _, captain = _approval_team(client)
    client.post(f'/teams/{code}/code', headers=captain)
    assert 'join_requests_cleared_on_rotation' not in _audit_actions(code)


# --- device teams list -----------------------------------------------------

def test_device_teams_list_shows_pending_and_active(client):
    code, captain_id, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)

    pending_entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert set(pending_entry) == {'team_code', 'join_code', 'status', 'requested_at', 'member_id',
                                  'earliest_action_at', 'objected'}
    assert pending_entry['status'] == 'pending'
    assert pending_entry['member_id'] == _pending_member_id(device_id, code)
    assert pending_entry['team_code'] == code

    active_entry, = client.get(f'/devices/{captain_id}/teams', headers=captain).get_json()['teams']
    assert active_entry['status'] == 'active'
    assert {'team_code', 'join_code', 'team_name', 'archived', 'joined_at'} <= set(active_entry)

    _decide(client, code, _pending_member_id(device_id, code), captain, True)
    entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert entry['status'] == 'active'


def test_device_teams_list_advertises_current_code_for_pending(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    # Rotation clears the request; a request made on the new code lists that code.
    client.post(f'/teams/{code}/code', headers=captain)
    new_code = Team.objects(code=code).first().current_code
    _join(client, device_id, headers, new_code)
    entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert entry['team_code'] == code
    assert entry['join_code'] == new_code


# --- cascade ---------------------------------------------------------------

def test_device_deletion_removes_requests_and_declines(client):
    code, _, captain = _approval_team(client)
    declined_id, declined_headers, _ = _request_join(client, code)
    _decide(client, code, _pending_member_id(declined_id, code), captain, False)
    pending_id, pending_headers, _ = _request_join(client, code)

    assert client.delete(f'/devices/{declined_id}', headers=declined_headers).status_code == 202
    assert JoinDecline.objects(device_id=declined_id).count() == 0
    assert client.delete(f'/devices/{pending_id}', headers=pending_headers).status_code == 202
    assert JoinRequest.objects(device_id=pending_id).count() == 0


def test_export_includes_own_pending_requests(client):
    code, _, _ = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    body = client.get(f'/devices/{device_id}/export', headers=headers).get_json()
    assert [row['team_code'] for row in body['join_requests']] == [code]
    assert body['join_declines'] == []
    assert 'device_id' not in body['join_requests'][0]


# --- one code pair everywhere, declined / expired statuses -----------------

def test_every_row_and_join_response_carries_canonical_and_advertised_code(client):
    code, captain_id, captain = _approval_team(client)
    client.post(f'/teams/{code}/code', headers=captain)
    new_code = Team.objects(code=code).first().current_code

    device_id, headers, response = _request_join(client, new_code)
    assert response.get_json() == {'pending': True, 'team_code': code, 'join_code': new_code,
                                   'member_id': _pending_member_id(device_id, code)}
    pending_entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert (pending_entry['team_code'], pending_entry['join_code']) == (code, new_code)

    _decide(client, code, _pending_member_id(device_id, code), captain, True)
    active_entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert (active_entry['team_code'], active_entry['join_code']) == (code, new_code)
    again = _join(client, device_id, headers, new_code).get_json()
    assert again == {'joined': False, 'team_code': code, 'join_code': new_code}

    open_id, open_headers = _headers()
    open_code = create_team(client, open_headers, join_policy='open')
    joiner_id, joiner_headers, joined = _request_join(client, open_code)
    assert joined.get_json() == {'joined': True, 'team_code': open_code, 'join_code': open_code}

    team_view = client.get(f'/teams/{code}', headers=captain).get_json()
    assert (team_view['team_code'], team_view['join_code'], team_view['code']) == (code, new_code, new_code)
    rotated = client.post(f'/teams/{code}/code', headers=captain).get_json()
    assert rotated['team_code'] == code and rotated['join_code'] == rotated['code']


def test_created_team_returns_both_codes(client):
    _, headers = _headers()
    team = client.post('/teams', json={'name': 'Pair'}, headers=headers).get_json()['team']
    assert team['team_code'] == team['join_code'] == team['code']


def test_declined_request_lists_declined_with_retry_after_until_cooldown_ends(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    _decide(client, code, _pending_member_id(device_id, code), captain, False)

    entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert entry['status'] == 'declined'
    assert entry['team_code'] == code and 'join_code' not in entry
    assert 0 < entry['retry_after'] <= 7 * 24 * 3600
    assert 'requested_at' not in entry and 'member_id' not in entry

    JoinDecline.objects(device_id=device_id, team_code=code).update(
        set__declined_at=datetime.utcnow() - timedelta(days=7, seconds=1))
    assert client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams'] == []


def test_declined_and_expired_rows_do_not_leak_a_rotated_join_code(client):
    """A device the captain refused, or whose request lapsed, never sees the
    code the team rotated to (S14C-3)."""
    code, _, captain = _approval_team(client)
    declined_id, declined_headers, _ = _request_join(client, code)
    _decide(client, code, _pending_member_id(declined_id, code), captain, False)
    new_code = client.post(f'/teams/{code}/code', headers=captain).get_json()['code']
    lapsed_id, lapsed_headers, _ = _request_join(client, new_code)
    JoinRequest.objects(device_id=lapsed_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=20))

    for device_id, headers, status in ((declined_id, declined_headers, 'declined'),
                                       (lapsed_id, lapsed_headers, 'expired')):
        response = client.get(f'/devices/{device_id}/teams', headers=headers)
        entry, = response.get_json()['teams']
        assert entry['status'] == status and entry['team_code'] == code
        assert 'join_code' not in entry
        current_code = Team.objects(code=code).first().current_code
        assert current_code not in response.get_data(as_text=True)


def test_expired_request_is_listed_expired_not_live_and_rerequest_makes_it_pending(client):
    code, _, captain = _approval_team(client)
    device_id, headers, _ = _request_join(client, code)
    member_id = _pending_member_id(device_id, code)
    JoinRequest.objects(member_id=member_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=20))

    entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert entry['status'] == 'expired' and 'member_id' not in entry
    assert client.get(f'/teams/{code}/requests', headers=captain).get_json()['requests'] == []
    assert _decide(client, code, member_id, captain, True).status_code == 404

    assert _join(client, device_id, headers, code).status_code == 202
    entry, = client.get(f'/devices/{device_id}/teams', headers=headers).get_json()['teams']
    assert entry['status'] == 'pending'


def test_join_request_row_survives_until_thirty_days():
    ttl_seconds = [index['expireAfterSeconds'] for index in JoinRequest._meta['indexes']
                   if isinstance(index, dict) and 'expireAfterSeconds' in index]
    assert ttl_seconds == [30 * 24 * 3600]
