"""A JSON body that is not an object (list, string, number) is a 400, never a 500.

Routes that read named parameters from the body answer a well-formed body that
is not an object with ``400 {"reason": "invalid_json_body"}``; ``null`` is
treated like an empty body. Each case below is set up so the request reaches the
body (the caller is the captain and owner of the team, admin routes get the
admin key).
"""

import json

import pytest

from helpers import new_uuid
from match_tracks.models import (ContentReport, DeviceTeamMembership, Entitlement, JoinRequest,
                                 Match, MatchEvent, Team)

DEVICE = '0b0d1000-0000-4000-8000-000000000001'
TEAM = 'BODY-TEAM'
NOT_OBJECTS = [['team_code'], 'text', 7, 0, []]

# (method, path, who): every route that reads named parameters from the body.
OBJECT_BODY_ROUTES = [
    ('POST', f'/devices/{DEVICE}/blocks', 'device'),
    ('POST', '/matches/body-match/comments', 'device'),
    ('POST', f'/devices/{DEVICE}/receipt', 'device'),
    ('PUT', f'/devices/{DEVICE}/entitlements/body-otid/team', 'device'),
    ('POST', f'/devices/{DEVICE}/entitlements/body-otid/transfer', 'device'),
    ('POST', '/operator/entitlements/body-otid/payer', 'admin'),
    ('POST', '/appstore/notifications', 'anonymous'),
    ('POST', '/matches/body-match/events/body-event/annotation', 'device'),
    ('POST', f'/devices/{DEVICE}/live', 'device'),
    ('POST', f'/devices/{DEVICE}/teams', 'device'),
    ('POST', '/devices/{fresh_device}/secret', 'anonymous'),
    ('POST', f'/devices/{DEVICE}/consent', 'device'),
    ('POST', '/teams', 'device'),
    ('POST', '/reports/body-report/review', 'admin'),
    ('POST', '/fields/seed-request', 'device'),
    ('PATCH', f'/teams/{TEAM}', 'device'),
    ('PATCH', f'/operator/teams/{TEAM}', 'admin'),
    ('POST', f'/operator/teams/{TEAM}/captain', 'admin'),
    ('PUT', f'/teams/{TEAM}', 'device'),
    ('PUT', f'/teams/{TEAM}/join-policy', 'device'),
    ('PUT', f'/devices/{DEVICE}/player', 'device'),
    ('POST', f'/teams/{TEAM}/captain', 'device'),
    ('PUT', f'/teams/{TEAM}/members/body-member/role', 'device'),
    ('PUT', f'/teams/{TEAM}/lineup', 'device'),
    ('PUT', f'/teams/{TEAM}/next', 'device'),
]

# Routes that already answered a non-object body with their own 400/422.
OWN_ANSWER_ROUTES = [
    ('POST', f'/devices/{DEVICE}/reports', 'device'),
    ('POST', f'/teams/{TEAM}/requests/body-request', 'device'),
    ('POST', f'/devices/{DEVICE}/sessions/', 'device'),
    ('POST', f'/devices/{DEVICE}/fields/', 'device'),
    ('POST', '/devices/', 'device'),
    ('PUT', f'/devices/{DEVICE}/', 'device'),
]


@pytest.fixture()
def captain_world(app, client, membership):
    """DEVICE captains and owns TEAM, with one match, event, entitlement and report."""
    membership(DEVICE, TEAM)
    DeviceTeamMembership.objects(device_id=DEVICE).update(set__role='captain',
                                                          set__member_id='body-member')
    Team.objects(code=TEAM).update(set__owner_device_id=DEVICE)
    client.post('/devices/', json={'vendor_identifier': DEVICE}, headers={'X-Device-ID': DEVICE})
    Match(uuid='body-match', team_code=TEAM, device_id=DEVICE).save()
    MatchEvent(event_uuid='body-event', match_uuid='body-match', team_code=TEAM,
               device_id=DEVICE).save()
    Entitlement(original_transaction_id='body-otid', device_id=DEVICE, kind='team',
                product_id='com.nicemohawk.MatchTracker.team.yearly').save()
    ContentReport(report_id='body-report', reporter_device_id=DEVICE, target_type='other',
                  reason='spam').save()
    JoinRequest(member_id='body-request', team_code=TEAM, device_id=new_uuid()).save()


def _send(client, bare_client, admin_headers, route, body):
    method, path, who = route
    if who == 'device':
        requester, headers = client, {'X-Device-ID': DEVICE}
    elif who == 'admin':
        requester, headers = client, admin_headers
    else:
        requester, headers = bare_client, {}
    return requester.open(path.format(fresh_device=new_uuid()), method=method, headers=headers,
                          data=json.dumps(body), content_type='application/json')


@pytest.mark.parametrize('body', NOT_OBJECTS, ids=repr)
@pytest.mark.parametrize('route', OBJECT_BODY_ROUTES, ids=lambda route: ' '.join(route[:2]))
def test_a_body_that_is_not_an_object_is_a_400(
        client, bare_client, admin_headers, captain_world, route, body):
    response = _send(client, bare_client, admin_headers, route, body)
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_json_body'}


@pytest.mark.parametrize('route', OBJECT_BODY_ROUTES + OWN_ANSWER_ROUTES,
                         ids=lambda route: ' '.join(route[:2]))
def test_a_null_body_is_answered_like_an_empty_one(
        client, bare_client, admin_headers, captain_world, route):
    assert _send(client, bare_client, admin_headers, route, None).status_code < 500


@pytest.mark.parametrize('body', NOT_OBJECTS, ids=repr)
@pytest.mark.parametrize('route', OWN_ANSWER_ROUTES, ids=lambda route: ' '.join(route[:2]))
def test_routes_with_their_own_answer_still_refuse_a_non_object(
        client, bare_client, admin_headers, captain_world, route, body):
    assert _send(client, bare_client, admin_headers, route, body).status_code in (400, 422)


@pytest.mark.parametrize('new_events', [['not-an-event', 7, None, ['e']], 'text', 7,
                                        {'id': 'e-1'}], ids=repr)
def test_live_new_events_that_are_not_event_objects_are_skipped(
        client, captain_world, new_events):
    response = client.post(f'/devices/{DEVICE}/live', headers={'X-Device-ID': DEVICE}, json={
        'team_code': TEAM, 'match_uuid': 'm-1', 'sequence': 1, 'new_events': new_events})
    assert response.status_code == 204
    assert MatchEvent.objects(match_uuid='m-1').count() == 0


def test_live_event_objects_beside_skipped_items_are_still_stored(client, captain_world):
    response = client.post(f'/devices/{DEVICE}/live', headers={'X-Device-ID': DEVICE}, json={
        'team_code': TEAM, 'match_uuid': 'm-1', 'sequence': 1,
        'new_events': ['junk', {'id': 'e-kept', 'kind': 'goalMine'}, 3]})
    assert response.status_code == 204
    assert MatchEvent.objects(event_uuid='e-kept').first().device_id == DEVICE
