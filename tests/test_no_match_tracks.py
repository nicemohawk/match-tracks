"""The server holds no match GPS: a session's track is ignored, one stored by an
older build is never returned, and an event keeps no location."""

import json
from datetime import datetime

import pytest

from match_tracks.models import Device, Match, MatchEvent
from tests.helpers import make_extended_session_payload, make_field_outline, make_field_payload, new_uuid

RECORDED_AT = '2026-07-13T18:04:00Z'
# Values that appear nowhere but in a track or a location.
LATITUDE, LONGITUDE = 41.98765, -83.12345
TRACK = {'coordinates': [[LATITUDE, LONGITUDE], [LATITUDE, LONGITUDE + 0.0001]]}

ANY_TRACK = [TRACK, {'coordinates': []}, None, 'str', 7, [[LATITUDE, LONGITUDE]],
             {'coordinates': 'x'}, {'coordinates': [[1, 2, 3], ['a']]},
             {'$where': LATITUDE, 'a.b': 1}]


def _upload(client, device_id, session):
    return client.post(f'/devices/{device_id}/sessions/', headers={'X-Device-ID': device_id},
                       json={'sessions': [session]})


def _holds_location(value):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return '41.98765' in text or '83.12345' in text


@pytest.mark.parametrize('track', ANY_TRACK, ids=repr)
def test_any_track_is_accepted_and_ignored(client, track):
    device_id, match_uuid = new_uuid(), new_uuid()
    session = {'uuid': match_uuid, 'recorded_at': RECORDED_AT, 'duration_s': 60.0, 'track': track}

    for _ in range(2):  # first upload and re-upload
        response = _upload(client, device_id, session)
        assert response.status_code == 200
        body = response.get_json()
        assert body['added_sessions'] == [{'uuid': match_uuid, 'recorded_at': RECORDED_AT}]
        assert body['rejected_sessions'] == []

    stored = Match._get_collection().find_one({'_id': match_uuid})
    assert 'track' not in stored and stored['duration_s'] == 60.0
    assert not _holds_location(Device._get_collection().find_one({'vendor_identifier': device_id}))


def test_registration_neither_stores_nor_echoes_a_session_track(client):
    device_id = new_uuid()
    response = client.post('/devices/', headers={'X-Device-ID': device_id}, json={
        'vendor_identifier': device_id,
        'sessions': [{'uuid': new_uuid(), 'recorded_at': RECORDED_AT, 'track': TRACK}]})

    assert response.status_code == 200
    assert not _holds_location(response.get_data(as_text=True))
    assert not _holds_location(Device._get_collection().find_one({'vendor_identifier': device_id}))


def test_tracks_an_older_build_stored_are_never_returned_but_field_outlines_are(client):
    device_id, match_uuid, session_uuid, field_uuid = (new_uuid() for _ in range(4))
    outline = make_field_outline(41.25, -83.5)
    recorded_at = datetime(2026, 7, 1)
    Device._get_collection().insert_one({
        'vendor_identifier': device_id,
        'sessions': [{'uuid': session_uuid, 'recorded_at': recorded_at, 'track': TRACK}],
        'fields': [{'uuid': field_uuid, 'recorded_at': recorded_at,
                    'track': {'coordinates': outline}}]})
    Match._get_collection().insert_one({
        '_id': match_uuid, 'device_id': device_id, 'recorded_at': recorded_at, 'track': TRACK,
        'events': [], 'stats': {}, 'created_at': recorded_at})
    headers = {'X-Device-ID': device_id}

    bodies = {path: client.get(f'/devices/{device_id}{path}', headers=headers) for path in (
        '/', '/sessions/', '/fields/', '/matches', f'/matches/{match_uuid}', '/export')}
    bodies['PUT'] = client.put(f'/devices/{device_id}/', headers=headers, json={'name': 'Watch'})
    bodies['POST'] = client.post('/devices/', headers=headers,
                                 json={'vendor_identifier': device_id, 'name': 'Watch'})

    for path, response in bodies.items():
        assert response.status_code == 200, path
        assert not _holds_location(response.get_data(as_text=True)), path
    assert [entry['uuid'] for entry in bodies['/sessions/'].get_json()['sessions']] == [
        session_uuid, match_uuid]
    assert 'track' not in bodies[f'/matches/{match_uuid}'].get_json()['match']
    export = bodies['/export'].get_json()
    assert 'track' not in export['matches'][0] and 'track' not in export['device']['sessions'][0]
    for fields in (bodies['/fields/'].get_json()['fields'], export['device']['fields'],
                   bodies['/'].get_json()['device']['fields']):
        assert fields[0]['track'] == {'coordinates': outline}


def test_field_uploads_still_store_and_echo_their_outline(client):
    device_id, outline = new_uuid(), make_field_outline(41.25, -83.5)
    response = client.post(
        f'/devices/{device_id}/fields/', headers={'X-Device-ID': device_id},
        json={'fields': [make_field_payload(new_uuid(), RECORDED_AT, outline)]})

    assert response.get_json()['added_fields'][0]['track'] == {'coordinates': outline}


def test_uploaded_events_keep_only_the_keys_the_server_uses(client):
    device_id, match_uuid, event_id = new_uuid(), new_uuid(), new_uuid()
    kept = {'id': event_id, 'kind': 'goalMine', 'date': RECORDED_AT, 'note': 'volley',
            'source': 'manual'}
    located = {**kept, 'lat': LATITUDE, 'location': {'longitude': LONGITUDE}, 'player': 'x'}
    nested = {'id': new_uuid(), 'kind': 'flag', 'note': {'at': [LATITUDE, LONGITUDE]},
              'source': [LATITUDE]}
    session = make_extended_session_payload(match_uuid, RECORDED_AT, [], events=[located, nested])

    assert _upload(client, device_id, session).status_code == 200

    assert Match.objects(uuid=match_uuid).get().events == [
        kept, {'id': nested['id'], 'kind': 'flag'}]
    row = MatchEvent.objects(event_uuid=event_id).get()
    assert (row.kind, row.note, row.source) == ('goalMine', 'volley', 'manual')
    assert not any(map(_holds_location, MatchEvent._get_collection().find()))
