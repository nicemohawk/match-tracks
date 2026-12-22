"""An erasure stopped after any write can be sent again, and leaves nothing behind.

The checks count the real collection writes, so a step added to the erasure is
covered without changing them. ``tests/integration/test_erasure_interruption.py``
runs them against a real MongoDB.
"""

import os
from contextlib import contextmanager
from datetime import datetime, timedelta

import mongoengine
import mongomock.collection
import pytest

from match_tracks.models import (AuditLog, CommunityField, ContentReport, Device, DeviceBlock,
                                 DeviceSecret, DeviceTeamMembership, Entitlement,
                                 IdempotencyRecord, JoinDecline, JoinRequest, LiveStatus, Match,
                                 MatchComment, MatchEvent, Player, SeedRequest, Team, TeamLineup,
                                 TeamNext)
from tests.conftest import ensure_device_secret
from tests.helpers import make_field_outline

DEVICE, TEAMMATE, STRANGER = (f'{digit * 8}-0000-4000-8000-000000000000' for digit in 'abc')
MEMBER, OTHER_MEMBER, TEAMMATE_MEMBER = 'member-one', 'member-two', 'member-three'
PRIVATE_FIELD = 'f1111111-0000-4000-8000-000000000000'
PLAYER_NAME = 'Robin Erasable'
WHEN = datetime(2026, 10, 1)
WRITES = ('insert_one', 'insert_many', 'replace_one', 'update_one', 'update_many', 'delete_one',
          'delete_many', 'find_one_and_delete', 'find_one_and_replace', 'find_one_and_update')


class Stopped(Exception):
    """The process died here."""


@contextmanager
def around_writes(monkeypatch, collection_class, before=None, after=None):
    """Call ``before(n)`` / ``after(n)`` around the n-th write; writes they make don't count."""
    state = {'count': 0, 'busy': False}

    def counted(original):
        def write(*args, **kwargs):
            if state['busy']:
                return original(*args, **kwargs)
            state['count'] += 1
            number, state['busy'] = state['count'], True
            try:
                if before:
                    before(number)
                try:
                    result = original(*args, **kwargs)
                except FileNotFoundError:
                    state['count'] -= 1  # no such image, so nothing was written
                    raise
                if after:
                    after(number)
                return result
            finally:
                state['busy'] = False
        return write

    with monkeypatch.context() as patched:
        for name in WRITES:
            patched.setattr(collection_class, name, counted(getattr(collection_class, name)))
        patched.setattr(os, 'remove', counted(os.remove))
        yield state


def _reset(database):
    for name in database.list_collection_names():
        if not name.startswith('system.'):
            database[name].delete_many({})


def _rectangle(latitude):
    return dict(rect_center_lat=latitude, rect_center_lon=-82.0, rect_length_m=100.0,
                rect_width_m=64.0, rect_heading_deg=0.0)


def _seed(app):
    """A captain and owner with rows in every collection an erasure touches."""
    rows = [
        Device(vendor_identifier=DEVICE, name=PLAYER_NAME), Player(device_id=DEVICE, name=PLAYER_NAME),
        Player(device_id=TEAMMATE, name='Sam'), Match(uuid='m1', device_id=DEVICE, team_code='ONE'),
        MatchEvent(event_uuid='e1', match_uuid='m1', device_id=DEVICE, team_code='ONE'),
        MatchComment(uuid='c1', match_uuid='m1', author_device=DEVICE, body='mine'),
        LiveStatus(device_id=DEVICE, team_code='ONE'),
        SeedRequest(uuid='s1', device_id=DEVICE, latitude=1, longitude=2),
        JoinRequest(member_id='pending', device_id=DEVICE, team_code='THREE'),
        JoinDecline(device_id=DEVICE, team_code='FOUR'),
        IdempotencyRecord(scope=f'device:{DEVICE}', key='k', team_code='ONE'),
        ContentReport(report_id='r1', reporter_device_id=DEVICE, target_type='other', reason='x'),
        ContentReport(report_id='r2', reporter_device_id=TEAMMATE, target_type='team_member',
                      target_id=MEMBER, reason='x'),
        DeviceBlock(blocker_device_id=DEVICE, blocked_member_id=TEAMMATE_MEMBER,
                    blocked_device_id=TEAMMATE),
        DeviceBlock(blocker_device_id=TEAMMATE, blocked_member_id=MEMBER, blocked_device_id=DEVICE),
        # ONE passes to the teammate, TWO is left without members, OWNED was only owned.
        Team(code='ONE', owner_device_id=DEVICE, legacy_member_device_ids=[DEVICE, TEAMMATE]),
        Team(code='TWO', owner_device_id=DEVICE), Team(code='OWNED', owner_device_id=DEVICE),
        DeviceTeamMembership(device_id=DEVICE, team_code='ONE', member_id=MEMBER, role='captain',
                             joined_at=WHEN),
        DeviceTeamMembership(device_id=TEAMMATE, team_code='ONE', member_id=TEAMMATE_MEMBER,
                             joined_at=WHEN + timedelta(days=1)),
        DeviceTeamMembership(device_id=DEVICE, team_code='TWO', member_id=OTHER_MEMBER,
                             role='captain', joined_at=WHEN),
        TeamLineup(team_code='ONE', updated_by_device=DEVICE,
                   slots=[{'member_id': MEMBER}, {'member_id': TEAMMATE_MEMBER}, {'name': 'Guest'}]),
        TeamLineup(team_code='LEFT', updated_by_device=DEVICE, slots=[]),
        TeamNext(team_code='ONE', entries=[{'member_id': MEMBER}, {'member_id': TEAMMATE_MEMBER}]),
        Entitlement(product_id='plus', original_transaction_id='1', device_id=DEVICE,
                    app_account_token=DEVICE),
        Entitlement(product_id='team', original_transaction_id='2', device_id=DEVICE,
                    team_code='ONE'),
        Entitlement(product_id='team', device_id=DEVICE, team_code='TWO'),
        # A private field, a confirmed imagery pitch and a shared one, each with a stub.
        CommunityField(uuid=PRIVATE_FIELD, device_id=DEVICE, contributing_device_ids=[DEVICE],
                       outline=make_field_outline(39.0, -82.0), **_rectangle(39.0)),
        CommunityField(uuid='stub-private', device_id=DEVICE, merged_into=PRIVATE_FIELD),
        CommunityField(uuid='pitch', seeded_origin=True, contributing_device_ids=[DEVICE],
                       observation_count=2, outline=[[1, 1]], **_rectangle(1.0)),
        CommunityField(uuid='stub-pitch', device_id=DEVICE, merged_into='pitch'),
        CommunityField(uuid='shared', device_id=DEVICE, observation_count=3,
                       contributing_device_ids=[DEVICE, STRANGER], **_rectangle(41.0)),
        CommunityField(uuid='stub-shared', device_id=DEVICE, merged_into='shared'),
    ]
    for row in rows:
        row.save()
    with open(os.path.join(app.config['IMAGERY_CACHE_DIR'], f'{PRIVATE_FIELD}.png'), 'wb') as image:
        image.write(b'png')
    return {'X-Device-ID': DEVICE, 'X-Device-Secret': ensure_device_secret(DEVICE)}


def _state(app, database):
    """Everything stored, without generated ids and the times of the erasure itself."""
    volatile = {'audit_log': ('_id', 'created_at', 'request_id'),
                'entitlements': ('_id', 'device_erased_at')}
    state = {'images': os.listdir(app.config['IMAGERY_CACHE_DIR'])}
    for name in database.list_collection_names():
        if name.startswith('system.'):
            continue
        documents = []
        for document in database[name].find():
            for key in volatile.get(name, () if isinstance(document['_id'], str) else ('_id',)):
                document.pop(key, None)
            documents.append(repr(sorted(
                item for item in document.items()
                if not (isinstance(item[1], datetime) and item[1] > WHEN + timedelta(days=2)))))
        if documents:
            state[name] = sorted(documents)
    return state


def _erase(client, headers):
    return client.delete(f'/devices/{DEVICE}', headers=headers)


def check_every_interruption(app, client, monkeypatch, collection_class):
    database = mongoengine.get_db()
    headers = _seed(app)
    with around_writes(monkeypatch, collection_class) as writes:
        assert _erase(client, headers).status_code == 202
    uninterrupted = _state(app, database)
    for name, documents in uninterrupted.items():
        if name != 'audit_log':
            assert DEVICE not in str(documents) and PLAYER_NAME not in str(documents), name
    assert MEMBER not in str(uninterrupted)
    assert Team.objects(code='ONE').first().owner_device_id == TEAMMATE
    assert DeviceTeamMembership.objects.get().role == 'captain'
    assert writes['count'] > 30

    def stop_after(last_write):
        def stop(number):
            if number == last_write:
                raise Stopped(last_write)
        return stop

    for last_write in range(1, writes['count']):  # after the last one it is complete
        _reset(database)
        headers = _seed(app)
        with around_writes(monkeypatch, collection_class, after=stop_after(last_write)):
            with pytest.raises(Stopped):
                _erase(client, headers)
        assert _erase(client, headers).status_code == 202, last_write
        assert _state(app, database) == uninterrupted, last_write


_OUTLINE = {'recorded_at': '2026-10-01T10:00:00Z',
            'track': {'coordinates': make_field_outline(39.0, -82.0, points_per_side=20)}}
CONCURRENT_REQUESTS = {
    'sessions': ('POST', f'/devices/{DEVICE}/sessions/', {'sessions': [
        {'uuid': match_uuid, 'recorded_at': '2026-10-01T10:00:00Z', 'player_name': PLAYER_NAME,
         'team_code': 'ONE', 'track': {'coordinates': [[1, 2]]},
         'events': [{'id': f'event-{match_uuid}', 'kind': 'assist'}]}
        for match_uuid in ('m1', 'new-match')]}),
    'walk of its own field': ('POST', f'/devices/{DEVICE}/fields/', {
        'fields': [{'uuid': PRIVATE_FIELD, **_OUTLINE}]}),
    'field merged into another': ('POST', f'/devices/{DEVICE}/fields/', {
        'fields': [{'uuid': 'f2222222-0000-4000-8000-000000000000', **_OUTLINE}]}),
    'field merged into the shared one': ('POST', f'/devices/{DEVICE}/fields/', {
        'fields': [{'uuid': 'f3333333-0000-4000-8000-000000000000', **_OUTLINE, 'track': {
            'coordinates': make_field_outline(41.0, -82.0)}}]}),
    'live': ('POST', f'/devices/{DEVICE}/live', {
        'team_code': 'ONE', 'match_uuid': 'm9', 'sequence': 1,
        'new_events': [{'id': 'live-event', 'kind': 'assist'}]}),
    'device': ('POST', '/devices/', {'vendor_identifier': DEVICE, 'name': f'{PLAYER_NAME} phone'}),
    'consent': ('POST', f'/devices/{DEVICE}/consent', {'acknowledged': True}),
    'team': ('POST', '/teams', {'name': 'New'}),
    'rotation': ('POST', f'/devices/{DEVICE}/secret/rotate', {}),
}


def check_concurrent_request(app, client, monkeypatch, collection_class, name):
    """The whole erasure runs just before each write of the request, in turn."""
    method, path, body = CONCURRENT_REQUESTS[name]
    database = mongoengine.get_db()
    write_number, reached = 0, True
    while reached:
        write_number += 1
        reached = False
        _reset(database)
        headers = _seed(app)

        def erase_first(number):
            nonlocal reached
            if number == write_number:
                reached = True
                assert _erase(app.test_client(), headers).status_code == 202

        with around_writes(monkeypatch, collection_class, before=erase_first):
            response = client.open(path, method=method, json=body, headers=headers)
        if not reached:
            assert response.status_code < 300  # it finished before any erasure
            break
        assert (response.status_code, response.get_json()) == (
            409, {'reason': 'erasure_in_progress'}), write_number
        for collection, documents in _state(app, database).items():
            if collection != 'audit_log':
                assert DEVICE not in str(documents), (write_number, collection)
                assert PLAYER_NAME not in str(documents), (write_number, collection)
        assert Player.objects.count() == 1 and Match.objects.count() == 0, write_number
        assert CommunityField.objects(uuid=PRIVATE_FIELD).count() == 0, write_number
        assert DeviceSecret.objects.count() == 0, write_number
        assert CommunityField.objects(rect_center_lat__gt=38, rect_center_lat__lt=40).count() == 0
    assert write_number > 1


@pytest.fixture()
def imagery_cache(app, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, 'IMAGERY_CACHE_DIR', str(tmp_path))


def test_an_erasure_stopped_after_any_write_can_be_sent_again(
        app, bare_client, monkeypatch, imagery_cache):
    check_every_interruption(app, bare_client, monkeypatch, mongomock.collection.Collection)


@pytest.mark.parametrize('name', CONCURRENT_REQUESTS)
def test_a_request_running_during_an_erasure_leaves_nothing_behind(
        app, bare_client, monkeypatch, imagery_cache, name):
    check_concurrent_request(app, bare_client, monkeypatch, mongomock.collection.Collection, name)


def test_a_failing_audit_does_not_block_the_retry(app, bare_client, monkeypatch, imagery_cache):
    headers = _seed(app)

    def fail(*args, **kwargs):
        raise RuntimeError('database went away')

    with monkeypatch.context() as patched:
        patched.setattr('match_tracks.privacy.log_audit', fail)
        with pytest.raises(RuntimeError):
            _erase(bare_client, headers)
    # Only the erasure is accepted from here on.
    refused = bare_client.get(f'/devices/{DEVICE}/teams', headers=headers)
    assert (refused.status_code, refused.get_json()) == (409, {'reason': 'erasure_in_progress'})
    assert _erase(bare_client, headers).status_code == 202
    assert AuditLog.objects(action='device_deleted', subject_device_id=DEVICE).count() == 1


def test_a_secret_deleted_by_hand_during_a_request_erases_nothing(
        app, bare_client, monkeypatch, imagery_cache):
    headers = _seed(app)

    def delete_the_secret(number):
        DeviceSecret.objects(device_id=DEVICE).delete()

    with around_writes(monkeypatch, mongomock.collection.Collection, before=delete_the_secret):
        response = bare_client.post(f'/devices/{DEVICE}/consent', json={'acknowledged': True},
                                    headers=headers)
    assert response.status_code == 200
    assert Player.objects(device_id=DEVICE).count() == Match.objects.count() == 1
