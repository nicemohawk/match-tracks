"""A match upload links the match to a field and never creates or changes one."""

import pytest

from match_tracks.models import CommunityField, Match
from tests.helpers import (make_extended_session_payload, make_field_outline,
                           make_field_payload, make_match_track, new_uuid)

VENUE_LAT, VENUE_LON = 41.25, -83.5
RECORDED_AT = '2026-07-13T09:00:00Z'


def _raw_fields():
    return sorted(CommunityField._get_collection().find(), key=lambda document: document['_id'])


def _plausible_track(**options):
    """400 points covering a full-size pitch: what a field could be fitted to."""
    return make_match_track(VENUE_LAT, VENUE_LON, num_points=400, **options)


def _upload_match(client, device_id, match_uuid, track, field_uuid=None):
    response = client.post(
        f'/devices/{device_id}/sessions/', headers={'X-Device-ID': device_id},
        json={'sessions': [make_extended_session_payload(
            match_uuid, RECORDED_AT, track, field_uuid=field_uuid)]})
    assert response.status_code == 200
    assert [entry['uuid'] for entry in response.get_json()['added_sessions']] == [match_uuid]
    return Match.objects(uuid=match_uuid).get()


def _upload_field(client, device_id):
    field_uuid = new_uuid()
    response = client.post(
        f'/devices/{device_id}/fields/', headers={'X-Device-ID': device_id},
        json={'fields': [make_field_payload(
            field_uuid, RECORDED_AT, make_field_outline(VENUE_LAT, VENUE_LON))]})
    assert response.status_code == 200
    return field_uuid


def test_match_upload_creates_no_field(client):
    device_id, match_uuid, unknown_field_uuid = new_uuid(), new_uuid(), new_uuid()

    assert _upload_match(client, device_id, match_uuid, _plausible_track()).field_uuid is None
    assert _raw_fields() == []
    assert _upload_match(client, device_id, match_uuid, _plausible_track()).field_uuid is None
    assert _raw_fields() == []
    unlinked = _upload_match(client, device_id, new_uuid(), _plausible_track(),
                             field_uuid=unknown_field_uuid)
    assert unlinked.field_uuid is None  # an unknown uuid is not stored
    assert _raw_fields() == []


@pytest.mark.parametrize('same_device', [True, False])
def test_match_upload_links_a_field_without_changing_it(client, same_device):
    trainer = new_uuid()
    player = trainer if same_device else new_uuid()
    field_uuid = _upload_field(client, trainer)
    before = _raw_fields()
    match_uuid = new_uuid()

    assert _upload_match(client, player, match_uuid, _plausible_track(),
                         field_uuid=field_uuid.upper()).field_uuid == field_uuid
    assert _raw_fields() == before
    # Re-uploads: with the uuid, and without it (the link is kept).
    for resent_field_uuid in (field_uuid, None):
        assert _upload_match(client, player, match_uuid, _plausible_track(seed=7),
                             field_uuid=resent_field_uuid).field_uuid == field_uuid
        assert _raw_fields() == before


def test_match_played_on_a_known_field_is_not_linked_or_counted_without_its_uuid(client):
    device_id = new_uuid()
    _upload_field(client, device_id)
    before = _raw_fields()

    assert _upload_match(client, device_id, new_uuid(), _plausible_track()).field_uuid is None
    assert _raw_fields() == before


def test_alias_uuid_links_the_match_to_the_canonical_field(client):
    device_id = new_uuid()
    canonical_uuid, alias_uuid = _upload_field(client, device_id), _upload_field(client, new_uuid())
    assert CommunityField.objects(uuid=alias_uuid).get().merged_into == canonical_uuid
    before = _raw_fields()

    assert _upload_match(client, device_id, new_uuid(), _plausible_track(),
                         field_uuid=alias_uuid).field_uuid == canonical_uuid
    assert _raw_fields() == before


def test_empty_track_is_accepted_and_still_links(client):
    device_id = new_uuid()
    field_uuid = _upload_field(client, device_id)
    before = _raw_fields()

    linked = _upload_match(client, device_id, new_uuid(), [], field_uuid=field_uuid)
    assert linked.field_uuid == field_uuid
    assert _upload_match(client, device_id, new_uuid(), []).field_uuid is None
    assert _raw_fields() == before
