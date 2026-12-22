"""Request-size caps for ingest routes (``MAX_TRACK_POINTS``,
``MAX_EVENTS_PER_REQUEST``, ``MAX_STRING_LENGTH``, ``MAX_SESSIONS_PER_UPLOAD``,
``MAX_FIELDS_PER_UPLOAD`` in config.py).

Each ``check_*`` helper returns None when the payload is within bounds, else a
``(response, 400)`` tuple with a machine-readable ``reason``:
``too_many_track_points``, ``too_many_events``, ``too_many_sessions``,
``too_many_fields`` or ``string_too_long`` (the latter names the offending
``field``). ``check_sessions`` also refuses a session whose ``stats``,
``events`` or ``track`` is not in the shape the readers expect
(``invalid_stats``, ``invalid_events``, ``invalid_track``; see ``shape_problem``).
"""

from flask import current_app, jsonify

DEFAULT_MAX_TRACK_POINTS = 50000
DEFAULT_MAX_EVENTS_PER_REQUEST = 2000
DEFAULT_MAX_STRING_LENGTH = 4000
DEFAULT_MAX_SESSIONS_PER_UPLOAD = 200
DEFAULT_MAX_FIELDS_PER_UPLOAD = 200

SESSION_STRING_FIELDS = ('uuid', 'team_code', 'player_name', 'field_uuid', 'sport_id')
FIELD_STRING_FIELDS = ('uuid', 'sport_id')
# The ``stats`` keys the team readers (stats, matches, formation) do arithmetic on.
NUMERIC_STATS_KEYS = ('time_on_pitch_s', 'total_distance_m', 'sprint_count', 'mean_x', 'mean_y')
# Heart rate and the effort score derived from it: dropped on upload, never stored.
DISCARDED_STATS_KEYS = ('avg_hr', 'workrate_score', 'effort_source')


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _storable_object(value):
    """True for a dict whose keys Mongo can store (strings, no ``$`` prefix, no ``.``)."""
    return isinstance(value, dict) and all(
        isinstance(key, str) and not key.startswith('$') and '.' not in key for key in value)


def _well_formed_track(track):
    if not _storable_object(track):
        return False
    coordinates = track.get('coordinates')
    return coordinates is None or (isinstance(coordinates, list) and all(
        isinstance(point, list) and len(point) == 2 and all(map(_is_number, point))
        for point in coordinates))


def shape_problem(stats=None, events=None, track=None):
    """The ``reason`` for the first of a match's ``stats``, ``events`` and ``track``
    that is not in the shape its readers expect, else None. Each may be null.

    ``stats`` is an object whose ``NUMERIC_STATS_KEYS`` hold numbers (or null);
    other keys are kept as sent. ``events`` is a list of objects. ``track`` is an
    object whose ``coordinates`` is a list of ``[lat, lon]`` number pairs.
    """
    if stats is not None and not (_storable_object(stats) and all(
            stats.get(key) is None or _is_number(stats.get(key)) for key in NUMERIC_STATS_KEYS)):
        return 'invalid_stats'
    if events is not None and not (isinstance(events, list) and all(
            map(_storable_object, events))):
        return 'invalid_events'
    if track is not None and not _well_formed_track(track):
        return 'invalid_track'
    return None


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
        problem = shape_problem(session_dict.get('stats'), session_dict.get('events'),
                                session_dict.get('track')) if isinstance(session_dict, dict) else None
        if problem:
            return jsonify({'reason': problem}), 400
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
