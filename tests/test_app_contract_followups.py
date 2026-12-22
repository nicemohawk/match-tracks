"""Wire details the iOS contract run relies on: UTC times and optional trailing slashes."""

from datetime import datetime

import pytest

from match_tracks.models import CommunityField, LiveStatus, Match, MatchEvent, Player
from tests.helpers import make_field_outline, make_field_payload, make_match_track, \
    make_session_payload, new_uuid, register_device


@pytest.mark.parametrize('sent, returned', [
    ('2026-07-13T18:04:00Z', '2026-07-13T18:04:00Z'),
    ('2026-07-13T20:04:00.250000+02:00', '2026-07-13T18:04:00.250000Z'),
    ('2026-07-13T18:04:00', '2026-07-13T18:04:00Z'),
])
def test_session_times_are_returned_as_utc_with_a_zone(client, admin_headers, sent, returned):
    device_uuid = register_device(client, admin_headers)
    payload = make_session_payload(new_uuid(), sent, make_match_track(39.33, -82.1, num_points=5))
    added = client.post(f'/devices/{device_uuid}/sessions/', json={'sessions': [payload]},
                        headers={'X-Device-ID': device_uuid})
    assert added.get_json()['added_sessions'][0]['recorded_at'] == returned

    listing = client.get(f'/devices/{device_uuid}/sessions/', headers={'X-Device-ID': device_uuid})
    assert listing.get_json()['sessions'][0]['recorded_at'] == returned


def test_field_times_are_returned_as_utc_with_a_zone(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    payload = make_field_payload(new_uuid(), '2026-07-13T18:04:00Z',
                                 make_field_outline(39.33, -82.1))
    added = client.post(f'/devices/{device_uuid}/fields/', json={'fields': [payload]},
                        headers={'X-Device-ID': device_uuid})
    assert added.get_json()['added_fields'][0]['recorded_at'] == '2026-07-13T18:04:00Z'

    CommunityField.objects.update(set__created_at=datetime(2026, 7, 14, 1, 2, 3))
    listing = client.get(f'/devices/{device_uuid}/fields/', headers={'X-Device-ID': device_uuid})
    assert listing.get_json()['fields'][0]['recorded_at'] == '2026-07-14T01:02:03Z'


@pytest.mark.parametrize('slash', ['', '/'])
def test_uploads_are_accepted_with_or_without_a_trailing_slash(client, slash):
    device_uuid = new_uuid()
    headers = {'X-Device-ID': device_uuid}
    registered = client.post(f'/devices{slash}', headers=headers,
                             json={'vendor_identifier': device_uuid, 'name': 'Slash'})
    assert registered.status_code == 200

    session = make_session_payload(new_uuid(), '2026-07-13T18:04:00Z', [])
    field = make_field_payload(new_uuid(), '2026-07-13T18:04:00Z', make_field_outline(39.33, -82.1))
    sessions = client.post(f'/devices/{device_uuid}/sessions{slash}', headers=headers,
                           json={'sessions': [session]})
    fields = client.post(f'/devices/{device_uuid}/fields{slash}', headers=headers,
                         json={'fields': [field]})
    assert (sessions.status_code, fields.status_code) == (200, 200)
    assert Match.objects(uuid=session['uuid']).count() == 1
    assert CommunityField.objects(uuid=field['uuid']).count() == 1


def test_only_the_accepted_stats_are_stored(client):
    device_uuid, match_uuid = new_uuid(), new_uuid()
    kept = {'total_distance_m': 9000.0, 'time_on_pitch_s': 3000, 'sprint_count': 4,
            'mean_x': 0.5, 'mean_y': 0.25}
    dropped = {'avg_hr': 150, 'workrate_score': 71.25, 'effort_source': 'gps+hr',
               'position_role': 'midfielder', 'position_side': 'left', 'run_count': 9,
               'speed_zones': {'walking_s': 5}, 'reported_positions': [], 'unknown': 1}
    for _ in range(2):  # the first upload and a re-upload
        session = make_session_payload(match_uuid, '2026-07-13T18:04:00Z', [],
                                       stats={**kept, **dropped})
        response = client.post(f'/devices/{device_uuid}/sessions/', json={'sessions': [session]},
                               headers={'X-Device-ID': device_uuid})
        assert response.status_code == 200
        assert Match.objects(uuid=match_uuid).get().stats == kept


def test_only_the_player_sees_a_stored_effort_score(client, membership):
    """A score stored before uploads dropped it reaches no team view."""
    team_code = 'EFFORT-TEAM'
    match_uuids = {new_uuid(): new_uuid() for _ in range(5)}  # enough for a formation
    for device_uuid, match_uuid in match_uuids.items():
        membership(device_uuid, team_code)
        Player(device_id=device_uuid, name='P').save()
        Match(uuid=match_uuid, device_id=device_uuid, team_code=team_code,
              recorded_at=datetime.utcnow(), duration_s=60,
              events=[{'id': new_uuid(), 'kind': 'goalMine', 'date': '2026-07-13T18:04:00Z'}],
              stats={'time_on_pitch_s': 60, 'mean_x': 0.5, 'mean_y': 0.5,
                     'workrate_score': 71.25, 'effort_source': 'gps+hr'}).save()
        MatchEvent(event_uuid=new_uuid(), match_uuid=match_uuid, team_code=team_code,
                   device_id=device_uuid, kind='goalMine', date=datetime.utcnow()).save()
        LiveStatus(device_id=device_uuid, team_code=team_code, match_uuid=match_uuid).save()
    (player, match_uuid), (teammate, _), *_ = match_uuids.items()

    for path in ('stats', 'matches', 'formation', 'events', 'live'):
        response = client.get(f'/teams/{team_code}/{path}', headers={'X-Device-ID': teammate})
        assert response.status_code in (200, 204), path
        body = response.get_data(as_text=True)
        assert 'member_id' in body, path  # the view has rows, so a leak would show
        assert '71.25' not in body and 'effort' not in body and 'workrate' not in body, path

    denied = client.get(f'/devices/{player}/matches/{match_uuid}',
                        headers={'X-Device-ID': teammate})
    assert denied.status_code == 403
    own = client.get(f'/devices/{player}/matches/{match_uuid}', headers={'X-Device-ID': player})
    assert own.get_json()['match']['stats']['workrate_score'] == 71.25
