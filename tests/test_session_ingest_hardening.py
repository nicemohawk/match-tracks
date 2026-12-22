"""Session upload never creates teams or memberships (S05-1/J12-01); a match
uuid belongs to the device that first uploaded it (M-4); the legacy /devices/
routes are bound to the authenticated device (S09-07)."""

from datetime import datetime

from match_tracks.memberships import canonical_team_code, ensure_team_roles
from match_tracks.models import (DeviceTeamMembership, JoinDecline, JoinRequest,
                                 Match, Player, Team)
from tests.helpers import (create_team, make_extended_session_payload, make_match_track,
                           new_uuid)

VENUE_LAT, VENUE_LON = 39.0, -82.0


def _session(team_code=None, session_uuid=None, **fields):
    return make_extended_session_payload(
        session_uuid or new_uuid(), '2026-07-13T09:00:00Z',
        make_match_track(VENUE_LAT, VENUE_LON, num_points=6),
        team_code=team_code, player_name='Uploader', **fields)


def _upload(client, device_id, *payloads):
    return client.post(f'/devices/{device_id}/sessions/',
                       json={'sessions': list(payloads)},
                       headers={'X-Device-ID': device_id})


def test_unknown_team_code_creates_nothing(client):
    device_id = new_uuid()
    payload = _session(team_code='VANITY')
    response = _upload(client, device_id, payload)

    assert response.status_code == 200
    body = response.get_json()
    assert body['untagged_sessions'] == [payload['uuid']]
    assert Team.objects.count() == 0
    assert DeviceTeamMembership.objects.count() == 0
    assert Match.objects(uuid=payload['uuid']).first().team_code is None
    assert Player.objects(device_id=device_id).first().team_code is None


def test_unknown_code_cannot_shadow_a_rotated_teams_code(client, membership):
    captain = new_uuid()
    code = create_team(client, headers={'X-Device-ID': captain})
    membership(captain, code)
    ensure_team_roles(code)
    rotated = client.post(f'/teams/{code}/code', headers={'X-Device-ID': captain})
    assert rotated.status_code == 200
    new_code = rotated.get_json()['code']

    stranger = new_uuid()
    assert _upload(client, stranger, _session(team_code=new_code)).status_code == 200
    assert Team.objects.count() == 1
    assert Team.objects(code=new_code).first() is None


def test_another_teams_code_does_not_join_the_uploader(client, membership):
    code = create_team(client, join_policy='open')
    device_id = new_uuid()
    payload = _session(team_code=code)
    response = _upload(client, device_id, payload)

    assert response.status_code == 200
    assert response.get_json()['untagged_sessions'] == [payload['uuid']]
    assert DeviceTeamMembership.objects(device_id=device_id).count() == 0
    assert Match.objects(uuid=payload['uuid']).first().team_code is None


def test_pending_and_declined_devices_are_not_joined_by_upload(client, membership):
    code = create_team(client, join_policy='approval')
    membership(new_uuid(), code)  # someone already in, so joins go to approval

    pending_device = new_uuid()
    assert client.post(f'/devices/{pending_device}/teams', json={'team_code': code},
                       headers={'X-Device-ID': pending_device}).status_code == 202
    declined_device = new_uuid()
    JoinDecline(device_id=declined_device, team_code=code).save()

    for device_id in (pending_device, declined_device):
        payload = _session(team_code=code)
        response = _upload(client, device_id, payload)
        assert response.status_code == 200
        assert response.get_json()['untagged_sessions'] == [payload['uuid']]
        assert DeviceTeamMembership.objects(device_id=device_id).count() == 0
        assert Match.objects(uuid=payload['uuid']).first().team_code is None
    assert JoinRequest.objects(device_id=pending_device).count() == 1


def test_member_upload_is_tagged_and_resolves_rotated_codes(client, membership):
    captain = new_uuid()
    code = create_team(client, headers={'X-Device-ID': captain})
    membership(captain, code)
    ensure_team_roles(code)
    member = new_uuid()
    membership(member, code)

    payload = _session(team_code=code)
    response = _upload(client, member, payload)
    assert response.get_json()['untagged_sessions'] == []
    assert Match.objects(uuid=payload['uuid']).first().team_code == code

    new_code = client.post(f'/teams/{code}/code',
                           headers={'X-Device-ID': captain}).get_json()['code']
    rotated_payload = _session(team_code=new_code)
    assert _upload(client, member, rotated_payload).get_json()['untagged_sessions'] == []
    assert Match.objects(uuid=rotated_payload['uuid']).first().team_code == code


def test_canonical_team_code_tag_survives_two_rotations(client, membership):
    """The immutable ``team_code`` keeps tagging uploads after the code is
    rotated twice, when the original is no longer even a previous code (S14C-2)."""
    captain = new_uuid()
    code = create_team(client, headers={'X-Device-ID': captain})
    membership(captain, code)
    ensure_team_roles(code)
    member = new_uuid()
    membership(member, code)
    for _rotation in range(2):
        assert client.post(f'/teams/{code}/code',
                           headers={'X-Device-ID': captain}).status_code == 200
    assert Team.objects(code=code).first().previous_code != code

    payload = _session(team_code=code)
    assert _upload(client, member, payload).get_json()['untagged_sessions'] == []
    assert Match.objects(uuid=payload['uuid']).first().team_code == code
    assert canonical_team_code(code) == code
    joiner = new_uuid()
    assert client.post(f'/devices/{joiner}/teams', json={'team_code': code},
                       headers={'X-Device-ID': joiner}).status_code == 404


def test_removed_member_upload_is_untagged(client, membership):
    code = create_team(client)
    member = new_uuid()
    membership(member, code)
    DeviceTeamMembership.objects(device_id=member).update(set__removed_at=datetime.utcnow())

    payload = _session(team_code=code)
    assert _upload(client, member, payload).get_json()['untagged_sessions'] == [payload['uuid']]


def test_session_uuid_owned_by_another_device_is_not_overwritten(client, membership):
    victim, attacker = new_uuid(), new_uuid()
    victim_payload = _session()
    assert _upload(client, victim, victim_payload).status_code == 200

    own_payload = _session()
    hijack = dict(victim_payload, player_name='Attacker')
    response = _upload(client, attacker, hijack, own_payload)

    assert response.status_code == 200
    body = response.get_json()
    assert body['rejected_sessions'] == [{'uuid': victim_payload['uuid'], 'reason': 'uuid_taken'}]
    assert Match.objects(uuid=victim_payload['uuid']).first().device_id == victim
    assert Match.objects(uuid=own_payload['uuid']).first().device_id == attacker
    assert Match.objects(device_id=victim).count() == 1
    assert Player.objects(device_id=attacker).first().name == 'Uploader'  # only the accepted session


def test_own_session_reupload_is_still_idempotent(client):
    device_id = new_uuid()
    payload = _session()
    assert _upload(client, device_id, payload).status_code == 200
    again = _upload(client, device_id, payload)
    assert again.status_code == 200
    assert again.get_json()['rejected_sessions'] == []
    assert Match.objects(device_id=device_id).count() == 1


def test_field_upload_never_overwrites_another_devices_field(client):
    from match_tracks.models import CommunityField
    from tests.helpers import make_field_payload, make_field_outline
    field_uuid = new_uuid()
    outline = make_field_outline(VENUE_LAT, VENUE_LON)
    owner, other = new_uuid(), new_uuid()
    for device_id in (owner, other):
        assert client.post(f'/devices/{device_id}/fields/',
                           json={'fields': [make_field_payload(
                               field_uuid, '2026-07-13T09:00:00Z', outline)]},
                           headers={'X-Device-ID': device_id}).status_code == 200
    field = CommunityField.objects(uuid=field_uuid).first()
    assert field.device_id == owner
    assert field.observation_count == 1


def test_device_registration_is_bound_to_the_authenticated_device(client):
    me, other = new_uuid(), new_uuid()
    headers = {'X-Device-ID': me}

    assert client.post('/devices/', json={'vendor_identifier': other, 'name': 'Hijack'},
                       headers=headers).status_code == 403
    denied = client.post('/devices/', json={'vendor_identifier': other.upper()}, headers=headers)
    assert denied.get_json() == {'reason': 'not_your_device'}
    assert client.post('/devices/', json={'vendor_identifier': me, 'name': 'Mine'},
                       headers=headers).status_code == 200

    rekey = client.put(f'/devices/{me}/', json={'vendor_identifier': other}, headers=headers)
    assert rekey.status_code == 403
    assert rekey.get_json() == {'reason': 'not_your_device'}
    assert client.put(f'/devices/{me}/', json={'vendor_identifier': me.upper(), 'name': 'Renamed'},
                      headers=headers).status_code == 200


# --- M-17: malformed input is a 400, never a 500 ---------------------------

def test_malformed_session_and_field_bodies_are_400(client):
    device_id = new_uuid()
    headers = {'X-Device-ID': device_id}
    for path in (f'/devices/{device_id}/sessions/', f'/devices/{device_id}/fields/'):
        for body in ({'json': {}}, {'json': []}, {'json': None},
                     {'data': 'not json', 'content_type': 'application/json'}):
            response = client.post(path, headers=headers, **body)
            assert response.status_code == 400, (path, body)
            assert response.get_json() == {'result': 'No input data provided.'}


def test_team_stats_rejects_an_unparseable_since(client, membership):
    captain = new_uuid()
    code = create_team(client, headers={'X-Device-ID': captain})
    membership(captain, code)
    response = client.get(f'/teams/{code}/stats?since=garbage',
                          headers={'X-Device-ID': captain})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'invalid_since'}
    assert client.get(f'/teams/{code}/stats?since=2026-01-01T00:00:00Z',
                      headers={'X-Device-ID': captain}).status_code == 200
