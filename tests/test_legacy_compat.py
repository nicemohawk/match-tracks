"""Acceptance tests for the legacy (pre-upgrade) device endpoints.

These endpoints (POST/GET /devices/{uuid}/sessions/ and
POST/GET /devices/{uuid}/fields/) must keep working exactly as they did
before the backend upgrade: existing watch firmware in the field posts
sessions and fields in this shape and cannot be updated in lockstep with the
server, so nothing here may become a breaking change.

Acceptance criteria covered (see task spec):
    (1) legacy-only fields POST succeeds with 'added_fields'
    (2) legacy-only sessions POST succeeds with 'added_sessions'; GET
        sessions echoes the stored track; unknown extra keys are tolerated;
        unauthenticated POST is rejected with 401.
"""

from match_tracks.models import CommunityField
from tests.helpers import make_field_outline, make_match_track, make_field_payload, \
    make_session_payload, register_device, new_uuid

BASE_LATITUDE = 39.33
BASE_LONGITUDE = -82.10


def test_legacy_fields_upload_returns_added_fields(client, admin_headers):
    """(1) A legacy-only fields POST (no extended keys) succeeds and reports 'added_fields'."""
    device_uuid = register_device(client, admin_headers)
    outline_coordinates = make_field_outline(BASE_LATITUDE, BASE_LONGITUDE)
    field_uuid = "11111111-1111-1111-1111-111111111111"
    field_payload = make_field_payload(field_uuid, '2026-07-13T18:04:00Z', outline_coordinates)

    response = client.post(
        f'/devices/{device_uuid}/fields/',
        json={'fields': [field_payload]},
        headers=admin_headers,
    )

    assert response.status_code == 200
    response_body = response.get_json()
    assert 'added_fields' in response_body
    assert len(response_body['added_fields']) == 1


def test_legacy_sessions_upload_returns_added_sessions(client, admin_headers):
    """(2) A legacy-only sessions POST (no extended keys) succeeds and reports 'added_sessions'."""
    device_uuid = register_device(client, admin_headers)
    coordinates = make_match_track(BASE_LATITUDE, BASE_LONGITUDE + 1.0, num_points=10)
    session_uuid = "22222222-2222-2222-2222-222222222222"
    session_payload = make_session_payload(session_uuid, '2026-07-13T18:04:00Z', coordinates)

    response = client.post(
        f'/devices/{device_uuid}/sessions/',
        json={'sessions': [session_payload]},
        headers=admin_headers,
    )

    assert response.status_code == 200
    response_body = response.get_json()
    assert 'added_sessions' in response_body
    assert len(response_body['added_sessions']) == 1


def test_legacy_sessions_get_echoes_stored_track(client, admin_headers):
    """(2) GET /devices/{uuid}/sessions/ echoes back the exact coordinates that were uploaded."""
    device_uuid = register_device(client, admin_headers)
    coordinates = make_match_track(BASE_LATITUDE, BASE_LONGITUDE + 2.0, num_points=10)
    session_uuid = "33333333-3333-3333-3333-333333333333"
    session_payload = make_session_payload(session_uuid, '2026-07-13T18:04:00Z', coordinates)

    post_response = client.post(
        f'/devices/{device_uuid}/sessions/',
        json={'sessions': [session_payload]},
        headers=admin_headers,
    )
    assert post_response.status_code == 200

    get_response = client.get(f'/devices/{device_uuid}/sessions/', headers=admin_headers)

    assert get_response.status_code == 200
    stored_sessions = get_response.get_json()['sessions']
    assert len(stored_sessions) == 1
    assert stored_sessions[0]['track']['coordinates'] == coordinates


def test_legacy_sessions_upload_tolerates_unknown_extra_keys(client, admin_headers):
    """(2) Extra/unknown keys on a session object must not cause an error."""
    device_uuid = register_device(client, admin_headers)
    coordinates = make_match_track(BASE_LATITUDE, BASE_LONGITUDE + 3.0, num_points=10)
    session_uuid = "44444444-4444-4444-4444-444444444444"
    session_payload = make_session_payload(
        session_uuid, '2026-07-13T18:04:00Z', coordinates,
        firmware_version='7.2.1', an_unrecognized_future_field={'nested': True},
    )

    response = client.post(
        f'/devices/{device_uuid}/sessions/',
        json={'sessions': [session_payload]},
        headers=admin_headers,
    )

    assert response.status_code == 200
    assert 'added_sessions' in response.get_json()


def test_legacy_sessions_upload_requires_authentication(client, bare_client, admin_headers):
    """(2) An unauthenticated POST to the sessions endpoint is rejected with 401."""
    device_uuid = register_device(client, admin_headers)
    coordinates = make_match_track(BASE_LATITUDE, BASE_LONGITUDE + 4.0, num_points=10)
    session_uuid = "55555555-5555-5555-5555-555555555555"
    session_payload = make_session_payload(session_uuid, '2026-07-13T18:04:00Z', coordinates)

    response = bare_client.post(
        f'/devices/{device_uuid}/sessions/',
        json={'sessions': [session_payload]},
    )

    assert response.status_code == 401


def test_batch_with_empty_track_session_does_not_500(client, admin_headers):
    """A trackless session (GPS off / indoor / very short match) must not
    poison the whole batch: the upload succeeds and every session is stored."""
    device_uuid = register_device(client, admin_headers)
    good = make_session_payload(new_uuid(), '2026-07-14T01:00:00Z',
                                make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))
    trackless = make_session_payload(new_uuid(), '2026-07-14T01:05:00Z', [])  # coordinates: []
    single_point = make_session_payload(new_uuid(), '2026-07-14T01:10:00Z',
                                        [[BASE_LATITUDE, BASE_LONGITUDE]])
    resp = client.post(f'/devices/{device_uuid}/sessions/',
                       json={'sessions': [good, trackless, single_point]},
                       headers=admin_headers)
    assert resp.status_code == 200
    stored = client.get(f'/devices/{device_uuid}/sessions/', headers=admin_headers).get_json()['sessions']
    assert len(stored) == 3
    assert stored[1]['track']['coordinates'] == []  # empty track round-trips


def test_session_upload_auto_provisions_unregistered_device(client, admin_headers):
    """Offline-first: uploading to a never-registered device creates it
    (case-insensitively) instead of 404'ing. The app sends Foundation-style
    UPPERCASE UUIDs; they must resolve to the same lowercase-stored device."""
    upper = new_uuid().upper()  # no register_device() — device does not exist
    payload = make_session_payload(
        new_uuid(), '2026-07-14T02:00:00Z',
        make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))
    resp = client.post(f'/devices/{upper}/sessions/',
                       json={'sessions': [payload]}, headers=admin_headers)
    assert resp.status_code == 200
    # Readable via either casing; the V2 match is attributed to the device.
    assert client.get(f'/devices/{upper.lower()}/sessions/', headers=admin_headers).get_json()['sessions']
    assert client.get(f'/devices/{upper}/sessions/', headers=admin_headers).get_json()['sessions']
    matches = client.get(f'/devices/{upper}/matches', headers=admin_headers).get_json()
    assert matches['total'] == 1


def test_field_upload_auto_provisions_unregistered_device(client, admin_headers):
    upper = new_uuid().upper()
    field_payload = make_field_payload(
        new_uuid(), '2026-07-14T02:00:00Z',
        make_field_outline(BASE_LATITUDE, BASE_LONGITUDE))
    resp = client.post(f'/devices/{upper}/fields/',
                       json={'fields': [field_payload]}, headers=admin_headers)
    assert resp.status_code == 200
    assert client.get(f'/devices/{upper.lower()}/fields/', headers=admin_headers).get_json()['fields']


def test_registration_is_idempotent_after_auto_provision(client, admin_headers):
    """POST /devices/ for an already-auto-provisioned device updates it (200),
    it does not fail the unique index with a 500."""
    upper = new_uuid().upper()
    payload = make_session_payload(
        new_uuid(), '2026-07-14T02:00:00Z',
        make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))
    assert client.post(f'/devices/{upper}/sessions/',
                       json={'sessions': [payload]},
                       headers={'X-Device-ID': upper}).status_code == 200
    resp = client.post('/devices/',
                       json={'vendor_identifier': upper, 'name': 'Late Registration'},
                       headers={'X-Device-ID': upper})
    assert resp.status_code == 200


def test_uploads_no_longer_grow_the_device_document(client, admin_headers):
    """Sessions/fields are not appended to the embedded Device lists (16 MB cap),
    yet the legacy GETs still return everything, in the legacy wire shape."""
    from match_tracks.models import Device
    device_uuid = register_device(client, admin_headers)
    session_uuids = []
    for index in range(3):
        session_uuid = new_uuid()
        session_uuids.append(session_uuid)
        payload = make_session_payload(
            session_uuid, f'2026-07-14T01:0{index}:00Z',
            make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))
        assert client.post(f'/devices/{device_uuid}/sessions/', json={'sessions': [payload]},
                           headers=admin_headers).status_code == 200
    field_uuid = new_uuid()
    outline = make_field_outline(BASE_LATITUDE, BASE_LONGITUDE)
    assert client.post(
        f'/devices/{device_uuid}/fields/',
        json={'fields': [make_field_payload(field_uuid, '2026-07-14T02:00:00Z', outline)]},
        headers=admin_headers).status_code == 200

    device = Device.objects(vendor_identifier=device_uuid).first()
    assert len(device.sessions) == 0 and len(device.fields) == 0

    stored = client.get(f'/devices/{device_uuid}/sessions/', headers=admin_headers).get_json()['sessions']
    assert [entry['uuid'] for entry in stored] == session_uuids
    assert set(stored[0]) == {'uuid', 'track', 'recorded_at'}
    stored_fields = client.get(f'/devices/{device_uuid}/fields/', headers=admin_headers).get_json()['fields']
    assert [entry['uuid'] for entry in stored_fields] == [field_uuid]
    assert stored_fields[0]['track']['coordinates']


def test_legacy_get_merges_old_embedded_entries_without_duplicates(client, admin_headers):
    from match_tracks.models import Device, Session
    device_uuid = register_device(client, admin_headers)
    old_uuid, dual_written_uuid, new_session_uuid = new_uuid(), new_uuid(), new_uuid()
    for session_uuid, when in ((dual_written_uuid, '2026-07-14T01:00:00Z'),
                               (new_session_uuid, '2026-07-14T03:00:00Z')):
        client.post(f'/devices/{device_uuid}/sessions/',
                    json={'sessions': [make_session_payload(
                        session_uuid, when,
                        make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))]},
                    headers=admin_headers)
    device = Device.objects(vendor_identifier=device_uuid).first()
    device.sessions.append(Session(uuid=old_uuid, track={'coordinates': [[1.0, 2.0]]}))
    device.sessions.append(Session(uuid=dual_written_uuid, track={'coordinates': [[1.0, 2.0]]}))
    device.save()

    stored = client.get(f'/devices/{device_uuid}/sessions/', headers=admin_headers).get_json()['sessions']
    assert [entry['uuid'] for entry in stored] == [old_uuid, dual_written_uuid, new_session_uuid]


def test_session_without_uuid_is_stored_under_a_minted_uuid(client, admin_headers):
    """A pre-V2 session with no uuid is stored, not just acknowledged (S14C-1)."""
    device_uuid = register_device(client, admin_headers)
    coordinates = make_match_track(BASE_LATITUDE, BASE_LONGITUDE + 3.0, num_points=10)
    session_payload = make_session_payload(None, '2026-07-13T18:04:00Z', coordinates)
    del session_payload['uuid']

    response = client.post(f'/devices/{device_uuid}/sessions/',
                           json={'sessions': [session_payload]}, headers=admin_headers)

    assert response.status_code == 200
    minted_uuid = response.get_json()['added_sessions'][0]['uuid']
    assert minted_uuid
    stored_sessions = client.get(f'/devices/{device_uuid}/sessions/',
                                 headers=admin_headers).get_json()['sessions']
    assert [stored['uuid'] for stored in stored_sessions] == [minted_uuid]
    assert stored_sessions[0]['track']['coordinates'] == coordinates


def test_field_without_uuid_is_stored_under_a_minted_uuid(client, admin_headers):
    """A pre-V2 field with no uuid is stored, not just acknowledged (S14C-1)."""
    device_uuid = register_device(client, admin_headers)
    field_payload = make_field_payload(
        None, '2026-07-13T18:04:00Z', make_field_outline(BASE_LATITUDE + 1.0, BASE_LONGITUDE))
    del field_payload['uuid']

    response = client.post(f'/devices/{device_uuid}/fields/',
                           json={'fields': [field_payload]}, headers=admin_headers)

    assert response.status_code == 200
    minted_uuid = response.get_json()['added_fields'][0]['uuid']
    stored_fields = client.get(f'/devices/{device_uuid}/fields/',
                               headers=admin_headers).get_json()['fields']
    assert [stored['uuid'] for stored in stored_fields] == [minted_uuid]


def test_unfittable_field_outline_is_rejected_not_reported_added(client, admin_headers):
    """An outline no rectangle fits is stored nowhere, so it is listed in
    ``rejected_fields`` rather than ``added_fields`` (S14C-1)."""
    device_uuid = register_device(client, admin_headers)
    field_uuid = new_uuid()
    degenerate_outline = [[BASE_LATITUDE, BASE_LONGITUDE]] * 4
    field_payload = make_field_payload(field_uuid, '2026-07-13T18:04:00Z', degenerate_outline)

    response = client.post(f'/devices/{device_uuid}/fields/',
                           json={'fields': [field_payload]}, headers=admin_headers)

    assert response.status_code == 200
    body = response.get_json()
    assert body['added_fields'] == []
    assert body['rejected_fields'] == [{'uuid': field_uuid, 'reason': 'outline_not_fittable'}]
    assert client.get(f'/devices/{device_uuid}/fields/',
                      headers=admin_headers).get_json()['fields'] == []


def test_field_uuid_that_is_not_a_uuid_is_rejected(client, admin_headers):
    """Field uuids name cache files, so only canonical UUIDs are stored (S28-5);
    an uppercase UUID (the iOS default) is still accepted."""
    device_uuid = register_device(client, admin_headers)
    outline = make_field_outline(BASE_LATITUDE + 2.0, BASE_LONGITUDE)
    uppercase_uuid = new_uuid().upper()
    payloads = [make_field_payload('../../static/logo', '2026-07-13T18:04:00Z', outline),
                make_field_payload('/tmp/victim', '2026-07-13T18:04:00Z', outline),
                make_field_payload(uppercase_uuid, '2026-07-13T18:04:00Z', outline)]

    response = client.post(f'/devices/{device_uuid}/fields/',
                           json={'fields': payloads}, headers=admin_headers)

    assert response.status_code == 200
    body = response.get_json()
    assert body['rejected_fields'] == [
        {'uuid': '../../static/logo', 'reason': 'invalid_uuid'},
        {'uuid': '/tmp/victim', 'reason': 'invalid_uuid'}]
    assert [added['uuid'] for added in body['added_fields']] == [uppercase_uuid.lower()]
    assert CommunityField.objects(uuid='../../static/logo').count() == 0


def test_registration_ignores_nested_sessions_and_fields(client):
    """POST /devices/ never writes the retired embedded lists: sessions and
    fields belong on the upload routes, and the response names what it ignored."""
    from match_tracks.models import Device
    device_uuid = new_uuid()
    session = make_session_payload(new_uuid(), '2026-07-14T01:00:00Z',
                                   make_match_track(BASE_LATITUDE, BASE_LONGITUDE, num_points=10))
    field = make_field_payload(new_uuid(), '2026-07-14T02:00:00Z',
                               make_field_outline(BASE_LATITUDE, BASE_LONGITUDE))
    response = client.post('/devices/', headers={'X-Device-ID': device_uuid},
                           json={'vendor_identifier': device_uuid, 'name': 'Nested',
                                 'sessions': [session], 'fields': [field]})
    assert response.status_code == 200
    body = response.get_json()
    assert body['ignored_keys'] == ['sessions', 'fields']
    assert 'sessions' not in body['device'] and 'fields' not in body['device']
    stored = Device.objects(vendor_identifier=device_uuid).first()
    assert stored.name == 'Nested'
    assert list(stored.sessions) == [] and list(stored.fields) == []


def test_registration_without_nested_lists_has_no_ignored_keys(client):
    device_uuid = new_uuid()
    response = client.post('/devices/', headers={'X-Device-ID': device_uuid},
                           json={'vendor_identifier': device_uuid, 'name': 'Plain'})
    assert response.status_code == 200
    assert 'ignored_keys' not in response.get_json()
