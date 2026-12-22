"""Acceptance tests for V2 §1 live telemetry (match_tracks/live.py)."""

from datetime import datetime, timedelta

from match_tracks.models import LiveStatus, MatchEvent, Player, Team
from tests.helpers import grant_team_features


def _live_body(**overrides):
    body = {
        'match_uuid': 'match-uuid-0001',
        'team_code': 'LIVE-A',
        'sequence': 1,
        'elapsed_s': 600.0,
        'heart_rate': 150.0,
        'distance_m': 1200.0,
        'current_speed': 4.5,
        'on_pitch': True,
        'us_goals': 1,
        'them_goals': 0,
        'x': 0.4,
        'y': 0.6,
    }
    body.update(overrides)
    return body


def test_accepted_post_is_204_and_appears_in_team_live(app, client, device_key, membership):
    team_code = 'LIVE-ACCEPT'
    device_headers = device_key('key-accept', '2d15abf3-bbc6-58d6-bee5-1849a3d43e11')
    membership('2d15abf3-bbc6-58d6-bee5-1849a3d43e11', team_code)

    response = client.post('/devices/2d15abf3-bbc6-58d6-bee5-1849a3d43e11/live', headers=device_headers,
                           json=_live_body(team_code=team_code))
    assert response.status_code == 204
    assert response.get_data() == b''

    listing = client.get(f'/teams/{team_code}/live', headers=device_headers)
    assert listing.status_code == 200
    players = listing.get_json()['players']
    assert len(players) == 1
    entry = players[0]
    assert set(entry) == {'member_id', 'player_name', 'updated_at', 'distance_m', 'on_pitch',
                          'stale', 'elapsed_s', 'us_goals', 'them_goals'}
    assert entry['member_id'] and isinstance(entry['member_id'], str)
    assert entry['distance_m'] == 1200.0
    assert entry['on_pitch'] is True
    assert entry['stale'] is False


def test_position_speed_and_unknown_fields_are_not_stored(app, client, device_key, membership):
    device_id = '2d15abf3-bbc6-58d6-bee5-1849a3d43e11'
    device_headers = device_key('key-drop', device_id)
    membership(device_id, 'LIVE-DROP')
    # A row from an older build still loads, and the next update clears it.
    LiveStatus(device_id=device_id, team_code='LIVE-DROP', match_uuid='older', sequence=9,
               heart_rate=150.0, current_speed=4.5, x=0.1, y=0.2).save()
    assert client.get('/teams/LIVE-DROP/live', headers=device_headers).status_code == 200

    event = {'id': 'live-drop-event', 'kind': 'goalMine', 'date': '2026-07-13T18:04:00Z',
             'note': 'header', 'source': 'watch', 'latitude': 39.33, 'location': [39.33, -82.1]}
    response = client.post(f'/devices/{device_id}/live', headers=device_headers,
                           json=_live_body(team_code='LIVE-DROP', new_events=[event],
                                           latest_points=[[39.33, -82.1]]))
    assert response.status_code == 204

    stored = LiveStatus.objects.as_pymongo().get(device_id=device_id)
    assert {key for key, value in stored.items() if value is not None} == {
        '_id', 'team_code', 'match_uuid', 'sequence', 'updated_at', 'elapsed_s', 'distance_m',
        'on_pitch', 'us_goals', 'them_goals'}
    assert '39.33' not in str(MatchEvent.objects.as_pymongo().get(event_uuid='live-drop-event'))


def test_sequence_replay_and_regression_are_stale_and_do_not_write(app, client, device_key,
                                                                   membership):
    team_code = 'LIVE-SEQ'
    device_headers = device_key('key-seq', '2796d4f0-d931-5d71-b450-68ce4745fa4e')
    membership('2796d4f0-d931-5d71-b450-68ce4745fa4e', team_code)

    first = client.post('/devices/2796d4f0-d931-5d71-b450-68ce4745fa4e/live', headers=device_headers,
                        json=_live_body(team_code=team_code, sequence=5, distance_m=100.0))
    assert first.status_code == 204

    replay = client.post('/devices/2796d4f0-d931-5d71-b450-68ce4745fa4e/live', headers=device_headers,
                         json=_live_body(team_code=team_code, sequence=5, distance_m=999.0))
    assert replay.status_code == 200
    assert replay.get_json() == {'stale': True}

    regression = client.post('/devices/2796d4f0-d931-5d71-b450-68ce4745fa4e/live', headers=device_headers,
                             json=_live_body(team_code=team_code, sequence=3, distance_m=888.0))
    assert regression.status_code == 200
    assert regression.get_json() == {'stale': True}

    stored = LiveStatus.objects(device_id='2796d4f0-d931-5d71-b450-68ce4745fa4e').first()
    assert stored.sequence == 5
    assert stored.distance_m == 100.0


def test_different_match_uuid_with_lower_sequence_overwrites(app, client, device_key,
                                                             membership):
    team_code = 'LIVE-NEWMATCH'
    device_headers = device_key('key-newmatch', '77d11b77-e678-528d-a233-b09a63ea4ed8')
    membership('77d11b77-e678-528d-a233-b09a63ea4ed8', team_code)

    first = client.post('/devices/77d11b77-e678-528d-a233-b09a63ea4ed8/live', headers=device_headers,
                        json=_live_body(team_code=team_code, match_uuid='match-a', sequence=5))
    assert first.status_code == 204

    second = client.post('/devices/77d11b77-e678-528d-a233-b09a63ea4ed8/live', headers=device_headers,
                         json=_live_body(team_code=team_code, match_uuid='match-b', sequence=1))
    assert second.status_code == 204

    stored = LiveStatus.objects(device_id='77d11b77-e678-528d-a233-b09a63ea4ed8').first()
    assert stored.match_uuid == 'match-b'
    assert stored.sequence == 1


def test_stale_flag_reflects_snapshot_age(app, client, device_headers, membership):
    team_code = 'LIVE-STALE'
    membership('11111111-1111-4111-8111-111111111111', team_code)
    membership('dev-old', team_code)
    membership('dev-fresh', team_code)
    old_when = datetime.utcnow() - timedelta(seconds=31)
    LiveStatus(device_id='dev-old', team_code=team_code, match_uuid='m-old',
               sequence=1, updated_at=old_when, distance_m=1).save()
    LiveStatus(device_id='dev-fresh', team_code=team_code, match_uuid='m-fresh',
               sequence=1, updated_at=datetime.utcnow(), distance_m=3).save()

    listing = client.get(f'/teams/{team_code}/live', headers=device_headers)
    assert listing.status_code == 200
    stale_by_distance = {entry['distance_m']: entry['stale']
                         for entry in listing.get_json()['players']}
    assert stale_by_distance == {1: True, 3: False}


def test_initials_only_player_name_is_rendered(app, client, device_headers, membership):
    team_code = 'LIVE-INITIALS'
    membership('11111111-1111-4111-8111-111111111111', team_code)
    membership('dev-initials', team_code)
    Player(device_id='dev-initials', name='Ben Lachman', initials_only=True,
           team_code=team_code).save()
    LiveStatus(device_id='dev-initials', team_code=team_code, match_uuid='m1',
               sequence=1, updated_at=datetime.utcnow()).save()

    listing = client.get(f'/teams/{team_code}/live', headers=device_headers)
    players = listing.get_json()['players']
    assert len(players) == 1
    assert players[0]['player_name'] == 'B. L.'


def test_consent_gated_player_is_excluded(app, client, device_headers, membership):
    team_code = 'LIVE-CONSENT'
    membership('11111111-1111-4111-8111-111111111111', team_code)
    membership('dev-noconsent', team_code)  # excluded for consent, not membership
    Team(code=team_code, requires_consent=True).save()
    Player(device_id='dev-noconsent', name='Kid Player', team_code=team_code).save()
    LiveStatus(device_id='dev-noconsent', team_code=team_code, match_uuid='m1',
               sequence=1, updated_at=datetime.utcnow()).save()

    listing = client.get(f'/teams/{team_code}/live', headers=device_headers)
    assert listing.status_code == 200
    assert listing.get_json()['players'] == []


def test_non_member_device_cannot_post_live(app, client, device_key):
    device_headers = device_key('key-outsider', 'e616bf6b-8b87-54e5-8ffb-31f737c052d9')
    response = client.post('/devices/e616bf6b-8b87-54e5-8ffb-31f737c052d9/live', headers=device_headers,
                           json=_live_body(team_code='LIVE-NOTMINE'))
    assert response.status_code == 403
    assert response.get_json() == {'reason': 'not_a_member'}


def test_device_cannot_post_for_a_different_device(app, client, device_key, membership):
    team_code = 'LIVE-WRONGDEV'
    device_headers = device_key('key-devx', 'dc9fabe2-b1e1-5ff0-9357-71cfa43c4ad8')
    membership('dc9fabe2-b1e1-5ff0-9357-71cfa43c4ad8', team_code)
    membership('f1625dba-28ac-54f5-9921-d0eff77f0b5d', team_code)

    response = client.post('/devices/f1625dba-28ac-54f5-9921-d0eff77f0b5d/live', headers=device_headers,
                           json=_live_body(team_code=team_code))
    assert response.status_code == 403


def test_live_needs_team_features_when_enforced(app, client, device_key, membership):
    app.config['ENTITLEMENTS_ENFORCED'] = True
    team_code = 'LIVE-ENTITLE'
    device_headers = device_key('key-entitle', '1b6f9e0d-c6df-539d-924f-a55a98ae8fa0')
    membership('1b6f9e0d-c6df-539d-924f-a55a98ae8fa0', team_code)

    without = client.post('/devices/1b6f9e0d-c6df-539d-924f-a55a98ae8fa0/live', headers=device_headers,
                          json=_live_body(team_code=team_code))
    assert without.status_code == 402
    assert without.get_json() == {'reason': 'team_subscription_required', 'paywall': 'team'}
    assert client.get(f'/teams/{team_code}/live', headers=device_headers).status_code == 402

    grant_team_features(team_code)
    with_features = client.post('/devices/1b6f9e0d-c6df-539d-924f-a55a98ae8fa0/live',
                                headers=device_headers, json=_live_body(team_code=team_code))
    assert with_features.status_code == 204
    assert client.get(f'/teams/{team_code}/live', headers=device_headers).status_code == 200


def test_live_rate_limit_returns_429(app, client, device_key, membership):
    app.config['RATE_LIMIT_LIVE_PER_MINUTE'] = 2
    team_code = 'LIVE-RATE'
    device_headers = device_key('key-rate', '465e5883-b967-56af-b47c-eb4201fc32c2')
    membership('465e5883-b967-56af-b47c-eb4201fc32c2', team_code)

    first = client.post('/devices/465e5883-b967-56af-b47c-eb4201fc32c2/live', headers=device_headers,
                        json=_live_body(team_code=team_code, sequence=1))
    second = client.post('/devices/465e5883-b967-56af-b47c-eb4201fc32c2/live', headers=device_headers,
                         json=_live_body(team_code=team_code, sequence=2))
    third = client.post('/devices/465e5883-b967-56af-b47c-eb4201fc32c2/live', headers=device_headers,
                        json=_live_body(team_code=team_code, sequence=3))

    assert first.status_code == 204
    assert second.status_code == 204
    assert third.status_code == 429
