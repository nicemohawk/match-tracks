"""Device-level blocking of other team members (App Review guideline 1.2).

A device blocks a teammate by the opaque ``member_id`` the app already sees;
the blocked device id is resolved and stored server-side only. Read paths that
return teammates' content call ``blocked_device_ids`` to omit it for the blocker.
"""

from datetime import datetime

from flask import Blueprint, jsonify
from mongoengine import NotUniqueError

from match_tracks.auth import device_auth_required, effective_device_id
from match_tracks.json_body import json_object
from match_tracks.memberships import (JOIN_REQUEST_LIFETIME, active_membership, actor_denial,
                                     role_of, was_on_team)
from match_tracks.models import (DeviceBlock, DeviceTeamMembership, ErasedMemberId, JoinRequest,
                                 Player, RetiredMemberId, Team)
from match_tracks.privacy import consent_blocked, player_display_name
from match_tracks.rate_limit import rate_limited

blocks_blueprint = Blueprint('blocks', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


def blocked_device_ids(blocker_device_id):
    """Device ids the given device has blocked (empty when none / no device)."""
    if not blocker_device_id:
        return []
    return [block.blocked_device_id for block in
            DeviceBlock.objects(blocker_device_id=str(blocker_device_id).lower())]


def requesting_blocked_device_ids():
    """Blocked device ids for the calling device (empty for device-less callers)."""
    return blocked_device_ids(effective_device_id())


def without_blocked(members_by_device):
    """``members_by_device`` minus the people the calling device has blocked."""
    hidden_device_ids = set(requesting_blocked_device_ids())
    return {device_id: row for device_id, row in members_by_device.items()
            if device_id not in hidden_device_ids}


def _block_json(block, viewer_device_id):
    """Wire form of a block. The canonical ``team_code`` is shown only while the
    blocker is an active member of that team; otherwise it is null. So is
    ``current_member_id``, the blocked person's id in that team now: rejoining
    gives them a new one, and team views carry only that."""
    is_member = active_membership(viewer_device_id, block.team_code) is not None
    current = active_membership(block.blocked_device_id, block.team_code) if is_member else None
    return {
        'member_id': block.blocked_member_id,
        'current_member_id': current.member_id if current else None,
        'player_name': block.blocked_name,
        'team_code': block.team_code if is_member else None,
        'created_at': block.created_at.strftime(TIMESTAMP_FORMAT),
    }


def _find_member(member_id):
    """The join request, membership or retired id that says whose the member_id
    is, or None. A leave moves an id from the membership to the retired ids, an
    accept from there to the membership: hence memberships twice, to miss neither."""
    return (JoinRequest.objects(member_id=member_id).first()
            or DeviceTeamMembership.objects(member_id=member_id).first()
            or RetiredMemberId.objects(member_id=member_id).first()
            or DeviceTeamMembership.objects(member_id=member_id).first())


def _visible_name(member, viewer_device_id):
    """The person's display name as the viewer sees it in the team now, or None:
    either isn't on that team, or the name is held back for consent. Only the
    captain sees who is asking to join."""
    viewer_role = role_of(viewer_device_id, member.team_code)
    if viewer_role is None:
        return None
    player = Player.objects(device_id=member.device_id).first()
    if isinstance(member, JoinRequest):
        is_live = member.requested_at > datetime.utcnow() - JOIN_REQUEST_LIFETIME
        return player_display_name(player) if viewer_role == 'captain' and is_live else None
    if isinstance(member, RetiredMemberId) or member.removed_at is not None:
        return None
    team = Team.objects(code=member.team_code).first()
    return None if consent_blocked(player, team) else player_display_name(player)


def _erased_denial(blocker_device_id, member_id):
    """(response, 410) when the member_id's device erased its data, also dropping
    a block that a request cut short by that erasure left; else None.

    While a record of the member_id exists the erasure is unfinished and the
    person may still be on a team, so blocks hold; it deletes them after the
    records."""
    if (ErasedMemberId.objects(member_id=member_id).first() is None
            or _find_member(member_id) is not None):
        return None
    DeviceBlock.objects(blocker_device_id=blocker_device_id,
                        blocked_member_id=member_id).delete()
    return jsonify({'reason': 'member_erased'}), 410


# BLOCK anyone the caller has seen, by member id (idempotent)
@blocks_blueprint.route('/devices/<identifier>/blocks', methods=['POST'])
@device_auth_required
@rate_limited('write')
def create_block(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    blocker_device_id = str(identifier).lower()
    member_id = json_object().get('member_id')
    if not isinstance(member_id, str) or not member_id:
        return jsonify({'reason': 'member_id_required'}), 400

    erased_denial = _erased_denial(blocker_device_id, member_id)
    if erased_denial:
        return erased_denial

    # Before the lookup: a block outlives every record of the member_id.
    existing = DeviceBlock.objects(blocker_device_id=blocker_device_id,
                                   blocked_member_id=member_id).first()
    if existing is not None:
        return jsonify(_block_json(existing, blocker_device_id)), 200

    member = _find_member(member_id)
    # Asking to join, or having left, is told only to someone who was on the team.
    if member is None or not (isinstance(member, DeviceTeamMembership)
                              or was_on_team(blocker_device_id, member.team_code)):
        return jsonify({'reason': 'member_not_found'}), 404
    if member.device_id == blocker_device_id:
        return jsonify({'reason': 'cannot_block_self'}), 400

    block = DeviceBlock(blocker_device_id=blocker_device_id,
                        blocked_member_id=member_id,
                        blocked_device_id=member.device_id,
                        blocked_name=_visible_name(member, blocker_device_id),
                        team_code=member.team_code)
    status_code = 201
    try:
        block.save()
    except NotUniqueError:  # a concurrent duplicate request won the insert
        block = DeviceBlock.objects(blocker_device_id=blocker_device_id,
                                    blocked_member_id=member_id).first()
        status_code = 200
    # An erasure writes its tombstones, then deletes the member_id's records, then
    # blocks: one that ran since the first check may have missed this row.
    erased_denial = _erased_denial(blocker_device_id, member_id)
    if erased_denial:
        return erased_denial
    if block is None:  # the duplicate's block was lifted again meanwhile
        return jsonify({'reason': 'member_not_found'}), 404
    return jsonify(_block_json(block, blocker_device_id)), status_code


# UNBLOCK: lifts every block of that person's device, since the content filter
# is by device and the same person may have been blocked via another team.
@blocks_blueprint.route('/devices/<identifier>/blocks/<member_id>', methods=['DELETE'])
@device_auth_required
@rate_limited('write')
def delete_block(identifier, member_id):
    denial = actor_denial(identifier)
    if denial:
        return denial

    blocker_device_id = str(identifier).lower()
    block = DeviceBlock.objects(blocker_device_id=blocker_device_id,
                                blocked_member_id=member_id).first()
    blocked_device_id = block.blocked_device_id if block else None
    if block is None:  # perhaps the id they have now, or for the captain a request's
        member = _find_member(member_id)
        caller_role = role_of(blocker_device_id, member.team_code) if member else None
        if caller_role == 'captain' or (caller_role and isinstance(member, DeviceTeamMembership)):
            blocked_device_id = member.device_id
    lifted = blocked_device_id and DeviceBlock.objects(
        blocker_device_id=blocker_device_id, blocked_device_id=blocked_device_id).delete()
    if not lifted:
        return jsonify({'reason': 'block_not_found'}), 404
    return '', 204


# LIST the device's blocks
@blocks_blueprint.route('/devices/<identifier>/blocks', methods=['GET'])
@device_auth_required
@rate_limited('read')
def list_blocks(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    blocks = DeviceBlock.objects(
        blocker_device_id=str(identifier).lower()).order_by('created_at')
    return jsonify({'blocks': [_block_json(block, str(identifier).lower())
                               for block in blocks]})
