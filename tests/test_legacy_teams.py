"""Legacy teams (from before server-minted codes) after the V3 migration.

Their codes were chosen by clients and are guessable, so ``migrate_v3`` moves
them to ``join_policy: approval`` and records who belonged to them then. Only
those original members may claim an unowned legacy team or take a memberless
legacy team's captain seat; teams made by ``POST /teams`` are unaffected.
"""

from datetime import datetime

from match_tracks.migrate_v3 import main as migrate_v3_main
from match_tracks.migrate_v3 import run_v3_migration, team_label
from match_tracks.models import DeviceTeamMembership, JoinRequest, Match, Player, Team
from tests.helpers import create_team, new_uuid


def _headers(device_id=None):
    device_id = device_id or new_uuid()
    return device_id, {'X-Device-ID': device_id}


def _join(client, device_id, headers, team_code):
    return client.post(f'/devices/{device_id}/teams',
                       json={'team_code': team_code}, headers=headers)


def _legacy_team(code, *member_device_ids):
    """A pre-V3 team row (client-chosen code, no owner, no join_policy)."""
    Team(code=code, name='Legacy FC').save()
    for device_id in member_device_ids:
        DeviceTeamMembership(device_id=device_id, team_code=code).save()


def tagged_match(device_id, team_code, recorded_at=None, match_uuid=None):
    """A match the device uploaded tagged to the team (what the backfill requires)."""
    Match(uuid=match_uuid or new_uuid(), device_id=device_id, team_code=team_code,
          recorded_at=recorded_at or datetime(2025, 5, 1)).save()


def dry_run_hash(capsys, flags=()):
    """Run ``migrate_v3 --dry-run`` and return (plan hash, output)."""
    migrate_v3_main(['--dry-run', *flags])
    output = capsys.readouterr().out
    return output.rsplit('plan_hash: ', 1)[1].split()[0], output


def migrate_with_cli(capsys, flags=()):
    """The runbook sequence: dry run, then the real run confirming its hash. Returns the real run's output."""
    plan, _ = dry_run_hash(capsys, flags)
    migrate_v3_main(['--confirm-plan', plan, *flags])
    return capsys.readouterr().out


def default_team_player(device_id, team_code, **match_fields):
    """A V1 default-team player who uploaded a match tagged to that team."""
    Player(device_id=device_id, team_code=team_code).save()
    tagged_match(device_id, team_code, **match_fields)


def test_migration_moves_legacy_teams_to_approval_and_records_members(client):
    original_id, original = _headers()
    default_team_id = new_uuid()
    _legacy_team('ROVERS', original_id)
    default_team_player(original_id, 'ROVERS')
    _legacy_team('RANGERS')  # only ever tagged by uploads: no rows
    default_team_player(default_team_id, 'RANGERS')
    new_team_code = create_team(client, original, join_policy='open')

    run_v3_migration()

    legacy = Team.objects(code='ROVERS').first()
    assert legacy.join_policy == 'approval'
    assert legacy.legacy_member_device_ids == [original_id]
    assert Team.objects(code='RANGERS').first().legacy_member_device_ids == [default_team_id]
    new_team = Team.objects(code=new_team_code).first()
    assert new_team.join_policy == 'open'
    assert new_team.legacy_member_device_ids is None

    # Idempotent: a second run changes nothing, and a later member is not added.
    DeviceTeamMembership(device_id=new_uuid(), team_code='ROVERS').save()
    assert run_v3_migration()['legacy_teams_moved_to_approval'] == 0
    assert Team.objects(code='ROVERS').first().legacy_member_device_ids == [original_id]


def test_migration_records_a_memberless_legacy_team_with_no_members(client):
    _legacy_team('EMPTY1')
    summary = run_v3_migration()
    assert summary['legacy_teams_moved_to_approval'] == 1
    team = Team.objects(code='EMPTY1').first()
    assert team.join_policy == 'approval'
    assert team.legacy_member_device_ids == []


def test_original_member_may_claim_unowned_legacy_team(client):
    original_id, original = _headers()
    _legacy_team('HAWKS', original_id)
    run_v3_migration()

    response = client.post('/teams/HAWKS/claim', headers=original)
    assert response.status_code == 200
    assert response.get_json() == {'claimed': True, 'is_owner': True}
    assert Team.objects(code='HAWKS').first().owner_device_id == original_id


def test_original_member_elected_captain_after_the_captain_leaves_may_claim(client):
    first_id, first = _headers()
    second_id, second = _headers()
    _legacy_team('KITES', first_id, second_id)
    run_v3_migration()
    assert client.post('/teams/KITES/claim', headers=second).get_json() == {
        'reason': 'not_captain'}
    # The elected captain leaves; the next original member is elected.
    assert client.delete(f'/devices/{first_id}/teams/KITES', headers=first).status_code == 204

    response = client.post('/teams/KITES/claim', headers=second)
    assert response.get_json() == {'claimed': True, 'is_owner': True}
    assert Team.objects(code='KITES').first().owner_device_id == second_id


def test_captain_who_joined_after_migration_cannot_claim(client):
    original_id, original = _headers()
    _legacy_team('TIGERS', original_id)
    run_v3_migration()
    # Admitted after the migration (e.g. accepted by the captain), then elected
    # captain when the original member left.
    later_id, later = _headers()
    DeviceTeamMembership(device_id=later_id, team_code='TIGERS').save()
    assert client.delete(f'/devices/{original_id}/teams/TIGERS', headers=original).status_code == 204
    assert DeviceTeamMembership.objects(device_id=later_id, team_code='TIGERS').first().role == 'captain'

    response = client.post('/teams/TIGERS/claim', headers=later)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_original_member'}
    assert Team.objects(code='TIGERS').first().owner_device_id is None
    # Archiving still needs ownership, so the joiner cannot archive it either.
    assert client.delete('/teams/TIGERS', headers=later).status_code == 403
    assert Team.objects(code='TIGERS').first().archived is False


def test_unowned_legacy_team_is_not_claimable_before_migration(client):
    member_id, member = _headers()
    _legacy_team('LIONS', member_id)
    DeviceTeamMembership.objects(device_id=member_id).update_one(set__role='captain')
    response = client.post('/teams/LIONS/claim', headers=member)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_original_member'}


def test_first_joiner_of_memberless_legacy_team_is_not_captain(client):
    _legacy_team('EAGLES')
    run_v3_migration()

    stranger_id, stranger = _headers()
    response = _join(client, stranger_id, stranger, 'EAGLES')
    assert response.status_code == 202
    assert response.get_json()['pending'] is True
    assert DeviceTeamMembership.objects(team_code='EAGLES').first() is None
    assert JoinRequest.objects(device_id=stranger_id, team_code='EAGLES').first() is not None


def test_first_joiner_of_unmigrated_legacy_team_is_not_captain(client):
    _legacy_team('FALCONS')  # migration not yet run: join_policy unset
    stranger_id, stranger = _headers()
    response = _join(client, stranger_id, stranger, 'FALCONS')
    assert response.status_code == 202
    assert DeviceTeamMembership.objects(team_code='FALCONS').first() is None


def test_original_member_rejoining_memberless_legacy_team_becomes_captain(client):
    original_id, original = _headers()
    _legacy_team('OWLS', original_id)
    run_v3_migration()
    assert client.delete(f'/devices/{original_id}/teams/OWLS', headers=original).status_code == 204

    response = _join(client, original_id, original, 'OWLS')
    assert response.status_code == 201
    row = DeviceTeamMembership.objects(device_id=original_id, team_code='OWLS').first()
    assert row.role == 'captain'
    claimed = client.post('/teams/OWLS/claim', headers=original)
    assert claimed.get_json() == {'claimed': True, 'is_owner': True}


def test_deleting_a_device_drops_it_from_original_members(client):
    original_id, original = _headers()
    other_id = new_uuid()
    _legacy_team('BEARS', original_id, other_id)
    run_v3_migration()

    assert client.delete(f'/devices/{original_id}', headers=original).status_code == 202
    assert Team.objects(code='BEARS').first().legacy_member_device_ids == [other_id]


def test_captain_may_claim_an_unowned_post_teams_team(client):
    # Review S25-1: the original-member rule is for legacy teams only.
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='open')
    mate_id, mate = _headers()
    assert _join(client, mate_id, mate, code).status_code == 201
    assert client.delete(f'/devices/{owner_id}', headers=owner).status_code == 202
    assert DeviceTeamMembership.objects(device_id=mate_id, team_code=code).first().role == 'captain'
    # Erasure hands ownership to the captain (S25-1x-1); an unowned team (e.g. one
    # whose last member left before the captain joined) is still claimable by it.
    Team.objects(code=code).update_one(unset__owner_device_id=True)

    response = client.post(f'/teams/{code}/claim', headers=mate)
    assert response.status_code == 200
    assert response.get_json() == {'claimed': True, 'is_owner': True}
    assert client.patch(f'/teams/{code}', json={'name': 'Renamed'}, headers=mate).status_code == 200


def test_erasing_the_owner_hands_a_legacy_team_to_the_later_joined_captain(client):
    # Review S25-1x-1: erasure hands ownership over the same way leaving does.
    original_id, original = _headers()
    _legacy_team('PIPERS', original_id)
    run_v3_migration()
    assert client.post('/teams/PIPERS/claim', headers=original).status_code == 200
    later_id, later = _headers()
    DeviceTeamMembership(device_id=later_id, team_code='PIPERS').save()  # approved later

    assert client.delete(f'/devices/{original_id}', headers=original).status_code == 202
    assert DeviceTeamMembership.objects(device_id=later_id, team_code='PIPERS').first().role == 'captain'
    assert Team.objects(code='PIPERS').first().owner_device_id == later_id
    assert client.patch('/teams/PIPERS', json={'name': 'Renamed'}, headers=later).status_code == 200


def _stale_leaver_after_migration(code):
    """A device that left a migrated team the pre-#54 way: row gone, Player.team_code kept."""
    stayer_id, leaver_id = new_uuid(), new_uuid()
    _legacy_team(code, stayer_id, leaver_id)
    default_team_player(leaver_id, code)
    run_v3_migration()
    DeviceTeamMembership.objects(device_id=leaver_id, team_code=code).delete()
    return leaver_id


def test_rerunning_migration_does_not_readmit_a_device_that_left(client):
    # Review S23-1: the player backfill is for teams not yet migrated only.
    leaver_id = _stale_leaver_after_migration('SWANS')
    assert run_v3_migration()['memberships_created_from_players'] == 0
    assert DeviceTeamMembership.objects(device_id=leaver_id, team_code='SWANS').first() is None


def test_migration_clears_a_default_team_with_no_membership_row(client):
    leaver_id = _stale_leaver_after_migration('CRANES')
    summary = run_v3_migration()
    assert summary['stale_default_teams_cleared'] == 1
    assert Player.objects(device_id=leaver_id).first().team_code is None


def test_migration_keeps_a_default_team_backed_by_a_membership_row(client):
    member_id = new_uuid()
    Team(code='HERONS', name='Legacy FC').save()
    default_team_player(member_id, 'HERONS')  # V1 member, no row yet
    summary = run_v3_migration()
    assert summary['memberships_created_from_players'] == 1
    assert summary['memberships_created_per_team'] == {'HERONS': 1}
    assert summary['stale_default_teams_cleared'] == 0
    assert Player.objects(device_id=member_id).first().team_code == 'HERONS'
    assert DeviceTeamMembership.objects(device_id=member_id, team_code='HERONS').first() is not None


def test_migration_prints_memberships_created_per_team(client, capsys):
    Team(code='WRENS', name='Legacy FC').save()
    default_team_player(new_uuid(), 'WRENS')
    output = migrate_with_cli(capsys)
    assert f'team {team_label("WRENS", "Legacy FC")}:' in output
    assert output.count('create membership: device ') == 1
    assert 'memberships_created_from_players: 1' in output


def test_skip_first_run_backfill_flag_leaves_default_team_players_out(client, capsys):
    original_id, player_only_id = new_uuid(), new_uuid()
    _legacy_team('LARKS', original_id)
    Player(device_id=player_only_id, team_code='LARKS').save()  # V1 link only

    output = migrate_with_cli(capsys, ['--skip-first-run-backfill'])

    assert 'memberships_created_from_players: 0' in output
    assert 'stale_default_teams_cleared: 1' in output
    assert DeviceTeamMembership.objects(device_id=player_only_id, team_code='LARKS').first() is None
    assert Player.objects(device_id=player_only_id).first().team_code is None
    assert Team.objects(code='LARKS').first().legacy_member_device_ids == [original_id]


def test_skip_flag_lists_legacy_teams_left_without_members(capsys):
    # Review S25-2x-1: a legacy team whose only members were default-team
    # players has no captain after the strict cut; the run must name it.
    Team(code='WRENS').save()
    Player(device_id=new_uuid(), team_code='WRENS').save()

    output = migrate_with_cli(capsys, ['--skip-first-run-backfill'])

    assert f'legacy_teams_without_members: {team_label("WRENS", None)}' in output
    assert 'WRENS' not in output


def test_default_team_alone_no_longer_grants_membership(client):
    # Review S23-1: after migrate_v3 every real member has a row, so a stale
    # Player.team_code is not access.
    leaver_id = _stale_leaver_after_migration('ROBINS')
    Player.objects(device_id=leaver_id).update_one(set__team_code='ROBINS')
    response = client.get('/teams/ROBINS', headers={'X-Device-ID': leaver_id})
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_a_member'}


def test_migration_hands_a_departed_owners_team_to_the_captain(client):
    # Review S31-M2: an owner who left under PR #14 kept owner_device_id with no
    # row; the migration gives the team to its captain so consent can be raised.
    departed_id, captain_id, mate_id = new_uuid(), new_uuid(), new_uuid()
    _legacy_team('GULLS', captain_id, mate_id)
    Team.objects(code='GULLS').update_one(set__owner_device_id=departed_id)
    _legacy_team('TERNS')
    Team.objects(code='TERNS').update_one(set__owner_device_id=departed_id)
    staying_owner_id = new_uuid()
    _legacy_team('DOVES', new_uuid(), staying_owner_id)
    Team.objects(code='DOVES').update_one(set__owner_device_id=staying_owner_id)

    summary = run_v3_migration()

    assert Team.objects(code='GULLS').first().owner_device_id == captain_id
    assert Team.objects(code='TERNS').first().owner_device_id is None
    assert Team.objects(code='DOVES').first().owner_device_id == staying_owner_id
    assert summary['owners_handed_to_captain'] == 2
    response = client.patch('/teams/GULLS', json={'requires_consent': True},
                            headers={'X-Device-ID': captain_id})
    assert response.status_code == 200
    assert run_v3_migration()['owners_handed_to_captain'] == 0


def test_memberless_team_from_post_teams_still_makes_first_joiner_captain(client):
    code = create_team(client)  # created via POST /teams, then left memberless and unowned
    joiner_id, joiner = _headers()
    response = _join(client, joiner_id, joiner, code)
    assert response.status_code == 201
    assert DeviceTeamMembership.objects(device_id=joiner_id, team_code=code).first().role == 'captain'
    run_v3_migration()
    team = Team.objects(code=code).first()
    assert team.join_policy == 'open'
    assert team.legacy_member_device_ids is None
