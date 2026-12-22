"""Two simultaneous posts of one new field uuid store it once, and no row aliases itself."""

import pytest

from match_tracks import field_service
from match_tracks.models import CommunityField
from tests.helpers import make_field_outline, make_field_payload, new_uuid

VENUE_LAT, VENUE_LON = 41.25, -83.5
OUTLINE = make_field_outline(VENUE_LAT, VENUE_LON)


def _post(client, device_id, field_uuid, outline=OUTLINE, **flags):
    response = client.post(
        f'/devices/{device_id}/fields/', headers={'X-Device-ID': device_id},
        json={'fields': [make_field_payload(field_uuid, '2026-07-13T09:00:00Z', outline, **flags)]})
    assert response.status_code == 200
    return response.get_json()


def _race(monkeypatch, step, competing_post):
    """Run ``competing_post`` to completion just before (``lookup``: just after)
    the first post reaches ``step``, so the first acts on a stale read."""
    name = {'lookup': 'resolve_field_uuid', 'match': 'find_matching_canonical_field',
            'insert': 'find_matching_canonical_field'}[step]
    original = getattr(field_service, name)
    armed = [True]

    def racing(*arguments, **options):
        if not armed[0]:
            return original(*arguments, **options)
        armed[0] = False
        if step == 'match':  # the match search already sees the competing row
            competing_post()
            return original(*arguments, **options)
        stale_result = original(*arguments, **options)
        competing_post()
        return stale_result

    monkeypatch.setattr(field_service, name, racing)


def _rows_without_dates():
    rows = [row.to_mongo().to_dict() for row in CommunityField.objects.order_by('uuid')]
    for row in rows:
        del row['created_at']
    return rows


@pytest.mark.parametrize('field_exists', [False, True])
@pytest.mark.parametrize('step', ['lookup', 'match', 'insert'])
def test_simultaneous_posts_of_a_new_uuid_store_one_field(client, monkeypatch, step, field_exists):
    device_id, field_uuid = new_uuid(), new_uuid()
    if field_exists:  # both posts merge into it instead of creating a field
        _post(client, new_uuid(), new_uuid())
    responses = []
    _race(monkeypatch, step, lambda: responses.append(_post(client, device_id, field_uuid)))

    responses.append(_post(client, device_id, field_uuid))

    for body in responses:
        assert body['rejected_fields'] == []
        assert [entry['uuid'] for entry in body['added_fields']] == [field_uuid]
    assert CommunityField.objects(uuid=field_uuid).get().merged_into != field_uuid
    canonical = field_service.resolve_field_uuid(field_uuid)
    assert canonical.outline == OUTLINE
    assert canonical.observation_count == (2 if field_exists else 1)  # counted once
    after_race = _rows_without_dates()
    _post(client, device_id, field_uuid)  # a later retry changes nothing either
    assert _rows_without_dates() == after_race


def test_a_walk_that_loses_the_insert_to_a_detection_still_upgrades_it(client, monkeypatch):
    device_id, field_uuid = new_uuid(), new_uuid()
    corners = make_field_outline(VENUE_LAT, VENUE_LON, points_per_side=1)
    _race(monkeypatch, 'insert', lambda: _post(client, device_id, field_uuid, corners, detected=True))

    assert _post(client, device_id, field_uuid)['rejected_fields'] == []

    field = CommunityField.objects.get()
    assert (field.source, field.outline) == ('trained', OUTLINE)


def test_another_devices_racing_post_keeps_the_winner(client, monkeypatch):
    winner, loser, field_uuid = new_uuid(), new_uuid(), new_uuid()
    _race(monkeypatch, 'insert', lambda: _post(client, winner, field_uuid))

    _post(client, loser, field_uuid, make_field_outline(VENUE_LAT + 1, VENUE_LON))

    field = CommunityField.objects.get()
    assert (field.device_id, field.outline) == (winner, OUTLINE)


def test_a_row_an_earlier_build_aliased_to_itself(client):
    owner, stranger, field_uuid = new_uuid(), new_uuid(), new_uuid()
    CommunityField(uuid=field_uuid, device_id=owner, merged_into=field_uuid).save()

    body = _post(client, stranger, field_uuid)
    assert body == {'added_fields': [], 'rejected_fields': [
        {'uuid': field_uuid, 'reason': 'uuid_taken'}]}
    assert CommunityField.objects.get().device_id == owner

    # Its own device's re-upload restores the lost field.
    assert _post(client, owner, field_uuid)['rejected_fields'] == []
    field = CommunityField.objects.get()
    assert (field.uuid, field.merged_into, field.outline) == (field_uuid, None, OUTLINE)
