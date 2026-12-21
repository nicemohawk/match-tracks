"""Request-abuse limits: body size, payload caps, device-id validation,
trusted-proxy handling and rate-limiter bucket eviction."""

import time
import uuid

from conftest import STANDARD_DEVICE_ID
from helpers import make_extended_session_payload, make_session_payload

RECORDED_AT = '2026-07-13T18:04:00Z'


def _headers(admin_headers, device_secret_headers):
    return {**admin_headers, **device_secret_headers()}


def _post_sessions(client, headers, sessions):
    return client.post(f'/devices/{STANDARD_DEVICE_ID}/sessions/',
                       json={'sessions': sessions}, headers=headers)


# --- body size ---------------------------------------------------------------

def test_oversized_body_is_rejected_with_413(app, monkeypatch, client, admin_headers, device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_UPLOAD_CONTENT_LENGTH', 1024)
    response = client.post(f'/devices/{STANDARD_DEVICE_ID}/sessions/',
                           data=b'x' * 2048, content_type='application/json',
                           headers=_headers(admin_headers, device_secret_headers))
    assert response.status_code == 413


def test_only_upload_routes_get_the_larger_body_cap(app, monkeypatch, client, admin_headers,
                                                     device_secret_headers):
    """S14-1: the upload cap covers session and field uploads only; every
    other route, including unauthenticated ones, keeps the global cap."""
    monkeypatch.setitem(app.config, 'MAX_CONTENT_LENGTH', 1024)
    monkeypatch.setitem(app.config, 'MAX_UPLOAD_CONTENT_LENGTH', 64 * 1024)
    headers = _headers(admin_headers, device_secret_headers)
    track = [[1.0, 1.0]] * 200
    session = make_session_payload(str(uuid.uuid4()), RECORDED_AT, track)
    assert _post_sessions(client, headers, [session]).status_code == 200
    field = make_session_payload(str(uuid.uuid4()), RECORDED_AT, track)
    assert client.post(f'/devices/{STANDARD_DEVICE_ID}/fields/', json={'fields': [field]},
                       headers=headers).status_code == 200

    oversized_body = b'{"padding": "' + b'x' * 2048 + b'"}'
    for path, request_headers in ((f'/devices/{STANDARD_DEVICE_ID}/reports', headers),
                                  ('/appstore/notifications', {})):
        response = client.post(path, data=oversized_body, content_type='application/json',
                               headers=request_headers)
        assert response.status_code == 413, path


# --- payload caps ------------------------------------------------------------

def test_too_many_track_points_rejected(app, monkeypatch, client, admin_headers, device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_TRACK_POINTS', 3)
    headers = _headers(admin_headers, device_secret_headers)
    ok = make_session_payload(str(uuid.uuid4()), RECORDED_AT, [[1.0, 1.0]] * 3)
    assert _post_sessions(client, headers, [ok]).status_code == 200
    too_many = make_session_payload(str(uuid.uuid4()), RECORDED_AT, [[1.0, 1.0]] * 4)
    response = _post_sessions(client, headers, [too_many])
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'too_many_track_points'


def test_too_many_track_points_rejected_on_field_upload(app, monkeypatch, client, admin_headers,
                                                       device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_TRACK_POINTS', 2)
    response = client.post(
        f'/devices/{STANDARD_DEVICE_ID}/fields/',
        json={'fields': [{'uuid': str(uuid.uuid4()), 'recorded_at': RECORDED_AT,
                          'track': {'coordinates': [[1.0, 1.0]] * 3}}]},
        headers=_headers(admin_headers, device_secret_headers))
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'too_many_track_points'


def test_too_many_events_in_session_upload_rejected(app, monkeypatch, client, admin_headers,
                                                    device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_EVENTS_PER_REQUEST', 2)
    events = [{'id': str(uuid.uuid4()), 'kind': 'goalFor', 'date': RECORDED_AT}
              for _ in range(3)]
    session = make_extended_session_payload(
        str(uuid.uuid4()), RECORDED_AT, [[1.0, 1.0]], events=events)
    response = _post_sessions(client, _headers(admin_headers, device_secret_headers), [session])
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'too_many_events'


def test_too_many_new_events_on_live_post_rejected(app, monkeypatch, client, device_key, membership):
    monkeypatch.setitem(app.config, 'MAX_EVENTS_PER_REQUEST', 2)
    device_headers = device_key('key-limits-live', STANDARD_DEVICE_ID)
    membership(STANDARD_DEVICE_ID, 'LIMITS-LIVE')
    new_events = [{'id': str(uuid.uuid4()), 'kind': 'shot', 'date': RECORDED_AT}
                  for _ in range(3)]
    response = client.post(f'/devices/{STANDARD_DEVICE_ID}/live', headers=device_headers,
                           json={'team_code': 'LIMITS-LIVE', 'match_uuid': str(uuid.uuid4()),
                                 'sequence': 1, 'new_events': new_events})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'too_many_events'


def test_over_long_event_note_rejected(app, monkeypatch, client, admin_headers, device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_STRING_LENGTH', 40)
    session = make_extended_session_payload(
        str(uuid.uuid4()), RECORDED_AT, [[1.0, 1.0]],
        events=[{'id': str(uuid.uuid4()), 'kind': 'goalFor', 'note': 'n' * 41}])
    response = _post_sessions(client, _headers(admin_headers, device_secret_headers), [session])
    assert response.status_code == 400
    body = response.get_json()
    assert body['reason'] == 'string_too_long'
    assert body['field'] == 'note'


def test_over_long_session_player_name_rejected(app, monkeypatch, client, admin_headers,
                                                device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_STRING_LENGTH', 40)
    session = make_extended_session_payload(
        str(uuid.uuid4()), RECORDED_AT, [[1.0, 1.0]], player_name='p' * 41)
    response = _post_sessions(client, _headers(admin_headers, device_secret_headers), [session])
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'string_too_long', 'field': 'player_name'}


def test_over_long_device_player_name_rejected(app, monkeypatch, client, admin_headers,
                                                             device_secret_headers):
    monkeypatch.setitem(app.config, 'MAX_STRING_LENGTH', 40)
    headers = _headers(admin_headers, device_secret_headers)
    response = client.put(f'/devices/{STANDARD_DEVICE_ID}/player', headers=headers,
                          json={'player_name': 'p' * 41})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'string_too_long'


def test_over_long_team_name_on_create_rejected(app, monkeypatch, client, device_headers):
    monkeypatch.setitem(app.config, 'MAX_STRING_LENGTH', 40)
    response = client.post('/teams', headers=device_headers,
                           json={'code': 'LIMITS-TEAM', 'name': 'n' * 41})
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'string_too_long', 'field': 'name'}


# --- device id validation ----------------------------------------------------

def test_non_uuid_device_id_in_path_is_400(client, admin_headers):
    response = client.get('/devices/not-a-uuid/matches', headers=admin_headers)
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_device_id'


def test_non_uuid_device_id_on_delete_route_is_400(client, admin_headers):
    response = client.delete('/devices/not-a-uuid', headers=admin_headers)
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_device_id'


def test_non_uuid_x_device_id_header_is_400(client, admin_headers):
    response = client.get('/fields/nearby?lat=1&lon=1',
                          headers={**admin_headers, 'X-Device-ID': 'nope'})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_device_id'


def test_uppercase_uuid_device_id_is_accepted(client, admin_headers, device_secret_headers):
    response = client.get(f'/devices/{STANDARD_DEVICE_ID.upper()}/matches',
                          headers=_headers(admin_headers, device_secret_headers))
    assert response.status_code == 200


# --- proxy trust ---------------------------------------------------------------

def test_trusted_proxy_count_selects_forwarded_client_ip(app):
    from werkzeug.middleware.proxy_fix import ProxyFix

    seen = {}

    def capture(environ, start_response):
        seen['remote_addr'] = environ['REMOTE_ADDR']
        start_response('200 OK', [])
        return [b'']

    wrapped = ProxyFix(capture, x_for=1, x_proto=1, x_host=1)
    wrapped({'REMOTE_ADDR': '10.0.0.1', 'HTTP_X_FORWARDED_FOR': '1.2.3.4',
             'wsgi.url_scheme': 'http', 'SERVER_NAME': 'x', 'SERVER_PORT': '80'},
            lambda *args: None)
    assert seen['remote_addr'] == '1.2.3.4'
    assert app.config['TRUSTED_PROXY_COUNT'] == 0  # default trusts nothing


# --- rate-limiter bucket eviction ----------------------------------------------

def test_idle_buckets_evicted_and_active_survive(app, monkeypatch):
    from match_tracks import rate_limit

    rate_limit.reset_rate_limiter()
    now = time.monotonic()
    with app.app_context():
        idle = rate_limit._TokenBucket(10)
        idle.last_refill = now - rate_limit.BUCKET_IDLE_SECONDS - 5
        active = rate_limit._TokenBucket(10)
        active.last_refill = now - 1
        drained_but_old = rate_limit._TokenBucket(10)
        drained_but_old.tokens = 0
        drained_but_old.last_refill = now - rate_limit.BUCKET_IDLE_SECONDS - 5
        rate_limit._buckets[('read', 'idle')] = idle
        rate_limit._buckets[('read', 'active')] = active
        # Idle past the threshold, but at 0.5/min it has refilled only ~5 of 10 tokens.
        monkeypatch.setitem(app.config, 'RATE_LIMIT_READ_PER_MINUTE', 0.5)
        rate_limit._buckets[('read', 'drained')] = drained_but_old
        with rate_limit._lock:
            rate_limit._evict_buckets(50000, now=now)
    assert ('read', 'idle') not in rate_limit._buckets
    assert ('read', 'active') in rate_limit._buckets
    assert ('read', 'drained') in rate_limit._buckets
    rate_limit.reset_rate_limiter()


def test_hard_cap_evicts_least_recently_used(app):
    from match_tracks import rate_limit

    rate_limit.reset_rate_limiter()
    now = time.monotonic()
    with app.app_context():
        for index in range(5):
            bucket = rate_limit._TokenBucket(10)
            bucket.last_refill = now - (5 - index)  # index 4 is most recent
            rate_limit._buckets[('read', f'ip-{index}')] = bucket
        with rate_limit._lock:
            rate_limit._evict_buckets(2, now=now)
    assert sorted(rate_limit._buckets) == [('read', 'ip-3'), ('read', 'ip-4')]
    rate_limit.reset_rate_limiter()


def test_first_sweep_runs_even_right_after_boot(app):
    # time.monotonic() counts from boot, so on a freshly started host it can be
    # under the sweep interval; the first sweep must not be skipped then.
    from match_tracks import rate_limit

    rate_limit.reset_rate_limiter()
    with app.app_context():
        idle = rate_limit._TokenBucket(10)
        idle.last_refill = -rate_limit.BUCKET_IDLE_SECONDS - 5
        rate_limit._buckets[('read', 'idle')] = idle
        with rate_limit._lock:
            rate_limit._evict_buckets(50000, now=1.0)
    assert ('read', 'idle') not in rate_limit._buckets
    rate_limit.reset_rate_limiter()
