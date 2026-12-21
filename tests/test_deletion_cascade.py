"""DELETE /devices/<id> clears every identifier the server holds about the device
(S01-2, S04-2, S08-06, M-13). AuditLog is kept on purpose (90-day operator audit)."""

from match_tracks.models import (AuditLog, CommunityField, ContentReport,
                                 DeviceTeamMembership, IdempotencyRecord, MatchComment,
                                 MatchEvent, Team)
from tests.helpers import create_team, new_uuid


def _delete(client, device_id):
    response = client.delete(f'/devices/{device_id}', headers={'X-Device-ID': device_id})
    assert response.status_code == 202, response.get_data(as_text=True)
    return response


def test_owned_team_passes_with_captaincy_to_the_next_member(client, membership):
    owner = new_uuid()
    code = create_team(client, {'X-Device-ID': owner})
    other = new_uuid()
    membership(other, code)

    _delete(client, owner)

    assert Team.objects(code=code).first().owner_device_id == other  # as when an owner leaves
    other_row = DeviceTeamMembership.objects(device_id=other, team_code=code).first()
    assert other_row.role == 'captain'


def test_community_field_keeps_geometry_but_loses_the_uploader(client):
    device_id = new_uuid()
    CommunityField(uuid=new_uuid(), device_id=device_id, rect_center_lat=39.0,
                   rect_center_lon=-82.0, contributing_device_ids=[device_id],
                   observation_count=2).save()
    untouched = CommunityField(uuid=new_uuid(), device_id=new_uuid(), rect_center_lat=1.0,
                               rect_center_lon=1.0)
    untouched.save()

    _delete(client, device_id)

    assert CommunityField.objects.count() == 2
    assert CommunityField.objects(device_id=device_id).count() == 0
    assert CommunityField.objects(uuid=untouched.uuid).first().device_id == untouched.device_id


def test_authored_comments_are_deleted_but_others_stay(client):
    device_id, other = new_uuid(), new_uuid()
    MatchComment(uuid=new_uuid(), match_uuid='m', author_device=device_id, body='mine').save()
    kept = MatchComment(uuid=new_uuid(), match_uuid='m', author_device=other, body='theirs')
    kept.save()

    _delete(client, device_id)

    assert MatchComment.objects(author_device=device_id).count() == 0
    assert [comment.uuid for comment in MatchComment.objects] == [kept.uuid]


def test_submitted_reports_and_idempotency_records_are_deleted(client, membership):
    device_id, other = new_uuid(), new_uuid()
    code = create_team(client)
    membership(device_id, code)
    member_id = DeviceTeamMembership.objects(device_id=device_id).first().member_id or 'm-1'
    DeviceTeamMembership.objects(device_id=device_id).update(set__member_id=member_id)

    ContentReport(report_id=new_uuid(), reporter_device_id=device_id, target_type='other',
                  reason='x', note='kid names').save()
    about_device = ContentReport(report_id=new_uuid(), reporter_device_id=other,
                                 target_type='team_member', target_id=member_id, reason='y')
    about_device.save()
    unrelated = ContentReport(report_id=new_uuid(), reporter_device_id=other,
                              target_type='team_member', target_id='someone-else', reason='z')
    unrelated.save()
    IdempotencyRecord(scope=f'device:{device_id}', key='k', team_code=code).save()
    IdempotencyRecord(scope=f'device:{other}', key='k', team_code=code).save()

    _delete(client, device_id)

    assert ContentReport.objects(reporter_device_id=device_id).count() == 0
    about_device.reload()
    assert about_device.target_id is None and about_device.reporter_device_id == other
    unrelated.reload()
    assert unrelated.target_id == 'someone-else'
    assert [record.scope for record in IdempotencyRecord.objects] == [f'device:{other}']


def test_audit_log_rows_are_kept(client, membership):
    device_id = new_uuid()
    code = create_team(client)
    AuditLog(team_code=code, action='remove', actor_device=device_id,
             subject_device_id=device_id).save()

    _delete(client, device_id)

    assert AuditLog.objects(action='remove', actor_device=device_id).count() == 1


def test_erasure_is_not_blocked_by_an_exhausted_write_bucket(app, client):
    """S03-3: DELETE /devices/<id> is the compliance path and never rate-limited."""
    app.config['RATE_LIMIT_WRITE_PER_MINUTE'] = 1
    device_id = new_uuid()
    headers = {'X-Device-ID': device_id}
    client.post(f'/devices/{device_id}/fields/', json={}, headers=headers)
    assert client.post(f'/devices/{device_id}/fields/', json={},
                       headers=headers).status_code == 429

    _delete(client, device_id)


def test_erasure_reports_how_many_team_events_it_deleted(client):
    """S01-3: the device's events on team timelines are deleted and counted;
    untagged events are deleted but not counted; others' events stay."""
    device_id = new_uuid()
    for _ in range(2):
        MatchEvent(event_uuid=new_uuid(), match_uuid='m', team_code='TEAM1',
                   device_id=device_id).save()
    MatchEvent(event_uuid=new_uuid(), match_uuid='m', team_code=None, device_id=device_id).save()
    MatchEvent(event_uuid=new_uuid(), match_uuid='m', team_code='TEAM1',
               device_id=new_uuid()).save()

    body = _delete(client, device_id).get_json()

    assert body['deleted_team_events'] == 2 and body['deletion_id']
    assert MatchEvent.objects(device_id=device_id).count() == 0
    assert MatchEvent.objects.count() == 1
