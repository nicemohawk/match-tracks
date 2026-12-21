"""Request-size caps for ingest routes (``MAX_TRACK_POINTS``,
``MAX_EVENTS_PER_REQUEST``, ``MAX_STRING_LENGTH``, ``MAX_SESSIONS_PER_UPLOAD``,
``MAX_FIELDS_PER_UPLOAD`` in config.py).

Each ``check_*`` helper returns None when the payload is within bounds, else a
``(response, 400)`` tuple with a machine-readable ``reason``:
``too_many_track_points``, ``too_many_events``, ``too_many_sessions``,
``too_many_fields`` or ``string_too_long`` (the latter names the offending
``field``).
"""

from flask import current_app, jsonify

DEFAULT_MAX_TRACK_POINTS = 50000
DEFAULT_MAX_EVENTS_PER_REQUEST = 2000
DEFAULT_MAX_STRING_LENGTH = 4000
DEFAULT_MAX_SESSIONS_PER_UPLOAD = 200
DEFAULT_MAX_FIELDS_PER_UPLOAD = 200

SESSION_STRING_FIELDS = ('uuid', 'team_code', 'player_name', 'field_uuid', 'sport_id')
FIELD_STRING_FIELDS = ('uuid', 'sport_id')


def _limit(config_key, default):
    return current_app.config.get(config_key, default)


def _too_long_strings(mapping, field_names):
    """Name of the first of `field_names` in `mapping` holding an over-long string."""
    if not isinstance(mapping, dict):
        return None
    maximum = _limit('MAX_STRING_LENGTH', DEFAULT_MAX_STRING_LENGTH)
    for field_name in field_names:
        value = mapping.get(field_name)
        if isinstance(value, str) and len(value) > maximum:
            return field_name
    return None


def string_too_long_denial(field_name):
    return jsonify({'reason': 'string_too_long', 'field': field_name}), 400


def check_strings(mapping, field_names):
    """Deny when any of `field_names` in `mapping` is an over-long string."""
    offender = _too_long_strings(mapping, field_names)
    return string_too_long_denial(offender) if offender else None


def check_string(value, field_name):
    """Deny when a single value is an over-long string."""
    return check_strings({field_name: value}, (field_name,))


def check_track(container):
    """Deny when ``container['track']['coordinates']`` has too many points."""
    track = container.get('track') if isinstance(container, dict) else None
    coordinates = track.get('coordinates') if isinstance(track, dict) else None
    if isinstance(coordinates, list) \
            and len(coordinates) > _limit('MAX_TRACK_POINTS', DEFAULT_MAX_TRACK_POINTS):
        return jsonify({'reason': 'too_many_track_points'}), 400
    return None


def check_events(events):
    """Deny when `events` (a list of event dicts) is too long or carries an
    over-long string value (kind, note, id, source, ...)."""
    if not isinstance(events, list):
        return None
    if len(events) > _limit('MAX_EVENTS_PER_REQUEST', DEFAULT_MAX_EVENTS_PER_REQUEST):
        return jsonify({'reason': 'too_many_events'}), 400
    for event in events:
        if isinstance(event, dict):
            denial = check_strings(event, list(event))
            if denial:
                return denial
    return None


def check_sessions(session_dicts):
    """Caps for ``POST /devices/<id>/sessions``: sessions per request, points per
    track, events across the whole request, and the session's string fields."""
    if isinstance(session_dicts, list) and len(session_dicts) > _limit(
            'MAX_SESSIONS_PER_UPLOAD', DEFAULT_MAX_SESSIONS_PER_UPLOAD):
        return jsonify({'reason': 'too_many_sessions'}), 400
    total_events = 0
    for session_dict in session_dicts if isinstance(session_dicts, list) else []:
        denial = check_track(session_dict) \
            or check_strings(session_dict, SESSION_STRING_FIELDS)
        if denial:
            return denial
        events = session_dict.get('events') if isinstance(session_dict, dict) else None
        if isinstance(events, list):
            total_events += len(events)
            denial = check_events(events)
            if denial:
                return denial
    if total_events > _limit('MAX_EVENTS_PER_REQUEST', DEFAULT_MAX_EVENTS_PER_REQUEST):
        return jsonify({'reason': 'too_many_events'}), 400
    return None


def check_fields(field_dicts):
    """Caps for ``POST /devices/<id>/fields``: fields per request, points per
    outline, string fields."""
    if isinstance(field_dicts, list) and len(field_dicts) > _limit(
            'MAX_FIELDS_PER_UPLOAD', DEFAULT_MAX_FIELDS_PER_UPLOAD):
        return jsonify({'reason': 'too_many_fields'}), 400
    for field_dict in field_dicts if isinstance(field_dicts, list) else []:
        denial = check_track(field_dict) or check_strings(field_dict, FIELD_STRING_FIELDS)
        if denial:
            return denial
    return None
