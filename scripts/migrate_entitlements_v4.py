"""One-off migration: pre-v4 per-device entitlements -> subscription model.

Old rows were keyed (device_id, product_id) with only ``expires_at`` and
``environment``. The v4 code already reads them correctly without this script
(missing ``status`` defaults to active until ``expires_at``; ``kind`` comes from
the product map), but running it makes the data explicit:

  1. drops the old unique (device_id, product_id) index (it would block a
     device holding two subscriptions of one product),
  2. backfills ``kind`` and ``status`` (active until expiry, else expired) and
     ``updated_at`` on legacy rows,
  3. ensures the new indexes.

Legacy rows have no ``original_transaction_id`` (the app addresses them as
``legacy-<id>``), no ``app_account_token`` and no team attached: their payer attaches them once with
``PUT /devices/<id>/entitlements/<id>/team``. Existing rows need no backfill for purchase binding: a missing
``app_account_token`` reads as null and ``claimed_without_token`` as false (the
current payer keeps the row; the token is set from the next tokened
transaction). Safe to re-run:

    ENV=prod PYTHONPATH=. python scripts/migrate_entitlements_v4.py
"""

import sys
from datetime import datetime

OLD_INDEX_NAME = 'device_id_1_product_id_1'


def run():
    from match_tracks import app
    from match_tracks.entitlements import product_kind
    from match_tracks.models import Entitlement

    with app.app_context():
        collection = Entitlement._get_collection()

        if OLD_INDEX_NAME in collection.index_information():
            collection.drop_index(OLD_INDEX_NAME)
            print('dropped old unique (device_id, product_id) index')

        Entitlement.ensure_indexes()
        print('indexes ensured')

        now = datetime.utcnow()
        backfilled = 0
        for raw in collection.find({'original_transaction_id': {'$exists': False}}):
            expires_at = raw.get('expires_at')
            updates = {}
            if 'kind' not in raw:
                updates['kind'] = product_kind(raw.get('product_id'))
            if 'status' not in raw:
                updates['status'] = ('active' if expires_at and expires_at > now
                                     else 'expired')
            if 'updated_at' not in raw:
                updates['updated_at'] = now
            if updates:
                collection.update_one({'_id': raw['_id']}, {'$set': updates})
                backfilled += 1
        print(f'legacy entitlements backfilled: {backfilled}')


if __name__ == '__main__':
    sys.exit(run())
