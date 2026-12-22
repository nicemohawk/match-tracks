"""Tests for removing track-inferred fields (match_tracks/migrate_track_fields.py).

Rows are inserted as raw documents in the shapes ``30c7e11`` stores.
"""

import re
from datetime import datetime

import mongoengine
import pytest

from match_tracks import geometry
from match_tracks.migrate_track_fields import main as migrate_track_fields_main
from match_tracks.models import CommunityField, Match
from tests.helpers import make_field_outline, new_uuid

VENUE_LAT, VENUE_LON = 41.2512, -83.5034
OUTLINE = make_field_outline(VENUE_LAT, VENUE_LON)


def _fields():
    return mongoengine.get_db()['community_fields']


def _matches():
    return mongoengine.get_db()['matches']


def _snapshot():
    return {collection.name: sorted(collection.find(), key=lambda document: document['_id'])
            for collection in (_fields(), _matches())}


def _insert(**overrides):
    """One canonical row; the defaults are what a single match track created."""
    device_id = overrides.pop('device_id', new_uuid())
    row = {
        '_id': new_uuid(), 'device_id': device_id, 'name': None, 'outline': None,
        'rect_center_lat': VENUE_LAT, 'rect_center_lon': VENUE_LON, 'rect_length_m': 101.8,
        'rect_width_m': 65.2, 'rect_heading_deg': 0.4, 'source': 'inferred',
        'observation_count': 1, 'confidence': 0.3, 'has_trained_observation': False,
        'contributing_device_ids': [device_id] if device_id else [], 'sport_id': None,
        'seeded': False, 'created_at': datetime(2026, 9, 1), 'merged_into': None, **overrides}
    _fields().insert_one(row)
    return row['_id']


def _insert_seed(**overrides):
    """An unconfirmed imagery pitch: 30c7e11 stores no device and no seeded_origin."""
    return _insert(**{'device_id': None, 'source': 'community', 'confidence': 0.25,
                      'observation_count': 0, 'seeded': True, **overrides})


def _insert_track_confirmed_seed():
    """merge_observation_into_field: seeded cleared, contributor added, device_id untouched."""
    return _insert_seed(seeded=False, source='inferred', observation_count=1, confidence=0.3,
                        contributing_device_ids=[new_uuid()])


def _insert_walked(moved_by_m=0.0, **overrides):
    rectangle = geometry.fit_rect_to_coordinates(OUTLINE)
    return _insert(**{
        'outline': OUTLINE, 'rect_center_lat': rectangle.center_lat + moved_by_m / 111195.0,
        'rect_center_lon': rectangle.center_lon, 'rect_length_m': rectangle.length_m + moved_by_m,
        'rect_width_m': rectangle.width_m, 'rect_heading_deg': rectangle.heading_deg,
        'source': 'trained', 'confidence': 0.7, 'has_trained_observation': True, **overrides})


def _insert_alias(canonical_uuid):
    """An alias stub: only its target is set, the rest are model defaults."""
    row = {'_id': new_uuid(), 'device_id': new_uuid(), 'name': None, 'outline': None,
           'observation_count': 1, 'has_trained_observation': False,
           'contributing_device_ids': [], 'sport_id': None, 'seeded': False,
           'created_at': datetime(2026, 9, 2), 'merged_into': canonical_uuid}
    _fields().insert_one(row)
    return row['_id']


def _insert_match(field_uuid):
    match_uuid = new_uuid()
    _matches().insert_one({
        '_id': match_uuid, 'device_id': new_uuid(), 'field_uuid': field_uuid,
        'recorded_at': datetime(2026, 9, 1), 'track': {'coordinates': [[VENUE_LAT, VENUE_LON]]},
        'events': [], 'stats': {}, 'team_code': None, 'created_at': datetime(2026, 9, 1)})
    return match_uuid


def _dry_run(capsys, *flags):
    capsys.readouterr()
    migrate_track_fields_main(['--dry-run', *flags])
    output = capsys.readouterr().out
    return re.search(r'^plan_hash: (\w{64})$', output, re.MULTILINE).group(1), output


def _run(capsys, *flags):
    plan, _ = _dry_run(capsys, *flags)
    migrate_track_fields_main(['--confirm-plan', plan, *flags])
    output = capsys.readouterr().out
    assert output.endswith('applied\n')
    return output


def _field_uuids():
    return {row['_id'] for row in _fields().find()}


def test_fields_built_only_from_tracks_are_removed_and_their_matches_unlinked(app, capsys):
    one_device = _insert()
    # Several devices' tracks: 'community', but still nobody uploaded an outline.
    many_devices = _insert(source='community', observation_count=4, confidence=0.57,
                           contributing_device_ids=[new_uuid(), new_uuid()])
    # Every contributor erased under 30c7e11: device_id stays, the count is floored at 1.
    erased = _insert(contributing_device_ids=[])
    walked = _insert_walked()
    unlinked = [_insert_match(one_device), _insert_match(one_device), _insert_match(many_devices)]
    still_linked, never_linked = _insert_match(walked), _insert_match(None)
    before = {match['_id']: match for match in _matches().find()}

    output = _run(capsys)

    assert _field_uuids() == {walked}
    for match in _matches().find():
        expected = dict(before[match['_id']])
        if match['_id'] in unlinked:
            expected['field_uuid'] = None
        assert match == expected
    assert {still_linked, never_linked} <= {match['_id'] for match in _matches().find()}
    for removed in (one_device, many_devices, erased):
        assert re.search(f"^field '{removed}'.*; remove$", output, re.MULTILINE)
    assert 'track_inferred_fields_removed: 3' in output
    assert 'matches_unlinked: 3' in output


def test_uploaded_and_seeded_fields_are_kept_byte_identical(app, capsys):
    walked = _insert_walked()
    walked_alias = _insert_alias(walked)  # untrained and outline-less, but a stub
    walked_and_tracked = _insert_walked(source='community', observation_count=5,
                                        contributing_device_ids=[new_uuid(), new_uuid()])
    detected = _insert(outline=OUTLINE[::12])
    seed = _insert_seed()
    _insert_match(walked)
    before = _snapshot()

    output = _run(capsys)

    assert _snapshot() == before
    assert _field_uuids() == {walked, walked_alias, walked_and_tracked, detected, seed}
    assert 'track_inferred_fields_removed: 0' in output
    assert 'ambiguous_fields_kept: 0' in output


@pytest.mark.parametrize('insert_ambiguous, reason', [
    (_insert_track_confirmed_seed, 'no creating device: probably an imagery pitch'),
    (lambda: _insert(seeded_origin=True), 'imagery pitch that tracks confirmed'),
    (lambda: _insert(source='trained'), 'source or observation count that the track code never'),
    (lambda: _insert(observation_count=0), 'source or observation count that the track code never'),
])
def test_ambiguous_fields_are_listed_and_kept_unless_included(app, capsys, insert_ambiguous, reason):
    ambiguous, other = insert_ambiguous(), _insert_track_confirmed_seed()
    match_uuid = _insert_match(ambiguous)
    before = _snapshot()

    output = _run(capsys)

    assert _snapshot() == before
    assert re.search(f"^field '{ambiguous}'.*AMBIGUOUS, kept: {reason}", output, re.MULTILINE)
    assert 'ambiguous_fields_kept: 2' in output

    output = _run(capsys, '--include-field', ambiguous)
    assert re.search(f"^field '{ambiguous}'.*; remove: {reason}", output, re.MULTILINE)
    assert _field_uuids() == {other}
    assert _matches().find_one({'_id': match_uuid})['field_uuid'] is None


def test_removing_a_field_removes_its_alias_stubs_and_cached_imagery(app, capsys, tmp_path):
    app.config['IMAGERY_CACHE_DIR'] = str(tmp_path)
    certain = _insert()
    # A stub means a device uploaded an outline that merged here, so it needs --include-field.
    with_alias, walked = _insert(), _insert_walked()
    alias, walked_alias = _insert_alias(with_alias), _insert_alias(walked)
    alias_match = _insert_match(alias)
    for field_uuid in (certain, with_alias, alias, walked):
        (tmp_path / f'{field_uuid}.png').write_bytes(b'png')

    output = _run(capsys)
    assert 'alias stubs point at it' in output
    assert _field_uuids() == {with_alias, alias, walked, walked_alias}
    assert not (tmp_path / f'{certain}.png').exists()

    output = _run(capsys, '--include-field', with_alias)
    assert 'alias_stubs_removed: 1' in output
    assert _field_uuids() == {walked, walked_alias}
    assert _matches().find_one({'_id': alias_match})['field_uuid'] is None
    assert [path.name for path in tmp_path.iterdir()] == [f'{walked}.png']


def test_dry_run_writes_nothing_and_prints_no_place_device_or_name(app, capsys):
    device_id = new_uuid()
    _insert(device_id=device_id, name='Back garden')
    _insert_track_confirmed_seed()
    _insert_walked(moved_by_m=6.0, name='Back garden', observation_count=2)
    match_uuid = _insert_match(_insert())
    before = _snapshot()
    indexes_before = {collection.name: collection.index_information()
                      for collection in (_fields(), _matches())}
    saved_collections = {model: model._collection for model in (CommunityField, Match)}
    for model in saved_collections:  # as in a fresh process, where first use builds indexes
        model._collection = None

    try:
        _, output = _dry_run(capsys)
        assert {collection.name: collection.index_information()
                for collection in (_fields(), _matches())} == indexes_before
    finally:
        for model, collection in saved_collections.items():
            model._collection = collection

    assert _snapshot() == before
    assert output.startswith('DRY RUN: nothing was written')
    assert 'about 100x70 m' in output
    for secret in ('41.2', '83.5', device_id, 'garden', match_uuid,
                   *(device for row in before['community_fields']
                     for device in row['contributing_device_ids'])):
        assert secret not in output


def test_real_run_needs_the_dry_runs_hash_and_is_idempotent(app, capsys):
    removed = _insert()
    ambiguous = _insert_track_confirmed_seed()
    plan, dry_run_output = _dry_run(capsys)
    before = _snapshot()

    for arguments in ([], ['--confirm-plan', '0' * 64],
                      ['--confirm-plan', plan, '--include-field', ambiguous],
                      ['--confirm-plan', plan, '--refit-walked'],
                      ['--confirm-plan', plan, '--include-field', removed]):  # not ambiguous
        with pytest.raises(SystemExit) as refusal:
            migrate_track_fields_main(arguments)
        assert refusal.value.code == 2
    assert _snapshot() == before

    late_match = _insert_match(removed)  # the data changed since the dry run
    with pytest.raises(SystemExit):
        migrate_track_fields_main(['--confirm-plan', plan])
    assert removed in _field_uuids()
    _matches().delete_one({'_id': late_match})

    capsys.readouterr()
    migrate_track_fields_main(['--confirm-plan', plan])
    # The same table, without the dry-run line.
    assert capsys.readouterr().out == dry_run_output.split('\n', 1)[1] + 'applied\n'
    assert _field_uuids() == {ambiguous}
    after = _snapshot()
    assert 'track_inferred_fields_removed: 0' in _run(capsys)
    assert _snapshot() == after


def test_walked_fields_moved_by_tracks_are_refitted_only_on_request(app, capsys):
    moved = _insert_walked(moved_by_m=6.0, observation_count=3, source='community',
                           contributing_device_ids=[new_uuid(), new_uuid()])
    unmoved = _insert_walked()
    # Two uploaded outlines and one track: which outlines were averaged is not stored.
    several_outlines = _insert_walked(moved_by_m=6.0, observation_count=3)
    _insert_alias(several_outlines)
    before = _snapshot()

    output = _run(capsys)
    assert _snapshot() == before
    assert re.search(f"^field '{moved}'.*walked rectangle is 6.0 m away.*kept as is", output,
                     re.MULTILINE)
    assert 'walked_fields_moved_and_refittable: 1' in output
    assert 'walked_fields_moved_and_not_refittable: 1' in output
    assert 'walked_fields_shared_only_through_tracks: 1' in output

    assert 'walked_fields_refitted: 1' in _run(capsys, '--refit-walked')

    walked_rectangle = {key: value for key, value in _fields().find_one({'_id': unmoved}).items()
                        if key.startswith('rect_')}
    expected = [{**row, **walked_rectangle} if row['_id'] == moved else row
                for row in before['community_fields']]
    assert _snapshot()['community_fields'] == expected  # nothing but the rectangle changed
    assert 'walked_fields_refitted: 0' in _run(capsys, '--refit-walked')
