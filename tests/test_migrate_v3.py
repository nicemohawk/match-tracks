"""Tests for the idempotent V3 migration (match_tracks/migrate_v3.py)."""

from datetime import datetime

from match_tracks.memberships import ensure_team_roles
from match_tracks.migrate_v3 import main as migrate_v3_main
from match_tracks.migrate_v3 import run_v3_migration, short_hash, team_label
from match_tracks.models import DeviceTeamMembership, Match, Player, Team
from tests.helpers import new_uuid
from tests.test_legacy_teams import default_team_player, tagged_match


def _row(device_id, team_code):
    return DeviceTeamMembership.objects(device_id=device_id, team_code=team_code).first()


def _captains(team_code):
    return [row.device_id for row in DeviceTeamMembership.objects(
        team_code=team_code, role='captain', removed_at=None)]


def _snapshot():
    return {model.__name__: sorted(model._get_collection().find(), key=lambda doc: str(doc['_id']))
            for model in (Team, Player, DeviceTeamMembership, Match)}


def test_backfill_admits_only_players_with_a_match_tagged_to_the_team(client):
    # Review S31-M3a: a default team alone (e.g. a pre-deploy leaver's) is not
    # enough; the device must have uploaded a match tagged to that team.
    Team(code='OTTERS', name='Otters').save()
    Team(code='OTHER1', name='Other').save()
    uploader, silent, elsewhere = new_uuid(), new_uuid(), new_uuid()
    default_team_player(uploader, 'OTTERS')
    Player(device_id=silent, team_code='OTTERS').save()
    tagged_match(silent, None)  # untagged
    Player(device_id=elsewhere, team_code='OTTERS').save()
    tagged_match(elsewhere, 'OTHER1')
    tagged_match(new_uuid(), 'OTTERS')  # another device's match for the team

    summary = run_v3_migration()

    assert summary['memberships_created_per_team'] == {'OTTERS': 1}
    assert _row(uploader, 'OTTERS') is not None
    for device_id in (silent, elsewhere):
        assert _row(device_id, 'OTTERS') is None
        assert Player.objects(device_id=device_id).first().team_code is None
    assert Team.objects(code='OTTERS').first().legacy_member_device_ids == [uploader]


def test_backfilled_and_earlier_rows_never_outrank_an_owner_with_an_active_row(client):
    # Review S31-M3b
    owner, early_member, early_uploader = new_uuid(), new_uuid(), new_uuid()
    Team(code='MINKS', name='Minks', owner_device_id=owner).save()
    DeviceTeamMembership(device_id=early_member, team_code='MINKS',
                         joined_at=datetime(2025, 1, 1)).save()
    DeviceTeamMembership(device_id=owner, team_code='MINKS',
                         joined_at=datetime(2025, 6, 1)).save()
    default_team_player(early_uploader, 'MINKS', recorded_at=datetime(2024, 1, 1))

    run_v3_migration()

    assert _captains('MINKS') == [owner]
    assert Team.objects(code='MINKS').first().owner_device_id == owner


def test_backfill_leaves_an_existing_captain_in_place(client):
    # Review S31-M3b
    captain, early_uploader = new_uuid(), new_uuid()
    Team(code='VOLES', name='Voles').save()
    DeviceTeamMembership(device_id=captain, team_code='VOLES', role='captain',
                         joined_at=datetime(2026, 1, 1)).save()
    default_team_player(early_uploader, 'VOLES', recorded_at=datetime(2024, 1, 1))

    run_v3_migration()

    assert _captains('VOLES') == [captain]


def test_election_among_backfilled_rows_follows_the_first_tagged_match(client):
    # Review S31-M3c: not migration time (the order rows happened to be written).
    Team(code='STOATS', name='Stoats').save()
    latest, earliest, middle = new_uuid(), new_uuid(), new_uuid()
    default_team_player(latest, 'STOATS', recorded_at=datetime(2025, 3, 1))
    default_team_player(earliest, 'STOATS', recorded_at=datetime(2025, 1, 1))
    tagged_match(earliest, 'STOATS', recorded_at=datetime(2025, 6, 1))
    default_team_player(middle, 'STOATS', recorded_at=datetime(2025, 2, 1))

    run_v3_migration()

    assert _captains('STOATS') == [earliest]
    assert _row(earliest, 'STOATS').joined_at == datetime(2025, 1, 1)
    assert _row(latest, 'STOATS').joined_at == datetime(2025, 3, 1)
    # A later lazy election (captain gone) agrees on the order.
    DeviceTeamMembership.objects(device_id=earliest, team_code='STOATS').update_one(
        set__removed_at=datetime.utcnow(), set__role='player')
    ensure_team_roles('STOATS')
    assert _captains('STOATS') == [middle]


def test_tied_first_matches_are_ordered_by_match_uuid(client):
    # Review S31-M3c
    Team(code='MOLES', name='Moles').save()
    b_device, a_device = new_uuid(), new_uuid()
    default_team_player(b_device, 'MOLES', recorded_at=datetime(2025, 1, 1),
                        match_uuid='bbbbbbbb-0000-4000-8000-000000000000')
    default_team_player(a_device, 'MOLES', recorded_at=datetime(2025, 1, 1),
                        match_uuid='aaaaaaaa-0000-4000-8000-000000000000')

    run_v3_migration()

    assert _captains('MOLES') == [a_device]


def test_dry_run_reports_every_change_and_writes_nothing(client, capsys):
    # Review S31-M3d
    departed, uploader, stale = new_uuid(), new_uuid(), new_uuid()
    Team(code='BADGERS', name='Badgers', owner_device_id=departed).save()
    default_team_player(uploader, 'BADGERS')
    Player(device_id=stale, team_code='BADGERS').save()
    before = _snapshot()

    migrate_v3_main(['--dry-run'])

    output = capsys.readouterr().out
    assert _snapshot() == before
    assert 'DRY RUN: nothing was written' in output
    assert f"team {team_label('BADGERS', 'Badgers')}:" in output
    assert f'create membership: device {short_hash(uploader)}, joined_at 2025-05-01' in output
    assert f'elect captain: device {short_hash(uploader)}' in output
    assert f'owner: device {short_hash(departed)} -> device {short_hash(uploader)}' in output
    assert 'move to captain approval; original members: 1' in output
    assert f'clear stale default team: device {short_hash(stale)}' in output
    assert 'memberships_created_from_players: 1' in output

    # The real run makes exactly the changes the dry run listed.
    summary = run_v3_migration()
    assert (summary['memberships_created_from_players'], summary['captains_elected'],
            summary['owners_handed_to_captain'], summary['legacy_teams_moved_to_approval'],
            summary['stale_default_teams_cleared']) == (1, 1, 1, 1, 1)
    assert Team.objects(code='BADGERS').first().owner_device_id == uploader
    assert Player.objects(device_id=stale).first().team_code is None


def test_output_names_teams_without_their_join_codes(client, capsys):
    # Review S31-M3e: Team.code is the primary key (Mongo _id) and, for a legacy
    # team, the join code itself, so neither may be printed.
    uploader = new_uuid()
    Team(code='SECRET7', name='Hidden FC').save()
    default_team_player(uploader, 'SECRET7')
    Team(code='NOBODY9').save()

    for arguments in (['--dry-run'], []):
        migrate_v3_main(arguments)
        output = capsys.readouterr().out
        assert 'SECRET7' not in output and 'NOBODY9' not in output
        assert uploader not in output
        assert team_label('SECRET7', 'Hidden FC') in output
        assert team_label('NOBODY9', None) in output  # listed: no members left
    assert team_label('SECRET7', 'Hidden FC') == f'"Hidden FC" [{short_hash("SECRET7")}]'


def test_migration_backfills_codes_memberships_and_captains(app):
    with app.app_context():
        # A pre-V3 team with no current_code.
        Team(code='mig-team', name='Legacy FC').save()
        # A legacy default-team player with no device_teams row (first match
        # after both explicit members joined).
        default_team_player('mig-legacy-dev', 'mig-team', recorded_at=datetime(2026, 3, 1))
        # Two explicit memberships lacking member_id/role (earliest first).
        DeviceTeamMembership(device_id='mig-a', team_code='mig-team',
                             joined_at=datetime(2026, 1, 1)).save()
        DeviceTeamMembership(device_id='mig-b', team_code='mig-team',
                             joined_at=datetime(2026, 2, 1)).save()

        summary = run_v3_migration()

        assert Team.objects(code='mig-team').first().current_code == 'mig-team'
        # Legacy player now has a membership row (so it shows in §2 members).
        assert DeviceTeamMembership.objects(
            device_id='mig-legacy-dev', team_code='mig-team').first() is not None
        # Every row has a member_id.
        for row in DeviceTeamMembership.objects(team_code='mig-team'):
            assert row.member_id
        # Exactly one captain, the earliest member.
        captains = list(DeviceTeamMembership.objects(team_code='mig-team', role='captain'))
        assert len(captains) == 1
        assert captains[0].device_id == 'mig-a'
        assert summary['memberships_created_from_players'] >= 1

        # Idempotent: a second run changes nothing material.
        second = run_v3_migration()
        assert second['current_code_backfilled'] == 0
        assert second['memberships_created_from_players'] == 0
        assert len(list(DeviceTeamMembership.objects(
            team_code='mig-team', role='captain'))) == 1
