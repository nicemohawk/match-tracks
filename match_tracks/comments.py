"""Match comments / team chat (V2 §2).

Comments hang off a match (``MatchComment``) and are visible to that match's
team. Reads are paginated oldest-first and exclude soft-deleted rows; writes
are idempotent by client-supplied id and server-stamp the author name (honoring
the initials-only privacy flag) and post time.
"""

from datetime import datetime

from flask import Blueprint, jsonify, request

from match_tracks import blocks, entitlements, memberships
from match_tracks.auth import device_auth_required, effective_device_id
from match_tracks.json_body import json_object
from match_tracks.models import Match, MatchComment, Player
from match_tracks.privacy import display_name, player_display_name
from match_tracks.rate_limit import rate_limited

comments_blueprint = Blueprint('comments', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
TOMBSTONE_AUTHOR = '[deleted]'
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
MAX_BODY_LENGTH = 1000


def _format_timestamp(value):
    """Serialize a datetime as ``...Z`` (UTC, second precision), or ``None``."""
    if value is None:
        return None
    return value.strftime(TIMESTAMP_FORMAT)


def _comment_json(comment):
    """Wire representation of a single comment (author tombstone-aware)."""
    author = TOMBSTONE_AUTHOR if comment.author_tombstoned else comment.author_name
    return {
        'id': comment.uuid,
        'match_uuid': comment.match_uuid,
        'author': author,
        'body': comment.body,
        'posted_at': _format_timestamp(comment.posted_at),
    }


def _load_match_or_404(match_uuid):
    """Return the Match for a lowercased uuid, or a (response, 404) tuple."""
    match = Match.objects(uuid=str(match_uuid).lower()).first()
    if match is None:
        return None, (jsonify({'reason': 'unknown_match'}), 404)
    return match, None


def _comment_access_denial(match):
    """None when the caller may see this match's comments; else (response, 403).

    Team matches are scoped to team members. Team-less matches have no
    members, so only the match's own device may touch their
    comments — otherwise any authenticated device could read or write another
    player's private per-match chat.
    """
    if match.team_code:
        # Auth -> membership -> the author's membership -> the team's Team
        # subscription (notes on moments). A match whose author has left or was
        # removed leaves the team's views, its comments included, until the
        # author is restored or rejoins.
        member_denial = memberships.require_member(match.team_code)
        if member_denial:
            return member_denial
        if not memberships.is_member(match.device_id, match.team_code):
            return jsonify({'reason': 'not_a_member'}), 403
        return entitlements.require_team_features(match.team_code)

    if effective_device_id() == match.device_id:
        return None
    return jsonify({'reason': 'not_a_member'}), 403


# LIST comments for a match (oldest first, paginated)
@comments_blueprint.route('/matches/<match_uuid>/comments', methods=['GET'])
@device_auth_required
@rate_limited('read')
def list_comments(match_uuid):
    """Return the match's comments oldest-first, excluding soft-deleted rows.

    ``?after=<comment id>`` returns only comments strictly newer than that
    comment; ``?limit=`` caps the page (default 100, max 500).
    """
    match, error = _load_match_or_404(match_uuid)
    if error:
        return error

    access_denial = _comment_access_denial(match)
    if access_denial:
        return access_denial

    query = MatchComment.objects(
        match_uuid=str(match_uuid).lower(), deleted=False,
        hidden_at=None).order_by('posted_at')
    blocked_device_ids = blocks.requesting_blocked_device_ids()
    if blocked_device_ids:
        query = query.filter(author_device__nin=blocked_device_ids)

    after_id = request.args.get('after')
    if after_id:
        after_comment = MatchComment.objects(uuid=after_id).first()
        if after_comment is None:
            return jsonify({'reason': 'unknown_after'}), 400
        query = query.filter(posted_at__gt=after_comment.posted_at)

    # Clamp into [1, MAX_LIMIT]: .limit(0) would mean "no limit" in mongo.
    limit = request.args.get('limit', default=DEFAULT_LIMIT, type=int)
    limit = max(1, min(limit, MAX_LIMIT))

    comments = [_comment_json(comment) for comment in query.limit(limit)]
    return jsonify({'comments': comments})


# POST a new comment (idempotent by id)
@comments_blueprint.route('/matches/<match_uuid>/comments', methods=['POST'])
@device_auth_required
@rate_limited('comment')
def post_comment(match_uuid):
    """Create a comment on a match, idempotently by client-supplied id.

    Its author replaying an existing id gets the stored comment unchanged (200);
    anyone else gets ``409 id_conflict``. The author name is resolved from the
    acting device's Player row (initials respected), falling back to the
    client-supplied ``author`` only when the device has no player row. Post time
    is server-stamped.
    """
    match, error = _load_match_or_404(match_uuid)
    if error:
        return error

    access_denial = _comment_access_denial(match)
    if access_denial:
        return access_denial

    json_data = json_object()
    comment_id = json_data.get('id')
    if not comment_id:
        return jsonify({'reason': 'id_required'}), 400
    if not isinstance(comment_id, str):
        return jsonify({'reason': 'invalid_id'}), 400

    acting_device_id = effective_device_id()
    existing = MatchComment.objects(uuid=comment_id).first()
    if existing is not None:
        # Idempotent replay is for the author, within the same match: echoing any
        # other comment would leak its content to anyone who learned the id, such
        # as someone who has blocked its author.
        if (existing.match_uuid != str(match_uuid).lower()
                or existing.author_device != acting_device_id):
            return jsonify({'reason': 'id_conflict'}), 409
        if existing.hidden_at is not None:
            # A moderated comment's body is never served again, not even to a replay.
            return jsonify({'reason': 'hidden'}), 410
        return jsonify({'comment': _comment_json(existing)}), 200

    body = json_data.get('body')
    if not isinstance(body, str) or not body.strip():
        return jsonify({'reason': 'body_required'}), 400
    if len(body) > MAX_BODY_LENGTH:
        return jsonify({'reason': 'body_too_long'}), 400

    player = (Player.objects(device_id=acting_device_id).first()
              if acting_device_id else None)
    if player is not None:
        author_name = player_display_name(player)
    else:
        author_name = display_name(json_data.get('author'), False)

    comment = MatchComment(
        uuid=comment_id,
        match_uuid=str(match_uuid).lower(),
        team_code=match.team_code,
        author_device=acting_device_id,
        author_name=author_name,
        body=body,
        posted_at=datetime.utcnow(),
    )
    comment.save()

    return jsonify({'comment': _comment_json(comment)}), 201
