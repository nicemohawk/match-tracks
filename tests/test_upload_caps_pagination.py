"""S27: per-request and per-device upload caps, and paginated legacy GETs of
``/devices/<id>/sessions/`` and ``/devices/<id>/fields/``."""

from datetime import datetime, timedelta

import pytest

from helpers import make_field_payload, make_session_payload, new_uuid, register_device
from match_tracks.models import CommunityField, Device, Match, Session

RECORDED_AT = '2026-07-13T18:04:00Z'


def _post(client, device_uuid, kind, entries):
    return client.post(f'/devices/{device_uuid}/{kind}/', json={kind: entries},
                       headers={'X-Device-ID': device_uuid})


def _get(client, device_uuid, kind, **query):
    return client.get(f'/devices/{device_uuid}/{kind}/', query_string=query,
                      headers={'X-Device-ID': device_uuid})


def _sessions(count):
    return [make_session_payload(new_uuid(), RECORDED_AT, []) for _ in range(count)]


def _all_pages(client, device_uuid, kind, **query):
    """Every entry, following ``next_cursor``, plus the number of pages read."""
    entries, pages, cursor = [], 0, None
    while True:
        page_query = dict(query, **({'cursor': cursor} if cursor else {}))
        body = _get(client, device_uuid, kind, **page_query).get_json()
        entries += body[kind]
        pages += 1
        cursor = body['next_cursor']
        if cursor is None:
            return entries, pages


# --- per-request caps ---------------------------------------------------------

def test_session_upload_over_the_default_per_request_cap_is_refused(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    response = _post(client, device_uuid, 'sessions', _sessions(201))
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'too_many_sessions'}
    assert Match.objects(device_id=device_uuid).count() == 0
    assert _post(client, device_uuid, 'sessions', _sessions(200)).status_code == 200


def test_session_upload_cap_is_configurable(app, monkeypatch, client, admin_headers):
    monkeypatch.setitem(app.config, 'MAX_SESSIONS_PER_UPLOAD', 2)
    device_uuid = register_device(client, admin_headers)
    assert _post(client, device_uuid, 'sessions', _sessions(2)).status_code == 200
    response = _post(client, device_uuid, 'sessions', _sessions(3))
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'too_many_sessions'


def test_field_upload_over_the_per_request_cap_is_refused(app, monkeypatch, client, admin_headers):
    monkeypatch.setitem(app.config, 'MAX_FIELDS_PER_UPLOAD', 2)
    device_uuid = register_device(client, admin_headers)
    fields = [make_field_payload(new_uuid(), RECORDED_AT, []) for _ in range(3)]
    response = _post(client, device_uuid, 'fields', fields)
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'too_many_fields'}
    assert _post(client, device_uuid, 'fields', fields[:2]).status_code == 200


# --- per-device ceiling ----------------------------------------------------------

def test_sessions_past_the_device_match_ceiling_are_rejected_but_reuploads_still_update(
        app, monkeypatch, client, admin_headers):
    monkeypatch.setitem(app.config, 'MAX_MATCHES_PER_DEVICE', 2)
    device_uuid = register_device(client, admin_headers)
    sessions = _sessions(3)

    body = _post(client, device_uuid, 'sessions', sessions).get_json()
    assert [entry['uuid'] for entry in body['added_sessions']] == [
        sessions[0]['uuid'], sessions[1]['uuid']]
    assert body['rejected_sessions'] == [
        {'uuid': sessions[2]['uuid'], 'reason': 'device_match_limit'}]
    assert Match.objects(device_id=device_uuid).count() == 2

    # At the ceiling, a stored match can still be re-uploaded; a new one cannot.
    sessions[0]['duration_s'] = 42.0
    another = _sessions(1)
    body = _post(client, device_uuid, 'sessions', [sessions[0]] + another).get_json()
    assert [entry['uuid'] for entry in body['added_sessions']] == [sessions[0]['uuid']]
    assert body['rejected_sessions'] == [
        {'uuid': another[0]['uuid'], 'reason': 'device_match_limit'}]
    assert Match.objects(uuid=sessions[0]['uuid']).first().duration_s == 42.0
    assert Match.objects(device_id=device_uuid).count() == 2


# --- paginated legacy GETs -------------------------------------------------------

def _store_matches(device_uuid, recorded_ats):
    for recorded_at in recorded_ats:
        Match(uuid=new_uuid(), device_id=device_uuid, recorded_at=recorded_at).save()


def test_sessions_get_pages_through_every_match_exactly_once(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    start = datetime(2026, 7, 1)
    # Ties on recorded_at are ordered by uuid, so no match is skipped or repeated.
    _store_matches(device_uuid, [start + timedelta(days=day // 2) for day in range(7)])
    expected = [match.uuid for match in Match.objects(device_id=device_uuid)
                .order_by('recorded_at', 'uuid')]

    first_page = _get(client, device_uuid, 'sessions').get_json()
    assert [entry['uuid'] for entry in first_page['sessions']] == expected
    assert first_page['next_cursor'] is None

    entries, pages = _all_pages(client, device_uuid, 'sessions', limit=2)
    assert [entry['uuid'] for entry in entries] == expected
    assert pages == 4


def test_sessions_get_default_page_size_is_configurable(app, monkeypatch, client, admin_headers):
    monkeypatch.setitem(app.config, 'LEGACY_LIST_PAGE_SIZE', 3)
    device_uuid = register_device(client, admin_headers)
    _store_matches(device_uuid, [datetime(2026, 7, 1, hour) for hour in range(5)])
    body = _get(client, device_uuid, 'sessions', limit=1000).get_json()
    assert len(body['sessions']) == 3  # a larger limit is clamped to the page size
    assert body['next_cursor']
    entries, pages = _all_pages(client, device_uuid, 'sessions')
    assert len({entry['uuid'] for entry in entries}) == 5 and pages == 2


def test_embedded_legacy_sessions_come_first_on_the_first_page_only(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    device = Device.objects(vendor_identifier=device_uuid).first()
    device.sessions = [Session(uuid=new_uuid(), track={}, recorded_at=datetime(2019, 1, 1))]
    device.save()
    _store_matches(device_uuid, [datetime(2026, 7, 1, hour) for hour in range(3)])

    first_page = _get(client, device_uuid, 'sessions', limit=2).get_json()
    assert first_page['sessions'][0]['uuid'] == device.sessions[0].uuid
    assert len(first_page['sessions']) == 3
    entries, _ = _all_pages(client, device_uuid, 'sessions', limit=2)
    assert len(entries) == 4


def test_null_recorded_at_matches_are_paged_too(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    _store_matches(device_uuid, [None, None, datetime(2026, 7, 1), datetime(2026, 7, 2)])
    entries, _ = _all_pages(client, device_uuid, 'sessions', limit=1)
    assert len({entry['uuid'] for entry in entries}) == 4 and len(entries) == 4


def test_malformed_cursor_is_a_400(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    for kind in ('sessions', 'fields'):
        for cursor in ('not-a-cursor', 'bnVsbA==', 'WzEsMl0='):  # junk, "null", "[1,2]"
            response = _get(client, device_uuid, kind, cursor=cursor)
            assert response.status_code == 400, (kind, cursor)
            assert response.get_json() == {'reason': 'invalid_cursor'}


@pytest.mark.parametrize('limit, page_size', [
    ('0', 1), ('-5', 1), ('1', 1), ('100', 100), ('101', 100), ('99999999', 100),
    ('abc', 20), ('', 20)])
def test_matches_list_limit_is_clamped_to_one_through_the_maximum(
        client, admin_headers, limit, page_size):
    device_uuid = register_device(client, admin_headers)
    _store_matches(device_uuid, [datetime(2026, 7, 1) + timedelta(minutes=index)
                                 for index in range(101)])
    body = client.get(f'/devices/{device_uuid}/matches', query_string={'limit': limit},
                      headers={'X-Device-ID': device_uuid}).get_json()
    assert len(body['matches']) == page_size
    assert body['limit'] == page_size and body['total'] == 101


@pytest.mark.parametrize('kind', ['sessions', 'fields'])
@pytest.mark.parametrize('limit, page_size', [
    ('0', 1), ('-5', 1), ('1', 1), ('3', 3), ('4', 3), ('abc', 3), ('', 3)])
def test_legacy_list_limit_is_clamped_to_one_through_the_page_size(
        app, monkeypatch, client, admin_headers, kind, limit, page_size):
    monkeypatch.setitem(app.config, 'LEGACY_LIST_PAGE_SIZE', 3)
    device_uuid = register_device(client, admin_headers)
    _store_legacy_rows(kind, device_uuid, 5)
    body = _get(client, device_uuid, kind, limit=limit).get_json()
    assert len(body[kind]) == page_size
    assert body['next_cursor']


@pytest.mark.parametrize('kind', ['sessions', 'fields'])
def test_a_cursor_from_another_devices_list_never_shows_that_devices_rows(
        client, admin_headers, kind):
    device_a = register_device(client, admin_headers)
    device_b = register_device(client, admin_headers)
    _store_legacy_rows(kind, device_a, 4)
    _store_legacy_rows(kind, device_b, 4)
    a_uuids = {entry['uuid'] for entry in _all_pages(client, device_a, kind)[0]}
    b_uuids = {entry['uuid'] for entry in _all_pages(client, device_b, kind)[0]}

    a_cursor = _get(client, device_a, kind, limit=1).get_json()['next_cursor']
    response = _get(client, device_b, kind, cursor=a_cursor, limit=10)
    assert response.status_code == 200
    listed = {entry['uuid'] for entry in response.get_json()[kind]}
    assert listed <= b_uuids and not listed & a_uuids
    # Device B reads its own list from A's position onward, never A's rows.
    entries, _ = _all_pages(client, device_b, kind, cursor=a_cursor, limit=1)
    assert {entry['uuid'] for entry in entries} <= b_uuids


def _store_legacy_rows(kind, device_uuid, count):
    """``count`` matches (sessions) or trained fields (fields) for the device."""
    for index in range(count):
        created = datetime(2026, 7, 1, index)
        if kind == 'sessions':
            Match(uuid=new_uuid(), device_id=device_uuid, recorded_at=created).save()
        else:
            _store_trained_field(device_uuid, created)


def _store_trained_field(device_uuid, created_at):
    CommunityField(uuid=new_uuid(), device_id=device_uuid, source='trained',
                   outline=[[1.0, 2.0], [1.0, 2.1], [1.1, 2.1]],
                   contributing_device_ids=[device_uuid], created_at=created_at).save()


def test_fields_get_pages_through_every_uploaded_field_exactly_once(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    for index in range(5):
        _store_trained_field(device_uuid, datetime(2026, 7, 1, index // 2))
    CommunityField(uuid=new_uuid(), device_id=device_uuid, source='inferred').save()  # not listed
    expected = [field.uuid for field in CommunityField.objects(
        device_id=device_uuid, source='trained').order_by('created_at', 'uuid')]

    first_page = _get(client, device_uuid, 'fields').get_json()
    assert [entry['uuid'] for entry in first_page['fields']] == expected
    assert first_page['next_cursor'] is None
    entries, pages = _all_pages(client, device_uuid, 'fields', limit=2)
    assert [entry['uuid'] for entry in entries] == expected
    assert pages == 3
