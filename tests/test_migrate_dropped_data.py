"""Tests for clearing data no longer stored (match_tracks/migrate_dropped_data.py)."""

import copy
import re
from datetime import datetime

import bson
import mongoengine
import mongomock
import pytest

from match_tracks import migrate_dropped_data
from match_tracks.migrate_dropped_data import apply_dropped_data, main, plan_dropped_data
from match_tracks.models import Device, LiveStatus, Match
from tests.helpers import new_uuid

ACCEPTED = {'time_on_pitch_s': 2700, 'total_distance_m': 8123.4, 'sprint_count': 9,
            'mean_x': 0.25, 'mean_y': None}
DROPPED = {'avg_hr': 151.5, 'speed_zones': {'walking_s': 60.0}, 'position_role': 'keeper'}
TRACK = {'coordinates': [[41.98765, -83.12345], [41.98766, -83.12346]]}
EVENT = {'id': 'event-1', 'kind': 'goalFor', 'date': '2026-09-01T10:00:00Z', 'note': 'volley'}
MODELS = (Match, Device, LiveStatus)


def _collection(model):
    return mongoengine.get_db()[model._get_collection_name()]


def _insert_match(stats=None, events=None, **fields):
    match_uuid = new_uuid()
    _collection(Match).insert_one({
        '_id': match_uuid, 'device_id': new_uuid(), 'field_uuid': new_uuid(), 'duration_s': 5400.0,
        'recorded_at': datetime(2026, 9, 1), 'events': [EVENT] if events is None else events,
        'stats': dict(ACCEPTED) if stats is None else stats, 'team_code': 'HERONS',
        'created_at': datetime(2026, 9, 1), 'avg_hr': 'not in stats', **fields})
    return match_uuid


def _insert_device(*tracks):
    return _collection(Device).insert_one({
        'vendor_identifier': new_uuid(), 'name': 'Watch',
        'sessions': [{'uuid': new_uuid(), 'recorded_at': datetime(2019, 6, 1),
                      **({} if track is None else {'track': track})} for track in tracks],
        'fields': [{'uuid': new_uuid(), 'track': TRACK}]}).inserted_id


def _insert_live(**fields):
    device_id = new_uuid()
    _collection(LiveStatus).insert_one({
        '_id': device_id, 'team_code': 'HERONS', 'sequence': 4, 'distance_m': 900.0,
        'updated_at': datetime(2026, 9, 1), **fields})
    return device_id


def _rows(model):
    return {row['_id']: row for row in _collection(model).find()}


def _all_rows():
    """Every row as its stored bytes, so key order counts too."""
    return {(model.__name__, row_id): bson.encode(row)
            for model in MODELS for row_id, row in _rows(model).items()}


def _dry_run(capsys):
    capsys.readouterr()
    main(['--dry-run'])
    output = capsys.readouterr().out
    return re.search(r'^plan_hash: (\w{64})$', output, re.MULTILINE).group(1), output


def _run(capsys):
    main(['--confirm-plan', _dry_run(capsys)[0]])
    return capsys.readouterr().out


def _insert_one_of_each():
    """Rows with something to remove in every place, and what must be left of them."""
    everything = _insert_match({'avg_hr': 151.5, **ACCEPTED, **DROPPED}, track=TRACK, events=[
        {'lat': 41.98765, **EVENT}, {'id': 'event-2', 'note': {'at': [41.98765]}, 'kind': 'flag'}])
    track_only = _insert_match(track=TRACK)
    odd_keys = _insert_match({**ACCEPTED, 'mean_x.max': 1, '$where': 2, '': 3, 'avg_hr': 4},
                             events=[{**EVENT, 'a.b': 1, '$c': 2}])
    device = _insert_device(TRACK, None, {'type': 'LineString', **TRACK})
    live = _insert_live(heart_rate=150.0, current_speed=0.0, x=0.5, y=0.5)
    expected = {model: copy.deepcopy(_rows(model)) for model in MODELS}
    expected[Match][everything].update(stats=ACCEPTED, events=[EVENT, {'id': 'event-2', 'kind': 'flag'}])
    expected[Match][odd_keys].update(stats=ACCEPTED, events=[EVENT])
    for match_uuid in (everything, track_only):
        del expected[Match][match_uuid]['track']
    for position in (0, 2):
        del expected[Device][device]['sessions'][position]['track']
    for field in ('heart_rate', 'current_speed', 'x', 'y'):
        del expected[LiveStatus][live][field]
    return {(model.__name__, row_id): bson.encode(row)
            for model in MODELS for row_id, row in expected[model].items()}


def test_only_dropped_data_is_removed_and_the_rest_is_byte_identical(app, capsys):
    for stats in ({}, None, ['avg_hr']):  # any stored shape
        _insert_match(track={}, stats=stats, events=['x'])
    _insert_match(events='x')
    _insert_device()
    _insert_device(None, {})
    _insert_live(heart_rate=None, current_speed=None, x=None, y=None)
    untouched = _all_rows()
    expected = _insert_one_of_each()

    output = _run(capsys)

    assert output.endswith('applied\n')
    assert _all_rows() == expected and untouched.items() <= expected.items()
    after = _dry_run(capsys)[1]
    assert re.findall(r'(\d+) row\(s\), (\d+) byte\(s\) to remove', after) == [('0', '0')] * 5


def test_dry_run_writes_nothing_and_prints_only_counts_and_plain_names(app, capsys):
    hostile = ['\x1b[31mred', 'line\nplan_hash: forged', new_uuid(), 'coach_jane_doe']
    match_uuid = _insert_match({**ACCEPTED, **DROPPED, **dict.fromkeys(hostile, 'Back garden')},
                               events=[{**EVENT, 'latitude': 41.98765}], track=TRACK)
    _insert_match({'avg_hr': 99.25}, track=TRACK)
    device, live = _insert_device(TRACK, TRACK), _insert_live(heart_rate=150.0)
    before = _all_rows()
    saved = {model: model._collection for model in MODELS}
    for model in saved:  # as in a fresh process, where first use builds indexes
        model._collection = None
    indexes = [_collection(model).index_information() for model in saved]

    try:
        _, output = _dry_run(capsys)
        assert [_collection(model).index_information() for model in saved] == indexes
    finally:
        for model, collection in saved.items():
            model._collection = collection

    assert _all_rows() == before
    assert output.startswith('DRY RUN: nothing was written')
    track_bytes = len(bson.encode({'values': TRACK}))
    assert f'matches.track: 2 row(s), {2 * track_bytes} byte(s) to remove\n' in output
    assert re.search(r'^device\.sessions: 1 row\(s\), \d{3} byte\(s\) to remove\n  tracks: 2$',
                     output, re.MULTILINE)
    assert '  avg_hr: 2 row(s)\n' in output
    assert '  4 other key name(s): 1 row(s)\n' in output
    assert '  1 other key name(s): 1 row(s)\n' in output  # of the events
    assert '  heart_rate: 1 row(s)\n' in output
    for secret in (*hostile, 'latitude', match_uuid, live, str(device), 'garden', '151.5', '99.25', 'keeper',
                   'HERONS', '41.98', '83.12'):
        assert secret not in output


@pytest.mark.parametrize('change', [
    lambda match, device: _insert_match({'avg_hr': 1}),
    lambda match, device: _collection(Match).update_one(
        {'_id': match}, {'$set': {'track.coordinates.0.0': 41.98764}}),
    lambda match, device: _collection(Device).update_one(
        {'_id': device}, {'$set': {'sessions.0.track.coordinates.1.1': -83.5}}),
], ids=['new match', 'one point of a match track', 'one point of an embedded track'])
def test_real_run_needs_the_hash_of_the_current_data(app, capsys, change):
    match_uuid, device = _insert_match(track=TRACK), _insert_device(TRACK)
    plan, _ = _dry_run(capsys)
    assert _dry_run(capsys)[0] == plan
    change(match_uuid, device)
    before = _all_rows()

    for arguments in ([], ['--confirm-plan', '0' * 64], ['--confirm-plan', plan]):
        with pytest.raises(SystemExit) as refusal:
            main(arguments)
        assert refusal.value.code == 2

    assert _all_rows() == before


@pytest.mark.parametrize('odd_key', [{}, {'a.b': 1}])
def test_a_match_that_changes_or_goes_after_the_plan_is_not_damaged(app, odd_key):
    old = {'stats': {**ACCEPTED, **DROPPED, **odd_key}, 'events': [{**EVENT, 'lat': 41.98765}],
           'track': TRACK}
    changed, deleted = _insert_match(**old), _insert_match(**old)
    plan = plan_dropped_data()
    _collection(Match).update_one({'_id': changed}, {'$unset': {'track': ''}, '$set': {
        'stats': {'sprint_count': 12, 'mean_x': 0.75}, 'duration_s': 1.0,
        'events': [{'id': 'new', 'kind': 'assist'}, EVENT]}})
    _collection(Match).delete_one({'_id': deleted})
    before = _all_rows()

    apply_dropped_data(plan)

    assert _all_rows() == before


def test_an_upload_during_the_event_write_wins(app, monkeypatch):
    match_uuid = _insert_match(events=[{**EVENT, 'lat': 41.98765}])
    plan = plan_dropped_data()
    newer = [{'id': 'new', 'kind': 'assist'}]

    def kept_while_uploading(events):
        _collection(Match).update_one({'_id': match_uuid}, {'$set': {'events': newer}})
        return [EVENT]

    # Computed after the read, so the upload lands between read and write.
    monkeypatch.setattr(migrate_dropped_data, '_kept_events', kept_while_uploading)
    apply_dropped_data(plan)

    assert _rows(Match)[match_uuid]['events'] == newer


def test_it_and_the_track_fields_step_run_in_either_order(app, capsys):
    from match_tracks.migrate_track_fields import main as migrate_track_fields_main
    from tests import test_migrate_track_fields as track_fields

    track_fields._insert_match(track_fields._insert())
    track_fields._insert_played_then_walked(new_uuid(), new_uuid())
    track_fields._insert_played_then_walked(new_uuid(), new_uuid(), erased=True)
    _collection(Device).update_many({}, {'$set': {'sessions': [{'uuid': 's', 'track': TRACK}]}})
    names = ('matches', 'device', 'community_fields')
    database = mongoengine.get_db()
    before = {name: list(database[name].find()) for name in names}

    def migrate_track_fields():
        plan, _ = track_fields._dry_run(capsys, '--restore-walked')
        migrate_track_fields_main(['--confirm-plan', plan, '--restore-walked'])
        output = capsys.readouterr().out
        assert 'walked_fields_restored: 1' in output and 'fields_removed: 1' in output

    end_states = []
    for steps in ((migrate_track_fields, lambda: _run(capsys)),
                  (lambda: _run(capsys), migrate_track_fields)):
        for name in names:
            database[name].delete_many({})
            database[name].insert_many(before[name])
        for step in steps:
            step()
        end_states.append({name: list(database[name].find()) for name in names})

    assert end_states[0] == end_states[1]
    assert not any('track' in match for match in end_states[0]['matches'])


def test_a_run_interrupted_after_any_write_can_be_finished(app, capsys, monkeypatch):
    monkeypatch.setattr(migrate_dropped_data, 'ROWS_PER_WRITE', 1)
    expected = _insert_one_of_each()
    before = {model: list(_rows(model).values()) for model in MODELS}
    original = mongomock.Collection.update_many

    def run(stop_after=None):
        writes = []

        def update_many(*arguments, **options):
            result = original(*arguments, **options)
            writes.append(1)
            if len(writes) == stop_after:
                raise KeyboardInterrupt
            return result

        with monkeypatch.context() as patches:
            patches.setattr(mongomock.Collection, 'update_many', update_many)
            _run(capsys)
        return len(writes)

    write_count = run()
    assert write_count >= 8 and _all_rows() == expected
    for stop_after in range(1, write_count + 1):
        for model, rows in before.items():
            _collection(model).delete_many({})
            _collection(model).insert_many(rows)
        with pytest.raises(KeyboardInterrupt):
            run(stop_after)
        run()
        assert _all_rows() == expected, stop_after


def test_rows_are_streamed_not_cached(app, monkeypatch):
    """A queryset that caches would hold every track at once."""
    for _ in range(3):
        _insert_match(track=TRACK)
    seen = []
    original = migrate_dropped_data._raw_rows
    monkeypatch.setattr(migrate_dropped_data, '_raw_rows', lambda *arguments: (
        seen.append(original(*arguments)) or seen[-1]))

    plan = plan_dropped_data()

    assert len(plan['matches.track']) == 3
    assert all(isinstance(rows, mongoengine.queryset.QuerySetNoCache) for rows in seen)
    assert not any('coordinates' in str(dropped) for dropped in plan['matches.track'].values())
