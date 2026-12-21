"""Tests for match_tracks.team_admin (proactive team lifecycle management).

Covers the frozen contract in docs/team-management-contract.md: creator-owned
teams, owner-gated rename & consent toggles, reversible soft-archive
(DELETE), ownership claim of auto-created stubs, and the archived-team join
guard. Identifiers are prefixed ``tadmin-`` to avoid colliding with fixtures
from other test files sharing the process.
"""

from match_tracks.models import DeviceTeamMembership, Player, Team
from tests.helpers import (create_team, make_extended_session_payload, make_match_track,
                           new_uuid, register_device)

VENUE_LAT, VENUE_LON = 39.0, -82.0


def _own_team(client, device_key, membership, name='Owners FC',
              key='tadmin-owner-key', device='b082f1d9-4912-5186-901e-181f4983480f'):
    """Create a team owned by a device that is also a member; return (headers, code)."""
    headers = device_key(key, device)
    code = create_team(client, headers, name=name)
    membership(device, code)  # owner joins their own team so GET is permitted
    return headers, code


# 1. Device creates a team → owner set (model); V3 §2 GET returns the members
#    view (owner id never exposed).
def test_create_sets_owner_and_get_returns_members(client, device_key, membership):
    owner_headers, code = _own_team(client, device_key, membership)

    team = Team.objects(code=code).first()
    assert team.owner_device_id == 'b082f1d9-4912-5186-901e-181f4983480f'
    assert team.archived is False

    owner_view = client.get(f'/teams/{code}', headers=owner_headers)
    assert owner_view.status_code == 200
    body = owner_view.get_json()
    assert 'team' not in body  # V3 §2: flat shape, not wrapped
    assert body['code'] == code
    assert body['my_member_id'] is not None
    assert 'owner_device_id' not in body  # never exposed

    member_headers = device_key('tadmin-m1-key', '73872185-6add-58cb-bfdf-7c6399909463')
    membership('73872185-6add-58cb-bfdf-7c6399909463', code)
    member_view = client.get(f'/teams/{code}', headers=member_headers)
    assert member_view.status_code == 200
    assert len(member_view.get_json()['members']) == 2


# 2. Non-owner PATCH → 403; owner PATCH renames → 200 and GET reflects it.
def test_patch_owner_only_and_renames(client, device_key, membership):
    owner_headers, code = _own_team(client, device_key, membership)

    stranger_headers = device_key('tadmin-s2-key', '39049499-ff6d-58cd-be33-a3579c958f60')
    membership('39049499-ff6d-58cd-be33-a3579c958f60', code)
    forbidden = client.patch(f'/teams/{code}', json={'name': 'Hijacked'},
                             headers=stranger_headers)
    assert forbidden.status_code == 403
    assert forbidden.get_json() == {'reason': 'not_team_owner'}

    renamed = client.patch(f'/teams/{code}', json={'name': 'Renamed FC'},
                           headers=owner_headers)
    assert renamed.status_code == 200
    assert renamed.get_json()['team']['name'] == 'Renamed FC'

    reread = client.get(f'/teams/{code}', headers=owner_headers)
    assert reread.get_json()['name'] == 'Renamed FC'  # V3 §2 flat shape


# 3. Owner DELETE archives; GET shows archived; stats still return; join → 409.
def test_delete_archives_but_preserves_stats_and_blocks_join(client, admin_headers,
                                                             device_key, membership):
    owner_headers, code = _own_team(client, device_key, membership)

    archived = client.delete(f'/teams/{code}', headers=owner_headers)
    assert archived.status_code == 200
    assert archived.get_json() == {'code': code, 'archived': True}

    team = Team.objects(code=code).first()
    assert team.archived is True
    assert team.archived_at is not None

    # Archived flag lives on the model now (not the V3 §2 members view); GET
    # still serves an archived team to its members.
    view = client.get(f'/teams/{code}', headers=owner_headers)
    assert view.status_code == 200

    # Stats endpoint still serves an archived team (upload/read never blocked).
    stats = client.get(f'/teams/{code}/stats', headers=owner_headers)
    assert stats.status_code == 200

    joiner_headers = device_key('tadmin-j3-key', '3c934172-764d-59d8-a4a1-933636f589c5')
    blocked = client.post('/devices/3c934172-764d-59d8-a4a1-933636f589c5/teams', json={'team_code': code},
                          headers=joiner_headers)
    assert blocked.status_code == 409
    assert blocked.get_json() == {'reason': 'team_archived'}


# 4. PATCH {archived:false} unarchives; join allowed again.
def test_unarchive_reopens_joins(client, device_key, membership):
    owner_headers, code = _own_team(client, device_key, membership)

    client.delete(f'/teams/{code}', headers=owner_headers)
    unarchived = client.patch(f'/teams/{code}', json={'archived': False},
                              headers=owner_headers)
    assert unarchived.status_code == 200
    assert unarchived.get_json()['team']['archived'] is False
    assert Team.objects(code=code).first().archived_at is None

    joiner_headers = device_key('tadmin-j4-key', '107dce15-e531-5679-a5c3-35d212d023e6')
    rejoined = client.post('/devices/107dce15-e531-5679-a5c3-35d212d023e6/teams', json={'team_code': code},
                           headers=joiner_headers)
    assert rejoined.status_code in (200, 201)


# 5. A member claims an unowned auto-created team; a second device claiming → 403.
def test_claim_unowned_then_second_claim_forbidden(client, device_key):
    code = create_team(client)

    first_headers = device_key('tadmin-c1-key', '2ba408db-9dac-58cb-a99a-7c9282979477')
    # An admin-created team is unowned; the first joiner joins it as captain.
    joined = client.post('/devices/2ba408db-9dac-58cb-a99a-7c9282979477/teams', json={'team_code': code},
                         headers=first_headers)
    assert joined.status_code == 201
    assert Team.objects(code=code).first().owner_device_id is None

    claim = client.post(f'/teams/{code}/claim', headers=first_headers)
    assert claim.status_code == 200
    assert claim.get_json() == {'claimed': True, 'is_owner': True}
    assert Team.objects(code=code).first().owner_device_id == '2ba408db-9dac-58cb-a99a-7c9282979477'

    # Re-claim by the owner is idempotent.
    reclaim = client.post(f'/teams/{code}/claim', headers=first_headers)
    assert reclaim.status_code == 200
    assert reclaim.get_json() == {'claimed': False, 'is_owner': True}

    # A second member cannot steal ownership.
    second_headers = device_key('tadmin-c2-key', '270fc25b-18af-5ba4-ba6e-aaa8b73cbab6')
    client.post('/devices/270fc25b-18af-5ba4-ba6e-aaa8b73cbab6/teams', json={'team_code': code}, headers=second_headers)
    stolen = client.post(f'/teams/{code}/claim', headers=second_headers)
    assert stolen.status_code == 403
    assert stolen.get_json() == {'reason': 'already_owned'}


# 6. POST /teams never adopts an existing team: a supplied code is ignored.
def test_post_teams_with_existing_code_creates_new_team_and_leaves_existing(client, device_key, membership):
    owner_headers, code = _own_team(client, device_key, membership, name='Original')

    other_headers = device_key('tadmin-o6-key', '42d0650e-ff83-5987-99ec-01d5e105b2e5')
    response = client.post('/teams', json={'code': code, 'name': 'Takeover'}, headers=other_headers)
    assert response.status_code == 201
    created = response.get_json()['team']
    assert created['code'] != code
    assert Team.objects(code=code).first().name == 'Original'
    assert Team.objects(code=created['code']).first().owner_device_id == '42d0650e-ff83-5987-99ec-01d5e105b2e5'


# 7. An admin key is not a device: it cannot PATCH/DELETE a team (app routes).
def test_admin_key_cannot_manage_a_team(client, bare_client, admin_headers, device_key, membership):
    _, code = _own_team(client, device_key, membership, name='Owned')

    assert bare_client.patch(f'/teams/{code}', json={'name': 'Admin Renamed'},
                             headers=admin_headers).status_code == 401
    assert bare_client.delete(f'/teams/{code}', headers=admin_headers).status_code == 401
    team = Team.objects(code=code).first()
    assert team.name == 'Owned' and team.archived is False


# 8. GET: 404 unknown, 403 non-member, 200 member returns the members list
#    (V3 §2 is device_teams-based; legacy default-team players appear once the
#    migration backfills device_teams rows for them).
def test_get_visibility_and_members(client, device_headers, device_key):
    unknown = client.get('/teams/tadmin-nonexistent', headers=device_headers)
    assert unknown.status_code == 404
    assert unknown.get_json() == {'reason': 'unknown_team'}

    code = 'tadmin-count'
    Team(code=code, name='Counted', owner_device_id='tadmin-count-owner').save()
    DeviceTeamMembership(device_id='0b349312-187a-54c6-be2a-ec4af03afdbd', team_code=code).save()  # explicit member
    Player(device_id='tadmin-count-b', team_code=code).save()               # legacy default

    stranger_headers = device_key('tadmin-x8-key', '13e0e30e-6ee0-55c7-97bc-9a86dc672e63')
    non_member = client.get(f'/teams/{code}', headers=stranger_headers)
    assert non_member.status_code == 403
    assert non_member.get_json() == {'reason': 'not_a_member'}

    member_headers = device_key('tadmin-count-a-key', '0b349312-187a-54c6-be2a-ec4af03afdbd')
    view = client.get(f'/teams/{code}', headers=member_headers)
    assert view.status_code == 200
    member_ids = [member['member_id'] for member in view.get_json()['members']]
    assert len(member_ids) == 1 and all(member_ids)  # the device_teams member


# 9. Auto-create intact: a session tagging a new team still 200, unowned/unarchived.
def test_session_still_autocreates_unowned_team(client, admin_headers, device_key):
    device_uuid = register_device(client, admin_headers)
    headers = device_key('tadmin-sess-key', device_uuid)
    code = 'tadmin-autocreate'

    payload = make_extended_session_payload(
        new_uuid(), '2026-07-13T09:00:00Z',
        make_match_track(VENUE_LAT, VENUE_LON, num_points=5),
        team_code=code, player_name='Auto Player')
    response = client.post(f'/devices/{device_uuid}/sessions/',
                           json={'sessions': [payload]}, headers=headers)
    assert response.status_code == 200

    team = Team.objects(code=code).first()
    assert team is not None
    assert team.owner_device_id is None
    assert team.archived is False
