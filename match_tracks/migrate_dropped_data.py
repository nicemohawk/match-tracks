"""Idempotent migration: clear match and live data the server no longer stores.

The server keeps no match GPS track, only ``payload_limits.NUMERIC_STATS_KEYS`` of
an upload's ``stats`` and ``EVENT_KEYS`` of its events, and no live heart rate,
speed or position. This removes what earlier builds stored:

* ``Match.track``, and ``track`` of the copies in ``Device.sessions`` (the oldest
  sessions are only there); their uuid and time stay. ``Device.fields`` is never
  touched: ``migrate_track_fields`` reads the outlines there. It reads nothing
  that this removes, so the two run in either order.
* every other key of ``Match.stats`` and of each of ``Match.events``;
* ``LIVE_FIELDS`` on ``live_status`` rows.

It can't be undone except from the backup. Run it once no build that stores
these values serves.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_dropped_data --dry-run
    dokku run match-tracks python -m match_tracks.migrate_dropped_data --confirm-plan <hash>

``--dry-run`` prints rows and bytes per place, rows per key and a plan hash, and
writes nothing (no documents, no indexes). The real run recomputes the plan,
prints the same table and applies it only if the hash matches; otherwise it exits
2 and writes nothing. The output has no ids and no values. A client can
make up key names, even personal ones, so only names the app is known to have
sent are printed and the others are counted together. Rows are read one at a
time, and of each only its id, key names, size and a digest are kept.
"""

import argparse
import hashlib
import hmac
import json
from collections import Counter, defaultdict

import bson

from match_tracks.migrate_v3 import _keyed_digest, _no_index_builds
from match_tracks.models import Device, LiveStatus, Match
from match_tracks.payload_limits import EVENT_KEYS, NUMERIC_STATS_KEYS, stored_event

LIVE_FIELDS = ('heart_rate', 'current_speed', 'x', 'y')
# The only names printed: a key a client made up could be personal.
PRINTABLE_KEYS = {
    'track', *EVENT_KEYS, *LIVE_FIELDS,
    # The ``stats`` keys the app is known to have sent.
    'avg_hr', 'workrate_score', 'effort_source', 'position_role', 'position_side', 'run_count',
    'speed_zones', 'reported_positions'}
ROWS_PER_WRITE = 1000  # keeps a list of ids far below Mongo's 16 MB per command


def _addressable(key):
    """False for a key that a dotted path would not name."""
    return bool(key) and '.' not in key and not key.startswith('$')


def _kept_stats(stats):
    return {key: value for key, value in stats.items() if key in NUMERIC_STATS_KEYS}


def _kept_events(events):
    return [stored_event(event) if isinstance(event, dict) else event for event in events]


def _dropped_from_event(event):
    kept = stored_event(event) if isinstance(event, dict) else event
    return {key: event[key] for key in event if key not in kept} if kept != event else {}


def _raw_rows(model, *fields):
    """The raw rows with only ``fields``, streamed: a queryset would cache them all."""
    return model.objects.order_by('pk').only(*fields).no_cache().as_pymongo()


def plan_dropped_data():
    """What ``apply_dropped_data`` removes, computed without writing.

    Maps each place to ``{row id: {'keys', 'bytes', 'digest'}}``: the keys to
    remove (for ``device.sessions``, the positions of the sessions with a track),
    their stored size and a digest of their values. An empty track and a null
    live field hold nothing, and saving a row writes the null again, so neither
    is listed.
    """
    plan = {place: {} for place in (
        'matches.track', 'matches.stats', 'matches.events', 'device.sessions', 'live_status')}

    def drop(place, row_id, keys, values):
        encoded = bson.encode({'values': values})
        plan[place][row_id] = {'keys': keys, 'bytes': len(encoded),
                               'digest': hashlib.sha256(encoded).hexdigest()}

    for match in _raw_rows(Match, 'track', 'stats', 'events'):
        if match.get('track'):
            drop('matches.track', match['_id'], ['track'], match['track'])
        stats, events = match.get('stats'), match.get('events')
        if isinstance(stats, dict) and set(stats) - set(NUMERIC_STATS_KEYS):
            dropped = {key: stats[key] for key in stats if key not in NUMERIC_STATS_KEYS}
            drop('matches.stats', match['_id'], sorted(dropped), dropped)
        dropped = list(map(_dropped_from_event, events if isinstance(events, list) else []))
        if any(dropped):
            drop('matches.events', match['_id'], sorted(set().union(*dropped)), dropped)
    for device in _raw_rows(Device, 'sessions'):
        sessions = device.get('sessions')
        tracks = {position: session['track'] for position, session in enumerate(
                      sessions if isinstance(sessions, list) else [])
                  if isinstance(session, dict) and session.get('track')}
        if tracks:
            drop('device.sessions', str(device['_id']), list(tracks), list(tracks.values()))
    for row in _raw_rows(LiveStatus, *LIVE_FIELDS):
        stored = {field: row[field] for field in LIVE_FIELDS if row.get(field) is not None}
        if stored:
            drop('live_status', row['_id'], list(stored), stored)
    return plan


def plan_hash(plan):
    """HMAC-SHA-256 (keyed as in ``migrate_v3``) over every row, key and value to remove."""
    return _keyed_digest(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode())


def _unset(model, paths_by_id):
    """``$unset`` each row's planned paths, together for rows with the same paths."""
    ids_by_paths = defaultdict(list)
    for row_id, paths in paths_by_id.items():
        ids_by_paths[tuple(paths)].append(row_id)
    for paths, row_ids in ids_by_paths.items():
        for start in range(0, len(row_ids), ROWS_PER_WRITE):
            model.objects(__raw__={'_id': {'$in': row_ids[start:start + ROWS_PER_WRITE]}}).update(
                __raw__={'$unset': dict.fromkeys(paths, '')})


def _replace_unchanged(match_uuid, field, kept):
    """Store ``kept(value)`` as the match's ``field``, only while the value is still
    the one just read: an upload in between wins. For what ``$unset`` can't name."""
    match = next(iter(_raw_rows(Match, field).filter(uuid=match_uuid)), None)
    if match is not None and match.get(field):
        Match.objects(__raw__={'_id': match_uuid, field: {'$eq': match[field]}}).update(
            __raw__={'$set': {field: kept(match[field])}})


def apply_dropped_data(plan):
    """Remove what the plan lists. Each write stands alone, so an interrupted run
    is finished by a new dry run and run."""
    _unset(Match, {match_uuid: ['track'] for match_uuid in plan['matches.track']})
    _unset(Device, {bson.ObjectId(device_id): [f'sessions.{position}.track'
                                               for position in dropped['keys']]
                    for device_id, dropped in plan['device.sessions'].items()})
    stats_paths = {}
    for match_uuid, dropped in plan['matches.stats'].items():
        if all(map(_addressable, dropped['keys'])):
            stats_paths[match_uuid] = [f'stats.{key}' for key in dropped['keys']]
        else:
            _replace_unchanged(match_uuid, 'stats', _kept_stats)
    _unset(Match, stats_paths)
    for match_uuid in plan['matches.events']:
        # By value, not by position: a re-upload may have reordered the events.
        _replace_unchanged(match_uuid, 'events', _kept_events)
    _unset(LiveStatus, {device_id: dropped['keys']
                        for device_id, dropped in plan['live_status'].items()})


def _print_plan(plan):
    for place, rows in plan.items():
        total_bytes = sum(dropped['bytes'] for dropped in rows.values())
        print(f'{place}: {len(rows)} row(s), {total_bytes} byte(s) to remove')
        if place == 'device.sessions':
            print(f"  tracks: {sum(len(dropped['keys']) for dropped in rows.values())}")
            continue
        counts, other_names = Counter(), set()
        for dropped in rows.values():
            odd_names = set(dropped['keys']) - PRINTABLE_KEYS
            other_names |= odd_names
            counts.update(set(dropped['keys']) - odd_names)
            counts.update(['(other)'] if odd_names else [])
        for key, count in sorted(counts.items()):
            name = f'{len(other_names)} other key name(s)' if key == '(other)' else key
            print(f'  {name}: {count} row(s)')
    print(f'plan_hash: {plan_hash(plan)}')


def main(arguments=None):
    parser = argparse.ArgumentParser(
        description='Clear match and live data the server no longer stores.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print the counts and the plan hash; write nothing')
    parser.add_argument('--confirm-plan', metavar='HASH',
                        help='the plan hash the dry run printed (required to write)')
    options = parser.parse_args(arguments)
    if not options.dry_run and not options.confirm_plan:
        parser.error('a real run needs --confirm-plan <hash> from a --dry-run')

    with _no_index_builds((Match, Device, LiveStatus)):
        plan = plan_dropped_data()
    if options.dry_run:
        print('DRY RUN: nothing was written (no documents, no indexes); '
              'a real run removes this data.')
    _print_plan(plan)
    if options.dry_run:
        return
    if not hmac.compare_digest(plan_hash(plan), options.confirm_plan):
        parser.exit(2, 'plan hash differs from --confirm-plan: the data changed since the '
                       'dry run; nothing was written\n')
    apply_dropped_data(plan)
    print('applied')


if __name__ == '__main__':
    # Importing the package (above) initialized the mongoengine connection from config.
    main()
