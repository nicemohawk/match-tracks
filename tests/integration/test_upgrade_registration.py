"""The upgrade path of tests/test_upgrade_registration.py against a real MongoDB."""

import pytest

from tests.test_upgrade_registration import check_upgrade_path

pytestmark = pytest.mark.integration


def test_a_known_device_registers_and_keeps_its_teams_and_matches(app, capsys):
    check_upgrade_path(app, capsys)
