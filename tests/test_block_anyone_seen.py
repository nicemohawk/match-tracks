"""A block can be placed on anyone the caller has seen on a team: a requester, a
declined one, or someone who has left; an erased person's id answers 410."""

from datetime import datetime, time, timedelta

import pytest

from match_tracks.models import (DeviceBlock, DeviceTeamMembership, ErasedMemberId, JoinRequest,
                                 Player, RetiredMemberId, Team, TeamLineup, TeamNext)
from tests.helpers import create_team, new_uuid

NOT_FOUND = (404, {'reason': 'member_not_found'})
ERASED = (410, {'reason': 'member_erased'})


def _as(device_id):
    return {'X-Device-ID': device_id}


def _join(client, device_id, code):
    return client.post(f'/devices/{device_id}/teams', json={'team_code': code},
                       headers=_as(device_id)).status_code


def _leave(client, device_id, code):
    assert client.delete(f'/devices/{device_id}/teams/{code}',
                         headers=_as(device_id)).status_code == 204


def _decide(client, captain, code, member_id, accept):
    assert client.post(f'/teams/{code}/requests/{member_id}', json={'accept': accept},
                       headers=_as(captain)).status_code == 204


def _block(client, blocker, member_id):
    response = client.post(f'/devices/{blocker}/blocks', json={'member_id': member_id},
                           headers=_as(blocker))
    return response.status_code, response.get_json()


def _members(client, device_id, code):
    members = client.get(f'/teams/{code}', headers=_as(device_id)).get_json()['members']
    return {row['member_id']: row for row in members}


def _member_id(device_id, code, document_class=DeviceTeamMembership):
    return document_class.objects(device_id=device_id, team_code=code).get().member_id


@pytest.fixture()
def team(client):
    """(code, captain, player, requester, the requester's member_id), approval team."""
    captain, player, requester = new_uuid(), new_uuid(), new_uuid()
    code = create_team(client, _as(captain), join_policy='open')
    assert _join(client, player, code) == 201
    Team.objects(code=code).update(set__join_policy='approval')
    Player(device_id=requester, name='Quinn Asker').save()
    assert _join(client, requester, code) == 202
    return code, captain, player, requester, _member_id(requester, code, JoinRequest)


def test_a_blocked_requester_is_hidden_once_accepted(client, team):
    code, captain, player, requester, member_id = team
    status, created = _block(client, player, member_id)
    # A player doesn't see who asks to join, so gets no name; the captain does.
    assert (status, created['player_name'], created['current_member_id']) == (201, None, None)
    assert _block(client, captain, member_id)[1]['player_name'] == 'Quinn Asker'

    _decide(client, captain, code, member_id, accept=True)
    assert member_id not in _members(client, player, code)
    assert _members(client, captain, code)[member_id]['blocked'] is True
    assert RetiredMemberId.objects.count() == 0  # the id lives on in the membership


def test_an_expired_request_gives_the_captain_no_name(client, team):
    code, captain, _, _, member_id = team
    JoinRequest.objects(member_id=member_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=15))
    status, created = _block(client, captain, member_id)
    assert (status, created['player_name']) == (201, None)


@pytest.mark.parametrize('how', ['declined', 'withdrawn', 'code_rotated'])
def test_a_request_that_is_gone_can_still_be_blocked(client, team, how):
    code, captain, player, requester, member_id = team
    if how == 'declined':
        _decide(client, captain, code, member_id, accept=False)
    elif how == 'withdrawn':
        _leave(client, requester, code)
    else:
        assert client.post(f'/teams/{code}/code', headers=_as(captain)).status_code == 200
    assert JoinRequest.objects.count() == 0
    status, created = _block(client, captain, member_id)
    assert (status, created['player_name']) == (201, None)
    assert DeviceBlock.objects.get().blocked_device_id == requester


def test_someone_who_left_can_be_blocked_and_is_hidden_when_they_rejoin(client, team):
    code, captain, player, requester, old_member_id = team
    _decide(client, captain, code, old_member_id, accept=True)
    _leave(client, requester, code)
    status, created = _block(client, player, old_member_id)
    assert (status, created['player_name'], created['current_member_id']) == (201, None, None)
    assert _block(client, player, old_member_id) == (200, created)

    assert _join(client, requester, code) == 202
    new_member_id = _member_id(requester, code, JoinRequest)
    _decide(client, captain, code, new_member_id, accept=True)
    assert new_member_id not in _members(client, player, code)
    assert new_member_id in _members(client, captain, code)


def test_a_caller_who_has_left_can_still_block(client, team):
    code, captain, player, _, _ = team
    captain_member_id, own_member_id = _member_id(captain, code), _member_id(player, code)
    _leave(client, player, code)
    _leave(client, captain, code)
    assert _block(client, player, captain_member_id)[0] == 201
    assert _block(client, player, own_member_id) == (400, {'reason': 'cannot_block_self'})


def test_the_captain_can_lift_a_block_by_the_id_of_a_new_request(client, team):
    code, captain, player, requester, old_member_id = team
    _decide(client, captain, code, old_member_id, accept=False)
    for blocker in (captain, player):
        assert _block(client, blocker, old_member_id)[0] == 201
    new_member_id = new_uuid()
    JoinRequest(member_id=new_member_id, device_id=requester, team_code=code).save()

    def lift(device_id):
        return client.delete(f'/devices/{device_id}/blocks/{new_member_id}',
                             headers=_as(device_id)).status_code
    # A player isn't told that this request is from the person they blocked.
    assert (lift(player), lift(captain)) == (404, 204)


def test_a_caller_never_on_the_team_learns_nothing(client, team):
    code, captain, _, requester, pending_member_id = team
    outsider, declined = new_uuid(), new_uuid()
    leaver_member_id = _member_id(captain, code)
    _leave(client, captain, code)
    JoinRequest(member_id='declined', device_id=declined, team_code=code).save()
    _leave(client, declined, code)
    # Asking to join, now or before, is no tie to the team either.
    for caller in (outsider, declined, requester):
        for member_id in (pending_member_id, leaver_member_id, 'never-issued'):
            assert _block(client, caller, member_id) == NOT_FOUND
    assert DeviceBlock.objects.count() == 0


def test_erasure_leaves_only_bare_tombstones_for_every_id(client, team):
    code, captain, player, requester, left_member_id = team
    _decide(client, captain, code, left_member_id, accept=True)
    _leave(client, requester, code)
    active_code = create_team(client, join_policy='open')
    assert _join(client, requester, active_code) == 201
    assert _join(client, requester, code) == 202
    member_ids = {left_member_id, _member_id(requester, active_code),
                  _member_id(requester, code, JoinRequest)}
    assert _block(client, player, left_member_id)[0] == 201

    assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
    assert {row.member_id for row in ErasedMemberId.objects} == member_ids
    for row in ErasedMemberId._get_collection().find():
        assert set(row) == {'_id', 'erased_on'} and row['erased_on'].time() == time.min
    assert RetiredMemberId.objects.count() == 0
    for member_id in member_ids:
        assert _block(client, player, member_id) == ERASED
    assert DeviceBlock.objects.count() == 0


def test_a_block_left_by_an_interrupted_request_goes_when_it_is_sent_again(client, team):
    _, _, player, requester, member_id = team
    assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
    DeviceBlock(blocker_device_id=player, blocked_member_id=member_id,
                blocked_device_id=requester).save()
    assert _block(client, player, member_id) == ERASED
    assert DeviceBlock.objects.count() == 0


def _before_the_membership_is_saved(monkeypatch, action):
    """Run ``action`` in the gap of an accept: request deleted, membership not saved."""
    original_save = DeviceTeamMembership.save

    def save_after_the_action(self, *args, **kwargs):
        monkeypatch.setattr(DeviceTeamMembership, 'save', original_save)
        assert JoinRequest.objects.count() == 0
        action()
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(DeviceTeamMembership, 'save', save_after_the_action)


def test_a_requester_can_be_blocked_while_being_accepted(client, team, monkeypatch):
    code, captain, player, _, member_id = team
    answers = []
    _before_the_membership_is_saved(
        monkeypatch, lambda: answers.append(_block(client, player, member_id)))
    _decide(client, captain, code, member_id, accept=True)
    assert [status for status, _ in answers] == [201]
    assert member_id not in _members(client, player, code)
    assert RetiredMemberId.objects.count() == 0


def test_an_erasure_during_an_accept_leaves_no_member(client, team, monkeypatch):
    code, captain, player, requester, member_id = team

    def erase():
        assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
    _before_the_membership_is_saved(monkeypatch, erase)
    accepted = client.post(f'/teams/{code}/requests/{member_id}', json={'accept': True},
                           headers=_as(captain))
    assert (accepted.status_code, accepted.get_json()) == (404, {'reason': 'unknown_request'})
    assert member_id not in _members(client, captain, code)
    for document_class in (DeviceTeamMembership, RetiredMemberId):
        assert document_class.objects(device_id=requester).count() == 0
    assert _block(client, player, member_id) == ERASED


def test_blocks_hold_until_an_interrupted_erasure_is_finished(client, team, monkeypatch):
    code, captain, player, requester, member_id = team
    _decide(client, captain, code, member_id, accept=True)
    assert _block(client, player, member_id)[0] == 201

    def interrupted(*args, **kwargs):
        raise ConnectionError
    with monkeypatch.context() as interruption:
        # The first thing the erasure touches after the tombstones.
        interruption.setattr('match_tracks.privacy.LiveStatus.objects', interrupted)
        with pytest.raises(ConnectionError):
            client.delete(f'/devices/{requester}', headers=_as(requester))
    assert ErasedMemberId.objects(member_id=member_id).count() == 1
    assert _block(client, player, member_id)[0] == 200
    assert _block(client, captain, member_id)[0] == 201
    assert member_id not in _members(client, player, code)

    assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
    assert _block(client, player, member_id) == ERASED
    assert DeviceBlock.objects.count() == 0


def test_an_erasure_clears_the_lineup_and_next_of_a_team_already_left(client, team):
    code, captain, _, requester, member_id = team
    _decide(client, captain, code, member_id, accept=True)
    TeamLineup(team_code=code, updated_by_device=requester,
               slots=[{'member_id': member_id, 'x': 0.5, 'y': 0.5}]).save()
    TeamNext(team_code=code, entries=[{'member_id': member_id}]).save()
    _leave(client, requester, code)
    assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
    lineup = TeamLineup.objects(team_code=code).get()
    assert (lineup.slots, lineup.updated_by_device) == ([], None)
    assert TeamNext.objects(team_code=code).get().entries == []


def test_an_erasure_during_a_code_rotation_leaves_no_record(client, team, monkeypatch):
    code, captain, _, requester, _ = team
    original_objects_delete = JoinRequest.objects.__class__.delete

    def delete_after_an_erasure(queryset, *args, **kwargs):
        monkeypatch.setattr(JoinRequest.objects.__class__, 'delete', original_objects_delete)
        assert client.delete(f'/devices/{requester}', headers=_as(requester)).status_code == 202
        # As if the rotation's record had landed just after the erasure's own delete.
        RetiredMemberId(member_id=rotated_member_id, device_id=requester, team_code=code).save()
        return original_objects_delete(queryset, *args, **kwargs)

    rotated_member_id = _member_id(requester, code, JoinRequest)
    monkeypatch.setattr(JoinRequest.objects.__class__, 'delete', delete_after_an_erasure)
    assert client.post(f'/teams/{code}/code', headers=_as(captain)).status_code == 200
    assert RetiredMemberId.objects.count() == 0


def test_retired_ids_are_in_the_export(client, team):
    code, captain, player, _, _ = team
    member_id = _member_id(player, code)
    _leave(client, player, code)
    exported = client.get(f'/devices/{player}/export', headers=_as(player)).get_json()
    retired, = exported['retired_member_ids']
    assert retired.pop('retired_at').endswith('Z')
    assert retired == {'member_id': member_id, 'team_code': None, 'was_member': True}
    other = client.get(f'/devices/{captain}/export', headers=_as(captain)).get_json()
    assert other['retired_member_ids'] == []
