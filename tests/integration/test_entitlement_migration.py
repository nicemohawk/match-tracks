"""scripts/migrate_entitlements_v4.py against a real MongoDB.

The script drops a real unique index and builds another; mongomock models
neither, so this is the only place the index swap is exercised.
"""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pymongo.errors import DuplicateKeyError

from match_tracks.models import Entitlement
from tests.helpers import new_uuid
from tests.test_entitlements_v4 import TEAM_MONTHLY, TEAM_YEARLY, transaction_jws

pytestmark = pytest.mark.integration

MIGRATION_PATH = Path(__file__).resolve().parents[2] / 'scripts' / 'migrate_entitlements_v4.py'
OLD_INDEX_NAME = 'device_id_1_product_id_1'


def load_migration():
    specification = importlib.util.spec_from_file_location('migrate_entitlements_v4',
                                                           MIGRATION_PATH)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def index_definition(collection, key_fields):
    wanted = [(field, 1) for field in key_fields]
    return next((definition for definition in collection.index_information().values()
                 if list(definition['key']) == wanted), None)


@pytest.fixture()
def legacy_entitlements(app):
    """A pre-v4 ``entitlements`` collection: old unique index, rows without the new fields."""
    collection = Entitlement._get_collection()
    collection.drop()  # also drops the v4 indexes created at session start
    collection.create_index([('device_id', 1), ('product_id', 1)],
                            unique=True, name=OLD_INDEX_NAME)
    yield collection
    # Restore the session-wide state for whatever test runs next.
    collection.drop()
    Entitlement.ensure_indexes()


def test_migration_swaps_indexes_backfills_rows_and_receipts_then_work(
        client, app, legacy_entitlements):
    collection = legacy_entitlements
    device_id = new_uuid()
    now = datetime.utcnow()
    collection.insert_many([
        {'device_id': device_id, 'product_id': TEAM_MONTHLY, 'environment': 'Production',
         'expires_at': now + timedelta(days=10)},
        {'device_id': new_uuid(), 'product_id': TEAM_YEARLY, 'environment': 'Production',
         'expires_at': now - timedelta(days=10)},
    ])

    # Before: the old index is in force, and the new one is absent.
    assert OLD_INDEX_NAME in collection.index_information()
    assert index_definition(collection, ('original_transaction_id',)) is None
    with pytest.raises(DuplicateKeyError):
        collection.insert_one({'device_id': device_id, 'product_id': TEAM_MONTHLY})

    load_migration().run()

    # Indexes swapped: old one gone, new unique sparse one present.
    assert OLD_INDEX_NAME not in collection.index_information()
    new_index = index_definition(collection, ('original_transaction_id',))
    assert new_index is not None and new_index.get('unique') and new_index.get('sparse')

    # Rows backfilled with kind, status and updated_at; no original_transaction_id invented.
    active, expired = collection.find().sort('expires_at', -1)
    assert (active['kind'], active['status']) == ('team', 'active')
    assert (expired['kind'], expired['status']) == ('team', 'expired')
    assert active['updated_at'] and expired['updated_at']
    assert 'original_transaction_id' not in active

    # A device may now hold two rows of one product (the old index forbade it).
    collection.insert_one({'device_id': device_id, 'product_id': TEAM_MONTHLY,
                           'original_transaction_id': 'otid-second'})

    # Re-running is a no-op.
    load_migration().run()
    assert collection.count_documents({}) == 3

    # A receipt for the same subscription now works and absorbs the legacy row.
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = True
    app.config['ENTITLEMENTS_ENFORCED'] = True
    response = client.post(
        f'/devices/{device_id}/receipt',
        json={'jws': transaction_jws(original='otid-1', product=TEAM_MONTHLY, token=device_id)},
        headers={'X-Device-ID': device_id})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert Entitlement.objects(original_transaction_id='otid-1').count() == 1
    assert Entitlement.objects(device_id=device_id, original_transaction_id=None).count() == 0
