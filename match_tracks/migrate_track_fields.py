"""Idempotent migration: remove community fields inferred only from match tracks.

Match uploads no longer create or change fields. This removes the canonical
``CommunityField`` rows that earlier builds (``30c7e11``) built from match
tracks alone, with their cached imagery and any alias stubs, and clears
``Match.field_uuid`` on the matches linked to them; the matches stay. Run it
once no build that infers fields serves, or uploads recreate the rows.

What identifies a row, given what ``30c7e11`` writes:

* A walked outline sets ``has_trained_observation`` and ``outline`` for good, and
  an app-detected one sets ``outline``. A canonical row with neither, and not
  ``seeded``, has only ever been observed by match tracks.
* **Certain** (removed): such a row with a ``device_id``. Creating a field from
  a track records the device; imagery seeding never does. ``source`` says only
  whether one device's tracks built it (``inferred``) or several (``community``).
* **Ambiguous** (listed and kept unless named with ``--include-field``):
  a row without ``device_id`` or marked ``seeded_origin`` is, or may be, a pitch
  found in imagery that tracks then "confirmed" (the first one replaced its
  rectangle, so the imagery rectangle is gone); a row with alias stubs, or with
  a ``source`` or count the track code never wrote, contradicts the rule above.

Walked fields stay. Tracks also moved the rectangle of some of them, and an
averaged rectangle can't be un-averaged. Where only one outline was ever
uploaded (no alias stub points at the field) the outline still gives the walked
rectangle: ``--refit-walked`` restores it, and changes nothing else. A field
with alias stubs may have averaged several outlines of which one is stored, so
it is only counted. Also only counted: walked fields other devices contributed
to through tracks alone, which ``/fields/nearby`` therefore shows to everyone.
Both counts are minimums: a field that a track created and a device then walked
looks the same as one that was walked twice.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_track_fields --dry-run [FLAGS]
    dokku run match-tracks python -m match_tracks.migrate_track_fields --confirm-plan <hash> [FLAGS]

FLAGS: ``--include-field <uuid>`` (repeatable) and ``--refit-walked``.
``--dry-run`` prints every change and a plan hash and writes nothing (no
documents, no indexes). The real run needs that hash and the same flags: it
recomputes the plan, prints the same table and applies it only if the hash
matches; otherwise it exits 2 and writes nothing. The output names fields by
uuid and never prints coordinates, device ids or names.
"""

import argparse
import hmac
import json
from collections import defaultdict

from match_tracks import geometry, seeding
from match_tracks.migrate_v3 import _keyed_digest, _no_index_builds
from match_tracks.models import CommunityField, Match

TRACK_FIELD_SOURCES = ('inferred', 'community')

# Differences below this (meters, degrees) are floating-point noise, not a moved rectangle.
RECTANGLE_TOLERANCE = 0.01


class UnknownFieldError(ValueError):
    """``--include-field`` names a uuid that is not an ambiguous field."""


def _observed_only_by_tracks(row):
    """True for a canonical row nobody uploaded an outline for (raw document)."""
    return not (row.get('merged_into') or row.get('has_trained_observation')
                or row.get('outline') or row.get('seeded'))


def _ambiguity(row, alias_uuids):
    """Why a track-only row may be more than that, or None when it is certain."""
    if row.get('seeded_origin'):
        return 'imagery pitch that tracks confirmed'
    if not row.get('device_id'):
        return 'no creating device: probably an imagery pitch that tracks confirmed'
    if alias_uuids:
        return 'alias stubs point at it: a device may have uploaded its outline'
    if row.get('source') not in TRACK_FIELD_SOURCES or (row.get('observation_count') or 0) < 1:
        return 'source or observation count that the track code never wrote'
    return None


def _walked_rectangle(row):
    """The rectangle of the one stored outline, or None if the row already has it."""
    walked = geometry.fit_rect_to_coordinates(row['outline'])
    if walked is None:
        return None
    unmoved = (
        geometry.haversine_distance_m(row['rect_center_lat'], row['rect_center_lon'],
                                      walked.center_lat, walked.center_lon) < RECTANGLE_TOLERANCE
        and abs(row['rect_length_m'] - walked.length_m) < RECTANGLE_TOLERANCE
        and abs(row['rect_width_m'] - walked.width_m) < RECTANGLE_TOLERANCE
        and geometry.headings_equivalent(row['rect_heading_deg'], walked.heading_deg,
                                         RECTANGLE_TOLERANCE))
    return None if unmoved else walked


def plan_track_field_removal(included_fields=(), refit_walked=False):
    """Every change ``apply_track_field_removal`` makes, computed without writing.

    ``removals`` and ``kept_ambiguous`` hold one dict per field: ``row`` (the raw
    document), ``ambiguity``, ``alias_uuids`` and ``match_uuids``. ``refits`` holds
    ``(row, FittedRect)`` pairs for walked fields that tracks moved; they are
    written only when ``refit_walked``. ``UnknownFieldError`` if a uuid in
    ``included_fields`` is not an ambiguous field.
    """
    # Raw documents: loading the model would hide which keys a row lacks.
    rows = list(CommunityField.objects.order_by('uuid').as_pymongo())
    alias_uuids = defaultdict(list)
    for row in rows:
        if row.get('merged_into'):
            alias_uuids[row['merged_into']].append(row['_id'])
    match_uuids = defaultdict(list)
    for match in Match.objects(field_uuid__ne=None).order_by('uuid').only(
            'field_uuid').as_pymongo():
        match_uuids[match['field_uuid']].append(match['_id'])

    included_fields = set(included_fields)
    removals, kept_ambiguous, refits = [], [], []
    walked_not_refittable = walked_shared_by_tracks = 0
    for row in rows:
        aliases = alias_uuids[row['_id']]
        if _observed_only_by_tracks(row):
            ambiguity = _ambiguity(row, aliases)
            removed = ambiguity is None or row['_id'] in included_fields
            (removals if removed else kept_ambiguous).append({
                'row': row, 'ambiguity': ambiguity, 'alias_uuids': aliases,
                'match_uuids': [match_uuid for field_uuid in [row['_id'], *aliases]
                                for match_uuid in match_uuids[field_uuid]]})
        elif row.get('has_trained_observation') and row.get('outline'):
            if aliases:
                # Each uploaded outline is the creation or an alias stub; the rest were tracks.
                walked_not_refittable += (row.get('observation_count') or 0) > 1 + len(aliases)
                continue
            # One device uploaded this field; any other contributor only played there.
            walked_shared_by_tracks += len(row.get('contributing_device_ids') or []) > 1
            walked = _walked_rectangle(row)
            if walked is not None:
                refits.append((row, walked))

    ambiguous_uuids = {removal['row']['_id'] for removal in removals if removal['ambiguity']}
    unknown_fields = included_fields - ambiguous_uuids
    if unknown_fields:
        raise UnknownFieldError(
            f'--include-field matches no ambiguous field: {sorted(unknown_fields)}')
    return {
        'removals': removals,
        'kept_ambiguous': kept_ambiguous,
        'refit_walked': bool(refit_walked),
        'refits': refits,
        'walked_not_refittable': walked_not_refittable,
        'walked_shared_by_tracks': walked_shared_by_tracks,
    }


def plan_hash(plan):
    """HMAC-SHA-256 (keyed as in ``migrate_v3``) over every planned write and the flags."""
    writes = {
        'removals': [[removal['row']['_id'], removal['ambiguity'], removal['alias_uuids'],
                      removal['match_uuids']] for removal in plan['removals']],
        'refit_walked': plan['refit_walked'],
        'refits': [[row['_id'], *vars(walked).values()] for row, walked in plan['refits']]
                  if plan['refit_walked'] else [],
    }
    return _keyed_digest(json.dumps(writes, sort_keys=True, separators=(',', ':')).encode())


def apply_track_field_removal(plan):
    """Make the changes the plan lists. Needs an app context (imagery cache path).

    The field rows go last, so a run that is interrupted finds them again.
    """
    removals = plan['removals']
    field_uuids = [removal['row']['_id'] for removal in removals]
    alias_uuids = [alias_uuid for removal in removals for alias_uuid in removal['alias_uuids']]
    Match.objects(uuid__in=[match_uuid for removal in removals
                            for match_uuid in removal['match_uuids']]).update(set__field_uuid=None)
    seeding.delete_cached_imagery(field_uuids + alias_uuids)
    CommunityField.objects(uuid__in=alias_uuids).delete()
    CommunityField.objects(uuid__in=field_uuids).delete()
    if plan['refit_walked']:
        for row, walked in plan['refits']:
            CommunityField.objects(uuid=row['_id']).update_one(
                set__rect_center_lat=walked.center_lat, set__rect_center_lon=walked.center_lon,
                set__rect_length_m=walked.length_m, set__rect_width_m=walked.width_m,
                set__rect_heading_deg=walked.heading_deg)


def _size(length_m, width_m):
    """A rounded size class: no output identifies a place."""
    return f'about {round(length_m, -1):.0f}x{round(width_m, -1):.0f} m'


def _describe(row):
    return (f"field {row['_id']!r}: source {row.get('source')!r}, "
            f"{_size(row.get('rect_length_m') or 0, row.get('rect_width_m') or 0)}, "
            f"{row.get('observation_count') or 0} observation(s), "
            f"{len(row.get('contributing_device_ids') or [])} contributing device(s)")


def _print_plan(plan):
    for heading, candidates in (('remove', plan['removals']),
                                ('AMBIGUOUS, kept', plan['kept_ambiguous'])):
        for candidate in candidates:
            reason = f": {candidate['ambiguity']}" if candidate['ambiguity'] else ''
            print(f"{_describe(candidate['row'])}, {len(candidate['match_uuids'])} linked "
                  f"match(es), {len(candidate['alias_uuids'])} alias stub(s); {heading}{reason}")
    for row, walked in plan['refits']:
        shift_m = geometry.haversine_distance_m(
            row['rect_center_lat'], row['rect_center_lon'], walked.center_lat, walked.center_lon)
        decision = ('refit to its walked outline' if plan['refit_walked']
                    else 'moved by tracks, kept as is (--refit-walked restores it)')
        print(f'{_describe(row)}; walked rectangle is {shift_m:.1f} m away, '
              f'{_size(walked.length_m, walked.width_m)}; {decision}')
    for key, value in {
        'track_inferred_fields_removed': len(plan['removals']),
        'ambiguous_fields_kept': len(plan['kept_ambiguous']),
        'alias_stubs_removed': sum(len(removal['alias_uuids']) for removal in plan['removals']),
        'matches_unlinked': sum(len(removal['match_uuids']) for removal in plan['removals']),
        'walked_fields_refitted': len(plan['refits']) if plan['refit_walked'] else 0,
        'walked_fields_moved_and_refittable': len(plan['refits']),
        'walked_fields_moved_and_not_refittable': plan['walked_not_refittable'],
        'walked_fields_shared_only_through_tracks': plan['walked_shared_by_tracks'],
        'plan_hash': plan_hash(plan),
    }.items():
        print(f'{key}: {value}')


def main(arguments=None):
    parser = argparse.ArgumentParser(
        description='Remove community fields inferred only from match tracks.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print every change and the plan hash; write nothing')
    parser.add_argument('--confirm-plan', metavar='HASH',
                        help='the plan hash the dry run printed (required to write)')
    parser.add_argument('--include-field', action='append', default=[], metavar='UUID',
                        help='also remove this field, which the dry run lists as ambiguous')
    parser.add_argument('--refit-walked', action='store_true',
                        help='restore the walked rectangle of fields that tracks moved')
    options = parser.parse_args(arguments)

    if not options.dry_run and not options.confirm_plan:
        parser.error('a real run needs --confirm-plan <hash> from a --dry-run with the same flags')
    try:
        with _no_index_builds((CommunityField, Match)):
            plan = plan_track_field_removal(options.include_field, options.refit_walked)
    except UnknownFieldError as error:
        parser.error(f'{error}; nothing was written')

    # The same table for the dry run and, for the record, before the real run writes.
    if options.dry_run:
        print('DRY RUN: nothing was written (no documents, no indexes); '
              'a real run makes these changes.')
    _print_plan(plan)
    if options.dry_run:
        return
    if not hmac.compare_digest(plan_hash(plan), options.confirm_plan):
        parser.exit(2, 'plan hash differs from --confirm-plan: the data or the flags changed '
                       'since the dry run; nothing was written\n')
    from match_tracks import app
    with app.app_context():
        apply_track_field_removal(plan)
    print('applied')


if __name__ == '__main__':
    # Importing the package (above) initialized the mongoengine connection from config.
    main()
