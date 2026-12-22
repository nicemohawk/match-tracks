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


class _Crash(Exception):
    pass


def _around_first_merge(monkeypatch, before=None, after=None):
    """Run ``before``/``after`` around the next merge's work, once."""
    original = field_service.merge_observation_into_field
    armed = [True]

    def merge(*arguments, **options):
        if not armed[0]:
            return original(*arguments, **options)
        armed[0] = False
        if before:
            before()
        merged = original(*arguments, **options)
        if after:
            after()
        return merged

    monkeypatch.setattr(field_service, 'merge_observation_into_field', merge)


def _crash():
    raise _Crash()


@pytest.mark.parametrize('already_contributes', [False, True])
@pytest.mark.parametrize('crash_point', ['before', 'after'])
def test_a_retry_completes_a_merge_that_crashed_exactly_once(
        client, monkeypatch, crash_point, already_contributes):
    """S33-6: the alias stub was stored, but the merge or its confirmation was not."""
    first, second, field_uuid = new_uuid(), new_uuid(), new_uuid()
    canonical_uuid = new_uuid()
    _post(client, first, canonical_uuid)
    expected_count = 2
    if already_contributes:
        _post(client, second, new_uuid())
        expected_count = 3
    _around_first_merge(monkeypatch, **{crash_point: _crash})
    with pytest.raises(_Crash):
        _post(client, second, field_uuid)

    for _ in range(3):
        assert _post(client, second, field_uuid)['rejected_fields'] == []
        field = CommunityField.objects(uuid=canonical_uuid).get()
        assert field.contributing_device_ids == [first, second]
        assert field.observation_count == field.trained_observation_count == expected_count


def test_a_post_that_arrives_during_the_merge_of_its_twin_is_not_counted_again(client, monkeypatch):
    first, second, field_uuid = new_uuid(), new_uuid(), new_uuid()
    _post(client, first, new_uuid())
    _around_first_merge(monkeypatch, before=lambda: _post(client, second, field_uuid))

    assert _post(client, second, field_uuid)['rejected_fields'] == []

    field = CommunityField.objects(merged_into=None).get()
    assert field.contributing_device_ids == [first, second]
    assert field.observation_count == 2


def test_overlapping_merges_of_different_uploads_keep_both_contributors(client, monkeypatch):
    """S33-12: each writes the whole contributor list, so the later one must reread it."""
    first, second, third = new_uuid(), new_uuid(), new_uuid()
    _post(client, first, new_uuid())
    _around_first_merge(monkeypatch, before=lambda: _post(client, second, new_uuid()))

    assert _post(client, third, new_uuid())['rejected_fields'] == []

    field = CommunityField.objects(merged_into=None).get()
    assert field.contributing_device_ids == [first, second, third]
    assert field.observation_count == field.trained_observation_count == 3
    assert CommunityField.objects(merge_pending=True).count() == 0


def test_an_upload_that_keeps_losing_is_refused_and_can_be_retried(client, monkeypatch):
    first, second, field_uuid = new_uuid(), new_uuid(), new_uuid()
    _post(client, first, new_uuid())
    original = field_service.merge_observation_into_field

    def always_beaten(*arguments, **options):
        CommunityField.objects(merged_into=None).update(inc__observation_count=1)
        return original(*arguments, **options)

    with monkeypatch.context() as patches:
        patches.setattr(field_service, 'merge_observation_into_field', always_beaten)
        assert _post(client, second, field_uuid)['rejected_fields'] == [
            {'uuid': field_uuid, 'reason': 'field_busy'}]
    count = CommunityField.objects(merged_into=None).get().observation_count

    assert _post(client, second, field_uuid)['rejected_fields'] == []

    field = CommunityField.objects(merged_into=None).get()
    assert (field.contributing_device_ids, field.observation_count) == ([first, second], count + 1)


def test_an_earlier_builds_stub_is_never_merged_again(client):
    """Its merge came before the stub, so a stub without the marker is complete."""
    first, second, field_uuid = new_uuid(), new_uuid(), new_uuid()
    canonical_uuid = new_uuid()
    _post(client, first, canonical_uuid)
    CommunityField(uuid=field_uuid, device_id=second, merged_into=canonical_uuid).save()
    before = _rows_without_dates()

    assert _post(client, second, field_uuid)['rejected_fields'] == []

    assert _rows_without_dates() == before


def test_a_re_upload_after_erasing_an_imagery_pitch_is_merged_again(client):
    device_id, field_uuid = new_uuid(), new_uuid()
    CommunityField(
        uuid=new_uuid(), source='community', confidence=0.25, observation_count=0, seeded=True,
        seeded_origin=True, rect_center_lat=VENUE_LAT, rect_center_lon=VENUE_LON,
        rect_length_m=100.0, rect_width_m=64.0, rect_heading_deg=0.0).save()
    _post(client, device_id, field_uuid)
    assert client.delete(f'/devices/{device_id}',
                         headers={'X-Device-ID': device_id}).status_code == 202

    _post(client, device_id, field_uuid)

    assert field_service.resolve_field_uuid(field_uuid).contributing_device_ids == [device_id]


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
