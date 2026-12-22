"""The migrate_v3 dry run creates nothing on a database from before the first deploy."""

from datetime import datetime

import pytest

from match_tracks.migrate_v3 import main as migrate_v3_main
from tests.helpers import new_uuid
from tests.integration.conftest import _document_classes

pytestmark = pytest.mark.integration


def test_dry_run_creates_no_collection_and_no_index(app, database, capsys, monkeypatch):
    for name in database.list_collection_names():
        database.drop_collection(name)
    try:
        device_id = new_uuid()
        database['teams'].insert_one({'_id': 'OTTERS', 'name': 'Otters'})
        database['players'].insert_one({'device_id': device_id, 'team_code': 'OTTERS'})
        database['device_teams'].insert_one(
            {'device_id': device_id, 'team_code': 'OTTERS', 'joined_at': datetime(2026, 1, 1)})
        with monkeypatch.context() as patched:
            for model in _document_classes():  # as in a fresh process
                patched.setattr(model, '_collection', None, raising=False)
            migrate_v3_main(['--dry-run'])

        assert "'Otters'" in capsys.readouterr().out
        names = database.list_collection_names()
        assert sorted(names) == ['device_teams', 'players', 'teams']
        assert all(list(database[name].index_information()) == ['_id_'] for name in names)
    finally:
        for model in _document_classes():  # the other tests rely on the session's indexes
            model.ensure_indexes()
