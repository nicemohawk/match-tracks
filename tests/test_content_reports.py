"""Content reports (App Review 1.2): device submit + operator list/review."""

import pytest

from match_tracks.models import ContentReport
from tests.conftest import STANDARD_DEVICE_ID

REPORT_BODY = {'target_type': 'team_name', 'target_id': 'abc',
               'team_code': 'TEAM1', 'reason': 'offensive', 'note': 'rude'}


@pytest.fixture()
def device_headers(device_key):
    """Device API-key auth; the test client adds the device's X-Device-Secret."""
    return device_key('report-key', STANDARD_DEVICE_ID)


def submit(client, headers, body=None, device_id=STANDARD_DEVICE_ID):
    return client.post(f'/devices/{device_id}/reports', json=body or REPORT_BODY,
                       headers=headers)


def test_device_submits_report(client, device_headers):
    response = submit(client, device_headers)
    assert response.status_code == 201
    report = ContentReport.objects(report_id=response.get_json()['report_id']).first()
    assert report.status == 'open'
    assert report.reporter_device_id == STANDARD_DEVICE_ID
    assert report.team_code == 'TEAM1'
    assert report.reason == 'offensive'


def test_invalid_target_type_is_400(client, device_headers):
    response = submit(client, device_headers,
                      {'target_type': 'bogus', 'reason': 'x'})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_target_type'


def test_missing_reason_is_400(client, device_headers):
    response = submit(client, device_headers, {'target_type': 'other'})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'reason_required'


def test_over_long_reason_is_rejected(client, device_headers):
    response = submit(client, device_headers,
                      {'target_type': 'other', 'reason': 'x' * 100000})
    assert response.status_code == 400


def test_submit_requires_device_secret(bare_client, device_key):
    headers = device_key('report-key', STANDARD_DEVICE_ID)
    response = submit(bare_client, headers)
    assert response.status_code in (401, 403)
    assert ContentReport.objects.count() == 0


def test_cannot_report_as_another_device(client, device_headers):
    other = '33333333-3333-4333-8333-333333333333'
    response = submit(client, device_headers, device_id=other)
    assert response.status_code == 403


def test_admin_lists_open_reports(client, device_headers, admin_headers):
    report_id = submit(client, device_headers).get_json()['report_id']
    response = client.get('/reports?status=open', headers=admin_headers)
    assert response.status_code == 200
    reports = response.get_json()['reports']
    assert [report['report_id'] for report in reports] == [report_id]
    filtered = client.get('/reports?team_code=OTHER', headers=admin_headers)
    assert filtered.get_json()['reports'] == []


def test_non_admin_device_is_403_on_list(client, device_headers):
    response = client.get('/reports', headers=device_headers)
    assert response.status_code == 403
    assert response.get_json()['reason'] == 'admin_required'


def test_non_admin_cannot_review(client, device_headers):
    report_id = submit(client, device_headers).get_json()['report_id']
    response = client.post(f'/reports/{report_id}/review', headers=device_headers)
    assert response.status_code == 403


def test_review_marks_reviewed_and_drops_from_open(client, device_headers, admin_headers):
    report_id = submit(client, device_headers).get_json()['report_id']
    response = client.post(f'/reports/{report_id}/review', headers=admin_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body['status'] == 'reviewed'
    assert body['reviewed_at']
    assert body['reviewed_by'] == 'bob'
    assert client.get('/reports?status=open', headers=admin_headers).get_json()['reports'] == []
    reviewed = client.get('/reports?status=reviewed', headers=admin_headers).get_json()['reports']
    assert len(reviewed) == 1


def test_review_unknown_report_is_404(client, admin_headers):
    response = client.post('/reports/nope/review', headers=admin_headers)
    assert response.status_code == 404
