"""Operator team moderation: PATCH /operator/teams/<code> (guideline 1.2).

Admin APIKey only. Renames/archives any team, writes an AuditLog row per change,
and locks the changed field against owner/captain edits until an operator clears it.
"""

import pytest

from match_tracks.models import AuditLog, Team
from tests.helpers import create_team

OWNER_DEVICE = 'c3f0a7e2-5b1d-4c8e-9f2a-1d2e3f4a5b6c'
OTHER_DEVICE = 'd4e1b8f3-6c2e-4d9f-8a3b-2e3f4a5b6c7d'


def _owned_team(client, device_key, membership, name='Rude Name FC'):
    headers = device_key('opmod-owner-key', OWNER_DEVICE)
    code = create_team(client, headers, name=name)
    membership(OWNER_DEVICE, code)
    return headers, code


def test_operator_renames_team_and_audits(client, bare_client, admin_headers,
                                          device_key, membership):
    owner_headers, code = _owned_team(client, device_key, membership)

    response = bare_client.patch(f'/operator/teams/{code}',
                                 json={'name': 'Team 1', 'reason': 'abusive name'},
                                 headers=admin_headers)

    assert response.status_code == 200
    body = response.get_json()['team']
    assert body['name'] == 'Team 1'
    assert body['name_locked_by_operator'] is True
    assert Team.objects(code=code).first().name == 'Team 1'
    entry = AuditLog.objects(team_code=code, action='operator_team_renamed').first()
    assert entry is not None
    assert 'reason=abusive name' in entry.detail
    assert entry.request_id


def test_owner_and_captain_cannot_rename_after_operator_lock(
        client, bare_client, admin_headers, device_key, membership):
    owner_headers, code = _owned_team(client, device_key, membership)
    bare_client.patch(f'/operator/teams/{code}', json={'name': 'Team 1'},
                      headers=admin_headers)

    owner_patch = client.patch(f'/teams/{code}', json={'name': 'Rude Again'},
                               headers=owner_headers)
    assert owner_patch.status_code == 403
    assert owner_patch.get_json() == {'reason': 'name_locked_by_operator'}

    captain_put = client.put(f'/teams/{code}', json={'name': 'Rude Again'},
                             headers=owner_headers)
    assert captain_put.status_code == 403
    assert captain_put.get_json() == {'reason': 'name_locked_by_operator'}
    assert Team.objects(code=code).first().name == 'Team 1'

    # Owner may still change other fields.
    consent = client.patch(f'/teams/{code}', json={'requires_consent': True},
                           headers=owner_headers)
    assert consent.status_code == 200


def test_unlock_name_restores_owner_rename(client, bare_client, admin_headers,
                                           device_key, membership):
    owner_headers, code = _owned_team(client, device_key, membership)
    bare_client.patch(f'/operator/teams/{code}', json={'name': 'Team 1'},
                      headers=admin_headers)

    unlocked = bare_client.patch(f'/operator/teams/{code}', json={'unlock_name': True},
                                 headers=admin_headers)
    assert unlocked.status_code == 200
    assert unlocked.get_json()['team']['name_locked_by_operator'] is False
    assert AuditLog.objects(team_code=code,
                            action='operator_team_name_unlocked').count() == 1

    renamed = client.patch(f'/teams/{code}', json={'name': 'Fine Name'},
                           headers=owner_headers)
    assert renamed.status_code == 200


def test_operator_archive_locks_against_owner_unarchive(
        client, bare_client, admin_headers, device_key, membership):
    owner_headers, code = _owned_team(client, device_key, membership)

    archived = bare_client.patch(f'/operator/teams/{code}', json={'archived': True},
                                 headers=admin_headers)
    assert archived.status_code == 200
    assert Team.objects(code=code).first().archived is True
    assert AuditLog.objects(team_code=code, action='operator_team_archived').count() == 1

    owner_unarchive = client.patch(f'/teams/{code}', json={'archived': False},
                                   headers=owner_headers)
    assert owner_unarchive.status_code == 403
    assert owner_unarchive.get_json() == {'reason': 'archived_by_operator'}

    joiner_headers = device_key('opmod-joiner-key', OTHER_DEVICE)
    join = client.post(f'/devices/{OTHER_DEVICE}/teams', json={'team_code': code},
                       headers=joiner_headers)
    assert join.status_code == 409

    restored = bare_client.patch(f'/operator/teams/{code}', json={'archived': False},
                                 headers=admin_headers)
    assert restored.status_code == 200
    assert Team.objects(code=code).first().archived is False
    assert AuditLog.objects(team_code=code, action='operator_team_unarchived').count() == 1


def test_operator_route_rejects_device_credentials(client, device_key, membership):
    owner_headers, code = _owned_team(client, device_key, membership)
    response = client.patch(f'/operator/teams/{code}', json={'name': 'Mine'},
                            headers=owner_headers)
    assert response.status_code in (401, 403)
    assert Team.objects(code=code).first().name == 'Rude Name FC'


def test_operator_route_requires_credentials(bare_client, client, device_key, membership):
    _, code = _owned_team(client, device_key, membership)
    assert bare_client.patch(f'/operator/teams/{code}',
                             json={'name': 'X'}).status_code == 401


@pytest.mark.parametrize('body,reason', [
    ({}, 'nothing_to_change'),
    ({'reason': 'only a reason'}, 'nothing_to_change'),
    ({'name': 5}, 'invalid_name'),
    ({'archived': 'yes'}, 'invalid_archived'),
])
def test_operator_route_validates_body(bare_client, admin_headers, client,
                                       device_key, membership, body, reason):
    _, code = _owned_team(client, device_key, membership)
    response = bare_client.patch(f'/operator/teams/{code}', json=body,
                                 headers=admin_headers)
    assert response.status_code == 400
    assert response.get_json()['reason'] == reason


def test_operator_route_unknown_team(bare_client, admin_headers):
    response = bare_client.patch('/operator/teams/NOPE2345', json={'name': 'X'},
                                 headers=admin_headers)
    assert response.status_code == 404


def test_operator_route_resolves_rotated_current_code(bare_client, admin_headers,
                                                      client, device_key, membership):
    _, code = _owned_team(client, device_key, membership)
    team = Team.objects(code=code).first()
    team.current_code = 'NEWC0DE9'
    team.save()
    response = bare_client.patch('/operator/teams/NEWC0DE9', json={'name': 'Team 1'},
                                 headers=admin_headers)
    assert response.status_code == 200
    assert Team.objects(code=code).first().name == 'Team 1'


def test_operator_audit_row_ignores_a_spoofed_device_header(client, bare_client, admin_headers,
                                                            device_key, membership):
    """S10-02: X-Device-ID on an operator request is an unauthenticated claim."""
    _, code = _owned_team(client, device_key, membership)
    spoofed = '99999999-9999-4999-8999-999999999999'

    response = bare_client.patch(f'/operator/teams/{code}', json={'name': 'Team 2'},
                                 headers={**admin_headers, 'X-Device-ID': spoofed})

    assert response.status_code == 200
    entry = AuditLog.objects(team_code=code, action='operator_team_renamed').first()
    assert entry.actor_device is None
    assert 'operator=bob' in entry.detail
    assert spoofed not in (entry.detail or '')


def test_operator_secret_revocation_audit_has_no_claimed_device(
        bare_client, admin_headers, issue_device_secret):
    victim = '88888888-8888-4888-8888-888888888888'
    issue_device_secret(victim)
    spoofed = '99999999-9999-4999-8999-999999999999'
    response = bare_client.delete(f'/devices/{victim}/secret',
                                  headers={**admin_headers, 'X-Device-ID': spoofed})
    assert response.status_code == 204
    entry = AuditLog.objects(action='device_secret_revoked').first()
    assert entry.actor_device is None
    assert entry.subject_device_id == victim
    assert entry.detail == 'admin:bob'
