"""A phone whose id the server knows from before device secrets registers for the first time.

The rows are written raw, in the shape the previous build stored them, then taken
through the runbook's migration. ``tests/integration/test_upgrade_registration.py``
runs the same path against a real MongoDB.
"""

from datetime import datetime

from flask.testing import FlaskClient

from match_tracks.models import Device, DeviceTeamMembership, Match, Player, Team
from tests.helpers import make_session_payload, new_uuid
from tests.test_legacy_teams import migrate_with_cli

CAPTAIN_TEAM, DEFAULT_TEAM = 'HERONS', 'EGRETS'


def store_previous_build_rows(phone, teammate):
    """``phone`` joined one team first and has another only as its default team."""
    def insert(document_class, *rows):
        document_class._get_collection().insert_many(rows)

    match_uuids = [new_uuid(), new_uuid()]
    played_at = datetime(2026, 10, 1)
    insert(Device,
           {'vendor_identifier': phone, 'name': 'Phone', 'fields': [], 'sessions': [
               {'uuid': match_uuid, 'track': {'coordinates': [[39.3, -82.1]]},
                'recorded_at': played_at} for match_uuid in match_uuids]},
           {'vendor_identifier': teammate, 'name': 'Phone', 'fields': [], 'sessions': []})
    insert(Team, *({'_id': code, 'name': name, 'requires_consent': False, 'created_at': played_at,
                    'owner_device_id': None, 'archived': False, 'archived_at': None}
                   for code, name in ((CAPTAIN_TEAM, 'Herons'), (DEFAULT_TEAM, 'Egrets'))))
    insert(Player, *({'device_id': device_id, 'name': name, 'team_code': team_code,
                      'initials_only': False, 'consent_acknowledged_at': None,
                      'updated_at': played_at}
                     for device_id, name, team_code in ((phone, 'Pat', DEFAULT_TEAM),
                                                        (teammate, 'Sam', CAPTAIN_TEAM))))
    insert(DeviceTeamMembership,
           {'device_id': phone, 'team_code': CAPTAIN_TEAM, 'joined_at': datetime(2026, 9, 1)},
           {'device_id': teammate, 'team_code': CAPTAIN_TEAM, 'joined_at': datetime(2026, 9, 2)})
    insert(Match, *({'_id': match_uuid, 'device_id': phone, 'team_code': team_code,
                     'field_uuid': None, 'recorded_at': played_at, 'duration_s': 3000.0,
                     'track': {'coordinates': [[39.3, -82.1]]}, 'events': [], 'stats': {},
                     'sport_id': None, 'created_at': played_at}
                    for match_uuid, team_code in zip(match_uuids, (CAPTAIN_TEAM, DEFAULT_TEAM))))
    return match_uuids


def register(client, device_id, key_id):
    """The app's registration: challenge, then secret. Sends the id as iOS spells it."""
    headers = {'X-Device-ID': device_id.upper()}
    challenge = client.get('/devices/challenge', headers=headers).get_json()['challenge']
    return client.post(f'/devices/{device_id.upper()}/secret', headers=headers,
                       json={'key_id': key_id, 'attestation': 'x', 'challenge': challenge})


def check_upgrade_path(app, capsys):
    client = FlaskClient(app, app.response_class)  # adds no secret by itself
    phone, teammate = new_uuid(), new_uuid()
    match_uuids = store_previous_build_rows(phone, teammate)
    migrate_with_cli(capsys)

    issued = register(client, phone, 'Zmlyc3Q=')
    assert issued.status_code == 201
    headers = {'X-Device-ID': phone.upper(), 'X-Device-Secret': issued.get_json()['secret']}

    teams = client.get(f'/devices/{phone}/teams', headers=headers).get_json()['teams']
    assert {team['team_code']: team['status'] for team in teams} == {
        CAPTAIN_TEAM: 'active', DEFAULT_TEAM: 'active'}
    assert client.get(f'/teams/{CAPTAIN_TEAM}/requests', headers=headers).status_code == 200
    matches = client.get(f'/devices/{phone}/matches', headers=headers).get_json()['matches']
    assert {match['uuid'] for match in matches} == set(match_uuids)
    assert Device.objects(vendor_identifier=phone).count() == 1
    sessions = client.get(f'/devices/{phone}/sessions/', headers=headers).get_json()['sessions']
    assert sorted(session['uuid'] for session in sessions) == sorted(match_uuids)  # each once

    # A second phone restored from the same backup: refused, then a new device.
    refused = register(client, phone, 'c2Vjb25k')
    assert (refused.status_code, refused.get_json()) == (409, {'reason': 'secret_already_issued'})
    second = new_uuid()
    second_issued = register(client, second, 'c2Vjb25k')
    assert second_issued.status_code == 201
    second_headers = {'X-Device-ID': second, 'X-Device-Secret': second_issued.get_json()['secret']}
    assert client.get(f'/devices/{second}/teams', headers=second_headers).get_json()['teams'] == []
    uploaded = client.post(f'/devices/{second}/sessions/', headers=second_headers, json={
        'sessions': [make_session_payload(match_uuids[0], '2026-10-01T00:00:00Z', []),
                     make_session_payload(new_uuid(), '2026-10-02T00:00:00Z', [])]}).get_json()
    assert uploaded['rejected_sessions'] == [{'uuid': match_uuids[0], 'reason': 'uuid_taken'}]
    assert len(uploaded['added_sessions']) == 1
    # The first phone is unaffected.
    assert client.get(f'/devices/{phone}/matches', headers=headers).get_json()['matches'] == matches


def test_a_known_device_registers_and_keeps_its_teams_and_matches(app, capsys):
    check_upgrade_path(app, capsys)
