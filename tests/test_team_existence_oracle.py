"""Team-scoped routes answer a non-member exactly as they answer a code that
names no team, so probing codes cannot reveal which teams exist.

The contract documents ``403 not_a_member`` for non-members, so a missing team
gets the same 403 (with the route's own reason on captain/coach/owner routes).
Joining (``POST /devices/<id>/teams``) still answers ``404 team_not_found``;
claim, like every other team route, answers a missing team ``403 not_a_member``.
"""

import pytest

from match_tracks.models import DeviceTeamMembership, Team
from tests.helpers import grant_team_features

CAPTAIN = '0a0c0000-0000-4000-8000-00000000000c'
OUTSIDER = '0a0c0000-0000-4000-8000-00000000000d'
EXISTING = 'ORACLE-REAL'
MISSING = 'ORACLE-NONE'

ROUTES = [
    ('get', '/teams/{code}', None),
    ('put', '/teams/{code}', {'name': 'New name'}),
    ('put', '/teams/{code}/join-policy', {'join_policy': 'open'}),
    ('delete', '/teams/{code}/members/some-member', None),
    ('post', '/teams/{code}/members/some-member/restore', None),
    ('post', '/teams/{code}/captain', {'member_id': 'some-member'}),
    ('put', '/teams/{code}/members/some-member/role', {'role': 'player'}),
    ('post', '/teams/{code}/code', None),
    ('get', '/teams/{code}/lineup', None),
    ('put', '/teams/{code}/lineup', {'slots': []}),
    ('get', '/teams/{code}/next', None),
    ('put', '/teams/{code}/next', {'entries': []}),
    ('get', '/teams/{code}/matches', None),
    ('get', '/teams/{code}/requests', None),
    ('post', '/teams/{code}/requests/some-member', {'accept': True}),
    ('patch', '/teams/{code}', {'name': 'New name'}),
    ('delete', '/teams/{code}', None),
    ('post', '/teams/{code}/claim', None),
    ('get', '/teams/{code}/formation', None),
    ('get', '/teams/{code}/events', None),
    ('get', '/teams/{code}/live', None),
    ('get', '/teams/{code}/stats', None),
]


@pytest.fixture()
def existing_team(app):
    Team(code=EXISTING, owner_device_id=CAPTAIN).save()
    DeviceTeamMembership(device_id=CAPTAIN, team_code=EXISTING, role='captain',
                         member_id='captain-member').save()


def _call(client, method, path, body):
    return getattr(client, method)(path, headers={'X-Device-ID': OUTSIDER}, json=body)


@pytest.mark.parametrize('method,path,body', ROUTES)
def test_missing_team_looks_like_a_team_the_caller_is_not_in(
        client, existing_team, method, path, body):
    existing = _call(client, method, path.format(code=EXISTING), body)
    missing = _call(client, method, path.format(code=MISSING), body)
    assert existing.status_code == 403
    assert (missing.status_code, missing.get_json()) == \
        (existing.status_code, existing.get_json())


def test_attach_team_subscription_to_missing_team_looks_like_foreign_team(
        client, existing_team):
    grant_team_features(None, device_id=OUTSIDER, original_transaction_id='otx-oracle')
    responses = [
        client.put(f'/devices/{OUTSIDER}/entitlements/otx-oracle/team',
                   headers={'X-Device-ID': OUTSIDER}, json={'team_code': code})
        for code in (EXISTING, MISSING)]
    assert [response.status_code for response in responses] == [403, 403]
    assert responses[0].get_json() == responses[1].get_json()


def test_join_still_distinguishes_a_missing_team(client):
    response = client.post(f'/devices/{OUTSIDER}/teams', headers={'X-Device-ID': OUTSIDER},
                           json={'team_code': MISSING})
    assert response.status_code == 404
    assert response.get_json()['reason'] == 'team_not_found'
