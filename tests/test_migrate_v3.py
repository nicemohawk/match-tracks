"""Tests for the idempotent V3 migration (match_tracks/migrate_v3.py)."""

from datetime import datetime

import pytest

from match_tracks.memberships import ensure_team_roles
from match_tracks.migrate_v3 import main as migrate_v3_main
from match_tracks.migrate_v3 import (BACKFILL_JOINED_AT_WITHOUT_MATCH, _no_index_builds,
                                     apply_v3_migration, plan_v3_migration, run_v3_migration,
                                     short_hash, team_label)
from match_tracks.models import DeviceTeamMembership, Match, Player, Team
from tests.helpers import new_uuid
from tests.test_legacy_teams import (default_team_player, dry_run_hash, migrate_with_cli,
                                     tagged_match)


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


def _pr14_team_with_leavers():
    """PR #14's real sequence: three join (rows) and upload; the owner and one more leave."""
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
    return stayer, leaver, departed_owner


def test_default_backfill_restores_every_default_team_player(client):
    # Review S31-1x-1: no rule in PR #14 data tells a leaver from a member, so
    # by default everyone PR #14's fallback admits gets a row (widens nothing).
    stayer, leaver, departed_owner = _pr14_team_with_leavers()

    summary = run_v3_migration()

    assert summary['memberships_created_per_team'] == {'OTTERS': 2}
    team = Team.objects(code='OTTERS').first()
    assert sorted(team.legacy_member_device_ids) == sorted([stayer, leaver, departed_owner])
    assert team.owner_device_id == departed_owner  # the owner has a row again
    assert _captains('OTTERS') == [departed_owner]


def test_pr14_leavers_excluded_by_label_are_not_readmitted(client, capsys):
    # Review S31-1: Ben names the leavers from the dry run's device hashes.
    stayer, leaver, departed_owner = _pr14_team_with_leavers()

    migrate_with_cli(capsys, ['--exclude-device', short_hash(leaver),
                              '--exclude-device', short_hash(departed_owner)])

    for device_id in (leaver, departed_owner):
        assert _row(device_id, 'OTTERS') is None
        assert Player.objects(device_id=device_id).first().team_code is None
    team = Team.objects(code='OTTERS').first()
    assert team.legacy_member_device_ids == [stayer]
    assert _captains('OTTERS') == [stayer]
    assert team.owner_device_id == stayer


def test_exclude_team_backfill_clears_that_teams_row_less_players_only(client, capsys):
    kept, dropped = new_uuid(), new_uuid()
    Team(code='BEAVERS', name='Beavers').save()
    Team(code='WEASELS', name='Weasels').save()
    _pr14_tagged_upload(kept, 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    _pr14_tagged_upload(dropped, 'WEASELS', recorded_at=datetime(2025, 1, 1))

    output = migrate_with_cli(capsys, ['--exclude-team-backfill', short_hash('WEASELS')])

    assert 'clear: --exclude-team-backfill' in output
    assert _row(kept, 'BEAVERS') is not None
    assert _row(dropped, 'WEASELS') is None
    assert Player.objects(device_id=dropped).first().team_code is None
    assert Team.objects(code='WEASELS').first().legacy_member_device_ids == []


def test_skip_first_run_backfill_excludes_everyone(client, capsys):
    member = new_uuid()
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(member, 'BEAVERS', recorded_at=datetime(2025, 1, 1))

    output = migrate_with_cli(capsys, ['--skip-first-run-backfill'])

    assert 'clear: --skip-first-run-backfill' in output
    assert _row(member, 'BEAVERS') is None


def test_an_unknown_label_is_an_error_and_writes_nothing(client, capsys):
    Team(code='BEAVERS', name='Beavers').save()
    member = new_uuid()
    _pr14_tagged_upload(member, 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    plan, _ = dry_run_hash(capsys)
    before = _snapshot()

    for flags in (['--exclude-device', 'deadbeef'], ['--exclude-team-backfill', 'deadbeef'],
                  ['--exclude-device', short_hash('BEAVERS')]):  # a team hash is no device
        with pytest.raises(SystemExit) as raised:
            migrate_v3_main(['--confirm-plan', plan, *flags])
        assert raised.value.code == 2
        assert 'nothing was written' in capsys.readouterr().err
    assert _snapshot() == before


def test_a_migrate_v2_shaped_team_backfills_a_later_upload_only_member(client, capsys):
    # Review S31-1x-1: scripts/migrate_v2.py gave the players of the day rows in
    # one burst; a device that joined later with a shipped build only uploads.
    early, other_early, later = new_uuid(), new_uuid(), new_uuid()
    burst = datetime(2026, 6, 1, 12, 0, 0)
    for offset, device_id in enumerate((early, other_early)):
        _pr14_join(device_id, 'HARES', burst.replace(second=offset))
        _pr14_tagged_upload(device_id, 'HARES', recorded_at=datetime(2026, 5, 1))
    _pr14_tagged_upload(later, 'HARES', recorded_at=datetime(2026, 9, 1))
    tagged_match(later, 'HARES', recorded_at=datetime(2026, 10, 1))

    plan, output = dry_run_hash(capsys)

    assert 'looks like one scripts/migrate_v2.py run' in output
    assert (f'candidate device {short_hash(later)}: 2 tagged match(es), first 2026-09-01, '
            f'last 2026-10-01; rows from 2 other device(s) on this team; backfill') in output
    migrate_v3_main(['--confirm-plan', plan])
    assert _row(later, 'HARES').joined_at == datetime(2026, 9, 1)
    assert later in Team.objects(code='HARES').first().legacy_member_device_ids


def test_a_backfilled_row_never_outranks_an_active_captain_or_an_owner_with_a_row(client):
    captain, owner, early_uploader = new_uuid(), new_uuid(), new_uuid()
    Team(code='VOLES', name='Voles').save()
    DeviceTeamMembership(device_id=captain, team_code='VOLES', role='captain',
                         joined_at=datetime(2026, 1, 1)).save()
    _pr14_tagged_upload(early_uploader, 'VOLES', recorded_at=datetime(2024, 1, 1))
    Team(code='MOLES2', name='Moles', owner_device_id=owner).save()
    DeviceTeamMembership(device_id=owner, team_code='MOLES2',
                         joined_at=datetime(2026, 1, 1)).save()
    _pr14_tagged_upload(new_uuid(), 'MOLES2', recorded_at=datetime(2024, 1, 1))

    run_v3_migration()

    assert _captains('VOLES') == [captain]
    assert _captains('MOLES2') == [owner]


def test_find_team_prints_only_that_team_and_its_code(client, capsys, monkeypatch):
    # Review S31-1x-2: the lookup runs inside the app, reads only.
    Team(code='SECRET7', name='Hidden\nFC').save()
    Team(code='OTHER8', name='Other').save()
    built = []
    for model in (Team, DeviceTeamMembership, Player, Match):
        monkeypatch.setattr(model, '_collection', None)
        monkeypatch.setattr(model, 'ensure_indexes',
                            classmethod(lambda cls: built.append(cls.__name__)))

    migrate_v3_main(['--find-team', short_hash('SECRET7')])

    output = capsys.readouterr().out
    assert output == f"team 'Hidden\\nFC' [{short_hash('SECRET7')}]: code 'SECRET7'\n"
    assert built == []
    with pytest.raises(SystemExit) as raised:
        migrate_v3_main(['--find-team', 'deadbeef'])
    assert raised.value.code == 1


def test_a_matching_plan_hash_applies(client, capsys):
    member = new_uuid()
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(member, 'BEAVERS', recorded_at=datetime(2025, 1, 1))

    plan, dry_output = dry_run_hash(capsys)
    migrate_v3_main(['--confirm-plan', plan])

    real_output = capsys.readouterr().out
    assert _row(member, 'BEAVERS') is not None
    # The real run prints the same table, for the record, before it writes.
    assert real_output.replace('applied\n', '') == dry_output.split('\n', 1)[1]


def test_a_missing_or_mismatched_plan_hash_refuses_and_writes_nothing(client, capsys):
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(new_uuid(), 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    plan, _ = dry_run_hash(capsys)
    before = _snapshot()

    for arguments in ([], ['--confirm-plan', '0' * 64], ['--confirm-plan', plan[:-1]]):
        with pytest.raises(SystemExit) as raised:
            migrate_v3_main(arguments)
        assert raised.value.code == 2
        capsys.readouterr()
    assert _snapshot() == before


def test_a_data_change_after_the_dry_run_changes_the_hash_and_refuses(client, capsys):
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(new_uuid(), 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    plan, _ = dry_run_hash(capsys)
    _pr14_tagged_upload(new_uuid(), 'BEAVERS', recorded_at=datetime(2025, 2, 1))  # one more Player
    before = _snapshot()

    with pytest.raises(SystemExit) as raised:
        migrate_v3_main(['--confirm-plan', plan])

    assert raised.value.code == 2
    assert 'nothing was written' in capsys.readouterr().err
    assert _snapshot() == before
    assert dry_run_hash(capsys)[0] != plan


def test_a_candidate_without_a_dated_match_gets_a_reproducible_plan(client, capsys):
    # Review S31-2x-1: joined_at was utcnow() at plan time, so the hash changed
    # on every run and --confirm-plan always refused.
    no_match, undated_match = new_uuid(), new_uuid()
    Team(code='LONE', name='Lone').save()
    Player(device_id=no_match, team_code='LONE').save()
    Player(device_id=undated_match, team_code='LONE').save()
    Match._get_collection().insert_one(  # raw: neither recorded_at nor created_at stored
        {'_id': new_uuid(), 'device_id': undated_match, 'team_code': 'LONE'})
    DeviceTeamMembership._get_collection().insert_one(  # an old row with no joined_at
        {'device_id': new_uuid(), 'team_code': 'OTHER', 'role': 'player'})

    first_plan, output = dry_run_hash(capsys)
    second_plan, _ = dry_run_hash(capsys)

    assert first_plan == second_plan
    assert output.count('2026-12-21T00:00:00 (no tagged match with a stored time') == 2
    migrate_v3_main(['--confirm-plan', first_plan])
    assert 'applied' in capsys.readouterr().out
    for device_id in (no_match, undated_match):
        assert _row(device_id, 'LONE').joined_at == BACKFILL_JOINED_AT_WITHOUT_MATCH


def test_a_departed_owners_team_goes_to_the_earliest_active_captain(client):
    # Review S31-2x-2: not to whichever captain Mongo returns first.
    later, earlier, departed = new_uuid(), new_uuid(), new_uuid()
    Team(code='KITES2', name='Kites', owner_device_id=departed).save()
    for device_id, joined_at in ((later, datetime(2026, 3, 1)), (earlier, datetime(2026, 1, 1))):
        DeviceTeamMembership(device_id=device_id, team_code='KITES2', role='captain',
                             joined_at=joined_at).save()

    run_v3_migration()

    assert Team.objects(code='KITES2').first().owner_device_id == earlier


def test_member_ids_are_stamped_on_exactly_the_planned_rows(client, capsys):
    # Review S31-2x-3: the hash names the rows, and apply stamps those alone.
    planned = DeviceTeamMembership(device_id=new_uuid(), team_code='TEAL', joined_at=datetime(2026, 1, 1))
    planned.save()
    plan, _ = dry_run_hash(capsys)
    with _no_index_builds():
        planned_only = plan_v3_migration()
    late = DeviceTeamMembership(device_id=new_uuid(), team_code='TEAL', joined_at=datetime(2026, 2, 1))
    late.save()

    with pytest.raises(SystemExit):  # a new unstamped row changes the plan
        migrate_v3_main(['--confirm-plan', plan])
    capsys.readouterr()
    apply_v3_migration(planned_only)

    assert DeviceTeamMembership.objects(id=planned.id).first().member_id
    assert DeviceTeamMembership.objects(id=late.id).first().member_id is None


def test_different_flags_change_the_plan_hash(client, capsys):
    member = new_uuid()
    Team(code='BEAVERS', name='Beavers').save()
    _pr14_tagged_upload(member, 'BEAVERS', recorded_at=datetime(2025, 1, 1))
    Team(code='EMPTY1', name='Empty').save()

    hashes = {dry_run_hash(capsys, flags)[0] for flags in (
        [], ['--skip-first-run-backfill'], ['--exclude-device', short_hash(member)],
        ['--exclude-team-backfill', short_hash('EMPTY1')])}  # changes no write, only the flags

    assert len(hashes) == 4
    plan = dry_run_hash(capsys)[0]
    with pytest.raises(SystemExit):  # a hash from one flag set doesn't confirm another
        migrate_v3_main(['--confirm-plan', plan, '--skip-first-run-backfill'])
    assert _row(member, 'BEAVERS') is None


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
    flags = ['--exclude-device', short_hash(stale)]
    before = _snapshot()

    plan, output = dry_run_hash(capsys, flags)

    assert _snapshot() == before
    assert 'DRY RUN: nothing was written (no documents, no indexes)' in output
    assert f"team {team_label('BADGERS', 'Badgers')}:" in output
    assert '  existing rows: 0\n' in output
    assert (f'candidate device {short_hash(uploader)}: 1 tagged match(es), first 2025-05-01, '
            'last 2025-05-01; rows from 0 other device(s) on this team; backfill') in output
    assert f'create membership: device {short_hash(uploader)}, joined_at 2025-05-01' in output
    assert f'elect captain: device {short_hash(uploader)}' in output
    assert f'owner: device {short_hash(departed)} -> device {short_hash(uploader)}' in output
    assert 'move to captain approval; original members: 1' in output
    assert f"team {team_label('SETTS', 'Setts')}:" in output
    assert '  existing rows: 1, joined_at 2026-11-01T00:00:00 .. 2026-11-01T00:00:00\n' in output
    assert (f'candidate device {short_hash(stale)}: 1 tagged match(es), first 2025-05-01, '
            'last 2025-05-01; rows from 1 other device(s) on this team; '
            'clear: --exclude-device') in output
    assert f'clear stale default team: device {short_hash(stale)}' in output
    assert 'memberships_created_from_players: 1' in output
    assert 'stale_default_teams_cleared: 1' in output

    # The real run makes exactly the changes the dry run listed.
    migrate_v3_main(['--confirm-plan', plan, *flags])
    assert 'applied' in capsys.readouterr().out
    assert _row(uploader, 'BADGERS') is not None
    assert _captains('SETTS') == [member]
    assert Team.objects(code='BADGERS').first().owner_device_id == uploader
    assert Player.objects(device_id=stale).first().team_code is None


def test_output_names_teams_without_their_join_codes(client, capsys):
    # Review S31-M3e: Team.code is the primary key (Mongo _id) and, for a legacy
    # team, the join code itself, so neither may be printed.
    uploader = new_uuid()
    Team(code='SECRET7', name='Hidden FC').save()
    default_team_player(uploader, 'SECRET7')
    Team(code='NOBODY9').save()

    for output in (dry_run_hash(capsys)[1], migrate_with_cli(capsys)):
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

    run_v3_migration()  # the real run plans without them too; its writes build them
    assert sorted(built) == ['DeviceTeamMembership', 'Team']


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
