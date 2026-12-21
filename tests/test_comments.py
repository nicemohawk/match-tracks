"""Acceptance tests for V2 §2 match comments (match_tracks/comments.py)."""

from datetime import datetime, timedelta

from match_tracks.models import DeviceTeamMembership, Match, MatchComment, Player
from tests.helpers import grant_team_features


def _make_match(uuid, team_code=None):
    """A match by the standard device; a team match's author is a team member
    (comments on a departed author's match are refused)."""
    author_device_id = '11111111-1111-4111-8111-111111111111'
    if team_code:
        DeviceTeamMembership(device_id=author_device_id, team_code=team_code).save()
    Match(uuid=uuid.lower(), device_id=author_device_id, team_code=team_code,
          recorded_at=datetime.utcnow()).save()


def test_create_then_get_shows_comment(app, client, device_headers):
    _make_match('match-create')
    created = client.post('/matches/match-create/comments', headers=device_headers,
                          json={'id': 'comment-1', 'body': 'great goal', 'author': 'Coach'})
    assert created.status_code == 201
    body = created.get_json()['comment']
    assert body['id'] == 'comment-1'
    assert body['body'] == 'great goal'

    listing = client.get('/matches/match-create/comments', headers=device_headers)
    assert listing.status_code == 200
    comments = listing.get_json()['comments']
    assert len(comments) == 1
    assert comments[0]['id'] == 'comment-1'


def test_replay_same_id_is_idempotent(app, client, device_headers):
    _make_match('match-replay')
    first = client.post('/matches/match-replay/comments', headers=device_headers,
                        json={'id': 'dup', 'body': 'original body'})
    assert first.status_code == 201

    replay = client.post('/matches/match-replay/comments', headers=device_headers,
                         json={'id': 'dup', 'body': 'a different body'})
    assert replay.status_code == 200
    assert replay.get_json()['comment']['body'] == 'original body'

    stored = MatchComment.objects(match_uuid='match-replay')
    assert stored.count() == 1
    assert stored.first().body == 'original body'


def test_ordering_oldest_first_and_after_pagination(app, client, device_headers):
    _make_match('match-order')
    base = datetime.utcnow()
    MatchComment(uuid='c1', match_uuid='match-order', body='first',
                 posted_at=base).save()
    MatchComment(uuid='c2', match_uuid='match-order', body='second',
                 posted_at=base + timedelta(seconds=10)).save()
    MatchComment(uuid='c3', match_uuid='match-order', body='third',
                 posted_at=base + timedelta(seconds=20)).save()

    listing = client.get('/matches/match-order/comments', headers=device_headers)
    ids = [comment['id'] for comment in listing.get_json()['comments']]
    assert ids == ['c1', 'c2', 'c3']

    after = client.get('/matches/match-order/comments?after=c1', headers=device_headers)
    after_ids = [comment['id'] for comment in after.get_json()['comments']]
    assert after_ids == ['c2', 'c3']


def test_limit_is_respected(app, client, device_headers):
    _make_match('match-limit')
    base = datetime.utcnow()
    for index in range(5):
        MatchComment(uuid=f'lc{index}', match_uuid='match-limit', body=str(index),
                     posted_at=base + timedelta(seconds=index)).save()

    listing = client.get('/matches/match-limit/comments?limit=2', headers=device_headers)
    ids = [comment['id'] for comment in listing.get_json()['comments']]
    assert ids == ['lc0', 'lc1']


def test_unknown_after_id_is_400(app, client, device_headers):
    _make_match('match-badafter')
    listing = client.get('/matches/match-badafter/comments?after=nope', headers=device_headers)
    assert listing.status_code == 400


def test_non_member_denied_on_get_and_post(app, client, device_key):
    _make_match('match-private', team_code='CMT-PRIVATE')
    device_headers = device_key('key-cmt-out', '76bd0eaf-7804-5a93-8f17-b39ac267e053')

    get_response = client.get('/matches/match-private/comments', headers=device_headers)
    assert get_response.status_code == 403
    assert get_response.get_json() == {'reason': 'not_a_member'}

    post_response = client.post('/matches/match-private/comments', headers=device_headers,
                                json={'id': 'x', 'body': 'hi'})
    assert post_response.status_code == 403
    assert post_response.get_json() == {'reason': 'not_a_member'}


def test_unknown_match_is_404(app, client, device_headers):
    get_response = client.get('/matches/does-not-exist/comments', headers=device_headers)
    assert get_response.status_code == 404
    assert get_response.get_json() == {'reason': 'unknown_match'}

    post_response = client.post('/matches/does-not-exist/comments', headers=device_headers,
                                json={'id': 'x', 'body': 'hi'})
    assert post_response.status_code == 404


def test_body_too_long_is_400(app, client, device_headers):
    _make_match('match-long')
    response = client.post('/matches/match-long/comments', headers=device_headers,
                           json={'id': 'long-1', 'body': 'a' * 1001})
    assert response.status_code == 400


def test_missing_id_is_400(app, client, device_headers):
    _make_match('match-noid')
    response = client.post('/matches/match-noid/comments', headers=device_headers,
                           json={'body': 'no id here'})
    assert response.status_code == 400


def test_author_resolved_from_player_row_ignoring_client_author(app, client, device_key,
                                                                membership):
    _make_match('match-author', team_code='CMT-AUTHOR')
    Player(device_id='1d80541f-4c01-543f-a124-7a7ce1dd4e7d', name='Ben Lachman', initials_only=True,
           team_code='CMT-AUTHOR').save()
    device_headers = device_key('key-author', '1d80541f-4c01-543f-a124-7a7ce1dd4e7d')
    membership('1d80541f-4c01-543f-a124-7a7ce1dd4e7d', 'CMT-AUTHOR')

    response = client.post('/matches/match-author/comments', headers=device_headers,
                           json={'id': 'auth-1', 'body': 'nice', 'author': 'Ignored Name'})
    assert response.status_code == 201
    assert response.get_json()['comment']['author'] == 'B. L.'


def test_author_falls_back_to_client_string_without_player(app, client, device_key,
                                                           membership):
    _make_match('match-fallback', team_code='CMT-FALLBACK')
    device_headers = device_key('key-fallback', 'e4a66e61-9786-524d-9e9b-5fd497592930')
    membership('e4a66e61-9786-524d-9e9b-5fd497592930', 'CMT-FALLBACK')

    response = client.post('/matches/match-fallback/comments', headers=device_headers,
                           json={'id': 'fb-1', 'body': 'hi', 'author': 'Guest Fan'})
    assert response.status_code == 201
    assert response.get_json()['comment']['author'] == 'Guest Fan'


def test_tombstoned_comment_renders_deleted_author(app, client, device_headers):
    _make_match('match-tomb')
    MatchComment(uuid='tomb-1', match_uuid='match-tomb', body='was here',
                 author_name='[deleted]', author_tombstoned=True,
                 posted_at=datetime.utcnow()).save()

    listing = client.get('/matches/match-tomb/comments', headers=device_headers)
    comments = listing.get_json()['comments']
    assert len(comments) == 1
    assert comments[0]['author'] == '[deleted]'


def test_soft_deleted_comments_are_excluded(app, client, device_headers):
    _make_match('match-del')
    MatchComment(uuid='visible', match_uuid='match-del', body='keep',
                 posted_at=datetime.utcnow()).save()
    MatchComment(uuid='hidden', match_uuid='match-del', body='gone', deleted=True,
                 posted_at=datetime.utcnow()).save()

    listing = client.get('/matches/match-del/comments', headers=device_headers)
    ids = [comment['id'] for comment in listing.get_json()['comments']]
    assert ids == ['visible']


def test_team_features_gate_on_comments(app, client, device_key, membership):
    app.config['ENTITLEMENTS_ENFORCED'] = True
    _make_match('match-entitle', team_code='CMT-ENTITLE')
    device_headers = device_key('key-cmt-entitle', 'f1ff0371-be9e-544e-8b0d-4c43e70307a7')
    membership('f1ff0371-be9e-544e-8b0d-4c43e70307a7', 'CMT-ENTITLE')

    read_without = client.get('/matches/match-entitle/comments', headers=device_headers)
    assert read_without.status_code == 402
    assert read_without.get_json() == {'reason': 'team_subscription_required', 'paywall': 'team'}

    post_without = client.post('/matches/match-entitle/comments', headers=device_headers,
                               json={'id': 'e-1', 'body': 'hi'})
    assert post_without.status_code == 402

    grant_team_features('CMT-ENTITLE')
    assert client.get('/matches/match-entitle/comments',
                      headers=device_headers).status_code == 200
    post_with = client.post('/matches/match-entitle/comments', headers=device_headers,
                            json={'id': 'e-1', 'body': 'hi'})
    assert post_with.status_code == 201
