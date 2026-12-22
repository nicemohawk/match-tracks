"""Every team view leaves a blocked person out for the blocker only, by device."""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import DeviceTeamMembership, JoinRequest, Match, TeamLineup, TeamNext
from tests.helpers import create_team, new_uuid
from tests.test_departed_members_in_team_views import _join, _seed_member_data

BLOCKED_NAME = 'Zed Blockedson'
OFF_APP_ENTRY = {'name': 'Off-app Olly'}


class BlockedTeam:
    """A captain, a blocker, the blocked person, a witness and two more players."""

    def __init__(self, client):
        self.client = client
        self.code = create_team(client)
        self.captain, self.blocker, self.blocked, self.witness = (new_uuid() for _ in range(4))
        for index, (device_id, name) in enumerate((
                (self.captain, 'Cap Tain'), (self.blocker, 'Bea Blocker'),
                (self.blocked, BLOCKED_NAME), (self.witness, 'Wit Ness'),
                (new_uuid(), 'Player Five'), (new_uuid(), 'Player Six'))):
            _join(client, device_id, self.code)
            _seed_member_data(device_id, self.code, name, 0.1 + 0.12 * index, 0.2 + 0.1 * index)
        self.member_id = self.member_id_of(self.blocked)

    def member_id_of(self, device_id):
        return DeviceTeamMembership.objects(device_id=device_id, team_code=self.code).get().member_id

    def get(self, device_id, route='', **headers):
        return self.client.get(f'/teams/{self.code}{route}',
                               headers={'X-Device-ID': device_id, **headers})

    def json(self, device_id, route=''):
        response = self.get(device_id, route)
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def put(self, device_id, route, body):
        response = self.client.put(f'/teams/{self.code}{route}', json=body,
                                   headers={'X-Device-ID': device_id})
        assert response.status_code == 204, response.get_data(as_text=True)

    def block(self, blocker):
        response = self.client.post(f'/devices/{blocker}/blocks', headers={'X-Device-ID': blocker},
                                    json={'member_id': self.member_id_of(self.blocked)})
        assert response.status_code == 201

    def make_coach(self, device_id):
        self.put(self.captain, f'/members/{self.member_id_of(device_id)}/role', {'role': 'coach'})


@pytest.fixture()
def team(client):
    return BlockedTeam(client)


def assert_hidden_from_the_blocker_only(team, route, list_key):
    """The blocker's list loses exactly the blocked person's row; nobody else's changes."""
    others = (team.witness, team.blocked, team.captain)
    before = {device_id: team.json(device_id, route) for device_id in (team.blocker, *others)}
    team.block(team.blocker)

    after = team.json(team.blocker, route)
    assert after[list_key] == [row for row in before[team.blocker][list_key]
                               if row['member_id'] != team.member_id]
    assert len(after[list_key]) == len(before[team.blocker][list_key]) - 1
    assert BLOCKED_NAME not in str(after)
    for device_id in others:
        assert team.json(device_id, route) == before[device_id]
    return before[team.blocker], after


@pytest.mark.parametrize('route, list_key', [
    ('', 'members'), ('/stats', 'players'), ('/live', 'players'), ('/events', 'events')])
def test_view_hides_the_blocked_person_from_the_blocker_only(team, route, list_key):
    assert_hidden_from_the_blocker_only(team, route, list_key)


def test_formation_drops_the_slot_but_keeps_the_shape(team):
    before, after = assert_hidden_from_the_blocker_only(team, '/formation', 'slots')
    assert (after['name'], after['confidence']) == (before['name'], before['confidence'])


def test_formation_stays_available_when_a_block_leaves_too_few_players(team):
    Match.objects(device_id=team.captain).delete()  # five players left, the minimum
    team.block(team.blocker)
    assert len(team.json(team.blocker, '/formation')['slots']) == 4


def test_matches_leave_out_the_blocked_person_and_the_length_from_their_upload(team):
    Match.objects(device_id=team.blocked).update(set__duration_s=7200.0)
    Match(uuid=new_uuid(), device_id=team.blocked, team_code=team.code, duration_s=60.0,
          recorded_at=datetime.utcnow() - timedelta(days=2)).save()  # only they recorded it
    before = team.json(team.witness, '/matches')
    assert [match['length_minutes'] for match in before['matches']] == [120, 1]
    team.block(team.blocker)

    match, = team.json(team.blocker, '/matches')['matches']
    assert match['length_minutes'] == 90
    assert len(match['players']) == 5 and BLOCKED_NAME not in str(match)
    assert team.json(team.witness, '/matches') == before


def test_the_captain_still_sees_a_blocked_member_marked(team):
    before = team.json(team.captain)['members']
    team.block(team.captain)
    assert team.json(team.captain)['members'] == [
        {**row, 'blocked': True} if row['member_id'] == team.member_id else row for row in before]
    assert team.json(team.witness)['members'] == before
    # Only the roster is needed to manage the team: other views leave them out.
    assert BLOCKED_NAME not in str(team.json(team.captain, '/stats'))


def test_the_captain_sees_a_blocked_requester_marked(team, client):
    team.block(team.captain)
    client.delete(f'/devices/{team.blocked}/teams/{team.code}',
                  headers={'X-Device-ID': team.blocked})
    for device_id in (team.blocked, new_uuid()):
        JoinRequest(member_id=new_uuid(), team_code=team.code, device_id=device_id).save()
    requests = team.json(team.captain, '/requests')['requests']
    assert [row.get('blocked') for row in requests] == [True, None]
    assert requests[0]['player_name'] == BLOCKED_NAME


@pytest.mark.parametrize('route, list_key, position, document_class, stored_key', [
    ('/lineup', 'slots', {'x': 0.5, 'y': 0.5}, TeamLineup, 'slots'),
    ('/next', 'in', {}, TeamNext, 'entries')])
def test_lineup_and_next_mark_for_writers_and_hide_from_others(
        team, route, list_key, position, document_class, stored_key):
    entries = [{'member_id': team.member_id, **position},
               {'member_id': team.member_id_of(team.witness), **position},
               {**OFF_APP_ENTRY, **position}]
    team.put(team.captain, route, {list_key: entries})
    stored = document_class.objects(team_code=team.code).get()[stored_key]
    everything = team.json(team.witness, route)
    team.block(team.blocker)

    assert team.json(team.blocker, route)[list_key] == everything[list_key][1:]
    assert team.json(team.witness, route) == everything

    team.make_coach(team.blocker)
    marked = team.json(team.blocker, route)[list_key]
    assert marked == [{**everything[list_key][0], 'blocked': True}, *everything[list_key][1:]]
    # The coach's app saves what it was given: nobody is dropped, no mark is stored.
    team.put(team.blocker, route, {list_key: marked})
    assert document_class.objects(team_code=team.code).get()[stored_key] == stored
    assert team.json(team.witness, route)[list_key] == everything[list_key]


@pytest.mark.parametrize('route, list_key, position', [
    ('/lineup', 'slots', {'x': 0.5, 'y': 0.5}), ('/next', 'in', {})])
@pytest.mark.parametrize('promotion', ['coach', 'handover', 'captain_leaves'])
def test_a_list_fetched_before_a_promotion_cannot_be_saved(
        team, client, route, list_key, position, promotion):
    team.put(team.captain, route, {list_key: [{'member_id': team.member_id, **position}]})
    everything = team.json(team.witness, route)[list_key]
    team.block(team.blocker)
    fetched = team.json(team.blocker, route)
    assert fetched[list_key] == []

    captain = {'X-Device-ID': team.captain}
    if promotion == 'coach':
        team.make_coach(team.blocker)
    elif promotion == 'handover':
        assert client.post(f'/teams/{team.code}/captain', headers=captain,
                           json={'member_id': team.member_id_of(team.blocker)}).status_code == 204
    else:  # the longest-standing member, here the blocker, takes over
        client.delete(f'/devices/{team.captain}/teams/{team.code}', headers=captain)

    stale = client.put(f'/teams/{team.code}{route}', json=fetched, headers={
        'X-Device-ID': team.blocker, 'If-Match': fetched['updated_at']})
    assert (stale.status_code, stale.get_json()) == (412, {'reason': 'stale'})
    assert team.json(team.witness, route)[list_key] == everything


def test_posting_the_id_of_anothers_comment_reveals_nothing(team, client):
    match_uuid = Match.objects(device_id=team.witness).get().uuid

    def post(device_id):
        response = client.post(f'/matches/{match_uuid}/comments', json={'id': 'c-1', 'body': 'Rude'},
                               headers={'X-Device-ID': device_id})
        return response.status_code, response.get_json()

    created = post(team.blocked)
    assert created[0] == 201
    team.block(team.blocker)
    for device_id in (team.blocker, team.witness):
        assert post(device_id) == (409, {'reason': 'id_conflict'})
    assert post(team.blocked) == (200, created[1])


def test_lineup_does_not_name_a_blocked_author(team):
    team.make_coach(team.blocked)
    team.put(team.blocked, '/lineup', {'slots': []})
    for blocker in (team.blocker, team.captain):
        team.block(blocker)
        assert team.json(blocker, '/lineup')['updated_by'] is None
    assert team.json(team.witness, '/lineup')['updated_by'] == BLOCKED_NAME


def test_the_block_holds_in_every_view_after_leaving_and_rejoining(team, client):
    team.block(team.blocker)
    client.delete(f'/devices/{team.blocked}/teams/{team.code}',
                  headers={'X-Device-ID': team.blocked})
    _join(client, team.blocked, team.code)
    new_member_id = team.member_id_of(team.blocked)
    assert new_member_id != team.member_id
    client.post(f'/devices/{team.blocked}/live', headers={'X-Device-ID': team.blocked},
                json={'team_code': team.code, 'sequence': 2})
    team.put(team.captain, '/lineup', {'slots': [{'member_id': new_member_id, 'x': 0, 'y': 0}]})
    team.put(team.captain, '/next', {'in': [{'member_id': new_member_id}]})

    for route in ('', '/stats', '/matches', '/live', '/events', '/formation', '/lineup', '/next'):
        assert new_member_id in str(team.json(team.witness, route)), route
        body = str(team.json(team.blocker, route))
        assert new_member_id not in body and BLOCKED_NAME not in body, route


def test_a_block_changes_the_blockers_etag_only(team):
    etags = {device_id: team.get(device_id).headers['ETag']
             for device_id in (team.blocker, team.witness)}
    team.block(team.blocker)
    refreshed = team.get(team.blocker, **{'If-None-Match': etags[team.blocker]})
    assert refreshed.status_code == 200 and BLOCKED_NAME not in str(refreshed.get_json())
    assert team.get(team.witness, **{'If-None-Match': etags[team.witness]}).status_code == 304
    # Another caller's tag never matches.
    assert team.get(team.blocker, **{'If-None-Match': etags[team.witness]}).status_code == 200


def test_unblocking_brings_the_person_back(team, client):
    before = team.json(team.blocker)
    team.block(team.blocker)
    client.delete(f'/devices/{team.blocker}/blocks/{team.member_id}',
                  headers={'X-Device-ID': team.blocker})
    assert team.json(team.blocker) == before
