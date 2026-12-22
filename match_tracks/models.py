from datetime import datetime, timezone

from marshmallow import Schema, fields, post_dump, post_load, EXCLUDE

from match_tracks.db import db


# Models
# track is a permissive DictField ({"coordinates": [[lat, lon], ...]}), not a
# GeoJSON LineStringField: an offline-first client legitimately produces empty
# or single-point tracks (GPS denied, indoor, very short match), and the strict
# LineString validator would 500 the whole batch on one trackless session. This
# matches the V2 Match.track store and avoids the GeoJSON lon/lat swap (the wire
# format is [lat, lon]). No code does geospatial queries against these embeds.
class Session(db.EmbeddedDocument):
    track = db.DictField()
    recorded_at = db.DateTimeField(required=True, default=datetime.utcnow)
    uuid = db.StringField(null=True)  # V2: enables idempotent re-upload of the embedded copy


class Field(db.EmbeddedDocument):
    track = db.DictField()
    recorded_at = db.DateTimeField(required=True, default=datetime.utcnow)
    uuid = db.StringField(null=True)  # V2: enables idempotent re-upload of the embedded copy


class Device(db.Document):
    name = db.StringField(required=False)
    vendor_identifier = db.StringField(max_length=36, unique=True, required=True)
    sessions = db.EmbeddedDocumentListField(Session)
    fields = db.EmbeddedDocumentListField(Field)


# Schemas
#
# Hand-rolled plain-marshmallow schemas replacing the marshmallow-mongoengine
# ModelSchema (that git fork pinned marshmallow and blocked Python 3.12+).
# These are compatible with the old ModelSchema wire format:
#   - dump omits keys whose value is None (and empty-dict tracks), exactly as
#     the old ModelSchema did (it serialized the underlying mongoengine data);
#   - recorded_at is dumped as UTC with a trailing 'Z' (microseconds when
#     present; the old schema sent no zone), and tolerates a trailing 'Z' on
#     load (legacy clients send "2026-07-13T18:04:00Z");
#   - load() returns mongoengine model INSTANCES via @post_load, not dicts, and
#     tolerates unknown wire keys (Meta.unknown = EXCLUDE).
def _drop_empty(data):
    # Match the old ModelSchema, which serialized only the non-empty underlying
    # mongoengine data: a None value, an empty-dict track, or an empty
    # sessions/fields list was absent from the wire, not rendered as null/{}/[].
    return {key: value for key, value in data.items() if value not in (None, {}, [])}


class UtcDateTime(fields.DateTime):
    """Dumps as ISO 8601 UTC ending in ``Z``; a naive value (how Mongo returns them) is UTC."""

    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return None
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.isoformat() + 'Z'


class _EmbeddedSchema(Schema):
    """Shared behavior for the Session/Field embedded schemas."""
    class Meta:
        unknown = EXCLUDE

    uuid = fields.String(allow_none=True, load_default=None)
    track = fields.Raw(required=False, load_default=None)
    recorded_at = UtcDateTime(required=False)

    @post_dump
    def _drop_empty(self, data, **kwargs):
        return _drop_empty(data)


class SessionSchema(_EmbeddedSchema):
    @post_load
    def _make(self, data, **kwargs):
        return Session(**data)


class FieldSchema(_EmbeddedSchema):
    @post_load
    def _make(self, data, **kwargs):
        return Field(**data)


class DeviceSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.Function(
        lambda device: str(device.pk) if device.pk is not None else None,
        dump_only=True)
    name = fields.String(allow_none=True)
    vendor_identifier = fields.String(required=False)
    sessions = fields.Nested(SessionSchema, many=True, load_default=list)
    fields = fields.Nested(FieldSchema, many=True, load_default=list)

    @post_dump
    def _drop_empty(self, data, **kwargs):
        return _drop_empty(data)

    @post_load
    def _make(self, data, **kwargs):
        return Device(**data)


# Community field database
#
# These top-level collections back the crowd-sourced field database. Devices
# upload field outlines; the field service (see match_tracks/field_service.py)
# fits oriented rectangles to them and merges observations of the same physical
# pitch into a single canonical CommunityField row. Match tracks never feed it.
# All uuid values are stored as lowercase strings.
class Team(db.Document):
    meta = {'collection': 'teams',
            'indexes': ['owner_device_id', 'current_code', 'previous_code']}
    code = db.StringField(primary_key=True)  # immutable internal key (never rotated)
    name = db.StringField(null=True)
    requires_consent = db.BooleanField(default=False)  # V2 §5: minors teams gate rosters
    created_at = db.DateTimeField(default=datetime.utcnow)
    owner_device_id = db.StringField(null=True)  # lowercase device id; None = unowned
    archived = db.BooleanField(default=False)  # soft-archive (reversible)
    archived_at = db.DateTimeField(null=True)
    # V3 §3: rotatable join code. current_code is the advertised code (defaults
    # to `code`); previous_code keeps the prior code resolving for a 30-day grace
    # after a rotation. Everything else keys off the immutable `code`.
    current_code = db.StringField(null=True)
    previous_code = db.StringField(null=True)
    previous_code_access_until = db.DateTimeField(null=True)
    # Operator moderation (guideline 1.2): an operator rename/archive locks that
    # field against owner edits until an operator clears it.
    name_locked_by_operator = db.BooleanField(default=False)
    archive_locked_by_operator = db.BooleanField(default=False)
    # Captain-approved joins: 'approval' | 'open'. None (legacy rows) reads as
    # 'open'; requires_consent always behaves as 'approval'.
    join_policy = db.StringField(null=True, choices=('approval', 'open'))
    # Set by migrate_v3 on legacy teams (no join_policy: they predate
    # server-minted codes): the devices that were members then, possibly [].
    # Only they may claim the team or take its empty captain seat. None for
    # teams created by POST /teams.
    legacy_member_device_ids = db.ListField(db.StringField(), null=True, default=None)


class Player(db.Document):
    meta = {'collection': 'players'}
    device_id = db.StringField(required=True, unique=True)
    name = db.StringField(null=True)
    team_code = db.StringField(null=True)  # V2: now the DEFAULT team; memberships live in device_teams
    initials_only = db.BooleanField(default=False)  # V2 §5: render "B. L." everywhere
    consent_acknowledged_at = db.DateTimeField(null=True)  # V2 §5
    updated_at = db.DateTimeField(default=datetime.utcnow)


class CommunityField(db.Document):
    meta = {
        'collection': 'community_fields',
        'indexes': [
            ('rect_center_lat', 'rect_center_lon'),
            'merged_into',
            'sport_id',
            ('device_id', 'created_at', 'uuid'),  # legacy GET /fields/ pages
        ],
    }
    uuid = db.StringField(primary_key=True)
    device_id = db.StringField(null=True)  # original uploader
    name = db.StringField(null=True)
    outline = db.ListField(null=True)  # raw [[lat, lon], ...]
    rect_center_lat = db.FloatField()
    rect_center_lon = db.FloatField()
    rect_length_m = db.FloatField()
    rect_width_m = db.FloatField()
    rect_heading_deg = db.FloatField()
    source = db.StringField()  # 'trained' | 'inferred' | 'community' (free strings)
    observation_count = db.IntField(default=1)
    confidence = db.FloatField()
    has_trained_observation = db.BooleanField(default=False)
    trained_observation_count = db.IntField()  # walks only; missing on older rows
    contributing_device_ids = db.ListField(db.StringField())
    sport_id = db.StringField(null=True)  # V2 §4: None means soccer
    seeded = db.BooleanField(default=False)  # V2 §8: from satellite imagery, unconfirmed
    seeded_origin = db.BooleanField(default=False)  # from imagery, confirmed or not
    created_at = db.DateTimeField(default=datetime.utcnow)
    merged_into = db.StringField(null=True)  # canonical uuid when this row is an alias stub
    merge_pending = db.BooleanField()  # on a stub: its outline is not merged yet
    merged_upload_uuids = db.ListField(db.StringField())  # stubs whose outline is merged here


class Match(db.Document):
    meta = {
        'collection': 'matches',
        'indexes': ['device_id', 'team_code', '-recorded_at',
                    ('device_id', 'recorded_at', 'uuid')],  # legacy GET /sessions/ pages
    }
    uuid = db.StringField(primary_key=True)
    device_id = db.StringField(required=True)
    field_uuid = db.StringField(null=True)
    recorded_at = db.DateTimeField()
    duration_s = db.FloatField(null=True)
    track = db.DictField()  # {'coordinates': [...]}
    events = db.ListField(db.DictField())
    stats = db.DictField()
    team_code = db.StringField(null=True)
    sport_id = db.StringField(null=True)  # V2 §4: None means soccer
    created_at = db.DateTimeField(default=datetime.utcnow)


# V2 documents (see docs/backend-v2-architecture.md — the binding contract)

class MatchEvent(db.Document):
    """One tagged match event, indexed for the team event timeline (V2 §11).

    Fed provisionally by ``new_events`` on ``POST /devices/<id>/live`` during a
    match, then reconciled authoritatively from ``sessions.events[]`` when the
    match is uploaded (uploaded copy replaces the provisional one, keyed by
    event id). ``coach_label`` is the coach annotation — kept separate from the
    player's ``note`` and preserved across reconciliation. ``device_id`` is the
    author, resolved to a name (initials_only-respecting) at read time.
    """
    meta = {'collection': 'match_events',
            'indexes': ['match_uuid', ('team_code', 'date')]}
    event_uuid = db.StringField(primary_key=True)   # lowercase event id
    match_uuid = db.StringField(required=True)
    team_code = db.StringField(null=True)
    device_id = db.StringField(null=True)           # author device, for player_name
    kind = db.StringField(null=True)                # raw kind string, passthrough
    date = db.DateTimeField(null=True)
    note = db.StringField(null=True)                # player's own note
    source = db.StringField(null=True)              # 'manual'/'automatic' (None => manual)
    coach_label = db.StringField(null=True)         # coach annotation (§11)
    provisional = db.BooleanField(default=True)     # True = live-log only; False = reconciled
    created_at = db.DateTimeField(default=datetime.utcnow)
    # Operator moderation (App Review 1.2): hiding the event drops it from reads;
    # hiding only the annotation blanks coach_label while the event stays visible.
    hidden_at = db.DateTimeField(null=True)
    hidden_by = db.StringField(null=True)
    coach_label_hidden_at = db.DateTimeField(null=True)
    coach_label_hidden_by = db.StringField(null=True)


class LiveStatus(db.Document):
    """Latest live-match snapshot per device; overwritten on every accepted update."""
    meta = {'collection': 'live_status', 'indexes': ['team_code']}
    device_id = db.StringField(primary_key=True)
    team_code = db.StringField(null=True)
    match_uuid = db.StringField(null=True)
    sequence = db.IntField(default=0)
    updated_at = db.DateTimeField(default=datetime.utcnow)
    elapsed_s = db.FloatField(null=True)
    distance_m = db.FloatField(null=True)
    on_pitch = db.BooleanField(default=True)
    us_goals = db.IntField(null=True)
    them_goals = db.IntField(null=True)
    # Never written or returned; declared only so rows older builds stored still load.
    heart_rate = db.FloatField(null=True)
    current_speed = db.FloatField(null=True)
    x = db.FloatField(null=True)
    y = db.FloatField(null=True)


class MatchComment(db.Document):
    """Team chat attached to a match. Soft-deleted rather than removed."""
    meta = {'collection': 'match_comments', 'indexes': ['match_uuid', 'posted_at']}
    uuid = db.StringField(primary_key=True)
    match_uuid = db.StringField(required=True)
    team_code = db.StringField(null=True)
    author_device = db.StringField(null=True)
    author_name = db.StringField(null=True)  # denormalized, initials-respecting at post time
    body = db.StringField(max_length=1000)
    posted_at = db.DateTimeField(default=datetime.utcnow)
    deleted = db.BooleanField(default=False)
    author_tombstoned = db.BooleanField(default=False)
    hidden_at = db.DateTimeField(null=True)   # operator moderation (App Review 1.2)
    hidden_by = db.StringField(null=True)


class DeviceTeamMembership(db.Document):
    """A device may belong to many teams; players.team_code stays the default.

    V3 §1: ``member_id`` is the opaque per-team identity exposed to teammates
    (no device id ever leaves the server about another player); ``role`` is the
    captain/coach/player grade; ``removed_at`` soft-removes a member (the device
    is denied team access until the captain restores it).
    """
    meta = {
        'collection': 'device_teams',
        'indexes': [{'fields': ['device_id', 'team_code'], 'unique': True},
                    'team_code',
                    {'fields': ['member_id'], 'unique': True, 'sparse': True}],
    }
    device_id = db.StringField(required=True)
    team_code = db.StringField(required=True)
    joined_at = db.DateTimeField(default=datetime.utcnow)
    member_id = db.StringField(null=True)  # opaque per-team uuid (backfilled random)
    role = db.StringField(default='player')  # captain | coach | player
    removed_at = db.DateTimeField(null=True)


class Entitlement(db.Document):
    """One App Store subscription, keyed by Apple's ``original_transaction_id``.

    ``kind`` is ``plus`` (belongs to the paying device; recorded only) or
    ``team`` (attached to ONE team via ``team_code``, the team's immutable code;
    every member of that team gets Team features while it is active).
    ``device_id`` is the payer, null until a receipt links it (a server
    notification can arrive first). ``last_signed_at`` is the ``signedDate`` of
    the newest payload applied, so out-of-order notifications cannot regress it.

    Legacy (pre-v4) rows have no ``original_transaction_id``/``kind``/``status``
    fields: ``status`` defaults to ``active`` on read, so they stay active until
    ``expires_at``; ``scripts/migrate_entitlements_v4.py`` backfills them.

    ``source`` is None for App Store rows. ``legacy_complimentary`` rows (one
    per team that existed at launch, written by
    ``scripts/grant_legacy_team_complimentary.py``) grant Team features until
    the configured ``LEGACY_TEAM_COMPLIMENTARY_EXPIRES``.
    """
    meta = {
        'collection': 'entitlements',
        'indexes': [{'fields': ['original_transaction_id'], 'unique': True, 'sparse': True},
                    'device_id', 'team_code'],
    }
    original_transaction_id = db.StringField()
    transaction_id = db.StringField(null=True)
    product_id = db.StringField(required=True)
    kind = db.StringField(null=True)  # plus | team
    device_id = db.StringField(null=True)  # payer (lowercase device id)
    # Purchase binding: the StoreKit ``appAccountToken`` (lowercase) from the first
    # verified transaction that carried one; never changed. The app sets it to the
    # purchasing device id, so only that device may link the row via a receipt.
    app_account_token = db.StringField(null=True)
    claimed_without_token = db.BooleanField(default=False)  # legacy purchase, first submitter won
    # How the payer last moved away from the token's device, which then may not
    # claim it back: 'transfer' (proof of the old device's secret) or 'operator'.
    payer_moved_by = db.StringField(null=True)
    # Set when the payer, or the device its token named, erased its data: the
    # row keeps only Apple's subscription state and never stores a token again.
    device_erased_at = db.DateTimeField(null=True)
    team_code = db.StringField(null=True)  # kind team only; immutable team code
    status = db.StringField(default='active')  # active|grace|billing_retry|expired|refunded|revoked
    expires_at = db.DateTimeField(null=True)
    grace_until = db.DateTimeField(null=True)
    auto_renew = db.BooleanField(null=True)
    environment = db.StringField(null=True)
    last_signed_at = db.DateTimeField(null=True)
    updated_at = db.DateTimeField(null=True)
    revoked_at = db.DateTimeField(null=True)
    source = db.StringField(null=True)  # None: App Store | legacy_complimentary


class RefusedReceipt(db.Document):
    """A correctly signed receipt refused because the subscription is another
    device's: one row per subscription, device and reason, with the latest time.

    An operator needs one from the requesting phone before moving a payer. Rows
    expire 90 days after the latest refusal.
    """
    meta = {'collection': 'refused_receipts',
            'indexes': [{'fields': ['device_id', 'original_transaction_id', 'reason'],
                         'unique': True},
                        {'fields': ['refused_at'], 'expireAfterSeconds': 60 * 60 * 24 * 90}]}
    original_transaction_id = db.StringField(required=True)
    device_id = db.StringField(required=True)
    reason = db.StringField(required=True)
    refused_at = db.DateTimeField(required=True)


class AppStoreNotification(db.Document):
    """One App Store Server Notification V2 already processed (idempotency)."""
    meta = {'collection': 'appstore_notifications'}
    notification_uuid = db.StringField(primary_key=True)
    notification_type = db.StringField(null=True)
    subtype = db.StringField(null=True)
    original_transaction_id = db.StringField(null=True)
    signed_date = db.DateTimeField(null=True)
    received_at = db.DateTimeField(default=datetime.utcnow)
    environment = db.StringField(null=True)


class SportProfile(db.Document):
    """Per-sport plausible pitch dimensions (config data, not code constants)."""
    meta = {'collection': 'sport_profiles'}
    sport_id = db.StringField(primary_key=True)
    min_length_m = db.FloatField(required=True)
    max_length_m = db.FloatField(required=True)
    min_width_m = db.FloatField(required=True)
    max_width_m = db.FloatField(required=True)


class SeedRequest(db.Document):
    """A queued satellite-imagery field-seeding job."""
    meta = {'collection': 'seed_requests', 'indexes': ['device_id', 'status']}
    uuid = db.StringField(primary_key=True)
    device_id = db.StringField(required=True)
    latitude = db.FloatField(required=True)
    longitude = db.FloatField(required=True)
    radius_m = db.FloatField(default=1500.0)
    requested_at = db.DateTimeField(default=datetime.utcnow)
    status = db.StringField(default='pending')  # pending | completed | failed


# V3 documents (see docs/BACKEND_UPGRADE_PROMPT_V3.md — the binding contract)

class DeviceSecret(db.Document):
    """Per-device secret (V3 §1): a device id alone is not a credential.

    Issued once; only the SHA-256 hash of the token is stored. The app keeps the
    plaintext in the Keychain and presents it as ``X-Device-Secret`` on §2–§6
    writes.
    """
    meta = {'collection': 'device_secrets'}
    device_id = db.StringField(primary_key=True)
    secret_hash = db.StringField(required=True)
    created_at = db.DateTimeField(default=datetime.utcnow)
    # App Attest binding (match_tracks/attest.py). PEM of the attested key.
    # Sparse-unique: one attested key can back only one device id.
    attest_key_id = db.StringField(unique=True, sparse=True)
    attest_public_key = db.StringField(null=True)
    # From the verified attestation: AAGUID environment, authData extensions.
    attest_environment = db.StringField(null=True)  # 'production' | 'development'
    attest_validation_category = db.IntField(null=True)
    attest_bundle_version = db.StringField(null=True)
    sign_count = db.IntField(default=0)
    rotated_at = db.DateTimeField(null=True)
    revoked_at = db.DateTimeField(null=True)
    last_seen = db.DateTimeField(null=True)  # authenticated request; written hourly at most
    # The first request from here on updates last_seen whatever the hourly limit
    # (set on a team's captain by captain_recovery.watch_captain).
    last_seen_watched_from = db.DateTimeField(null=True)


class DeviceChallenge(db.Document):
    """Single-use App Attest challenge nonce, bound to the requesting device."""
    meta = {'collection': 'device_challenges',
            'indexes': [{'fields': ['created_at'], 'expireAfterSeconds': 900}]}
    challenge = db.StringField(primary_key=True)
    device_id = db.StringField(required=True)
    client_ip = db.StringField()  # requester; the outstanding cap is per (device id, IP)
    created_at = db.DateTimeField(default=datetime.utcnow)


class TeamLineup(db.Document):
    """The captain/coach-set starting formation for a team (V3 §4).

    Distinct from ``/formation`` (which is inferred from match tracks). ``slots``
    is a list of ``{member_id, name, x, y}`` dicts; a ``name`` slot references a
    person not on MatchTracker and is never stored or returned anywhere else.
    """
    meta = {'collection': 'team_lineups'}
    team_code = db.StringField(primary_key=True)
    name = db.StringField(null=True)
    slots = db.ListField(db.DictField())
    updated_by_device = db.StringField(null=True)
    updated_at = db.DateTimeField(default=datetime.utcnow)


class TeamNext(db.Document):
    """The team's next scheduled match (V3 §4). Cleared 12 h after kickoff."""
    meta = {'collection': 'team_next'}
    team_code = db.StringField(primary_key=True)
    kickoff = db.DateTimeField(null=True)
    title = db.StringField(null=True)
    place = db.StringField(null=True)  # free text; no coordinates
    entries = db.ListField(db.DictField())  # [{member_id} | {name}]
    updated_at = db.DateTimeField(default=datetime.utcnow)


class JoinRequest(db.Document):
    """A pending join to a ``requires_consent`` team (V3 §7).

    Holds the member_id that becomes the membership's id once the captain
    accepts, so a leaked code is not enough to watch children play.
    """
    meta = {'collection': 'join_requests',
            'indexes': ['team_code',
                        {'fields': ['device_id', 'team_code'], 'unique': True},
                        # Requests are live for 14 days (reads filter lazily); the
                        # row lingers to 30 days so the app can show 'expired'.
                        {'fields': ['requested_at'],
                         'expireAfterSeconds': 60 * 60 * 24 * 30}]}
    member_id = db.StringField(primary_key=True)
    team_code = db.StringField(required=True)
    device_id = db.StringField(required=True)
    requested_at = db.DateTimeField(default=datetime.utcnow)


class JoinDecline(db.Document):
    """A captain's decline: the device cannot re-request that team for 7 days.

    A TTL index on ``declined_at`` expires the row; reads also compare the
    timestamp so the cooldown ends on time even before the TTL sweep.
    """
    meta = {'collection': 'join_declines',
            'indexes': [{'fields': ['device_id', 'team_code'], 'unique': True},
                        {'fields': ['declined_at'],
                         'expireAfterSeconds': 60 * 60 * 24 * 7}]}
    device_id = db.StringField(required=True)
    team_code = db.StringField(required=True)
    declined_at = db.DateTimeField(default=datetime.utcnow)


class CaptainRecovery(db.Document):
    """Teammates' confirmations that a new phone is their captain's.

    ``open_team_code`` equals ``team_code`` while the recovery is open and is
    absent once closed, so its unique index allows one open recovery per team.
    Rows expire 90 days after the first confirmation.
    """
    meta = {'collection': 'captain_recoveries',
            'indexes': [{'fields': ['open_team_code'], 'unique': True, 'sparse': True},
                        ('device_id', 'first_confirmed_at'),
                        'confirmations.device_id',
                        {'fields': ['first_confirmed_at'],
                         'expireAfterSeconds': 60 * 60 * 24 * 90}]}
    team_code = db.StringField(required=True)
    open_team_code = db.StringField()
    member_id = db.StringField(required=True)  # the waiting phone's
    device_id = db.StringField(required=True)
    requested_at = db.DateTimeField(null=True)  # None: already an active member
    first_confirmed_at = db.DateTimeField(required=True)
    confirmations = db.ListField(db.DictField())  # [{device_id, member_id, confirmed_at}]
    objected_at = db.DateTimeField(null=True)
    objected_by_device = db.StringField(null=True)
    closed_at = db.DateTimeField(null=True)
    # captain_changed | declined | code_rotated | left | removed | expired | request_gone
    closed_reason = db.StringField(null=True)


class ContentReport(db.Document):
    """A user report of objectionable content (App Review guideline 1.2).

    ``target_type`` names what is reported (match event, coach annotation, team
    name, team member, other); ``target_id`` identifies it when applicable. An
    operator reviews reports via the admin routes.
    """
    meta = {'collection': 'content_reports',
            'indexes': ['status', 'team_code', ('reporter_device_id', 'created_at')]}
    report_id = db.StringField(primary_key=True)
    reporter_device_id = db.StringField(required=True)
    team_code = db.StringField(null=True)
    target_type = db.StringField(required=True)
    target_id = db.StringField(null=True)
    reason = db.StringField(required=True)
    note = db.StringField(null=True)
    status = db.StringField(default='open')
    created_at = db.DateTimeField(default=datetime.utcnow)
    reviewed_at = db.DateTimeField(null=True)
    reviewed_by = db.StringField(null=True)


class DeviceBlock(db.Document):
    """One device hiding another member's content from its own view.

    The app names the blocked party by ``member_id``; the blocked device id is
    resolved server-side and kept here so the block holds across teams. It never
    leaves the server.
    """
    meta = {'collection': 'device_blocks',
            'indexes': [{'fields': ['blocker_device_id', 'blocked_member_id'], 'unique': True},
                        'blocked_device_id']}
    blocker_device_id = db.StringField(required=True)
    blocked_member_id = db.StringField(required=True)
    blocked_device_id = db.StringField(required=True)
    blocked_name = db.StringField(null=True)  # display name when blocked, so the row outlives the team
    team_code = db.StringField(null=True)
    created_at = db.DateTimeField(default=datetime.utcnow)


class AuditLog(db.Document):
    """Role changes and member removals (V3 §3/§7): who, whom, action, when.

    A TTL index expires rows 90 days after ``created_at`` (server-enforced; a
    no-op under mongomock, which is fine for tests).
    """
    meta = {'collection': 'audit_log',
            'indexes': [
                'team_code',
                {'fields': ['created_at'], 'expireAfterSeconds': 60 * 60 * 24 * 90},
            ]}
    team_code = db.StringField(null=True)  # None for device-level actions
    action = db.StringField(required=True)  # e.g. 'remove', 'restore', 'role', 'handover', 'device_deleted'
    actor_device = db.StringField(null=True)      # who did it
    subject_member_id = db.StringField(null=True)  # whom it was done to
    detail = db.StringField(null=True)
    subject_device_id = db.StringField(null=True)  # target device of device-level actions (id only)
    request_id = db.StringField(null=True)  # X-Request-ID of the originating request
    created_at = db.DateTimeField(default=datetime.utcnow)


class IdempotencyRecord(db.Document):
    """Remembers which team an ``Idempotency-Key`` created, per caller scope.

    ``scope`` is the acting device id (or ``admin:<label>``); the unique
    (scope, key) index settles create races. Rows expire after 24 hours.
    """
    meta = {'collection': 'idempotency_records',
            'indexes': [{'fields': ['scope', 'key'], 'unique': True},
                        {'fields': ['created_at'], 'expireAfterSeconds': 60 * 60 * 24}]}
    scope = db.StringField(required=True)
    key = db.StringField(required=True)
    team_code = db.StringField(required=True)
    created_at = db.DateTimeField(default=datetime.utcnow)
