"""Concurrency-safety of the session-ingest upserts.

The client's upload queue fires several POSTs for the same device at once, so
the shared-row upserts (Player by device_id, Team by code, Match by uuid) race:
two requests both see "no row", both insert, and the second hits the unique
index with a DuplicateKeyError -> 500. A real race needs real MongoDB
concurrency, which mongomock can't reproduce, so these tests force the
NotUniqueError deterministically (a concurrent winner inserts the row between
our fetch and our save) and assert each helper recovers instead of 500'ing.
"""

from mongoengine import NotUniqueError

from match_tracks import routes
from match_tracks.models import Player, Team, Match


def test_upsert_player_survives_concurrent_insert(app, monkeypatch):
    device_id = 'race-player-device'
    real_save = Player.save
    state = {'first': True}

    def flaky_save(self, *args, **kwargs):
        if state['first']:
            state['first'] = False
            real_save(Player(device_id=device_id, name='Winner'))  # concurrent winner
            raise NotUniqueError('dup device_id')
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(Player, 'save', flaky_save)
    routes._upsert_player(device_id, 'Loser', 'TEAM')  # must not raise
    monkeypatch.setattr(Player, 'save', real_save)

    rows = Player.objects(device_id=device_id)
    assert rows.count() == 1                 # no duplicate row
    assert rows.first().name == 'Loser'      # last-write-wins applied over the winner
    assert rows.first().team_code == 'TEAM'


def test_save_match_survives_concurrent_insert(app, monkeypatch):
    match_uuid = 'race-match-uuid'
    real_save = Match.save
    state = {'first': True}

    def flaky_save(self, *args, **kwargs):
        if state['first']:
            state['first'] = False
            real_save(Match(uuid=match_uuid, device_id='d', team_code='OLD'))
            raise NotUniqueError('dup uuid')
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(Match, 'save', flaky_save)
    routes._save_match_record(match_uuid, None,
                              {'device_id': 'd', 'team_code': 'NEW'})  # must not raise
    monkeypatch.setattr(Match, 'save', real_save)

    rows = Match.objects(uuid=match_uuid)
    assert rows.count() == 1
    assert rows.first().team_code == 'NEW'   # our values applied over the winner


def test_racing_upload_of_another_devices_match_uuid_is_rejected(client, monkeypatch):
    """Another device stores the same match uuid between this upload's ownership
    check and its write: the upload must not replace that row (a plain save()
    on an explicit primary key is an upsert) and reports the uuid as taken."""
    from mongoengine.queryset import QuerySet
    from tests.helpers import make_session_payload, new_uuid

    uploader, other_device = new_uuid(), new_uuid()
    original_first = QuerySet.first
    armed = [True]

    def racing_first(queryset):
        if armed[0] and queryset._document is Match and queryset._query.get('_id') == 'm-race':
            armed[0] = False
            Match(uuid='m-race', device_id=other_device, team_code='THEIRS').save(
                force_insert=True)
            return None
        return original_first(queryset)

    monkeypatch.setattr(QuerySet, 'first', racing_first)
    response = client.post(f'/devices/{uploader}/sessions/', headers={'X-Device-ID': uploader},
                           json={'sessions': [make_session_payload(
                               'm-race', '2026-07-14T02:00:00Z', [[1, 2]])]})

    assert response.status_code == 200
    stored = Match.objects(uuid='m-race').first()
    assert stored.device_id == other_device and stored.team_code == 'THEIRS'
    body = response.get_json()
    assert body['rejected_sessions'] == [{'uuid': 'm-race', 'reason': 'uuid_taken'}]
    assert body['added_sessions'] == []


def test_ingest_batch_with_shared_player_and_team_is_idempotent(client, admin_headers, membership):
    """Sequential sanity: many sessions for one device sharing a player/team
    upsert cleanly to a single Player/Team and one Match each."""
    from tests.helpers import (make_extended_session_payload, make_match_track,
                               new_uuid, register_device)
    device_uuid = register_device(client, admin_headers)
    membership(device_uuid, 'SHARED')
    for _ in range(5):
        payload = make_extended_session_payload(
            new_uuid(), '2026-07-14T02:00:00Z',
            make_match_track(44.10, -84.10, num_points=10),
            team_code='SHARED', player_name='Sharer')
        assert client.post(f'/devices/{device_uuid}/sessions/',
                           json={'sessions': [payload]},
                           headers=admin_headers).status_code == 200
    assert Player.objects(device_id=device_uuid).count() == 1
    assert Team.objects(code='SHARED').count() == 1
    assert Match.objects(device_id=device_uuid).count() == 5
