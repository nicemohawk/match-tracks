"""Team lifecycle management (proactive team admin).

Read/rename/archive a team and claim ownership of an auto-created stub. See
docs/team-management-contract.md for the frozen contract. Ownership is
creator-owned: the first device to create/claim a team owns it, and only the
owner, while still a member, may rename or archive it or raise its consent gate.
Deletion is a reversible soft-archive that preserves all matches and stats.
"""

import json
from datetime import datetime

from flask import Blueprint, current_app, jsonify

from match_tracks import legacy_registration, payload_limits
from match_tracks.auth import (auth, current_principal, device_auth_required,
                               effective_device_id)
from match_tracks.json_body import json_object
from match_tracks.memberships import (canonical_team_code, is_legacy_team,
                                     is_member, is_original_member, log_audit, owner_denial,
                                     principal_owns_team, require_captain,
                                     require_member)
from match_tracks.models import AuditLog, DeviceTeamMembership, Player, Team
from match_tracks.privacy import player_display_name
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


# OPERATOR view of pre-1.0 device registrations (admin APIKey only)
@team_admin_blueprint.route('/operator/legacy-devices', methods=['GET'])
@auth.login_required
@rate_limited('read')
def operator_legacy_devices():
    """Audited registrations (kept 90 days) and who has still to register.

    ``unregistered`` lists only devices holding a captaincy, a team ownership
    or a subscription.
    """
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403

    registered = [{
        'device_id': entry.subject_device_id,
        'registered_at': entry.created_at.strftime(TIMESTAMP_FORMAT),
        **json.loads(entry.detail),
    } for entry in AuditLog.objects(action='legacy_device_registered').order_by('-created_at')]

    team_roles = [('captain', row.team_code, row.device_id)
                  for row in DeviceTeamMembership.objects(role='captain', removed_at=None)]
    team_roles += [('owner', team.code, team.owner_device_id)
                   for team in Team.objects(owner_device_id__ne=None)]
    holdings = legacy_registration.unregistered_holdings(team_roles)
    team_names = dict(Team.objects.scalar('code', 'name'))
    unregistered = [{
        'device_id': device_id,
        'player_name': player_display_name(Player.objects(device_id=device_id).first()),
        'holds': [{'role': role, 'team_code': team_code, 'team_name': team_names.get(team_code)}
                  for role, team_code in held],
    } for device_id, held in holdings.items()]

    closes_at = current_app.config.get('LEGACY_REGISTRATION_CLOSES_AT')
    return jsonify({
        'closes_at': closes_at.strftime(TIMESTAMP_FORMAT) if closes_at else None,
        'closed': legacy_registration.registration_closed(),
        'days_remaining': legacy_registration.days_remaining(closes_at) if closes_at else None,
        'registered': registered,
        'registered_kept_days': 90,  # the AuditLog TTL
        'unregistered': unregistered,
    })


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
