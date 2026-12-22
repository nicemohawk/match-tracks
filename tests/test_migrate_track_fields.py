"""Tests for removing track-inferred fields (match_tracks/migrate_track_fields.py).

Rows are inserted as raw documents in the shapes ``30c7e11`` stores.
"""

import os
import re
from datetime import datetime, timedelta

import mongoengine
import mongomock
import pytest
from bson import ObjectId

from match_tracks import geometry
from match_tracks.field_service import merge_observation_into_field
from match_tracks.migrate_track_fields import main as migrate_track_fields_main
from match_tracks.models import CommunityField, Device, Match
from tests.helpers import make_field_outline, new_uuid

VENUE_LAT, VENUE_LON = 41.2512, -83.5034
OUTLINE = make_field_outline(VENUE_LAT, VENUE_LON)
FIELD_CREATED_AT = datetime(2026, 9, 1)


def _fields():
    return mongoengine.get_db()['community_fields']


def _matches():
    return mongoengine.get_db()['matches']


def _devices():
    return mongoengine.get_db()['device']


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
        'seeded': False, 'created_at': FIELD_CREATED_AT, 'merged_into': None, **overrides}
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


def _insert_alias(canonical_uuid, device_id=None):
    """An alias stub: only its target is set, the rest are model defaults."""
    row = {'_id': new_uuid(), 'device_id': device_id or new_uuid(), 'name': None, 'outline': None,
           'observation_count': 1, 'has_trained_observation': False,
           'contributing_device_ids': [], 'sport_id': None, 'seeded': False,
           'created_at': datetime(2026, 9, 2), 'merged_into': canonical_uuid}
    _fields().insert_one(row)
    return row['_id']


def _insert_match(field_uuid, device_id=None, created_at=FIELD_CREATED_AT):
    match_uuid = new_uuid()
    _matches().insert_one({
        '_id': match_uuid, 'device_id': device_id or new_uuid(), 'field_uuid': field_uuid,
        'recorded_at': datetime(2026, 9, 1), 'track': {'coordinates': [[VENUE_LAT, VENUE_LON]]},
        'events': [], 'stats': {}, 'team_code': None, 'created_at': created_at})
    return match_uuid


def _insert_device(device_id, uploads=None, created_at=FIELD_CREATED_AT - timedelta(days=1)):
    """A device's record; ``Device.fields`` keeps a copy of each field it uploaded."""
    _devices().insert_one({  # an ObjectId starts with the time it was made
        '_id': ObjectId(ObjectId.from_datetime(created_at).binary[:4] + ObjectId().binary[4:]),
        'vendor_identifier': device_id, 'sessions': [],
        'fields': [{'uuid': field_uuid, 'track': {'coordinates': outline}}
                   for field_uuid, outline in (uploads or {}).items()]})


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
    walked_and_tracked = _insert_walked_then_played(new_uuid(), new_uuid())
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
    _insert_walked_then_played(device_id, new_uuid(), name='Back garden')
    _insert_walked_then_played(device_id, name='Back garden', contributing_device_ids=[new_uuid()])
    _insert_alias(_insert_walked_then_played(device_id, new_uuid(), name='Back garden'))
    _insert_device(device_id)
    match_uuid = _insert_match(_insert())
    before = _snapshot()
    collections = (_fields(), _matches(), _devices())
    indexes_before = {collection.name: collection.index_information()
                      for collection in collections}
    saved_collections = {model: model._collection for model in (CommunityField, Device, Match)}
    for model in saved_collections:  # as in a fresh process, where first use builds indexes
        model._collection = None

    try:
        _, output = _dry_run(capsys)
        assert {collection.name: collection.index_information()
                for collection in collections} == indexes_before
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
                      ['--confirm-plan', plan, '--restore-walked'],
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


def _insert_walked_then_played(walker, *players, **overrides):
    """Created by its only walk; then matches moved it and added their devices."""
    return _insert_walked(**{
        'device_id': walker, 'moved_by_m': 6.0, 'source': 'community', 'confidence': 0.78,
        'observation_count': 1 + len(players), 'contributing_device_ids': [walker, *players],
        **overrides})


def _insert_played_then_walked(player, walker, erased=False, **device_options):
    """Created by ``player``'s match, then walked once by ``walker`` (one alias stub)."""
    field_uuid = _insert_walked_then_played(
        player, contributing_device_ids=[player] if erased else [player, walker],
        observation_count=2 - erased)
    alias_uuid = _insert_alias(field_uuid, device_id=walker)
    _insert_match(field_uuid, device_id=player, created_at=FIELD_CREATED_AT + timedelta(seconds=1))
    _insert_device(player, **device_options)
    if not erased:
        _insert_device(walker, {alias_uuid.upper(): OUTLINE})
    return field_uuid


def _assert_restored(before, field_uuid, walker):
    """The row is what the walk alone stored; every other row and match is untouched."""
    walked = geometry.fit_rect_to_coordinates(OUTLINE)
    expected = [{**row, 'contributing_device_ids': [walker], 'source': 'trained',
                 'observation_count': 1, 'confidence': 0.7,
                 'rect_center_lat': walked.center_lat, 'rect_center_lon': walked.center_lon,
                 'rect_length_m': walked.length_m, 'rect_width_m': walked.width_m,
                 'rect_heading_deg': walked.heading_deg} if row['_id'] == field_uuid else row
                for row in before['community_fields']]
    assert _snapshot() == {**before, 'community_fields': expected}


def test_a_field_walked_once_is_restored_to_its_walker_only_on_request(app, capsys):
    walker, player = new_uuid(), new_uuid()
    field_uuid = _insert_walked_then_played(walker, player, new_uuid())
    _insert_device(walker, {field_uuid.upper(): OUTLINE})
    _insert_walked()  # already as walked
    _insert_match(field_uuid, device_id=player)
    before = _snapshot()

    output = _run(capsys)
    assert _snapshot() == before
    assert re.search(f"^field '{field_uuid}'.*walked once, 2 other device.* only played there, "
                     r'walked rectangle is 6\.0 m away.*kept as is', output, re.MULTILINE)
    assert 'walked_fields_restorable: 1' in output
    assert 'walked_fields_restorable_and_shared_only_through_tracks: 1' in output
    assert 'walked_fields_restored: 0' in output

    assert 'walked_fields_restored: 1' in _run(capsys, '--restore-walked')
    _assert_restored(before, field_uuid, walker)  # so its match keeps its link
    assert 'walked_fields_restored: 0' in _run(capsys, '--restore-walked')


def test_a_restored_field_is_hidden_from_devices_that_only_played_there(client, capsys):
    walker, player = new_uuid(), new_uuid()
    field_uuid = _insert_played_then_walked(player, walker)

    def visible_to(device_id):
        headers = {'X-Device-ID': device_id}
        nearby = client.get(f'/fields/nearby?lat={VENUE_LAT}&lon={VENUE_LON}', headers=headers)
        own = client.get(f'/devices/{device_id}/fields/', headers=headers)
        return ([field['uuid'] for field in nearby.get_json()['fields']],
                [field['track']['coordinates'] for field in own.get_json()['fields']])

    assert visible_to(player)[0] == [field_uuid]
    _run(capsys, '--restore-walked')

    assert visible_to(player) == ([], [])
    nearby, own_outlines = visible_to(walker)
    assert nearby == [field_uuid] and OUTLINE in own_outlines


def test_a_track_created_field_walked_once_is_restored_to_its_walker(app, capsys):
    player, walker = new_uuid(), new_uuid()
    field_uuid = _insert_played_then_walked(player, walker)
    before = _snapshot()

    _run(capsys, '--restore-walked')

    _assert_restored(before, field_uuid, walker)


@pytest.mark.parametrize('weaken_evidence', [
    lambda player, walker: _devices().delete_one({'vendor_identifier': player}),
    lambda player, walker: _devices().update_one(  # erased, then back: a newer record
        {'vendor_identifier': player},
        {'$set': {'vendor_identifier': player.upper()}}) and _insert_device(
            player, created_at=FIELD_CREATED_AT + timedelta(days=1)),
    lambda player, walker: _devices().update_one(
        {'vendor_identifier': player}, {'$push': {'fields': {'track': {}}}}),
    lambda player, walker: _matches().delete_many({}),
    lambda player, walker: _matches().update_many(
        {}, {'$set': {'created_at': FIELD_CREATED_AT + timedelta(minutes=5)}}),
    lambda player, walker: _devices().delete_one({'vendor_identifier': walker}),
    lambda player, walker: _devices().update_one(  # the stored outline isn't the walker's
        {'vendor_identifier': walker}, {'$set': {'fields.0.track.coordinates': OUTLINE[:20]}}),
], ids=['no upload record', 'newer upload record', 'upload without a uuid', 'no creating match',
        'match from another moment', 'no walker record', 'another outline'])
def test_a_field_whose_walker_is_not_proven_is_listed_and_left_alone(app, capsys, weaken_evidence):
    player, walker = new_uuid(), new_uuid()
    field_uuid = _insert_played_then_walked(player, walker)
    weaken_evidence(player, walker)
    before = _snapshot()

    output = _run(capsys, '--restore-walked')

    assert _snapshot() == before
    assert re.search(f"^field '{field_uuid}'.*left as is: the data does not show whose outline it is$",
                     output, re.MULTILINE)
    assert 'walked_fields_left_as_is_for_other_reasons: 1' in output


def test_fields_with_several_outlines_or_no_uploader_are_listed_and_left_alone(app, capsys):
    first, second, player = new_uuid(), new_uuid(), new_uuid()
    by_two_devices = _insert_walked_then_played(first, second)
    _insert_alias(by_two_devices, device_id=second)
    twice_by_one = _insert_walked_then_played(first, player)
    _insert_alias(twice_by_one, device_id=first)
    _insert_device(first, {by_two_devices: OUTLINE, twice_by_one: OUTLINE})
    imagery_pitch = _insert_walked_then_played(None, contributing_device_ids=[second, player])
    _insert_alias(imagery_pitch, device_id=second)
    # Two stubs, and nothing shows whether the only contributor uploaded an outline.
    creator = new_uuid()
    unproven = _insert_walked_then_played(creator)
    for _ in range(2):
        _insert_alias(unproven)
    # Walked under the new build, which keeps no copy in Device.fields.
    new_build = _insert_walked(device_id=first, trained_observation_count=1)
    before = _snapshot()

    output = _run(capsys, '--restore-walked')

    assert _snapshot() == before
    for field_uuid, reason in ((by_two_devices, 'two or more of its contributors uploaded it'),
                               (twice_by_one, 'several outlines were uploaded'),
                               (imagery_pitch, 'no first uploader is recorded'),
                               (unproven, 'the data does not show whose outline it is')):
        assert re.search(f"^field '{field_uuid}'.*left as is: {reason}", output, re.MULTILINE)
    assert 'walked_fields_shared_by_several_uploaders: 1' in output
    assert 'walked_fields_left_as_is_for_other_reasons: 3' in output
    assert new_build not in output


def _insert_played_then_walked_twice(*other_players, erased):
    """S33-10: created by a match, walked twice by one device."""
    player, walker = new_uuid(), new_uuid()
    field_uuid = _insert_played_then_walked(player, walker, erased=erased)
    _fields().update_one({'_id': field_uuid}, {'$push': {
        'contributing_device_ids': {'$each': list(other_players)}}})
    _insert_alias(field_uuid, device_id=walker)
    return field_uuid


@pytest.mark.parametrize('other_players', [0, 1])
def test_a_field_walked_twice_is_removed_or_listed_by_whether_the_walker_erased(
        app, capsys, other_players):
    players = [new_uuid() for _ in range(other_players)]
    erased = _insert_played_then_walked_twice(*players, erased=True)
    live = _insert_played_then_walked_twice(*players, erased=False)

    output = _run(capsys, '--restore-walked')

    assert re.search(f"^field '{erased}'.*erased its data; remove$", output, re.MULTILINE)
    assert erased not in _field_uuids()
    assert re.search(f"^field '{live}'.*left as is: several outlines were uploaded, so there is "
                     'no single walk to restore$', output, re.MULTILINE)
    assert live in _field_uuids()


@pytest.mark.parametrize('creator_returned', [False, True])
def test_a_walk_whose_stub_was_never_written_is_not_credited_to_the_creator(
        app, capsys, creator_returned):
    """S33-14: the earlier build stopped between the merge and the stub, and the
    creating device's record is gone or newer, so only the walker's record tells."""
    creator, walker = new_uuid(), new_uuid()
    field_uuid = _insert_walked_then_played(
        creator, contributing_device_ids=[walker, *([creator] if creator_returned else [])])
    _insert_device(walker, {new_uuid(): OUTLINE})
    if creator_returned:
        _insert_device(creator, created_at=FIELD_CREATED_AT + timedelta(days=1))
    before = _snapshot()

    output = _run(capsys, '--restore-walked')

    assert _snapshot() == before
    assert 'erased_walkers_fields_removable: 0' in output
    # Listed when the creator sees an outline that may not be its own.
    listed = re.search(f"^field '{field_uuid}'.*left as is: the data does not show whose outline "
                       'it is$', output, re.MULTILINE)
    assert bool(listed) == creator_returned


class _Interrupted(Exception):
    pass


def _stop_after_write(monkeypatch, stop_after=None):
    """Count the writes to Mongo and the imagery cache, and stop after the given one."""
    writes = []

    def counting(original):
        def write(*arguments, **options):
            result = original(*arguments, **options)
            writes.append(original.__name__)
            if len(writes) == stop_after:
                raise _Interrupted()
            return result
        return write

    for name in ('update_one', 'update_many', 'delete_one', 'delete_many'):
        monkeypatch.setattr(mongomock.Collection, name, counting(getattr(mongomock.Collection, name)))
    monkeypatch.setattr(os, 'remove', counting(os.remove))
    return writes


def test_a_run_interrupted_after_any_write_can_be_finished(app, capsys, monkeypatch, tmp_path):
    """S33-9: a new dry run and run always reach the end state of an uninterrupted one."""
    app.config['IMAGERY_CACHE_DIR'] = str(tmp_path)
    player = new_uuid()
    own_outline = {'outline': OUTLINE[::2]}  # not one that another device's record holds
    removable = [_insert(), _insert(source='community', observation_count=2),
                 _insert_walked_then_played(new_uuid(), contributing_device_ids=[player],
                                            **own_outline),
                 # Only its match and its stub show that a track created it.
                 _insert_played_then_walked(new_uuid(), new_uuid(), erased=True)]
    _fields().update_one({'_id': removable[-1]}, {'$set': own_outline})
    included = _insert()
    _insert_alias(included)
    removable.append(included)
    restorable = [_insert_walked_then_played(new_uuid(), player, **own_outline),
                  _insert_played_then_walked(new_uuid(), new_uuid())]
    _insert_track_confirmed_seed()
    for field_uuid in removable + restorable:
        _insert_match(field_uuid)
    images = [tmp_path / f'{field_uuid}.png' for field_uuid in removable]
    before = _snapshot()

    def reset():
        for collection in (_fields(), _matches()):
            collection.delete_many({})
            collection.insert_many(before[collection.name])
        for image in images:
            image.write_bytes(b'png')

    def finish():
        flags = ['--include-field', included] if included in _field_uuids() else []
        return _run(capsys, '--restore-walked', *flags)

    reset()
    with monkeypatch.context() as patches:
        writes = _stop_after_write(patches)
        output = finish()
        write_count = len(writes)
    assert 'walked_fields_restored: 2' in output and 'erased_walkers_fields_removed: 2' in output
    end_state = _snapshot()
    assert not _field_uuids() & set(removable)

    for stop_after in range(1, write_count + 1):
        reset()
        with monkeypatch.context() as patches:
            _stop_after_write(patches, stop_after)
            with pytest.raises(_Interrupted):
                finish()
        finish()
        assert _snapshot() == end_state, f'stopped after write {stop_after} of {write_count}'
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('upload_is_recorded', [True, False])
def test_a_walker_dropped_by_a_racing_merge_is_not_taken_for_erased(app, capsys, upload_is_recorded):
    """S33-8: a merge writes the whole contributor list, so one that read the row
    before another's save drops that device. The walker never erased anything."""
    creator, walker, late_player = new_uuid(), new_uuid(), new_uuid()
    rectangle = geometry.fit_rect_to_coordinates(OUTLINE)
    field_uuid = _insert(device_id=creator)
    _insert_match(field_uuid, device_id=creator, created_at=FIELD_CREATED_AT + timedelta(seconds=1))
    _insert_device(creator)
    stale_read = CommunityField.objects(uuid=field_uuid).get()
    merge_observation_into_field(CommunityField.objects(uuid=field_uuid).get(), rectangle,
                                 outline=OUTLINE, device_id=walker, observed_trained=True)
    alias_uuid = _insert_alias(field_uuid, device_id=walker)
    _insert_device(walker, {alias_uuid if upload_is_recorded else new_uuid(): OUTLINE})
    merge_observation_into_field(stale_read, rectangle, device_id=late_player)
    raced = _fields().find_one({'_id': field_uuid})
    assert raced['contributing_device_ids'] == [creator, late_player]  # the walker is gone
    assert raced['outline'] == OUTLINE and raced['has_trained_observation']

    output = _run(capsys, '--restore-walked')

    assert 'erased_walkers_fields_removable: 0' in output
    assert _field_uuids() == {field_uuid, alias_uuid}
    after = _fields().find_one({'_id': field_uuid})
    if upload_is_recorded:
        assert after['contributing_device_ids'] == [walker]
    else:  # not proven whose outline it is, but the walker's record shows no erasure
        assert after == raced
        assert re.search(f"^field '{field_uuid}'.*left as is", output, re.MULTILINE)


@pytest.mark.parametrize('insert_erased', [
    # 30c7e11 erasure took the walker off the list and kept the outline and device_id.
    lambda: _insert_walked_then_played(new_uuid(), contributing_device_ids=[new_uuid()]),
    lambda: _insert_walked_then_played(new_uuid(), contributing_device_ids=[]),
    lambda: _insert_walked_then_played(None, contributing_device_ids=[]),
    lambda: _insert_played_then_walked(new_uuid(), new_uuid(), erased=True),
], ids=['a player is left', 'nobody is left', 'nobody is left, no device_id', 'track-created'])
def test_a_field_whose_walker_erased_their_data_is_removed(app, capsys, tmp_path, insert_erased):
    app.config['IMAGERY_CACHE_DIR'] = str(tmp_path)
    field_uuid = insert_erased()
    match_uuid = _insert_match(field_uuid)
    (tmp_path / f'{field_uuid}.png').write_bytes(b'png')
    kept = _insert_walked()
    before = _snapshot()

    output = _run(capsys)
    assert _snapshot() == before
    assert re.search(f"^field '{field_uuid}'.*erased its data; kept", output, re.MULTILINE)
    assert 'erased_walkers_fields_removable: 1' in output

    assert 'erased_walkers_fields_removed: 1' in _run(capsys, '--restore-walked')
    assert _field_uuids() == {kept}  # its alias stub went too
    assert _matches().find_one({'_id': match_uuid})['field_uuid'] is None
    assert list(tmp_path.iterdir()) == []
