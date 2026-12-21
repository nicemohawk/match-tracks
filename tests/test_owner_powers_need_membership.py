"""Owner powers lapse with membership; the consent gate only ever tightens.

``Team.owner_device_id`` survives the owner leaving or being removed, so owner
checks also require an active membership in the team. ``requires_consent``
may only be raised, and only by the captain: lowering it would expose a
minors' team, so it is refused for everyone.
"""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import DeviceTeamMembership, Entitlement, Team
from tests.helpers import create_team, grant_team_features, new_uuid
from tests.test_entitlements_v4 import transaction_jws

TEAM_YEARLY = 'com.nicemohawk.MatchTracker.team.yearly'


def _member_id(device_id, code):
    return DeviceTeamMembership.objects(device_id=device_id, team_code=code).first().member_id


@pytest.fixture()
def owned_team(client):
    owner_id, mate_id = new_uuid(), new_uuid()
    owner, mate = {'X-Device-ID': owner_id}, {'X-Device-ID': mate_id}
    code = create_team(client, owner, name='Owners FC', join_policy='open')
    assert client.post(f'/devices/{mate_id}/teams', json={'team_code': code},
                       headers=mate).status_code == 201
    return {'code': code, 'owner_id': owner_id, 'owner': owner,
            'mate_id': mate_id, 'mate': mate}


def _hand_captaincy_to_mate(client, team):
    assert client.post(f"/teams/{team['code']}/captain",
                       json={'member_id': _member_id(team['mate_id'], team['code'])},
                       headers=team['owner']).status_code == 204


def _owner_leaves(client, team):
    assert client.delete(f"/devices/{team['owner_id']}/teams/{team['code']}",
                         headers=team['owner']).status_code == 204


def _owner_is_removed(client, team):
    _hand_captaincy_to_mate(client, team)
    owner_member_id = _member_id(team['owner_id'], team['code'])
    assert client.delete(f"/teams/{team['code']}/members/{owner_member_id}",
                         headers=team['mate']).status_code == 204


DEPARTURES = {'left': _owner_leaves, 'removed': _owner_is_removed}


def _rename(client, team):
    return client.patch(f"/teams/{team['code']}", json={'name': 'Hijacked'},
                        headers=team['owner'])


def _archive_by_patch(client, team):
    return client.patch(f"/teams/{team['code']}", json={'archived': True},
                        headers=team['owner'])


def _archive_by_delete(client, team):
    return client.delete(f"/teams/{team['code']}", headers=team['owner'])


def _lower_consent(client, team):
    return client.patch(f"/teams/{team['code']}", json={'requires_consent': False},
                        headers=team['owner'])


def _attach_subscription(client, team):
    grant_team_features(None, device_id=team['owner_id'], original_transaction_id='otid-owner')
    return client.put(f"/devices/{team['owner_id']}/entitlements/otid-owner/team",
                      json={'team_code': team['code']}, headers=team['owner'])


POWERS = {
    'rename': (_rename, 'not_team_owner'),
    'archive_by_patch': (_archive_by_patch, 'not_team_owner'),
    'archive_by_delete': (_archive_by_delete, 'not_team_owner'),
    'lower_consent': (_lower_consent, 'not_team_owner'),
    'attach_subscription': (_attach_subscription, 'not_team_captain'),
}


@pytest.mark.parametrize('departure', sorted(DEPARTURES))
@pytest.mark.parametrize('power', sorted(POWERS))
def test_departed_owner_loses_owner_powers(client, owned_team, departure, power):
    Team.objects(code=owned_team['code']).update_one(set__requires_consent=True)
    DEPARTURES[departure](client, owned_team)

    exercise, reason = POWERS[power]
    response = exercise(client, owned_team)
    assert response.status_code == 403, response.get_data(as_text=True)
    assert response.get_json() == {'reason': reason}

    team = Team.objects(code=owned_team['code']).first()
    assert (team.name, team.archived, team.requires_consent) == ('Owners FC', False, True)
    assert Entitlement.objects(team_code=owned_team['code']).count() == 0


@pytest.mark.parametrize('departure', sorted(DEPARTURES))
def test_departed_owner_receipt_does_not_auto_attach(app, client, owned_team, departure,
                                                     monkeypatch):
    monkeypatch.setitem(app.config, 'ENTITLEMENT_ALLOW_UNVERIFIED', True)
    monkeypatch.setitem(app.config, 'ENTITLEMENT_SANDBOX_MAX_DAYS', 3650)
    DEPARTURES[departure](client, owned_team)

    owner_id = owned_team['owner_id']
    response = client.post(f'/devices/{owner_id}/receipt', headers=owned_team['owner'], json={
        'jws': transaction_jws('otid-departed', TEAM_YEARLY, token=owner_id,
                               expires=datetime.utcnow() + timedelta(days=30))})
    assert response.status_code == 200, response.get_data(as_text=True)
    assert Entitlement.objects(original_transaction_id='otid-departed').first().team_code is None


def test_owner_still_member_keeps_owner_powers(client, owned_team):
    _hand_captaincy_to_mate(client, owned_team)
    response = _rename(client, owned_team)
    assert response.status_code == 200
    assert response.get_json()['team']['is_owner'] is True


def _owner_of(code):
    return Team.objects(code=code).first().owner_device_id


def test_owner_leaving_hands_ownership_to_the_captain(client, owned_team):
    _hand_captaincy_to_mate(client, owned_team)
    _owner_leaves(client, owned_team)

    # Rejoining with the unrotated code brings back neither ownership nor archive.
    assert client.post(f"/devices/{owned_team['owner_id']}/teams",
                       json={'team_code': owned_team['code']},
                       headers=owned_team['owner']).status_code == 201
    response = _archive_by_delete(client, owned_team)
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_team_owner'}
    assert Team.objects(code=owned_team['code']).first().archived is False

    archived = client.patch(f"/teams/{owned_team['code']}", json={'archived': True},
                            headers=owned_team['mate'])
    assert archived.status_code == 200
    assert archived.get_json()['team']['archived'] is True
    unarchived = client.patch(f"/teams/{owned_team['code']}", json={'archived': False},
                              headers=owned_team['mate'])
    assert unarchived.status_code == 200
    assert unarchived.get_json()['team']['archived'] is False
    assert _owner_of(owned_team['code']) == owned_team['mate_id']


def test_captain_owner_leaving_hands_ownership_to_the_new_captain(client, owned_team):
    _owner_leaves(client, owned_team)
    assert _owner_of(owned_team['code']) == owned_team['mate_id']


def test_removed_owner_hands_ownership_to_the_captain(client, owned_team):
    _owner_is_removed(client, owned_team)
    assert _owner_of(owned_team['code']) == owned_team['mate_id']


def test_last_member_leaving_leaves_the_team_unowned(client, owned_team):
    assert client.delete(f"/devices/{owned_team['mate_id']}/teams/{owned_team['code']}",
                         headers=owned_team['mate']).status_code == 204
    assert _owner_of(owned_team['code']) == owned_team['owner_id']  # a non-owner left
    _owner_leaves(client, owned_team)
    assert _owner_of(owned_team['code']) is None


def test_only_the_captain_may_claim_a_team_left_unowned(client, owned_team):
    code = owned_team['code']
    assert client.delete(f"/devices/{owned_team['mate_id']}/teams/{code}",
                         headers=owned_team['mate']).status_code == 204
    _owner_leaves(client, owned_team)
    captain_id, player_id = new_uuid(), new_uuid()
    for device_id in (captain_id, player_id):
        assert client.post(f'/devices/{device_id}/teams', json={'team_code': code},
                           headers={'X-Device-ID': device_id}).status_code == 201

    refused = client.post(f'/teams/{code}/claim', headers={'X-Device-ID': player_id})
    assert refused.status_code == 403
    assert refused.get_json() == {'reason': 'not_captain'}
    claimed = client.post(f'/teams/{code}/claim', headers={'X-Device-ID': captain_id})
    assert claimed.get_json() == {'claimed': True, 'is_owner': True}
    assert _owner_of(code) == captain_id


def test_captain_may_claim_a_team_whose_owner_left_before_the_handover_existed(
        client, owned_team):
    # Review S31-M2: an owner who left under PR #14 kept owner_device_id with
    # no membership row, so the team must read as unowned to its captain.
    code = owned_team['code']
    DeviceTeamMembership.objects(device_id=owned_team['owner_id'], team_code=code).delete()
    DeviceTeamMembership.objects(device_id=owned_team['mate_id'], team_code=code).update_one(
        set__role='captain')
    assert _owner_of(code) == owned_team['owner_id']

    claimed = client.post(f'/teams/{code}/claim', headers=owned_team['mate'])
    assert claimed.status_code == 200
    assert claimed.get_json() == {'claimed': True, 'is_owner': True}
    assert _owner_of(code) == owned_team['mate_id']
    raised = client.patch(f'/teams/{code}', json={'requires_consent': True},
                          headers=owned_team['mate'])
    assert raised.status_code == 200


def test_claim_is_refused_while_the_owner_is_still_a_member(client, owned_team):
    _hand_captaincy_to_mate(client, owned_team)
    response = client.post(f"/teams/{owned_team['code']}/claim", headers=owned_team['mate'])
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'already_owned'}


def test_captain_owner_may_raise_consent(client, owned_team):
    unchanged = _lower_consent(client, owned_team)  # already off: a no-op
    assert unchanged.status_code == 200

    raised = client.patch(f"/teams/{owned_team['code']}", json={'requires_consent': True},
                          headers=owned_team['owner'])
    assert raised.status_code == 200
    assert raised.get_json()['team']['requires_consent'] is True
    assert Team.objects(code=owned_team['code']).first().requires_consent is True


def test_lowering_consent_is_refused(client, owned_team):
    Team.objects(code=owned_team['code']).update_one(set__requires_consent=True)

    response = client.patch(f"/teams/{owned_team['code']}",
                            json={'requires_consent': False, 'name': 'Renamed'},
                            headers=owned_team['owner'])
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'consent_cannot_be_lowered'}
    team = Team.objects(code=owned_team['code']).first()
    assert (team.requires_consent, team.name) == (True, 'Owners FC')


def test_owner_who_is_not_captain_may_not_raise_consent(client, owned_team):
    _hand_captaincy_to_mate(client, owned_team)

    response = client.patch(f"/teams/{owned_team['code']}", json={'requires_consent': True},
                            headers=owned_team['owner'])
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_captain'}
    assert Team.objects(code=owned_team['code']).first().requires_consent is False
