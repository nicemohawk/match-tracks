"""Idempotent V3 data migration (captain-led teams).

Required before the V3 build serves, and safe to re-run. It (a) creates
``device_teams`` rows for legacy default-team players, (b) stamps
``member_id``/``role``/``current_code`` across the whole dataset, (c) moves
legacy teams to captain approval, and (d) clears default teams
(``Player.team_code``) left with no membership row, so membership is the
``device_teams`` row alone.

Membership is the row alone in the V3 build, so until this runs a device
linked to a team only by ``Player.team_code`` gets ``403 not_a_member`` and its
uploads are stored untagged, which this does not undo. Step (d) removes data
that only the pre-deploy backup restores. Run it with the old (pre-V3) build
stopped: its models reject these fields.

Run with (see docs/DEPLOY_RUNBOOK.md)::

    dokku run match-tracks python -m match_tracks.migrate_v3 [--skip-first-run-backfill]

``--skip-first-run-backfill`` skips (a); see ``run_v3_migration``.
"""

import argparse
import uuid as uuid_module
from collections import Counter

from mongoengine import NotUniqueError

from match_tracks.memberships import hand_ownership_to_captain, is_member
from match_tracks.models import DeviceTeamMembership, Player, Team


def backfill_current_code():
    """Set ``current_code = code`` on any team missing it."""
    changed = 0
    for team in Team.objects(current_code=None):
        team.current_code = team.code
        team.save()
        changed += 1
    return changed


def backfill_memberships_from_players():
    """Create a device_teams row for each legacy default-team player (V2 §6).

    Only for teams not yet migrated (``join_policy`` unset): once a team is
    migrated every member has a row, so a default team with no row there means
    the device left, and a re-run must not re-admit it. Returns the number of
    rows created per team code, for the operator to sanity-check.
    """
    unmigrated_team_codes = {team.code for team in Team.objects(join_policy=None).only('code')}
    created = Counter()
    for player in Player.objects(team_code__ne=None):
        if player.team_code not in unmigrated_team_codes:
            continue
        existing = DeviceTeamMembership.objects(
            device_id=player.device_id, team_code=player.team_code).first()
        if existing is not None:
            continue
        try:
            DeviceTeamMembership(device_id=player.device_id,
                                 team_code=player.team_code,
                                 member_id=str(uuid_module.uuid4())).save()
            created[player.team_code] += 1
        except NotUniqueError:
            pass
    return dict(created)


def backfill_member_ids_and_captains():
    """Stamp member_id on every row and elect the earliest member as captain."""
    stamped = 0
    for row in DeviceTeamMembership.objects(member_id=None):
        row.member_id = str(uuid_module.uuid4())
        try:
            row.save()
            stamped += 1
        except NotUniqueError:
            row.member_id = str(uuid_module.uuid4())
            row.save()
            stamped += 1

    teams_fixed = 0
    team_codes = DeviceTeamMembership.objects().distinct('team_code')
    for team_code in team_codes:
        active = list(DeviceTeamMembership.objects(
            team_code=team_code, removed_at=None).order_by('joined_at'))
        if not active:
            continue
        captains = [row for row in active if row.role == 'captain']
        if not captains:
            # Earliest by joined_at (the model default orders stably); the first
            # uploader falls out of joined_at order for legacy rows.
            active[0].role = 'captain'
            active[0].save()
            teams_fixed += 1
    return stamped, teams_fixed


def hand_departed_owners_teams_to_captains():
    """Give the captain each team whose owner has no active membership row.

    Under PR #14 leaving kept ``owner_device_id``, so such an owner would hold
    the team forever and nobody could claim it or raise its consent gate. A
    team with no active member becomes unowned. Run after captains are elected.
    """
    handed = 0
    for team in Team.objects(owner_device_id__ne=None).only('code', 'owner_device_id'):
        if not is_member(team.owner_device_id, team.code):
            hand_ownership_to_captain(team.code, team.owner_device_id)
            handed += 1
    return handed


def move_legacy_teams_to_approval():
    """Put every legacy team behind captain approval and record its members.

    A legacy team is one with no ``join_policy`` (it predates captain-approved
    joins and server-minted codes, so its code may be guessable). Its active
    members now, including default-team players backfilled above, become
    ``legacy_member_device_ids``: only they may claim it or captain it when it
    is memberless. Teams already moved are skipped.
    """
    moved = 0
    for team in Team.objects(join_policy=None):
        member_device_ids = sorted(DeviceTeamMembership.objects(
            team_code=team.code, removed_at=None).distinct('device_id'))
        moved += Team.objects(code=team.code, join_policy=None).update_one(
            set__join_policy='approval',
            set__legacy_member_device_ids=member_device_ids)
    return moved


def clear_stale_default_teams():
    """Clear ``Player.team_code`` where the device has no membership row for it.

    Runs after the backfill, so every remaining default team without a row
    belongs to a device that left (or names a team that doesn't exist).
    """
    cleared = 0
    for player in Player.objects(team_code__ne=None):
        if DeviceTeamMembership.objects(device_id=player.device_id,
                                        team_code=player.team_code).first() is None:
            cleared += Player.objects(id=player.id, team_code=player.team_code).update_one(
                set__team_code=None)
    return cleared


def legacy_teams_without_members():
    """Codes of legacy teams left with no active member and no original member.

    Nobody can rejoin such a team without an operator: joins wait for a captain
    who doesn't exist. With the default backfill this is only a team no device
    was ever on; with ``--skip-first-run-backfill`` it also catches teams whose
    members were all default-team players.
    """
    return sorted(
        team.code for team in Team.objects(join_policy='approval', legacy_member_device_ids=[])
        if not DeviceTeamMembership.objects(team_code=team.code, removed_at=None).count())


def run_v3_migration(skip_first_run_backfill=False):
    """Run every backfill step; returns a summary dict. Idempotent.

    ``skip_first_run_backfill`` is the stricter cut: default-team players get no
    membership row, so step (d) clears their ``Player.team_code`` and they must
    join again (through captain approval).
    """
    codes = backfill_current_code()
    memberships_created_per_team = (
        {} if skip_first_run_backfill else backfill_memberships_from_players())
    stamped, teams_fixed = backfill_member_ids_and_captains()
    owners_handed_to_captain = hand_departed_owners_teams_to_captains()
    legacy_teams_moved = move_legacy_teams_to_approval()
    stale_default_teams_cleared = clear_stale_default_teams()
    return {
        'current_code_backfilled': codes,
        'memberships_created_from_players': sum(memberships_created_per_team.values()),
        'memberships_created_per_team': memberships_created_per_team,
        'member_ids_stamped': stamped,
        'captains_elected': teams_fixed,
        'owners_handed_to_captain': owners_handed_to_captain,
        'legacy_teams_moved_to_approval': legacy_teams_moved,
        'stale_default_teams_cleared': stale_default_teams_cleared,
        'legacy_teams_without_members': legacy_teams_without_members(),
    }


def main(arguments=None):
    parser = argparse.ArgumentParser(description='Idempotent V3 data migration.')
    parser.add_argument('--skip-first-run-backfill', action='store_true',
                        help='do not turn default-team players into members (stricter cut)')
    options = parser.parse_args(arguments)

    summary = run_v3_migration(skip_first_run_backfill=options.skip_first_run_backfill)
    per_team = summary.pop('memberships_created_per_team')
    for key, value in summary.items():
        print(f'{key}: {value}')
    for team_code, count in sorted(per_team.items()):
        print(f'  memberships created for team {team_code}: {count}')


if __name__ == '__main__':
    # Importing the package initializes the mongoengine connection from config.
    import match_tracks  # noqa: F401

    main()
