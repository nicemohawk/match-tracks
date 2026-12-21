"""Non-string JSON values that reach mongoengine filters or fields get a 400.

A list or dict where a route expects a string must never become a query
operator (``{"$ne": ...}``) or a 500 from a failed save.
"""

import pytest

from match_tracks.models import DeviceTeamMembership, Match, Team

DEVICE = '5a1e0000-0000-4000-8000-000000000001'
NON_STRINGS = [['TYPES-A'], {'$ne': 'nothing'}]


@pytest.fixture()
def member_of_team(app, membership):
    membership(DEVICE, 'TYPES-A')
    return 'TYPES-A'


@pytest.mark.parametrize('bad_value', NON_STRINGS)
def test_live_post_rejects_non_string_team_code(client, member_of_team, bad_value):
    response = client.post(f'/devices/{DEVICE}/live', headers={'X-Device-ID': DEVICE},
                           json={'match_uuid': 'm-1', 'sequence': 1, 'team_code': bad_value})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_team_code'}


@pytest.mark.parametrize('bad_value', NON_STRINGS)
def test_captain_handover_rejects_non_string_member_id(client, member_of_team, bad_value):
    DeviceTeamMembership.objects(device_id=DEVICE).update(set__role='captain',
                                                          set__member_id='captain-member')
    response = client.post(f'/teams/{member_of_team}/captain', headers={'X-Device-ID': DEVICE},
                           json={'member_id': bad_value})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_member_id'}
    assert DeviceTeamMembership.objects(device_id=DEVICE).first().role == 'captain'


@pytest.mark.parametrize('bad_value', NON_STRINGS)
def test_comment_post_rejects_non_string_id(client, member_of_team, bad_value):
    Match(uuid='types-match', team_code=member_of_team, device_id=DEVICE).save()
    response = client.post('/matches/types-match/comments', headers={'X-Device-ID': DEVICE},
                           json={'id': bad_value, 'body': 'hello'})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_id'}


@pytest.mark.parametrize('bad_value', NON_STRINGS)
def test_team_patch_rejects_non_string_name(client, member_of_team, bad_value):
    Team.objects(code=member_of_team).update(set__owner_device_id=DEVICE, set__name='Before')
    response = client.patch(f'/teams/{member_of_team}', headers={'X-Device-ID': DEVICE},
                            json={'name': bad_value})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_name'}
    assert Team.objects(code=member_of_team).first().name == 'Before'
