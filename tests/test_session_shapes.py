"""S32-1: a session upload whose ``stats``, ``events`` or ``track`` has the wrong
shape is refused whole with a 400, on first upload and on re-upload, and a
malformed match already stored never takes the team's reads down."""

from datetime import datetime

import pytest

from match_tracks.models import DeviceTeamMembership, Match
from tests.helpers import make_extended_session_payload, new_uuid

DEVICE = '5e550000-0000-4000-8000-000000000001'
TEAM = 'SHAPE-TEAM'
RECORDED_AT = '2026-07-13T18:04:00Z'

BAD_SHAPES = [
    ({'stats': [1]}, 'invalid_stats'),
    ({'stats': 'fast'}, 'invalid_stats'),
    ({'stats': {'time_on_pitch_s': 'x'}}, 'invalid_stats'),
    ({'stats': {'sprint_count': True}}, 'invalid_stats'),
    ({'stats': {'mean_x': [0.5]}}, 'invalid_stats'),
    ({'stats': {'$gt': 1}}, 'invalid_stats'),
    ({'events': ['x']}, 'invalid_events'),
    ({'events': 'x'}, 'invalid_events'),
    ({'events': {'id': 'e-1'}}, 'invalid_events'),
    ({'events': [{'$set': 1}]}, 'invalid_events'),
    ({'track': 'str'}, 'invalid_track'),
    ({'track': [[1, 2]]}, 'invalid_track'),
    ({'track': {'coordinates': 'x'}}, 'invalid_track'),
    ({'track': {'coordinates': [[1]]}}, 'invalid_track'),
    ({'track': {'coordinates': [[1, 2, 3]]}}, 'invalid_track'),
    ({'track': {'coordinates': [['a', 'b']]}}, 'invalid_track'),
]


@pytest.fixture()
def member(app, membership):
    membership(DEVICE, TEAM)
    return {'X-Device-ID': DEVICE}


def _upload(client, headers, session_uuid, **overrides):
    payload = make_extended_session_payload(
        session_uuid, RECORDED_AT, [[44.1, -84.1], [44.1001, -84.1001]], team_code=TEAM,
        duration_s=600.0, stats={'time_on_pitch_s': 600, 'sprint_count': 2},
        events=[{'id': new_uuid(), 'kind': 'goalMine'}])
    payload.update(overrides)
    return client.post(f'/devices/{DEVICE}/sessions/', headers=headers,
                       json={'sessions': [payload]})


@pytest.mark.parametrize('overrides, reason', BAD_SHAPES, ids=repr)
def test_a_first_upload_with_a_bad_shape_is_refused_and_stores_nothing(
        client, member, overrides, reason):
    session_uuid = new_uuid()
    response = _upload(client, member, session_uuid, **overrides)
    assert response.status_code == 400
    assert response.get_json() == {'reason': reason}
    assert Match.objects(uuid=session_uuid).first() is None


@pytest.mark.parametrize('overrides, reason', BAD_SHAPES, ids=repr)
def test_a_reupload_with_a_bad_shape_is_refused_and_leaves_the_match_as_it_was(
        client, member, overrides, reason):
    session_uuid = new_uuid()
    assert _upload(client, member, session_uuid).status_code == 200
    before = Match.objects(uuid=session_uuid).first().to_mongo().to_dict()

    response = _upload(client, member, session_uuid, **overrides)
    assert response.status_code == 400
    assert response.get_json() == {'reason': reason}
    assert Match.objects(uuid=session_uuid).first().to_mongo().to_dict() == before
    assert client.get(f'/teams/{TEAM}/stats', headers=member).status_code == 200


def test_null_stats_events_and_track_are_still_accepted(client, member):
    session_uuid = new_uuid()
    response = _upload(client, member, session_uuid, stats=None, events=None, track=None)
    assert response.status_code == 200
    stats = {'time_on_pitch_s': None, 'total_distance_m': 1.5, 'mean_x': 0, 'other': 'kept'}
    assert _upload(client, member, session_uuid, stats=stats).status_code == 200
    assert Match.objects(uuid=session_uuid).first().stats['other'] == 'kept'


@pytest.mark.parametrize('malformed', [
    {'stats': [1]}, {'stats': {'time_on_pitch_s': 'x'}}, {'stats': {'mean_x': 'x'}},
    {'events': ['x']}, {'events': 'x'}], ids=repr)
def test_a_malformed_stored_match_is_skipped_by_the_team_reads(client, member, malformed):
    assert _upload(client, member, new_uuid()).status_code == 200
    DeviceTeamMembership.objects(device_id=DEVICE).update(set__role='captain')
    # Written straight to the collection, as an older server version could have.
    Match._get_collection().insert_one(dict({
        '_id': new_uuid(), 'device_id': DEVICE, 'team_code': TEAM,
        'recorded_at': datetime.utcnow(), 'duration_s': 600.0,
        'stats': {'time_on_pitch_s': 60, 'mean_x': 0.5, 'mean_y': 0.5}, 'events': []},
        **malformed))

    stats = client.get(f'/teams/{TEAM}/stats', headers=member)
    assert stats.status_code == 200
    [player] = stats.get_json()['players']
    assert player['matches_played'] == 1 and player['goals'] == 1
    assert client.get(f'/teams/{TEAM}/matches', headers=member).status_code == 200
    formation = client.get(f'/teams/{TEAM}/formation', headers=member)
    assert formation.status_code == 404  # one player, so too few to fit; not a 500
    assert formation.get_json() == {'reason': 'insufficient_data'}
