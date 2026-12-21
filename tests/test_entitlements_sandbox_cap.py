"""D14 (S14-2): Sandbox purchases are accepted in production but capped."""

from datetime import datetime, timedelta

import pytest

from match_tracks.models import Entitlement
from tests.helpers import new_uuid
from match_tracks import app as flask_app
from match_tracks.entitlements import team_features
from tests.test_entitlements_v4 import (NOW, captain_of_new_team, entitlement_for, notify,
                                        submit_receipt, unsigned_receipts)  # noqa: F401


@pytest.fixture(autouse=True)
def default_sandbox_cap(app, unsigned_receipts, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.config, 'ENTITLEMENT_SANDBOX_MAX_DAYS', 7)


def seconds_between(first, second):
    return abs((first - second).total_seconds())


def test_sandbox_receipt_is_capped_and_marked(client):
    device_id = new_uuid()
    submit_receipt(client, device_id, expires=NOW + timedelta(days=30))
    row = entitlement_for()
    assert row.environment == 'Sandbox'
    assert seconds_between(row.expires_at, datetime.utcnow() + timedelta(days=7)) < 60


def test_sandbox_expiry_earlier_than_the_cap_is_kept(client):
    submit_receipt(client, new_uuid(), expires=NOW + timedelta(days=2))
    assert seconds_between(entitlement_for().expires_at, NOW + timedelta(days=2)) < 1


def test_sandbox_notification_is_capped(client):
    notify(client, 'DID_RENEW', expires=NOW + timedelta(days=365))
    row = entitlement_for()
    assert seconds_between(row.expires_at, datetime.utcnow() + timedelta(days=7)) < 60


def test_production_subscription_wins_over_sandbox_on_the_team(client):
    captain, code = captain_of_new_team(client)
    submit_receipt(client, captain, original='otid-sandbox')
    assert entitlement_for('otid-sandbox').team_code == code  # Sandbox covers the team
    production_until = NOW + timedelta(days=365)
    response = submit_receipt(client, captain, original='otid-production',
                              environment='Production', expires=production_until)
    assert response.status_code == 200
    assert entitlement_for('otid-production').team_code == code  # not blocked by Sandbox
    with flask_app.app_context():
        active, until = team_features(code)
    assert active and seconds_between(until, production_until) < 1


def test_cap_of_zero_rejects_sandbox(client, app, monkeypatch):
    monkeypatch.setitem(app.config, 'ENTITLEMENT_SANDBOX_MAX_DAYS', 0)
    response = submit_receipt(client, new_uuid())
    assert response.status_code == 400
    assert response.get_json() == {'reason': 'environment_not_allowed'}
    response = notify(client, 'SUBSCRIBED')
    assert response.get_json() == {'status': 'environment_not_allowed'}
    assert Entitlement.objects.count() == 0
    assert submit_receipt(client, new_uuid(), original='otid-production',
                          environment='Production').status_code == 200
