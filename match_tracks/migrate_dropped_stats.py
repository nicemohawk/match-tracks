"""Idempotent migration: clear match and live values the server no longer stores.

An upload's ``stats`` keeps only ``payload_limits.NUMERIC_STATS_KEYS``, and a live
update keeps no heart rate, speed or position. This removes what earlier builds
stored: every other key of ``Match.stats``, and ``LIVE_FIELDS`` on ``live_status``
rows. Nothing else on a row is touched. It can't be undone except from the
backup. Run it once no build that stores these values serves.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_dropped_stats --dry-run
    dokku run match-tracks python -m match_tracks.migrate_dropped_stats --confirm-plan <hash>

``--dry-run`` prints counts per key and a plan hash and writes nothing (no
documents, no indexes). The real run recomputes the plan, prints the same table
and applies it only if the hash matches; otherwise it exits 2 and writes nothing.
The output has no ids and no values. Clients chose the key names, so only names
that look like identifiers are printed.
"""

import argparse
import hmac
import json
import re
from collections import Counter, defaultdict

from match_tracks.migrate_v3 import _keyed_digest, _no_index_builds
from match_tracks.models import LiveStatus, Match
from match_tracks.payload_limits import NUMERIC_STATS_KEYS

LIVE_FIELDS = ('heart_rate', 'current_speed', 'x', 'y')
PRINTABLE_KEY = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,29}')


def _addressable(key):
    """False for a key that a ``stats.<key>`` path would not name."""
    return bool(key) and '.' not in key and not key.startswith('$')


def plan_dropped_stats():
    """What ``apply_dropped_stats`` removes, computed without writing.

    ``matches`` maps a match uuid to the stats keys to remove, ``live_rows`` a
    device id to its fields to remove. ``odd_stats`` holds the whole stored stats
    of each match with a key that ``$unset`` can't name. A null live field holds
    nothing, and saving a row writes it again, so it isn't counted.
    """
    matches, odd_stats = {}, {}
    # Raw documents, so a value of any shape is seen as stored.
    for match in Match.objects.order_by('uuid').only('stats').as_pymongo():
        stats = match.get('stats')
        dropped = sorted(set(stats) - set(NUMERIC_STATS_KEYS)) if isinstance(stats, dict) else []
        if dropped:
            matches[match['_id']] = dropped
            if not all(map(_addressable, dropped)):
                odd_stats[match['_id']] = stats
    live_rows = {}
    for row in LiveStatus.objects.order_by('device_id').only(*LIVE_FIELDS).as_pymongo():
        stored = [field for field in LIVE_FIELDS if row.get(field) is not None]
        if stored:
            live_rows[row['_id']] = stored
    return {'matches': matches, 'odd_stats': odd_stats, 'live_rows': live_rows}


def plan_hash(plan):
    """HMAC-SHA-256 (keyed as in ``migrate_v3``) over every row and key to remove."""
    writes = [sorted(plan['matches'].items()), sorted(plan['live_rows'].items())]
    return _keyed_digest(json.dumps(writes, separators=(',', ':')).encode())


def _unset(model, keys_by_id, path):
    """``$unset`` each row's planned keys, one write per distinct set of keys."""
    ids_by_keys = defaultdict(list)
    for row_id, keys in keys_by_id.items():
        ids_by_keys[tuple(keys)].append(row_id)
    for keys, row_ids in ids_by_keys.items():
        model.objects(__raw__={'_id': {'$in': row_ids}}).update(
            __raw__={'$unset': {path + key: '' for key in keys}})


def apply_dropped_stats(plan):
    """Remove what the plan lists. Each write stands alone, so an interrupted run
    is finished by a new dry run and run."""
    for match_uuid, stats in plan['odd_stats'].items():
        kept = {key: value for key, value in stats.items() if key in NUMERIC_STATS_KEYS}
        # Only while the stats are still the ones read: a newer upload wins.
        Match.objects(__raw__={'_id': match_uuid, 'stats': {'$eq': stats}}).update(
            __raw__={'$set': {'stats': kept}})
    _unset(Match, {match_uuid: keys for match_uuid, keys in plan['matches'].items()
                   if match_uuid not in plan['odd_stats']}, 'stats.')
    _unset(LiveStatus, plan['live_rows'], '')


def _print_plan(plan):
    for collection, rows in (('matches.stats', plan['matches']), ('live_status', plan['live_rows'])):
        counts, other_names = Counter(), set()
        for keys in rows.values():
            odd_names = {key for key in keys if not PRINTABLE_KEY.fullmatch(key)}
            other_names |= odd_names
            counts.update(set(keys) - odd_names)
            counts.update(['(other)'] if odd_names else [])
        for key, count in sorted(counts.items()):
            name = f'{len(other_names)} other key name(s)' if key == '(other)' else key
            print(f'{collection} {name}: {count} row(s)')
    print(f"matches_to_change: {len(plan['matches'])}")
    print(f"live_status_rows_to_change: {len(plan['live_rows'])}")
    print(f'plan_hash: {plan_hash(plan)}')


def main(arguments=None):
    parser = argparse.ArgumentParser(
        description='Clear match and live values the server no longer stores.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print the counts and the plan hash; write nothing')
    parser.add_argument('--confirm-plan', metavar='HASH',
                        help='the plan hash the dry run printed (required to write)')
    options = parser.parse_args(arguments)
    if not options.dry_run and not options.confirm_plan:
        parser.error('a real run needs --confirm-plan <hash> from a --dry-run')

    with _no_index_builds((Match, LiveStatus)):
        plan = plan_dropped_stats()
    if options.dry_run:
        print('DRY RUN: nothing was written (no documents, no indexes); '
              'a real run removes these values.')
    _print_plan(plan)
    if options.dry_run:
        return
    if not hmac.compare_digest(plan_hash(plan), options.confirm_plan):
        parser.exit(2, 'plan hash differs from --confirm-plan: the data changed since the '
                       'dry run; nothing was written\n')
    apply_dropped_stats(plan)
    print('applied')


if __name__ == '__main__':
    # Importing the package (above) initialized the mongoengine connection from config.
    main()
