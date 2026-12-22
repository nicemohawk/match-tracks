"""Multi-team membership (V2 §6) + captain-led roles (V3 §1/§3).

A device may belong to many teams via the ``device_teams`` collection;
``players.team_code`` remains the *default* team for V1 compatibility and
counts as an implicit membership. V3 adds per-team ``member_id`` (the only
identity exposed about a teammate — never a device id), a ``role``
(captain|coach|player), soft removal (``removed_at``), a rotatable join code,
and a per-device secret.
"""

import secrets
import string
import uuid as uuid_module
from datetime import datetime, timedelta

from flask import Blueprint, current_app, g, jsonify, request
from mongoengine import NotUniqueError

from match_tracks import attest, join_rate
from match_tracks.auth import (auth, bootstrap_device_denial, current_principal,
                              device_auth_required, effective_device_id,
                              hash_device_secret)
from match_tracks.json_body import json_object
from match_tracks.models import (AuditLog, DeviceBlock, DeviceChallenge, DeviceSecret,
                                 DeviceTeamMembership, ErasedMemberId, JoinDecline,
                                 JoinRequest, LiveStatus, Player, RetiredMemberId, Team,
                                 TeamLineup, TeamNext)
from match_tracks.rate_limit import rate_limited

memberships_blueprint = Blueprint('memberships', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
CHALLENGE_LIFETIME = timedelta(minutes=5)
MAX_OUTSTANDING_CHALLENGES = 5  # per (claimed device id, client IP)
JOIN_REQUEST_LIFETIME = timedelta(days=14)
JOIN_DECLINE_COOLDOWN = timedelta(days=7)
JOIN_POLICIES = ('approval', 'open')


# --- team code resolution (V3 §3 rotatable codes) --------------------------

def _presented_code_variants(presented_code):
    """Lookup keys for a presented code: as typed (trimmed), then upper-cased.

    Server-minted codes are upper case, so a code typed in lower case still
    resolves. The as-typed key comes first so a legacy mixed-case code (from
    before codes were server-generated) keeps resolving exactly as stored.
    """
    trimmed = str(presented_code).strip()
    upper_cased = trimmed.upper()
    return [trimmed] if upper_cased == trimmed else [trimmed, upper_cased]


def canonical_team_code(presented_code):
    """Map a presented join code to its team's immutable ``code``, or None.

    The immutable ``code`` always resolves to itself: it is the id clients key
    on, and rotation never changes it (joining by it after a rotation is still
    refused, see ``resolve_join``). Otherwise resolves the live ``current_code``
    and, within the 30-day grace, a rotated team's ``previous_code``. Codes are
    case-insensitive (see ``_presented_code_variants``). Returns None for
    unknown codes and expired previous codes.
    """
    if not presented_code:
        return None
    for candidate in _presented_code_variants(presented_code):
        resolved = _canonical_team_code_exact(candidate)
        if resolved is not None:
            return resolved
    return None


def _canonical_team_code_exact(presented_code):
    team = Team.objects(code=presented_code).first()
    if team is not None:
        return team.code
    team = Team.objects(current_code=presented_code).first()
    if team is not None:
        return team.code
    team = Team.objects(previous_code=presented_code).first()
    if team is not None and _grace_active(team):
        return team.code
    return None


def _grace_active(team):
    return (team.previous_code_access_until is not None
            and team.previous_code_access_until > datetime.utcnow())


# Uppercase letters + digits minus the visually ambiguous 0, O, 1, I, L.
TEAM_CODE_ALPHABET = ''.join(
    character for character in string.ascii_uppercase + string.digits
    if character not in '01OIL')


def generate_unique_team_code():
    """Mint a random join code that no team uses as code/current/previous code."""
    length = current_app.config.get('TEAM_CODE_LENGTH', 8)
    for _attempt in range(1000):  # bounded: a tiny TEAM_CODE_LENGTH must not spin forever
        candidate = ''.join(secrets.choice(TEAM_CODE_ALPHABET) for _ in range(length))
        if (Team.objects(code=candidate).first() is None
                and Team.objects(current_code=candidate).first() is None
                and Team.objects(previous_code=candidate).first() is None
                and canonical_team_code(candidate) is None):
            return candidate
    raise RuntimeError('could not mint a unique team code; check TEAM_CODE_LENGTH')


def resolve_join(presented_code):
    """Classify a join code: ('ok', team) | ('rotated', team) | ('unknown', None).

    'rotated' means an old code whose team has moved on — joins are refused at
    once (V3 §3), independent of the read grace. Case-insensitive like
    ``canonical_team_code``.
    """
    for candidate in _presented_code_variants(presented_code):
        status, team = _resolve_join_exact(candidate)
        if status != 'unknown':
            return status, team
    return ('unknown', None)


def _resolve_join_exact(presented_code):
    team = Team.objects(current_code=presented_code).first()
    if team is not None:
        return ('ok', team)
    team = Team.objects(code=presented_code).first()
    if team is not None:
        if not team.current_code or team.current_code == team.code:
            return ('ok', team)
        return ('rotated', team)
    team = Team.objects(previous_code=presented_code).first()
    if team is not None:
        return ('rotated', team)
    return ('unknown', None)


def advertised_code(team):
    """The code the app should show/send for a team (its current join code)."""
    return team.current_code or team.code


def team_code_pair(team):
    """The wire pair for a team a device may know: ``team_code`` is the
    canonical immutable id, ``join_code`` the currently advertised code."""
    return {'team_code': team.code, 'join_code': advertised_code(team)}


def effective_join_policy(team):
    """'approval' when the team needs captain approval to join, else 'open'.

    ``requires_consent`` always forces approval; legacy rows with no
    ``join_policy`` stay open.
    """
    if team.requires_consent or team.join_policy == 'approval':
        return 'approval'
    return 'open'


def is_legacy_team(team):
    """True for a team from before server-minted codes (its code may be guessable).

    Before ``migrate_v3`` runs such a team has no ``join_policy``; after, it has
    ``legacy_member_device_ids``. Teams created by ``POST /teams`` have neither.
    """
    return team.join_policy is None or team.legacy_member_device_ids is not None


def is_original_member(device_id, team):
    """True when the device was a member of legacy `team` when it was migrated."""
    return device_id in (team.legacy_member_device_ids or ())


def live_join_requests(**filters):
    """JoinRequest rows younger than 14 days (the TTL sweep is lazy)."""
    return JoinRequest.objects(
        requested_at__gt=datetime.utcnow() - JOIN_REQUEST_LIFETIME, **filters)


def active_decline(device_id, team_code):
    """The device's decline for the team if still within the 7-day cooldown."""
    decline = JoinDecline.objects(device_id=device_id, team_code=team_code).first()
    if decline is None:
        return None
    if decline.declined_at + JOIN_DECLINE_COOLDOWN <= datetime.utcnow():
        return None
    return decline


# --- membership + role helpers ---------------------------------------------

def is_member(device_id, team_code):
    """True when the device has an active membership row for the team.

    A soft-removed membership (``removed_at`` set) does NOT count as a member.
    A legacy default team (``Player.team_code``) alone no longer does either:
    ``migrate_v3`` gives every such member a row and clears the rest.
    """
    if not device_id or not team_code:
        return False
    return DeviceTeamMembership.objects(device_id=device_id.lower(), team_code=team_code,
                                        removed_at=None).first() is not None


def active_membership(device_id, team_code):
    """The caller's non-removed membership row for the team, or None."""
    if not device_id:
        return None
    return DeviceTeamMembership.objects(
        device_id=device_id.lower(), team_code=team_code, removed_at=None).first()


def removed_membership(device_id, team_code):
    """The caller's soft-removed membership row for the team, or None."""
    if not device_id:
        return None
    return DeviceTeamMembership.objects(
        device_id=device_id.lower(), team_code=team_code,
        removed_at__ne=None).first()


def membership_by_member_id(team_code, member_id):
    """A team's membership row by its opaque member_id (removed or not)."""
    if not member_id:
        return None
    return DeviceTeamMembership.objects(team_code=team_code, member_id=member_id).first()


def was_on_team(device_id, team_code):
    """True when the device is or was a member of the team: active, removed, or
    left in the last 90 days. Having only asked to join doesn't count."""
    return (DeviceTeamMembership.objects(device_id=device_id, team_code=team_code).first()
            or RetiredMemberId.objects(device_id=device_id, team_code=team_code,
                                       was_member=True).first()) is not None


def delete_and_retire(rows):
    """Delete a queryset of memberships or join requests, keeping whose each
    member_id was (``RetiredMemberId``); returns how many rows were deleted.

    Recorded before the delete, so that an id never stops resolving in between.
    """
    was_member = rows._document is DeviceTeamMembership
    member_ids = [row.member_id for row in rows if row.member_id]
    for row in rows:
        if row.member_id:
            RetiredMemberId.objects(member_id=row.member_id).update_one(
                set__device_id=row.device_id, set__team_code=row.team_code,
                set__was_member=was_member, set__retired_at=datetime.utcnow(), upsert=True)
    deleted_count = rows.delete()
    withdraw_if_erased(member_ids)
    return deleted_count


def withdraw_if_erased(member_ids):
    """Delete the records of those member_ids whose device was erased; True if any.

    Call after storing a row for someone else's device. An erasure writes its
    tombstones, then deletes the rows, so one that ran meanwhile either finds the
    new row or has left a tombstone to find here. Blocks go last: ``create_block``
    accepts a member_id for as long as a record of it exists.
    """
    erased_member_ids = list(ErasedMemberId.objects(member_id__in=member_ids).scalar('member_id'))
    if erased_member_ids:
        DeviceTeamMembership.objects(member_id__in=erased_member_ids).delete()
        RetiredMemberId.objects(member_id__in=erased_member_ids).delete()
        DeviceBlock.objects(blocked_member_id__in=erased_member_ids).delete()
    return bool(erased_member_ids)


def admit_requester(join_request):
    """Make a join request claimed with ``delete_and_retire`` a membership with the
    same member_id; returns the device's active membership, or None when the
    device was erased meanwhile."""
    member_id, team_code = join_request.member_id, join_request.team_code
    if active_membership(join_request.device_id, team_code) is None:
        try:
            DeviceTeamMembership(device_id=join_request.device_id, team_code=team_code,
                                 member_id=member_id, role='player').save()
        except NotUniqueError:
            pass
    if withdraw_if_erased([member_id]):
        return None
    if membership_by_member_id(team_code, member_id) is not None:
        # The membership holds the id now. (A member who has left again retired it anew.)
        RetiredMemberId.objects(member_id=member_id, was_member=False).delete()
    ensure_team_roles(team_code)
    log_audit(team_code, 'join_request_accepted', subject_member_id=member_id)
    return active_membership(join_request.device_id, team_code)


def active_members_by_device(team_code):
    """``device_id -> active membership row`` for a team; build once per request.

    Team views show only these devices: a removed member's or a leaver's data
    leaves them. Their matches keep the team tag, so the data returns if the
    member is restored or rejoins.
    """
    return {row.device_id: row for row in DeviceTeamMembership.objects(
        team_code=team_code, removed_at=None)}


def role_of(device_id, team_code):
    """'captain'|'coach'|'player' for an active member, else None."""
    membership = active_membership(device_id, team_code)
    return membership.role if membership else None


def ensure_team_roles(team_code):
    """Backfill member_id and guarantee exactly one captain among active members.

    Idempotent and lazy (V3 §1): keeps live data correct whether or not the
    batch migration has run. The earliest member (by ``joined_at``) is captain
    when none is set; extra captains are demoted to the earliest.
    """
    active = list(DeviceTeamMembership.objects(
        team_code=team_code, removed_at=None).order_by('joined_at'))
    if not active:
        return
    for membership in active:
        if not membership.member_id:
            membership.member_id = str(uuid_module.uuid4())
            try:
                membership.save()
            except NotUniqueError:  # astronomically unlikely uuid clash
                membership.member_id = str(uuid_module.uuid4())
                membership.save()
    captains = [membership for membership in active if membership.role == 'captain']
    if not captains:
        active[0].role = 'captain'
        active[0].save()
        outdate_lineup_and_next(team_code)
    elif len(captains) > 1:
        keep = min(captains, key=lambda m: (m.joined_at or datetime.min))
        for membership in captains:
            if membership.id != keep.id:
                membership.role = 'player'
                membership.save()


def outdate_lineup_and_next(team_code):
    """Call after making someone coach or captain. What they fetched as a player
    lacks the people they blocked, so saving it with ``If-Match`` must get 412."""
    for document_class in (TeamLineup, TeamNext):
        stored = document_class.objects(team_code=team_code).first()
        if stored is not None and stored.updated_at is not None:
            # A second on at least: If-Match compares whole seconds.
            document_class.objects(team_code=team_code, updated_at=stored.updated_at).update_one(
                set__updated_at=max(datetime.utcnow(), stored.updated_at + timedelta(seconds=1)))


def reassign_captain(team_code):
    """Promote the longest-standing active member to captain if none remains."""
    ensure_team_roles(team_code)


def hand_ownership_to_captain(team_code, departed_device_id):
    """When the owner has left or been removed, the captain becomes owner.

    Call after ``reassign_captain``. A team left with no active member is
    unowned; its next member becomes captain and may claim it.
    """
    captain = DeviceTeamMembership.objects(
        team_code=team_code, role='captain', removed_at=None).first()
    Team.objects(code=team_code, owner_device_id=departed_device_id.lower()).update_one(
        set__owner_device_id=captain.device_id if captain else None)


# --- authorization gates (app routes only; admin keys never reach these) ----

def require_member(team_code):
    """None when the caller may read/act on the team; else (response, 403).

    A soft-removed device gets ``removed``; an unknown device-less caller (old
    build with no X-Device-ID) is allowed — membership unknown (V3 §0).
    """
    device_id = effective_device_id()
    if device_id is None:
        return None  # membership unknown → allow the read (V3 §0)
    if removed_membership(device_id, team_code):
        return jsonify({'reason': 'removed'}), 403
    if is_member(device_id, team_code):
        return None
    return jsonify({'reason': 'not_a_member'}), 403


def require_captain(team_code):
    """None when the caller is the captain; else (response, 403)."""
    if role_of(effective_device_id(), team_code) == 'captain':
        return None
    return jsonify({'reason': 'not_captain'}), 403


def require_coach_or_captain(team_code):
    """None when the caller may set formation/who's-in; else (response, 403)."""
    if role_of(effective_device_id(), team_code) in ('coach', 'captain'):
        return None
    return jsonify({'reason': 'not_allowed'}), 403


def actor_denial(identifier):
    """None when the authenticated device is `identifier`; else (response, 403).

    The credential (secret, or legacy key in the dual-accept window) was
    already verified by ``device_auth_required``; this only checks the path.
    """
    if effective_device_id() != str(identifier).lower():
        return jsonify({'reason': 'not_your_device'}), 403
    return None


def device_owns_team(device_id, team):
    """True when `device_id` is `team`'s owner and still a member of it.

    ``owner_device_id`` outlives the owner leaving or being removed, so owner
    powers also need current membership.
    """
    return (team.owner_device_id is not None
            and device_id == team.owner_device_id
            and is_member(device_id, team.code))


def principal_owns_team(team):
    """True when the caller may manage `team` (see ``device_owns_team``)."""
    return device_owns_team(effective_device_id(), team)


def owner_denial(team):
    """None when the caller owns `team`; else a (response, 403) tuple.

    A missing team is the caller's responsibility (404) before this is called.
    """
    if principal_owns_team(team):
        return None
    return jsonify({'reason': 'not_team_owner'}), 403


def log_audit(team_code, action, subject_member_id=None, detail=None,
              subject_device_id=None):
    """Record a role change / removal / operator action for 90 days (V3 §3/§7).

    A device action records the authenticated device as ``actor_device``. An
    operator action has no device actor; the operator's label goes in ``detail``.
    """
    principal = current_principal()
    if principal and principal.get('admin'):
        label = (current_app.config.get('API_TOKENS') or {}).get(principal.get('key'), 'admin')
        if not any(marker + label in (detail or '')
                   for marker in ('operator=', 'admin:', 'reviewer=')):
            detail = ' '.join(part for part in (detail, 'operator=%s' % label) if part)
    AuditLog(team_code=team_code, action=action,
             actor_device=effective_device_id(),
             subject_member_id=subject_member_id, detail=detail,
             subject_device_id=subject_device_id,
             request_id=g.get('request_id')).save()


# JOIN a team
@memberships_blueprint.route('/devices/<identifier>/teams', methods=['POST'])
@device_auth_required
@rate_limited('write')
def join_team(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()
    if not join_rate.join_allowed(device_id, request.remote_addr):
        return jsonify({'reason': 'rate_limited'}), 429

    json_data = json_object()
    presented_code = json_data.get('team_code')
    if not presented_code:
        return jsonify({'reason': 'team_code_required'}), 400

    status, team = resolve_join(presented_code)
    if status != 'ok':
        # Rotating the join code cuts off every earlier code, the canonical one
        # included, and says no more than for a code that never existed.
        # Codes are server-generated (POST /teams); joining never creates a team.
        return jsonify({'reason': 'team_not_found'}), 404
    if team.archived:
        return jsonify({'reason': 'team_archived'}), 409

    team_code = team.code  # canonical internal key

    if removed_membership(device_id, team_code):
        return jsonify({'reason': 'removed'}), 403

    existing = active_membership(device_id, team_code)
    if existing is not None:
        return jsonify({'joined': False, **team_code_pair(team)}), 200

    # A decline cooldown applies whatever the team's policy: switching a team to
    # `open` must not let a declined device straight back in.
    decline = active_decline(device_id, team_code)
    if decline is not None:
        retry_after = int((decline.declined_at + JOIN_DECLINE_COOLDOWN
                           - datetime.utcnow()).total_seconds())
        return jsonify({'reason': 'join_declined_recently',
                        'retry_after': max(retry_after, 1)}), 429

    # An approval team holds new joins as pending requests until the captain
    # accepts — except the very first member, who becomes captain so someone
    # can accept the rest. A device that already has a pending request stays
    # pending even if the team has since gone `open`: the captain still decides.
    # A memberless legacy team's code may be guessable, so only an original
    # member may take its captain seat; anyone else waits for one.
    has_active_members = DeviceTeamMembership.objects(
        team_code=team_code, removed_at=None).first() is not None
    # Expired requests count as absent: replace them.
    delete_and_retire(JoinRequest.objects(
        device_id=device_id, team_code=team_code,
        requested_at__lte=datetime.utcnow() - JOIN_REQUEST_LIFETIME))
    pending_request = live_join_requests(device_id=device_id, team_code=team_code).first()
    if has_active_members:
        held_for_captain = (effective_join_policy(team) == 'approval'
                            or pending_request is not None)
    else:
        held_for_captain = is_legacy_team(team) and not is_original_member(device_id, team)
    if held_for_captain:
        if pending_request is None:
            try:
                JoinRequest(member_id=str(uuid_module.uuid4()),
                            team_code=team_code, device_id=device_id).save()
            except NotUniqueError:
                pass  # a concurrent join already filed the (device, team) request
        return jsonify({'pending': True, **team_code_pair(team)}), 202

    delete_and_retire(JoinRequest.objects(device_id=device_id, team_code=team_code))
    role = 'player' if has_active_members else 'captain'
    try:
        DeviceTeamMembership(device_id=device_id, team_code=team_code,
                             member_id=str(uuid_module.uuid4()), role=role).save()
    except NotUniqueError:
        # A concurrent identical join won the race — still idempotent success.
        return jsonify({'joined': False, **team_code_pair(team)}), 200
    ensure_team_roles(team_code)
    return jsonify({'joined': True, **team_code_pair(team)}), 201


# LEAVE a team
@memberships_blueprint.route('/devices/<identifier>/teams/<code>', methods=['DELETE'])
@device_auth_required
@rate_limited('write')
def leave_team(identifier, code):
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()
    team_code = canonical_team_code(code) or code
    # Leaving drops only an active membership: a captain's soft removal must
    # survive a leave-and-rejoin, so the removed row stays and keeps blocking joins.
    delete_and_retire(DeviceTeamMembership.objects(
        device_id=device_id, team_code=team_code, removed_at=None))
    # Drop a matching legacy default team too, or is_member would still admit the device.
    Player.objects(device_id=device_id, team_code=team_code).update(team_code=None)
    delete_and_retire(JoinRequest.objects(device_id=device_id, team_code=team_code))
    LiveStatus.objects(device_id=device_id, team_code=team_code).delete()
    reassign_captain(team_code)
    hand_ownership_to_captain(team_code, device_id)
    return '', 204


# LIST memberships
@memberships_blueprint.route('/devices/<identifier>/teams', methods=['GET'])
@device_auth_required
@rate_limited('read')
def list_teams(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()
    memberships = DeviceTeamMembership.objects(
        device_id=device_id, removed_at=None).order_by('joined_at')
    teams = []
    for membership in memberships:
        team = Team.objects(code=membership.team_code).first()
        teams.append({
            'team_code': membership.team_code,
            'join_code': advertised_code(team) if team else membership.team_code,
            'team_name': team.name if team else None,
            'archived': bool(team.archived) if team else False,
            'joined_at': membership.joined_at.strftime(TIMESTAMP_FORMAT)
            if membership.joined_at else None,
            'status': 'active',
        })
    # Requests carry no team data (not even the name). Rows older than 14 days
    # stay visible as 'expired' until the 30-day TTL sweep removes them. Only
    # pending rows carry the advertised join code: a refused or lapsed device
    # must not learn a code the captain rotated to (``team_code`` is never
    # joinable once rotated).
    expiry_cutoff = datetime.utcnow() - JOIN_REQUEST_LIFETIME
    for join_request in JoinRequest.objects(device_id=device_id).order_by('requested_at'):
        team = Team.objects(code=join_request.team_code).first()
        if team is None:
            continue
        if join_request.requested_at > expiry_cutoff:
            request_row = {**team_code_pair(team), 'status': 'pending'}
        else:
            request_row = {'team_code': team.code, 'status': 'expired'}
        request_row['requested_at'] = join_request.requested_at.strftime(TIMESTAMP_FORMAT)
        teams.append(request_row)
    for decline in JoinDecline.objects(device_id=device_id).order_by('declined_at'):
        if active_decline(device_id, decline.team_code) is None:
            continue
        team = Team.objects(code=decline.team_code).first()
        if team is None:
            continue
        retry_after = int((decline.declined_at + JOIN_DECLINE_COOLDOWN
                           - datetime.utcnow()).total_seconds())
        teams.append({
            'team_code': team.code,
            'status': 'declined',
            'retry_after': max(retry_after, 1),
        })
    return jsonify({'teams': teams})


# --- per-device secret: App Attest challenge, issue, rotate, revoke ---------

def _attestation_from_body(body):
    key_id = body.get('key_id')
    attestation = body.get('attestation')
    challenge = body.get('challenge')
    present = all(isinstance(value, str) and value
                  for value in (key_id, attestation, challenge))
    return present, key_id, attestation, challenge


def _consume_challenge(challenge, device_id):
    """Atomically delete a live challenge for `device_id`; True when it existed."""
    cutoff = datetime.utcnow() - CHALLENGE_LIFETIME
    deleted = DeviceChallenge._get_collection().find_one_and_delete(
        {'_id': challenge, 'device_id': device_id, 'created_at': {'$gte': cutoff}})
    return deleted is not None


def _verified_attestation(identifier_device_id, body):
    """``(attest_key_id, VerifiedAttestation, None)`` or ``(None, None, denial)``.

    Consumes the challenge first (single use, even when verification fails).
    With ``ATTEST_ALLOW_UNVERIFIED`` (non-prod only) verification is skipped and
    a placeholder key is stored; otherwise attestation is mandatory.
    """
    unverified = attest.attest_unverified_allowed()
    present, key_id, attestation, challenge = _attestation_from_body(body)

    if not present and not unverified:
        return None, None, (jsonify({'reason': 'attestation_required'}), 400)

    if challenge:
        if not _consume_challenge(challenge, identifier_device_id):
            return None, None, (jsonify({'reason': 'challenge_invalid_or_used'}), 409)
    if unverified:
        try:
            stored_key_id = attest.canonical_key_id(key_id)
        except attest.AttestationError:  # placeholder material; store it as sent
            stored_key_id = key_id if isinstance(key_id, str) else None
        return (stored_key_id,
                attest.VerifiedAttestation(attest.UNVERIFIED_PLACEHOLDER_PUBLIC_KEY, None, None, None),
                None)

    app_id = attest.configured_app_id()
    if not app_id:
        # TODO(Ben): set ATTEST_APP_ID to "<TeamID>.com.nicemohawk.MatchTracker".
        return None, None, (jsonify({'reason': 'attestation_unconfigured'}), 503)
    try:
        verified = attest.verify_attestation(key_id, attestation, challenge, app_id)
    except attest.AttestationError as failure:
        # The verifier's reason is for operators only: returned, it would tell a
        # forger which check their attestation failed.
        current_app.logger.warning('attestation_invalid for device %s: %s',
                                   identifier_device_id, failure.reason)
        return None, None, (jsonify({'reason': 'attestation_invalid'}), 403)
    return verified.key_id, verified, None


# ISSUE a fresh App Attest challenge for this device
@memberships_blueprint.route('/devices/challenge', methods=['GET'])
@rate_limited('bootstrap', unauthenticated=True)
def issue_device_challenge():
    # Bootstrap route: no credential exists yet, only a (UUID) claimed device id.
    device_id = (request.headers.get('X-Device-ID') or '').lower()
    if not device_id:
        return jsonify({'reason': 'device_id_required'}), 400
    # Bound the live challenges per (claimed id, client IP). The 6th is refused
    # rather than evicting the oldest, so a caller who knows a device id can't
    # destroy a challenge that device is about to use, and keying on the IP too
    # means such a caller only fills its own quota, not the device's. Expired
    # ones don't count; the per-IP bootstrap limit bounds the total.
    live_cutoff = datetime.utcnow() - CHALLENGE_LIFETIME
    live_challenges = DeviceChallenge.objects(device_id=device_id, client_ip=request.remote_addr,
                                              created_at__gte=live_cutoff)
    if live_challenges.count() >= MAX_OUTSTANDING_CHALLENGES:
        oldest_live = live_challenges.order_by('created_at').first()
        retry_after = int((oldest_live.created_at - live_cutoff).total_seconds()) + 1
        response = jsonify({'message': 'rate limit exceeded',
                            'reason': 'too_many_outstanding_challenges'})
        response.headers['Retry-After'] = str(retry_after)
        return response, 429
    challenge = secrets.token_urlsafe(32)
    DeviceChallenge(challenge=challenge, device_id=device_id,
                    client_ip=request.remote_addr).save()
    expires_at = datetime.utcnow() + CHALLENGE_LIFETIME
    return jsonify({'challenge': challenge,
                    'expires_at': expires_at.strftime(TIMESTAMP_FORMAT)})


# ISSUE the per-device secret, once (V3 §1) — gated by App Attest
@memberships_blueprint.route('/devices/<identifier>/secret', methods=['POST'])
@rate_limited('bootstrap', unauthenticated=True)
def issue_device_secret(identifier):
    # Bootstrap route: no credential exists yet; attestation is the proof.
    denial = bootstrap_device_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()
    if DeviceSecret.objects(device_id=device_id).first() is not None:
        return jsonify({'reason': 'secret_already_issued'}), 409

    body = json_object()
    key_id, verified, attestation_denial = _verified_attestation(device_id, body)
    if attestation_denial:
        return attestation_denial

    secret = secrets.token_urlsafe(32)
    try:
        # force_insert: a plain save() on an explicit primary key would silently
        # replace a row created by a racing issuance.
        DeviceSecret(device_id=device_id, secret_hash=hash_device_secret(secret),
                     attest_key_id=key_id,
                     attest_public_key=verified.public_key_pem,
                     attest_environment=verified.environment,
                     attest_validation_category=verified.validation_category,
                     attest_bundle_version=verified.bundle_version).save(force_insert=True)
    except NotUniqueError:
        # Two unique keys can collide: the device id (primary key), or the
        # attested key already backing another device id.
        if DeviceSecret.objects(device_id=device_id).first() is None:
            return jsonify({'reason': 'attest_key_already_registered'}), 409
        return jsonify({'reason': 'secret_already_issued'}), 409
    return jsonify({'secret': secret}), 201


# ROTATE the per-device secret (requires the current, valid secret)
@memberships_blueprint.route('/devices/<identifier>/secret/rotate', methods=['POST'])
@device_auth_required
@rate_limited('write')
def rotate_device_secret(identifier):
    # No recovery by attestation: App Attest proves "a genuine app instance", not
    # "this device id". A lost secret means a fresh device id, or an operator.
    denial = actor_denial(identifier)
    if denial:
        return denial

    record = DeviceSecret.objects(device_id=str(identifier).lower()).first()
    if record is None:  # e.g. a legacy-key principal on a device with no secret yet
        return jsonify({'reason': 'device_secret_required'}), 401

    new_secret = secrets.token_urlsafe(32)
    record.secret_hash = hash_device_secret(new_secret)
    record.rotated_at = datetime.utcnow()
    record.save()
    return jsonify({'secret': new_secret}), 200


# REVOKE the per-device secret (operators only)
@memberships_blueprint.route('/devices/<identifier>/secret', methods=['DELETE'])
@auth.login_required
@rate_limited('write')
def revoke_device_secret(identifier):
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    record = DeviceSecret.objects(device_id=str(identifier).lower()).first()
    if record is None:
        return jsonify({'reason': 'no_secret_issued'}), 404
    record.revoked_at = datetime.utcnow()
    record.save()
    log_audit(None, 'device_secret_revoked', subject_device_id=record.device_id,
              detail='admin:%s' % (current_app.config.get('API_TOKENS') or {}).get(
                  principal.get('key'), 'admin'))
    return '', 204
