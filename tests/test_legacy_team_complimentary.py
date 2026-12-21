"""T11-06: teams that existed at launch keep Team features until a configured date."""

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from match_tracks.entitlements import (LEGACY_COMPLIMENTARY_SOURCE, require_team_features,
                                       team_features)
from match_tracks.models import Entitlement, Team

SCRIPT_PATH = (Path(__file__).resolve().parents[1]
               / 'scripts' / 'grant_legacy_team_complimentary.py')
TEAM_YEARLY = 'com.nicemohawk.MatchTracker.team.yearly'


def run_migration():
    specification = importlib.util.spec_from_file_location('grant_legacy_team_complimentary',
                                                           SCRIPT_PATH)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    module.run()


@pytest.fixture(autouse=True)
def enforced(app, monkeypatch):
    monkeypatch.setitem(app.config, 'ENTITLEMENTS_ENFORCED', True)
    monkeypatch.setitem(app.config, 'LEGACY_TEAM_COMPLIMENTARY_EXPIRES', '2099-12-31')


def test_migration_grants_existing_teams_once_and_is_idempotent(app):
    Team(code='legacy-a').save()
    Team(code='legacy-b', archived=True).save()
    run_migration()
    run_migration()
    rows = Entitlement.objects(source=LEGACY_COMPLIMENTARY_SOURCE)
    assert sorted(row.team_code for row in rows) == ['legacy-a', 'legacy-b']
    assert all(row.device_id is None and row.expires_at is None for row in rows)

    Team(code='after-launch').save()  # created after the migration ran
    with app.app_context():
        assert team_features('legacy-a') == (True, datetime(2100, 1, 1))
        assert require_team_features('legacy-a') is None
        assert team_features('after-launch') == (False, None)
        assert require_team_features('after-launch')[1] == 402


@pytest.mark.parametrize('configured,expected', [
    ('2099-12-31', (True, datetime(2100, 1, 1))),
    ('2000-01-01', (False, None)),  # shortened into the past
    ('none', (False, None)),        # removed
    ('not-a-date', (False, None)),  # fails closed
])
def test_expiry_is_read_from_config_at_check_time(app, monkeypatch, configured, expected):
    Team(code='legacy-a').save()
    run_migration()
    monkeypatch.setitem(app.config, 'LEGACY_TEAM_COMPLIMENTARY_EXPIRES', configured)
    with app.app_context():
        assert team_features('legacy-a') == expected


def test_a_real_subscription_takes_precedence(app):
    Team(code='legacy-a').save()
    run_migration()
    paid_until = datetime.utcnow().replace(microsecond=0) + timedelta(days=30)
    Entitlement(original_transaction_id='otid-paid', product_id=TEAM_YEARLY, kind='team',
                status='active', expires_at=paid_until, team_code='legacy-a').save()
    with app.app_context():
        assert team_features('legacy-a') == (True, paid_until)
