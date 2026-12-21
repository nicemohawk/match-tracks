"""Acceptance tests for V2 §11 — the team event timeline (match_tracks/events.py).

Covers the live-log ingest on /devices/<id>/live (new_events), the unified
GET /teams/<code>/events feed (dedup, ordering, initials, since_hours,
membership), the coach annotation endpoint, and reconciliation of uploaded
session events over provisional live-log copies (coach_label preserved).
"""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import DeviceTeamMembership, MatchEvent, Player
from tests.helpers import grant_team_features


def _iso_z(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _recent(minutes_ago=1):
    return _iso_z(datetime.utcnow() - timedelta(minutes=minutes_ago))


def _event(event_id, kind, date, note=None, source=None):
    event = {'id': event_id, 'kind': kind, 'date': date}
    if note is not None:
        event['note'] = note
    if source is not None:
        event['source'] = source
    return event


def _set_role(device_id, team_code, role):
    """Give an existing member a role (annotation is coach or captain only)."""
    DeviceTeamMembership.objects(device_id=device_id, team_code=team_code).update(set__role=role)


def _live_body(team_code, match_uuid='match-evt-1', sequence=1, new_events=None):
    body = {'match_uuid': match_uuid, 'team_code': team_code, 'sequence': sequence,
            'elapsed_s': 60.0, 'distance_m': 100.0, 'on_pitch': True}
    if new_events is not None:
        body['new_events'] = new_events
    return body


def test_live_new_events_surface_in_team_timeline_oldest_first(client, device_key, membership):
    team = 'EVT-TIMELINE'
    headers = device_key('k-evt1', '2d5ae311-a27a-5a52-8bc9-8207c6cb762e')
    membership('2d5ae311-a27a-5a52-8bc9-8207c6cb762e', team)
    Player(device_id='2d5ae311-a27a-5a52-8bc9-8207c6cb762e', name='Ben L').save()

    resp = client.post('/devices/2d5ae311-a27a-5a52-8bc9-8207c6cb762e/live', headers=headers, json=_live_body(
        team, new_events=[
            _event('e-late', 'flag', _recent(1)),
            _event('e-early', 'goalMine', _recent(5), note='top corner', source='manual'),
        ]))
    assert resp.status_code == 204

    feed = client.get(f'/teams/{team}/events', headers=headers).get_json()['events']
    assert [e['id'] for e in feed] == ['e-early', 'e-late']  # ascending by date
    early = feed[0]
    assert early['player_name'] == 'Ben L'
    assert early['kind'] == 'goalMine'
    assert early['match_uuid'] == 'match-evt-1'
    assert early['note'] == 'top corner'
    assert early['source'] == 'manual'
    assert early['date'].endswith('Z')
    assert 'coach_label' not in early  # no annotation yet


def test_live_resend_updates_event_latest_wins(client, device_key, membership):
    team = 'EVT-MUT'
    headers = device_key('k-evt2', '1f1e88e0-3e83-5368-87f7-1ddd3d4546e5')
    membership('1f1e88e0-3e83-5368-87f7-1ddd3d4546e5', team)

    # Streamed as goalFor; the watch then corrects it to goalMine ("who scored?")
    # and re-sends with the SAME id + a newer sequence. Latest wins (upsert).
    client.post('/devices/1f1e88e0-3e83-5368-87f7-1ddd3d4546e5/live', headers=headers, json=_live_body(
        team, sequence=1, new_events=[_event('e-mut', 'goalFor', _recent(2), note='first')]))
    client.post('/devices/1f1e88e0-3e83-5368-87f7-1ddd3d4546e5/live', headers=headers, json=_live_body(
        team, sequence=2, new_events=[_event('e-mut', 'goalMine', _recent(1), note='SECOND')]))

    assert MatchEvent.objects(event_uuid='e-mut').count() == 1  # no duplicate
    feed = client.get(f'/teams/{team}/events', headers=headers).get_json()['events']
    assert len(feed) == 1
    assert feed[0]['kind'] == 'goalMine'   # corrected kind wins
    assert feed[0]['note'] == 'SECOND'


def test_stale_live_post_does_not_append_new_events(client, device_key, membership):
    team = 'EVT-STALE'
    headers = device_key('k-evt3', '1fd50a2c-fd03-53de-8265-13c8d0ed5658')
    membership('1fd50a2c-fd03-53de-8265-13c8d0ed5658', team)

    client.post('/devices/1fd50a2c-fd03-53de-8265-13c8d0ed5658/live', headers=headers,
                json=_live_body(team, sequence=5, new_events=[_event('e-ok', 'flag', _recent(1))]))
    # A stale (older-sequence) POST for the same match is rejected; its events must not append.
    stale = client.post('/devices/1fd50a2c-fd03-53de-8265-13c8d0ed5658/live', headers=headers,
                        json=_live_body(team, sequence=2,
                                        new_events=[_event('e-stale', 'flag', _recent(1))]))
    assert stale.status_code == 200
    assert stale.get_json() == {'stale': True}
    assert MatchEvent.objects(event_uuid='e-stale').first() is None
    feed = client.get(f'/teams/{team}/events', headers=headers).get_json()['events']
    assert [e['id'] for e in feed] == ['e-ok']


def test_timeline_respects_initials_only_and_since_hours(client, device_key, membership):
    team = 'EVT-PRIV'
    headers = device_key('k-evt4', '65cf5bf9-6fed-570f-8dc4-778f5d7a32ee')
    membership('65cf5bf9-6fed-570f-8dc4-778f5d7a32ee', team)
    Player(device_id='65cf5bf9-6fed-570f-8dc4-778f5d7a32ee', name='Ben Lachman', initials_only=True).save()

    client.post('/devices/65cf5bf9-6fed-570f-8dc4-778f5d7a32ee/live', headers=headers, json=_live_body(
        team, new_events=[
            _event('e-inwindow', 'flag', _recent(30)),
            _event('e-old', 'flag', _iso_z(datetime.utcnow() - timedelta(hours=10))),
        ]))

    feed = client.get(f'/teams/{team}/events?since_hours=6', headers=headers).get_json()['events']
    assert [e['id'] for e in feed] == ['e-inwindow']  # 10h-old event outside the window
    assert feed[0]['player_name'] == 'B. L.'  # initials_only applied

    wide = client.get(f'/teams/{team}/events?since_hours=24', headers=headers).get_json()['events']
    assert {e['id'] for e in wide} == {'e-inwindow', 'e-old'}


def test_timeline_requires_membership(client, device_key, membership):
    team = 'EVT-MEMBER'
    owner = device_key('k-evt5', 'ed3528e7-58d3-53b7-9a7b-79df69922ef2')
    membership('ed3528e7-58d3-53b7-9a7b-79df69922ef2', team)
    client.post('/devices/ed3528e7-58d3-53b7-9a7b-79df69922ef2/live', headers=owner,
                json=_live_body(team, new_events=[_event('e-m', 'flag', _recent(1))]))

    outsider = device_key('k-evt5x', '988556ff-0e69-5929-8817-a5f7aefd7f2a')  # not a member of EVT-MEMBER
    resp = client.get(f'/teams/{team}/events', headers=outsider)
    assert resp.status_code == 403


def test_annotation_sets_coach_label_separate_from_note_idempotent_and_clearable(
        client, device_key, membership):
    team = 'EVT-ANNO'
    headers = device_key('k-evt6', 'd51a6ee0-463d-541c-ad0d-bc8f61d7fe87')
    membership('d51a6ee0-463d-541c-ad0d-bc8f61d7fe87', team)
    _set_role('d51a6ee0-463d-541c-ad0d-bc8f61d7fe87', team, 'coach')
    client.post('/devices/d51a6ee0-463d-541c-ad0d-bc8f61d7fe87/live', headers=headers, json=_live_body(
        team, new_events=[_event('e-anno', 'goalMine', _recent(1), note='player note')]))

    # Set a coach label — the player's note is untouched.
    r1 = client.post('/matches/match-evt-1/events/e-anno/annotation', headers=headers,
                     json={'label': 'great finish'})
    assert r1.status_code == 204
    event = client.get(f'/teams/{team}/events', headers=headers).get_json()['events'][0]
    assert event['coach_label'] == 'great finish'
    assert event['note'] == 'player note'

    # Idempotent overwrite.
    client.post('/matches/match-evt-1/events/e-anno/annotation', headers=headers,
                json={'label': 'clinical'})
    event = client.get(f'/teams/{team}/events', headers=headers).get_json()['events'][0]
    assert event['coach_label'] == 'clinical'

    # Empty label clears it.
    client.post('/matches/match-evt-1/events/e-anno/annotation', headers=headers,
                json={'label': ''})
    event = client.get(f'/teams/{team}/events', headers=headers).get_json()['events'][0]
    assert 'coach_label' not in event
    assert event['note'] == 'player note'


def test_annotation_resolves_by_event_id_regardless_of_match_uuid(client, device_key, membership):
    team = 'EVT-404'
    headers = device_key('k-evt7', 'f75e4c56-e553-5475-bcd3-1564ec0e3ccb')
    membership('f75e4c56-e553-5475-bcd3-1564ec0e3ccb', team)
    _set_role('f75e4c56-e553-5475-bcd3-1564ec0e3ccb', team, 'coach')
    client.post('/devices/f75e4c56-e553-5475-bcd3-1564ec0e3ccb/live', headers=headers,
                json=_live_body(team, new_events=[_event('e-known', 'flag', _recent(1))]))

    # A DIFFERENT match uuid in the path still resolves the event by its id -> 204
    # (the live match_uuid is unreliable, so annotation keys by event id alone).
    ok = client.post('/matches/some-other-live-uuid/events/e-known/annotation',
                     headers=headers, json={'label': 'x'})
    assert ok.status_code == 204
    # A truly unknown event id -> 404.
    unknown = client.post('/matches/match-evt-1/events/does-not-exist/annotation',
                          headers=headers, json={'label': 'x'})
    assert unknown.status_code == 404


def test_annotation_requires_membership_and_team_features(client, app, device_key, membership):
    team = 'EVT-ENT'
    author = device_key('k-evt8', '08217b37-5086-5818-92a1-169ebf0f470a')
    membership('08217b37-5086-5818-92a1-169ebf0f470a', team)
    client.post('/devices/08217b37-5086-5818-92a1-169ebf0f470a/live', headers=author,
                json=_live_body(team, new_events=[_event('e-ent', 'flag', _recent(1))]))

    # Non-member of the event's team -> 403.
    outsider = device_key('k-evt8x', 'c38daf38-a11c-5626-a1d2-6084d36e2277')
    assert client.post('/matches/match-evt-1/events/e-ent/annotation', headers=outsider,
                       json={'label': 'x'}).status_code == 403

    # Member, but the team has no active Team subscription, with enforcement on -> 402.
    app.config['ENTITLEMENTS_ENFORCED'] = True
    try:
        coach = device_key('k-evt8c', '98cbe763-2d86-5c5d-a4fd-2739a00c19d1')
        membership('98cbe763-2d86-5c5d-a4fd-2739a00c19d1', team)
        _set_role('98cbe763-2d86-5c5d-a4fd-2739a00c19d1', team, 'coach')
        assert client.post('/matches/match-evt-1/events/e-ent/annotation', headers=coach,
                           json={'label': 'x'}).status_code == 402

        grant_team_features(team)
        assert client.post('/matches/match-evt-1/events/e-ent/annotation', headers=coach,
                           json={'label': 'now allowed'}).status_code == 204
    finally:
        app.config['ENTITLEMENTS_ENFORCED'] = False


def test_session_upload_reconciles_across_unreliable_live_match_uuid(client, device_key, membership):
    team = 'EVT-RECON'
    headers = device_key('k-evt9', 'b47135f7-f36f-5140-8860-5a5fb538edb3')
    membership('b47135f7-f36f-5140-8860-5a5fb538edb3', team)
    _set_role('b47135f7-f36f-5140-8860-5a5fb538edb3', team, 'coach')

    # Live: provisional event under the per-launch live match id (NOT the session uuid).
    client.post('/devices/b47135f7-f36f-5140-8860-5a5fb538edb3/live', headers=headers, json=_live_body(
        team, match_uuid='live-launch-xyz',
        new_events=[_event('e-recon', 'goalMine', _recent(3), note='rough note', source='automatic')]))
    # Coach annotates it via the live match id (the only id the client has mid-match).
    assert client.post('/matches/live-launch-xyz/events/e-recon/annotation', headers=headers,
                       json={'label': 'keep me'}).status_code == 204

    # Upload the finished match under the REAL session uuid, editing note + source.
    upload = client.post('/devices/b47135f7-f36f-5140-8860-5a5fb538edb3/sessions', headers=headers, json={'sessions': [{
        'uuid': 'm-real', 'recorded_at': _recent(4), 'duration_s': 600.0, 'team_code': team,
        'player_name': 'Ben L', 'track': {'coordinates': [[1, 2]]},
        'events': [_event('e-recon', 'goalMine', _recent(3), note='edited note', source='manual')],
    }]})
    assert upload.status_code == 200

    assert MatchEvent.objects(event_uuid='e-recon').count() == 1  # no duplicate
    row = MatchEvent.objects(event_uuid='e-recon').first()
    assert row.provisional is False                 # reconciled
    assert row.match_uuid == 'm-real'               # now the real session uuid
    event = client.get(f'/teams/{team}/events', headers=headers).get_json()['events'][0]
    assert event['note'] == 'edited note'           # uploaded copy wins
    assert event['source'] == 'manual'
    assert event['coach_label'] == 'keep me'        # survived reconciliation across the uuid change
    assert event['player_name'] == 'Ben L'


def test_session_upload_drops_undone_live_only_events(client, device_key, membership):
    team = 'EVT-UNDO'
    headers = device_key('k-evt10', 'a4c4e613-f346-547d-bc37-0750cfa7aadb')
    membership('a4c4e613-f346-547d-bc37-0750cfa7aadb', team)

    # Three live events: two in this match's window, one from much earlier (another match).
    client.post('/devices/a4c4e613-f346-547d-bc37-0750cfa7aadb/live', headers=headers, json=_live_body(
        team, match_uuid='live-launch-2', new_events=[
            _event('e-keep', 'goalMine', _recent(5)),
            _event('e-undone', 'flag', _recent(4)),
            _event('e-other', 'flag', _iso_z(datetime.utcnow() - timedelta(minutes=120))),
        ]))

    # The player undid e-undone; the authoritative upload omits it.
    upload = client.post('/devices/a4c4e613-f346-547d-bc37-0750cfa7aadb/sessions', headers=headers, json={'sessions': [{
        'uuid': 'm-undo', 'recorded_at': _recent(6), 'duration_s': 600.0, 'team_code': team,
        'track': {'coordinates': [[1, 2]]},
        'events': [_event('e-keep', 'goalMine', _recent(5))],
    }]})
    assert upload.status_code == 200

    ids = {e['id'] for e in client.get(f'/teams/{team}/events', headers=headers).get_json()['events']}
    assert 'e-keep' in ids                              # kept + reconciled
    assert 'e-undone' not in ids                        # dropped — undone, absent from upload
    assert MatchEvent.objects(event_uuid='e-undone').first() is None
    assert 'e-other' in ids                             # outside the window, untouched


def test_events_feed_is_free_but_details_gated_by_team_features(
        client, app, device_key, membership):
    from match_tracks.models import DeviceBlock
    team = 'EVT-GATE'
    reader_id, author_id, blocked_id = (
        'a1111111-0000-4000-8000-000000000001', 'a1111111-0000-4000-8000-000000000002',
        'a1111111-0000-4000-8000-000000000003')
    reader = device_key('k-gate-r', reader_id)
    author = device_key('k-gate-a', author_id)
    blocked = device_key('k-gate-b', blocked_id)
    for device_id in (reader_id, author_id, blocked_id):
        membership(device_id, team)
    client.post(f'/devices/{author_id}/live', headers=author, json=_live_body(
        team, new_events=[_event('e-gate', 'goalMine', _recent(2), note='top corner'),
                          _event('e-hidden', 'flag', _recent(3), note='hide me')]))
    client.post(f'/devices/{blocked_id}/live', headers=blocked, json=_live_body(
        team, match_uuid='m-b', new_events=[_event('e-blocked', 'flag', _recent(1))]))
    row = MatchEvent.objects(event_uuid='e-gate').first()
    row.coach_label = 'good finish'
    row.save()
    MatchEvent.objects(event_uuid='e-hidden').update(set__hidden_at=datetime.utcnow())
    DeviceBlock(blocker_device_id=reader_id, blocked_member_id='x',
                blocked_device_id=blocked_id, team_code=team).save()

    app.config['ENTITLEMENTS_ENFORCED'] = True
    try:
        response = client.get(f'/teams/{team}/events', headers=reader)
        assert response.status_code == 200
        feed = response.get_json()['events']
        assert [event['id'] for event in feed] == ['e-gate']  # hidden + blocked still filtered
        assert 'note' not in feed[0] and 'coach_label' not in feed[0]
        assert feed[0]['kind'] == 'goalMine'

        outsider = device_key('k-gate-o', 'a1111111-0000-4000-8000-000000000009')
        assert client.get(f'/teams/{team}/events', headers=outsider).status_code == 403

        grant_team_features(team)
        feed = client.get(f'/teams/{team}/events', headers=reader).get_json()['events']
        assert feed[0]['note'] == 'top corner' and feed[0]['coach_label'] == 'good finish'
    finally:
        app.config['ENTITLEMENTS_ENFORCED'] = False


OWNER_ID = 'b2222222-0000-4000-8000-000000000001'
TEAMMATE_ID = 'b2222222-0000-4000-8000-000000000002'


def _owner_and_teammate(client, device_key, membership, team):
    """Two members of ``team``; the owner has posted live event ``e-mine``."""
    owner = device_key('k-own-o', OWNER_ID)
    teammate = device_key('k-own-t', TEAMMATE_ID)
    membership(OWNER_ID, team)
    membership(TEAMMATE_ID, team)
    client.post(f'/devices/{OWNER_ID}/live', headers=owner, json=_live_body(
        team, match_uuid='m-owner', new_events=[
            _event('e-mine', 'goalMine', _recent(2), note='mine')]))
    return owner, teammate


def _assert_still_owned(team):
    row = MatchEvent.objects(event_uuid='e-mine').first()
    assert row.device_id == OWNER_ID
    assert (row.team_code, row.match_uuid) == (team, 'm-owner')
    assert (row.kind, row.note) == ('goalMine', 'mine')


def test_live_resend_of_teammates_event_id_is_rejected(client, device_key, membership):
    team = 'EVT-OWN-LIVE'
    _, teammate = _owner_and_teammate(client, device_key, membership, team)

    response = client.post(f'/devices/{TEAMMATE_ID}/live', headers=teammate, json=_live_body(
        team, match_uuid='m-hijack', new_events=[
            _event('e-mine', 'ownGoal', _recent(1), note='hijacked'),
            _event('e-theirs', 'flag', _recent(1))]))

    assert response.status_code == 200
    assert response.get_json() == {
        'rejected_events': [{'id': 'e-mine', 'reason': 'uuid_taken'}]}
    _assert_still_owned(team)
    assert MatchEvent.objects(event_uuid='e-theirs').first().device_id == TEAMMATE_ID


def test_session_upload_of_teammates_event_id_is_rejected(client, device_key, membership):
    team = 'EVT-OWN-UPLOAD'
    _, teammate = _owner_and_teammate(client, device_key, membership, team)

    response = client.post(f'/devices/{TEAMMATE_ID}/sessions', headers=teammate, json={'sessions': [{
        'uuid': 'm-teammate', 'recorded_at': _recent(4), 'duration_s': 600.0, 'team_code': team,
        'track': {'coordinates': [[1, 2]]},
        'events': [_event('e-mine', 'ownGoal', _recent(2), note='hijacked'),
                   _event('e-theirs', 'flag', _recent(1))],
    }]})

    assert response.status_code == 200
    assert response.get_json()['rejected_events'] == [{'id': 'e-mine', 'reason': 'uuid_taken'}]
    _assert_still_owned(team)
    assert MatchEvent.objects(event_uuid='e-mine').first().provisional is True
    assert MatchEvent.objects(event_uuid='e-theirs').first().device_id == TEAMMATE_ID


def test_own_event_resend_and_upload_still_update(client, device_key, membership):
    team = 'EVT-OWN-SELF'
    owner, _ = _owner_and_teammate(client, device_key, membership, team)

    resend = client.post(f'/devices/{OWNER_ID}/live', headers=owner, json=_live_body(
        team, match_uuid='m-owner', sequence=2,
        new_events=[_event('e-mine', 'goalFor', _recent(2), note='corrected')]))
    assert resend.status_code == 204
    assert MatchEvent.objects(event_uuid='e-mine').first().kind == 'goalFor'

    upload = client.post(f'/devices/{OWNER_ID}/sessions', headers=owner, json={'sessions': [{
        'uuid': 'm-owner-final', 'recorded_at': _recent(4), 'duration_s': 600.0,
        'team_code': team, 'track': {'coordinates': [[1, 2]]},
        'events': [_event('e-mine', 'goalMine', _recent(2), note='final')],
    }]})
    assert upload.get_json()['rejected_events'] == []
    row = MatchEvent.objects(event_uuid='e-mine').first()
    assert (row.note, row.provisional, row.match_uuid) == ('final', False, 'm-owner-final')


def _race_first_lookup(monkeypatch, team, stale_teammate_row=False):
    """Make the next lookup of ``e-mine`` race the owner's write: the owner's
    row is inserted just after the read, which returns None (a lost insert
    race) or, with ``stale_teammate_row``, a stale copy owned by the teammate."""
    from mongoengine.queryset import QuerySet
    original_first = QuerySet.first
    armed = [True]

    def racing_first(queryset):
        if (armed[0] and queryset._document is MatchEvent
                and queryset._query.get('_id') == 'e-mine'):
            armed[0] = False
            MatchEvent(event_uuid='e-mine', device_id=OWNER_ID, match_uuid='m-owner',
                       team_code=team, kind='goalMine', note='mine',
                       coach_label='keep').save(force_insert=True)
            if stale_teammate_row:
                return MatchEvent(event_uuid='e-mine', device_id=TEAMMATE_ID,
                                  match_uuid='m-stale', team_code=team)
            return None
        return original_first(queryset)

    monkeypatch.setattr(QuerySet, 'first', racing_first)


def _teammate_upload_of_e_mine(client, headers, team):
    return client.post(f'/devices/{TEAMMATE_ID}/sessions', headers=headers, json={'sessions': [{
        'uuid': 'm-race', 'recorded_at': _recent(4), 'duration_s': 600.0, 'team_code': team,
        'track': {'coordinates': [[1, 2]]},
        'events': [_event('e-mine', 'ownGoal', _recent(2), note='hijacked')]}]})


@pytest.mark.parametrize('stale_teammate_row', [False, True])
@pytest.mark.parametrize('path', ['live', 'upload'])
def test_racing_write_of_my_event_id_is_rejected(
        client, device_key, membership, monkeypatch, path, stale_teammate_row):
    team = 'EVT-OWN-RACE'
    device_key('k-own-o', OWNER_ID)
    teammate = device_key('k-own-t', TEAMMATE_ID)
    membership(OWNER_ID, team)
    membership(TEAMMATE_ID, team)
    _race_first_lookup(monkeypatch, team, stale_teammate_row)

    if path == 'live':
        response = client.post(f'/devices/{TEAMMATE_ID}/live', headers=teammate, json=_live_body(
            team, match_uuid='m-race',
            new_events=[_event('e-mine', 'ownGoal', _recent(1), note='hijacked')]))
        rejected = (response.get_json() or {}).get('rejected_events', [])  # 204: none
    else:
        rejected = _teammate_upload_of_e_mine(client, teammate, team).get_json()['rejected_events']

    assert rejected == [{'id': 'e-mine', 'reason': 'uuid_taken'}]
    _assert_still_owned(team)
    assert MatchEvent.objects(event_uuid='e-mine').first().coach_label == 'keep'


def test_only_a_coach_or_the_captain_may_annotate_my_event(client, device_key, membership):
    team = 'EVT-OWN-ANNO'
    owner, teammate = _owner_and_teammate(client, device_key, membership, team)

    # A plain member may not label a teammate's event (nor their own).
    for player in (teammate, owner):
        response = client.post('/matches/m-owner/events/e-mine/annotation', headers=player,
                               json={'label': 'mine now'})
        assert response.status_code == 403
        assert response.get_json() == {'reason': 'not_allowed'}
    assert MatchEvent.objects(event_uuid='e-mine').first().coach_label is None

    _set_role(TEAMMATE_ID, team, 'coach')
    response = client.post('/matches/m-owner/events/e-mine/annotation', headers=teammate,
                           json={'label': 'great finish'})
    assert response.status_code == 204
    assert MatchEvent.objects(event_uuid='e-mine').first().coach_label == 'great finish'

    _set_role(TEAMMATE_ID, team, 'player')
    _set_role(OWNER_ID, team, 'captain')
    response = client.post('/matches/m-owner/events/e-mine/annotation', headers=owner,
                           json={'label': 'captain says'})
    assert response.status_code == 204
    assert MatchEvent.objects(event_uuid='e-mine').first().coach_label == 'captain says'
    _assert_still_owned(team)  # the player's own note is untouched throughout
