"""match_tracks/migrate_dropped_data.py against a real MongoDB, whose rules for
key names in ``$unset`` paths and ``$eq`` operands mongomock doesn't model."""

import pytest

from match_tracks.migrate_dropped_data import apply_dropped_data, plan_dropped_data
from tests.test_migrate_dropped_data import _all_rows, _insert_one_of_each

pytestmark = pytest.mark.integration


def test_dropped_data_with_keys_of_any_name_is_removed(app):
    expected = _insert_one_of_each()

    apply_dropped_data(plan_dropped_data())

    assert _all_rows() == expected
    assert not any(plan_dropped_data().values())
