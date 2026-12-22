"""Acceptance tests for V3 captain-led teams (docs/BACKEND_UPGRADE_PROMPT_V3.md).

One test (at least) per bullet in the contract's "Acceptance tests" list, plus
the identity/secret, code-rotation and lineup/next mechanics. Identifiers are
prefixed ``v3-`` to avoid colliding with fixtures from other files sharing the
process.
"""

import json
from datetime import datetime, timedelta

from match_tracks.models import (DeviceSecret, DeviceTeamMembership, JoinRequest,
                                 MatchEvent, Player, Team, TeamLineup)
from match_tracks.memberships import TEAM_CODE_ALPHABET
from tests.helpers import (create_team, grant_team_features, make_extended_session_payload, make_match_track,
                           new_uuid)

VENUE_LAT, VENUE_LON = 40.0, -83.0


# --- helpers ---------------------------------------------------------------

def _secret_headers(client, device_key, key, device_uuid):
    """Device-scoped headers carrying a freshly issued X-Device-Secret."""
    headers = device_key(key, device_uuid)
    response = client.post(f'/devices/{device_uuid}/secret', headers=headers)
    assert response.status_code == 201, response.get_data(as_text=True)
    return {**headers, 'X-Device-Secret': response.get_json()['secret']}


def _join(client, headers, device_uuid, team_code):
    return client.post(f'/devices/{device_uuid}/teams',
                       json={'team_code': team_code}, headers=headers)


def _member_id(device_uuid, team_code):
    row = DeviceTeamMembership.objects(
        device_id=device_uuid.lower(), team_code=team_code).first()
    return row.member_id if row else None


def _upload(client, headers, device_uuid, team_code, player_name='P',
            stats=None, events=None, recorded_at='2026-07-13T09:00:00Z'):
    payload = make_extended_session_payload(
        new_uuid(), recorded_at, make_match_track(VENUE_LAT, VENUE_LON, num_points=6),
        team_code=team_code, player_name=player_name, duration_s=5400.0,
        stats=stats, events=events)
    return client.post(f'/devices/{device_uuid}/sessions/',
                       json={'sessions': [payload]}, headers=headers)


# --- §1 identity -----------------------------------------------------------

def test_device_secret_issued_once(client, device_key):
    headers = device_key('v3-sec-key', '48622759-c165-5624-a044-6dfe4272815c')
    first = client.post('/devices/48622759-c165-5624-a044-6dfe4272815c/secret', headers=headers)
    assert first.status_code == 201
    assert first.get_json()['secret']
    assert DeviceSecret.objects(device_id='48622759-c165-5624-a044-6dfe4272815c').count() == 1

    second = client.post('/devices/48622759-c165-5624-a044-6dfe4272815c/secret', headers=headers)
    assert second.status_code == 409


def test_write_requires_device_secret(client, bare_client, device_key):
    headers = device_key('v3-nosec-key', 'f007338e-6c7f-5198-899b-c22bc53413dc')
    code = create_team(client)
    _join(client, headers, 'f007338e-6c7f-5198-899b-c22bc53413dc', code)  # captain, no secret yet
    # PUT name without the X-Device-Secret header → 401.
    resp = bare_client.put(f'/teams/{code}', json={'name': 'X'}, headers=headers)
    assert resp.status_code == 401
    assert resp.get_json() == {'reason': 'device_auth_required'}

    # Wrong secret → 403.
    client.post('/devices/f007338e-6c7f-5198-899b-c22bc53413dc/secret', headers=headers)
    resp = client.put(f'/teams/{code}', json={'name': 'X'},
                      headers={**headers, 'X-Device-Secret': 'wrong'})
    assert resp.status_code == 403
    assert resp.get_json() == {'reason': 'device_secret_invalid'}


# --- Acceptance #1 ---------------------------------------------------------

def test_joined_without_uploads_can_read_and_is_a_member(client, device_key):
    captain = _secret_headers(client, device_key, 'v3-r1-cap-key', 'f80e4121-2a27-57fe-bbd8-b96c5a3cb788')
    member = _secret_headers(client, device_key, 'v3-r1-mem-key', '8c6a169c-53e4-5f10-a246-cf253fa875ff')
    code = create_team(client)
    assert _join(client, captain, 'f80e4121-2a27-57fe-bbd8-b96c5a3cb788', code).status_code == 201
    assert _join(client, member, '8c6a169c-53e4-5f10-a246-cf253fa875ff', code).status_code == 201

    # The watchless teammate reads every team view without being denied.
    assert client.get(f'/teams/{code}/stats', headers=member).status_code == 200
    assert client.get(f'/teams/{code}/events', headers=member).status_code == 200
    assert client.get(f'/teams/{code}/live', headers=member).status_code == 200
    formation = client.get(f'/teams/{code}/formation', headers=member)
    assert formation.status_code in (200, 404)  # not a membership denial
    if formation.status_code == 404:
        assert formation.get_json()['reason'] == 'insufficient_data'

    team_view = client.get(f'/teams/{code}', headers=member)
    assert team_view.status_code == 200
    member_ids = {m['member_id'] for m in team_view.get_json()['members']}
    assert _member_id('8c6a169c-53e4-5f10-a246-cf253fa875ff', code) in member_ids


# --- Acceptance #2 ---------------------------------------------------------

def test_first_joiner_is_captain_second_is_player_no_coach(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c2-key', 'aeeea393-a297-58b0-b378-11d857258c75')
    pl = _secret_headers(client, device_key, 'v3-p2-key', '241b976c-b893-5c04-8251-ba09d602cd28')
    code = create_team(client)
    assert _join(client, cap, 'aeeea393-a297-58b0-b378-11d857258c75', code).status_code == 201
    assert _join(client, pl, '241b976c-b893-5c04-8251-ba09d602cd28', code).status_code == 201

    view = client.get(f'/teams/{code}', headers=cap).get_json()
    roles = {m['member_id']: m['role'] for m in view['members']}
    assert roles[_member_id('aeeea393-a297-58b0-b378-11d857258c75', code)] == 'captain'
    assert roles[_member_id('241b976c-b893-5c04-8251-ba09d602cd28', code)] == 'player'
    assert sum(1 for role in roles.values() if role == 'captain') == 1
    assert 'coach' not in roles.values()  # no coach exists, and nothing 4xx'd


# --- Acceptance #3 ---------------------------------------------------------

def test_only_captain_may_rename_and_everyone_sees_it(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c3-key', 'e55b0cc0-81d1-565a-a560-38c34769d2ad')
    pl = _secret_headers(client, device_key, 'v3-p3-key', '23decf83-f792-5ca5-b1ac-a2b230c73397')
    code = create_team(client)
    _join(client, cap, 'e55b0cc0-81d1-565a-a560-38c34769d2ad', code)
    _join(client, pl, '23decf83-f792-5ca5-b1ac-a2b230c73397', code)

    forbidden = client.put(f'/teams/{code}', json={'name': 'Hijack'}, headers=pl)
    assert forbidden.status_code == 403
    assert forbidden.get_json() == {'reason': 'not_captain'}

    renamed = client.put(f'/teams/{code}', json={'name': 'Red Dragons'}, headers=cap)
    assert renamed.status_code == 200

    assert client.get(f'/teams/{code}', headers=pl).get_json()['name'] == 'Red Dragons'


def test_invalid_team_name_rejected(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-nm-key', '324a94fa-14c8-5901-a249-02bf220a9a6b')
    code = create_team(client)
    _join(client, cap, '324a94fa-14c8-5901-a249-02bf220a9a6b', code)
    for bad in ('', 'x' * 61, 'two\nlines'):
        resp = client.put(f'/teams/{code}', json={'name': bad}, headers=cap)
        assert resp.status_code == 400
        assert resp.get_json() == {'reason': 'invalid_name'}


# --- Acceptance #4 ---------------------------------------------------------

def test_removed_member_blocked_until_restored(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c4-key', '9cd8d68c-a9fb-5f2e-97a8-5661f9af2deb')
    victim = _secret_headers(client, device_key, 'v3-v4-key', 'd4e1bedc-fd2b-5ca2-8019-9a502013718a')
    code = create_team(client)
    _join(client, cap, '9cd8d68c-a9fb-5f2e-97a8-5661f9af2deb', code)
    _join(client, victim, 'd4e1bedc-fd2b-5ca2-8019-9a502013718a', code)
    victim_member_id = _member_id('d4e1bedc-fd2b-5ca2-8019-9a502013718a', code)

    removed = client.delete(f'/teams/{code}/members/{victim_member_id}', headers=cap)
    assert removed.status_code == 204

    # Reads are refused with reason "removed".
    read = client.get(f'/teams/{code}', headers=victim)
    assert read.status_code == 403
    assert read.get_json() == {'reason': 'removed'}
    assert client.get(f'/teams/{code}/stats', headers=victim).status_code == 403

    # Uploads tagging the team are stored untagged.
    upload = _upload(client, victim, 'd4e1bedc-fd2b-5ca2-8019-9a502013718a', code)
    assert upload.status_code == 200
    assert len(upload.get_json()['untagged_sessions']) == 1

    # Rejoining the same code is refused with reason "removed".
    rejoin = _join(client, victim, 'd4e1bedc-fd2b-5ca2-8019-9a502013718a', code)
    assert rejoin.status_code == 403
    assert rejoin.get_json() == {'reason': 'removed'}

    # Restore → everything works again.
    restored = client.post(f'/teams/{code}/members/{victim_member_id}/restore', headers=cap)
    assert restored.status_code == 204
    assert client.get(f'/teams/{code}', headers=victim).status_code == 200
    assert _upload(client, victim, 'd4e1bedc-fd2b-5ca2-8019-9a502013718a', code).status_code == 200


def test_removed_members_matches_leave_the_totals(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c4b-key', '03ac0b63-f865-52c4-ab81-7183c8cd25bd')
    member = _secret_headers(client, device_key, 'v3-m4b-key', '9358c445-3310-5d24-a55a-7ea9c7f360c6')
    code = create_team(client)
    _join(client, cap, '03ac0b63-f865-52c4-ab81-7183c8cd25bd', code)
    _join(client, member, '9358c445-3310-5d24-a55a-7ea9c7f360c6', code)
    _upload(client, member, '9358c445-3310-5d24-a55a-7ea9c7f360c6', code, player_name='Mover')

    before = client.get(f'/teams/{code}/stats', headers=cap).get_json()['players']
    assert any(p['player_name'] == 'Mover' for p in before)

    client.delete(f'/teams/{code}/members/{_member_id("9358c445-3310-5d24-a55a-7ea9c7f360c6", code)}', headers=cap)
    after = client.get(f'/teams/{code}/stats', headers=cap).get_json()['players']
    assert not any(p['player_name'] == 'Mover' for p in after)


def test_restore_racing_the_captains_leave_elects_a_captain(client, device_key, monkeypatch):
    """The captain passes restore's role check, then leaves before the restore
    lands: the restored member, now the only one, must be captain at once."""
    from match_tracks import memberships
    cap_id, member_id_device = '5d0c3a52-7f0e-4c1e-9a43-0c7f3c1d2b10', '6e1d4b63-8a1f-4d2f-8b54-1d8a4d2e3c21'
    cap = _secret_headers(client, device_key, 'v3-c4c-key', cap_id)
    member = _secret_headers(client, device_key, 'v3-m4c-key', member_id_device)
    code = create_team(client)
    _join(client, cap, cap_id, code)
    _join(client, member, member_id_device, code)
    member_member_id = _member_id(member_id_device, code)
    assert client.delete(f'/teams/{code}/members/{member_member_id}', headers=cap).status_code == 204

    original_require_captain = memberships.require_captain

    def captain_leaves_after_the_check(team_code):
        denial = original_require_captain(team_code)
        DeviceTeamMembership.objects(device_id=cap_id, team_code=team_code).delete()
        return denial

    monkeypatch.setattr(memberships, 'require_captain', captain_leaves_after_the_check)
    restored = client.post(f'/teams/{code}/members/{member_member_id}/restore', headers=cap)
    assert restored.status_code == 204
    assert DeviceTeamMembership.objects(
        device_id=member_id_device, team_code=code).first().role == 'captain'


# --- Acceptance #5 ---------------------------------------------------------

def test_captain_deletion_promotes_longest_standing_member(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c5-key', 'bfb63aac-0a22-5f4f-bcf6-917ba12acc04')
    second = _secret_headers(client, device_key, 'v3-s5-key', '343fa58a-2c00-59e2-a205-c201b242a998')
    third = _secret_headers(client, device_key, 'v3-t5-key', 'beb95d74-6da9-597f-9d83-d6f669e838c9')
    code = create_team(client)
    _join(client, cap, 'bfb63aac-0a22-5f4f-bcf6-917ba12acc04', code)
    _join(client, second, '343fa58a-2c00-59e2-a205-c201b242a998', code)
    _join(client, third, 'beb95d74-6da9-597f-9d83-d6f669e838c9', code)

    # Pin a deterministic joined_at order: second is older than third.
    DeviceTeamMembership.objects(device_id='343fa58a-2c00-59e2-a205-c201b242a998', team_code=code).update(
        set__joined_at=datetime(2026, 1, 1))
    DeviceTeamMembership.objects(device_id='beb95d74-6da9-597f-9d83-d6f669e838c9', team_code=code).update(
        set__joined_at=datetime(2026, 2, 1))

    deleted = client.delete('/devices/bfb63aac-0a22-5f4f-bcf6-917ba12acc04', headers=cap)
    assert deleted.status_code == 202

    # The longest-standing remaining member (second) is now captain.
    assert DeviceTeamMembership.objects(
        device_id='343fa58a-2c00-59e2-a205-c201b242a998', team_code=code).first().role == 'captain'
    assert DeviceTeamMembership.objects(device_id='bfb63aac-0a22-5f4f-bcf6-917ba12acc04', team_code=code).first() is None


# --- Acceptance #6 ---------------------------------------------------------

def test_live_and_annotation_need_team_features(app, client, device_key):
    app.config['ENTITLEMENTS_ENFORCED'] = True
    member = _secret_headers(client, device_key, 'v3-e6-key', '286515a2-dfaa-55dc-9c31-9df65d6105c3')
    code = create_team(client)
    _join(client, member, '286515a2-dfaa-55dc-9c31-9df65d6105c3', code)

    live_body = {'team_code': code, 'match_uuid': 'v3m6', 'sequence': 1}
    assert client.post('/devices/286515a2-dfaa-55dc-9c31-9df65d6105c3/live', headers=member,
                       json=live_body).status_code == 402
    grant = grant_team_features(code)
    live = client.post('/devices/286515a2-dfaa-55dc-9c31-9df65d6105c3/live', headers=member,
                       json=live_body)
    assert live.status_code == 204
    grant.delete()

    MatchEvent(event_uuid='v3-ev6', match_uuid='v3m6', team_code=code,
               device_id='286515a2-dfaa-55dc-9c31-9df65d6105c3', kind='goalMine', date=datetime.utcnow(),
               provisional=False).save()
    annotation = client.post('/matches/v3m6/events/v3-ev6/annotation',
                             json={'label': 'great run'}, headers=member)
    assert annotation.status_code == 402
    assert annotation.get_json() == {'reason': 'team_subscription_required', 'paywall': 'team'}


# --- Acceptance #7 ---------------------------------------------------------

def test_no_private_fields_about_other_players(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-c7-key', '2a38d3a6-1582-5c9a-a6e8-96ecb4d2270e')
    other = _secret_headers(client, device_key, 'v3-o7-key', '6689c2a4-aa9d-5cd9-a7a4-22d3b19160af')
    code = 'v3-privacy-team'
    _join(client, cap, '2a38d3a6-1582-5c9a-a6e8-96ecb4d2270e', code)
    _join(client, other, '6689c2a4-aa9d-5cd9-a7a4-22d3b19160af', code)

    stats = make_extended_session_payload(
        new_uuid(), '2026-07-13T09:00:00Z',
        make_match_track(VENUE_LAT, VENUE_LON, num_points=6),
        team_code=code, player_name='Other',
        duration_s=5400.0,
        stats={'total_distance_m': 9000.0, 'time_on_pitch_s': 5000.0,
               'sprint_count': 12, 'avg_hr': 165.0, 'workrate_score': 7.0},
        events=[{'uuid': new_uuid(), 'kind': 'goalMine', 'date': '2026-07-13T09:20:00Z'}])
    assert client.post('/devices/6689c2a4-aa9d-5cd9-a7a4-22d3b19160af/sessions/',
                       json={'sessions': [stats]}, headers=other).status_code == 200
    client.post('/devices/6689c2a4-aa9d-5cd9-a7a4-22d3b19160af/live', headers=other,
                json={'team_code': code, 'match_uuid': 'v3m7', 'sequence': 1,
                      'heart_rate': 170.0, 'distance_m': 1000.0, 'x': 0.5, 'y': 0.5})

    for path in (f'/teams/{code}/stats', f'/teams/{code}/live', f'/teams/{code}/events',
                 f'/teams/{code}/matches', f'/teams/{code}'):
        blob = json.dumps(client.get(path, headers=cap).get_json())
        assert '6689c2a4-aa9d-5cd9-a7a4-22d3b19160af' not in blob, f'device id leaked in {path}'
        assert 'heart_rate' not in blob, f'heart_rate leaked in {path}'
        assert 'avg_hr' not in blob, f'avg_hr leaked in {path}'
        assert 'avg_workrate_score' not in blob, f'workrate leaked in {path}'
        assert 'coordinates' not in blob, f'route leaked in {path}'
        assert '"track"' not in blob, f'track leaked in {path}'


# --- Acceptance #8 ---------------------------------------------------------

def test_initials_only_enforced_everywhere(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-i8-key', '88c5669a-1d24-53d4-9b33-69dcd83caa27')
    code = create_team(client)
    _join(client, cap, '88c5669a-1d24-53d4-9b33-69dcd83caa27', code)
    Player.objects(device_id='88c5669a-1d24-53d4-9b33-69dcd83caa27').update_one(
        set__name='Ben Lachman', set__initials_only=True, upsert=True)
    _upload(client, cap, '88c5669a-1d24-53d4-9b33-69dcd83caa27', code, player_name='Ben Lachman')
    client.post('/devices/88c5669a-1d24-53d4-9b33-69dcd83caa27/live', headers=cap,
                json={'team_code': code, 'match_uuid': 'v3m8', 'sequence': 1})
    # updated_by on the lineup must also be initials-only.
    client.put(f'/teams/{code}/lineup', headers=cap,
               json={'name': '4-3-3', 'slots': [{'member_id': _member_id('88c5669a-1d24-53d4-9b33-69dcd83caa27', code),
                                                 'x': 0.5, 'y': 0.1}]})

    members = client.get(f'/teams/{code}', headers=cap).get_json()['members']
    assert members[0]['player_name'] == 'B. L.'
    stats = client.get(f'/teams/{code}/stats', headers=cap).get_json()['players']
    assert stats[0]['player_name'] == 'B. L.'
    live = client.get(f'/teams/{code}/live', headers=cap).get_json()['players']
    assert live[0]['player_name'] == 'B. L.'
    lineup = client.get(f'/teams/{code}/lineup', headers=cap).get_json()
    assert lineup['updated_by'] == 'B. L.'


def test_requires_consent_holds_joins_pending_and_hides_members(client, device_key):
    code = create_team(client, requires_consent=True)

    cap = _secret_headers(client, device_key, 'v3-cc-key', '42b4ca09-8315-5c46-8333-b09d4976a176')
    kid = _secret_headers(client, device_key, 'v3-kid-key', '0ebf78cf-179d-5661-9544-0408cfe4eb2f')
    # First join becomes captain directly; later joins are pending.
    assert _join(client, cap, '42b4ca09-8315-5c46-8333-b09d4976a176', code).status_code == 201
    pending = _join(client, kid, '0ebf78cf-179d-5661-9544-0408cfe4eb2f', code)
    assert pending.status_code == 202
    assert pending.get_json()['pending'] is True
    assert DeviceTeamMembership.objects(device_id='0ebf78cf-179d-5661-9544-0408cfe4eb2f', team_code=code).first() is None
    assert JoinRequest.objects(team_code=code, device_id='0ebf78cf-179d-5661-9544-0408cfe4eb2f').count() == 1

    # The pending device is not yet a member.
    members = client.get(f'/teams/{code}', headers=cap).get_json()['members']
    assert all(m['member_id'] != _member_id('0ebf78cf-179d-5661-9544-0408cfe4eb2f', code) for m in members)

    # Captain sees and accepts the request.
    reqs = client.get(f'/teams/{code}/requests', headers=cap).get_json()['requests']
    assert len(reqs) == 1
    accept = client.post(f'/teams/{code}/requests/{reqs[0]["member_id"]}',
                         json={'accept': True}, headers=cap)
    assert accept.status_code == 204
    assert DeviceTeamMembership.objects(
        device_id='0ebf78cf-179d-5661-9544-0408cfe4eb2f', team_code=code, removed_at=None).first() is not None


def test_consent_gated_member_hidden_from_members_for_others(client, device_key, membership):
    code = 'v3-consent-hide'
    Team(code=code, requires_consent=True).save()
    # Two accepted members, one without acknowledged consent.
    DeviceTeamMembership(device_id='v3-ch-a', team_code=code, member_id='mid-a',
                         role='captain').save()
    DeviceTeamMembership(device_id='v3-ch-b', team_code=code, member_id='mid-b').save()
    Player(device_id='v3-ch-a', name='Adult', consent_acknowledged_at=datetime.utcnow()).save()
    Player(device_id='v3-ch-b', name='Kid').save()  # no consent

    viewer_device = '9d0a5b1e-2c3f-4a6b-8c7d-0e1f2a3b4c5d'
    membership(viewer_device, code)
    view = client.get(f'/teams/{code}',
                      headers=device_key('v3-ch-viewer-key', viewer_device)).get_json()
    member_ids = {m['member_id'] for m in view['members']}
    assert 'mid-a' in member_ids
    assert 'mid-b' not in member_ids  # hidden until consent acknowledged


# --- Acceptance #9 ---------------------------------------------------------

def test_lineup_if_match_conflict_returns_412(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-l9-key', '44373e11-2dd6-5c3f-9786-5f0960cdf80a')
    code = create_team(client)
    _join(client, cap, '44373e11-2dd6-5c3f-9786-5f0960cdf80a', code)
    mid = _member_id('44373e11-2dd6-5c3f-9786-5f0960cdf80a', code)

    created = client.put(f'/teams/{code}/lineup', headers=cap,
                         json={'name': '4-4-2', 'slots': [{'member_id': mid, 'x': 0.5, 'y': 0.1}]})
    assert created.status_code == 204
    base = client.get(f'/teams/{code}/lineup', headers=cap).get_json()['updated_at']

    first = client.put(f'/teams/{code}/lineup', headers={**cap, 'If-Match': base},
                       json={'name': '4-3-3', 'slots': [{'name': 'Pat', 'x': 0.8, 'y': 0.5}]})
    assert first.status_code == 204

    second = client.put(f'/teams/{code}/lineup', headers={**cap, 'If-Match': base},
                        json={'name': '3-5-2', 'slots': [{'name': 'Sam', 'x': 0.2, 'y': 0.2}]})
    assert second.status_code == 412


def test_lineup_validation(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-lv-key', 'e76396fd-f5ee-5f63-b289-792429155027')
    code = create_team(client)
    _join(client, cap, 'e76396fd-f5ee-5f63-b289-792429155027', code)
    mid = _member_id('e76396fd-f5ee-5f63-b289-792429155027', code)

    # both member_id and name set → invalid.
    bad_both = client.put(f'/teams/{code}/lineup', headers=cap,
                          json={'slots': [{'member_id': mid, 'name': 'Pat', 'x': 0.1, 'y': 0.1}]})
    assert bad_both.status_code == 400
    # x out of range → invalid.
    bad_coord = client.put(f'/teams/{code}/lineup', headers=cap,
                           json={'slots': [{'name': 'Pat', 'x': 1.5, 'y': 0.1}]})
    assert bad_coord.status_code == 400
    # > 11 slots → invalid.
    too_many = client.put(f'/teams/{code}/lineup', headers=cap,
                          json={'slots': [{'name': f'P{i}', 'x': 0.1, 'y': 0.1} for i in range(12)]})
    assert too_many.status_code == 400


def test_coach_can_write_lineup_player_cannot(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-lc-cap-key', '8a167bf1-c1f8-53c6-a968-a13ddb09db85')
    coach = _secret_headers(client, device_key, 'v3-lc-coach-key', '6788e35d-9848-529d-92b2-02308e149940')
    player = _secret_headers(client, device_key, 'v3-lc-pl-key', '8d85ede8-f3e4-5313-9904-370c37079ea5')
    code = create_team(client)
    _join(client, cap, '8a167bf1-c1f8-53c6-a968-a13ddb09db85', code)
    _join(client, coach, '6788e35d-9848-529d-92b2-02308e149940', code)
    _join(client, player, '8d85ede8-f3e4-5313-9904-370c37079ea5', code)

    # Only the captain grants coach (members may only step themselves down).
    coach_mid = _member_id('6788e35d-9848-529d-92b2-02308e149940', code)
    assert client.put(f'/teams/{code}/members/{coach_mid}/role',
                      json={'role': 'coach'}, headers=coach).status_code == 403
    assert client.put(f'/teams/{code}/members/{coach_mid}/role',
                      json={'role': 'coach'}, headers=cap).status_code == 204

    assert client.put(f'/teams/{code}/lineup', headers=coach,
                      json={'slots': [{'name': 'Pat', 'x': 0.5, 'y': 0.5}]}).status_code == 204
    denied = client.put(f'/teams/{code}/lineup', headers=player,
                        json={'slots': [{'name': 'Pat', 'x': 0.5, 'y': 0.5}]})
    assert denied.status_code == 403


# --- Acceptance #10 --------------------------------------------------------

def test_replays_are_idempotent(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-r10-key', '7a5b9bc8-2429-54ce-99e4-0b116369f5a3')
    code = create_team(client)
    assert _join(client, cap, '7a5b9bc8-2429-54ce-99e4-0b116369f5a3', code).status_code == 201
    assert _join(client, cap, '7a5b9bc8-2429-54ce-99e4-0b116369f5a3', code).status_code == 200  # rejoin no-op

    mid = _member_id('7a5b9bc8-2429-54ce-99e4-0b116369f5a3', code)
    body = {'name': '4-4-2', 'slots': [{'member_id': mid, 'x': 0.5, 'y': 0.1}]}
    assert client.put(f'/teams/{code}/lineup', json=body, headers=cap).status_code == 204
    assert client.put(f'/teams/{code}/lineup', json=body, headers=cap).status_code == 204
    assert TeamLineup.objects(team_code=code).count() == 1

    assert client.delete(f'/devices/7a5b9bc8-2429-54ce-99e4-0b116369f5a3/teams/{code}', headers=cap).status_code == 204
    assert client.delete(f'/devices/7a5b9bc8-2429-54ce-99e4-0b116369f5a3/teams/{code}', headers=cap).status_code == 204


# --- §3 code rotation ------------------------------------------------------

def test_code_rotation_grace_and_join_refusal(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-rot-key', 'fa8d639f-6dd0-5c20-9f7b-47d5aac0e888')
    old_code = create_team(client)
    _join(client, cap, 'fa8d639f-6dd0-5c20-9f7b-47d5aac0e888', old_code)

    rotated = client.post(f'/teams/{old_code}/code', headers=cap)
    assert rotated.status_code == 200
    new_code = rotated.get_json()['code']
    assert new_code and new_code != old_code
    assert len(new_code) == 8 and set(new_code) <= set(TEAM_CODE_ALPHABET)

    # Existing members keep reading under both codes during the grace.
    assert client.get(f'/teams/{new_code}', headers=cap).status_code == 200
    assert client.get(f'/teams/{old_code}', headers=cap).status_code == 200

    # New joins under the old code are refused at once.
    newcomer = device_key('v3-rot-new-key', '465be4a5-c135-59ba-8da3-9b189525cac1')
    # A second rotation tells the canonical code (old_code) from the previous one.
    newest_code = client.post(f'/teams/{old_code}/code', headers=cap).get_json()['code']
    unknown = _join(client, newcomer, '465be4a5-c135-59ba-8da3-9b189525cac1', 'NOSUCHCODE')
    assert (unknown.status_code, unknown.get_json()) == (404, {'reason': 'team_not_found'})
    for dead_code in (old_code, old_code.lower(), new_code):
        refused = _join(client, newcomer, '465be4a5-c135-59ba-8da3-9b189525cac1', dead_code)
        assert (refused.status_code, refused.data) == (unknown.status_code, unknown.data)
    assert client.get(f'/teams/{old_code}', headers=newcomer).status_code == 403
    # New joins under the current code succeed.
    assert _join(client, newcomer, '465be4a5-c135-59ba-8da3-9b189525cac1',
                 newest_code).status_code == 201


def test_role_self_and_captain_only_matrix(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-rm-cap-key', '53ba0556-f0fd-58a9-b09b-d820fc87cff8')
    player = _secret_headers(client, device_key, 'v3-rm-pl-key', 'dbdc624d-1fcf-5759-b743-ce7a859440a1')
    code = create_team(client)
    _join(client, cap, '53ba0556-f0fd-58a9-b09b-d820fc87cff8', code)
    _join(client, player, 'dbdc624d-1fcf-5759-b743-ce7a859440a1', code)
    cap_mid = _member_id('53ba0556-f0fd-58a9-b09b-d820fc87cff8', code)
    player_mid = _member_id('dbdc624d-1fcf-5759-b743-ce7a859440a1', code)

    # A player cannot set another member's role.
    assert client.put(f'/teams/{code}/members/{cap_mid}/role',
                      json={'role': 'coach'}, headers=player).status_code == 403
    # Setting role to captain is refused — use handover.
    assert client.put(f'/teams/{code}/members/{player_mid}/role',
                      json={'role': 'captain'}, headers=cap).status_code == 400
    # Captain hands over; old captain becomes a player.
    assert client.post(f'/teams/{code}/captain',
                       json={'member_id': player_mid}, headers=cap).status_code == 204
    assert DeviceTeamMembership.objects(
        device_id='dbdc624d-1fcf-5759-b743-ce7a859440a1', team_code=code).first().role == 'captain'
    assert DeviceTeamMembership.objects(
        device_id='53ba0556-f0fd-58a9-b09b-d820fc87cff8', team_code=code).first().role == 'player'


# --- §4 next + §5 matches --------------------------------------------------

def test_next_round_trip_and_expiry(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-next-key', '3090d1ed-2fed-5985-8218-0a67dfb503e9')
    code = create_team(client)
    _join(client, cap, '3090d1ed-2fed-5985-8218-0a67dfb503e9', code)

    assert client.get(f'/teams/{code}/next', headers=cap).status_code == 404

    future = (datetime.utcnow() + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    put = client.put(f'/teams/{code}/next', headers=cap,
                     json={'kickoff': future, 'title': 'Rovers FC, home',
                           'place': 'Demo Park', 'in': [{'name': 'Pat'}]})
    assert put.status_code == 204
    got = client.get(f'/teams/{code}/next', headers=cap).get_json()
    assert got['title'] == 'Rovers FC, home'
    assert got['in'] == [{'name': 'Pat'}]

    # A kickoff more than 12h in the past is cleared (404).
    past = (datetime.utcnow() - timedelta(hours=13)).strftime('%Y-%m-%dT%H:%M:%SZ')
    client.put(f'/teams/{code}/next', headers={**cap, 'If-Match': got['updated_at']},
               json={'kickoff': past, 'title': 'Old'})
    assert client.get(f'/teams/{code}/next', headers=cap).status_code == 404


def test_team_matches_group_by_two_hour_window(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-mm-cap-key', 'e5feb78a-a9c7-56d7-b3b9-34497f77054c')
    other = _secret_headers(client, device_key, 'v3-mm-o-key', 'be5d45d8-1c23-589f-9b08-3fe23b11485d')
    code = create_team(client)
    _join(client, cap, 'e5feb78a-a9c7-56d7-b3b9-34497f77054c', code)
    _join(client, other, 'be5d45d8-1c23-589f-9b08-3fe23b11485d', code)

    # Two uploads within 2h → one grouped match; a third a day later → separate.
    _upload(client, cap, 'e5feb78a-a9c7-56d7-b3b9-34497f77054c', code, player_name='Cap',
            recorded_at='2026-07-13T09:00:00Z',
            stats={'total_distance_m': 9000.0, 'time_on_pitch_s': 5280.0, 'sprint_count': 14},
            events=[{'uuid': new_uuid(), 'kind': 'goalMine', 'date': '2026-07-13T09:20:00Z'}])
    _upload(client, other, 'be5d45d8-1c23-589f-9b08-3fe23b11485d', code, player_name='Other',
            recorded_at='2026-07-13T09:30:00Z',
            stats={'total_distance_m': 8000.0, 'time_on_pitch_s': 5000.0, 'sprint_count': 9})
    _upload(client, cap, 'e5feb78a-a9c7-56d7-b3b9-34497f77054c', code, player_name='Cap',
            recorded_at='2026-07-14T09:00:00Z',
            stats={'total_distance_m': 7000.0, 'time_on_pitch_s': 4800.0, 'sprint_count': 8})

    matches = client.get(f'/teams/{code}/matches', headers=cap).get_json()['matches']
    assert len(matches) == 2  # newest first
    assert matches[0]['kickoff'].startswith('2026-07-14')
    grouped = matches[1]
    assert grouped['kickoff'].startswith('2026-07-13')
    assert len(grouped['players']) == 2
    cap_row = next(p for p in grouped['players'] if p['player_name'] == 'Cap')
    assert cap_row['goals'] == 1
    assert cap_row['minutes'] == 88
    # member_id is exposed, device id is not.
    assert cap_row['member_id'] == _member_id('e5feb78a-a9c7-56d7-b3b9-34497f77054c', code)


def test_team_matches_null_not_zero_for_unknown_stats(client, device_key):
    cap = _secret_headers(client, device_key, 'v3-mn-key', 'd9ba817a-e7e3-5b01-a58d-8c0fd595c1e4')
    code = create_team(client)
    _join(client, cap, 'd9ba817a-e7e3-5b01-a58d-8c0fd595c1e4', code)
    # Upload with no stats and no events → unknown fields are null, not 0.
    _upload(client, cap, 'd9ba817a-e7e3-5b01-a58d-8c0fd595c1e4', code, player_name='Cap')
    players = client.get(f'/teams/{code}/matches', headers=cap).get_json()['matches'][0]['players']
    row = players[0]
    assert row['distance_m'] is None
    assert row['sprints'] is None
    assert row['goals'] is None


# --- §6 invites ------------------------------------------------------------

def test_join_page_and_aasa(client):
    page = client.get('/join/ABC123?team=Red%20Dragons')
    assert page.status_code == 200
    assert 'text/html' in page.content_type
    text = page.get_data(as_text=True)
    assert 'ABC123' in text
    assert 'Red Dragons' in text

    aasa = client.get('/.well-known/apple-app-site-association')
    assert aasa.status_code == 200
    assert 'application/json' in aasa.content_type
    body = aasa.get_json()
    assert body['applinks']['details'][0]['components'] == [{'/': '/join/*'}]
    assert body['applinks']['details'][0]['appIDs'][0].endswith('com.nicemohawk.MatchTracker')


def test_join_rate_limit_per_device(app, client, device_key):
    app.config['JOIN_RATE_LIMIT_PER_DEVICE_PER_HOUR'] = 3
    headers = device_key('v3-rl-key', 'b73b9af9-836a-523b-8d57-19fddd603f04')
    codes = [create_team(client) for _ in range(4)]
    statuses = [_join(client, headers, 'b73b9af9-836a-523b-8d57-19fddd603f04', code).status_code for code in codes]
    assert statuses[:3] == [201, 201, 201]
    assert statuses[3] == 429
