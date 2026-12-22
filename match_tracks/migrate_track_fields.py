"""Idempotent migration: remove from community fields what only match tracks gave them.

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

Walked fields stay, but tracks also moved the rectangle of some, raised their
counts and added the players' devices to ``contributing_device_ids``, so
``/fields/nearby`` shows the walked outline to everyone. ``--restore-walked``
undoes that where exactly one outline was ever uploaded and the data shows by
whom (``_uploads``): the row becomes what that walk alone would have stored.
A walked field is removed, however many outlines were uploaded, when all its
uploaders erased their data (``_all_erased``), as erasure now does. A missing
contributor alone doesn't prove that: two merges at the same moment could each
write the whole list, and the later one dropped the other's device. Such a
walker is put back when the field is restored. Every other walked field is left
as is, and listed with the reason unless its one uploader is its only contributor.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_track_fields --dry-run [FLAGS]
    dokku run match-tracks python -m match_tracks.migrate_track_fields --confirm-plan <hash> [FLAGS]

FLAGS: ``--include-field <uuid>`` (repeatable) and ``--restore-walked``.
``--dry-run`` prints every change, also those a flag would add, and a plan hash,
and writes nothing (no documents, no indexes). The real run needs that hash and
the same flags: it recomputes the plan, prints the same table and applies it
only if the hash matches; otherwise it exits 2 and writes nothing. The output
names fields by uuid and never prints coordinates, device ids or names.
"""

import argparse
import hashlib
import hmac
import json
from collections import defaultdict
from datetime import timedelta

from match_tracks import geometry, seeding
from match_tracks.field_service import CONFIDENCE_BASE_TRAINED
from match_tracks.migrate_v3 import _keyed_digest, _no_index_builds
from match_tracks.models import CommunityField, Device, Match

TRACK_FIELD_SOURCES = ('inferred', 'community')

# Differences below this (meters, degrees) are floating-point noise, not a moved rectangle.
RECTANGLE_TOLERANCE = 0.01

# A track-created field and its match were stored by one request, field first.
CREATING_MATCH_WINDOW = timedelta(seconds=60)

SEVERAL_UPLOADERS = 'two or more of its contributors uploaded it, so it is shared by design'
SEVERAL_OUTLINES = 'several outlines were uploaded, so there is no single walk to restore'
NO_UPLOADER = 'no first uploader is recorded, as for an imagery pitch'
UNPROVEN = 'the data does not show whose outline it is'


class UnknownFieldError(ValueError):
    """``--include-field`` names a uuid that is not an ambiguous field."""


def _observed_only_by_tracks(row):
    """True for a canonical row nobody uploaded an outline for (raw document)."""
    return not (row.get('merged_into') or row.get('has_trained_observation')
                or row.get('outline') or row.get('seeded'))


def _ambiguity(row, stubs):
    """Why a track-only row may be more than that, or None when it is certain."""
    if row.get('seeded_origin'):
        return 'imagery pitch that tracks confirmed'
    if not row.get('device_id'):
        return 'no creating device: probably an imagery pitch that tracks confirmed'
    if stubs:
        return 'alias stubs point at it: a device may have uploaded its outline'
    if row.get('source') not in TRACK_FIELD_SOURCES or (row.get('observation_count') or 0) < 1:
        return 'source or observation count that the track code never wrote'
    return None


class _UploadRecords:
    """The copy of every uploaded field that earlier builds kept in ``Device.fields``.

    ``POST /devices/<id>/fields/`` appended each new upload there before storing
    the community field, so a field uuid found there was uploaded, and one
    minted for a track is not there.
    """

    def __init__(self):
        self.uploaded_uuids = set()
        self._records = defaultdict(list)
        self._uploads_by_outline = defaultdict(list)
        # Not cached: of each outline only a digest is kept.
        for device in Device.objects.only('vendor_identifier', 'fields').no_cache().as_pymongo():
            device_id = (device.get('vendor_identifier') or '').lower()
            embedded_fields = device.get('fields') or []
            self._records[device_id].append(
                (device['_id'], all(embedded.get('uuid') for embedded in embedded_fields)))
            for embedded in embedded_fields:
                if embedded.get('uuid'):
                    uuid = embedded['uuid'].lower()
                    self.uploaded_uuids.add(uuid)
                    outline = (embedded.get('track') or {}).get('coordinates')
                    self._uploads_by_outline[self._digest(outline)].append(
                        {'_id': uuid, 'device_id': device_id})

    @staticmethod
    def _digest(outline):
        return hashlib.sha256(json.dumps(outline).encode()).digest()

    def uploads_of(self, outline):
        """The recorded uploads of exactly this outline, as ``{'_id', 'device_id'}``."""
        return self._uploads_by_outline.get(self._digest(outline), [])

    def absence_is_proof(self, device_id, created_at):
        """True when a field the device uploaded at ``created_at`` would be listed.

        Not when its record is missing or newer than the field (erasure deletes
        it), or holds an entry without a uuid (the first builds stored none).
        """
        records = self._records.get(device_id)
        return bool(records and created_at) and all(
            has_every_uuid and record_id.generation_time.replace(tzinfo=None) <= created_at
            for record_id, has_every_uuid in records)

    def never_erased(self, upload):
        """True when the uploader of this row (a field or an alias stub) has not
        erased its data: erasure deletes the device's record, so the record
        still lists the upload or is at least older than it."""
        return upload['_id'] in self.uploaded_uuids or any(
            upload.get('created_at')
            and record_id.generation_time.replace(tzinfo=None) <= upload['created_at']
            for record_id, _ in self._records.get(upload.get('device_id'), []))


def _uploads(row, stubs, matches, upload_records):
    """``(uploads, proven)`` of a walked field: the rows that stand for its
    uploaded outlines, and whether it is proven that they are exactly those.

    Every upload that merged left an alias stub, unless the server stopped
    between the two writes. Without stubs the field's own row is the one upload,
    if no other device's record holds the stored outline. With stubs, the row
    was created either by a first upload or by a match track. It was a track when
    the creating device's upload record lacks the uuid, that record would have
    it, and the device's match from the same moment is there. Unproven, the row
    may be an upload too.
    """
    creator, created_at = row.get('device_id'), row.get('created_at')
    if row.get('seeded_origin'):
        return [], False
    if not creator:
        return stubs, False
    uploaded = row['_id'] in upload_records.uploaded_uuids
    provably_not_uploaded = not uploaded and upload_records.absence_is_proof(creator, created_at)
    if not stubs:
        others = [] if uploaded else [upload for upload in upload_records.uploads_of(row['outline'])
                                      if upload['device_id'] != creator]
        return [row, *others], not provably_not_uploaded and not others
    if provably_not_uploaded and any(
            match['device_id'] == creator and match.get('created_at')
            and timedelta(0) <= match['created_at'] - created_at <= CREATING_MATCH_WINDOW
            for match in matches):
        return stubs, True
    return [row, *stubs], uploaded


def _all_erased(contributors, uploads, upload_records):
    """True when every device that uploaded an outline erased its data."""
    if not contributors:
        # Not from a racing merge, which lists at least its own device. Either
        # everyone erased their data, or an interrupted run emptied the list, so
        # only a recorded upload speaks against it.
        return not any(upload['_id'] in upload_records.uploaded_uuids for upload in uploads)
    return bool(uploads) and not any(
        upload.get('device_id') in contributors or upload_records.never_erased(upload)
        for upload in uploads)


def _reason_left_as_is(row, contributors, uploads, proven):
    """Why a walked field stays as it is, or None when only its uploader sees it."""
    uploaders = {upload.get('device_id') for upload in uploads
                 if proven or upload is not row}
    if len(uploaders.intersection(contributors)) > 1:
        return SEVERAL_UPLOADERS
    if len(contributors) == 1 and uploaders.issuperset(contributors):
        return None
    if not row.get('device_id') or row.get('seeded_origin'):
        return NO_UPLOADER
    return SEVERAL_OUTLINES if proven and len(uploads) > 1 else UNPROVEN


def _restored_values(row, walker):
    """What the walk alone would have stored, or None when the row already has it."""
    walked = geometry.fit_rect_to_coordinates(row['outline'])
    values = {'contributing_device_ids': [walker], 'source': 'trained', 'observation_count': 1,
              'confidence': CONFIDENCE_BASE_TRAINED, 'rect_center_lat': walked.center_lat,
              'rect_center_lon': walked.center_lon, 'rect_length_m': walked.length_m,
              'rect_width_m': walked.width_m, 'rect_heading_deg': walked.heading_deg}
    unmoved = (
        _shift_m(row, values) < RECTANGLE_TOLERANCE
        and abs(row['rect_length_m'] - walked.length_m) < RECTANGLE_TOLERANCE
        and abs(row['rect_width_m'] - walked.width_m) < RECTANGLE_TOLERANCE
        and geometry.headings_equivalent(row['rect_heading_deg'], walked.heading_deg,
                                         RECTANGLE_TOLERANCE))
    if unmoved and all(row.get(key) == value for key, value in values.items()
                       if not key.startswith('rect_')):
        return None
    return values


def _shift_m(row, values):
    return geometry.haversine_distance_m(row['rect_center_lat'], row['rect_center_lon'],
                                         values['rect_center_lat'], values['rect_center_lon'])


def plan_track_field_removal(included_fields=(), restore_walked=False):
    """Every change ``apply_track_field_removal`` makes, computed without writing.

    ``removals``, ``kept_ambiguous`` and ``erased_walks`` (walked fields whose
    uploaders erased their data) hold one dict per field: ``row`` (the raw
    document), ``ambiguity``, ``alias_uuids`` and ``match_uuids``. ``restores``
    holds ``(row, values to set)`` pairs. ``erased_walks`` and ``restores`` are
    written only when ``restore_walked``. ``left_as_is`` holds ``(row, reason)``
    for the other walked fields, except those only their one uploader sees.
    ``UnknownFieldError`` if a uuid in ``included_fields`` is not a field to remove.
    """
    # Raw documents: loading the model would hide which keys a row lacks.
    rows = list(CommunityField.objects.order_by('uuid').as_pymongo())
    stubs_by_target = defaultdict(list)
    for row in rows:
        if row.get('merged_into'):
            stubs_by_target[row['merged_into']].append(row)
    matches_by_field = defaultdict(list)
    for match in Match.objects(field_uuid__ne=None).order_by('uuid').only(
            'field_uuid', 'device_id', 'created_at').as_pymongo():
        matches_by_field[match['field_uuid']].append(match)
    upload_records = _UploadRecords()

    included_fields = set(included_fields)
    removals, kept_ambiguous, erased_walks, restores, left_as_is = [], [], [], [], []
    for row in rows:
        stubs = stubs_by_target[row['_id']]
        matches = [match for field_uuid in [row['_id'], *(stub['_id'] for stub in stubs)]
                   for match in matches_by_field[field_uuid]]
        candidate = {'row': row, 'ambiguity': None, 'alias_uuids': [stub['_id'] for stub in stubs],
                     'match_uuids': [match['_id'] for match in matches]}
        if _observed_only_by_tracks(row):
            candidate['ambiguity'] = _ambiguity(row, stubs)
            removed = candidate['ambiguity'] is None or row['_id'] in included_fields
            (removals if removed else kept_ambiguous).append(candidate)
        elif (row.get('has_trained_observation') and row.get('outline')
              and not row.get('merged_into')):
            if not stubs and row.get('trained_observation_count') is not None:
                continue  # walked under the new build: tracks never touched it
            contributors = row.get('contributing_device_ids') or []
            uploads, proven = _uploads(row, stubs, matches, upload_records)
            if _all_erased(contributors, uploads, upload_records):
                erased_walks.append(candidate)
            elif proven and len(uploads) == 1 and uploads[0].get('device_id') and (
                    not stubs or {key: uploads[0][key] for key in ('_id', 'device_id')}
                    in upload_records.uploads_of(row['outline'])):
                values = _restored_values(row, uploads[0]['device_id'])
                if values:
                    restores.append((row, values))
            else:
                reason = _reason_left_as_is(row, contributors, uploads, proven)
                if reason:
                    left_as_is.append((row, reason))

    # A field already certain is accepted: an interrupted run may have removed
    # the stubs that made it ambiguous.
    unknown_fields = included_fields - {removal['row']['_id'] for removal in removals}
    if unknown_fields:
        raise UnknownFieldError(
            f'--include-field matches no ambiguous field: {sorted(unknown_fields)}')
    return {
        'included_fields': sorted(included_fields),
        'removals': removals,
        'kept_ambiguous': kept_ambiguous,
        'restore_walked': bool(restore_walked),
        'erased_walks': erased_walks,
        'restores': restores,
        'left_as_is': left_as_is,
    }


def plan_hash(plan):
    """HMAC-SHA-256 (keyed as in ``migrate_v3``) over everything the plan lists and the flags."""
    def listed(candidates):
        return [[candidate['row']['_id'], candidate['ambiguity'], candidate['alias_uuids'],
                 candidate['match_uuids']] for candidate in candidates]

    contents = {
        'included_fields': plan['included_fields'],
        'removals': listed(plan['removals']),
        'kept_ambiguous': listed(plan['kept_ambiguous']),
        'restore_walked': plan['restore_walked'],
        'erased_walks': listed(plan['erased_walks']),
        'restores': [[row['_id'], values] for row, values in plan['restores']],
        'left_as_is': [[row['_id'], reason] for row, reason in plan['left_as_is']],
    }
    return _keyed_digest(json.dumps(contents, sort_keys=True, separators=(',', ':')).encode())


def _planned_removals(plan):
    return plan['removals'] + (plan['erased_walks'] if plan['restore_walked'] else [])


def apply_track_field_removal(plan):
    """Make the changes the plan lists. Needs an app context (imagery cache path).

    A new dry run after an interruption at any point finds what is left to do:
    the field rows go last, and emptying the contributor lists first marks the
    erased walks for good. Without it the matches and stubs removed next would
    take along the proof that a track created the field. The other removals
    need no such proof, and each restore is one write.
    """
    if plan['restore_walked']:
        CommunityField.objects(uuid__in=[walk['row']['_id'] for walk in plan['erased_walks']]
                               ).update(set__contributing_device_ids=[])
        for row, values in plan['restores']:
            CommunityField.objects(uuid=row['_id']).update_one(
                **{f'set__{key}': value for key, value in values.items()})
    removals = _planned_removals(plan)
    field_uuids = [removal['row']['_id'] for removal in removals]
    alias_uuids = [alias_uuid for removal in removals for alias_uuid in removal['alias_uuids']]
    Match.objects(uuid__in=[match_uuid for removal in removals
                            for match_uuid in removal['match_uuids']]).update(set__field_uuid=None)
    seeding.delete_cached_imagery(field_uuids + alias_uuids)
    CommunityField.objects(uuid__in=alias_uuids).delete()
    CommunityField.objects(uuid__in=field_uuids).delete()


def _size(length_m, width_m):
    """A rounded size class: no output identifies a place."""
    return f'about {round(length_m, -1):.0f}x{round(width_m, -1):.0f} m'


def _describe(row):
    return (f"field {row['_id']!r}: source {row.get('source')!r}, "
            f"{_size(row.get('rect_length_m') or 0, row.get('rect_width_m') or 0)}, "
            f"{row.get('observation_count') or 0} observation(s), "
            f"{len(row.get('contributing_device_ids') or [])} contributing device(s)")


def _print_plan(plan):
    restore = plan['restore_walked']
    for heading, candidates in (
            ('remove', plan['removals']),
            ('AMBIGUOUS, kept', plan['kept_ambiguous']),
            ('walked by a device that erased its data; '
             + ('remove' if restore else 'kept (--restore-walked removes it)'),
             plan['erased_walks'])):
        for candidate in candidates:
            reason = f": {candidate['ambiguity']}" if candidate['ambiguity'] else ''
            print(f"{_describe(candidate['row'])}, {len(candidate['match_uuids'])} linked "
                  f"match(es), {len(candidate['alias_uuids'])} alias stub(s); {heading}{reason}")
    for row, values in plan['restores']:
        only_played = len(set(row['contributing_device_ids'])
                          - set(values['contributing_device_ids']))
        print(f"{_describe(row)}; walked once, {only_played} other device(s) only played there, "
              f"walked rectangle is {_shift_m(row, values):.1f} m away, "
              f"{_size(values['rect_length_m'], values['rect_width_m'])}; "
              + ('restore' if restore else 'kept as is (--restore-walked restores it)'))
    for row, reason in plan['left_as_is']:
        print(f'{_describe(row)}; walked, left as is: {reason}')

    removals = _planned_removals(plan)
    left_as_is_reasons = [reason for _, reason in plan['left_as_is']]
    for key, value in {
        'track_inferred_fields_removed': len(plan['removals']),
        'ambiguous_fields_kept': len(plan['kept_ambiguous']),
        'alias_stubs_removed': sum(len(removal['alias_uuids']) for removal in removals),
        'matches_unlinked': sum(len(removal['match_uuids']) for removal in removals),
        'walked_fields_restored': len(plan['restores']) if restore else 0,
        'walked_fields_restorable': len(plan['restores']),
        'walked_fields_restorable_and_shared_only_through_tracks': sum(
            len(set(row['contributing_device_ids'])) > 1 for row, _ in plan['restores']),
        'erased_walkers_fields_removed': len(plan['erased_walks']) if restore else 0,
        'erased_walkers_fields_removable': len(plan['erased_walks']),
        'walked_fields_shared_by_several_uploaders': left_as_is_reasons.count(SEVERAL_UPLOADERS),
        'walked_fields_left_as_is_for_other_reasons':
            len(left_as_is_reasons) - left_as_is_reasons.count(SEVERAL_UPLOADERS),
        'plan_hash': plan_hash(plan),
    }.items():
        print(f'{key}: {value}')


def main(arguments=None):
    parser = argparse.ArgumentParser(
        description='Remove from community fields what only match tracks gave them.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print every change and the plan hash; write nothing')
    parser.add_argument('--confirm-plan', metavar='HASH',
                        help='the plan hash the dry run printed (required to write)')
    parser.add_argument('--include-field', action='append', default=[], metavar='UUID',
                        help='also remove this field, which the dry run lists as ambiguous')
    parser.add_argument('--restore-walked', action='store_true',
                        help='give fields walked once back to their walker, as walked; remove '
                             'those whose walker erased their data')
    options = parser.parse_args(arguments)

    if not options.dry_run and not options.confirm_plan:
        parser.error('a real run needs --confirm-plan <hash> from a --dry-run with the same flags')
    try:
        with _no_index_builds((CommunityField, Device, Match)):
            plan = plan_track_field_removal(options.include_field, options.restore_walked)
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
