"""Team lifecycle management (proactive team admin).

Read/rename/archive a team and claim ownership of an auto-created stub. See
docs/team-management-contract.md for the frozen contract. Ownership is
creator-owned: the first device to create/claim a team owns it, and only the
owner, while still a member, may rename or archive it or raise its consent gate.
Deletion is a reversible soft-archive that preserves all matches and stats.
"""

from datetime import datetime

from flask import Blueprint, current_app, jsonify

from match_tracks import payload_limits
from match_tracks.auth import (auth, current_principal, device_auth_required,
                               effective_device_id)
from match_tracks.entitlements import attached_team_subscriptions
from match_tracks.json_body import json_object
from match_tracks.memberships import (JOIN_REQUEST_LIFETIME, active_members_by_device,
                                     admit_requester, canonical_team_code, is_legacy_team,
                                     is_member, is_original_member, log_audit,
                                     make_sole_captain, membership_by_member_id, owner_denial,
                                     principal_owns_team, require_captain,
                                     require_member)
from match_tracks.models import (AuditLog, CommunityField, ContentReport, DeviceBlock,
                                 DeviceSecret, DeviceTeamMembership, JoinRequest,
                                 LiveStatus, Match, MatchComment, MatchEvent, Player,
                                 SeedRequest, Team, TeamLineup)
from match_tracks.rate_limit import rate_limited

team_admin_blueprint = Blueprint('team_admin', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


def _member_count(team_code):
    """Distinct devices across explicit memberships and legacy default rosters."""
    device_ids = set(
        DeviceTeamMembership.objects(team_code=team_code).distinct('device_id'))
    device_ids.update(Player.objects(team_code=team_code).distinct('device_id'))
    return len(device_ids)


def _team_detail_json(team):
    """Team view returned by GET/PATCH — never exposes the raw owner id."""
    return {
        'code': team.code,
        'name': team.name,
        'requires_consent': bool(team.requires_consent),
        'archived': bool(team.archived),
        'created_at': team.created_at.strftime(TIMESTAMP_FORMAT) if team.created_at else None,
        'member_count': _member_count(team.code),
        'is_owner': principal_owns_team(team),
    }


# READ a team: V3 §2 replaces this with the members-list view in
# match_tracks/teams.py (GET /teams/<code>). The V2 owner/member_count shape is
# gone; PATCH/DELETE/claim below keep the V2 owner semantics.


# RENAME / toggle consent / (un)archive a team (owner)
@team_admin_blueprint.route('/teams/<code>', methods=['PATCH'])
@device_auth_required
@rate_limited('write')
def patch_team(code):
    team = Team.objects(code=canonical_team_code(code) or code).first()
    if team is None:  # answered as for a non-owner: no team-existence oracle
        return jsonify({'reason': 'not_team_owner'}), 403
    denial = owner_denial(team)
    if denial:
        return denial

    json_data = json_object()
    limit_denial = payload_limits.check_strings(json_data, ('name',))
    if limit_denial:
        return limit_denial
    if not isinstance(json_data.get('name'), (str, type(None))):
        return jsonify({'reason': 'invalid_name'}), 400
    if 'name' in json_data and team.name_locked_by_operator:
        return jsonify({'reason': 'name_locked_by_operator'}), 403
    if ('archived' in json_data and not bool(json_data.get('archived'))
            and team.archive_locked_by_operator):
        return jsonify({'reason': 'archived_by_operator'}), 403
    # The consent gate only tightens: lowering it would expose a minors' team.
    requires_consent = bool(json_data.get('requires_consent', team.requires_consent))
    if requires_consent != bool(team.requires_consent):
        if not requires_consent:
            return jsonify({'reason': 'consent_cannot_be_lowered'}), 403
        captain_denial = require_captain(team.code)
        if captain_denial:
            return captain_denial
    if 'name' in json_data:
        team.name = json_data.get('name')
    team.requires_consent = requires_consent
    if 'archived' in json_data:
        archived = bool(json_data.get('archived'))
        team.archived = archived
        team.archived_at = datetime.utcnow() if archived else None
    team.save()
    return jsonify({'team': _team_detail_json(team)}), 200


# OPERATOR rename / archive (admin APIKey only; App Review guideline 1.2)
@team_admin_blueprint.route('/operator/teams/<code>', methods=['PATCH'])
@auth.login_required
@rate_limited('write')
def operator_patch_team(code):
    """Rename and/or (un)archive any team, with an AuditLog row per change.

    Body: ``{name?, archived?, reason?}``. Setting ``name`` (a string, or null to
    clear) locks the name against owner edits; ``archived: true`` locks the
    archive. ``"unlock_name": true`` / ``archived: false`` lift the locks.
    """
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    canonical = canonical_team_code(code) or code
    team = Team.objects(code=canonical).first()
    if team is None:
        return jsonify({'reason': 'unknown_team'}), 404

    json_data = json_object()
    limit_denial = payload_limits.check_strings(json_data, ('name', 'reason'))
    if limit_denial:
        return limit_denial
    name = json_data.get('name')
    if 'name' in json_data and name is not None and not isinstance(name, str):
        return jsonify({'reason': 'invalid_name'}), 400
    if 'archived' in json_data and not isinstance(json_data.get('archived'), bool):
        return jsonify({'reason': 'invalid_archived'}), 400
    if not any(field in json_data for field in ('name', 'archived', 'unlock_name')):
        return jsonify({'reason': 'nothing_to_change'}), 400

    operator = (current_app.config.get('API_TOKENS') or {}).get(principal.get('key'), 'admin')
    reason = json_data.get('reason')
    detail_suffix = f' operator={operator}' + (f' reason={reason}' if reason else '')

    if 'name' in json_data:
        team.name = name
        team.name_locked_by_operator = True
        log_audit(team.code, 'operator_team_renamed', detail=detail_suffix.strip())
    elif json_data.get('unlock_name') is True:
        team.name_locked_by_operator = False
        log_audit(team.code, 'operator_team_name_unlocked', detail=detail_suffix.strip())
    if 'archived' in json_data:
        archived = json_data['archived']
        team.archived = archived
        team.archived_at = datetime.utcnow() if archived else None
        team.archive_locked_by_operator = archived
        log_audit(team.code,
                  'operator_team_archived' if archived else 'operator_team_unarchived',
                  detail=detail_suffix.strip())
    team.save()
    return jsonify({'team': {
        'code': team.code,
        'current_code': team.current_code or team.code,
        'name': team.name,
        'archived': bool(team.archived),
        'name_locked_by_operator': bool(team.name_locked_by_operator),
        'archive_locked_by_operator': bool(team.archive_locked_by_operator),
    }}), 200


# (model, device field, time field) of every row a device's own request writes.
# Not DeviceChallenge (needs no credentials) or Entitlement (Apple also updates it).
DEVICE_ACTIVITY_TIMESTAMPS = (
    (Match, 'device_id', 'created_at'),
    (MatchEvent, 'device_id', 'created_at'),
    (MatchComment, 'author_device', 'posted_at'),
    (LiveStatus, 'device_id', 'updated_at'),
    (CommunityField, 'device_id', 'created_at'),
    (SeedRequest, 'device_id', 'requested_at'),
    (Player, 'device_id', 'updated_at'),
    (JoinRequest, 'device_id', 'requested_at'),
    (TeamLineup, 'updated_by_device', 'updated_at'),
    (ContentReport, 'reporter_device_id', 'created_at'),
    (DeviceBlock, 'blocker_device_id', 'created_at'),
    (AuditLog, 'actor_device', 'created_at'),
    (DeviceSecret, 'device_id', 'created_at'),
    (DeviceSecret, 'device_id', 'rotated_at'),
)


def _device_last_active_at(device_id):
    """The latest time the device is known to have written something, or None.

    Reads leave no trace, so the device may have been used since. A live update
    stores the device's own clock, so a future time counts as now.
    """
    latest_times = [
        model.objects(**{device_field: device_id}).order_by(f'-{time_field}').scalar(time_field).first()
        for model, device_field, time_field in DEVICE_ACTIVITY_TIMESTAMPS]
    known_times = [latest_time for latest_time in latest_times if latest_time]
    return min(max(known_times), datetime.utcnow()) if known_times else None


def _captain_recovery_confirmations(team_code, members_by_device, membership_or_request):
    """Active members, other than the requested one, whose ``captain_recovery``
    report names it: one entry each, with their latest report's time."""
    latest_report_by_device = {
        report.reporter_device_id: report
        for report in ContentReport.objects(
            team_code=team_code, target_type='captain_recovery',
            target_id=membership_or_request.member_id).order_by('created_at')}
    return [{'member_id': members_by_device[device_id].member_id,
             'role': members_by_device[device_id].role,
             'joined_at': _format(members_by_device[device_id].joined_at),
             'reported_at': _format(report.created_at)}
            for device_id, report in latest_report_by_device.items()
            if device_id in members_by_device and device_id != membership_or_request.device_id]


def _format(value):
    return value.strftime(TIMESTAMP_FORMAT) if value else None


# OPERATOR captain recovery (admin APIKey only; docs/SUPPORT_RECOVERY.md)
@team_admin_blueprint.route('/operator/teams/<code>/captain', methods=['POST'])
@auth.login_required
@rate_limited('write')
def operator_set_captain(code):
    """Make an active member, or a live join requester, the only captain and owner.

    Body: ``{member_id, reason, dry_run?}``. The answer describes the team as it
    was before the change, with the facts support must check; the route shows
    them and does not enforce them. Subscriptions are never changed.
    """
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    team = Team.objects(code=canonical_team_code(code) or code).first()
    if team is None:
        return jsonify({'reason': 'unknown_team'}), 404

    json_data = json_object()
    limit_denial = payload_limits.check_strings(json_data, ('member_id', 'reason'))
    if limit_denial:
        return limit_denial
    member_id = json_data.get('member_id')
    reason = json_data.get('reason')
    dry_run = json_data.get('dry_run', False)
    if not isinstance(member_id, str) or not member_id:
        return jsonify({'reason': 'invalid_member_id'}), 400
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({'reason': 'reason_required'}), 400
    if not isinstance(dry_run, bool):
        return jsonify({'reason': 'invalid_dry_run'}), 400
    if team.archived:
        return jsonify({'reason': 'team_archived'}), 409

    membership = membership_by_member_id(team.code, member_id)
    join_request = None
    if membership is None:
        join_request = JoinRequest.objects(team_code=team.code, member_id=member_id).first()
        if join_request is None:
            return jsonify({'reason': 'unknown_member'}), 404
        if join_request.requested_at <= datetime.utcnow() - JOIN_REQUEST_LIFETIME:
            return jsonify({'reason': 'request_expired'}), 409
    elif membership.removed_at is not None:
        return jsonify({'reason': 'member_removed'}), 409

    new_captain_device_id = (membership or join_request).device_id
    members_by_device = active_members_by_device(team.code)
    captains = sorted((row for row in members_by_device.values() if row.role == 'captain'),
                      key=lambda row: row.joined_at or datetime.min)
    old_captain = next((row for row in captains if row.device_id != new_captain_device_id), None)
    old_owner_device_id = team.owner_device_id
    old_owner = members_by_device.get(old_owner_device_id)
    recovery = {
        'dry_run': dry_run,
        'team_code': team.code,
        'team_name': team.name,
        'new_captain': {'member_id': member_id, 'device_id': new_captain_device_id,
                        'status': 'active' if membership else 'pending'},
        'old_captain': {'member_id': old_captain.member_id,
                        'last_active_at': _format(_device_last_active_at(old_captain.device_id))}
        if old_captain else None,
        'old_owner_member_id': old_owner.member_id if old_owner else None,
        'team_subscriptions': attached_team_subscriptions(team.code, new_captain_device_id),
        'confirmations': _captain_recovery_confirmations(
            team.code, members_by_device, membership or join_request),
    }
    already_done = (membership is not None and membership.role == 'captain'
                    and old_captain is None and old_owner_device_id == new_captain_device_id)
    if dry_run or already_done:
        return jsonify(recovery)

    # Claim the request before acting on it, as decide_join_request does.
    if join_request and JoinRequest.objects(member_id=member_id, team_code=team.code).delete() != 1:
        return jsonify({'reason': 'unknown_member'}), 404
    # Audited before the change, so an interrupted one is on record too.
    operator = (current_app.config.get('API_TOKENS') or {}).get(principal.get('key'), 'admin')
    log_audit(team.code, 'operator_captain_recovery', subject_member_id=member_id,
              subject_device_id=new_captain_device_id,
              detail=(f'old_captain={old_captain.member_id if old_captain else None} '
                      f'old_owner_device={old_owner_device_id} operator={operator} reason={reason}'))
    if join_request:
        membership = admit_requester(join_request)
    if membership is None or not make_sole_captain(membership):
        return jsonify({'reason': 'unknown_member'}), 404
    return jsonify(recovery)


# DELETE a team → reversible soft-archive (owner)
@team_admin_blueprint.route('/teams/<code>', methods=['DELETE'])
@device_auth_required
@rate_limited('write')
def delete_team(code):
    team = Team.objects(code=canonical_team_code(code) or code).first()
    if team is None:  # answered as for a non-owner: no team-existence oracle
        return jsonify({'reason': 'not_team_owner'}), 403
    denial = owner_denial(team)
    if denial:
        return denial

    # Idempotent: archiving an already-archived team still returns 200. Matches,
    # memberships, and stats are all preserved.
    team.archived = True
    team.archived_at = datetime.utcnow()
    team.save()
    return jsonify({'code': code, 'archived': True}), 200


# CLAIM ownership of an (unowned) team (captain; on a legacy team, an original member)
@team_admin_blueprint.route('/teams/<code>/claim', methods=['POST'])
@device_auth_required
@rate_limited('write')
def claim_team(code):
    team = Team.objects(code=canonical_team_code(code) or code).first()
    if team is None:  # answered as for a non-member: no team-existence oracle
        return jsonify({'reason': 'not_a_member'}), 403
    denial = require_member(team.code)
    if denial:
        return denial

    actor = effective_device_id()

    # Already the owner → idempotent no-op.
    if team.owner_device_id is not None and team.owner_device_id == actor:
        return jsonify({'claimed': False, 'is_owner': True}), 200

    # An owner with no active membership left before the leave-time handover
    # existed (PR #14 kept owner_device_id), so the team counts as unowned.
    if team.owner_device_id is not None and is_member(team.owner_device_id, team.code):
        return jsonify({'reason': 'already_owned'}), 403

    # Unowned: only the captain may take it (a team whose owner departed with
    # no member left is unowned, and must not go to whichever member asks first).
    captain_denial = require_captain(team.code)
    if captain_denial:
        return captain_denial
    # A legacy team's code may be guessable: its captain must also have been a
    # member when migrate_v3 ran.
    if is_legacy_team(team) and not is_original_member(actor, team):
        return jsonify({'reason': 'not_original_member'}), 403
    team.owner_device_id = actor
    team.save()
    return jsonify({'claimed': True, 'is_owner': True}), 200
