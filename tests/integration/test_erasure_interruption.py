"""The checks of tests/test_erasure_interruption.py against a real MongoDB."""

import pytest
from flask.testing import FlaskClient
from pymongo.collection import Collection

from tests.test_erasure_interruption import (CONCURRENT_REQUESTS, OTHER_PEOPLES_REQUESTS,
                                             check_concurrent_request, check_every_interruption,
                                             check_other_peoples_request)

pytestmark = pytest.mark.integration


@pytest.fixture()
def bare_client(app, tmp_path, monkeypatch):
    monkeypatch.setitem(app.config, 'IMAGERY_CACHE_DIR', str(tmp_path))
    return FlaskClient(app, app.response_class)


def test_an_erasure_stopped_after_any_write_can_be_sent_again(app, bare_client, monkeypatch):
    check_every_interruption(app, bare_client, monkeypatch, Collection)


@pytest.mark.parametrize('name', CONCURRENT_REQUESTS)
def test_a_request_running_during_an_erasure_leaves_nothing_behind(
        app, bare_client, monkeypatch, name):
    check_concurrent_request(app, bare_client, monkeypatch, Collection, name)


@pytest.mark.parametrize('name', OTHER_PEOPLES_REQUESTS)
def test_someone_elses_request_during_an_erasure_brings_nothing_back(
        app, bare_client, monkeypatch, name):
    check_other_peoples_request(app, bare_client, monkeypatch, Collection, name)
