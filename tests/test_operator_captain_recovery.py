"""Captain recovery (docs/SUPPORT_RECOVERY.md): teammates confirm, the captain may
object, and an operator changes the captain with POST /operator/teams/<code>/captain.
"""

from datetime import datetime, timedelta

import pytest

from match_tracks import captain_recovery, memberships
from match_tracks.models import (AuditLog, CaptainRecovery, ContentReport, DeviceSecret,
                                 DeviceTeamMembership, Entitlement, JoinRequest, Team)
from tests.conftest import ensure_device_secret
from tests.helpers import create_team, grant_team_features, new_uuid

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def _headers(device_id):
    return {'X-Device-ID': device_id}


def _wire(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


def _member(code, joined_ago=30 * DAY):
    return DeviceTeamMembership(device_id=new_uuid(), team_code=code, member_id=new_uuid(),
                                joined_at=datetime.utcnow() - joined_ago).save()


def _answer(response):
    return response.status_code, response.get_json()['reason']


def _snapshot():
    """Every stored row a dry run or a refusal must leave alone."""
    return [[row.to_mongo().to_dict() for row in model.objects.order_by('pk')]
            for model in (Team, DeviceTeamMembership, JoinRequest, AuditLog, Entitlement,
                          CaptainRecovery)]


class Recovery:
    """An approval team: a captain last seen 4 days ago, a teammate, and a new
    phone that asked to join 80 hours ago."""

    def __init__(self, client, bare_client, admin_headers):
        self.client, self.bare_client, self.admin_headers = client, bare_client, admin_headers
        self.captain_device = new_uuid()
        self.code = create_team(client, _headers(self.captain_device), name='Stoats',
                                join_policy='approval')
        DeviceTeamMembership.objects(device_id=self.captain_device).update(
            set__joined_at=datetime.utcnow() - 90 * DAY)
        self.set_captain_last_seen(datetime.utcnow() - 4 * DAY)
        self.captain_member_id = self.row(self.captain_device).member_id
        self.teammate = _member(self.code)
        self.new_device, self.member_id = self.ask_to_join()

    def ask_to_join(self, asked_ago=80 * HOUR):
        device_id = new_uuid()
        member_id = self.client.post(
            f'/devices/{device_id}/teams', json={'team_code': self.code},
            headers=_headers(device_id)).get_json()['member_id']
        JoinRequest.objects(member_id=member_id).update(
            set__requested_at=datetime.utcnow() - asked_ago)
        return device_id, member_id

    def set_captain_last_seen(self, last_seen):
        DeviceSecret.objects(device_id=self.captain_device).update(set__last_seen=last_seen)

    def captain_last_seen(self):
        return DeviceSecret.objects(device_id=self.captain_device).get().last_seen

    def row(self, device_id):
        return DeviceTeamMembership.objects(device_id=device_id, team_code=self.code).first()

    def confirm(self, device_id=None, member_id=None, code=None, **body):
        device_id = device_id or self.teammate.device_id
        return self.client.post(
            f'/devices/{device_id}/reports', headers=_headers(device_id),
            json={'target_type': 'captain_recovery', 'team_code': code or self.code,
                  'target_id': member_id or self.member_id, **body})

    def confirm_and_wait(self, member_id=None):
        assert self.confirm(member_id=member_id).status_code == 201
        CaptainRecovery.objects.update(set__first_confirmed_at=datetime.utcnow() - 73 * HOUR)

    def object(self, member_id=None, device_id=None):
        return self.client.post(f'/teams/{self.code}/captain-recovery/objection',
                                json={'member_id': member_id or self.member_id},
                                headers=_headers(device_id or self.captain_device))

    def team_view(self, device_id=None):
        return self.client.get(f'/teams/{self.code}',
                               headers=_headers(device_id or self.captain_device)).get_json()

    def pending_row(self):
        return self.client.get(f'/devices/{self.new_device}/teams',
                               headers=_headers(self.new_device)).get_json()['teams'][0]

    def set_captain(self, member_id=None, code=None, headers=None, **body):
        body = {'member_id': member_id or self.member_id, 'reason': 'ticket 1', **body}
        return self.bare_client.post(f'/operator/teams/{code or self.code}/captain', json=body,
                                     headers=self.admin_headers if headers is None else headers)

    def refusals(self):
        body = self.set_captain(dry_run=True).get_json()
        return [refusal['reason'] for refusal in body['refusals']]

    def closed_reason(self):
        recovery = CaptainRecovery.objects.get()
        assert recovery.closed_at and recovery.open_team_code is None
        return recovery.closed_reason

    def assert_sole_captain(self, device_id):
        captains = DeviceTeamMembership.objects(
            team_code=self.code, role='captain', removed_at=None)
        assert [row.device_id for row in captains] == [device_id]
        assert Team.objects(code=self.code).first().owner_device_id == device_id


@pytest.fixture()
def recovery(client, bare_client, admin_headers):
    return Recovery(client, bare_client, admin_headers)


# --- confirming ------------------------------------------------------------

def test_first_confirmation_opens_a_recovery_and_repeats_answer_the_same(recovery):
    assert recovery.pending_row()['earliest_action_at'] is None
    first = recovery.confirm()
    assert first.status_code == 201
    opened = CaptainRecovery.objects.get()
    assert first.get_json() == {
        'member_id': recovery.member_id, 'first_confirmed_at': _wire(opened.first_confirmed_at),
        'earliest_action_at': _wire(opened.first_confirmed_at + 72 * HOUR)}
    assert opened.device_id == recovery.new_device and opened.requested_at

    again = recovery.confirm(reason='still true')
    assert (again.status_code, again.get_json()) == (200, first.get_json())
    second = recovery.confirm(_member(recovery.code).device_id)
    assert (second.status_code, second.get_json()) == (201, first.get_json())
    assert len(CaptainRecovery.objects.get().confirmations) == 2
    assert ContentReport.objects.count() == 0
    row = recovery.pending_row()
    assert row['earliest_action_at'] == first.get_json()['earliest_action_at']
    assert row['objected'] is False


def test_the_waiting_phone_learns_of_an_objection(recovery):
    assert recovery.pending_row()['objected'] is False
    recovery.confirm()
    recovery.object()
    row = recovery.pending_row()
    assert row['objected'] is True and row['earliest_action_at'] is None
    # It blocks other recoveries on the team until the captain declines the request.
    _, other_member_id = recovery.ask_to_join()
    assert _answer(recovery.confirm(member_id=other_member_id)) == (409, 'recovery_already_open')
    recovery.client.post(f'/teams/{recovery.code}/requests/{recovery.member_id}',
                         json={'accept': False}, headers=_headers(recovery.captain_device))
    assert recovery.confirm(member_id=other_member_id).status_code == 201


def test_confirmation_refusals(recovery):
    removed = _member(recovery.code)
    removed.update(set__removed_at=datetime.utcnow())
    for outsider in (new_uuid(), recovery.new_device, removed.device_id):
        assert _answer(recovery.confirm(outsider)) == (403, 'not_a_member')
        assert _answer(recovery.confirm(outsider, code='NOPE2345')) == (403, 'not_a_member')
    assert _answer(recovery.confirm(member_id=recovery.teammate.member_id)) == (
        400, 'cannot_confirm_self')
    for unknown in (new_uuid(), removed.member_id):
        assert _answer(recovery.confirm(member_id=unknown)) == (404, 'unknown_request')
    newcomer = _member(recovery.code, joined_ago=79 * HOUR)  # the phone asked 80 hours ago
    assert _answer(recovery.confirm(newcomer.device_id)) == (403, 'joined_after_request')
    for wrong in ({'target_id': 7}, {'target_id': None}, {'team_code': ['x']}):
        assert _answer(recovery.confirm(**wrong)) == (400, 'invalid_field')
    JoinRequest.objects(member_id=recovery.member_id).update(
        set__requested_at=datetime.utcnow() - 15 * DAY)
    assert _answer(recovery.confirm()) == (404, 'unknown_request')
    assert CaptainRecovery.objects.count() == 0


def test_confirming_an_active_member_needs_72_hours_of_membership(recovery):
    target = _member(recovery.code, joined_ago=HOUR)
    recent, settled = (_member(recovery.code, joined_ago=hours * HOUR) for hours in (71, 73))
    assert _answer(recovery.confirm(recent.device_id, target.member_id)) == (
        403, 'joined_after_request')
    assert recovery.confirm(settled.device_id, target.member_id).status_code == 201
    assert CaptainRecovery.objects.get().requested_at is None


def test_one_open_recovery_per_team_and_one_per_waiting_device_in_30_days(recovery):
    other_device, other_member_id = recovery.ask_to_join()
    recovery.confirm()
    assert _answer(recovery.confirm(member_id=other_member_id)) == (409, 'recovery_already_open')

    recovery.client.delete(f'/devices/{recovery.new_device}/teams/{recovery.code}',
                           headers=_headers(recovery.new_device))
    assert recovery.closed_reason() == 'left'
    assert recovery.confirm(member_id=other_member_id).status_code == 201

    CaptainRecovery.objects(device_id=other_device).delete()
    member_id = recovery.client.post(
        f'/devices/{recovery.new_device}/teams', json={'team_code': recovery.code},
        headers=_headers(recovery.new_device)).get_json()['member_id']
    limited = recovery.confirm(member_id=member_id)
    assert _answer(limited) == (429, 'recovery_limit')
    assert 29 * 86400 < limited.get_json()['retry_after'] <= 30 * 86400
    CaptainRecovery.objects.update(set__first_confirmed_at=datetime.utcnow() - 31 * DAY)
    assert recovery.confirm(member_id=member_id).status_code == 201


def test_a_confirmation_that_loses_the_race_to_open_joins_the_open_recovery(
        recovery, monkeypatch):
    rival = _member(recovery.code)

    def rival_confirms_first(team_code):
        monkeypatch.undo()
        assert recovery.confirm(rival.device_id).status_code == 201

    monkeypatch.setattr(captain_recovery, 'close_if_over', rival_confirms_first)
    assert recovery.confirm().status_code == 201
    senders = [row['device_id'] for row in CaptainRecovery.objects.get().confirmations]
    assert senders == [rival.device_id, recovery.teammate.device_id]


# --- the captain is told, and may object -----------------------------------

def test_only_the_captain_sees_and_may_object_to_the_recovery(recovery):
    assert recovery.team_view()['captain_recovery'] is None
    assert _answer(recovery.object()) == (404, 'unknown_recovery')
    confirmed = recovery.confirm().get_json()

    shown = recovery.team_view()['captain_recovery']
    assert shown.pop('requested_at')
    assert shown == {**confirmed, 'player_name': 'No name', 'objected_at': None}
    assert 'captain_recovery' not in recovery.team_view(recovery.teammate.device_id)
    for device_id in (recovery.teammate.device_id, recovery.new_device):
        assert _answer(recovery.object(device_id=device_id)) == (403, 'not_captain')
    assert _answer(recovery.object(member_id=new_uuid())) == (404, 'unknown_recovery')
    assert _answer(recovery.object(member_id=7)) == (400, 'invalid_member_id')

    assert recovery.object().status_code == 204
    objected_at = recovery.team_view()['captain_recovery']['objected_at']
    assert objected_at
    assert recovery.object().status_code == 204
    assert recovery.team_view()['captain_recovery']['objected_at'] == objected_at
    assert AuditLog.objects(action='captain_recovery_objected').count() == 1
    assert _answer(recovery.confirm(_member(recovery.code).device_id)) == (409, 'captain_objected')


@pytest.mark.parametrize('ending,reason', [
    ('decline', 'declined'), ('rotate', 'code_rotated'), ('handover', 'captain_changed')])
def test_a_recovery_ends_with_its_request_or_a_handover(recovery, ending, reason):
    recovery.confirm()
    headers = _headers(recovery.captain_device)
    request_path = f'/teams/{recovery.code}/requests/{recovery.member_id}'
    if ending == 'rotate':
        recovery.client.post(f'/teams/{recovery.code}/code', headers=headers)
    else:
        recovery.client.post(request_path, json={'accept': ending == 'handover'}, headers=headers)
    if ending == 'handover':
        assert recovery.team_view()['captain_recovery']  # accepted, but not yet captain
        recovery.client.post(f'/teams/{recovery.code}/captain',
                             json={'member_id': recovery.member_id}, headers=headers)
    assert recovery.closed_reason() == reason


def test_a_recovery_ends_after_14_days(recovery):
    recovery.confirm()
    CaptainRecovery.objects.update(set__first_confirmed_at=datetime.utcnow() - 14 * DAY)
    assert recovery.team_view()['captain_recovery'] is None
    _, other_member_id = recovery.ask_to_join()
    assert recovery.confirm(member_id=other_member_id).status_code == 201
    assert CaptainRecovery.objects(device_id=recovery.new_device).get().closed_reason == 'expired'


# --- the operator's change -------------------------------------------------

def test_confirmed_requester_is_admitted_and_becomes_sole_captain_and_owner(recovery):
    recovery.confirm_and_wait()
    before = _snapshot()
    dry_run = recovery.set_captain(dry_run=True)
    assert _snapshot() == before
    response = recovery.set_captain()

    assert response.status_code == 200
    body = response.get_json()
    assert {**dry_run.get_json(), 'dry_run': False} == body
    shown = body.pop('recovery')
    confirmation, = shown.pop('confirmations')
    assert confirmation['member_id'] == recovery.teammate.member_id
    assert set(confirmation) == {'member_id', 'role', 'joined_at', 'confirmed_at'}
    assert set(shown) == {'requested_at', 'first_confirmed_at', 'earliest_action_at', 'objected_at'}
    assert body.pop('old_captain')['member_id'] == recovery.captain_member_id
    assert body == {
        'dry_run': False, 'force': False, 'team_code': recovery.code, 'team_name': 'Stoats',
        'new_captain': {'member_id': recovery.member_id, 'device_id': recovery.new_device,
                        'status': 'pending'},
        'old_owner_member_id': recovery.captain_member_id,
        'team_subscriptions': [], 'refusals': []}
    recovery.assert_sole_captain(recovery.new_device)
    assert recovery.row(recovery.new_device).member_id == recovery.member_id
    old_captain = recovery.row(recovery.captain_device)
    assert old_captain.role == 'player' and old_captain.removed_at is None
    assert recovery.closed_reason() == 'captain_changed'
    entry = AuditLog.objects(action='operator_captain_recovery').get()
    assert entry.subject_member_id == recovery.member_id and entry.created_at
    for fact in ('operator=bob', 'reason=ticket 1', f'old_captain={recovery.captain_member_id}',
                 f'old_owner_device={recovery.captain_device}'):
        assert fact in entry.detail
    assert 'forced' not in entry.detail

    before = _snapshot()
    repeated = recovery.set_captain()
    assert repeated.status_code == 200 and repeated.get_json()['old_captain'] is None
    assert _snapshot() == before


def test_the_dry_run_lists_every_refusal_and_force_overrides_and_is_audited(recovery):
    assert recovery.refusals() == ['no_confirmation']
    recovery.confirm()
    recovery.object()  # which is also a sign of use by the captain's phone
    DeviceTeamMembership.objects(device_id=recovery.teammate.device_id).delete()
    reasons = ['no_confirmation', 'confirmation_too_recent', 'captain_objected',
               'captain_seen_since_request']
    assert recovery.refusals() == reasons
    before = _snapshot()
    refused = recovery.set_captain()
    assert _answer(refused) == (409, 'no_confirmation')
    assert [refusal['reason'] for refusal in refused.get_json()['refusals']] == reasons
    assert _snapshot() == before

    forced = recovery.set_captain(force=True)
    assert forced.status_code == 200 and forced.get_json()['force'] is True
    recovery.assert_sole_captain(recovery.new_device)
    detail = AuditLog.objects(action='operator_captain_recovery').get().detail
    assert f'forced=true overrode={",".join(reasons)}' in detail


def test_each_refusal_alone(recovery):
    recovery.confirm()
    assert _answer(recovery.set_captain()) == (409, 'confirmation_too_recent')
    CaptainRecovery.objects.update(set__first_confirmed_at=datetime.utcnow() - 73 * HOUR)
    assert recovery.refusals() == []
    CaptainRecovery.objects.update(set__objected_at=datetime.utcnow())
    assert _answer(recovery.set_captain()) == (409, 'captain_objected')
    CaptainRecovery.objects.update(unset__objected_at=True)
    recovery.set_captain_last_seen(datetime.utcnow() - 79 * HOUR)  # asked 80 hours ago
    seen = recovery.set_captain()
    assert _answer(seen) == (409, 'captain_seen_since_request')
    assert 'Make Captain' in seen.get_json()['message']
    recovery.assert_sole_captain(recovery.captain_device)


def test_a_captain_never_seen_is_shown_as_unknown(recovery):
    recovery.confirm_and_wait()
    last_seen = recovery.set_captain(dry_run=True).get_json()['old_captain']['last_seen']
    assert last_seen != 'unknown'
    recovery.set_captain_last_seen(None)
    assert recovery.set_captain(dry_run=True).get_json()['old_captain']['last_seen'] == 'unknown'


def test_a_use_within_the_hour_is_recorded_once_a_recovery_is_open(recovery):
    seen_before = datetime.utcnow() - 10 * timedelta(minutes=1)
    JoinRequest.objects(member_id=recovery.member_id).update(set__requested_at=datetime.utcnow())
    recovery.set_captain_last_seen(seen_before)
    recovery.team_view()  # within the hour, and no recovery yet: not recorded
    assert recovery.captain_last_seen() < seen_before + HOUR / 60

    recovery.confirm()
    assert 'captain_seen_since_request' not in recovery.refusals()
    recovery.team_view()
    first_use = recovery.captain_last_seen()
    assert first_use >= CaptainRecovery.objects.get().first_confirmed_at
    recovery.team_view()  # and then hourly again
    assert recovery.captain_last_seen() == first_use
    CaptainRecovery.objects.update(set__first_confirmed_at=datetime.utcnow() - 73 * HOUR)
    assert _answer(recovery.set_captain()) == (409, 'captain_seen_since_request')


def test_a_captain_who_takes_over_during_a_recovery_is_watched_too(recovery):
    recovery.confirm()
    successor = recovery.teammate.device_id
    recovery.team_view(successor)
    seen_before = datetime.utcnow() - timedelta(minutes=10)
    DeviceSecret.objects(device_id=successor).update(set__last_seen=seen_before)
    recovery.client.delete(f'/devices/{recovery.captain_device}',
                           headers=_headers(recovery.captain_device))
    recovery.team_view(successor)
    assert DeviceSecret.objects(device_id=successor).get().last_seen > seen_before + HOUR / 12


@pytest.mark.parametrize('minutes_before_request,possibly_seen', [(59, True), (61, False)])
def test_a_use_up_to_an_hour_before_the_request_is_shown_but_refuses_nothing(
        recovery, minutes_before_request, possibly_seen):
    recovery.confirm_and_wait()
    requested_at = CaptainRecovery.objects.get().requested_at
    recovery.set_captain_last_seen(requested_at - timedelta(minutes=minutes_before_request))
    body = recovery.set_captain(dry_run=True).get_json()
    assert body['old_captain']['possibly_seen_since_request'] is possibly_seen
    assert body['refusals'] == []


@pytest.mark.parametrize('body,reason', [
    ({'member_id': 7}, 'invalid_member_id'),
    ({'member_id': ''}, 'invalid_member_id'),
    ({'reason': None}, 'reason_required'),
    ({'reason': '  '}, 'reason_required'),
    ({'reason': 5}, 'reason_required'),
    ({'reason': 'x' * 100000}, 'string_too_long'),
    ({'dry_run': 'true'}, 'invalid_dry_run'),
    ({'dry_run': None}, 'invalid_dry_run'),
    ({'force': 1}, 'invalid_force'),
    ({'force': None}, 'invalid_force'),
])
def test_wrong_body_is_refused(recovery, body, reason):
    before = _snapshot()
    response = recovery.bare_client.post(
        f'/operator/teams/{recovery.code}/captain', headers=recovery.admin_headers,
        json={'member_id': recovery.member_id, 'reason': 'ticket 1', **body})
    assert _answer(response) == (400, reason)
    assert _snapshot() == before


@pytest.mark.parametrize('options', [{'dry_run': True}, {'force': True}])
def test_unknown_removed_expired_and_archived_are_refused_even_forced(recovery, options):
    def refusal(**arguments):
        return _answer(recovery.set_captain(**options, **arguments))

    other_team_member = _member(create_team(recovery.client))
    removed = _member(recovery.code)
    removed.update(set__removed_at=datetime.utcnow())
    assert refusal(code='NOPE2345') == (404, 'unknown_team')
    assert refusal(member_id=new_uuid()) == (404, 'unknown_member')
    assert refusal(member_id=other_team_member.member_id) == (404, 'unknown_member')
    assert refusal(member_id=removed.member_id) == (409, 'member_removed')
    JoinRequest.objects(member_id=recovery.member_id).update(
        set__requested_at=datetime.utcnow() - 15 * DAY)
    assert refusal() == (409, 'request_expired')
    Team.objects(code=recovery.code).update(set__archived=True)
    assert refusal(member_id=recovery.teammate.member_id) == (409, 'team_archived')
    recovery.assert_sole_captain(recovery.captain_device)


def test_only_an_admin_key_is_accepted(recovery):
    device_credentials = {'X-Device-ID': recovery.captain_device,
                          'X-Device-Secret': ensure_device_secret(recovery.captain_device)}
    for headers in ({}, {'Authorization': 'APIKey not-an-operator'}, device_credentials):
        assert recovery.set_captain(headers=headers, force=True).status_code == 401
    recovery.assert_sole_captain(recovery.captain_device)


# --- interruptions and races -----------------------------------------------

def test_stopped_between_ownership_and_promotion_the_old_captain_remains(recovery, monkeypatch):
    recovery.confirm_and_wait()
    make_sole_captain = memberships.make_sole_captain

    def fail_after_the_owner_write(membership):
        with monkeypatch.context() as patched:
            patched.setattr(memberships, 'DeviceTeamMembership', None)
            make_sole_captain(membership)

    with monkeypatch.context() as patched:
        patched.setattr('match_tracks.team_admin.make_sole_captain', fail_after_the_owner_write)
        with pytest.raises(AttributeError):
            recovery.set_captain()

    assert Team.objects(code=recovery.code).first().owner_device_id == recovery.new_device
    assert recovery.row(recovery.captain_device).role == 'captain'
    assert recovery.row(recovery.new_device).role == 'player'  # admitted, same member_id
    assert recovery.set_captain().status_code == 200  # the confirmations still count
    recovery.assert_sole_captain(recovery.new_device)


@pytest.mark.parametrize('team_read_first', [True, False])
def test_stopped_before_the_demotion_a_team_read_or_a_repeat_settles_it(
        recovery, monkeypatch, team_read_first):
    def fail(_team_code):
        raise RuntimeError('interrupted')

    member_id = recovery.teammate.member_id
    with monkeypatch.context() as patched:
        patched.setattr(memberships, 'ensure_team_roles', fail)
        with pytest.raises(RuntimeError):
            recovery.set_captain(member_id, force=True)

    assert recovery.row(recovery.captain_device).role == 'captain'
    if team_read_first:
        recovery.team_view()
    else:
        assert recovery.set_captain(member_id).status_code == 200
    recovery.assert_sole_captain(recovery.teammate.device_id)


def test_request_decided_by_someone_else_meanwhile_is_not_admitted(recovery, monkeypatch):
    def withdraw_request(*_arguments):
        JoinRequest.objects(member_id=recovery.member_id).delete()
        return []

    monkeypatch.setattr('match_tracks.team_admin.counted_confirmations', withdraw_request)
    assert recovery.set_captain(force=True).status_code == 404
    assert recovery.row(recovery.new_device) is None
    recovery.assert_sole_captain(recovery.captain_device)


def test_racing_changes_leave_one_captain_who_is_the_owner(recovery, monkeypatch):
    rival = _member(recovery.code)
    settle_roles = memberships.ensure_team_roles

    def settle_after_a_rival_change(team_code):
        monkeypatch.setattr(memberships, 'ensure_team_roles', settle_roles)
        assert recovery.set_captain(rival.member_id, force=True).status_code == 200
        settle_roles(team_code)

    monkeypatch.setattr(memberships, 'ensure_team_roles', settle_after_a_rival_change)
    recovery.set_captain(recovery.teammate.member_id, force=True)
    recovery.assert_sole_captain(rival.device_id)


def test_member_who_leaves_during_the_change_is_not_made_captain(recovery, monkeypatch):
    def leave_first(membership):
        recovery.client.delete(f'/devices/{membership.device_id}/teams/{recovery.code}',
                               headers=_headers(membership.device_id))
        return memberships.make_sole_captain(membership)

    monkeypatch.setattr('match_tracks.team_admin.make_sole_captain', leave_first)
    assert recovery.set_captain(recovery.teammate.member_id, force=True).status_code == 404
    recovery.assert_sole_captain(recovery.captain_device)


# --- subscription, export and erasure --------------------------------------

def test_the_team_subscription_is_shown_and_not_changed(recovery):
    row = grant_team_features(recovery.code, device_id=recovery.captain_device,
                              original_transaction_id='otid-1')
    before = Entitlement.objects.get().to_mongo()
    subscription, = recovery.set_captain(force=True).get_json()['team_subscriptions']
    assert subscription == {'original_transaction_id': 'otid-1', 'status': 'active',
                            'expires_at': _wire(row.expires_at), 'payer_is_new_captain': False}
    assert Entitlement.objects.get().to_mongo() == before
    row.update(set__device_id=recovery.new_device)
    subscription, = recovery.set_captain().get_json()['team_subscriptions']
    assert subscription['payer_is_new_captain'] is True


def test_leaving_keeps_the_team_plan_and_erasing_detaches_it(recovery):
    """What docs/SUPPORT_RECOVERY.md says when the old phone still works."""
    grant_team_features(recovery.code, device_id=recovery.captain_device)
    headers = _headers(recovery.captain_device)
    recovery.client.post(f'/teams/{recovery.code}/requests/{recovery.member_id}',
                         json={'accept': True}, headers=headers)
    recovery.client.post(f'/teams/{recovery.code}/captain',
                         json={'member_id': recovery.member_id}, headers=headers)
    recovery.client.delete(f'/devices/{recovery.captain_device}/teams/{recovery.code}',
                           headers=headers)
    recovery.assert_sole_captain(recovery.new_device)
    assert Entitlement.objects.get().team_code == recovery.code

    recovery.client.delete(f'/devices/{recovery.captain_device}', headers=headers)
    assert Entitlement.objects.get().team_code is None


def test_each_device_exports_its_own_part_and_erasure_removes_it(recovery):
    recovery.confirm()
    recovery.object()

    def exported(device_id):
        row, = recovery.client.get(f'/devices/{device_id}/export', headers=_headers(
            device_id)).get_json()['captain_recoveries']
        return {key for key, value in row.items() if value is not None}

    assert exported(recovery.teammate.device_id) == {'team_code', 'member_id', 'confirmed_at'}
    assert exported(recovery.captain_device) == {'team_code', 'member_id', 'objected_at'}
    assert exported(recovery.new_device) == {'member_id', 'requested_at', 'first_confirmed_at'}

    def erase(device_id):
        recovery.client.delete(f'/devices/{device_id}', headers=_headers(device_id))

    erase(recovery.captain_device)
    stored = CaptainRecovery.objects.get()
    assert stored.objected_at is None and stored.objected_by_device is None
    erase(recovery.teammate.device_id)
    assert CaptainRecovery.objects.get().confirmations == []
    erase(recovery.new_device)
    assert CaptainRecovery.objects.count() == 0


def test_an_erasure_during_a_confirmation_leaves_nothing_behind(recovery, monkeypatch):
    def erase_first(team_code):
        monkeypatch.undo()
        recovery.client.delete(f'/devices/{recovery.new_device}',
                               headers=_headers(recovery.new_device))

    monkeypatch.setattr(captain_recovery, 'close_if_over', erase_first)
    assert _answer(recovery.confirm()) == (404, 'unknown_request')
    assert CaptainRecovery.objects.count() == 0


def test_codes_the_server_issues_never_contain_a_dot(app):
    assert '.' not in memberships.TEAM_CODE_ALPHABET
    with app.app_context():
        assert set(memberships.generate_unique_team_code()) <= set(memberships.TEAM_CODE_ALPHABET)
