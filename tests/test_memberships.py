"""Tests for match_tracks.memberships (V2 §6): join/leave/list teams,
actor-rule authorization (including admin + X-Device-ID semantics from
match_tracks.auth.effective_device_id), and the is_member helper.

Device uuids and team codes in this file are prefixed with ``memtest-`` to
avoid colliding with fixtures created by other test files running in the
same process.
"""

import uuid as uuid_module
from datetime import datetime

from flask import jsonify

from match_tracks.auth import auth, device_auth_required, effective_device_id
from match_tracks.memberships import is_member
from match_tracks.models import DeviceTeamMembership, Player, Team
from tests.helpers import create_team


def _register_effective_device_id_route(app, decorator=None):
    """Register a throwaway route that echoes effective_device_id()."""
    name = f'effective_device_id_route_{uuid_module.uuid4().hex}'
    path = f'/__test__/{name}/'

    def view():
        return jsonify({'effective_device_id': effective_device_id()})

    view.__name__ = name
    handler = (decorator or auth.login_required)(view)
    app.add_url_rule(path, endpoint=name, view_func=handler, methods=['GET'])
    return path


# --- join / rejoin --------------------------------------------------------

def test_join_team_creates_membership(client, device_key):
    device_uuid = '3905b5c1-a5e1-50b1-9f3f-77722c58257d'
    headers = device_key('memtest-join-key', device_uuid)
    team_code = create_team(client)

    response = client.post(f'/devices/{device_uuid}/teams', json={'team_code': team_code},
                            headers=headers)
    assert response.status_code == 201
    assert response.get_json()['joined'] is True

    membership = DeviceTeamMembership.objects(device_id=device_uuid, team_code=team_code).first()
    assert membership is not None

    team = Team.objects(code=team_code).first()
    assert team is not None
    assert team.name is None


def test_join_unknown_team_code_returns_404_and_creates_nothing(client, device_key):
    device_uuid = '3905b5c1-a5e1-50b1-9f3f-77722c58257e'
    headers = device_key('memtest-unknown-key', device_uuid)

    response = client.post(f'/devices/{device_uuid}/teams', json={'team_code': 'NOSUCHCODE'},
                           headers=headers)
    assert response.status_code == 404
    assert response.get_json() == {'reason': 'team_not_found'}
    assert Team.objects(code='NOSUCHCODE').first() is None
    assert DeviceTeamMembership.objects(device_id=device_uuid).first() is None


def test_rejoin_team_returns_200_joined_false(client, device_key):
    device_uuid = '491463ab-4624-52e5-9cb5-97afa9153ebc'
    headers = device_key('memtest-rejoin-key', device_uuid)
    team_code = create_team(client)

    first_response = client.post(f'/devices/{device_uuid}/teams', json={'team_code': team_code},
                                  headers=headers)
    assert first_response.status_code == 201

    second_response = client.post(f'/devices/{device_uuid}/teams', json={'team_code': team_code},
                                   headers=headers)
    assert second_response.status_code == 200
    assert second_response.get_json()['joined'] is False


def test_join_team_missing_team_code_returns_400(client, device_key):
    device_uuid = '2744dca6-445e-5405-9337-6942a0378e4e'
    headers = device_key('memtest-missing-team-code-key', device_uuid)

    response = client.post(f'/devices/{device_uuid}/teams', json={}, headers=headers)
    assert response.status_code == 400


# --- list ------------------------------------------------------------------

def test_list_teams_returns_team_name_and_joined_at_sorted(client, device_key):
    device_uuid = '43cf9b66-bae9-5b18-bc41-f652a80048e3'
    headers = device_key('memtest-list-key', device_uuid)

    Team(code='memtest-list-team-a', name='Team Alpha', join_policy='open').save()
    Team(code='memtest-list-team-b', name='Team Beta', join_policy='open').save()

    assert client.post(f'/devices/{device_uuid}/teams',
                        json={'team_code': 'memtest-list-team-a'}, headers=headers).status_code == 201
    assert client.post(f'/devices/{device_uuid}/teams',
                        json={'team_code': 'memtest-list-team-b'}, headers=headers).status_code == 201

    # Force a deterministic joined_at ordering regardless of clock resolution.
    membership_a = DeviceTeamMembership.objects(device_id=device_uuid,
                                                 team_code='memtest-list-team-a').first()
    membership_a.joined_at = datetime(2026, 1, 1)
    membership_a.save()
    membership_b = DeviceTeamMembership.objects(device_id=device_uuid,
                                                 team_code='memtest-list-team-b').first()
    membership_b.joined_at = datetime(2026, 2, 1)
    membership_b.save()

    list_response = client.get(f'/devices/{device_uuid}/teams', headers=headers)
    assert list_response.status_code == 200
    teams = list_response.get_json()['teams']

    assert [team['team_code'] for team in teams] == ['memtest-list-team-a', 'memtest-list-team-b']
    assert teams[0]['team_name'] == 'Team Alpha'
    assert teams[1]['team_name'] == 'Team Beta'
    assert teams[0]['joined_at'] == '2026-01-01T00:00:00Z'
    assert teams[1]['joined_at'] == '2026-02-01T00:00:00Z'


# --- delete ------------------------------------------------------------------

def test_delete_membership_removes_and_is_idempotent(client, device_key):
    device_uuid = 'e96b2027-f8c9-511e-8e41-29b9351f301c'
    headers = device_key('memtest-delete-key', device_uuid)
    team_code = create_team(client)

    join_response = client.post(f'/devices/{device_uuid}/teams', json={'team_code': team_code},
                                 headers=headers)
    assert join_response.status_code == 201

    first_delete = client.delete(f'/devices/{device_uuid}/teams/{team_code}', headers=headers)
    assert first_delete.status_code == 204
    assert DeviceTeamMembership.objects(device_id=device_uuid, team_code=team_code).first() is None

    second_delete = client.delete(f'/devices/{device_uuid}/teams/{team_code}', headers=headers)
    assert second_delete.status_code == 204


# --- actor rule --------------------------------------------------------------

def test_actor_rule_forbids_other_device_for_post_get_delete(client, device_key):
    device_a_headers = device_key('memtest-actor-a-key', '8b3beed1-8e6a-5669-aba5-4468e3689ac6')
    device_b_uuid = 'ac927c7d-822b-599c-906f-b9892ecc433e'

    post_response = client.post(f'/devices/{device_b_uuid}/teams',
                                 json={'team_code': 'memtest-actor-team'}, headers=device_a_headers)
    assert post_response.status_code == 403
    assert post_response.get_json() == {'reason': 'not_your_device'}

    get_response = client.get(f'/devices/{device_b_uuid}/teams', headers=device_a_headers)
    assert get_response.status_code == 403
    assert get_response.get_json() == {'reason': 'not_your_device'}

    delete_response = client.delete(f'/devices/{device_b_uuid}/teams/memtest-actor-team',
                                     headers=device_a_headers)
    assert delete_response.status_code == 403
    assert delete_response.get_json() == {'reason': 'not_your_device'}


def test_actor_rule_admin_key_cannot_act_for_any_device(client, bare_client, admin_headers):
    device_uuid = 'b9872de8-b815-56ef-87f2-81ddff67fcb4'
    response = bare_client.post(f'/devices/{device_uuid}/teams',
                                json={'team_code': create_team(client)}, headers=admin_headers)
    assert response.status_code == 426


def test_effective_device_id_admin_ignores_x_device_id_header(app, client, admin_headers):
    path = _register_effective_device_id_route(app)

    response = client.get(path, headers={**admin_headers, 'X-Device-ID': 'E5F582ED-023B-5C57-8E1B-977AD2973720'})
    assert response.status_code == 200
    assert response.get_json()['effective_device_id'] is None


def test_effective_device_id_admin_without_header_is_none(app, client, admin_headers):
    path = _register_effective_device_id_route(app)

    response = client.get(path, headers=admin_headers)
    assert response.get_json()['effective_device_id'] is None


def test_device_key_for_another_device_is_refused(app, bare_client, device_key):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    path = _register_effective_device_id_route(app, device_auth_required)
    device_key('memtest-mismatch-key', '724b2944-dd74-5cfd-a91b-76c7d6552e4f')

    response = bare_client.get(path, headers={'Authorization': 'APIKey memtest-mismatch-key',
                                              'X-Device-ID': '46872e78-9c89-5d2b-8658-a32f21ab3946'})
    assert response.status_code == 426


def test_effective_device_id_device_key_header_agrees(app, client, device_key):
    path = _register_effective_device_id_route(app, device_auth_required)
    headers = device_key('memtest-agree-key', 'edb004f7-82fc-51cf-9819-85326955bf0a')

    response = client.get(path, headers={**headers, 'X-Device-ID': 'edb004f7-82fc-51cf-9819-85326955bf0a'})
    assert response.get_json()['effective_device_id'] == 'edb004f7-82fc-51cf-9819-85326955bf0a'


# --- is_member ---------------------------------------------------------------

def test_is_member_true_via_membership_row(app):
    with app.app_context():
        DeviceTeamMembership(device_id='memtest-ismember-row', team_code='memtest-ismember-team').save()
        assert is_member('memtest-ismember-row', 'memtest-ismember-team') is True


def test_is_member_false_via_legacy_player_team_code_only(app):
    # migrate_v3 gives real default-team members a row; the code alone is not access.
    with app.app_context():
        Player(device_id='memtest-ismember-legacy', team_code='memtest-ismember-legacy-team').save()
        assert is_member('memtest-ismember-legacy', 'memtest-ismember-legacy-team') is False


def test_is_member_false_when_no_membership_or_legacy_team(app):
    with app.app_context():
        assert is_member('memtest-ismember-none', 'memtest-ismember-none-team') is False
