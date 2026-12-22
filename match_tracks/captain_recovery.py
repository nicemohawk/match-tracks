"""Captain recovery: teammates confirm that a new phone belongs to their captain.

A ``CaptainRecovery`` opens with the first confirmation. The captain is told and
may object; an operator acts on it no earlier than ``CONFIRMATION_WAIT`` later
(``POST /operator/teams/<code>/captain``, docs/SUPPORT_RECOVERY.md).
"""

from datetime import datetime, timedelta

from mongoengine import NotUniqueError

from match_tracks import memberships
from match_tracks.models import (CaptainRecovery, DeviceSecret, DeviceTeamMembership,
                                 JoinRequest)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
CONFIRMATION_WAIT = timedelta(hours=72)
RECOVERY_LIFETIME = timedelta(days=14)
RECOVERY_LIMIT_WINDOW = timedelta(days=30)  # one recovery per waiting device


def format_timestamp(value):
    return value.strftime(TIMESTAMP_FORMAT) if value else None


def earliest_action_at(recovery):
    return recovery.first_confirmed_at + CONFIRMATION_WAIT


# --- lifetime --------------------------------------------------------------

def _end_reason(recovery, gone_reason):
    """Why an open recovery is over, or None while it is live. ``gone_reason``
    is the answer when its member or join request no longer exists."""
    now = datetime.utcnow()
    if recovery.first_confirmed_at <= now - RECOVERY_LIFETIME:
        return 'expired'
    member = memberships.membership_by_member_id(recovery.team_code, recovery.member_id)
    if member is not None and member.removed_at is None:
        return 'captain_changed' if member.role == 'captain' else None
    join_request = JoinRequest.objects(
        team_code=recovery.team_code, member_id=recovery.member_id).first()
    if join_request is None:
        return gone_reason
    if join_request.requested_at <= now - memberships.JOIN_REQUEST_LIFETIME:
        return 'expired'
    return None


def live_recovery(team_code, member_id=None):
    """The team's live recovery (for ``member_id``, when given), or None. Read-only."""
    recovery = CaptainRecovery.objects(open_team_code=team_code).first()
    if recovery is None or _end_reason(recovery, 'request_gone'):
        return None
    return recovery if member_id in (None, recovery.member_id) else None


def close_recovery(team_code, reason):
    CaptainRecovery.objects(open_team_code=team_code).update_one(
        set__closed_at=datetime.utcnow(), set__closed_reason=reason, unset__open_team_code=True)


def watch_captain(team_code):
    """Have the captain's next authenticated request recorded in ``last_seen``,
    whatever the hourly limit."""
    captain_device_ids = DeviceTeamMembership.objects(
        team_code=team_code, role='captain', removed_at=None).scalar('device_id')
    DeviceSecret.objects(device_id__in=list(captain_device_ids)).update(
        set__last_seen_watched_from=datetime.utcnow())


def close_if_over(team_code, gone_reason='request_gone'):
    """Store the end of the team's open recovery once it is no longer live;
    while it is, watch the captain, who may have changed."""
    recovery = CaptainRecovery.objects(open_team_code=team_code).first()
    if recovery is None:
        return
    end_reason = _end_reason(recovery, gone_reason)
    if end_reason:
        close_recovery(team_code, end_reason)
    else:
        watch_captain(team_code)


# --- confirming and objecting ----------------------------------------------

def _refusal(reason, status, **details):
    return {'reason': reason, **details}, status


def confirm(sender_device_id, presented_code, member_id):
    """Record an active member's confirmation that ``member_id``, a pending
    request or active member, is their captain's new phone: ``(body, status)``."""
    team_code = memberships.canonical_team_code(presented_code) or presented_code
    sender = memberships.active_membership(sender_device_id, team_code)
    if sender is None:
        return _refusal('not_a_member', 403)
    if member_id and member_id == sender.member_id:
        return _refusal('cannot_confirm_self', 400)
    member = memberships.membership_by_member_id(team_code, member_id)
    if member is not None and member.removed_at is not None:
        member = None
    join_request = None if member else memberships.live_join_requests(
        team_code=team_code, member_id=member_id).first()
    if member is None and join_request is None:
        return _refusal('unknown_request', 404)
    now = datetime.utcnow()
    requested_at = join_request.requested_at if join_request else None
    if sender.joined_at and sender.joined_at > (requested_at or now - CONFIRMATION_WAIT):
        return _refusal('joined_after_request', 403)

    close_if_over(team_code)  # frees the team for a new recovery
    confirmation = {'device_id': sender_device_id, 'member_id': sender.member_id,
                    'confirmed_at': now}
    added = False
    recovery = CaptainRecovery.objects(open_team_code=team_code).first()
    if recovery is None:
        waiting_device_id = (member or join_request).device_id
        previous = CaptainRecovery.objects(
            device_id=waiting_device_id, first_confirmed_at__gt=now - RECOVERY_LIMIT_WINDOW
        ).order_by('-first_confirmed_at').first()
        if previous is not None:
            retry_after = previous.first_confirmed_at + RECOVERY_LIMIT_WINDOW - now
            return _refusal('recovery_limit', 429,
                            retry_after=max(int(retry_after.total_seconds()), 1))
        watch_captain(team_code)  # before the opening time, so no later use is missed
        confirmation['confirmed_at'] = datetime.utcnow()
        try:
            recovery = CaptainRecovery(
                team_code=team_code, open_team_code=team_code, member_id=member_id,
                device_id=waiting_device_id, requested_at=requested_at,
                first_confirmed_at=confirmation['confirmed_at'],
                confirmations=[confirmation]).save()
            added = True
        except NotUniqueError:  # a concurrent confirmation opened one
            recovery = CaptainRecovery.objects(open_team_code=team_code).first()
    if recovery is None or recovery.member_id != member_id:
        return _refusal('recovery_already_open', 409)
    if not added:
        added = CaptainRecovery.objects(__raw__={
            '_id': recovery.pk, 'open_team_code': team_code, 'objected_at': None,
            'confirmations.device_id': {'$ne': sender_device_id},
        }).update_one(push__confirmations=confirmation) == 1
        recovery = CaptainRecovery.objects(pk=recovery.pk).first()
    # Erasure deletes memberships and requests before recoveries: one that ran
    # since the lookups may have missed this write, which must not outlive it.
    if recovery is None or _end_reason(recovery, 'request_gone') == 'request_gone':
        CaptainRecovery.objects(open_team_code=team_code, member_id=member_id).delete()
        return _refusal('unknown_request', 404)
    if memberships.active_membership(sender_device_id, team_code) is None:
        _withdraw_confirmations(sender_device_id)
        return _refusal('not_a_member', 403)
    if recovery.objected_at:
        return _refusal('captain_objected', 409)
    return {'member_id': member_id,
            'first_confirmed_at': format_timestamp(recovery.first_confirmed_at),
            'earliest_action_at': format_timestamp(earliest_action_at(recovery)),
            }, 201 if added else 200


def record_objection(team_code, member_id, captain_device_id):
    """Store the captain's objection once; False when no live recovery names the member."""
    recovery = live_recovery(team_code, member_id)
    if recovery is None:
        return False
    if CaptainRecovery.objects(pk=recovery.pk, objected_at=None).update_one(
            set__objected_at=datetime.utcnow(), set__objected_by_device=captain_device_id):
        memberships.log_audit(team_code, 'captain_recovery_objected', subject_member_id=member_id)
    return True


def counted_confirmations(recovery, members_by_device):
    """The confirmations whose sender is still the same active member of the team."""
    counted = []
    for confirmation in recovery.confirmations if recovery else ():
        member = members_by_device.get(confirmation['device_id'])
        if member is not None and member.member_id == confirmation['member_id']:
            counted.append({'member_id': member.member_id, 'role': member.role,
                            'joined_at': format_timestamp(member.joined_at),
                            'confirmed_at': format_timestamp(confirmation['confirmed_at'])})
    return counted


# --- export and erasure ----------------------------------------------------

def _withdraw_confirmations(device_id):
    CaptainRecovery.objects(__raw__={'confirmations.device_id': device_id}).update(
        __raw__={'$pull': {'confirmations': {'device_id': device_id}}})


def erase_device(device_id):
    """Delete the device's own recoveries, its confirmations and its objections."""
    CaptainRecovery.objects(device_id=device_id).delete()
    _withdraw_confirmations(device_id)
    CaptainRecovery.objects(objected_by_device=device_id).update(
        unset__objected_at=True, unset__objected_by_device=True)


def export_for_device(device_id):
    """The device's part in each recovery; nothing about who else took part."""
    rows = []
    for recovery in CaptainRecovery.objects(__raw__={'$or': [
            {'device_id': device_id}, {'confirmations.device_id': device_id},
            {'objected_by_device': device_id}]}).order_by('first_confirmed_at'):
        row = {
            # As for reports: a team code only while the device is an active member.
            'team_code': (recovery.team_code if memberships.active_membership(
                device_id, recovery.team_code) else None),
            'member_id': recovery.member_id,
            'confirmed_at': next((format_timestamp(confirmation['confirmed_at'])
                                  for confirmation in recovery.confirmations
                                  if confirmation['device_id'] == device_id), None),
            'objected_at': (format_timestamp(recovery.objected_at)
                            if recovery.objected_by_device == device_id else None),
        }
        if recovery.device_id == device_id:
            row.update(requested_at=format_timestamp(recovery.requested_at),
                       first_confirmed_at=format_timestamp(recovery.first_confirmed_at),
                       closed_at=format_timestamp(recovery.closed_at),
                       closed_reason=recovery.closed_reason)
        rows.append(row)
    return rows
