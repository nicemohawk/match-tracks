"""DELETE /devices/<id> against a real MongoDB: nothing about the device survives
except the operator audit trail (see match_tracks/privacy.py)."""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import (AuditLog, CommunityField, ContentReport, Device, DeviceBlock,
                                 DeviceSecret, DeviceTeamMembership, Entitlement,
                                 IdempotencyRecord, JoinDecline, JoinRequest, LiveStatus, Match,
                                 MatchComment, MatchEvent, Player, RetiredMemberId, SeedRequest,
                                 Team, TeamLineup)
from tests.helpers import create_team, new_uuid
from tests.test_entitlements_v4 import TEAM_YEARLY

pytestmark = pytest.mark.integration

PLUS_YEARLY = TEAM_YEARLY.replace('.team.', '.plus.')


def seed_device_everywhere(client, device_headers_for):
    """A device that leads one team (with a teammate) and has touched every collection.

    Returns ``(device_id, team_code, teammate_id, other_team_code, member_id)``.
    """
    device_id, teammate_id, stranger_id = new_uuid(), new_uuid(), new_uuid()
    headers = device_headers_for(device_id)

    code = create_team(client, headers=headers, join_policy='open')
    teammate_headers = device_headers_for(teammate_id)
    assert client.post(f'/devices/{teammate_id}/teams', json={'team_code': code},
                       headers=teammate_headers).status_code == 201
    member_id = DeviceTeamMembership.objects(device_id=device_id, team_code=code).first().member_id
    teammate_member_id = DeviceTeamMembership.objects(
        device_id=teammate_id, team_code=code).first().member_id

    # A second team where the device only has a join request and a past decline.
    other_code = create_team(client, join_policy='approval')
    JoinRequest(member_id=new_uuid(), device_id=device_id, team_code=other_code).save()
    JoinDecline(device_id=device_id, team_code=other_code).save()
    RetiredMemberId(member_id=new_uuid(), device_id=device_id, team_code=other_code).save()

    Device(vendor_identifier=device_id, name='Cascade').save()
    Player(device_id=device_id, name='Cascade Kid', team_code=code).save()
    Match(uuid=new_uuid(), device_id=device_id, team_code=code, recorded_at=datetime.utcnow(),
          track={'coordinates': [[1.0, 2.0]]}).save()
    match_uuid = new_uuid()
    MatchEvent(event_uuid=new_uuid(), match_uuid=match_uuid, team_code=code,
               device_id=device_id, kind='goal', date=datetime.utcnow()).save()
    MatchComment(uuid=new_uuid(), match_uuid=match_uuid, team_code=code,
                 author_device=device_id, body='mine').save()
    LiveStatus(device_id=device_id, team_code=code).save()
    SeedRequest(uuid=new_uuid(), device_id=device_id, latitude=1.0, longitude=2.0).save()
    CommunityField(uuid=new_uuid(), device_id=device_id, rect_center_lat=1.0,
                   rect_center_lon=2.0, contributing_device_ids=[device_id, stranger_id],
                   observation_count=2).save()
    CommunityField(uuid=new_uuid(), device_id=device_id, rect_center_lat=3.0,
                   rect_center_lon=4.0, contributing_device_ids=[device_id]).save()
    TeamLineup(team_code=code, updated_by_device=device_id,
               slots=[{'member_id': member_id, 'x': 0.1, 'y': 0.2},
                      {'member_id': teammate_member_id, 'x': 0.3, 'y': 0.4}]).save()

    # Reports and blocks in both directions.
    ContentReport(report_id=new_uuid(), reporter_device_id=device_id, team_code=code,
                  target_type='other', reason='spam').save()
    ContentReport(report_id=new_uuid(), reporter_device_id=teammate_id, team_code=code,
                  target_type='team_member', target_id=member_id, reason='rude').save()
    DeviceBlock(blocker_device_id=device_id, blocked_member_id=teammate_member_id,
                blocked_device_id=teammate_id, team_code=code).save()
    DeviceBlock(blocker_device_id=teammate_id, blocked_member_id=member_id,
                blocked_device_id=device_id, team_code=code).save()

    # Subscriptions: one Plus, one Team attached to the team.
    soon = datetime.utcnow() + timedelta(days=30)
    # Erasure keeps the rows unlinked (S28-2), so their ids must not name the device.
    Entitlement(original_transaction_id=f'plus-{new_uuid()}', product_id=PLUS_YEARLY,
                kind='plus', device_id=device_id, status='active', expires_at=soon,
                app_account_token=device_id).save()
    Entitlement(original_transaction_id=f'team-{new_uuid()}', product_id=TEAM_YEARLY,
                kind='team', device_id=device_id, team_code=code, status='active',
                expires_at=soon).save()
    IdempotencyRecord(scope=f'device:{device_id}', key='k', team_code=code).save()
    AuditLog(team_code=code, action='role', actor_device=device_id,
             subject_device_id=device_id).save()
    return device_id, code, teammate_id, other_code, member_id


def raw_documents_mentioning(database, needle):
    """``{collection: count}`` of raw documents whose BSON text contains ``needle``."""
    found = {}
    for name in database.list_collection_names():
        if name.startswith('system.'):
            continue
        hits = sum(1 for document in database[name].find() if needle in str(document))
        if hits:
            found[name] = hits
    return found


def test_deleting_a_device_clears_every_collection_but_keeps_the_audit_trail(
        client, device_headers_for, database):
    device_id, code, teammate_id, other_code, member_id = seed_device_everywhere(
        client, device_headers_for)
    assert DeviceSecret.objects(device_id=device_id).count() == 1  # created with its headers

    response = client.delete(f'/devices/{device_id}', headers={'X-Device-ID': device_id})
    assert response.status_code == 202, response.get_data(as_text=True)

    # Device-keyed collections are empty for this device.
    assert Device.objects(vendor_identifier=device_id).count() == 0
    assert Player.objects(device_id=device_id).count() == 0
    assert Match.objects(device_id=device_id).count() == 0
    assert MatchEvent.objects(device_id=device_id).count() == 0
    assert MatchComment.objects(author_device=device_id).count() == 0
    assert LiveStatus.objects(device_id=device_id).count() == 0
    assert SeedRequest.objects(device_id=device_id).count() == 0
    assert DeviceSecret.objects(device_id=device_id).count() == 0
    assert DeviceTeamMembership.objects(device_id=device_id).count() == 0
    assert JoinRequest.objects(device_id=device_id).count() == 0
    assert JoinDecline.objects(device_id=device_id).count() == 0
    assert RetiredMemberId.objects(device_id=device_id).count() == 0
    assert Entitlement.objects(device_id=device_id).count() == 0
    assert IdempotencyRecord.objects(scope=f'device:{device_id}').count() == 0
    assert DeviceBlock.objects(blocker_device_id=device_id).count() == 0
    assert DeviceBlock.objects(blocked_device_id=device_id).count() == 0
    assert ContentReport.objects(reporter_device_id=device_id).count() == 0

    # Reports about the device's member no longer point at anyone.
    assert ContentReport.objects(target_id=member_id).count() == 0
    assert ContentReport.objects(reporter_device_id=teammate_id).first().target_id is None

    # The shared field geometry stays, minus the uploader link and this contributor;
    # the field only this device observed is gone (S28-3).
    assert CommunityField.objects.count() == 1
    field = CommunityField.objects.first()
    assert field.device_id is None
    assert device_id not in field.contributing_device_ids

    # Team: captaincy and ownership handed to the teammate, device gone from the lineup.
    assert Team.objects(code=code).first().owner_device_id == teammate_id
    teammate_row = DeviceTeamMembership.objects(device_id=teammate_id, team_code=code).first()
    assert teammate_row.role == 'captain'
    lineup = TeamLineup.objects(team_code=code).first()
    assert member_id not in {slot['member_id'] for slot in lineup.slots}
    assert len(lineup.slots) == 1 and lineup.updated_by_device is None

    # The audit trail is kept on purpose, and records the deletion itself.
    assert AuditLog.objects(action='role', actor_device=device_id).count() == 1
    assert AuditLog.objects(action='device_deleted', subject_device_id=device_id).count() == 1
    assert AuditLog.objects(action='team_subscription_detached', team_code=code).count() == 1

    # Belt and braces: the device id appears nowhere else in the database.
    leftovers = raw_documents_mentioning(database, device_id)
    assert set(leftovers) <= {AuditLog._get_collection().name}, leftovers


def test_deleting_one_device_leaves_other_devices_data_alone(client, device_headers_for):
    device_id, code, teammate_id, other_code, member_id = seed_device_everywhere(
        client, device_headers_for)
    survivor = new_uuid()
    Player(device_id=survivor, name='Survivor', team_code=code).save()
    Match(uuid=new_uuid(), device_id=survivor, team_code=code).save()
    MatchComment(uuid=new_uuid(), match_uuid='m', author_device=survivor, body='keep').save()
    Entitlement(original_transaction_id='survivor-sub', product_id=TEAM_YEARLY, kind='team',
                device_id=survivor, status='active').save()

    assert client.delete(f'/devices/{device_id}',
                         headers={'X-Device-ID': device_id}).status_code == 202

    assert Player.objects(device_id=survivor).count() == 1
    assert Match.objects(device_id=survivor).count() == 1
    assert MatchComment.objects(author_device=survivor).count() == 1
    assert Entitlement.objects(device_id=survivor).count() == 1
    assert DeviceTeamMembership.objects(device_id=teammate_id, team_code=code).count() == 1
    assert Team.objects(code=code).count() == 1
