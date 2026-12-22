"""Captain-led team endpoints (V3 §2–§7).

The team roster and its opaque per-member identity (§2), member management and
code rotation (§3), the captain/coach-set lineup and next match (§4), the
played-together match history (§5), the public invite page + AASA (§6), and the
minors join-request queue (§7). Reads require membership; writes require the
device secret and the right role. Every code in a URL is resolved through
``memberships.canonical_team_code`` so rotated codes keep working.
"""

import hashlib
import json
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request

from match_tracks import blocks, entitlements, memberships, payload_limits
from match_tracks.auth import device_auth_required, effective_device_id
from match_tracks.json_body import json_object
from match_tracks.models import (DeviceTeamMembership, JoinDecline, JoinRequest,
                                 LiveStatus, Match, Player, Team, TeamLineup, TeamNext)
from match_tracks.privacy import consent_blocked, player_display_name
from match_tracks.rate_limit import rate_limited

teams_blueprint = Blueprint('teams', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
NAME_MAX_LENGTH = 60
MAX_LINEUP_SLOTS = 11
NEXT_CLEAR_AFTER = timedelta(hours=12)
MATCH_GROUP_WINDOW = timedelta(hours=2)
DEFAULT_APPLE_APP_ID_PREFIX = 'TEAMID'
DEFAULT_APP_STORE_URL = 'https://apps.apple.com/app/matchtracker/id0000000000'


def _parse_timestamp(value):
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
    return value.strftime(TIMESTAMP_FORMAT) if value is not None else None


def _resolve_team_or_404(code):
    """(team, canonical_code) for a presented code, or (None, canonical)."""
    canonical = memberships.canonical_team_code(code) or code
    return Team.objects(code=canonical).first(), canonical


def _missing_team_denial(reason):
    """A code naming no team gets the route's non-member 403 (`reason`), so
    probing codes cannot tell which teams exist. Joining still answers 404."""
    return jsonify({'reason': reason}), 403


# --- §2 the team -----------------------------------------------------------

def _members_payload(team, canonical, viewer_device_id):
    """The members list for GET /teams/<code>, newest-sharer fields included.

    Removed members are excluded (they are not active rows); a consent-blocked
    member is hidden from everyone but themselves (§7). Someone the viewer has
    blocked is left out, or marked ``blocked`` for the captain, who manages them.
    """
    memberships.ensure_team_roles(canonical)
    blocked_device_ids = set(blocks.requesting_blocked_device_ids())
    rows = list(DeviceTeamMembership.objects(
        team_code=canonical, removed_at=None).order_by('joined_at'))
    viewer_is_captain = any(row.device_id == viewer_device_id and row.role == 'captain'
                            for row in rows)
    members = []
    for row in rows:
        blocked = row.device_id in blocked_device_ids
        if blocked and not viewer_is_captain:
            continue
        player = Player.objects(device_id=row.device_id).first()
        if consent_blocked(player, team) and row.device_id != viewer_device_id:
            continue
        shared = Match.objects(device_id=row.device_id, team_code=canonical)
        matches_shared = shared.count()
        latest = shared.order_by('-recorded_at').first()
        members.append({
            'member_id': row.member_id,
            'player_name': player_display_name(player) or 'No name',
            'role': row.role,
            'joined_at': _format_timestamp(row.joined_at),
            'matches_shared': matches_shared,
            'last_shared_at': _format_timestamp(latest.recorded_at) if latest else None,
            **({'blocked': True} if blocked else {}),
        })
    return members


def _etag_for(body):
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, default=str).encode('utf-8')).hexdigest()
    return f'"{digest}"'


@teams_blueprint.route('/teams/<code>', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_team(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = memberships.require_member(canonical)
    if denial:
        return denial

    viewer = effective_device_id()
    members = _members_payload(team, canonical, viewer)  # backfills member_ids
    my_membership = memberships.active_membership(viewer, canonical)
    features_active, features_until = entitlements.team_features_summary(canonical)
    body = {
        'code': memberships.advertised_code(team),
        **memberships.team_code_pair(team),
        'name': team.name,
        'join_policy': memberships.effective_join_policy(team),
        'created_at': _format_timestamp(team.created_at),
        'my_member_id': my_membership.member_id if my_membership else None,
        'members': members,
        'team_features': features_active,
        'team_features_until': _format_timestamp(features_until),
    }

    etag = _etag_for(body)
    if request.headers.get('If-None-Match') == etag:
        response = current_app.response_class(status=304)
        response.headers['ETag'] = etag
        return response

    response = jsonify(body)
    response.headers['ETag'] = etag
    return response


def _valid_team_name(name):
    return (isinstance(name, str) and 1 <= len(name) <= NAME_MAX_LENGTH
            and '\n' not in name and '\r' not in name)


@teams_blueprint.route('/teams/<code>', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def put_team(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')

    denial = memberships.require_member(canonical)
    if denial:
        return denial

    json_data = json_object()
    name = json_data.get('name')
    if not _valid_team_name(name):
        return jsonify({'reason': 'invalid_name'}), 400

    # Captain only. The first member IS the captain (ensure_team_roles elects
    # the earliest member), so "the first member may name a still-unnamed team"
    # collapses into the captain check — a later player is refused.
    memberships.ensure_team_roles(canonical)
    is_captain = memberships.role_of(effective_device_id(), canonical) == 'captain'
    if not is_captain:
        return jsonify({'reason': 'not_captain'}), 403
    if team.name_locked_by_operator:
        return jsonify({'reason': 'name_locked_by_operator'}), 403

    team.name = name
    team.save()
    return jsonify({'code': memberships.advertised_code(team),
                    **memberships.team_code_pair(team), 'name': team.name,
                    'join_policy': memberships.effective_join_policy(team)}), 200


@teams_blueprint.route('/teams/<code>/join-policy', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def put_join_policy(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = memberships.require_member(canonical)
    if denial:
        return denial
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    new_policy = json_object().get('join_policy')
    if new_policy not in memberships.JOIN_POLICIES:
        return jsonify({'reason': 'invalid_join_policy'}), 400

    # Pending requests are untouched either way: switching to open does not
    # admit them; the captain still decides each one.
    team.join_policy = new_policy
    team.save()
    memberships.log_audit(canonical, 'join_policy_changed', detail=new_policy)
    return jsonify({'code': memberships.advertised_code(team),
                    **memberships.team_code_pair(team),
                    'join_policy': memberships.effective_join_policy(team)}), 200


# --- §2 per-device typed name ----------------------------------------------

@teams_blueprint.route('/devices/<identifier>/player', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def put_device_player(identifier):
    denial = memberships.actor_denial(identifier)
    if denial:
        return denial

    json_data = json_object()
    player_name = json_data.get('player_name')
    if not isinstance(player_name, str) or not player_name.strip():
        return jsonify({'reason': 'player_name_required'}), 400
    limit_denial = payload_limits.check_string(player_name, 'player_name')
    if limit_denial:
        return limit_denial

    device_id = str(identifier).lower()
    player = Player.objects(device_id=device_id).first() or Player(device_id=device_id)
    player.name = player_name  # stored exactly as typed
    player.updated_at = datetime.utcnow()
    player.save()
    return jsonify({'player_name': player.name}), 200


# --- §3 members ------------------------------------------------------------

@teams_blueprint.route('/teams/<code>/members/<member_id>', methods=['DELETE'])
@device_auth_required
@rate_limited('write')
def remove_member(code, member_id):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    row = memberships.membership_by_member_id(canonical, member_id)
    if row is None:
        return jsonify({'reason': 'unknown_member'}), 404
    if row.removed_at is None:
        row.removed_at = datetime.utcnow()
        row.save()
        # Drop a matching legacy default team so it can't re-admit the device.
        Player.objects(device_id=row.device_id, team_code=canonical).update(team_code=None)
        LiveStatus.objects(device_id=row.device_id, team_code=canonical).delete()
        memberships.log_audit(canonical, 'remove', subject_member_id=member_id)
        memberships.reassign_captain(canonical)  # in case the captain removed self
        memberships.hand_ownership_to_captain(canonical, row.device_id)
    return '', 204


@teams_blueprint.route('/teams/<code>/members/<member_id>/restore', methods=['POST'])
@device_auth_required
@rate_limited('write')
def restore_member(code, member_id):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    row = memberships.membership_by_member_id(canonical, member_id)
    if row is None:
        return jsonify({'reason': 'unknown_member'}), 404
    if row.removed_at is not None:
        row.removed_at = None
        if row.role == 'captain':  # never resurrect a second captain
            row.role = 'player'
        row.save()
        memberships.log_audit(canonical, 'restore', subject_member_id=member_id)
        memberships.reassign_captain(canonical)  # in case the captain left meanwhile
    return '', 204


@teams_blueprint.route('/teams/<code>/captain', methods=['POST'])
@device_auth_required
@rate_limited('write')
def hand_over_captain(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    json_data = json_object()
    if not isinstance(json_data.get('member_id'), (str, type(None))):
        return jsonify({'reason': 'invalid_member_id'}), 400
    new_captain = memberships.membership_by_member_id(canonical, json_data.get('member_id'))
    if new_captain is None or new_captain.removed_at is not None:
        return jsonify({'reason': 'unknown_member'}), 404

    for row in DeviceTeamMembership.objects(
            team_code=canonical, role='captain', removed_at=None):
        if row.member_id != new_captain.member_id:
            row.role = 'player'
            row.save()
    new_captain.role = 'captain'
    new_captain.save()
    memberships.outdate_lineup_and_next(canonical)
    memberships.log_audit(canonical, 'handover', subject_member_id=new_captain.member_id)
    return '', 204


@teams_blueprint.route('/teams/<code>/members/<member_id>/role', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def set_member_role(code, member_id):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = memberships.require_member(canonical)
    if denial:
        return denial

    json_data = json_object()
    new_role = json_data.get('role')
    if new_role not in ('coach', 'player'):
        # 'captain' is set only via the handover endpoint (V3 §3).
        return jsonify({'reason': 'use_handover' if new_role == 'captain'
                        else 'invalid_role'}), 400

    row = memberships.membership_by_member_id(canonical, member_id)
    if row is None or row.removed_at is not None:
        return jsonify({'reason': 'unknown_member'}), 404

    # Only the captain grants coach (it unlocks formation/lineup writes); any
    # member may step themselves down to player.
    acting = effective_device_id()
    acting_is_captain = memberships.role_of(acting, canonical) == 'captain'
    acting_self = acting is not None and acting == row.device_id
    if not (acting_is_captain or (acting_self and new_role == 'player')):
        return jsonify({'reason': 'not_allowed'}), 403

    if row.role == 'captain':
        return jsonify({'reason': 'use_handover'}), 400

    becomes_coach = new_role == 'coach' and row.role != 'coach'
    row.role = new_role
    row.save()
    if becomes_coach:
        memberships.outdate_lineup_and_next(canonical)
    memberships.log_audit(canonical, 'role', subject_member_id=member_id, detail=new_role)
    return '', 204


@teams_blueprint.route('/teams/<code>/code', methods=['POST'])
@device_auth_required
@rate_limited('write')
def rotate_code(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    new_code = memberships.generate_unique_team_code()
    old_advertised = memberships.advertised_code(team)
    team.current_code = new_code
    team.previous_code = old_advertised
    team.previous_code_access_until = datetime.utcnow() + timedelta(days=30)
    team.save()

    # The old code may have leaked: drop every request made with it.
    cleared = memberships.delete_and_retire(JoinRequest.objects(team_code=canonical))
    if cleared:
        memberships.log_audit(canonical, 'join_requests_cleared_on_rotation',
                              detail=str(cleared))
    return jsonify({'code': new_code, **memberships.team_code_pair(team)}), 200


# --- §4 lineup & next ------------------------------------------------------

def _monotonic_updated_at(previous):
    """Strictly-increasing SECOND-resolution timestamp for optimistic locking.

    The If-Match guard compares formatted (second-precision) timestamps, so each
    write must advance the formatted value even when two writes land in the same
    wall-clock second.
    """
    now = datetime.utcnow().replace(microsecond=0)
    if previous is not None:
        previous = previous.replace(microsecond=0)
        if now <= previous:
            return previous + timedelta(seconds=1)
    return now


def _if_match_conflict(existing_updated_at):
    """True when an If-Match header disagrees with the stored version."""
    if_match = request.headers.get('If-Match')
    if if_match is None or existing_updated_at is None:
        return False
    return if_match.strip('"') != _format_timestamp(existing_updated_at)


@teams_blueprint.route('/teams/<code>/lineup', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_lineup(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = memberships.require_member(canonical)
    if denial:
        return denial

    lineup = TeamLineup.objects(team_code=canonical).first()
    if lineup is None:
        return jsonify({'reason': 'no_lineup'}), 404

    active_members = memberships.active_members_by_device(canonical)
    visible_members = blocks.without_blocked(active_members)
    # A writer who has since left or been removed, or whom the caller has
    # blocked, is not named (null).
    updater = Player.objects(device_id=lineup.updated_by_device).first() \
        if lineup.updated_by_device in visible_members else None
    return jsonify({
        'updated_at': _format_timestamp(lineup.updated_at),
        'updated_by': player_display_name(updater),  # initials-only honored (§7)
        'name': lineup.name,
        'slots': _entries_for_caller(lineup.slots, active_members, visible_members),
    })


def _entries_for_caller(entries, active_members, visible_members):
    """Lineup/next entries minus member slots whose member was removed or left
    (kept stored, so a restored member's slot returns); name slots stay.

    People the caller has blocked are left out too, but only marked ``blocked``
    for a coach or captain, whose next save would otherwise delete them.
    """
    caller = active_members.get(effective_device_id())
    listed_members = (active_members if caller and caller.role in ('coach', 'captain')
                      else visible_members)
    listed_member_ids = {row.member_id for row in listed_members.values()}
    visible_member_ids = {row.member_id for row in visible_members.values()}
    return [entry if not entry.get('member_id') or entry['member_id'] in visible_member_ids
            else {**entry, 'blocked': True}
            for entry in entries or []
            if not entry.get('member_id') or entry['member_id'] in listed_member_ids]


def _clean_slots(raw_slots):
    """Validate and normalize lineup slots, or raise ValueError.

    Each slot has exactly one of member_id / name and x,y in [0,1]; at most 11.
    A ``name`` slot is kept verbatim (an off-app person) and nothing more.
    """
    if not isinstance(raw_slots, list) or len(raw_slots) > MAX_LINEUP_SLOTS:
        raise ValueError('slots')
    cleaned = []
    for slot in raw_slots:
        if not isinstance(slot, dict):
            raise ValueError('slot')
        member_id = slot.get('member_id')
        name = slot.get('name')
        if bool(member_id) == bool(name):  # exactly one of the two
            raise ValueError('identity')
        x, y = slot.get('x'), slot.get('y')
        if not (_is_unit(x) and _is_unit(y)):
            raise ValueError('coords')
        cleaned.append({'member_id': member_id, 'name': name,
                        'x': float(x), 'y': float(y)})
    return cleaned


def _is_unit(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and 0.0 <= float(value) <= 1.0


@teams_blueprint.route('/teams/<code>/lineup', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def put_lineup(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_allowed')
    role_denial = memberships.require_coach_or_captain(canonical)
    if role_denial:
        return role_denial

    json_data = json_object()
    try:
        slots = _clean_slots(json_data.get('slots', []))
    except ValueError:
        return jsonify({'reason': 'invalid_lineup'}), 400
    name = json_data.get('name')
    if name is not None and not isinstance(name, str):
        return jsonify({'reason': 'invalid_lineup'}), 400

    lineup = TeamLineup.objects(team_code=canonical).first()
    if lineup is not None and _if_match_conflict(lineup.updated_at):
        return jsonify({'reason': 'stale'}), 412

    previous_updated_at = lineup.updated_at if lineup is not None else None
    lineup = lineup or TeamLineup(team_code=canonical)
    lineup.name = name
    lineup.slots = slots
    lineup.updated_by_device = effective_device_id()
    lineup.updated_at = _monotonic_updated_at(previous_updated_at)
    lineup.save()
    return '', 204


@teams_blueprint.route('/teams/<code>/next', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_next(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = memberships.require_member(canonical)
    if denial:
        return denial

    nxt = TeamNext.objects(team_code=canonical).first()
    if nxt is None or _next_expired(nxt):
        return jsonify({'reason': 'no_next'}), 404

    active_members = memberships.active_members_by_device(canonical)
    return jsonify({
        'kickoff': _format_timestamp(nxt.kickoff),
        'title': nxt.title,
        'place': nxt.place,
        'in': _entries_for_caller(nxt.entries, active_members,
                                  blocks.without_blocked(active_members)),
        'updated_at': _format_timestamp(nxt.updated_at),
    })


def _next_expired(nxt):
    return (nxt.kickoff is not None
            and datetime.utcnow() > nxt.kickoff + NEXT_CLEAR_AFTER)


def _clean_next_entries(raw_entries):
    if not isinstance(raw_entries, list):
        raise ValueError('in')
    cleaned = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            raise ValueError('entry')
        member_id = entry.get('member_id')
        name = entry.get('name')
        if bool(member_id) == bool(name):
            raise ValueError('identity')
        cleaned.append({'member_id': member_id} if member_id else {'name': name})
    return cleaned


@teams_blueprint.route('/teams/<code>/next', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def put_next(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_allowed')
    role_denial = memberships.require_coach_or_captain(canonical)
    if role_denial:
        return role_denial

    json_data = json_object()
    try:
        entries = _clean_next_entries(json_data.get('in', []))
    except ValueError:
        return jsonify({'reason': 'invalid_next'}), 400

    nxt = TeamNext.objects(team_code=canonical).first()
    if nxt is not None and not _next_expired(nxt) and _if_match_conflict(nxt.updated_at):
        return jsonify({'reason': 'stale'}), 412

    previous_updated_at = nxt.updated_at if nxt is not None else None
    nxt = nxt or TeamNext(team_code=canonical)
    nxt.kickoff = _parse_timestamp(json_data.get('kickoff'))
    nxt.title = json_data.get('title')
    nxt.place = json_data.get('place')  # free text; no coordinates
    nxt.entries = entries
    nxt.updated_at = _monotonic_updated_at(previous_updated_at)
    nxt.save()
    return '', 204


# --- §5 matches played together --------------------------------------------

def _match_player_row(match, member_id, player_name):
    stats = match.stats or {}
    time_on_pitch = stats.get('time_on_pitch_s')
    distance = stats.get('total_distance_m')
    sprints = stats.get('sprint_count')
    events = match.events or []
    goals = assists = None
    if events:
        goals = sum(1 for event in events if event.get('kind') in ('goalFor', 'goalMine'))
        assists = sum(1 for event in events if event.get('kind') == 'assist')
    return {
        'member_id': member_id,
        'player_name': player_name,
        'minutes': round(time_on_pitch / 60.0) if time_on_pitch is not None else None,
        'distance_m': distance if distance is not None else None,
        'goals': goals,
        'assists': assists,
        'sprints': sprints if sprints is not None else None,
    }


@teams_blueprint.route('/teams/<code>/matches', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_team_matches(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_a_member')
    denial = (memberships.require_member(canonical)
              or entitlements.require_team_features(canonical))
    if denial:
        return denial

    memberships.ensure_team_roles(canonical)
    # Without the people the caller has blocked, so nor do they shape the groups.
    visible_members = blocks.without_blocked(memberships.active_members_by_device(canonical))

    since = _parse_timestamp(request.args.get('since'))
    limit = request.args.get('limit', default=20, type=int)
    if limit > 100:
        limit = 100
    if limit < 0:
        limit = 0

    query = Match.objects(team_code=canonical,
                          device_id__in=list(visible_members)).order_by('recorded_at')
    if since is not None:
        query = query.filter(recorded_at__gte=since)

    # Group uploads whose kickoffs fall within two hours (the TeamMinutes rule).
    groups = []
    current = None
    for match in query:
        if match.recorded_at is None or payload_limits.shape_problem(match.stats, match.events):
            continue
        player = Player.objects(device_id=match.device_id).first()
        if consent_blocked(player, team):
            continue
        if current is None or match.recorded_at - current['latest'] > MATCH_GROUP_WINDOW:
            current = {'kickoff': match.recorded_at, 'latest': match.recorded_at,
                       'length_minutes': None, 'matches': []}
            groups.append(current)
        current['latest'] = match.recorded_at
        if match.duration_s is not None:
            minutes = round(match.duration_s / 60.0)
            current['length_minutes'] = (minutes if current['length_minutes'] is None
                                         else max(current['length_minutes'], minutes))
        current['matches'].append((match, player))

    result = []
    for group in reversed(groups):  # newest first
        players = []
        for match, player in group['matches']:
            players.append(_match_player_row(
                match, visible_members[match.device_id].member_id,
                player_display_name(player) or 'No name'))
        result.append({
            'kickoff': _format_timestamp(group['kickoff']),
            'length_minutes': group['length_minutes'],
            'players': players,
        })

    return jsonify({'matches': result[:limit]})


# --- §6 invites ------------------------------------------------------------

@teams_blueprint.route('/join/<code>', methods=['GET'])
@rate_limited('read')
def join_page(code):
    """A shareable invite page. No member names and no confirmation that a code
    exists — the team name comes from the link's own ``?team=`` query (§6)."""
    team_name = request.args.get('team', '').strip()
    app_store_url = current_app.config.get('APP_STORE_URL', DEFAULT_APP_STORE_URL)
    safe_code = _html_escape(code)
    safe_team = _html_escape(team_name) if team_name else 'a MatchTracker team'
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Join {safe_team} on MatchTracker</title></head>
<body style="font-family:-apple-system,system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;text-align:center">
<h1>Join {safe_team}</h1>
<p>Open MatchTracker and enter this code:</p>
<p style="font-size:2rem;font-weight:700;letter-spacing:0.2em">{safe_code}</p>
<p><a href="{_html_escape(app_store_url)}">Get MatchTracker on the App Store</a></p>
</body></html>"""
    return current_app.response_class(html, mimetype='text/html')


def _html_escape(value):
    return (str(value).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;').replace("'", '&#39;'))


@teams_blueprint.route('/.well-known/apple-app-site-association', methods=['GET'])
def apple_app_site_association():
    prefix = current_app.config.get('APPLE_APP_ID_PREFIX', DEFAULT_APPLE_APP_ID_PREFIX)
    body = {'applinks': {'details': [{
        'appIDs': [f'{prefix}.com.nicemohawk.MatchTracker'],
        'components': [{'/': '/join/*'}],
    }]}}
    return current_app.response_class(
        json.dumps(body), mimetype='application/json')


# --- §7 minors join requests -----------------------------------------------

@teams_blueprint.route('/teams/<code>/requests', methods=['GET'])
@device_auth_required
@rate_limited('read')
def list_join_requests(code):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    blocked_device_ids = set(blocks.requesting_blocked_device_ids())
    requests = []
    for req in memberships.live_join_requests(
            team_code=canonical).order_by('requested_at'):
        player = Player.objects(device_id=req.device_id).first()
        requests.append({
            'member_id': req.member_id,
            'player_name': player_display_name(player) or 'No name',
            'requested_at': _format_timestamp(req.requested_at),
            **({'blocked': True} if req.device_id in blocked_device_ids else {}),
        })
    return jsonify({'requests': requests})


@teams_blueprint.route('/teams/<code>/requests/<member_id>', methods=['POST'])
@device_auth_required
@rate_limited('write')
def decide_join_request(code, member_id):
    team, canonical = _resolve_team_or_404(code)
    if team is None:
        return _missing_team_denial('not_captain')
    captain_denial = memberships.require_captain(canonical)
    if captain_denial:
        return captain_denial

    req = memberships.live_join_requests(
        team_code=canonical, member_id=member_id).first()
    if req is None:
        return jsonify({'reason': 'unknown_request'}), 404

    body = request.get_json(silent=True)
    accept = body.get('accept') if isinstance(body, dict) else None
    if not isinstance(accept, bool):
        return jsonify({'reason': 'accept_required'}), 400
    # Claim the request before acting on it: a code rotation or a second
    # decision that removed it in the meantime must not still admit the device.
    # Accepted, its member_id lives on in the membership; declined, it is retired.
    claimed = JoinRequest.objects(member_id=req.member_id, team_code=canonical)
    if (claimed.delete() if accept else memberships.delete_and_retire(claimed)) != 1:
        return jsonify({'reason': 'unknown_request'}), 404
    if accept:
        from mongoengine import NotUniqueError
        if memberships.active_membership(req.device_id, canonical) is None:
            try:
                DeviceTeamMembership(device_id=req.device_id, team_code=canonical,
                                     member_id=req.member_id, role='player').save()
            except NotUniqueError:
                pass
        memberships.ensure_team_roles(canonical)
        memberships.log_audit(canonical, 'join_request_accepted',
                              subject_member_id=req.member_id)
    else:
        JoinDecline.objects(device_id=req.device_id, team_code=canonical).update_one(
            set__declined_at=datetime.utcnow(), upsert=True)
        memberships.log_audit(canonical, 'join_request_declined',
                              subject_member_id=req.member_id)
    return '', 204
