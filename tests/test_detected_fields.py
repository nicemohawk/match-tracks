"""Fields the app detected (``"detected": true``) versus fields a player walked."""

import pytest

from match_tracks.field_service import compute_confidence
from match_tracks.models import CommunityField
from match_tracks.seeding import run_pending_seed_jobs
from tests.helpers import make_field_outline, make_field_payload, new_uuid, offset_coordinate

VENUE_LAT, VENUE_LON = 41.25, -83.5
RECORDED_AT = '2026-07-13T09:00:00Z'
RECTANGLE_KEYS = ('rect_center_lat', 'rect_center_lon', 'rect_length_m', 'rect_width_m',
                  'rect_heading_deg')

WALKED_OUTLINE = make_field_outline(VENUE_LAT, VENUE_LON, length_m=100.0, width_m=64.0)


def _corners(length_m=106.0, width_m=60.0, east_offset_m=0.0):
    """Four corners of a rectangle, as a detecting app sends them."""
    center = offset_coordinate(VENUE_LAT, VENUE_LON, east_offset_m=east_offset_m)
    return make_field_outline(*center, length_m=length_m, width_m=width_m, points_per_side=1)


def _post_field(client, device_id, coordinates, field_uuid=None, **flags):
    field_uuid = field_uuid or new_uuid()
    response = client.post(
        f'/devices/{device_id}/fields/', headers={'X-Device-ID': device_id},
        json={'fields': [make_field_payload(field_uuid, RECORDED_AT, coordinates, **flags)]})
    assert response.status_code == 200
    return field_uuid, response.get_json()


def _upload(client, device_id, coordinates, field_uuid=None, **flags):
    field_uuid, body = _post_field(client, device_id, coordinates, field_uuid, **flags)
    assert body['rejected_fields'] == []
    return field_uuid


def _seed_pitch():
    CommunityField(
        uuid=new_uuid(), source='community', confidence=0.25, observation_count=0, seeded=True,
        seeded_origin=True, rect_center_lat=VENUE_LAT, rect_center_lon=VENUE_LON,
        rect_length_m=100.0, rect_width_m=64.0, rect_heading_deg=0.0).save()


def _canonical():
    return CommunityField.objects(merged_into=None).get()


def _rectangle(field):
    return [getattr(field, key) for key in RECTANGLE_KEYS]


def _nearby(client, device_id):
    return client.get(f'/fields/nearby?lat={VENUE_LAT}&lon={VENUE_LON}&radius_m=2000',
                      headers={'X-Device-ID': device_id}).get_json()['fields']


def _legacy_fields(client, device_id):
    return client.get(f'/devices/{device_id}/fields/',
                      headers={'X-Device-ID': device_id}).get_json()['fields']


def test_detected_rectangle_is_stored_as_an_inferred_field_with_its_corners(client):
    device_id = new_uuid()
    field_uuid = _upload(client, device_id, _corners(), detected=True)

    field = _canonical()
    assert field.uuid == field_uuid
    assert field.source == 'inferred'
    assert field.has_trained_observation is False
    assert field.confidence == pytest.approx(0.3)
    assert field.contributing_device_ids == [device_id]
    assert field.outline == _corners()
    assert field.rect_length_m == pytest.approx(106.0, abs=0.5)
    assert field.rect_width_m == pytest.approx(60.0, abs=0.5)


@pytest.mark.parametrize('flags', [{}, {'detected': False}, {'detected': None}])
def test_a_field_not_marked_detected_is_walked(client, flags):
    _upload(client, new_uuid(), WALKED_OUTLINE, **flags)

    field = _canonical()
    assert (field.source, field.has_trained_observation) == ('trained', True)
    assert field.confidence == pytest.approx(0.7)


@pytest.mark.parametrize('detected', ['true', 1, 0, [], {}])
def test_a_non_boolean_flag_rejects_that_field_only(client, detected):
    device_id, bad_uuid, good_uuid = new_uuid(), new_uuid(), new_uuid()
    response = client.post(
        f'/devices/{device_id}/fields/', headers={'X-Device-ID': device_id},
        json={'fields': [
            make_field_payload(bad_uuid, RECORDED_AT, WALKED_OUTLINE, detected=detected),
            make_field_payload(good_uuid, RECORDED_AT, WALKED_OUTLINE)]})

    assert response.status_code == 200
    body = response.get_json()
    assert body['rejected_fields'] == [{'uuid': bad_uuid, 'reason': 'invalid_detected'}]
    assert [entry['uuid'] for entry in body['added_fields']] == [good_uuid]
    assert [field.uuid for field in CommunityField.objects] == [good_uuid]


@pytest.mark.parametrize('point_count', ['corners', 'rich'])
def test_detected_observation_never_lowers_or_moves_a_walked_field(client, point_count):
    walker, detector = new_uuid(), new_uuid()
    _upload(client, walker, WALKED_OUTLINE)
    before = _canonical()
    outline = _corners(east_offset_m=8.0) if point_count == 'corners' else make_field_outline(
        VENUE_LAT, VENUE_LON, length_m=106.0, points_per_side=50)

    alias_uuid = _upload(client, detector, outline, detected=True)

    field = _canonical()
    assert field.uuid == before.uuid
    assert field.outline == WALKED_OUTLINE
    assert _rectangle(field) == _rectangle(before)
    assert field.has_trained_observation is True
    assert field.source == 'community'  # two contributors, as for walked fields
    assert field.observation_count == 2
    assert field.confidence == pytest.approx(compute_confidence(0.7, 2))
    assert field.confidence > before.confidence
    assert CommunityField.objects(uuid=alias_uuid).get().merged_into == field.uuid


def test_same_device_detecting_its_walked_field_leaves_it_trained(client):
    device_id = new_uuid()
    _upload(client, device_id, WALKED_OUTLINE)
    _upload(client, device_id, _corners(), detected=True)

    assert _canonical().source == 'trained'
    assert _canonical().outline == WALKED_OUTLINE


@pytest.mark.parametrize('detections_first, stored_by_earlier_build', [
    (False, False), (False, True), (True, False)])
def test_detections_do_not_dilute_later_walks(client, detections_first, stored_by_earlier_build):
    walker, second_walker = new_uuid(), new_uuid()

    def walk(device_id, length_m):
        _upload(client, device_id, make_field_outline(VENUE_LAT, VENUE_LON, length_m=length_m))

    def detect_nine_times():
        for _ in range(9):
            _upload(client, new_uuid(), _corners(length_m=100.0, width_m=64.0), detected=True)

    if detections_first:
        detect_nine_times()
    walk(walker, 100.0)
    if stored_by_earlier_build:  # such rows have no walk count
        CommunityField.objects.update(unset__trained_observation_count=True)
    if not detections_first:
        detect_nine_times()
    walk(second_walker, 110.0)

    field = _canonical()
    assert field.rect_length_m == pytest.approx(105.0, abs=0.1)
    assert field.observation_count == 11
    assert field.trained_observation_count == 2


@pytest.mark.parametrize('same_uuid', [True, False])
def test_walking_a_detected_field_upgrades_it(client, same_uuid):
    device_id = new_uuid()
    # More points than the walk: the walk still wins.
    rich_detection = make_field_outline(VENUE_LAT, VENUE_LON, length_m=106.0, points_per_side=50)
    detected_uuid = _upload(client, device_id, rich_detection, detected=True)

    walked_uuid = detected_uuid if same_uuid else new_uuid()
    for _ in range(2):  # the retry changes nothing
        _upload(client, device_id, WALKED_OUTLINE, field_uuid=walked_uuid)

    field = _canonical()
    assert field.uuid == detected_uuid
    assert (field.source, field.has_trained_observation) == ('trained', True)
    assert field.outline == WALKED_OUTLINE
    assert field.rect_length_m == pytest.approx(100.0, abs=0.5)  # not averaged with 106
    assert field.observation_count == 2
    assert field.confidence == pytest.approx(compute_confidence(0.7, 2))


def test_a_walk_may_correct_a_poor_detection_at_the_same_place(client):
    # Half the pitch was detected: 48 m shorter, 25 m off centre, turned by 90 degrees.
    device_id = new_uuid()
    field_uuid = _upload(client, device_id, _corners(length_m=52.0, width_m=40.0,
                                                     east_offset_m=25.0), detected=True)

    walked = make_field_outline(VENUE_LAT, VENUE_LON, heading_deg=90.0)
    _upload(client, device_id, walked, field_uuid=field_uuid)

    assert _canonical().outline == walked
    assert _canonical().source == 'trained'


@pytest.mark.parametrize('east_offset_m', [60.0, 1100.0])
def test_a_walk_elsewhere_under_the_detected_uuid_is_refused(client, east_offset_m):
    device_id = new_uuid()
    field_uuid = _upload(client, device_id, _corners(), detected=True)
    before = _canonical().to_mongo()

    elsewhere = make_field_outline(*offset_coordinate(VENUE_LAT, VENUE_LON, east_offset_m))
    _, body = _post_field(client, device_id, elsewhere, field_uuid)

    assert body == {'added_fields': [], 'rejected_fields': [
        {'uuid': field_uuid, 'reason': 'different_field'}]}
    assert _canonical().to_mongo() == before


def test_an_unfittable_walk_under_the_detected_uuid_is_refused(client):
    device_id = new_uuid()
    field_uuid = _upload(client, device_id, _corners(), detected=True)
    before = _canonical().to_mongo()

    _, body = _post_field(client, device_id, [[VENUE_LAT, VENUE_LON]], field_uuid)

    assert body['rejected_fields'] == [{'uuid': field_uuid, 'reason': 'outline_not_fittable'}]
    assert _canonical().to_mongo() == before


@pytest.mark.parametrize('garden_offset_m', [35.0, 1100.0])
def test_a_garden_walk_cannot_take_over_a_public_imagery_pitch(client, garden_offset_m):
    device_id, stranger = new_uuid(), new_uuid()
    _seed_pitch()
    field_uuid = _upload(client, device_id, _corners(), detected=True)
    before = _canonical()
    garden = make_field_outline(*offset_coordinate(VENUE_LAT, VENUE_LON, garden_offset_m),
                                length_m=20.0, width_m=10.0)

    _, body = _post_field(client, device_id, garden, field_uuid)

    assert body['rejected_fields'] == [{'uuid': field_uuid, 'reason': 'different_field'}]
    assert _canonical().to_mongo() == before.to_mongo()
    assert _nearby(client, stranger)[0]['outline'] == _corners()
    # Erasure reverts the pitch to a seed: what stays public is the pitch.
    assert client.delete(f'/devices/{device_id}',
                         headers={'X-Device-ID': device_id}).status_code == 202
    assert _rectangle(_canonical()) == _rectangle(before)
    assert _nearby(client, stranger)[0]['outline'] in (None, [])


def test_walking_a_detected_imagery_pitch_upgrades_it(client):
    device_id = new_uuid()
    _seed_pitch()
    field_uuid = _upload(client, device_id, _corners(), detected=True)

    _upload(client, device_id, WALKED_OUTLINE, field_uuid=field_uuid)

    assert _canonical().outline == WALKED_OUTLINE
    assert (_canonical().source, _canonical().seeded_origin) == ('trained', True)


def test_a_known_uuid_does_not_let_another_device_replace_a_detected_field(client):
    owner, stranger = new_uuid(), new_uuid()
    field_uuid = _upload(client, owner, _corners(), detected=True)
    before = _canonical().to_mongo()

    _upload(client, stranger, make_field_outline(VENUE_LAT + 1, VENUE_LON), field_uuid=field_uuid)

    assert _canonical().to_mongo() == before


def test_retrying_a_detected_upload_changes_nothing(client):
    device_id = new_uuid()
    field_uuid = _upload(client, device_id, _corners(), detected=True)
    before = _canonical().to_mongo()

    _upload(client, device_id, _corners(), field_uuid=field_uuid, detected=True)

    assert _canonical().to_mongo() == before


def test_detected_field_is_private_to_its_contributor_until_a_second_device_uploads_it(client):
    owner, second, stranger = new_uuid(), new_uuid(), new_uuid()
    _upload(client, owner, _corners(), detected=True)

    assert [field['source'] for field in _nearby(client, owner)] == ['inferred']
    assert _nearby(client, stranger) == []
    _upload(client, second, _corners(), detected=True)
    assert [field['source'] for field in _nearby(client, stranger)] == ['community']
    assert _nearby(client, stranger)[0]['confidence'] == pytest.approx(compute_confidence(0.3, 2))


def test_contributors_see_their_detected_fields_in_the_legacy_list(client):
    owner, second = new_uuid(), new_uuid()
    field_uuid = _upload(client, owner, _corners(), detected=True)
    assert [(entry['uuid'], entry['track']['coordinates'])
            for entry in _legacy_fields(client, owner)] == [(field_uuid, _corners())]

    # Still listed, for both, once a second device makes it 'community'.
    alias_uuid = _upload(client, second, _corners(), detected=True)
    assert [entry['uuid'] for entry in _legacy_fields(client, owner)] == [field_uuid]
    assert [entry['uuid'] for entry in _legacy_fields(client, second)] == [alias_uuid]


@pytest.mark.parametrize('source', ['trained', 'community'])
def test_legacy_list_omits_another_devices_outline_on_a_field_the_device_created(client, source):
    # An earlier build created the row from `creator`'s match; `walker` walked it.
    creator, walker = new_uuid(), new_uuid()
    assert client.post('/devices/', json={'vendor_identifier': creator},
                       headers={'X-Device-ID': creator}).status_code == 200
    CommunityField(uuid=new_uuid(), device_id=creator, source=source, outline=WALKED_OUTLINE,
                   has_trained_observation=True, contributing_device_ids=[walker]).save()

    assert _legacy_fields(client, creator) == []


def test_erasing_the_only_contributor_deletes_its_detected_field(client):
    owner = new_uuid()
    _upload(client, owner, _corners(), detected=True)

    assert client.delete(f'/devices/{owner}', headers={'X-Device-ID': owner}).status_code == 202

    assert CommunityField.objects.count() == 0


def test_erasing_one_of_two_contributors_keeps_the_detected_confidence_base(client):
    owner, second = new_uuid(), new_uuid()
    _upload(client, owner, _corners(), detected=True)
    _upload(client, second, _corners(), detected=True)

    assert client.delete(f'/devices/{owner}', headers={'X-Device-ID': owner}).status_code == 202

    field = _canonical()
    assert field.contributing_device_ids == [second]
    assert field.confidence == pytest.approx(0.3)


def test_detecting_a_seeded_pitch_confirms_it_and_erasure_reverts_it(client):
    detector = new_uuid()
    _seed_pitch()

    _upload(client, detector, _corners(), detected=True)

    field = _canonical()
    assert (field.seeded, field.seeded_origin, field.source) == (False, True, 'inferred')
    assert field.confidence == pytest.approx(0.3)
    assert len(_nearby(client, new_uuid())) == 1  # a public pitch stays public
    assert client.delete(f'/devices/{detector}',
                         headers={'X-Device-ID': detector}).status_code == 202
    assert _canonical().seeded is True and not _canonical().outline


def test_seeding_does_not_duplicate_a_detected_field(client, monkeypatch):
    from match_tracks import seeding
    from match_tracks.models import SeedRequest
    _upload(client, new_uuid(), _corners(), detected=True)
    field = _canonical()
    monkeypatch.setattr(seeding, 'detect_pitch_rectangles', lambda mask: [{
        'center_lat': field.rect_center_lat, 'center_lon': field.rect_center_lon,
        'length_m': field.rect_length_m, 'width_m': field.rect_width_m,
        'heading_deg': field.rect_heading_deg, 'sport_id': None}])
    SeedRequest(uuid=new_uuid(), device_id=new_uuid(), latitude=VENUE_LAT, longitude=VENUE_LON,
                radius_m=500.0, status='pending').save()

    class MaskProvider:
        def line_mask(self, latitude, longitude, radius_m):
            return {}

    assert run_pending_seed_jobs(MaskProvider()) == {'processed': 1, 'fields_created': 0}
