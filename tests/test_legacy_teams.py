"""Legacy teams (from before server-minted codes) after the V3 migration.

Their codes were chosen by clients and are guessable, so ``migrate_v3`` moves
them to ``join_policy: approval`` and records who belonged to them then. Only
those original members may claim an unowned legacy team or take a memberless
legacy team's captain seat; teams made by ``POST /teams`` are unaffected.
"""

from match_tracks.migrate_v3 import run_v3_migration
from match_tracks.models import DeviceTeamMembership, JoinRequest, Player, Team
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


def test_migration_moves_legacy_teams_to_approval_and_records_members(client):
    original_id, original = _headers()
    default_team_id = new_uuid()
    _legacy_team('ROVERS', original_id)
    Player(device_id=default_team_id, team_code='ROVERS').save()  # V1 default team
    new_team_code = create_team(client, original, join_policy='open')

    run_v3_migration()

    legacy = Team.objects(code='ROVERS').first()
    assert legacy.join_policy == 'approval'
    assert sorted(legacy.legacy_member_device_ids) == sorted([original_id, default_team_id])
    new_team = Team.objects(code=new_team_code).first()
    assert new_team.join_policy == 'open'
    assert new_team.legacy_member_device_ids is None

    # Idempotent: a second run changes nothing, and a later member is not added.
    DeviceTeamMembership(device_id=new_uuid(), team_code='ROVERS').save()
    assert run_v3_migration()['legacy_teams_moved_to_approval'] == 0
    assert sorted(Team.objects(code='ROVERS').first().legacy_member_device_ids) == sorted(
        [original_id, default_team_id])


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


def test_captain_may_claim_a_post_teams_team_whose_owner_erased_their_device(client):
    # Review S25-1: the original-member rule is for legacy teams only.
    owner_id, owner = _headers()
    code = create_team(client, owner, join_policy='open')
    mate_id, mate = _headers()
    assert _join(client, mate_id, mate, code).status_code == 201
    assert client.delete(f'/devices/{owner_id}', headers=owner).status_code == 202
    assert Team.objects(code=code).first().owner_device_id is None
    assert DeviceTeamMembership.objects(device_id=mate_id, team_code=code).first().role == 'captain'

    response = client.post(f'/teams/{code}/claim', headers=mate)
    assert response.status_code == 200
    assert response.get_json() == {'claimed': True, 'is_owner': True}
    assert client.patch(f'/teams/{code}', json={'name': 'Renamed'}, headers=mate).status_code == 200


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
