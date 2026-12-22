"""match_tracks/migrate_dropped_stats.py against a real MongoDB, whose rules for
key names in ``$unset`` paths and ``$eq`` operands mongomock doesn't model."""

import pytest

from match_tracks.migrate_dropped_stats import apply_dropped_stats, plan_dropped_stats
from match_tracks.models import Match
from tests.test_migrate_dropped_stats import ACCEPTED, DROPPED, _insert_match, _rows

pytestmark = pytest.mark.integration


def test_dropped_keys_of_any_name_are_removed(app):
    for stats in ({**ACCEPTED, **DROPPED}, {**ACCEPTED, 'mean_x.max': 1, '$where': 2, 'avg_hr': 3}):
        _insert_match(stats)
    expected = {match_uuid: {**match, 'stats': ACCEPTED}
                for match_uuid, match in _rows(Match).items()}

    apply_dropped_stats(plan_dropped_stats())

    assert _rows(Match) == expected
    assert plan_dropped_stats()['matches'] == {}
