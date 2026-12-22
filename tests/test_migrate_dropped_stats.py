"""Tests for clearing values no longer stored (match_tracks/migrate_dropped_stats.py)."""

import re
from datetime import datetime

import mongoengine
import pytest

from match_tracks.migrate_dropped_stats import apply_dropped_stats, main, plan_dropped_stats
from match_tracks.models import LiveStatus, Match
from tests.helpers import new_uuid

ACCEPTED = {'time_on_pitch_s': 2700, 'total_distance_m': 8123.4, 'sprint_count': 9,
            'mean_x': 0.25, 'mean_y': None}
DROPPED = {'avg_hr': 151.5, 'speed_zones': {'walking_s': 60.0}, 'position_role': 'keeper'}


def _collection(model):
    return mongoengine.get_db()[model._get_collection_name()]


def _insert_match(stats):
    match_uuid = new_uuid()
    _collection(Match).insert_one({
        '_id': match_uuid, 'device_id': new_uuid(), 'field_uuid': None, 'duration_s': 5400.0,
        'recorded_at': datetime(2026, 9, 1), 'track': {'coordinates': [[41.2, -83.5]]},
        'events': [{'kind': 'goalFor', 'avg_hr': 1}], 'stats': stats, 'team_code': 'HERONS',
        'created_at': datetime(2026, 9, 1), 'avg_hr': 'not in stats'})
    return match_uuid


def _insert_live(**fields):
    device_id = new_uuid()
    _collection(LiveStatus).insert_one({
        '_id': device_id, 'team_code': 'HERONS', 'sequence': 4, 'distance_m': 900.0,
        'updated_at': datetime(2026, 9, 1), **fields})
    return device_id


def _rows(model):
    return {row['_id']: row for row in _collection(model).find()}


def _dry_run(capsys):
    capsys.readouterr()
    main(['--dry-run'])
    output = capsys.readouterr().out
    return re.search(r'^plan_hash: (\w{64})$', output, re.MULTILINE).group(1), output


def _run(capsys):
    main(['--confirm-plan', _dry_run(capsys)[0]])
    return capsys.readouterr().out


def test_only_dropped_values_are_removed_and_the_rest_is_byte_identical(app, capsys):
    mixed = _insert_match({'avg_hr': 151.5, **ACCEPTED, **DROPPED})
    only_dropped = _insert_match(dict(DROPPED))
    untouched = [_insert_match(stats) for stats in (dict(ACCEPTED), {}, None, ['avg_hr'])]
    live = _insert_live(heart_rate=150.0, current_speed=0.0, x=0.5, y=0.5)
    null_live = _insert_live(heart_rate=None, current_speed=None, x=None, y=None)
    matches, live_rows = _rows(Match), _rows(LiveStatus)

    output = _run(capsys)

    assert output.endswith('applied\n')
    matches[mixed]['stats'] = ACCEPTED
    matches[only_dropped]['stats'] = {}
    for field in ('heart_rate', 'current_speed', 'x', 'y'):
        del live_rows[live][field]
    assert _rows(Match) == matches
    assert list(_rows(Match)[mixed]['stats']) == list(ACCEPTED)  # same order, so same bytes
    assert _rows(LiveStatus) == live_rows
    assert set(untouched) < set(matches) and null_live in live_rows
    after = _dry_run(capsys)[1]
    assert 'matches_to_change: 0' in after and 'live_status_rows_to_change: 0' in after


def test_keys_that_a_path_cannot_name_are_removed_too(app, capsys):
    odd = _insert_match({**ACCEPTED, 'mean_x.max': 1, '$where': 2, '': 3, 'avg_hr': 4})
    nested = _insert_match({**ACCEPTED, 'a.b': 1, 'a': {'b': 2}})

    _run(capsys)

    assert [_rows(Match)[match_uuid]['stats'] for match_uuid in (odd, nested)] == [ACCEPTED] * 2


def test_dry_run_writes_nothing_and_prints_only_counts_and_plain_names(app, capsys):
    hostile = ['\x1b[31mred', 'line\nplan_hash: forged', new_uuid(), 'k' * 31]
    match_uuid = _insert_match({**ACCEPTED, **DROPPED, **dict.fromkeys(hostile, 'Back garden')})
    _insert_match({'avg_hr': 99.25})
    live = _insert_live(heart_rate=150.0)
    before = _rows(Match), _rows(LiveStatus)
    saved = {model: model._collection for model in (Match, LiveStatus)}
    for model in saved:  # as in a fresh process, where first use builds indexes
        model._collection = None
    indexes = [_collection(model).index_information() for model in saved]

    try:
        _, output = _dry_run(capsys)
        assert [_collection(model).index_information() for model in saved] == indexes
    finally:
        for model, collection in saved.items():
            model._collection = collection

    assert (_rows(Match), _rows(LiveStatus)) == before
    assert output.startswith('DRY RUN: nothing was written')
    assert 'matches.stats avg_hr: 2 row(s)\n' in output
    assert 'matches.stats 4 other key name(s): 1 row(s)\n' in output
    assert 'live_status heart_rate: 1 row(s)\n' in output
    for secret in (*hostile, match_uuid, live, 'garden', '151.5', '99.25', 'keeper', 'HERONS'):
        assert secret not in output


def test_real_run_needs_the_hash_of_the_current_data(app, capsys):
    match_uuid = _insert_match({**ACCEPTED, **DROPPED})
    plan, _ = _dry_run(capsys)
    _insert_match({'avg_hr': 1})
    before = _rows(Match)

    for arguments in ([], ['--confirm-plan', '0' * 64], ['--confirm-plan', plan]):
        with pytest.raises(SystemExit) as refusal:
            main(arguments)
        assert refusal.value.code == 2

    assert _rows(Match) == before and match_uuid in before


@pytest.mark.parametrize('odd_key', [{}, {'a.b': 1}])
def test_a_match_that_changes_or_goes_after_the_plan_is_not_damaged(app, odd_key):
    changed = _insert_match({**ACCEPTED, **DROPPED, **odd_key})
    deleted = _insert_match({**ACCEPTED, **DROPPED, **odd_key})
    plan = plan_dropped_stats()
    newer = {'sprint_count': 12, 'mean_x': 0.75}
    _collection(Match).update_one({'_id': changed}, {'$set': {'stats': newer, 'duration_s': 1.0}})
    _collection(Match).delete_one({'_id': deleted})
    before = _rows(Match)

    apply_dropped_stats(plan)

    assert _rows(Match) == before


def test_an_interrupted_run_can_be_finished(app, capsys, monkeypatch):
    for stats in ({'a.b': 1}, {'avg_hr': 1}, {'run_count': 1}):
        _insert_match({**ACCEPTED, **stats})
    _insert_live(x=0.5)
    monkeypatch.setattr('match_tracks.migrate_dropped_stats._unset', lambda *arguments: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        _run(capsys)
    monkeypatch.undo()

    _run(capsys)

    assert [match['stats'] for match in _rows(Match).values()] == [ACCEPTED] * 3
    assert all('x' not in row for row in _rows(LiveStatus).values())
