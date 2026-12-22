"""Minors privacy & compliance (V2 §5): initials rendering, guardian consent,
consent-gated rosters, explicit team creation, and full device data deletion.
"""

import uuid as uuid_module
from datetime import datetime, time, timezone

from flask import Blueprint, current_app, jsonify, request
from mongoengine import NotUniqueError

from match_tracks import field_service, payload_limits, seeding
from match_tracks.auth import device_auth_required, effective_device_id
from match_tracks.json_body import json_object
from match_tracks.memberships import (active_membership, actor_denial,
                                       effective_join_policy,
                                       generate_unique_team_code, log_audit, team_code_pair)
from match_tracks.models import (CommunityField, ContentReport, Device, DeviceBlock,
                                 DeviceSchema, DeviceSecret, DeviceTeamMembership,
                                 Entitlement, ErasedMemberId, IdempotencyRecord,
                                 JoinDecline, JoinRequest,
                                 LiveStatus, Match, MatchComment, MatchEvent,
                                 Player, RetiredMemberId, SeedRequest, Team, TeamLineup,
                                 TeamNext)
from match_tracks.rate_limit import rate_limited

privacy_blueprint = Blueprint('privacy', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


def display_name(full_name, initials_only):
    """Render a player's name honoring the initials_only privacy flag.

    "Ben Lachman" with initials_only becomes "B. L."; without, unchanged.
    """
    if full_name is None:
        return None
    if not initials_only:
        return full_name
    initials = [word[0].upper() for word in full_name.split() if word]
    if not initials:
        return full_name
    return ' '.join(f'{letter}.' for letter in initials)


def player_display_name(player):
    """Display name for a Player row (None-safe)."""
    if player is None:
        return None
    return display_name(player.name, player.initials_only)


def consent_blocked(player, team):
    """True when the team requires guardian consent the player hasn't given."""
    if team is None or not team.requires_consent:
        return False
    return player is None or player.consent_acknowledged_at is None


# RECORD guardian consent
@privacy_blueprint.route('/devices/<identifier>/consent', methods=['POST'])
@device_auth_required
@rate_limited('write')
def record_consent(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    json_data = json_object()
    if json_data.get('acknowledged') is not True:
        return jsonify({'reason': 'not_acknowledged'}), 400

    device_id = str(identifier).lower()
    player = Player.objects(device_id=device_id).first() or Player(device_id=device_id)
    player.consent_acknowledged_at = datetime.utcnow()
    player.updated_at = datetime.utcnow()
    player.save()

    return jsonify({
        'acknowledged_at': player.consent_acknowledged_at.strftime(TIMESTAMP_FORMAT),
    })


# CREATE a team explicitly (the only way to set requires_consent)
@privacy_blueprint.route('/teams', methods=['POST'])
@device_auth_required
@rate_limited('write')
def create_team():
    json_data = json_object()
    idempotency_key = request.headers.get('Idempotency-Key')
    if idempotency_key is not None and not 1 <= len(idempotency_key) <= MAX_IDEMPOTENCY_KEY_LENGTH:
        return jsonify({'reason': 'invalid_idempotency_key'}), 400
    scope = _idempotency_scope()

    if idempotency_key is not None:
        existing = IdempotencyRecord.objects(scope=scope, key=idempotency_key).first()
        if existing is not None:
            return _replay_idempotent_team(existing)

    # Join codes are always server-generated; any client-supplied code is ignored.
    limit_denial = payload_limits.check_strings(json_data, ('name',))
    if limit_denial:
        return limit_denial

    join_policy = json_data.get('join_policy', 'approval')
    if join_policy not in ('approval', 'open'):
        return jsonify({'reason': 'invalid_join_policy'}), 400

    # Actor is the authenticated acting device. ``force_insert`` makes a code
    # collision raise instead of silently replacing the existing team.
    creator_device_id = effective_device_id()
    for _attempt in range(TEAM_CREATE_ATTEMPTS):
        team = Team(code=generate_unique_team_code(),
                    name=json_data.get('name'),
                    requires_consent=bool(json_data.get('requires_consent', False)),
                    join_policy=join_policy,
                    owner_device_id=creator_device_id,
                    archived=False)
        try:
            team.save(force_insert=True)
            break
        except NotUniqueError:
            continue
    else:
        return jsonify({'reason': 'team_code_unavailable'}), 503

    # The creator is the team's first member and captain from the start, so a
    # stranger holding the shared code can't join first and capture captaincy.
    creator_membership = None
    if creator_device_id:
        creator_membership = DeviceTeamMembership(
            device_id=creator_device_id, team_code=team.code,
            member_id=str(uuid_module.uuid4()), role='captain')
        creator_membership.save()

    if idempotency_key is not None:
        try:
            IdempotencyRecord(scope=scope, key=idempotency_key, team_code=team.code).save()
        except NotUniqueError:
            # Lost a create race: discard our team and answer with the winner's.
            if creator_membership is not None:
                creator_membership.delete()
            team.delete()
            return _replay_idempotent_team(
                IdempotencyRecord.objects(scope=scope, key=idempotency_key).first())
    return jsonify({'team': _team_json(team)}), 201


MAX_IDEMPOTENCY_KEY_LENGTH = 128
TEAM_CREATE_ATTEMPTS = 5


def _idempotency_scope():
    """Keys are per acting device."""
    return 'device:%s' % effective_device_id()


def _replay_idempotent_team(record):
    team = Team.objects(code=record.team_code).first()
    if team is None:
        return jsonify({'reason': 'idempotency_key_reused'}), 409
    return jsonify({'team': _team_json(team)}), 200


def _team_json(team):
    return {
        'code': team.code,
        **team_code_pair(team),
        'name': team.name,
        'requires_consent': bool(team.requires_consent),
        'join_policy': effective_join_policy(team),
    }


# DELETE a device and everything it contributed (compliance path — never
# rate-limited: an exhausted write bucket must not drop an erasure request)
@privacy_blueprint.route('/devices/<device_id>', methods=['DELETE'])
@device_auth_required
def delete_device_data(device_id):
    denial = actor_denial(device_id)
    if denial:
        return denial

    normalized_device_id = str(device_id).lower()

    Match.objects(device_id=normalized_device_id).delete()

    # A field outline no other device observed may be a private place (a back
    # garden), so it goes, with the alias stubs that point at it (S28-3). One
    # another device also observed is a shared pitch: it stays, unlinked below.
    # A pitch found in satellite imagery was never private: it reverts to an
    # unconfirmed seed, without the device's outline and counts (S28-7).
    sole_contributor_fields = CommunityField.objects(__raw__={
        'merged_into': None,
        '$or': [{'contributing_device_ids': normalized_device_id},
                {'device_id': normalized_device_id}],
        'contributing_device_ids': {'$not': {'$elemMatch': {'$ne': normalized_device_id}}},
    })
    reverted_seed_uuids = list(sole_contributor_fields.filter(seeded_origin=True).scalar('uuid'))
    sole_contributor_field_uuids = list(
        sole_contributor_fields.filter(seeded_origin__ne=True).scalar('uuid'))
    alias_uuids = list(CommunityField.objects(
        merged_into__in=sole_contributor_field_uuids).scalar('uuid'))
    alias_uuids += CommunityField.objects(
        merged_into__in=reverted_seed_uuids, device_id=normalized_device_id).scalar('uuid')
    CommunityField.objects(uuid__in=reverted_seed_uuids).update(
        set__seeded=True, set__contributing_device_ids=[], set__observation_count=0,
        set__confidence=0.25, set__source='community', set__has_trained_observation=False,
        set__trained_observation_count=0, set__outline=None, set__device_id=None,
        set__merged_upload_uuids=[])
    CommunityField.objects(uuid__in=sole_contributor_field_uuids + alias_uuids).delete()
    seeding.delete_cached_imagery(sole_contributor_field_uuids + alias_uuids)

    # Shared field observations: decrement counts, keep the merged community geometry.
    for field in CommunityField.objects(contributing_device_ids=normalized_device_id):
        field.contributing_device_ids = [
            contributor for contributor in field.contributing_device_ids
            if contributor != normalized_device_id
        ]
        field.observation_count = max(1, (field.observation_count or 1) - 1)
        confidence_base = (field_service.CONFIDENCE_BASE_TRAINED
                           if field.has_trained_observation
                           else field_service.CONFIDENCE_BASE_INFERRED)
        field.confidence = field_service.compute_confidence(
            confidence_base, field.observation_count)
        field.save()

    # The device's own comments go with it (no tombstone: that kept the body
    # and the author id), and so do its reports and idempotency records.
    MatchComment.objects(author_device=normalized_device_id).delete()
    ContentReport.objects(reporter_device_id=normalized_device_id).delete()
    IdempotencyRecord.objects(scope='device:%s' % normalized_device_id).delete()
    # Leave the community field (merged geometry) but drop the original-uploader link.
    CommunityField.objects(device_id=normalized_device_id).update(set__device_id=None)
    # Teams it owned pass to their new captain below, as when an owner leaves
    # (hand_ownership_to_captain after reassign_captain).
    Team.objects(legacy_member_device_ids=normalized_device_id).update(
        pull__legacy_member_device_ids=normalized_device_id)

    # V3 §7: clear this device's team footprint — membership, lineup slots,
    # next-match entries, lineup authorship, pending requests and the device
    # secret — and hand over captaincy on any team it led.
    from match_tracks import memberships
    # Read in the order an id moves (request, membership, retired), to miss none.
    requested_member_ids = set(
        JoinRequest.objects(device_id=normalized_device_id).scalar('member_id'))
    device_memberships = list(
        DeviceTeamMembership.objects(device_id=normalized_device_id))
    member_ids = {m.member_id for m in device_memberships if m.member_id}
    affected_teams = {m.team_code for m in device_memberships}
    retired_member_ids = set(
        RetiredMemberId.objects(device_id=normalized_device_id).scalar('member_id'))
    issued_member_ids = requested_member_ids | member_ids | retired_member_ids

    # Tombstones first. ``create_block`` and ``delete_and_retire`` check them once
    # they have stored a row, so a row this erasure misses below is withdrawn; and
    # an erasure that stops part-way still finds the ids when it is sent again.
    for member_id in issued_member_ids:
        ErasedMemberId.objects(member_id=member_id).update_one(
            set__erased_on=datetime.combine(datetime.utcnow(), time.min), upsert=True)

    # Reports about this device's members no longer point at anyone.
    reported_identifiers = list(issued_member_ids | {normalized_device_id})
    ContentReport.objects(target_id__in=reported_identifiers).update(set__target_id=None)

    LiveStatus.objects(device_id=normalized_device_id).delete()
    JoinRequest.objects(device_id=normalized_device_id).delete()
    DeviceTeamMembership.objects(device_id=normalized_device_id).delete()
    RetiredMemberId.objects(device_id=normalized_device_id).delete()
    DeviceBlock.objects(blocker_device_id=normalized_device_id).delete()
    DeviceBlock.objects(blocked_device_id=normalized_device_id).delete()
    JoinDecline.objects(device_id=normalized_device_id).delete()
    # Events on a team timeline are counted so the app can state how many
    # shared-timeline entries the erasure removed.
    deleted_team_events = MatchEvent.objects(
        device_id=normalized_device_id, team_code__nin=[None, '']).delete()
    MatchEvent.objects(device_id=normalized_device_id).delete()
    SeedRequest.objects(device_id=normalized_device_id).delete()
    DeviceSecret.objects(device_id=normalized_device_id).delete()

    for team_code in affected_teams:
        lineup = TeamLineup.objects(team_code=team_code).first()
        if lineup is not None:
            kept = [slot for slot in (lineup.slots or [])
                    if slot.get('member_id') not in member_ids]
            changed = len(kept) != len(lineup.slots or [])
            if lineup.updated_by_device == normalized_device_id:
                lineup.updated_by_device = None
                changed = True
            if changed:
                lineup.slots = kept
                lineup.save()
        nxt = TeamNext.objects(team_code=team_code).first()
        if nxt is not None and nxt.entries:
            kept_entries = [entry for entry in nxt.entries
                            if entry.get('member_id') not in member_ids]
            if len(kept_entries) != len(nxt.entries):
                nxt.entries = kept_entries
                nxt.save()
        memberships.reassign_captain(team_code)
        memberships.hand_ownership_to_captain(team_code, normalized_device_id)
    # Teams it owned without being a member (or left memberless) become unowned.
    Team.objects(owner_device_id=normalized_device_id).update(unset__owner_device_id=True)

    Player.objects(device_id=normalized_device_id).delete()
    # The device's subscriptions are unlinked, not deleted: a Team row leaves
    # its team, which loses Team features until a captain attaches another
    # subscription (the App Store subscription itself is Apple's to cancel).
    # Apple keeps notifying about the subscription; keeping the unlinked row
    # marked erased stops those notifications (and receipts) from writing the
    # erased id back as its appAccountToken (S28-2). Pre-v4 rows have no
    # originalTransactionId for Apple to notify about, so they are deleted.
    for entitlement in Entitlement.objects(device_id=normalized_device_id):
        if entitlement.team_code:
            log_audit(entitlement.team_code, 'team_subscription_detached',
                      subject_device_id=normalized_device_id,
                      detail='device deleted')
    erased_at = datetime.utcnow()
    Entitlement.objects(device_id=normalized_device_id, original_transaction_id=None).delete()
    Entitlement.objects(device_id=normalized_device_id).update(
        set__device_id=None, set__team_code=None, set__device_erased_at=erased_at)
    Entitlement.objects(app_account_token=normalized_device_id).update(
        set__app_account_token=None, set__device_erased_at=erased_at)
    Device.objects(vendor_identifier=normalized_device_id).delete()

    # AuditLog rows that carry this device id (actor/subject) are kept on purpose:
    # they are the operator audit trail and expire on their own after 90 days (TTL).
    # The audit row is outside the cascade above (it only carries the device id).
    log_audit(None, 'device_deleted', subject_device_id=normalized_device_id)

    deletion_id = str(uuid_module.uuid4())
    current_app.logger.warning(
        'device data deletion: device=%s deletion_id=%s (backups purge within 30 days)',
        normalized_device_id, deletion_id)

    return jsonify({'deletion_id': deletion_id,
                    'deleted_team_events': deleted_team_events}), 202


# --- data export (GDPR/CCPA access) -----------------------------------------

def _json_safe(value):
    """Recursively convert Mongo values to JSON-safe ones (datetimes -> ISO8601 Z)."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime(TIMESTAMP_FORMAT)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _document_json(document, exclude=()):
    """A mongoengine document as a JSON-safe dict; ``_id`` becomes ``id``."""
    raw = document.to_mongo().to_dict()
    raw['id'] = raw.pop('_id', None)
    return _json_safe({key: value for key, value in raw.items() if key not in exclude})


# EXPORT everything the server holds about one device
@privacy_blueprint.route('/devices/<identifier>/export', methods=['GET'])
@device_auth_required
@rate_limited('read')
def export_device_data(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()

    legacy_device = Device.objects(vendor_identifier=device_id).first()
    player = Player.objects(device_id=device_id).first()

    memberships = []
    for membership in DeviceTeamMembership.objects(device_id=device_id).order_by('joined_at'):
        memberships.append({
            # Null once removed: until it is rotated, a team's code is also its join code.
            'team_code': None if membership.removed_at is not None else membership.team_code,
            'member_id': membership.member_id,
            'role': membership.role,
            'joined_at': _json_safe(membership.joined_at),
            'removed_at': _json_safe(membership.removed_at),
        })

    blocks = [{'member_id': block.blocked_member_id,
               'player_name': block.blocked_name,
               # Same rule as the blocks API: no team code once the device left or was removed.
               'team_code': (block.team_code
                             if active_membership(device_id, block.team_code) else None),
               'created_at': _json_safe(block.created_at)}
              for block in DeviceBlock.objects(blocker_device_id=device_id).order_by('created_at')]

    # Same rule for reports: whether a code was recognised says that the team exists.
    reports = [{**_document_json(report),
                'team_code': (report.team_code
                              if active_membership(device_id, report.team_code) else None)}
               for report in ContentReport.objects(
                   reporter_device_id=device_id).order_by('created_at')]

    join_requests = [{'team_code': request_row.team_code,
                      'requested_at': _json_safe(request_row.requested_at)}
                     for request_row in JoinRequest.objects(device_id=device_id)]
    join_declines = [{'team_code': decline.team_code,
                      'declined_at': _json_safe(decline.declined_at)}
                     for decline in JoinDecline.objects(device_id=device_id)]
    retired_member_ids = [{'member_id': retired.member_id,
                           # Same rule as a removed membership's.
                           'team_code': (retired.team_code
                                         if active_membership(device_id, retired.team_code)
                                         else None),
                           'was_member': retired.was_member,
                           'retired_at': _json_safe(retired.retired_at)}
                          for retired in RetiredMemberId.objects(
                              device_id=device_id).order_by('retired_at')]

    return jsonify({
        'device_id': device_id,
        'exported_at': _json_safe(datetime.utcnow()),
        'device': DeviceSchema().dump(legacy_device) if legacy_device else None,
        'player': _document_json(player, exclude=('device_id',)) if player else None,
        'memberships': memberships,
        'matches': [_document_json(match)
                    for match in Match.objects(device_id=device_id).order_by('recorded_at')],
        'events': [_document_json(event)
                   for event in MatchEvent.objects(device_id=device_id).order_by('date')],
        'comments': [_document_json(comment)
                     for comment in MatchComment.objects(author_device=device_id).order_by('posted_at')],
        'reports': reports,
        'blocks': blocks,
        'join_requests': join_requests,
        'join_declines': join_declines,
        'retired_member_ids': retired_member_ids,
        'entitlements': [_document_json(entitlement)
                         for entitlement in Entitlement.objects(device_id=device_id)],
    })
