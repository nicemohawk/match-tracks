import base64
import json
import math
import uuid as uuid_module
from datetime import datetime

from flask import jsonify, request, abort, render_template
from marshmallow import ValidationError, EXCLUDE
from mongoengine.connection import get_connection
from mongoengine.queryset.visitor import Q

from match_tracks import app
from match_tracks import field_service, geometry, payload_limits
from match_tracks.auth import device_auth_required, effective_device_id, is_valid_device_id
from match_tracks.db import first_or_404
from match_tracks.models import (Device, DeviceSchema, Session, SessionSchema, Field, FieldSchema,
                                 Match, Team, Player, CommunityField)
from match_tracks.rate_limit import rate_limited

device_schema = DeviceSchema()

# Meters per degree of latitude (matches tests/helpers.py convention). Used to
# convert a search radius in meters into a degree-space bounding box.
METERS_PER_DEGREE_LATITUDE = 111195.0


def _normalized_device_id(identifier):
    """Canonical lowercase form of a device id.

    Clients generate their own UUIDs; Foundation's ``UUID.uuidString`` is
    uppercase while Python's ``uuid4()`` is lowercase, so every device lookup
    and write normalizes to lowercase to resolve to the same device regardless
    of the casing on the wire.
    """
    return str(identifier).strip().lower()


def _get_or_create_device(identifier):
    """Resolve the Device for ``identifier`` (case-insensitive), provisioning
    it on first write if absent.

    The watch/phone are offline-first: they mint a device UUID and start
    uploading with no separate registration call, so an unknown device is
    created here rather than 404'd. Tolerant of the unique-index race between
    two concurrent first uploads.
    """
    from mongoengine import NotUniqueError

    vendor_identifier = _normalized_device_id(identifier)
    device = Device.objects(vendor_identifier=vendor_identifier).first()
    if device is not None:
        return device
    try:
        device = Device(vendor_identifier=vendor_identifier)
        device.save()
        return device
    except NotUniqueError:
        return Device.objects(vendor_identifier=vendor_identifier).first()


def _upsert_player(device_id, player_name, team_code):
    """Last-write-wins Player upsert keyed by device, safe against a concurrent
    first-insert. Without this, two simultaneous uploads for a new device both
    insert and the second hits the unique device_id index (500)."""
    from mongoengine import NotUniqueError

    if player_name is None and team_code is None:
        return
    for attempt in range(2):
        player = Player.objects(device_id=device_id).first() or Player(device_id=device_id)
        if player_name is not None:
            player.name = player_name
        if team_code is not None:
            player.team_code = team_code
        player.updated_at = datetime.utcnow()
        try:
            player.save(save_condition={'device_id': device_id})  # never revives an erased row
            return
        except NotUniqueError:
            if attempt == 0:
                continue  # a concurrent insert won; retry as an update of the now-existing row
            raise


def _save_match_record(match_uuid, existing_match, field_values):
    """Write ``field_values`` to match ``match_uuid`` for ``field_values['device_id']``;
    False when another device owns the uuid. Race-safe like
    ``events._upsert_own_event``: a new match is a strict insert (a plain save()
    on an explicit primary key would replace a row a concurrent upload just
    inserted) and an existing one is updated only while it belongs to the
    uploading device. The client's retry queue may double-fire one session, so
    a duplicate insert of the device's own uuid falls through to the update."""
    from mongoengine import NotUniqueError

    if existing_match is None:
        try:
            Match(uuid=match_uuid, **field_values).save(force_insert=True)
            return True
        except NotUniqueError:
            pass  # a concurrent insert won; update it only if it is ours
    # update_one() does not validate list and dict fields: validate as save() would.
    Match(uuid=match_uuid, **field_values).validate()
    owned = Match.objects(uuid=match_uuid, device_id=field_values['device_id'])
    return bool(owned.update_one(
        **{f'set__{name}': value for name, value in field_values.items()}))


def _parse_timestamp(value):
    """Parse an incoming ISO-8601 timestamp string into a datetime.

    Python 3.9's ``datetime.fromisoformat`` does not accept a trailing 'Z', so
    strip it before parsing. Returns ``None`` for empty or unparseable input.
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith('Z'):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _json_body_value(key):
    """The value under ``key`` in the JSON body, or None for a missing,
    malformed or non-object body (answered with the routes' 400)."""
    body = request.get_json(silent=True)
    return body.get(key) if isinstance(body, dict) else None


def _mint_missing_uuids(entry_dicts):
    """Give each uploaded entry that has no ``uuid`` a server-minted one, in place.

    Pre-V2 clients send sessions and fields without a uuid; uploads are stored
    only as uuid-keyed rows, so without one they would be acknowledged but lost.
    """
    for entry_dict in entry_dicts if isinstance(entry_dicts, list) else []:
        if isinstance(entry_dict, dict) and not entry_dict.get('uuid'):
            entry_dict['uuid'] = str(uuid_module.uuid4())


def _allow_upload_sized_body():
    """Raise this request's body cap to ``MAX_UPLOAD_CONTENT_LENGTH``.

    Only the session and field upload views call this, before reading the body;
    every other route keeps the global ``MAX_CONTENT_LENGTH``.
    """
    request.max_content_length = app.config['MAX_UPLOAD_CONTENT_LENGTH']


def _format_timestamp(value):
    """Serialize a datetime for NEW endpoint responses as ...Z, or ``None``."""
    if value is None:
        return None
    return value.strftime('%Y-%m-%dT%H:%M:%SZ')


def _track_coordinates(track):
    """Pull the raw ``[[lat, lon], ...]`` list out of a wire track dict."""
    if not track:
        return []
    return track.get('coordinates') or []


@app.route('/')
@app.route('/index/')
def index():
    user = {'username': 'Human'}
    return render_template('index.html', title='Home', user=user)


# HEALTH check
@app.route('/health', methods=['GET'])
def health():
    try:
        get_connection().admin.command('ping')
    except Exception:
        return jsonify({'status': 'degraded'}), 503
    return jsonify({'status': 'ok'}), 200


# CREATE single device
@app.route('/devices/', methods=['POST'])
@device_auth_required
@rate_limited('write')
def create_device():
    json_data = request.get_json()

    if not json_data:
        return jsonify({'message': 'No input data provided.'}), 400

    # Validate and deserialize input
    try:
        created_device = device_schema.load(json_data)
    except ValidationError as err:
        return jsonify(err.messages), 422

    # The embedded Device.sessions/fields lists are retired (16 MB document
    # cap): nested lists are never stored here. Uploads go to
    # /devices/<id>/sessions/ and /fields/; the response names what it ignored.
    ignored_keys = [key for key in ('sessions', 'fields') if json_data.get(key)]
    created_device.sessions = []
    created_device.fields = []
    extra = {'ignored_keys': ignored_keys} if ignored_keys else {}

    # Normalize the client-generated id to lowercase (see _normalized_device_id).
    if created_device.vendor_identifier:
        created_device.vendor_identifier = created_device.vendor_identifier.lower()
        # A device may only register (or rename) itself.
        if created_device.vendor_identifier != effective_device_id():
            return jsonify({'reason': 'not_your_device'}), 403

    # Idempotent registration: a device may already exist because a session or
    # field upload auto-provisioned it. Update rather than fail the unique index.
    existing = Device.objects(vendor_identifier=created_device.vendor_identifier).first()
    if existing is not None:
        if created_device.name is not None:
            existing.name = created_device.name
            existing.save(save_condition={'vendor_identifier': existing.vendor_identifier})
        return jsonify({'device': device_schema.dump(existing), **extra})

    created_device.save()

    return jsonify({'device': device_schema.dump(created_device), **extra})


# READ single device
@app.route('/devices/<uuid:identifier>/', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_device(identifier):
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device = first_or_404(Device.objects(vendor_identifier=str(identifier)))

    result = device_schema.dump(device)

    return jsonify({'device': result})


# UPDATE single device by vendor_identifier
@app.route('/devices/<uuid:identifier>/', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def update_device(identifier):
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device = first_or_404(Device.objects(vendor_identifier=str(identifier)))

    json_data = request.get_json()

    if not json_data:
        return jsonify({'result': 'No input data provided.'}), 400

    # Validate and deserialize input. The old marshmallow-mongoengine
    # ModelSchema.update() applied the provided keys to the existing document;
    # reimplement that inline against the hand-rolled schema (validate the
    # payload for the 422 behavior, then patch only the keys that were sent).
    try:
        device_schema.load(json_data, partial=True)
    except ValidationError as err:
        return jsonify(err.messages), 422

    if 'name' in json_data:
        device.name = json_data['name']
    if 'vendor_identifier' in json_data:
        # The row's id is the authenticated device's identity: it may be restated, never changed.
        if str(json_data['vendor_identifier']).lower() != device.vendor_identifier:
            return jsonify({'reason': 'not_your_device'}), 403

    device.save(save_condition={'vendor_identifier': device.vendor_identifier})

    return jsonify({'updated_device': device_schema.dump(device)})


# DELETE single device — replaced in V2 by the compliance cascade in
# match_tracks/privacy.py (DELETE /devices/<device_id> → 202 + deletion_id),
# which also removes the legacy Device document. The old route lived here.


class InvalidCursor(ValueError):
    """The ``cursor`` query parameter is not one this server issued."""


def _encode_cursor(timestamp, uuid):
    position = [timestamp.isoformat() if timestamp else None, uuid]
    return base64.urlsafe_b64encode(json.dumps(position).encode()).decode()


def _decode_cursor(cursor):
    try:
        timestamp, uuid = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return (None if timestamp is None else datetime.fromisoformat(timestamp)), str(uuid)
    except (ValueError, TypeError) as error:
        raise InvalidCursor() from error


def _legacy_page(queryset, time_field):
    """``(page, next_cursor)`` of ``queryset`` in ``(time_field, uuid)`` order.

    Starts after the request's ``cursor`` (absent: the first page) and holds at
    most ``limit`` documents, clamped to ``LEGACY_LIST_PAGE_SIZE`` (also the
    default). ``next_cursor`` is None on the last page. Documents with no
    ``time_field`` sort first. Raises ``InvalidCursor``.
    """
    page_size = app.config['LEGACY_LIST_PAGE_SIZE']
    limit = max(1, min(request.args.get('limit', default=page_size, type=int), page_size))
    cursor = request.args.get('cursor')
    if cursor:
        after_time, after_uuid = _decode_cursor(cursor)
        if after_time is None:
            queryset = queryset.filter(Q(**{time_field: None, 'uuid__gt': after_uuid})
                                       | Q(**{f'{time_field}__ne': None}))
        else:
            queryset = queryset.filter(Q(**{f'{time_field}__gt': after_time})
                                       | Q(**{time_field: after_time, 'uuid__gt': after_uuid}))
    documents = list(queryset.order_by(time_field, 'uuid').limit(limit + 1))
    if len(documents) <= limit:
        return documents, None
    last = documents[limit - 1]
    return documents[:limit], _encode_cursor(getattr(last, time_field), last.uuid)


def _legacy_session_wire_entries(device):
    """``(entries, next_cursor)``: old embedded sessions plus one page of the
    device's ``Match`` records, in the 2019 wire shape.

    New uploads are no longer appended to ``Device.sessions`` (a Mongo document
    is capped at 16 MB), so newer data is rendered from ``Match``. A match that
    was also dual-written to the embedded list is returned once. The embedded
    sessions lead the first page only.
    """
    embedded_uuids = [embedded.uuid for embedded in device.sessions if embedded.uuid]
    matches, next_cursor = _legacy_page(
        Match.objects(device_id=device.vendor_identifier.lower(), uuid__nin=embedded_uuids),
        'recorded_at')
    rendered_matches = [
        Session(uuid=match.uuid, track=match.track or {},
                recorded_at=match.recorded_at or match.created_at)
        for match in matches]
    embedded = [] if request.args.get('cursor') else list(device.sessions)
    return SessionSchema().dump(embedded + rendered_matches, many=True), next_cursor


def _legacy_field_wire_entries(device):
    """``(entries, next_cursor)``: old embedded fields plus one page of the
    device's uploaded ``CommunityField`` rows.

    An upload (walked or detected) is either a canonical field carrying the
    outline or an alias stub that points at the canonical field it merged into;
    stubs are rendered with the canonical outline. An outline marks an upload
    whatever its ``source`` says (another device's upload makes it ``community``),
    but only a contributor's: earlier builds could store another device's outline
    on a field this device's match had created.
    The embedded fields lead the first page only.
    """
    device_id = device.vendor_identifier.lower()
    embedded_uuids = [embedded.uuid for embedded in device.fields if embedded.uuid]
    uploaded, next_cursor = _legacy_page(
        CommunityField.objects(
            Q(merged_into__nin=[None, ''])
            | Q(outline__0__exists=True, contributing_device_ids=device_id),
            device_id=device_id, uuid__nin=embedded_uuids),
        'created_at')
    rendered_fields = []
    for field in uploaded:
        outline_owner = field
        if field.merged_into:
            outline_owner = CommunityField.objects(uuid=field.merged_into).first()
        outline = (outline_owner.outline or []) if outline_owner else []
        rendered_fields.append(Field(
            uuid=field.uuid, track={'coordinates': outline} if outline else {},
            recorded_at=field.created_at))
    embedded = [] if request.args.get('cursor') else list(device.fields)
    return FieldSchema().dump(embedded + rendered_fields, many=True), next_cursor


def _legacy_list_response(key, wire_entries, device):
    """``{key: [...], next_cursor}`` for a legacy GET, or 400 ``invalid_cursor``."""
    try:
        entries, next_cursor = wire_entries(device)
    except InvalidCursor:
        return jsonify({'reason': 'invalid_cursor'}), 400
    return jsonify({key: entries, 'next_cursor': next_cursor})


# READ device sessions
@app.route('/devices/<identifier>/sessions/', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_device_sessions(identifier):
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device = first_or_404(Device.objects(
        vendor_identifier=_normalized_device_id(identifier)))

    return _legacy_list_response('sessions', _legacy_session_wire_entries, device)


# CREATE device sessions (legacy embedded write + extended Match dual-write)
@app.route('/devices/<identifier>/sessions/', methods=['POST'])
@device_auth_required
@rate_limited('write')
def add_session(identifier):
    _allow_upload_sized_body()
    json_data = _json_body_value('sessions')

    if not json_data:
        return jsonify({'result': 'No input data provided.'}), 400

    # V2 hardening: a device may only upload sessions as itself — otherwise one device could fabricate
    # matches, player state, and team auto-joins for another.
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    limit_denial = payload_limits.check_sessions(json_data)
    if limit_denial:
        return limit_denial

    device = _get_or_create_device(identifier)
    device_id = device.vendor_identifier.lower()
    _mint_missing_uuids(json_data)

    # A match uuid already stored for another device is never overwritten: skip it.
    json_data, rejected_sessions = _split_off_taken_sessions(device_id, json_data)
    json_data, over_limit_sessions = _split_off_sessions_past_device_limit(device_id, json_data)
    rejected_sessions += over_limit_sessions

    # --- V2: a tag is kept only for teams the uploading device is an active
    # member of (§6); every other tag is dropped. Uploads never create teams or
    # memberships. ---
    untagged_sessions = _drop_unauthorized_team_tags(device_id, json_data)

    # The legacy embedded ``Device.sessions`` list is no longer written (16 MB
    # document cap); the response shape is unchanged.
    try:
        new_sessions = SessionSchema().load(json_data, many=True, unknown=EXCLUDE)
    except ValidationError as err:
        return jsonify(err.messages), 422

    for session in new_sessions:
        session.uuid = (session.uuid or '').lower() or None
    result = SessionSchema().dump(new_sessions, many=True)

    # --- Extended dual-write into the top-level Match collection ---
    rejected_events = []
    for session_dict in json_data:
        session_rejected_events = _upsert_match_from_session(device_id, session_dict)
        if session_rejected_events is None:  # another device stored the uuid meanwhile
            taken_uuid = str(session_dict['uuid']).lower()
            rejected_sessions.append({'uuid': taken_uuid, 'reason': 'uuid_taken'})
            result = [entry for entry in result if entry.get('uuid') != taken_uuid]
        else:
            rejected_events += session_rejected_events

    return jsonify({'added_sessions': result,
                    'untagged_sessions': untagged_sessions,
                    'rejected_sessions': rejected_sessions,
                    'rejected_events': rejected_events})


def _split_off_taken_sessions(device_id, session_dicts):
    """``(sessions to ingest, rejected)``: sessions whose match uuid belongs to
    another device are rejected with reason ``uuid_taken`` (M-4)."""
    session_uuids = {
        str(session_dict['uuid']).lower() for session_dict in session_dicts
        if isinstance(session_dict, dict) and session_dict.get('uuid')}
    taken_uuids = {
        match.uuid for match in Match.objects(uuid__in=list(session_uuids))
        if match.device_id != device_id}
    accepted, rejected = [], []
    for session_dict in session_dicts:
        session_uuid = (str(session_dict['uuid']).lower()
                        if isinstance(session_dict, dict) and session_dict.get('uuid') else None)
        if session_uuid in taken_uuids:
            rejected.append({'uuid': session_uuid, 'reason': 'uuid_taken'})
        else:
            accepted.append(session_dict)
    return accepted, rejected


def _split_off_sessions_past_device_limit(device_id, session_dicts):
    """``(sessions to ingest, rejected)``: sessions that would take the device
    past ``MAX_MATCHES_PER_DEVICE`` stored matches are rejected with reason
    ``device_match_limit``. Re-uploads of the device's stored matches still update.

    A soft ceiling: concurrent uploads may overshoot it by up to one request each.
    """
    session_uuids = [str(session_dict['uuid']).lower() for session_dict in session_dicts
                     if isinstance(session_dict, dict) and session_dict.get('uuid')]
    stored_uuids = {match.uuid for match in
                    Match.objects(device_id=device_id, uuid__in=session_uuids).only('uuid')}
    room = app.config['MAX_MATCHES_PER_DEVICE'] - Match.objects(device_id=device_id).count()
    accepted, rejected, admitted_uuids = [], [], set()
    for session_dict in session_dicts:
        session_uuid = (str(session_dict['uuid']).lower()
                        if isinstance(session_dict, dict) and session_dict.get('uuid') else None)
        if session_uuid is None or session_uuid in stored_uuids or session_uuid in admitted_uuids:
            accepted.append(session_dict)
        elif len(admitted_uuids) < room:
            admitted_uuids.add(session_uuid)
            accepted.append(session_dict)
        else:
            rejected.append({'uuid': session_uuid, 'reason': 'device_match_limit'})
    return accepted, rejected


def _drop_unauthorized_team_tags(device_id, session_dicts):
    """Rewrite each session's ``team_code`` in place and list the untagged uuids.

    A tag survives, resolved to the team's canonical code, only when the device
    is an active member of that team. Anything else (unknown code, another
    team, pending/declined/removed) is dropped so the match is stored untagged.
    Nothing is created or joined here.
    """
    from match_tracks.memberships import canonical_team_code, is_member, removed_membership

    kept_code_by_tag = {}
    untagged_uuids = []
    for session_dict in session_dicts:
        if not isinstance(session_dict, dict) or not session_dict.get('team_code'):
            continue
        tag = session_dict['team_code']
        if not isinstance(tag, str):
            kept_code = None
        elif tag in kept_code_by_tag:
            kept_code = kept_code_by_tag[tag]
        else:
            canonical = canonical_team_code(tag)
            kept_code = canonical if (
                canonical and is_member(device_id, canonical)
                and not removed_membership(device_id, canonical)) else None
            kept_code_by_tag[tag] = kept_code
        session_dict['team_code'] = kept_code
        if kept_code is None and session_dict.get('uuid'):
            untagged_uuids.append(str(session_dict['uuid']).lower())
    return untagged_uuids


def _upsert_match_from_session(device_id, session_dict):
    """Upsert a Match (and related Team/Player rows) from one session dict.
    Returns the session's events refused because another device owns their id,
    or None when the match uuid itself belongs to another device."""
    match_uuid = session_dict.get('uuid')
    if not match_uuid:
        return []
    match_uuid = str(match_uuid).lower()

    existing_match = Match.objects(uuid=match_uuid).first()
    if existing_match is not None and existing_match.device_id != device_id:
        return None  # the uuid belongs to another device (M-4)

    team_code = session_dict.get('team_code')
    player_name = session_dict.get('player_name')
    track = session_dict.get('track')

    # A known field uuid (alias -> canonical) links the match to the field; the
    # upload never creates or changes a field. Without one a re-upload keeps its link.
    canonical_field = field_service.resolve_field_uuid(session_dict.get('field_uuid'))
    field_uuid_value = canonical_field.uuid if canonical_field else None
    if field_uuid_value is None and existing_match is not None:
        field_uuid_value = existing_match.field_uuid

    sport_id = session_dict.get('sport_id')

    # Last-write-wins Player upsert (concurrency-safe). ``team_code`` is already
    # limited to a team the device belongs to.
    _upsert_player(device_id, player_name, team_code)

    from match_tracks.sports_config import normalized_sport_id

    events = session_dict.get('events') or []
    stats = {key: value for key, value in (session_dict.get('stats') or {}).items()
             if key in payload_limits.NUMERIC_STATS_KEYS}
    saved = _save_match_record(match_uuid, existing_match, dict(
        device_id=device_id,
        field_uuid=field_uuid_value,
        recorded_at=_parse_timestamp(session_dict.get('recorded_at')),
        duration_s=session_dict.get('duration_s'),
        track=track,
        events=events,
        stats=stats,
        team_code=team_code,
        sport_id=normalized_sport_id(sport_id),
    ))
    if not saved:
        return None

    # §11: reconcile this match's events into the team timeline — the uploaded
    # copy is authoritative (coach_label kept), and provisional live events the
    # player undid (absent here) are dropped by device + time window, since the
    # live match_uuid is an unreliable per-launch id.
    from match_tracks.events import reconcile_session_events
    return reconcile_session_events(
        match_uuid, team_code, device_id, events,
        recorded_at=_parse_timestamp(session_dict.get('recorded_at')),
        duration_s=session_dict.get('duration_s'))


# READ device fields
@app.route('/devices/<identifier>/fields/', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_device_fields(identifier):
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device = first_or_404(Device.objects(
        vendor_identifier=_normalized_device_id(identifier)))

    return _legacy_list_response('fields', _legacy_field_wire_entries, device)


# CREATE device fields (legacy embedded write + community field ingest)
@app.route('/devices/<identifier>/fields/', methods=['POST'])
@device_auth_required
@rate_limited('write')
def add_fields(identifier):
    _allow_upload_sized_body()
    json_data = _json_body_value('fields')

    if not json_data:
        return jsonify({'result': 'No input data provided.'}), 400

    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    limit_denial = payload_limits.check_fields(json_data)
    if limit_denial:
        return limit_denial

    device = _get_or_create_device(identifier)
    _mint_missing_uuids(json_data)

    # The legacy embedded ``Device.fields`` list is no longer written (16 MB
    # document cap), so a field is reported as added only once it is stored.
    try:
        new_fields = FieldSchema().load(json_data, many=True, unknown=EXCLUDE)
    except ValidationError as err:
        return jsonify(err.messages), 422

    # --- Community field database ingest (dedup/merge/alias inside service) ---
    device_id = device.vendor_identifier.lower()
    stored_fields, rejected_fields = [], []
    for field_dict, field in zip(json_data, new_fields):
        if not is_valid_device_id(field.uuid):  # it names a cache file (S28-5)
            rejected_fields.append({'uuid': field.uuid, 'reason': 'invalid_uuid'})
            continue
        field.uuid = str(field.uuid).lower()
        detected = field_dict.get('detected')  # absent or null: the player walked it
        if detected is not None and not isinstance(detected, bool):
            rejected_fields.append({'uuid': field.uuid, 'reason': 'invalid_detected'})
            continue
        try:
            stored_field = field_service.ingest_trained_field(
                device_id, field.uuid, _track_coordinates(field_dict.get('track')),
                sport_id=field_dict.get('sport_id'), detected=bool(detected))
        except field_service.FieldUploadRefused as refusal:
            rejected_fields.append({'uuid': field.uuid, 'reason': refusal.reason})
            continue
        if stored_field is None:
            rejected_fields.append({'uuid': field.uuid, 'reason': 'outline_not_fittable'})
        else:
            stored_fields.append(field)

    return jsonify({'added_fields': FieldSchema().dump(stored_fields, many=True),
                    'rejected_fields': rejected_fields})


def _match_summary(match):
    """Compact list-view of a match (no track/events)."""
    return {
        'uuid': match.uuid,
        'recorded_at': _format_timestamp(match.recorded_at),
        'duration_s': match.duration_s,
        'field_uuid': match.field_uuid,
        'team_code': match.team_code,
        'stats': match.stats or {},
    }


def _match_detail(match):
    """Full record for a single match."""
    return {
        'uuid': match.uuid,
        'device_id': match.device_id,
        'recorded_at': _format_timestamp(match.recorded_at),
        'duration_s': match.duration_s,
        'field_uuid': match.field_uuid,
        'team_code': match.team_code,
        'track': match.track or {},
        'events': match.events or [],
        'stats': match.stats or {},
        'created_at': _format_timestamp(match.created_at),
    }


# LIST matches for a device (paginated, newest first)
@app.route('/devices/<identifier>/matches', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_device_matches(identifier):
    # V2 hardening: raw match data (full tracks) is the device's own; only the
    # device itself may read it.
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()

    # At least 1: a Mongo limit of 0 means no limit at all.
    limit = max(1, min(request.args.get('limit', default=20, type=int), 100))
    offset = request.args.get('offset', default=0, type=int)
    if offset < 0:
        offset = 0

    query = Match.objects(device_id=device_id).order_by('-recorded_at')
    total = query.count()
    page = query.skip(offset).limit(limit)

    return jsonify({
        'matches': [_match_summary(match) for match in page],
        'total': total,
        'limit': limit,
        'offset': offset,
    })


# READ single match by uuid
@app.route('/devices/<identifier>/matches/<match_uuid>', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_device_match(identifier, match_uuid):
    from match_tracks.memberships import actor_denial
    denial = actor_denial(identifier)
    if denial:
        return denial

    device_id = str(identifier).lower()
    match = Match.objects(device_id=device_id, uuid=str(match_uuid).lower()).first()
    if match is None:
        abort(404)
    return jsonify({'match': _match_detail(match)})


# TEAM stats: per-player aggregates across all of a team's matches
@app.route('/teams/<code>/stats', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_team_stats(code):
    from match_tracks import memberships

    canonical = memberships.canonical_team_code(code) or code
    team = Team.objects(code=canonical).first()
    if team is None:  # answered as for a non-member: no team-existence oracle
        return jsonify({'reason': 'not_a_member'}), 403

    # V3 §3: a removed member gets {"reason":"removed"}; non-members not_a_member.
    member_denial = memberships.require_member(canonical)
    if member_denial:
        return member_denial

    # V3 §0/§1/§3: expose only an opaque per-team member_id and role — never a
    # device id — and leave removed or departed members' matches out of the totals.
    memberships.ensure_team_roles(canonical)
    active_members = memberships.active_members_by_device(canonical)

    since = _parse_timestamp(request.args.get('since'))
    if request.args.get('since') and since is None:
        return jsonify({'reason': 'invalid_since'}), 400

    matches = Match.objects(team_code=canonical, device_id__in=list(active_members))
    if since is not None:
        matches = matches.filter(recorded_at__gte=since)

    aggregates_by_device = {}
    for match in matches:
        if payload_limits.shape_problem(match.stats, match.events):
            continue  # stored before uploads were shape-checked; never 500 the team
        device_aggregate = aggregates_by_device.setdefault(match.device_id, {
            'matches_played': 0,
            'total_minutes': 0.0,
            'total_distance_m': 0.0,
            'total_sprints': 0,
            'goals': 0,
            'assists': 0,
        })

        stats = match.stats or {}
        device_aggregate['matches_played'] += 1
        device_aggregate['total_minutes'] += (stats.get('time_on_pitch_s') or 0.0) / 60.0
        device_aggregate['total_distance_m'] += stats.get('total_distance_m') or 0.0
        device_aggregate['total_sprints'] += stats.get('sprint_count') or 0

        for event in match.events or []:
            kind = event.get('kind')
            if kind in ('goalFor', 'goalMine'):
                device_aggregate['goals'] += 1
            elif kind == 'assist':
                device_aggregate['assists'] += 1

    from match_tracks.privacy import consent_blocked, player_display_name

    players = []
    for device_id, device_aggregate in aggregates_by_device.items():
        player = Player.objects(device_id=device_id).first()
        # V2 §5: teams flagged requires_consent hide players until a guardian
        # has acknowledged consent.
        if consent_blocked(player, team):
            continue
        # V3 §0: member_id (opaque) replaces device_id; player_name never null.
        device_aggregate['member_id'] = active_members[device_id].member_id
        device_aggregate['role'] = active_members[device_id].role
        device_aggregate['player_name'] = player_display_name(player) or 'No name'
        players.append(device_aggregate)

    offset = request.args.get('offset', default=0, type=int)
    if offset < 0:
        offset = 0
    limit = request.args.get('limit', type=int)
    if limit is not None:
        players = players[offset:offset + limit]
    else:
        players = players[offset:]

    return jsonify({
        'team_code': canonical,
        'team_name': team.name,
        'players': players,
    })


def _field_shareable_with(field, device_id):
    """True when `field` may be listed to `device_id` by /fields/nearby.

    A field's outline is the raw perimeter one device walked, so a field only
    one device has observed could be a private place (a back garden). Such a
    field is shown to its own contributor only; everyone else sees it once a
    second device has observed it, or when it came from public imagery
    (``seeded_origin`` stays set once a device confirms it; ``seeded`` does not).
    """
    contributors = set(field.contributing_device_ids or [])
    return bool(field.seeded or field.seeded_origin
                or len(contributors) > 1 or device_id in contributors)


# NEARBY community fields
@app.route('/fields/nearby', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_nearby_fields():
    latitude = request.args.get('lat', type=float)
    longitude = request.args.get('lon', type=float)
    if latitude is None or longitude is None:
        return jsonify({'message': 'lat and lon are required'}), 400

    radius_m = request.args.get('radius_m', default=2000.0, type=float)
    if radius_m > 20000.0:
        radius_m = 20000.0
    min_confidence = request.args.get('min_confidence', default=0.0, type=float)

    from match_tracks.sports_config import normalized_sport_id, sports_match
    sport_filter_given = 'sport_id' in request.args
    sport_filter = normalized_sport_id(request.args.get('sport_id'))

    latitude_delta = radius_m / METERS_PER_DEGREE_LATITUDE
    cos_latitude = math.cos(math.radians(latitude))
    longitude_delta = (radius_m / (METERS_PER_DEGREE_LATITUDE * cos_latitude)
                       if cos_latitude else 180.0)

    candidates = CommunityField.objects(
        merged_into=None,
        rect_center_lat__gte=latitude - latitude_delta,
        rect_center_lat__lte=latitude + latitude_delta,
        rect_center_lon__gte=longitude - longitude_delta,
        rect_center_lon__lte=longitude + longitude_delta,
    )

    caller_device_id = effective_device_id()
    nearby = []
    for field in candidates:
        if field.rect_center_lat is None or field.rect_center_lon is None:
            continue
        if not _field_shareable_with(field, caller_device_id):
            continue
        if sport_filter_given and not sports_match(field.sport_id, sport_filter):
            continue
        # Satellite-seeded fields with no real observation stay hidden unless
        # the caller opts into low confidence (V2 §8).
        if field.seeded and (field.observation_count or 0) == 0 and min_confidence > 0.25:
            continue
        distance_m = geometry.haversine_distance_m(
            latitude, longitude, field.rect_center_lat, field.rect_center_lon)
        if distance_m > radius_m:
            continue
        if (field.confidence or 0.0) < min_confidence:
            continue
        nearby.append((distance_m, field))

    nearby.sort(key=lambda item: item[0])

    fields = [{
        'uuid': field.uuid,
        'name': field.name,
        'source': field.source,
        'observation_count': field.observation_count,
        'confidence': field.confidence,
        'distance_m': distance_m,
        'outline': field.outline,
        'rectangle': {
            'center_lat': field.rect_center_lat,
            'center_lon': field.rect_center_lon,
            'length_m': field.rect_length_m,
            'width_m': field.rect_width_m,
            'heading_deg': field.rect_heading_deg,
        },
        'created_at': _format_timestamp(field.created_at),
    } for distance_m, field in nearby]

    return jsonify({'fields': fields})
