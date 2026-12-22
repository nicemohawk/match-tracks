"""UGC moderation (App Review 1.2): operator hide via report review, and
device-level blocking of other members."""

from datetime import datetime

import pytest

from match_tracks.models import (ContentReport, DeviceBlock, DeviceTeamMembership,
                                 Match, MatchComment, MatchEvent, Player, Team)
from tests.conftest import ensure_device_secret

TEAM = 'UGC-TEAM'
DEVICE_A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'   # blocker / reporter
DEVICE_B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'   # author of the content
DEVICE_C = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'   # third member
MEMBER_A, MEMBER_B, MEMBER_C = 'member-a', 'member-b', 'member-c'
MATCH_UUID = 'match-ugc'


@pytest.fixture()
def team(membership):
    for device_id, member_id in ((DEVICE_A, MEMBER_A), (DEVICE_B, MEMBER_B),
                                 (DEVICE_C, MEMBER_C)):
        membership(device_id, TEAM)
        DeviceTeamMembership.objects(device_id=device_id, team_code=TEAM).update(
            set__member_id=member_id)
    Match(uuid=MATCH_UUID, device_id=DEVICE_B, team_code=TEAM,
          recorded_at=datetime.utcnow()).save()


@pytest.fixture()
def headers(device_key):
    return {'a': device_key('key-a', DEVICE_A),
            'b': device_key('key-b', DEVICE_B),
            'c': device_key('key-c', DEVICE_C)}


def add_comment(comment_id='comment-1', author_device=DEVICE_B):
    MatchComment(uuid=comment_id, match_uuid=MATCH_UUID, team_code=TEAM,
                 author_device=author_device, author_name='B', body='rude',
                 posted_at=datetime.utcnow()).save()


def add_event(event_id='event-1', device_id=DEVICE_B, note='offensive note',
              coach_label='offensive label'):
    MatchEvent(event_uuid=event_id, match_uuid=MATCH_UUID, team_code=TEAM,
               device_id=device_id, kind='flag', date=datetime.utcnow(),
               note=note, coach_label=coach_label, provisional=False).save()


def comment_ids(client, request_headers):
    response = client.get(f'/matches/{MATCH_UUID}/comments', headers=request_headers)
    assert response.status_code == 200
    return [comment['id'] for comment in response.get_json()['comments']]


def team_events(client, request_headers):
    response = client.get(f'/teams/{TEAM}/events', headers=request_headers)
    assert response.status_code == 200
    return {event['id']: event for event in response.get_json()['events']}


def report_and_review(client, headers, admin_headers, target_type, target_id, action=None):
    report = client.post(f'/devices/{DEVICE_A}/reports', headers=headers['a'],
                         json={'target_type': target_type, 'target_id': target_id,
                               'team_code': TEAM, 'reason': 'abusive'})
    assert report.status_code == 201
    report_id = report.get_json()['report_id']
    body = {'action': action} if action else None
    review = client.post(f'/reports/{report_id}/review', headers=admin_headers, json=body)
    return report_id, review


# --- operator hide ---------------------------------------------------------

def test_hide_comment_removes_it_from_reads(client, team, headers, admin_headers):
    add_comment('bad')
    add_comment('good', author_device=DEVICE_C)
    assert sorted(comment_ids(client, headers['a'])) == ['bad', 'good']

    report_id, review = report_and_review(client, headers, admin_headers,
                                          'match_comment', 'bad', 'hide')
    assert review.status_code == 200
    assert review.get_json()['status'] == 'actioned'
    assert ContentReport.objects(report_id=report_id).first().status == 'actioned'
    assert MatchComment.objects(uuid='bad').first().hidden_at is not None
    assert comment_ids(client, headers['a']) == ['good']
    assert comment_ids(client, headers['c']) == ['good']


def test_hide_event_drops_it_from_timeline(client, team, headers, admin_headers):
    add_event('bad-event')
    add_event('ok-event', device_id=DEVICE_C)
    _, review = report_and_review(client, headers, admin_headers,
                                  'match_event', 'bad-event', 'hide')
    assert review.status_code == 200
    assert set(team_events(client, headers['a'])) == {'ok-event'}


def test_hide_coach_annotation_blanks_label_only(client, team, headers, admin_headers):
    add_event('annotated')
    _, review = report_and_review(client, headers, admin_headers,
                                  'coach_annotation', 'annotated', 'hide')
    assert review.status_code == 200
    event = team_events(client, headers['a'])['annotated']
    assert 'coach_label' not in event
    assert event['note'] == 'offensive note'


def test_dismiss_leaves_content_visible(client, team, headers, admin_headers):
    add_comment('stays')
    add_event('stays-event')
    for target_type, target_id, action in (('match_comment', 'stays', 'dismiss'),
                                           ('match_event', 'stays-event', None)):
        _, review = report_and_review(client, headers, admin_headers,
                                      target_type, target_id, action)
        assert review.status_code == 200
        assert review.get_json()['status'] == 'reviewed'
    assert comment_ids(client, headers['a']) == ['stays']
    assert 'stays-event' in team_events(client, headers['a'])


def test_hide_unsupported_target_is_400(client, team, headers, admin_headers):
    report_id, review = report_and_review(client, headers, admin_headers,
                                          'team_name', 'whatever', 'hide')
    assert review.status_code == 400
    assert review.get_json()['reason'] == 'hide_not_supported'
    assert ContentReport.objects(report_id=report_id).first().status == 'open'


def test_hide_missing_content_is_404(client, team, headers, admin_headers):
    _, review = report_and_review(client, headers, admin_headers,
                                  'match_comment', 'no-such-comment', 'hide')
    assert review.status_code == 404
    assert review.get_json()['reason'] == 'content_not_found'


def test_invalid_review_action_is_400(client, team, headers, admin_headers):
    add_comment('x')
    _, review = report_and_review(client, headers, admin_headers,
                                  'match_comment', 'x', 'delete')
    assert review.status_code == 400


# --- blocks ----------------------------------------------------------------

def block(client, request_headers, member_id, device_id=DEVICE_A):
    return client.post(f'/devices/{device_id}/blocks', headers=request_headers,
                       json={'member_id': member_id})


def test_block_filters_for_blocker_only(client, team, headers):
    add_comment('from-b')
    add_comment('from-c', author_device=DEVICE_C)
    add_event('event-b')
    add_event('event-c', device_id=DEVICE_C)

    response = block(client, headers['a'], MEMBER_B)
    assert response.status_code == 201
    assert response.get_json()['member_id'] == MEMBER_B
    assert 'device' not in str(response.get_json())

    assert comment_ids(client, headers['a']) == ['from-c']
    assert set(team_events(client, headers['a'])) == {'event-c'}
    # A third member still sees everything.
    assert sorted(comment_ids(client, headers['c'])) == ['from-b', 'from-c']
    assert set(team_events(client, headers['c'])) == {'event-b', 'event-c'}


def test_block_is_idempotent_and_listed(client, team, headers):
    assert block(client, headers['a'], MEMBER_B).status_code == 201
    assert block(client, headers['a'], MEMBER_B).status_code == 200
    assert DeviceBlock.objects.count() == 1

    listing = client.get(f'/devices/{DEVICE_A}/blocks', headers=headers['a'])
    assert listing.status_code == 200
    blocks = listing.get_json()['blocks']
    assert [entry['member_id'] for entry in blocks] == [MEMBER_B]
    assert blocks[0]['team_code'] == TEAM
    assert blocks[0]['created_at'].endswith('Z')


def test_unblock_restores_content(client, team, headers):
    add_comment('from-b')
    block(client, headers['a'], MEMBER_B)
    assert comment_ids(client, headers['a']) == []

    response = client.delete(f'/devices/{DEVICE_A}/blocks/{MEMBER_B}', headers=headers['a'])
    assert response.status_code == 204
    assert comment_ids(client, headers['a']) == ['from-b']
    again = client.delete(f'/devices/{DEVICE_A}/blocks/{MEMBER_B}', headers=headers['a'])
    assert again.status_code == 404


def test_concurrent_duplicate_block_returns_the_existing_block(client, team, headers,
                                                                monkeypatch):
    DeviceBlock.ensure_indexes()
    original_save = DeviceBlock.save

    def save_after_a_concurrent_duplicate(self, *args, **kwargs):
        monkeypatch.setattr(DeviceBlock, 'save', original_save)
        DeviceBlock(blocker_device_id=DEVICE_A, blocked_member_id=MEMBER_B,
                    blocked_device_id=DEVICE_B, team_code=TEAM).save()
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(DeviceBlock, 'save', save_after_a_concurrent_duplicate)
    response = block(client, headers['a'], MEMBER_B)
    assert response.status_code == 200
    assert response.get_json()['member_id'] == MEMBER_B
    assert DeviceBlock.objects.count() == 1


def test_unblock_lifts_a_block_made_via_another_team(client, team, headers, membership):
    membership(DEVICE_A, 'OTHER-TEAM')
    membership(DEVICE_B, 'OTHER-TEAM')
    DeviceTeamMembership.objects(device_id=DEVICE_B, team_code='OTHER-TEAM').update(
        set__member_id='member-b-other')
    add_comment('from-b')
    assert block(client, headers['a'], MEMBER_B).status_code == 201
    assert block(client, headers['a'], 'member-b-other').status_code == 201

    response = client.delete(f'/devices/{DEVICE_A}/blocks/{MEMBER_B}', headers=headers['a'])
    assert response.status_code == 204
    assert DeviceBlock.objects(blocker_device_id=DEVICE_A).count() == 0
    assert comment_ids(client, headers['a']) == ['from-b']


def test_a_block_can_be_shown_and_lifted_after_leaving_the_team(client, team, headers):
    Player(device_id=DEVICE_B, name='Billie Jones', initials_only=True).save()
    created = block(client, headers['a'], MEMBER_B).get_json()
    assert created['player_name'] == 'B. J.'
    Player.objects(device_id=DEVICE_B).update(set__name='Someone Else', set__initials_only=False)
    assert client.delete(f'/devices/{DEVICE_A}/teams/{TEAM}',
                         headers=headers['a']).status_code in (200, 204)

    listed, = client.get(f'/devices/{DEVICE_A}/blocks', headers=headers['a']).get_json()['blocks']
    assert listed == {**created, 'team_code': None, 'current_member_id': None}
    exported, = client.get(f'/devices/{DEVICE_A}/export', headers=headers['a']).get_json()['blocks']
    assert exported['player_name'] == 'B. J.'

    lifted = client.delete(f'/devices/{DEVICE_A}/blocks/{MEMBER_B}', headers=headers['a'])
    assert lifted.status_code == 204
    assert DeviceBlock.objects.count() == 0


def _member_id_after_rejoining(client, request_headers):
    joined = client.post(f'/devices/{DEVICE_B}/teams', json={'team_code': TEAM},
                         headers=request_headers)
    assert joined.status_code == 201
    return DeviceTeamMembership.objects(device_id=DEVICE_B, team_code=TEAM).get().member_id


def test_an_erased_member_cannot_be_blocked_again(client, team, headers):
    Player(device_id=DEVICE_B, name='Billie Jones').save()
    assert block(client, headers['a'], MEMBER_B).status_code == 201
    assert client.delete(f'/devices/{DEVICE_B}', headers=headers['b']).status_code == 202
    assert DeviceBlock.objects.count() == 0

    resent = block(client, headers['a'], MEMBER_B)
    assert (resent.status_code, resent.get_json()) == (404, {'reason': 'member_not_found'})
    assert DeviceBlock.objects.count() == 0

    ensure_device_secret(DEVICE_B)  # the same phone registers and joins again
    assert _member_id_after_rejoining(client, headers['b']) != MEMBER_B
    assert block(client, headers['a'], MEMBER_B).status_code == 404


def test_a_block_holds_when_the_blocked_member_leaves_and_rejoins(client, team, headers):
    created = block(client, headers['a'], MEMBER_B).get_json()
    assert client.delete(f'/devices/{DEVICE_B}/teams/{TEAM}',
                         headers=headers['b']).status_code == 204
    resent = block(client, headers['a'], MEMBER_B)
    assert (resent.status_code, resent.get_json()) == (200, {**created, 'current_member_id': None})

    new_member_id = _member_id_after_rejoining(client, headers['b'])
    assert new_member_id != MEMBER_B
    add_comment('from-b')
    assert comment_ids(client, headers['a']) == []
    listed, = client.get(f'/devices/{DEVICE_A}/blocks', headers=headers['a']).get_json()['blocks']
    assert (listed['member_id'], listed['current_member_id']) == (MEMBER_B, new_member_id)

    # Someone outside the team can't use an id of it; the blocker can lift by either id.
    outsider = client.delete(f'/devices/{DEVICE_C}/blocks/{new_member_id}', headers=headers['c'])
    assert outsider.status_code == 404
    lifted = client.delete(f'/devices/{DEVICE_A}/blocks/{new_member_id}', headers=headers['a'])
    assert lifted.status_code == 204
    assert comment_ids(client, headers['a']) == ['from-b']


@pytest.mark.parametrize('erased_first', [True, False])
def test_a_block_posted_during_an_erasure_leaves_no_row(client, team, headers, monkeypatch,
                                                        erased_first):
    original_save = DeviceBlock.save

    def save_around_an_erasure(self, *args, **kwargs):
        monkeypatch.setattr(DeviceBlock, 'save', original_save)

        def erase():
            assert client.delete(f'/devices/{DEVICE_B}', headers=headers['b']).status_code == 202
        if erased_first:
            erase()
        saved = original_save(self, *args, **kwargs)
        if not erased_first:
            erase()
        return saved

    monkeypatch.setattr(DeviceBlock, 'save', save_around_an_erasure)
    response = block(client, headers['a'], MEMBER_B)
    assert (response.status_code, response.get_json()) == (404, {'reason': 'member_not_found'})
    assert DeviceBlock.objects.count() == 0


def test_a_block_names_nobody_the_caller_could_not_see(client, team, headers, device_key):
    Player(device_id=DEVICE_B, name='Billie Jones').save()
    stranger = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
    outsider = block(client, device_key('key-d', stranger), MEMBER_B, device_id=stranger)
    assert outsider.status_code == 201 and outsider.get_json()['player_name'] is None

    Team.objects(code=TEAM).update_one(set__requires_consent=True, upsert=True)
    held_back = block(client, headers['a'], MEMBER_B)
    assert held_back.status_code == 201 and held_back.get_json()['player_name'] is None

    Team.objects(code=TEAM).update_one(set__requires_consent=False)
    DeviceTeamMembership.objects(member_id=MEMBER_B).update(set__removed_at=datetime.utcnow())
    already_gone = block(client, headers['c'], MEMBER_B, device_id=DEVICE_C)
    assert already_gone.status_code == 201 and already_gone.get_json()['player_name'] is None


def test_self_block_is_400(client, team, headers):
    assert block(client, headers['a'], MEMBER_A).status_code == 400


def test_unknown_member_is_404(client, team, headers):
    response = block(client, headers['a'], 'nobody')
    assert response.status_code == 404
    assert response.get_json()['reason'] == 'member_not_found'


def test_block_requires_device_secret(bare_client, team, headers):
    response = bare_client.post(f'/devices/{DEVICE_A}/blocks', headers=headers['a'],
                                json={'member_id': MEMBER_B})
    assert response.status_code in (401, 403)
    assert DeviceBlock.objects.count() == 0


def test_cannot_block_as_another_device(client, team, headers):
    assert block(client, headers['c'], MEMBER_B, device_id=DEVICE_A).status_code == 403


def test_device_deletion_removes_blocks_both_ways(client, team, headers):
    block(client, headers['a'], MEMBER_B)
    block(client, headers['c'], MEMBER_B, device_id=DEVICE_C)
    block(client, headers['b'], MEMBER_C, device_id=DEVICE_B)
    assert DeviceBlock.objects.count() == 3

    response = client.delete(f'/devices/{DEVICE_B}', headers=headers['b'])
    assert response.status_code == 202
    assert DeviceBlock.objects.count() == 0
