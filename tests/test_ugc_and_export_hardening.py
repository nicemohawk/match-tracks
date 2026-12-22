"""Report input validation (S04-3), hidden-comment replay (S06-4), block response
team code (S06-5), export of removed memberships (S08-01), body cap (S03-6)."""

from datetime import datetime

import pytest

from match_tracks.models import DeviceTeamMembership, Match, MatchComment, Team
from tests.helpers import new_uuid

DEVICE_A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
DEVICE_B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
TEAM = 'HARDEN-TEAM'
MATCH_UUID = 'match-harden'


@pytest.fixture()
def team(membership):
    for device_id, member_id in ((DEVICE_A, 'member-a'), (DEVICE_B, 'member-b')):
        membership(device_id, TEAM)
        DeviceTeamMembership.objects(device_id=device_id, team_code=TEAM).update(
            set__member_id=member_id)
    Match(uuid=MATCH_UUID, device_id=DEVICE_B, team_code=TEAM,
          recorded_at=datetime.utcnow()).save()


def _as(device_id):
    return {'X-Device-ID': device_id}


# --- S04-3 -------------------------------------------------------------------

@pytest.mark.parametrize('overrides', [
    {'note': ['a']}, {'note': {'a': 1}}, {'note': 5},
    {'target_id': ['a']}, {'target_id': 7},
    {'team_code': {'x': 1}}, {'team_code': 3},
    {'reason': ['x']}, {'reason': {'a': 1}}, {'target_type': ['other']},
])
def test_report_with_non_string_fields_is_400_not_500(client, overrides):
    body = {'target_type': 'other', 'reason': 'x'}
    body.update(overrides)
    response = client.post(f'/devices/{DEVICE_A}/reports', json=body, headers=_as(DEVICE_A))
    assert response.status_code == 400


def test_report_with_null_optionals_is_still_accepted(client):
    response = client.post(f'/devices/{DEVICE_A}/reports', headers=_as(DEVICE_A),
                           json={'target_type': 'other', 'reason': 'x', 'note': None,
                                 'target_id': None, 'team_code': None})
    assert response.status_code == 201


# --- S06-4 -------------------------------------------------------------------

def test_replaying_a_hidden_comments_id_does_not_return_its_body(client, team):
    comment_id = new_uuid()
    first = client.post(f'/matches/{MATCH_UUID}/comments', headers=_as(DEVICE_A),
                        json={'id': comment_id, 'body': 'rude words'})
    assert first.status_code == 201
    MatchComment.objects(uuid=comment_id).update(set__hidden_at=datetime.utcnow(),
                                                 set__hidden_by='op')

    replay = client.post(f'/matches/{MATCH_UUID}/comments', headers=_as(DEVICE_A),
                         json={'id': comment_id, 'body': 'rude words'})
    assert replay.status_code == 410
    assert replay.get_json() == {'reason': 'hidden'}
    assert 'rude' not in replay.get_data(as_text=True)


def test_replaying_a_visible_comment_still_returns_it(client, team):
    comment_id = new_uuid()
    body = {'id': comment_id, 'body': 'fine'}
    client.post(f'/matches/{MATCH_UUID}/comments', headers=_as(DEVICE_A), json=body)
    replay = client.post(f'/matches/{MATCH_UUID}/comments', headers=_as(DEVICE_A), json=body)
    assert replay.status_code == 200
    assert replay.get_json()['comment']['body'] == 'fine'


# --- S06-5 -------------------------------------------------------------------

def test_block_response_shows_the_canonical_code_only_to_active_members(client, team):
    Team.objects(code=TEAM).update_one(set__current_code='ROTATED1', set__previous_code=TEAM)

    created = client.post(f'/devices/{DEVICE_A}/blocks', json={'member_id': 'member-b'},
                          headers=_as(DEVICE_A))
    assert created.status_code == 201
    assert created.get_json()['team_code'] == TEAM  # canonical, never the rotated join code
    again = client.post(f'/devices/{DEVICE_A}/blocks', json={'member_id': 'member-b'},
                        headers=_as(DEVICE_A))
    assert again.get_json()['team_code'] == TEAM
    listing = client.get(f'/devices/{DEVICE_A}/blocks', headers=_as(DEVICE_A))
    assert listing.get_json()['blocks'][0]['team_code'] == TEAM

    DeviceTeamMembership.objects(device_id=DEVICE_A).update(set__removed_at=datetime.utcnow())
    listing = client.get(f'/devices/{DEVICE_A}/blocks', headers=_as(DEVICE_A))
    assert listing.get_json()['blocks'][0]['team_code'] is None


def test_block_of_a_foreign_members_id_reveals_no_team_code(client, team):
    stranger = new_uuid()
    response = client.post(f'/devices/{stranger}/blocks', json={'member_id': 'member-b'},
                           headers=_as(stranger))
    assert response.status_code == 201
    assert response.get_json()['team_code'] is None
    assert TEAM not in response.get_data(as_text=True)


# --- S08-01 ------------------------------------------------------------------

def test_export_hides_team_code_for_removed_memberships(client, team):
    Team.objects(code=TEAM).update_one(set__current_code='ROTATED2', set__previous_code=TEAM)
    DeviceTeamMembership.objects(device_id=DEVICE_B).update(set__removed_at=datetime.utcnow())
    client.post(f'/devices/{DEVICE_B}/blocks', json={'member_id': 'member-a'},
                headers=_as(DEVICE_B))

    removed_export = client.get(f'/devices/{DEVICE_B}/export', headers=_as(DEVICE_B)).get_json()
    assert removed_export['memberships'][0]['team_code'] is None
    assert removed_export['memberships'][0]['removed_at'] is not None
    assert 'ROTATED2' not in str(removed_export)
    assert all(block['team_code'] is None for block in removed_export['blocks'])

    active_export = client.get(f'/devices/{DEVICE_A}/export', headers=_as(DEVICE_A)).get_json()
    assert active_export['memberships'][0]['team_code'] == TEAM
    assert 'ROTATED2' not in str(active_export)


def test_a_reporters_export_does_not_tell_whether_a_code_names_a_team(client, team):
    Team.objects(code=TEAM).update_one(set__current_code='ROTATED3', upsert=True)
    stranger = new_uuid()
    for device_id in (stranger, DEVICE_A):
        for code in (TEAM.lower(), 'ROTATED3', 'NOSUCHCODE'):
            assert client.post(f'/devices/{device_id}/reports', headers=_as(device_id),
                               json={'target_type': 'other', 'reason': 'x', 'team_code': code}
                               ).status_code == 201

    def exported_codes(device_id):
        export = client.get(f'/devices/{device_id}/export', headers=_as(device_id)).get_json()
        return [report['team_code'] for report in export['reports']]
    assert exported_codes(stranger) == [None, None, None]
    assert exported_codes(DEVICE_A) == [TEAM, TEAM, None]


# --- S03-6 -------------------------------------------------------------------

def test_default_body_caps_are_2_mib_and_16_mib_for_uploads():
    from config import Config
    assert Config.MAX_CONTENT_LENGTH == 2 * 1024 * 1024
    assert Config.MAX_UPLOAD_CONTENT_LENGTH == 16 * 1024 * 1024
