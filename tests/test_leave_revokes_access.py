"""Leaving a team revokes access, even with a legacy ``Player.team_code``.

Uploading a session tagged with a team records that team as the device's
legacy default (``Player.team_code``). ``is_member`` falls back to that default
when the device has no membership row, so leaving must clear it, as captain
removal does — otherwise the leaver keeps reading and writing the team.
"""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import DeviceTeamMembership, Match, Player
from tests.helpers import create_team, make_extended_session_payload, new_uuid

COORDINATES = [[-82.0, 39.0], [-82.0001, 39.0001]]


def _recent():
    return (datetime.utcnow() - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%SZ')


def _upload_tagged_session(client, device_id, headers, team_code, event_id=None):
    session_uuid = new_uuid()
    events = [{'id': event_id, 'kind': 'goalMine', 'date': _recent()}] if event_id else None
    response = client.post(f'/devices/{device_id}/sessions/', headers=headers, json={
        'sessions': [make_extended_session_payload(session_uuid, _recent(), COORDINATES,
                                                   team_code=team_code, events=events)]})
    assert response.status_code == 200, response.get_data(as_text=True)
    return session_uuid, response.get_json()


@pytest.fixture()
def team_with_member(client):
    captain_id, member_id = new_uuid(), new_uuid()
    captain = {'X-Device-ID': captain_id}
    member = {'X-Device-ID': member_id}
    code = create_team(client, captain, join_policy='open')
    assert client.post(f'/devices/{member_id}/teams', json={'team_code': code},
                       headers=member).status_code == 201
    event_id = new_uuid()
    match_uuid, _ = _upload_tagged_session(client, member_id, member, code, event_id)
    assert Player.objects(device_id=member_id).first().team_code == code
    captain_member_id = DeviceTeamMembership.objects(
        device_id=captain_id, team_code=code).first().member_id
    return {'code': code, 'member_id': member_id, 'member': member,
            'match_uuid': match_uuid, 'event_id': event_id,
            'captain_member_id': captain_member_id}


# Every app route gated on team membership (memberships.require_member).
TEAM_ROUTES = {
    'get_team': lambda s: ('GET', f"/teams/{s['code']}", None),
    'rename_team': lambda s: ('PUT', f"/teams/{s['code']}", {'name': 'Taken'}),
    'set_join_policy': lambda s: ('PUT', f"/teams/{s['code']}/join-policy",
                                  {'join_policy': 'open'}),
    'set_member_role': lambda s: ('PUT', f"/teams/{s['code']}/members/"
                                  f"{s['captain_member_id']}/role", {'role': 'player'}),
    'claim_team': lambda s: ('POST', f"/teams/{s['code']}/claim", None),
    'get_lineup': lambda s: ('GET', f"/teams/{s['code']}/lineup", None),
    'get_next': lambda s: ('GET', f"/teams/{s['code']}/next", None),
    'get_team_matches': lambda s: ('GET', f"/teams/{s['code']}/matches", None),
    'get_team_stats': lambda s: ('GET', f"/teams/{s['code']}/stats", None),
    'get_team_events': lambda s: ('GET', f"/teams/{s['code']}/events", None),
    'annotate_event': lambda s: ('POST', f"/matches/{s['match_uuid']}/events/"
                                 f"{s['event_id']}/annotation", {'label': 'nice'}),
    'get_formation': lambda s: ('GET', f"/teams/{s['code']}/formation", None),
    'get_team_live': lambda s: ('GET', f"/teams/{s['code']}/live", None),
    'post_live_status': lambda s: ('POST', f"/devices/{s['member_id']}/live",
                                   {'match_uuid': new_uuid(), 'team_code': s['code'],
                                    'sequence': 1}),
    'list_comments': lambda s: ('GET', f"/matches/{s['match_uuid']}/comments", None),
    'post_comment': lambda s: ('POST', f"/matches/{s['match_uuid']}/comments",
                               {'id': new_uuid(), 'body': 'still here'}),
}


def _send(client, headers, method, url, body):
    return client.open(url, method=method, headers=headers, json=body)


@pytest.mark.parametrize('route_name', sorted(TEAM_ROUTES))
def test_leaver_with_legacy_default_team_loses_access(client, team_with_member, route_name):
    scenario = team_with_member
    method, url, body = TEAM_ROUTES[route_name](scenario)

    before = _send(client, scenario['member'], method, url, body)
    assert not (before.status_code == 403
                and (before.get_json() or {}).get('reason') == 'not_a_member')

    left = client.delete(f"/devices/{scenario['member_id']}/teams/{scenario['code']}",
                         headers=scenario['member'])
    assert left.status_code == 204

    method, url, body = TEAM_ROUTES[route_name](scenario)
    after = _send(client, scenario['member'], method, url, body)
    assert after.status_code == 403, after.get_data(as_text=True)
    assert after.get_json() == {'reason': 'not_a_member'}
    assert Player.objects(device_id=scenario['member_id']).first().team_code is None


def test_leaver_can_no_longer_tag_uploads_with_the_team(client, team_with_member):
    scenario = team_with_member
    assert client.delete(f"/devices/{scenario['member_id']}/teams/{scenario['code']}",
                         headers=scenario['member']).status_code == 204

    session_uuid, body = _upload_tagged_session(
        client, scenario['member_id'], scenario['member'], scenario['code'])
    assert body['untagged_sessions'] == [session_uuid]
    assert Match.objects(uuid=session_uuid).first().team_code is None
    assert Player.objects(device_id=scenario['member_id']).first().team_code is None
