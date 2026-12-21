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


def _pr14_join(device_id, team_code, joined_at):
    """PR #14 ``POST /devices/<id>/teams``: adds a row (auto-creating the team)."""
    if Team.objects(code=team_code).first() is None:
        Team(code=team_code, name=None).save()
    DeviceTeamMembership(device_id=device_id, team_code=team_code, joined_at=joined_at).save()


def _pr14_tagged_upload(device_id, team_code, recorded_at):
    """PR #14 session upload tagged to a team: a Match plus Player.team_code.

    With the shared admin key (every prod client) it adds no row; with a
    device key it would only auto-join a device with no team at all.
    """
    tagged_match(device_id, team_code, recorded_at=recorded_at)
    Player.objects(device_id=device_id).upsert_one(set__team_code=team_code)


def _pr14_leave(device_id, team_code):
    """PR #14 ``DELETE /devices/<id>/teams/<code>``: deletes the row, keeps Player.team_code."""
    DeviceTeamMembership.objects(device_id=device_id, team_code=team_code).delete()


def test_a_pr14_leaver_is_not_readmitted_and_a_departed_owner_loses_the_team(client):
    # Review S31-1: on real PR #14 data every default team has a tagged match,
    # so the team's own rows decide: a joined team's row-less players left.
    stayer, leaver, departed_owner = new_uuid(), new_uuid(), new_uuid()
    for device_id, joined_at in ((departed_owner, datetime(2026, 11, 1)),
                                 (leaver, datetime(2026, 11, 2)),
                                 (stayer, datetime(2026, 11, 3))):
        _pr14_join(device_id, 'OTTERS', joined_at)
        _pr14_tagged_upload(device_id, 'OTTERS', recorded_at=datetime(2025, 1, 1))
    Team.objects(code='OTTERS').update_one(set__name='Otters',
                                           set__owner_device_id=departed_owner)
    _pr14_leave(leaver, 'OTTERS')
    _pr14_leave(departed_owner, 'OTTERS')

    summary = run_v3_migration()

    assert summary['memberships_created_from_players'] == 0
    for device_id in (leaver, departed_owner):
        assert _row(device_id, 'OTTERS') is None
        assert Player.objects(device_id=device_id).first().team_code is None
    team = Team.objects(code='OTTERS').first()
    assert team.legacy_member_device_ids == [stayer]
    assert _captains('OTTERS') == [stayer]
    assert team.owner_device_id == stayer


def test_a_team_with_no_rows_backfills_its_default_team_players(client):
    # Review S31-1: a team only ever tagged by uploads (shared admin key, no
    # join) has no rows; its default-team players are its members.
    first, second = new_uuid(), new_uuid()
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(first, 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    _pr14_tagged_upload(second, 'BEAVERS', recorded_at=datetime(2025, 2, 1))

    summary = run_v3_migration()

    assert summary['memberships_created_per_team'] == {'BEAVERS': 2}
    assert sorted(Team.objects(code='BEAVERS').first().legacy_member_device_ids) == sorted(
        [first, second])
    assert _captains('BEAVERS') == [first]


def test_an_owner_with_an_active_row_is_elected_over_earlier_members(client):
    # Review S31-M3b
    owner, early_member = new_uuid(), new_uuid()
    Team(code='MINKS', name='Minks', owner_device_id=owner).save()
    DeviceTeamMembership(device_id=early_member, team_code='MINKS',
                         joined_at=datetime(2025, 1, 1)).save()
    DeviceTeamMembership(device_id=owner, team_code='MINKS',
                         joined_at=datetime(2025, 6, 1)).save()

    run_v3_migration()

    assert _captains('MINKS') == [owner]
    assert Team.objects(code='MINKS').first().owner_device_id == owner


def test_migration_leaves_an_existing_captain_in_place(client):
    # Review S31-M3b
    captain, player = new_uuid(), new_uuid()
    Team(code='VOLES', name='Voles').save()
    DeviceTeamMembership(device_id=player, team_code='VOLES',
                         joined_at=datetime(2025, 1, 1)).save()
    DeviceTeamMembership(device_id=captain, team_code='VOLES', role='captain',
                         joined_at=datetime(2026, 1, 1)).save()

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
    departed, uploader, member, stale = new_uuid(), new_uuid(), new_uuid(), new_uuid()
    Team(code='BADGERS', name='Badgers', owner_device_id=departed).save()
    default_team_player(uploader, 'BADGERS')
    _pr14_join(member, 'SETTS', datetime(2026, 11, 1))
    default_team_player(stale, 'SETTS')
    Team.objects(code='SETTS').update_one(set__name='Setts', set__current_code='SETTS')
    before = _snapshot()

    migrate_v3_main(['--dry-run'])

    output = capsys.readouterr().out
    assert _snapshot() == before
    assert 'DRY RUN: nothing was written (no documents, no indexes)' in output
    assert f"team {team_label('BADGERS', 'Badgers')}:" in output
    assert 'default-team rule: team has no membership rows' in output
    assert f'create membership: device {short_hash(uploader)}, joined_at 2025-05-01' in output
    assert f'elect captain: device {short_hash(uploader)}' in output
    assert f'owner: device {short_hash(departed)} -> device {short_hash(uploader)}' in output
    assert 'move to captain approval; original members: 1' in output
    assert f"team {team_label('SETTS', 'Setts')}:" in output
    assert 'default-team rule: team has 1 membership row(s)' in output
    assert f'clear stale default team: device {short_hash(stale)}' in output
    assert 'memberships_created_from_players: 1' in output

    # The real run makes exactly the changes the dry run listed.
    summary = run_v3_migration()
    assert (summary['memberships_created_from_players'], summary['captains_elected'],
            summary['owners_handed_to_captain'], summary['legacy_teams_moved_to_approval'],
            summary['stale_default_teams_cleared']) == (1, 2, 1, 2, 1)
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
    assert team_label('SECRET7', 'Hidden FC') == f"'Hidden FC' [{short_hash('SECRET7')}]"


def test_dry_run_builds_no_indexes(client, monkeypatch):
    # Review S31-2: mongoengine builds a class's indexes the first time it opens
    # the collection; the dry run must only read.
    Team(code='DAMS', name='Dams').save()
    default_team_player(new_uuid(), 'DAMS')  # so both runs read all four collections
    models = (Team, DeviceTeamMembership, Player, Match)
    built = []
    for model in models:
        monkeypatch.setattr(model, '_collection', None)
        monkeypatch.setattr(model, 'ensure_indexes',
                            classmethod(lambda cls: built.append(cls.__name__)))

    run_v3_migration(dry_run=True)
    assert built == []
    assert all(model._meta.get('auto_create_index', True) for model in models)

    run_v3_migration()  # a real run afterwards still builds them
    assert sorted(built) == sorted(model.__name__ for model in models)


def test_team_names_cannot_forge_output_lines(client, capsys):
    # Review S31-3a: a name is user content (PR #14 stored any PATCHed name).
    Team(code='EVIL01', name='Evil\nteam "x" [00000000]:\n  elect captain: device 0\x1b[2J').save()
    default_team_player(new_uuid(), 'EVIL01')

    migrate_v3_main(['--dry-run'])

    lines = capsys.readouterr().out.splitlines()
    assert sum(line.startswith('team ') for line in lines) == 1
    assert sum(line.startswith('  elect captain') for line in lines) == 1
    assert not any('\x1b' in line for line in lines)


def test_hashes_are_keyed_with_the_mongo_url_password(client, monkeypatch, capsys):
    # Review S31-3b: an unkeyed hash of a short client-chosen code is easy to
    # reverse; key it with a secret that is the same for the dry and real runs.
    monkeypatch.delenv('MONGO_URL', raising=False)
    unkeyed = short_hash('ROVERS')
    Team(code='ROVERS').save()
    migrate_v3_main(['--dry-run'])
    assert 'unkeyed' in capsys.readouterr().err

    monkeypatch.setenv('MONGO_URL', 'mongodb://app:s3cret@db.internal:27017/matchdb')
    keyed = short_hash('ROVERS')
    assert keyed != unkeyed and keyed == short_hash('ROVERS')
    monkeypatch.setenv('MONGO_URL', 'mongodb://app:other@db.internal:27017/matchdb')
    assert short_hash('ROVERS') != keyed
    migrate_v3_main(['--dry-run'])
    assert 'unkeyed' not in capsys.readouterr().err


def test_migration_backfills_codes_memberships_and_captains(app):
    with app.app_context():
        # A pre-V3 team with no current_code.
        Team(code='mig-team', name='Legacy FC').save()
        # A team only ever tagged by uploads: its default-team player has no row.
        Team(code='mig-v1-team', name='Upload FC').save()
        default_team_player('mig-legacy-dev', 'mig-v1-team')
        # Two explicit memberships lacking member_id/role (earliest first).
        DeviceTeamMembership(device_id='mig-a', team_code='mig-team',
                             joined_at=datetime(2026, 1, 1)).save()
        DeviceTeamMembership(device_id='mig-b', team_code='mig-team',
                             joined_at=datetime(2026, 2, 1)).save()

        summary = run_v3_migration()

        assert Team.objects(code='mig-team').first().current_code == 'mig-team'
        # Legacy player now has a membership row (so it shows in §2 members).
        assert DeviceTeamMembership.objects(
            device_id='mig-legacy-dev', team_code='mig-v1-team').first() is not None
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
