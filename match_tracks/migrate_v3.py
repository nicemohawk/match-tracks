"""Idempotent V3 data migration (captain-led teams).

Required before the V3 build serves, and safe to re-run. It (a) creates
``device_teams`` rows for legacy default-team players (``Player.team_code``
with no row), except devices and teams the operator excludes, (b) stamps
``member_id`` and ``current_code`` where missing, elects a captain where no
captain is active (a row without ``role`` reads as ``player``) and gives the
captain each team whose owner has no active membership, (c) moves legacy teams
to captain approval, and (d) clears default teams left with no membership row,
so membership is the ``device_teams`` row alone.

(a) restores exactly the access PR #14 grants through its ``Player.team_code``
fallback, so it widens nothing. No rule in the data tells a device that left a
team under PR #14 (leave deleted the row and kept ``Player.team_code``) from
one that only ever uploaded to it (the shared admin key sets
``Player.team_code`` without a row), so the dry run prints the evidence per
device and the operator excludes leavers by label.

Membership is the row alone in the V3 build, so until this runs a device
linked to a team only by ``Player.team_code`` gets ``403 not_a_member`` and its
uploads are stored untagged, which this does not undo. Step (d) removes data
that only the pre-deploy backup restores. Run it with the old (pre-V3) build
stopped: its models reject these fields.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_v3 --dry-run [FLAGS]
    dokku run match-tracks python -m match_tracks.migrate_v3 --confirm-plan <hash> [FLAGS]

FLAGS: ``--exclude-device <hash>`` and ``--exclude-team-backfill <hash>``
(repeatable; the hashes the dry run prints) and ``--skip-first-run-backfill``
(skip (a) everywhere). ``--dry-run`` prints every change per team, the evidence
for each backfill candidate, every team's captain after the run, the devices
with no secret that hold a captaincy, ownership or subscription, and a plan
hash, and writes nothing (no documents, no indexes). The real run needs
``--confirm-plan`` with that hash and the same FLAGS: it recomputes the plan,
prints the same table and writes nothing unless the hash matches, which proves
that no planned write changed since the review.
``--find-team <hash>`` prints one team's name and code and does nothing else.

The output never prints a team's code (``--find-team`` aside): ``Team.code`` is
the primary key (so the Mongo ``_id`` is the code too) and, for a legacy team,
it is the join code itself. A team is printed as ``'<name>' [<hash>]`` (the
name as a Python literal) and a device as ``device <hash>``, where ``<hash>`` is
the first 8 hex digits of an HMAC-SHA-256 of the code or device id keyed with
``MONGO_URL`` (see ``label_key``): stable across runs, so a dry run and the
real run can be compared line by line.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import uuid as uuid_module
from collections import defaultdict, namedtuple
from contextlib import contextmanager
from datetime import datetime

from bson import ObjectId
from mongoengine import NotUniqueError

from match_tracks.legacy_registration import DEVICE_ID_FIELDS, unregistered_holdings
from match_tracks.models import (DeviceSecret, DeviceTeamMembership, Entitlement, Match,
                                 Player, Team)
from match_tracks.privacy import player_display_name

# An active membership row, existing or planned. first_match_uuid is set only
# on planned (backfilled) rows and breaks joined_at ties in the election.
Member = namedtuple('Member', 'device_id joined_at role first_match_uuid')

# joined_at for a backfilled device with no tagged match carrying a stored
# time: a fixed date (this migration's), so the plan hash is reproducible and
# such a device ranks after every member with a real date in elections.
BACKFILL_JOINED_AT_WITHOUT_MATCH = datetime(2026, 12, 21)

# Rows whose joined_at all fall within this many seconds look like one run of
# scripts/migrate_v2.py (dry-run evidence only).
MIGRATE_V2_BURST_SECONDS = 10


class UnknownLabelError(ValueError):
    """An exclusion names a hash that matches no backfill candidate or team."""


def label_key():
    """The HMAC key for the output's hashes: ``MONGO_URL``, if it has a password.

    It is set in every ``dokku run`` container and the same for a dry run and
    the real run, and whoever holds it can read the codes from the database
    anyway, so keying with it hides the codes from everyone else (a short,
    client-chosen legacy code is otherwise easy to brute-force from an
    unkeyed hash). None, meaning unkeyed, when the URL has no password.
    """
    url = os.environ.get('MONGO_URL') or ''
    credentials = url.split('://', 1)[-1].split('/', 1)[0].rpartition('@')[0]
    return url.encode() if ':' in credentials else None


def _keyed_digest(data):
    key = label_key()
    if key is None:
        return hashlib.sha256(data).hexdigest()
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def short_hash(value):
    """First 8 hex digits of HMAC-SHA-256(label_key(), value) (unkeyed SHA-256 without a key)."""
    return _keyed_digest(value.encode())[:8]


def team_label(team_code, team_name):
    """How the output names a team: never by its code (see the module docstring).

    The name is printed with ``repr`` so newlines or escape sequences in a
    user-chosen name cannot forge output lines or reach the terminal raw.
    """
    return f'{team_name or ""!r} [{short_hash(team_code)}]'


def _first_tagged_match(device_id, team_code):
    """The device's first match tagged to the team (earliest recorded_at, then uuid).

    A raw document (``_id``, and ``recorded_at``/``created_at`` only if
    stored): loading a Match would fill a missing ``created_at`` with
    ``utcnow()``, which would change the plan hash on every run.
    """
    matches = Match.objects(device_id=device_id, team_code=team_code).only(
        'uuid', 'recorded_at', 'created_at').as_pymongo()
    return (matches.filter(recorded_at__ne=None).order_by('recorded_at', 'uuid').first()
            or matches.order_by('uuid').first())


def _planned_joined_at(first_match):
    """A backfilled row's joined_at: deterministic, so the plan hash is reproducible.

    The first tagged match's stored recorded_at, else its stored created_at,
    else ``BACKFILL_JOINED_AT_WITHOUT_MATCH`` (``Player`` stores no creation
    time; its ``updated_at`` changes on every upload).
    """
    if first_match:
        stored = first_match.get('recorded_at') or first_match.get('created_at')
        if stored:
            return stored
    return BACKFILL_JOINED_AT_WITHOUT_MATCH


def _last_tagged_match_at(device_id, team_code):
    last = (Match.objects(device_id=device_id, team_code=team_code, recorded_at__ne=None)
            .order_by('-recorded_at').only('recorded_at').first())
    return last.recorded_at if last else None


def _row_evidence(joined_ats):
    """How a team's existing rows look: count, joined_at range, and a migrate_v2 hint.

    ``scripts/migrate_v2.py`` gave every default-team player a row in one run,
    so its rows share joined_at within seconds. Evidence only: nothing is
    decided from it.
    """
    joined = sorted(joined_at for joined_at in joined_ats if joined_at)
    if not joined:
        return f'existing rows: {len(joined_ats)}'
    text = (f'existing rows: {len(joined_ats)}, joined_at {joined[0]:%Y-%m-%dT%H:%M:%S}'
            f' .. {joined[-1]:%Y-%m-%dT%H:%M:%S}')
    if len(joined) > 1 and (joined[-1] - joined[0]).total_seconds() <= MIGRATE_V2_BURST_SECONDS:
        text += ' (all within seconds: looks like one scripts/migrate_v2.py run)'
    return text


def _election_order(member):
    return (member.joined_at or datetime.min, member.first_match_uuid or '')


def _date(value):
    return f'{value:%Y-%m-%d}' if value else 'none'


def plan_v3_migration(skip_first_run_backfill=False, excluded_devices=(), excluded_teams=()):
    """Every change ``run_v3_migration`` makes, computed without writing.

    ``excluded_devices`` / ``excluded_teams`` are device and team hashes (as
    printed) whose default-team links are cleared rather than backfilled;
    ``UnknownLabelError`` if one matches no backfill candidate / no team.

    ``teams`` maps each team code with a change to: ``label``;
    ``row_evidence``; ``candidates`` (one dict per default-team player without
    a row: evidence and decision); ``new_rows`` (Members to create);
    ``captain`` (device to elect, or None); ``owner_change`` ((departed owner,
    new owner or None), or None); ``legacy_members`` (devices recorded when it
    moves to approval, or None); ``stale_default_devices`` (whose
    ``Player.team_code`` is cleared).
    """
    excluded_devices, excluded_teams = set(excluded_devices), set(excluded_teams)
    teams = {team.code: team for team in Team.objects.only(
        'code', 'name', 'owner_device_id', 'join_policy', 'legacy_member_device_ids',
        'current_code', 'previous_code')}
    unknown_teams = excluded_teams - {short_hash(team_code) for team_code in teams}
    if unknown_teams:
        raise UnknownLabelError(f'--exclude-team-backfill matches no team: {sorted(unknown_teams)}')
    existing_pairs = set()
    joined_ats = defaultdict(list)
    active = defaultdict(list)
    rows_to_stamp = []
    # Raw documents: loading the model would fill a missing joined_at with
    # utcnow(), making elections (and the plan hash) vary between runs.
    for row in DeviceTeamMembership.objects.only(
            'device_id', 'team_code', 'joined_at', 'role', 'removed_at',
            'member_id').as_pymongo():
        device_id, team_code, joined_at = row['device_id'], row['team_code'], row.get('joined_at')
        existing_pairs.add((device_id, team_code))
        joined_ats[team_code].append(joined_at)
        if not row.get('member_id'):
            rows_to_stamp.append(str(row['_id']))
        if row.get('removed_at') is None:
            active[team_code].append(Member(device_id, joined_at, row.get('role', 'player'), None))

    # (a) Every default team without a row is a candidate; joined_at is the
    # device's first tagged match, so the lazy election agrees with this one.
    new_rows = defaultdict(list)
    stale_default_devices = defaultdict(list)
    candidates = defaultdict(list)
    candidate_hashes = set()
    for player in Player.objects(team_code__ne=None).only('device_id', 'team_code'):
        team_code = player.team_code
        if (player.device_id, team_code) in existing_pairs:
            continue
        device_hash = short_hash(player.device_id)
        candidate_hashes.add(device_hash)
        team = teams.get(team_code)
        if team is None:
            decision = 'clear: no team row'
        elif team.join_policy is not None:
            decision = 'clear: team already migrated, so the device left'
        elif skip_first_run_backfill:
            decision = 'clear: --skip-first-run-backfill'
        elif device_hash in excluded_devices:
            decision = 'clear: --exclude-device'
        elif short_hash(team_code) in excluded_teams:
            decision = 'clear: --exclude-team-backfill'
        else:
            decision = 'backfill'
        first_match = _first_tagged_match(player.device_id, team_code)
        candidates[team_code].append({
            'device_id': player.device_id,
            'match_count': Match.objects(device_id=player.device_id, team_code=team_code).count(),
            'first_match_at': first_match.get('recorded_at') if first_match else None,
            'last_match_at': _last_tagged_match_at(player.device_id, team_code),
            'other_device_rows': sum(1 for device_id, code in existing_pairs
                                     if code == team_code and device_id != player.device_id),
            'decision': decision,
        })
        if decision != 'backfill':
            stale_default_devices[team_code].append(player.device_id)  # (d)
            continue
        new_rows[team_code].append(Member(player.device_id, _planned_joined_at(first_match),
                                          'player', first_match['_id'] if first_match else None))
    unknown_devices = excluded_devices - candidate_hashes
    if unknown_devices:
        raise UnknownLabelError(
            f'--exclude-device matches no backfill candidate: {sorted(unknown_devices)}')

    team_plans = {}
    captains_after = {}  # team code -> (device or None, 'elected' | 'existing')
    team_roles = []  # (role, team code, device) as they stand after the run
    for team_code in set(teams) | set(active) | set(new_rows) | set(stale_default_devices):
        team = teams.get(team_code)
        owner = team.owner_device_id if team is not None else None
        members = active[team_code] + new_rows[team_code]
        member_device_ids = {member.device_id for member in members}
        # Several active captains are possible in old data; the earliest is
        # the one ownership passes to, independent of Mongo's natural order.
        captains = [member.device_id for member in sorted(
            active[team_code], key=lambda member: (member.joined_at or datetime.min,
                                                   member.device_id))
            if member.role == 'captain']
        # (b) Elect only where no captain is active; an owner with a row is
        # elected over everyone, so a backfilled row never outranks either.
        elected = None
        if members and not captains:
            candidates_for_captain = [
                member for member in members if member.device_id == owner] or members
            elected = min(candidates_for_captain, key=_election_order).device_id
        owner_change = None
        if owner is not None and owner not in member_device_ids:
            owner_change = (owner, captains[0] if captains else elected)
        captain_after = captains[0] if captains else elected
        captains_after[team_code] = (captain_after, 'existing' if captains else 'elected')
        owner_after = owner_change[1] if owner_change else owner
        team_roles += [(role, team_code, device_id) for role, device_id in (
            ('captain', captain_after), ('owner', owner_after)) if device_id]
        legacy_members = (sorted(member_device_ids)
                          if team is not None and team.join_policy is None else None)
        team_plan = {
            'label': team_label(team_code, team.name if team is not None else None),
            'row_evidence': _row_evidence(joined_ats[team_code]),
            'candidates': sorted(candidates[team_code],
                                 key=lambda candidate: short_hash(candidate['device_id'])),
            'new_rows': sorted(new_rows[team_code], key=_election_order),
            'captain': elected,
            'owner_change': owner_change,
            'legacy_members': legacy_members,
            'stale_default_devices': sorted(stale_default_devices[team_code]),
        }
        if (team_plan['new_rows'] or elected or owner_change or legacy_members is not None
                or team_plan['stale_default_devices']):
            team_plans[team_code] = team_plan

    # A legacy team left with no active member and no original member: nobody
    # can rejoin it without an operator (joins wait for a captain who doesn't
    # exist), e.g. one whose every row-less player was excluded.
    legacy_teams_without_members = sorted(
        team_label(team_code, team.name) for team_code, team in teams.items()
        if not active[team_code] and not new_rows[team_code]
        and (team.join_policy is None
             or (team.join_policy == 'approval' and team.legacy_member_device_ids == [])))
    return {
        'captains_after': captains_after,
        'unregistered_holdings': unregistered_holdings(team_roles),
        'irregular_code_teams': sorted(
            team_label(team_code, team.name) for team_code, team in teams.items()
            if any(re.search('[^A-Z0-9]', code or '')
                   for code in (team_code, team.current_code, team.previous_code))),
        'team_labels': {team_code: team_label(team_code, team.name)
                        for team_code, team in teams.items()},
        'player_names': {player.device_id: player_display_name(player) for player in
                         Player.objects.only('device_id', 'name', 'initials_only')},
        'flags': {'skip_first_run_backfill': bool(skip_first_run_backfill),
                  'excluded_devices': sorted(excluded_devices),
                  'excluded_teams': sorted(excluded_teams)},
        'current_code_backfills': sorted(
            team_code for team_code, team in teams.items() if team.current_code is None),
        'member_ids_to_stamp': sorted(rows_to_stamp),
        'teams': team_plans,
        'legacy_teams_without_members': legacy_teams_without_members,
    }


def plan_hash(plan):
    """HMAC-SHA-256 (same key as the labels) over every planned write and the flags.

    Keyed, so it can't be precomputed and reveals no code; any change in the
    data or the flags between the dry run and the real run changes it.

    An elected captain is a write, so it is covered. An existing captain, the
    players' names, the unregistered devices and the irregular codes are left
    out: the run doesn't write them, and a renamed player must not invalidate a
    reviewed plan.
    """
    writes = {
        'flags': plan['flags'],
        'current_code_backfills': plan['current_code_backfills'],
        'member_ids_to_stamp': plan['member_ids_to_stamp'],
        'teams': {team_code: {
            'new_rows': [[member.device_id, member.joined_at.isoformat(), member.first_match_uuid]
                         for member in team_plan['new_rows']],
            'captain': team_plan['captain'],
            'owner_change': team_plan['owner_change'],
            'legacy_members': team_plan['legacy_members'],
            'stale_default_devices': team_plan['stale_default_devices'],
        } for team_code, team_plan in plan['teams'].items()},
    }
    return _keyed_digest(json.dumps(writes, sort_keys=True, separators=(',', ':')).encode())


def _stamp_member_ids(row_ids):
    """Give exactly the planned rows (by ``_id``) a random member_id."""
    for row_id in row_ids:
        rows = DeviceTeamMembership.objects(id=ObjectId(row_id), member_id=None)
        try:
            rows.update_one(set__member_id=str(uuid_module.uuid4()))
        except NotUniqueError:  # astronomically unlikely uuid clash
            rows.update_one(set__member_id=str(uuid_module.uuid4()))


def apply_v3_migration(plan):
    """Make the changes ``plan_v3_migration`` listed."""
    for team_code in plan['current_code_backfills']:
        Team.objects(code=team_code, current_code=None).update_one(set__current_code=team_code)
    for team_code, team_plan in plan['teams'].items():
        for member in team_plan['new_rows']:
            try:
                DeviceTeamMembership(device_id=member.device_id, team_code=team_code,
                                     joined_at=member.joined_at,
                                     member_id=str(uuid_module.uuid4())).save()
            except NotUniqueError:
                pass
    _stamp_member_ids(plan['member_ids_to_stamp'])
    for team_code, team_plan in plan['teams'].items():
        if team_plan['captain']:
            DeviceTeamMembership.objects(device_id=team_plan['captain'], team_code=team_code,
                                         removed_at=None).update_one(set__role='captain')
        if team_plan['owner_change']:
            departed_owner, new_owner = team_plan['owner_change']
            Team.objects(code=team_code, owner_device_id=departed_owner).update_one(
                set__owner_device_id=new_owner)
        if team_plan['legacy_members'] is not None:
            Team.objects(code=team_code, join_policy=None).update_one(
                set__join_policy='approval',
                set__legacy_member_device_ids=team_plan['legacy_members'])
        for device_id in team_plan['stale_default_devices']:
            Player.objects(device_id=device_id, team_code=team_code).update_one(
                set__team_code=None)


@contextmanager
def _no_index_builds(models=(DeviceSecret, Entitlement,
                             *(model for model, _ in DEVICE_ID_FIELDS))):
    """Read the models' collections without mongoengine building the new indexes.

    mongoengine runs ``ensure_indexes`` the first time a class touches its
    collection; turning ``auto_create_index`` off while planning keeps it to
    reads. A collection first opened here is forgotten afterwards, so a later
    write in the same process still builds its indexes.
    """
    saved = {model: (model._meta.get('auto_create_index', True),
                     getattr(model, '_collection', None)) for model in models}
    for model in models:
        model._meta['auto_create_index'] = False
    try:
        yield
    finally:
        for model, (auto_create_index, collection) in saved.items():
            model._meta['auto_create_index'] = auto_create_index
            if collection is None:
                model._collection = None


def _summary(plan):
    team_plans = plan['teams']
    created_per_team = {team_code: len(team_plan['new_rows'])
                        for team_code, team_plan in team_plans.items() if team_plan['new_rows']}
    return {
        'teams': team_plans,
        'current_code_backfilled': len(plan['current_code_backfills']),
        'memberships_created_from_players': sum(created_per_team.values()),
        'memberships_created_per_team': created_per_team,
        'member_ids_stamped': len(plan['member_ids_to_stamp']),
        'captains_elected': sum(1 for team_plan in team_plans.values() if team_plan['captain']),
        'owners_handed_to_captain': sum(
            1 for team_plan in team_plans.values() if team_plan['owner_change']),
        'legacy_teams_moved_to_approval': sum(
            1 for team_plan in team_plans.values() if team_plan['legacy_members'] is not None),
        'stale_default_teams_cleared': sum(
            len(team_plan['stale_default_devices']) for team_plan in team_plans.values()),
        'legacy_teams_without_members': plan['legacy_teams_without_members'],
        'plan_hash': plan_hash(plan),
    }


def run_v3_migration(skip_first_run_backfill=False, dry_run=False, excluded_devices=(),
                     excluded_teams=()):
    """Plan every step and, unless ``dry_run``, apply it; returns a summary. Idempotent.

    ``skip_first_run_backfill`` is the stricter cut: default-team players get no
    membership row, so step (d) clears their ``Player.team_code`` and they must
    join again (through captain approval). The command line (``main``) also
    requires the dry run's plan hash before it applies anything.
    """
    with _no_index_builds():
        plan = plan_v3_migration(skip_first_run_backfill, excluded_devices, excluded_teams)
    if not dry_run:
        apply_v3_migration(plan)
    return _summary(plan)


def _describe(team_plan):
    """One line per change to a team; devices by hash only."""
    yield team_plan['row_evidence']
    for candidate in team_plan['candidates']:
        yield (f"candidate device {short_hash(candidate['device_id'])}: "
               f"{candidate['match_count']} tagged match(es), first "
               f"{_date(candidate['first_match_at'])}, last {_date(candidate['last_match_at'])}; "
               f"rows from {candidate['other_device_rows']} other device(s) on this team; "
               f"{candidate['decision']}")
    for member in team_plan['new_rows']:
        source = ('first tagged match' if member.joined_at != BACKFILL_JOINED_AT_WITHOUT_MATCH
                  else 'no tagged match with a stored time: fixed date')
        yield (f'create membership: device {short_hash(member.device_id)}, '
               f'joined_at {member.joined_at:%Y-%m-%dT%H:%M:%S} ({source})')
    if team_plan['captain']:
        yield f"elect captain: device {short_hash(team_plan['captain'])}"
    if team_plan['owner_change']:
        departed_owner, new_owner = team_plan['owner_change']
        new = f'device {short_hash(new_owner)}' if new_owner else 'nobody (no active member)'
        yield f'owner: device {short_hash(departed_owner)} -> {new} (owner has no active membership)'
    if team_plan['legacy_members'] is not None:
        yield f"move to captain approval; original members: {len(team_plan['legacy_members'])}"
    for device_id in team_plan['stale_default_devices']:
        yield f'clear stale default team: device {short_hash(device_id)}'


def _describe_review(plan):
    """What to check besides the writes: captains, unregistered devices, irregular codes."""
    def named_device(device_id):
        name = plan['player_names'].get(device_id)
        return f"device {short_hash(device_id)} {repr(name) if name else '(no player name)'}"

    def label(team_code):
        return plan['team_labels'].get(team_code) or team_label(team_code, None)

    yield 'captains after the run:'
    for team_code in sorted(plan['captains_after'], key=label):
        captain, source = plan['captains_after'][team_code]
        yield (f'  {label(team_code)}: {named_device(captain)}, {source}' if captain
               else f'  {label(team_code)}: none (no active member)')
    yield 'devices with no secret that hold a captaincy, ownership or subscription after the run:'
    for device_id, held in plan['unregistered_holdings'].items():
        yield f'  {named_device(device_id)}: ' + ', '.join(
            f"{role} of {label(team_code)}" if team_code else f'{role} (no team)'
            for role, team_code in held)
    if not plan['unregistered_holdings']:
        yield '  none'
    yield 'teams with a code that is not only capital letters and digits:'
    for irregular_code_team in plan['irregular_code_teams'] or ['none']:
        yield f'  {irregular_code_team}'


def find_team(team_hash):
    """Print the name and code of the team(s) whose hash is `team_hash`; reads only."""
    with _no_index_builds():
        found = [team for team in Team.objects.only('code', 'name')
                 if short_hash(team.code) == team_hash]
    for team in found:
        print(f'team {team.name or ""!r} [{team_hash}]: code {team.code!r}')
    return bool(found)


def main(arguments=None):
    parser = argparse.ArgumentParser(description='Idempotent V3 data migration.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print every change per team and the plan hash; write nothing')
    parser.add_argument('--confirm-plan', metavar='HASH',
                        help='the plan hash the dry run printed (required to write)')
    parser.add_argument('--skip-first-run-backfill', action='store_true',
                        help='do not turn default-team players into members (stricter cut)')
    parser.add_argument('--exclude-device', action='append', default=[], metavar='HASH',
                        help="don't backfill this device (hash from the dry run); clear its link")
    parser.add_argument('--exclude-team-backfill', action='append', default=[], metavar='HASH',
                        help="don't backfill this team (hash from the dry run); clear its links")
    parser.add_argument('--find-team', metavar='HASH',
                        help="print that team's name and code, and nothing else")
    options = parser.parse_args(arguments)

    if options.find_team:
        if not find_team(options.find_team):
            parser.exit(1, f'no team has hash {options.find_team}\n')
        return
    if not options.dry_run and not options.confirm_plan:
        parser.error('a real run needs --confirm-plan <hash> from a --dry-run with the same flags')
    if not label_key():
        print('warning: MONGO_URL has no password, so the hashes are unkeyed; '
              'keep this output on the operator terminal', file=sys.stderr)
    try:
        with _no_index_builds():
            plan = plan_v3_migration(options.skip_first_run_backfill, options.exclude_device,
                                     options.exclude_team_backfill)
    except UnknownLabelError as error:
        parser.error(f'{error}; nothing was written')

    # The same table for the dry run and, for the record, before the real run writes.
    summary = _summary(plan)
    team_plans = summary.pop('teams')
    summary.pop('memberships_created_per_team')  # keyed by code; the team lines say it
    if options.dry_run:
        print('DRY RUN: nothing was written (no documents, no indexes); '
              'a real run makes these changes.')
    for team_plan in sorted(team_plans.values(), key=lambda team_plan: team_plan['label']):
        print(f"team {team_plan['label']}:")
        for line in _describe(team_plan):
            print(f'  {line}')
    for line in _describe_review(plan):
        print(line)
    summary['legacy_teams_without_members'] = (
        ', '.join(summary['legacy_teams_without_members']) or 'none')
    for key, value in summary.items():
        print(f'{key}: {value}')
    if options.dry_run:
        return
    if not hmac.compare_digest(summary['plan_hash'], options.confirm_plan):
        parser.exit(2, 'plan hash differs from --confirm-plan: the data or the flags changed '
                       'since the dry run; nothing was written\n')
    apply_v3_migration(plan)
    print('applied')


if __name__ == '__main__':
    # Importing the package initializes the mongoengine connection from config.
    import match_tracks  # noqa: F401

    main()
