"""Idempotent V3 data migration (captain-led teams).

Required before the V3 build serves, and safe to re-run. It (a) creates
``device_teams`` rows for legacy default-team players of teams that have no
rows at all (only ever tagged by uploads; on a team joined through the API a
default team without a row is a device that left), (b) stamps
``member_id``/``role``/``current_code`` across the whole dataset and gives the
captain each team whose owner has no active
membership, (c) moves legacy teams to captain approval, and (d) clears default
teams (``Player.team_code``) left with no membership row, so membership is the
``device_teams`` row alone.

Membership is the row alone in the V3 build, so until this runs a device
linked to a team only by ``Player.team_code`` gets ``403 not_a_member`` and its
uploads are stored untagged, which this does not undo. Step (d) removes data
that only the pre-deploy backup restores. Run it with the old (pre-V3) build
stopped: its models reject these fields.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_v3 [--dry-run] [--skip-first-run-backfill]

``--dry-run`` prints every change, per team, with the rule (a) applied, and
writes nothing: no documents and no indexes.
``--skip-first-run-backfill`` skips (a); see ``run_v3_migration``.

The output never prints a team's code: ``Team.code`` is the primary key (so
the Mongo ``_id`` is the code too) and, for a legacy team, it is the join code
itself. A team is printed as ``'<name>' [<hash>]`` (the name as a Python
literal) and a device as ``device <hash>``, where ``<hash>`` is the first 8 hex
digits of an HMAC-SHA-256 of the code or device id keyed with ``MONGO_URL``
(see ``label_key``): stable across runs, so a dry run and the real run can be
compared line by line.
"""

import argparse
import hashlib
import hmac
import os
import sys
import uuid as uuid_module
from collections import Counter, defaultdict, namedtuple
from contextlib import contextmanager
from datetime import datetime

from mongoengine import NotUniqueError

from match_tracks.models import DeviceTeamMembership, Match, Player, Team

# An active membership row, existing or planned. first_match_uuid is set only
# on planned (backfilled) rows and breaks joined_at ties in the election.
Member = namedtuple('Member', 'device_id joined_at role first_match_uuid')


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


def short_hash(value):
    """First 8 hex digits of HMAC-SHA-256(label_key(), value) (unkeyed SHA-256 without a key)."""
    key = label_key()
    if key is None:
        return hashlib.sha256(value.encode()).hexdigest()[:8]
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:8]


def team_label(team_code, team_name):
    """How the output names a team: never by its code (see the module docstring).

    The name is printed with ``repr`` so newlines or escape sequences in a
    user-chosen name cannot forge output lines or reach the terminal raw.
    """
    return f'{team_name or ""!r} [{short_hash(team_code)}]'


def _first_tagged_match(device_id, team_code):
    """The device's first match tagged to the team (earliest recorded_at, then uuid)."""
    matches = Match.objects(device_id=device_id, team_code=team_code).only(
        'uuid', 'recorded_at', 'created_at')
    return (matches.filter(recorded_at__ne=None).order_by('recorded_at', 'uuid').first()
            or matches.order_by('uuid').first())


def _backfill_rule(team, team_row_count, skip_first_run_backfill):
    """(backfill?, reason) for a device whose default team is `team` but has no row.

    Under PR #14 joining (``POST /devices/<id>/teams``) adds a row, leaving
    deletes it and keeps ``Player.team_code``, and an upload with the shared
    admin key sets ``Player.team_code`` without adding one. So a team with any
    row was used through joins, and a default team there without a row is a
    device that left; a team with no row at all was only ever tagged by
    uploads, and its default-team players are its members.
    """
    if skip_first_run_backfill:
        return False, 'backfill skipped (--skip-first-run-backfill): default-team links cleared'
    if team is None:
        return False, 'no team row: default-team links cleared'
    if team.join_policy is not None:
        return False, 'already migrated: a default team without a row is a device that left'
    if team_row_count:
        return False, (f'team has {team_row_count} membership row(s), so it was joined '
                       'through the API: a default team without a row is a device that left')
    return True, 'team has no membership rows (upload-tagged only): default-team players join'


def _election_order(member):
    return (member.joined_at or datetime.min, member.first_match_uuid or '')


def plan_v3_migration(skip_first_run_backfill=False):
    """Every change ``run_v3_migration`` makes, computed without writing.

    ``teams`` maps each team code with a change to: ``label``; ``new_rows``
    (Members to create); ``captain`` (device to elect, or None);
    ``owner_change`` ((departed owner, new owner or None), or None);
    ``legacy_members`` (devices recorded when it moves to approval, or None);
    ``stale_default_devices`` (whose ``Player.team_code`` is cleared).
    """
    now = datetime.utcnow()
    teams = {team.code: team for team in Team.objects.only(
        'code', 'name', 'owner_device_id', 'join_policy', 'legacy_member_device_ids',
        'current_code')}
    existing_pairs = set()
    rows_per_team = Counter()
    active = defaultdict(list)
    for row in DeviceTeamMembership.objects.only(
            'device_id', 'team_code', 'joined_at', 'role', 'removed_at'):
        existing_pairs.add((row.device_id, row.team_code))
        rows_per_team[row.team_code] += 1
        if row.removed_at is None:
            active[row.team_code].append(Member(row.device_id, row.joined_at, row.role, None))

    # (a) A default team (Player.team_code, last set by a tagged upload) with no
    # row is decided from the team's own state: see _backfill_rule. joined_at
    # is the device's first tagged match, so the lazy election agrees with this one.
    new_rows = defaultdict(list)
    stale_default_devices = defaultdict(list)
    backfill_rules = {}
    for player in Player.objects(team_code__ne=None).only('device_id', 'team_code'):
        team_code = player.team_code
        if (player.device_id, team_code) in existing_pairs:
            continue
        team = teams.get(team_code)
        backfill, backfill_rules[team_code] = _backfill_rule(
            team, rows_per_team[team_code], skip_first_run_backfill)
        if not backfill:
            stale_default_devices[team_code].append(player.device_id)  # (d)
            continue
        first_match = _first_tagged_match(player.device_id, team_code)
        joined_at = (first_match and (first_match.recorded_at or first_match.created_at)) or now
        new_rows[team_code].append(Member(player.device_id, joined_at, 'player',
                                          first_match.uuid if first_match else None))

    team_plans = {}
    for team_code in set(teams) | set(active) | set(new_rows) | set(stale_default_devices):
        team = teams.get(team_code)
        owner = team.owner_device_id if team is not None else None
        members = active[team_code] + new_rows[team_code]
        member_device_ids = {member.device_id for member in members}
        captains = [member.device_id for member in active[team_code] if member.role == 'captain']
        # (b) Elect only where no captain is active; an owner with an active row
        # is elected over everyone. (Backfilled rows only arise on teams with
        # no rows, so they never compete with an existing member.)
        elected = None
        if members and not captains:
            candidates = [member for member in members if member.device_id == owner] or members
            elected = min(candidates, key=_election_order).device_id
        owner_change = None
        if owner is not None and owner not in member_device_ids:
            owner_change = (owner, captains[0] if captains else elected)
        legacy_members = (sorted(member_device_ids)
                          if team is not None and team.join_policy is None else None)
        team_plan = {
            'label': team_label(team_code, team.name if team is not None else None),
            'backfill_rule': backfill_rules.get(team_code),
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
    # exist). E.g. a team every joined member left; with
    # --skip-first-run-backfill also one whose members were all players.
    legacy_teams_without_members = sorted(
        team_label(team_code, team.name) for team_code, team in teams.items()
        if not active[team_code] and not new_rows[team_code]
        and (team.join_policy is None
             or (team.join_policy == 'approval' and team.legacy_member_device_ids == [])))
    return {
        'current_code_backfills': sorted(
            team_code for team_code, team in teams.items() if team.current_code is None),
        'member_ids_to_stamp': DeviceTeamMembership.objects(member_id=None).count(),
        'teams': team_plans,
        'legacy_teams_without_members': legacy_teams_without_members,
    }


def _stamp_member_ids():
    for row in DeviceTeamMembership.objects(member_id=None):
        row.member_id = str(uuid_module.uuid4())
        try:
            row.save()
        except NotUniqueError:
            row.member_id = str(uuid_module.uuid4())
            row.save()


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
    _stamp_member_ids()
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
def _no_index_builds():
    """Read the four collections without mongoengine building the new indexes.

    mongoengine runs ``ensure_indexes`` the first time a class touches its
    collection; turning ``auto_create_index`` off for the dry run keeps it to
    reads. A collection first opened here is forgotten afterwards, so a later
    real run in the same process still builds its indexes.
    """
    models = (Team, DeviceTeamMembership, Player, Match)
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


def run_v3_migration(skip_first_run_backfill=False, dry_run=False):
    """Plan every step and, unless ``dry_run``, apply it; returns a summary. Idempotent.

    ``skip_first_run_backfill`` is the stricter cut: default-team players get no
    membership row, so step (d) clears their ``Player.team_code`` and they must
    join again (through captain approval).
    """
    if dry_run:
        with _no_index_builds():
            plan = plan_v3_migration(skip_first_run_backfill)
    else:
        plan = plan_v3_migration(skip_first_run_backfill)
        apply_v3_migration(plan)
    team_plans = plan['teams']
    created_per_team = {team_code: len(team_plan['new_rows'])
                        for team_code, team_plan in team_plans.items() if team_plan['new_rows']}
    return {
        'teams': team_plans,
        'current_code_backfilled': len(plan['current_code_backfills']),
        'memberships_created_from_players': sum(created_per_team.values()),
        'memberships_created_per_team': created_per_team,
        'member_ids_stamped': plan['member_ids_to_stamp'],
        'captains_elected': sum(1 for team_plan in team_plans.values() if team_plan['captain']),
        'owners_handed_to_captain': sum(
            1 for team_plan in team_plans.values() if team_plan['owner_change']),
        'legacy_teams_moved_to_approval': sum(
            1 for team_plan in team_plans.values() if team_plan['legacy_members'] is not None),
        'stale_default_teams_cleared': sum(
            len(team_plan['stale_default_devices']) for team_plan in team_plans.values()),
        'legacy_teams_without_members': plan['legacy_teams_without_members'],
    }


def _describe(team_plan):
    """One line per change to a team; devices by hash only."""
    if team_plan['backfill_rule']:
        yield f"default-team rule: {team_plan['backfill_rule']}"
    for member in team_plan['new_rows']:
        source = 'first tagged match' if member.first_match_uuid else 'no tagged match: now'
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


def main(arguments=None):
    parser = argparse.ArgumentParser(description='Idempotent V3 data migration.')
    parser.add_argument('--skip-first-run-backfill', action='store_true',
                        help='do not turn default-team players into members (stricter cut)')
    parser.add_argument('--dry-run', action='store_true',
                        help='print every change per team and write nothing')
    options = parser.parse_args(arguments)

    summary = run_v3_migration(skip_first_run_backfill=options.skip_first_run_backfill,
                               dry_run=options.dry_run)
    team_plans = summary.pop('teams')
    summary.pop('memberships_created_per_team')  # keyed by code; the team lines say it
    if options.dry_run:
        print('DRY RUN: nothing was written (no documents, no indexes); '
              'a real run makes these changes.')
    if not label_key():
        print('warning: MONGO_URL has no password, so the team and device hashes are '
              'unkeyed; keep this output on the operator terminal', file=sys.stderr)
    for team_plan in sorted(team_plans.values(), key=lambda team_plan: team_plan['label']):
        print(f"team {team_plan['label']}:")
        for line in _describe(team_plan):
            print(f'  {line}')
    summary['legacy_teams_without_members'] = (
        ', '.join(summary['legacy_teams_without_members']) or 'none')
    for key, value in summary.items():
        print(f'{key}: {value}')


if __name__ == '__main__':
    # Importing the package initializes the mongoengine connection from config.
    import match_tracks  # noqa: F401

    main()
