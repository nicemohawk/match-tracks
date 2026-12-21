"""Request IDs, structured request logs, audit entries and the Sentry seam."""

import json
import logging
import sys
import types

import pytest

from match_tracks import observability
from match_tracks.models import AuditLog, ContentReport, MatchComment

DEVICE = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'


@pytest.fixture()
def device_headers(device_key):
    return device_key('obs-key', DEVICE)


def test_response_carries_generated_request_id(client, admin_headers):
    response = client.get('/reports', headers=admin_headers)
    request_id = response.headers['X-Request-ID']
    assert len(request_id) == 32 and int(request_id, 16) >= 0


def test_incoming_request_id_is_echoed(client, admin_headers):
    response = client.get('/reports', headers={**admin_headers, 'X-Request-ID': 'trace-abc.123'})
    assert response.headers['X-Request-ID'] == 'trace-abc.123'


@pytest.mark.parametrize('bad', ['has space', 'semi;colon', 'x' * 129, 'new\u00e9'])
def test_invalid_incoming_request_id_is_replaced(client, admin_headers, bad):
    response = client.get('/reports', headers={**admin_headers, 'X-Request-ID': bad})
    assert response.headers['X-Request-ID'] != bad
    assert len(response.headers['X-Request-ID']) == 32


def test_early_rejections_also_get_a_request_id(client, admin_headers):
    response = client.get('/devices/not-a-uuid/export', headers=admin_headers)
    assert response.status_code == 400
    assert 'X-Request-ID' in response.headers


def test_request_log_line_shape_and_no_secrets(client, device_headers, caplog):
    caplog.set_level(logging.INFO, logger='match_tracks.request')
    response = client.get(f'/devices/{DEVICE}/export?token=querysecret', headers={
        **device_headers, 'X-Request-ID': 'log-me'})
    records = [r for r in caplog.records if r.name == 'match_tracks.request']
    assert len(records) == 1
    line = json.loads(records[0].getMessage())
    assert set(line) == {'request_id', 'method', 'route', 'status', 'duration_ms',
                         'device_id'}
    assert line['request_id'] == 'log-me'
    assert line['method'] == 'GET'
    assert line['route'] == '/devices/<identifier>/export'
    assert DEVICE not in line['route']
    assert line['status'] == response.status_code == 200
    assert line['device_id'] == DEVICE
    assert isinstance(line['duration_ms'], (int, float))
    rendered = records[0].getMessage()
    assert 'obs-key' not in rendered and 'test-secret' not in rendered
    assert 'querysecret' not in rendered


def test_request_log_omits_team_codes_and_client_ip(client, device_headers, caplog):
    caplog.set_level(logging.INFO, logger='match_tracks.request')
    client.get('/teams/SECRETCODE/stats', headers=device_headers,
               environ_base={'REMOTE_ADDR': '203.0.113.7'})
    client.get('/no-such-route/SECRETCODE', headers=device_headers,
               environ_base={'REMOTE_ADDR': '203.0.113.7'})
    lines = [r.getMessage() for r in caplog.records if r.name == 'match_tracks.request']
    assert len(lines) == 2
    assert json.loads(lines[0])['route'] == '/teams/<code>/stats'
    assert json.loads(lines[1])['route'] is None
    for rendered in lines:
        assert 'SECRETCODE' not in rendered and '203.0.113.7' not in rendered


def test_log_device_id_is_null_without_a_device(client, admin_headers, caplog):
    caplog.set_level(logging.INFO, logger='match_tracks.request')
    client.get('/reports', headers=admin_headers)
    line = json.loads([r for r in caplog.records if r.name == 'match_tracks.request'][0].getMessage())
    assert line['device_id'] is None


# --- audit ---------------------------------------------------------------

def test_device_delete_writes_audit_that_survives_cascade(client, device_headers):
    response = client.delete(f'/devices/{DEVICE}', headers={
        **device_headers, 'X-Request-ID': 'del-1'})
    assert response.status_code == 202
    entry = AuditLog.objects(action='device_deleted').first()
    assert entry.subject_device_id == DEVICE
    assert entry.actor_device == DEVICE
    assert entry.request_id == 'del-1'
    assert entry.team_code is None


def test_secret_revoke_writes_audit(client, admin_headers, issue_device_secret):
    issue_device_secret(DEVICE)
    response = client.delete(f'/devices/{DEVICE}/secret', headers={
        **admin_headers, 'X-Request-ID': 'rev-1'})
    assert response.status_code == 204
    entry = AuditLog.objects(action='device_secret_revoked').first()
    assert entry.subject_device_id == DEVICE
    assert entry.request_id == 'rev-1'
    assert 'bob' in entry.detail


def test_report_review_writes_audit(client, admin_headers):
    MatchComment(uuid='c1', match_uuid='m1', body='x', author_device=DEVICE).save()
    ContentReport(report_id='r1', reporter_device_id=DEVICE, target_type='match_comment',
                  target_id='c1', reason='bad', team_code='T1').save()
    response = client.post('/reports/r1/review', json={'action': 'hide'}, headers=admin_headers)
    assert response.status_code == 200
    entry = AuditLog.objects(action='report_reviewed').first()
    assert entry.team_code == 'T1'
    assert 'action=hide' in entry.detail and 'report_id=r1' in entry.detail
    assert entry.request_id == response.headers['X-Request-ID']


# --- sentry seam ---------------------------------------------------------

def test_init_error_reporting_is_noop_without_dsn(app):
    app.config['SENTRY_DSN'] = None
    assert observability.init_error_reporting(app) is False


def test_init_error_reporting_warns_when_sdk_missing(app, monkeypatch, caplog):
    app.config['SENTRY_DSN'] = 'https://public@example.invalid/1'
    monkeypatch.setitem(sys.modules, 'sentry_sdk', None)  # forces ImportError
    try:
        assert observability.init_error_reporting(app) is False
    finally:
        app.config['SENTRY_DSN'] = None
    assert 'sentry_sdk is not installed' in caplog.text


def test_init_error_reporting_sends_no_locals_or_request_bodies(app, monkeypatch):
    init_calls = []
    fake_sdk = types.ModuleType('sentry_sdk')
    fake_sdk.init = lambda **options: init_calls.append(options)
    fake_integrations = types.ModuleType('sentry_sdk.integrations')
    fake_flask_integration = types.ModuleType('sentry_sdk.integrations.flask')
    fake_flask_integration.FlaskIntegration = lambda: 'flask-integration'
    monkeypatch.setitem(sys.modules, 'sentry_sdk', fake_sdk)
    monkeypatch.setitem(sys.modules, 'sentry_sdk.integrations', fake_integrations)
    monkeypatch.setitem(sys.modules, 'sentry_sdk.integrations.flask', fake_flask_integration)
    app.config['SENTRY_DSN'] = 'https://public@example.invalid/1'
    try:
        assert observability.init_error_reporting(app) is True
    finally:
        app.config['SENTRY_DSN'] = None
    [options] = init_calls
    assert options['include_local_variables'] is False
    assert options['max_request_body_size'] == 'never'
    assert options['send_default_pii'] is False


def test_sentry_before_send_strips_sensitive_headers_body_and_query():
    event = {'request': {'headers': {'Authorization': 'APIKey k', 'X-Device-Secret': 's',
                                     'Cookie': 'c', 'Accept': 'json'}, 'cookies': {'a': 'b'},
                         'data': {'attestation': 'x'}, 'query_string': 'token=q',
                         'url': 'https://example.invalid/x'}}
    cleaned = observability._scrub_sentry_event(event, {})
    assert cleaned['request']['headers'] == {'Accept': 'json'}
    assert set(cleaned['request']) == {'headers'}


def test_sentry_before_send_replaces_the_url_with_the_route_template(app):
    """The concrete URL carries join codes and device ids (S16A-1)."""
    with app.test_request_context('/teams/ABC234/stats'):
        event = {'request': {'url': 'https://example.invalid/teams/ABC234/stats'}}
        cleaned = observability._scrub_sentry_event(event, {})
    assert cleaned['request']['url'] == '/teams/<code>/stats'
