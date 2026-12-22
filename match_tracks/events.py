"""Team event timeline (V2 §11).

A coach view coalesces every player's tagged match events (goals, cards, subs,
flags, notes) into one chronological feed. Events arrive from two sources that
share the same event id:

* ``new_events`` on ``POST /devices/<id>/live`` (§1) during a match — appended
  provisionally to the team-scoped ``MatchEvent`` log (``ingest_live_events``).
* the reconciled ``sessions.events[]`` when the match is uploaded via
  ``/devices/<id>/sessions`` — the authoritative copy, which replaces the
  provisional one keyed by event id while preserving any coach annotation
  (``reconcile_session_events``).

The timeline is the union, deduped by event id. A coach annotates an event's
``coach_label`` via ``POST /matches/<match_uuid>/events/<id>/annotation``,
separate from the player's own ``note``.
"""

from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request
from mongoengine import NotUniqueError

from match_tracks import blocks, entitlements, memberships, payload_limits
from match_tracks.auth import device_auth_required
from match_tracks.db import update_if_present
from match_tracks.json_body import json_object
from match_tracks.models import MatchEvent, Player
from match_tracks.privacy import player_display_name
from match_tracks.rate_limit import rate_limited

events_blueprint = Blueprint('events', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
DEFAULT_SINCE_HOURS = 6
# Clock-skew margin when scoping which provisional live events a match upload
# supersedes (device + time; the live match_uuid is unreliable — see §11 notes).
RECONCILE_WINDOW_MARGIN = timedelta(minutes=5)


def _parse_timestamp(value):
    """Parse an ISO-8601 timestamp, tolerating a trailing 'Z'. None if empty/bad."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith('Z'):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _format_timestamp(value):
    """Serialize a datetime as ``...Z`` (UTC, second precision), or None."""
    if value is None:
        return None
    return value.strftime(TIMESTAMP_FORMAT)


def _event_id(event):
    """Lowercase event id from a wire event dict (key ``id``), or None (also for
    an item that is not an object, which callers skip)."""
    raw = event.get('id') if isinstance(event, dict) else None
    return str(raw).strip().lower() if raw else None


def _event_fields(event):
    """The player-authored fields of a wire event, as stored on MatchEvent."""
    return {'kind': event.get('kind'), 'date': _parse_timestamp(event.get('date')),
            'note': event.get('note'), 'source': event.get('source')}


def _taken(event_id):
    """Rejection entry for an event id another device already owns."""
    return {'id': event_id, 'reason': 'uuid_taken'}


def _upsert_own_event(event_id, device_id, fields, only_if_provisional=False):
    """Write ``fields`` to event ``event_id`` for ``device_id``; False when
    another device owns the id. Race-safe: a new row is a strict insert (a
    concurrent insert raises rather than being replaced) and an existing row is
    updated only while it still belongs to ``device_id``. With
    ``only_if_provisional`` an own row already reconciled is left as is.
    ``coach_label`` and the moderation fields are never touched."""
    row = MatchEvent.objects(event_uuid=event_id).first()
    if row is None:
        try:
            MatchEvent(event_uuid=event_id, device_id=device_id, **fields).save(
                force_insert=True)
            return True
        except NotUniqueError:
            pass  # a concurrent insert won; fall through to the owned update
    owned = MatchEvent.objects(event_uuid=event_id, device_id=device_id)
    writable = owned.filter(provisional=True) if only_if_provisional else owned
    if writable.update_one(**{f'set__{name}': value for name, value in fields.items()}):
        return True
    return owned.first() is not None  # own but already reconciled, else taken


def ingest_live_events(team_code, match_uuid, device_id, new_events):
    """Upsert live-tagged events into the team log (provisional), latest-wins.

    The watch may re-send an event with the SAME id and a corrected kind/note
    (e.g. goalFor -> goalMine after "who scored?"), so a re-send UPDATES the
    provisional row rather than being ignored. ``coach_label`` is never touched.
    An event already reconciled from an authoritative upload (provisional=False)
    is left alone — the upload wins. Called only after the live POST's sequence
    guard passes.

    An id already owned by another device is never touched; the rejections are
    returned as ``[{id, reason: "uuid_taken"}]``. ``new_events`` that is not a
    list, and items in it that are not event objects, are skipped.
    """
    rejected = []
    for event in new_events if isinstance(new_events, list) else []:
        event_id = _event_id(event)
        if not event_id:
            continue
        fields = dict(_event_fields(event), match_uuid=match_uuid,
                      team_code=team_code, provisional=True)
        # An own row already reconciled is left alone: the upload won.
        if not _upsert_own_event(event_id, device_id, fields, only_if_provisional=True):
            rejected.append(_taken(event_id))
    return rejected


def _match_window(recorded_at, duration_s, uploaded_dates):
    """Time span of the uploaded match, widened by a clock-skew margin, or None.

    Prefers [recorded_at, recorded_at + duration_s]; folds in the span of the
    uploaded events' own dates so late/early events are still covered.
    """
    start = recorded_at
    end = None
    if recorded_at is not None and duration_s is not None:
        try:
            end = recorded_at + timedelta(seconds=float(duration_s))
        except (TypeError, ValueError):
            end = None
    if uploaded_dates:
        earliest, latest = min(uploaded_dates), max(uploaded_dates)
        start = min(start, earliest) if start is not None else earliest
        end = max(end, latest) if end is not None else latest
    if start is None and end is None:
        return None
    start = start if start is not None else end
    end = end if end is not None else start
    return (start - RECONCILE_WINDOW_MARGIN, end + RECONCILE_WINDOW_MARGIN)


def reconcile_session_events(match_uuid, team_code, device_id, events,
                             recorded_at=None, duration_s=None):
    """Reconcile an uploaded match's events into the timeline (authoritative).

    The uploaded ``events[]`` are the source of truth: each is upserted
    (provisional=False), keyed by event id, preserving any ``coach_label``.
    Because the watch has no wire delete, an event the player UNDID simply never
    arrives in the upload — so provisional live-log events from the same device
    within this match's time window that are absent from the upload are dropped.

    Scope is device + time, NEVER the live ``match_uuid`` (an unreliable
    per-launch id, shared across matches in one app launch). Idempotent on
    re-upload: reconciled rows (provisional=False) are never dropped.

    An id already owned by another device is skipped and returned as
    ``[{id, reason: "uuid_taken"}]``.
    """
    rejected = []
    uploaded_ids = set()
    uploaded_dates = []
    for event in events or []:
        event_id = _event_id(event)
        if not event_id:
            continue
        fields = dict(_event_fields(event), match_uuid=match_uuid,
                      team_code=team_code, provisional=False)
        # coach_label is intentionally left untouched — preserved across reconcile.
        if not _upsert_own_event(event_id, device_id, fields):
            rejected.append(_taken(event_id))
            continue
        uploaded_ids.add(event_id)
        if fields['date'] is not None:
            uploaded_dates.append(fields['date'])

    window = _match_window(recorded_at, duration_s, uploaded_dates)
    if window is None or not device_id:
        return rejected
    start, end = window
    for row in MatchEvent.objects(device_id=device_id, provisional=True,
                                  date__gte=start, date__lte=end):
        if row.event_uuid not in uploaded_ids:
            row.delete()  # undone on the watch — never made it into the upload
    return rejected


# GET the unified team event timeline
@events_blueprint.route('/teams/<code>/events', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_team_events(code):
    """Every team member's tagged events within the last ``since_hours``
    (default 6), oldest-first. Names respect ``initials_only`` (§5); unknown
    ``kind`` strings pass through verbatim. Membership required, then the
    the feed is free for every active member; the ``note`` and ``coach_label``
    details are included only while the team has Team features."""
    canonical = memberships.canonical_team_code(code) or code
    member_denial = memberships.require_member(canonical)
    if member_denial:
        return member_denial

    team_features_active, _ = entitlements.team_features_summary(canonical)

    try:
        since_hours = int(request.args.get('since_hours', DEFAULT_SINCE_HOURS))
    except (TypeError, ValueError):
        since_hours = DEFAULT_SINCE_HOURS
    if since_hours <= 0:
        since_hours = DEFAULT_SINCE_HOURS

    memberships.ensure_team_roles(canonical)
    active_members = memberships.active_members_by_device(canonical)
    # Only active members' events, minus authors the caller has blocked.
    visible_device_ids = set(active_members) - set(blocks.requesting_blocked_device_ids())

    cutoff = datetime.utcnow() - timedelta(hours=since_hours)
    rows = MatchEvent.objects(team_code=canonical, date__gte=cutoff, hidden_at=None,
                              device_id__in=list(visible_device_ids)).order_by('date')

    events = []
    for row in rows:
        player = Player.objects(device_id=row.device_id).first()
        item = {
            'id': row.event_uuid,
            # Opaque per-team id (V3 §2); never the device id.
            'member_id': active_members[row.device_id].member_id,
            # Always a string: the client's TeamEvent.player_name is non-optional,
            # so an authorless event (no Player row) must still carry "".
            'player_name': player_display_name(player) or '',
            'match_uuid': row.match_uuid,
            'kind': row.kind,
            'date': _format_timestamp(row.date),
        }
        if team_features_active and row.note is not None:
            item['note'] = row.note
        if (team_features_active and row.coach_label is not None
                and row.coach_label_hidden_at is None):
            item['coach_label'] = row.coach_label
        if row.source is not None:
            item['source'] = row.source
        events.append(item)

    return jsonify({'events': events})


# POST a coach annotation onto one event
@events_blueprint.route('/matches/<match_uuid>/events/<event_id>/annotation', methods=['POST'])
@device_auth_required
@rate_limited('write')
def annotate_event(match_uuid, event_id):
    """Set an event's ``coach_label`` (separate from the player's note).
    Idempotent overwrite; an empty/absent label clears it. Requires team
    membership, the coach or captain role (403 ``not_allowed`` otherwise) AND
    the team's active Team subscription."""
    # Resolve by event id alone. The path match_uuid may be the client's
    # unreliable per-launch live id (never the session uuid), so a coach_label
    # written against it must still land — and survive reconciliation, which
    # also keys by event id. Event ids are globally unique uuids.
    row = MatchEvent.objects(event_uuid=str(event_id).strip().lower()).first()
    if row is None:
        return jsonify({'reason': 'unknown_event'}), 404


    member_denial = memberships.require_member(row.team_code)
    if member_denial:
        return member_denial
    # The label is the coach's: only a coach or the captain sets it. The
    # player's own ``note`` comes from their upload and is never touched here.
    role_denial = memberships.require_coach_or_captain(row.team_code)
    if role_denial:
        return role_denial

    features_denial = entitlements.require_team_features(row.team_code)
    if features_denial:
        return features_denial

    body = json_object()
    label = body.get('label')
    limit_denial = payload_limits.check_string(label, 'label')
    if limit_denial:
        return limit_denial
    coach_label = label.strip() if isinstance(label, str) and label.strip() else None
    if not update_if_present(row, coach_label=coach_label):
        return jsonify({'reason': 'unknown_event'}), 404

    return '', 204
