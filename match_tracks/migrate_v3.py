"""Idempotent V3 data migration (captain-led teams).

Required before the V3 build serves, and safe to re-run. It (a) creates
``device_teams`` rows for legacy default-team players who uploaded a match
tagged to that team, (b) stamps ``member_id``/``role``/``current_code`` across
the whole dataset and gives the captain each team whose owner has no active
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

``--dry-run`` prints every change, per team, and writes nothing.
``--skip-first-run-backfill`` skips (a); see ``run_v3_migration``.

The output never prints a team's code: ``Team.code`` is the primary key (so
the Mongo ``_id`` is the code too) and, for a legacy team, it is the join code
itself. A team is printed as ``"<name>" [<hash>]`` and a device as
``device <hash>``, where ``<hash>`` is the first 8 hex digits of the SHA-256
of the code or device id: stable across runs, so a dry run and the real run
can be compared line by line.
"""

import argparse
import hashlib
import uuid as uuid_module
from collections import defaultdict, namedtuple
from datetime import datetime

from mongoengine import NotUniqueError

from match_tracks.models import DeviceTeamMembership, Match, Player, Team

# An active membership row, existing or planned. first_match_uuid is set only
# on planned (backfilled) rows and breaks joined_at ties in the election.
Member = namedtuple('Member', 'device_id joined_at role first_match_uuid')


def short_hash(value):
    """First 8 hex digits of SHA-256(value): stable, and does not reveal value."""
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def team_label(team_code, team_name):
    """How the output names a team: never by its code (see the module docstring)."""
    return f'"{team_name or ""}" [{short_hash(team_code)}]'


def _first_tagged_match(device_id, team_code):
    """The device's first match tagged to the team (earliest recorded_at, then uuid)."""
    matches = Match.objects(device_id=device_id, team_code=team_code).only(
        'uuid', 'recorded_at', 'created_at')
    return (matches.filter(recorded_at__ne=None).order_by('recorded_at', 'uuid').first()
            or matches.order_by('uuid').first())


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
    active = defaultdict(list)
    for row in DeviceTeamMembership.objects.only(
            'device_id', 'team_code', 'joined_at', 'role', 'removed_at'):
        existing_pairs.add((row.device_id, row.team_code))
        if row.removed_at is None:
            active[row.team_code].append(Member(row.device_id, row.joined_at, row.role, None))

    # (a) Only on teams not yet migrated: once a team is migrated every member
    # has a row, so a default team with no row there means the device left, and
    # a re-run must not re-admit it. Only devices that uploaded a match tagged to
    # the team qualify (a default team alone may be a pre-deploy leaver's), and
    # joined_at is that first match, so the lazy election agrees with this one.
    new_rows = defaultdict(list)
    stale_default_devices = defaultdict(list)
    for player in Player.objects(team_code__ne=None).only('device_id', 'team_code'):
        team_code = player.team_code
        if (player.device_id, team_code) in existing_pairs:
            continue
        team = teams.get(team_code)
        first_match = None
        if not skip_first_run_backfill and team is not None and team.join_policy is None:
            first_match = _first_tagged_match(player.device_id, team_code)
        if first_match is None:
            stale_default_devices[team_code].append(player.device_id)  # (d)
        else:
            joined_at = first_match.recorded_at or first_match.created_at or now
            new_rows[team_code].append(
                Member(player.device_id, joined_at, 'player', first_match.uuid))

    team_plans = {}
    for team_code in set(teams) | set(active) | set(new_rows) | set(stale_default_devices):
        team = teams.get(team_code)
        owner = team.owner_device_id if team is not None else None
        members = active[team_code] + new_rows[team_code]
        member_device_ids = {member.device_id for member in members}
        captains = [member.device_id for member in active[team_code] if member.role == 'captain']
        # (b) Elect only where no captain is active. An owner with an active row
        # is elected over everyone, so a backfilled row never outranks them.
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
    # exist). With the default backfill this is a team no device uploaded to;
    # with --skip-first-run-backfill also one whose members were all players.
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


def run_v3_migration(skip_first_run_backfill=False, dry_run=False):
    """Plan every step and, unless ``dry_run``, apply it; returns a summary. Idempotent.

    ``skip_first_run_backfill`` is the stricter cut: default-team players get no
    membership row, so step (d) clears their ``Player.team_code`` and they must
    join again (through captain approval).
    """
    plan = plan_v3_migration(skip_first_run_backfill)
    if not dry_run:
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
    for member in team_plan['new_rows']:
        yield (f'create membership: device {short_hash(member.device_id)}, '
               f'joined_at {member.joined_at:%Y-%m-%dT%H:%M:%S} (first tagged match)')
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
        print('DRY RUN: nothing was written; a real run makes these changes.')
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
