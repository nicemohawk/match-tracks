"""Removed and departed members leave every team view (S30 M1).

A captain's soft removal and a member's own leave both take the device out of
every team aggregate and list: formation, stats, matches, live, the events
timeline, the members list, and the lineup/next member slots. Their matches
stay theirs (``Match.team_code`` is untouched); the team views filter by active
membership at read time, so a restored member's history comes back.
"""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import (DeviceTeamMembership, LiveStatus, Match, MatchEvent,
                                 Player)
from tests.helpers import create_team, new_uuid

LEAVER_NAME = 'Zed Leaverson'
STAYING_PLAYER_COUNT = 5  # plus the captain: enough players for a formation


def _join(client, device_id, code):
    response = client.post(f'/devices/{device_id}/teams', json={'team_code': code},
                           headers={'X-Device-ID': device_id})
    assert response.status_code == 201, response.get_data(as_text=True)


def _seed_member_data(device_id, code, name, mean_x, mean_y):
    """A recent match, live snapshot and timeline event for one member."""
    recently = datetime.utcnow() - timedelta(hours=1)
    Player(device_id=device_id, name=name).save()
    Match(uuid=new_uuid(), device_id=device_id, team_code=code, recorded_at=recently,
          duration_s=5400.0,
          stats={'mean_x': mean_x, 'mean_y': mean_y, 'time_on_pitch_s': 3600.0,
                 'total_distance_m': 8000.0, 'sprint_count': 3},
          events=[{'kind': 'goalMine'}]).save()
    LiveStatus(device_id=device_id, team_code=code, match_uuid=new_uuid(), sequence=1,
               updated_at=datetime.utcnow(), x=mean_x, y=mean_y).save()
    MatchEvent(event_uuid=new_uuid(), match_uuid=new_uuid(), team_code=code,
               device_id=device_id, kind='goalMine', date=recently).save()


@pytest.fixture()
def team_with_leaver(client):
    """(code, captain_id, leaver_id, leaver_member_id) for a team of seven."""
    code = create_team(client)
    captain_id = new_uuid()
    _join(client, captain_id, code)
    _seed_member_data(captain_id, code, 'Cap Tain', 0.06, 0.5)
    for index in range(STAYING_PLAYER_COUNT):
        player_id = new_uuid()
        _join(client, player_id, code)
        _seed_member_data(player_id, code, f'Stay Player{index}', 0.22 + 0.1 * index, 0.2 + 0.1 * index)
    leaver_id = new_uuid()
    _join(client, leaver_id, code)
    _seed_member_data(leaver_id, code, LEAVER_NAME, 0.82, 0.5)
    leaver_member_id = DeviceTeamMembership.objects(
        device_id=leaver_id, team_code=code).first().member_id

    captain = {'X-Device-ID': captain_id}
    kickoff = (datetime.utcnow() + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    assert client.put(f'/teams/{code}/lineup', headers=captain, json={'slots': [
        {'member_id': leaver_member_id, 'x': 0.5, 'y': 0.5},
        {'name': 'Off-app Olly', 'x': 0.2, 'y': 0.2}]}).status_code == 204
    assert client.put(f'/teams/{code}/next', headers=captain, json={
        'kickoff': kickoff, 'in': [{'member_id': leaver_member_id},
                                   {'name': 'Off-app Olly'}]}).status_code == 204
    return code, captain_id, leaver_id, leaver_member_id


def _remove(client, code, captain_id, leaver_id, leaver_member_id):
    response = client.delete(f'/teams/{code}/members/{leaver_member_id}',
                             headers={'X-Device-ID': captain_id})
    assert response.status_code == 204


def _leave(client, code, captain_id, leaver_id, leaver_member_id):
    response = client.delete(f'/devices/{leaver_id}/teams/{code}',
                             headers={'X-Device-ID': leaver_id})
    assert response.status_code == 204


TEAM_READ_ROUTES = ['', '/formation', '/stats', '/matches', '/live', '/events',
                    '/lineup', '/next']


@pytest.mark.parametrize('departure', [_remove, _leave], ids=['removed', 'departed'])
@pytest.mark.parametrize('route', TEAM_READ_ROUTES)
def test_departed_member_absent_from_every_team_read_route(client, team_with_leaver,
                                                           departure, route):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    before = client.get(f'/teams/{code}{route}', headers={'X-Device-ID': captain_id})
    assert before.status_code == 200, before.get_data(as_text=True)
    body_before = before.get_data(as_text=True)
    assert LEAVER_NAME in body_before or leaver_member_id in body_before

    departure(client, code, captain_id, leaver_id, leaver_member_id)

    after = client.get(f'/teams/{code}{route}', headers={'X-Device-ID': captain_id})
    assert after.status_code == 200, after.get_data(as_text=True)
    body_after = after.get_data(as_text=True)
    assert LEAVER_NAME not in body_after
    assert leaver_member_id not in body_after
    assert 'Stay Player0' in body_after or 'Off-app Olly' in body_after


@pytest.mark.parametrize('departure', [_remove, _leave], ids=['removed', 'departed'])
def test_departure_deletes_the_live_snapshot_for_that_team(client, team_with_leaver,
                                                           departure):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    departure(client, code, captain_id, leaver_id, leaver_member_id)
    assert LiveStatus.objects(device_id=leaver_id).first() is None
    assert LiveStatus.objects(device_id=captain_id).first() is not None
    # The leaver's own matches stay theirs, still tagged with the team.
    assert Match.objects(device_id=leaver_id, team_code=code).count() == 1


def _comment_calls(client, captain_id, match_uuid):
    """(GET, POST) responses for comments on a match, as the captain."""
    captain = {'X-Device-ID': captain_id}
    read = client.get(f'/matches/{match_uuid}/comments', headers=captain)
    post = client.post(f'/matches/{match_uuid}/comments', headers=captain,
                       json={'id': new_uuid(), 'body': 'Nice run'})
    return read, post


@pytest.mark.parametrize('departure', [_remove, _leave], ids=['removed', 'departed'])
def test_comments_on_a_departed_authors_match_are_refused(client, team_with_leaver,
                                                          departure):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    match_uuid = Match.objects(device_id=leaver_id).first().uuid
    read, post = _comment_calls(client, captain_id, match_uuid)
    assert (read.status_code, post.status_code) == (200, 201)

    departure(client, code, captain_id, leaver_id, leaver_member_id)

    read, post = _comment_calls(client, captain_id, match_uuid)
    for response in (read, post):
        assert response.status_code == 403
        assert response.get_json() == {'reason': 'not_a_member'}


def test_comments_on_a_restored_authors_match_return(client, team_with_leaver):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    match_uuid = Match.objects(device_id=leaver_id).first().uuid
    _remove(client, code, captain_id, leaver_id, leaver_member_id)
    assert client.post(f'/teams/{code}/members/{leaver_member_id}/restore',
                       headers={'X-Device-ID': captain_id}).status_code == 204

    read, post = _comment_calls(client, captain_id, match_uuid)
    assert (read.status_code, post.status_code) == (200, 201)


def _lineup_set_by_leaver(client, code, captain_id, leaver_id, leaver_member_id):
    """The leaver, made coach, writes the lineup; returns its `updated_by`."""
    assert client.put(f'/teams/{code}/members/{leaver_member_id}/role', json={'role': 'coach'},
                      headers={'X-Device-ID': captain_id}).status_code == 204
    assert client.put(f'/teams/{code}/lineup', headers={'X-Device-ID': leaver_id},
                      json={'slots': [{'name': 'Off-app Olly', 'x': 0.2, 'y': 0.2}]}
                      ).status_code == 204
    return _lineup_updated_by(client, code, captain_id)


def _lineup_updated_by(client, code, captain_id):
    response = client.get(f'/teams/{code}/lineup', headers={'X-Device-ID': captain_id})
    assert response.status_code == 200
    return response.get_json()['updated_by']


@pytest.mark.parametrize('departure', [_remove, _leave], ids=['removed', 'departed'])
def test_lineup_updated_by_is_null_once_its_author_departs(client, team_with_leaver, departure):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    assert _lineup_set_by_leaver(client, code, captain_id, leaver_id,
                                 leaver_member_id) == LEAVER_NAME
    departure(client, code, captain_id, leaver_id, leaver_member_id)
    assert _lineup_updated_by(client, code, captain_id) is None


def test_lineup_updated_by_returns_when_its_author_is_restored(client, team_with_leaver):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    _lineup_set_by_leaver(client, code, captain_id, leaver_id, leaver_member_id)
    _remove(client, code, captain_id, leaver_id, leaver_member_id)
    assert client.post(f'/teams/{code}/members/{leaver_member_id}/restore',
                       headers={'X-Device-ID': captain_id}).status_code == 204
    assert _lineup_updated_by(client, code, captain_id) == LEAVER_NAME


@pytest.mark.parametrize('route', ['', '/formation', '/stats', '/matches', '/events',
                                   '/lineup', '/next'])
def test_restored_member_reappears_in_team_views(client, team_with_leaver, route):
    code, captain_id, leaver_id, leaver_member_id = team_with_leaver
    captain = {'X-Device-ID': captain_id}
    _remove(client, code, captain_id, leaver_id, leaver_member_id)
    assert client.post(f'/teams/{code}/members/{leaver_member_id}/restore',
                       headers=captain).status_code == 204

    body = client.get(f'/teams/{code}{route}', headers=captain).get_data(as_text=True)
    assert LEAVER_NAME in body or leaver_member_id in body
