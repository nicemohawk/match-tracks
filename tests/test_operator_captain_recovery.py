"""Captain recovery (docs/SUPPORT_RECOVERY.md): POST /operator/teams/<code>/captain,
the ``captain_recovery`` report that confirms a request, and the payer dry run.
"""

from datetime import datetime, timedelta

import pytest

from match_tracks import memberships
from match_tracks.models import (AuditLog, ContentReport, DeviceChallenge, DeviceSecret,
                                 DeviceTeamMembership, Entitlement, JoinRequest, LiveStatus,
                                 Match, Team)
from tests.conftest import ensure_device_secret
from tests.helpers import create_team, grant_team_features, new_uuid


def _headers(device_id):
    return {'X-Device-ID': device_id}


def _member(code):
    return DeviceTeamMembership(device_id=new_uuid(), team_code=code, member_id=new_uuid(),
                                joined_at=datetime.utcnow() - timedelta(days=5)).save()


def _snapshot():
    """Every stored row a dry run or a refusal must leave alone."""
    return [[row.to_mongo().to_dict() for row in model.objects.order_by('pk')]
            for model in (Team, DeviceTeamMembership, JoinRequest, AuditLog, Entitlement)]


class Recovery:
    """An approval team: a captain, a teammate, and a new phone waiting to join."""

    def __init__(self, client, bare_client, admin_headers):
        self.client, self.bare_client, self.admin_headers = client, bare_client, admin_headers
        self.captain_device = new_uuid()
        self.code = create_team(client, _headers(self.captain_device), name='Stoats',
                                join_policy='approval')
        DeviceTeamMembership.objects(device_id=self.captain_device).update(
            set__joined_at=datetime.utcnow() - timedelta(days=90))
        self.captain_member_id = self.row(self.captain_device).member_id
        self.teammate = _member(self.code)
        self.new_device = new_uuid()
        self.member_id = client.post(
            f'/devices/{self.new_device}/teams', json={'team_code': self.code},
            headers=_headers(self.new_device)).get_json()['member_id']

    def row(self, device_id):
        return DeviceTeamMembership.objects(device_id=device_id, team_code=self.code).first()

    def set_captain(self, member_id=None, code=None, headers=None, **body):
        body = {'member_id': member_id or self.member_id, 'reason': 'ticket 1', **body}
        return self.bare_client.post(f'/operator/teams/{code or self.code}/captain', json=body,
                                     headers=self.admin_headers if headers is None else headers)

    def report(self, device_id, member_id=None, code=None):
        return self.client.post(
            f'/devices/{device_id}/reports', headers=_headers(device_id),
            json={'target_type': 'captain_recovery', 'team_code': code or self.code,
                  'target_id': member_id or self.member_id, 'reason': 'new phone'})

    def confirmations(self):
        return self.set_captain(dry_run=True).get_json()['confirmations']

    def assert_sole_captain(self, device_id):
        captains = DeviceTeamMembership.objects(
            team_code=self.code, role='captain', removed_at=None)
        assert [row.device_id for row in captains] == [device_id]
        assert Team.objects(code=self.code).first().owner_device_id == device_id


@pytest.fixture()
def recovery(client, bare_client, admin_headers):
    return Recovery(client, bare_client, admin_headers)


# --- the change ------------------------------------------------------------

def test_pending_requester_is_admitted_and_becomes_sole_captain_and_owner(recovery):
    response = recovery.set_captain()

    assert response.status_code == 200
    body = response.get_json()
    assert body.pop('old_captain')['member_id'] == recovery.captain_member_id
    assert body == {
        'dry_run': False, 'team_code': recovery.code, 'team_name': 'Stoats',
        'new_captain': {'member_id': recovery.member_id, 'device_id': recovery.new_device,
                        'status': 'pending'},
        'old_owner_member_id': recovery.captain_member_id,
        'team_subscriptions': [], 'confirmations': []}
    recovery.assert_sole_captain(recovery.new_device)
    assert recovery.row(recovery.new_device).member_id == recovery.member_id
    assert recovery.row(recovery.captain_device).role == 'player'
    assert recovery.row(recovery.captain_device).removed_at is None
    assert JoinRequest.objects(team_code=recovery.code).count() == 0
    # The new captain can act: here, remove the old duplicate entry.
    assert recovery.client.delete(
        f'/teams/{recovery.code}/members/{recovery.captain_member_id}',
        headers=_headers(recovery.new_device)).status_code == 204

    entry = AuditLog.objects(action='operator_captain_recovery').get()
    assert entry.subject_member_id == recovery.member_id and entry.created_at
    for fact in ('operator=bob', 'reason=ticket 1', f'old_captain={recovery.captain_member_id}',
                 f'old_owner_device={recovery.captain_device}'):
        assert fact in entry.detail


def test_active_member_becomes_captain_and_repeating_changes_nothing(recovery):
    member_id = recovery.teammate.member_id
    assert recovery.set_captain(member_id).get_json()['new_captain']['status'] == 'active'
    recovery.assert_sole_captain(recovery.teammate.device_id)
    before = _snapshot()

    repeated = recovery.set_captain(member_id)

    assert repeated.status_code == 200 and repeated.get_json()['old_captain'] is None
    assert _snapshot() == before


def test_dry_run_has_the_same_shape_and_writes_nothing(recovery):
    grant_team_features(recovery.code, device_id=recovery.captain_device)
    before = _snapshot()
    dry = recovery.set_captain(dry_run=True)
    assert dry.status_code == 200 and _snapshot() == before
    assert {**dry.get_json(), 'dry_run': False} == recovery.set_captain().get_json()


# --- refusals --------------------------------------------------------------

@pytest.mark.parametrize('body,reason', [
    ({'member_id': 7}, 'invalid_member_id'),
    ({'member_id': ''}, 'invalid_member_id'),
    ({'member_id': None}, 'invalid_member_id'),
    ({'reason': None}, 'reason_required'),
    ({'reason': '  '}, 'reason_required'),
    ({'reason': 5}, 'reason_required'),
    ({'reason': 'x' * 100000}, 'string_too_long'),
    ({'dry_run': 'true'}, 'invalid_dry_run'),
    ({'dry_run': 1}, 'invalid_dry_run'),
    ({'dry_run': None}, 'invalid_dry_run'),
])
def test_wrong_body_is_refused(recovery, body, reason):
    before = _snapshot()
    response = recovery.bare_client.post(
        f'/operator/teams/{recovery.code}/captain', headers=recovery.admin_headers,
        json={'member_id': recovery.member_id, 'reason': 'ticket 1', **body})
    assert response.status_code == 400 and response.get_json()['reason'] == reason
    assert _snapshot() == before


@pytest.mark.parametrize('dry_run', [True, False])
def test_unknown_removed_expired_and_archived_are_refused(recovery, dry_run):
    def refusal(**options):
        response = recovery.set_captain(dry_run=dry_run, **options)
        return response.status_code, response.get_json()['reason']

    other_team_member = _member(create_team(recovery.client))
    removed = _member(recovery.code)
    removed.update(set__removed_at=datetime.utcnow())
    assert refusal(code='NOPE2345') == (404, 'unknown_team')
    assert refusal(member_id=new_uuid()) == (404, 'unknown_member')
    assert refusal(member_id=other_team_member.member_id) == (404, 'unknown_member')
    assert refusal(member_id=removed.member_id) == (409, 'member_removed')
    JoinRequest.objects(member_id=recovery.member_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=15))
    assert refusal() == (409, 'request_expired')
    Team.objects(code=recovery.code).update(set__archived=True)
    assert refusal(member_id=recovery.teammate.member_id) == (409, 'team_archived')
    recovery.assert_sole_captain(recovery.captain_device)


def test_only_an_admin_key_is_accepted(recovery):
    device_credentials = {'X-Device-ID': recovery.captain_device,
                          'X-Device-Secret': ensure_device_secret(recovery.captain_device)}
    for headers in ({}, {'Authorization': 'APIKey not-an-operator'}, device_credentials):
        assert recovery.set_captain(headers=headers).status_code == 401
    recovery.assert_sole_captain(recovery.captain_device)


# --- interruptions and races -----------------------------------------------

def test_stopped_between_ownership_and_promotion_the_old_captain_remains(recovery, monkeypatch):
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
    assert recovery.set_captain().status_code == 200
    recovery.assert_sole_captain(recovery.new_device)


def test_stopped_before_the_demotion_the_next_team_read_keeps_the_new_captain(
        recovery, monkeypatch):
    def fail(_team_code):
        raise RuntimeError('interrupted')

    with monkeypatch.context() as patched:
        patched.setattr(memberships, 'ensure_team_roles', fail)
        with pytest.raises(RuntimeError):
            recovery.set_captain(recovery.teammate.member_id)

    assert recovery.row(recovery.captain_device).role == 'captain'
    recovery.client.get(f'/teams/{recovery.code}', headers=_headers(recovery.captain_device))
    recovery.assert_sole_captain(recovery.teammate.device_id)


def test_request_decided_by_someone_else_meanwhile_is_not_admitted(recovery, monkeypatch):
    def withdraw_request(*_arguments):
        JoinRequest.objects(member_id=recovery.member_id).delete()
        return []

    monkeypatch.setattr('match_tracks.team_admin._captain_recovery_confirmations', withdraw_request)
    assert recovery.set_captain().status_code == 404
    assert recovery.row(recovery.new_device) is None
    recovery.assert_sole_captain(recovery.captain_device)


def test_racing_recoveries_leave_one_captain_who_is_the_owner(recovery, monkeypatch):
    rival = _member(recovery.code)
    settle_roles = memberships.ensure_team_roles

    def settle_after_a_rival_recovery(team_code):
        monkeypatch.setattr(memberships, 'ensure_team_roles', settle_roles)
        assert recovery.set_captain(rival.member_id).status_code == 200
        settle_roles(team_code)

    monkeypatch.setattr(memberships, 'ensure_team_roles', settle_after_a_rival_recovery)
    recovery.set_captain(recovery.teammate.member_id)
    recovery.assert_sole_captain(rival.device_id)


def test_member_who_leaves_during_the_change_is_not_made_captain(recovery, monkeypatch):
    def leave_first(membership):
        recovery.client.delete(f'/devices/{membership.device_id}/teams/{recovery.code}',
                               headers=_headers(membership.device_id))
        return memberships.make_sole_captain(membership)

    monkeypatch.setattr('match_tracks.team_admin.make_sole_captain', leave_first)
    assert recovery.set_captain(recovery.teammate.member_id).status_code == 404
    recovery.assert_sole_captain(recovery.captain_device)


# --- what support checks ---------------------------------------------------

def test_confirmations_count_distinct_other_active_members(recovery):
    leaver = _member(recovery.code)
    for device_id in (recovery.teammate.device_id, recovery.teammate.device_id, leaver.device_id):
        assert recovery.report(device_id).status_code == 201
    DeviceTeamMembership.objects(device_id=leaver.device_id).delete()
    # Stored directly: the route would refuse these.
    for device_id in (new_uuid(), recovery.new_device):
        ContentReport(report_id=new_uuid(), reporter_device_id=device_id, team_code=recovery.code,
                      target_type='captain_recovery', target_id=recovery.member_id, reason='x').save()

    confirmation, = recovery.confirmations()
    assert confirmation['member_id'] == recovery.teammate.member_id
    assert confirmation['role'] == 'player'
    assert confirmation['joined_at'] and confirmation['reported_at']
    # The member_id survives the admission, so the reports still count after it.
    assert len(recovery.set_captain().get_json()['confirmations']) == 1
    assert len(recovery.confirmations()) == 1


def test_only_a_member_may_confirm_someone_else_on_the_team(recovery):
    teammate = recovery.teammate.device_id
    removed = _member(recovery.code)
    removed.update(set__removed_at=datetime.utcnow())

    def refusal(*arguments, **options):
        response = recovery.report(*arguments, **options)
        return response.status_code, response.get_json()['reason']

    for outsider in (new_uuid(), recovery.new_device, removed.device_id):
        assert refusal(outsider) == (403, 'not_a_member')
        assert refusal(outsider, code='NOPE2345') == (403, 'not_a_member')
    assert refusal(teammate, recovery.teammate.member_id) == (403, 'cannot_confirm_yourself')
    assert refusal(teammate, new_uuid()) == (404, 'unknown_member')
    assert refusal(teammate, removed.member_id) == (404, 'unknown_member')
    JoinRequest.objects(member_id=recovery.member_id).update(
        set__requested_at=datetime.utcnow() - timedelta(days=15))
    assert refusal(teammate) == (404, 'unknown_member')
    assert ContentReport.objects.count() == 0


def test_erasing_the_waiting_phone_unlinks_the_reports_that_named_it(recovery):
    recovery.report(recovery.teammate.device_id)
    recovery.client.delete(f'/devices/{recovery.new_device}', headers=_headers(recovery.new_device))
    assert ContentReport.objects.get().target_id is None


def test_old_captain_last_active_is_the_newest_authenticated_write(recovery):
    def last_active():
        return recovery.set_captain(dry_run=True).get_json()['old_captain']['last_active_at']

    device_id, now = recovery.captain_device, datetime.utcnow().replace(microsecond=0)
    DeviceSecret.objects(device_id=device_id).update(set__created_at=now - timedelta(days=90))
    AuditLog.objects(actor_device=device_id).delete()
    Match(uuid=new_uuid(), device_id=device_id, created_at=now - timedelta(days=30)).save()
    # A challenge needs no credentials, so it is not evidence of use.
    DeviceChallenge(challenge='c', device_id=device_id).save()
    assert last_active() == (now - timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
    LiveStatus(device_id=device_id, updated_at=now + timedelta(days=400)).save()
    assert last_active() <= datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


# --- the subscription ------------------------------------------------------

def test_subscription_is_shown_and_untouched_then_moves_without_detaching(recovery):
    row = grant_team_features(recovery.code, device_id=recovery.captain_device,
                              original_transaction_id='otid-1')

    def move_payer(**body):
        return recovery.bare_client.post(
            '/operator/entitlements/otid-1/payer', headers=recovery.admin_headers,
            json={'device_id': recovery.new_device, 'reason': 'ticket 1', **body})

    # Before the captain change the move would cost the team its plan.
    before = _snapshot()
    early = move_payer(dry_run=True)
    assert early.get_json() == {'original_transaction_id': 'otid-1', 'team_code': None,
                                'device_id': recovery.new_device, 'detaches_team': True,
                                'dry_run': True}
    assert _snapshot() == before

    subscription, = recovery.set_captain().get_json()['team_subscriptions']
    assert subscription['original_transaction_id'] == 'otid-1'
    assert subscription['status'] == 'active' and subscription['payer_is_new_captain'] is False
    assert Entitlement.objects.get().to_mongo() == row.reload().to_mongo()
    assert row.device_id == recovery.captain_device and row.team_code == recovery.code

    assert move_payer(dry_run=True).get_json()['detaches_team'] is False
    moved = move_payer().get_json()
    assert (moved['team_code'], moved['detaches_team'], moved['dry_run']) == (
        recovery.code, False, False)
    subscription, = recovery.set_captain().get_json()['team_subscriptions']
    assert subscription['payer_is_new_captain'] is True


@pytest.mark.parametrize('dry_run', ['yes', 1, None])
def test_payer_dry_run_must_be_a_boolean(recovery, dry_run):
    grant_team_features(recovery.code, device_id=recovery.captain_device,
                        original_transaction_id='otid-1')
    response = recovery.bare_client.post(
        '/operator/entitlements/otid-1/payer', headers=recovery.admin_headers,
        json={'device_id': recovery.new_device, 'reason': 'x', 'dry_run': dry_run})
    assert response.status_code == 400 and response.get_json() == {'reason': 'invalid_dry_run'}
    assert Entitlement.objects.get().device_id == recovery.captain_device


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
