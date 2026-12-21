"""Real-MongoDB integration tests.

The unit suite runs on mongomock, which ignores unique/TTL indexes and cannot
race. This package runs the same Flask app against a real ``mongod`` so index
enforcement and concurrent writers are exercised for real.

Enable with ``MATCH_TRACKS_TEST_MONGO_URL`` (for example
``mongodb://localhost:27017``); without it every test here is skipped. The
default ``pytest`` run also deselects them (``-m "not integration"`` in
pytest.ini). Run them with:

    ENV=test PYTHONPATH=. MATCH_TRACKS_TEST_MONGO_URL=mongodb://localhost:27017 \
        python -m pytest tests/integration -q -m integration

Each session uses its own throwaway database (dropped at the end), so the URL
may point at any server, but never use one holding data you care about.
"""

import inspect
import os
import threading
import uuid

import mongoengine
import mongomock
import pytest

MONGO_URL_VARIABLE = 'MATCH_TRACKS_TEST_MONGO_URL'


def _document_classes():
    """Every top-level (collection-backed) Document class in match_tracks.models."""
    from match_tracks import models
    return [candidate for _, candidate in inspect.getmembers(models, inspect.isclass)
            if issubclass(candidate, mongoengine.Document)
            and candidate is not mongoengine.Document
            and not candidate._meta.get('abstract')]


@pytest.fixture(scope='session')
def mongo_database_name():
    """Connect mongoengine to a unique throwaway database; drop it afterwards."""
    url = os.environ.get(MONGO_URL_VARIABLE)
    if not url:
        pytest.skip(f'{MONGO_URL_VARIABLE} is not set; skipping real-MongoDB integration tests')

    database_name = f'match_tracks_it_{uuid.uuid4().hex[:12]}'
    # tests/conftest.py bound the default connection to mongomock at import;
    # swap it for the real server for the duration of this package.
    mongoengine.disconnect_all()
    mongoengine.connect(db=database_name, host=url, uuidRepresentation='standard',
                        serverSelectionTimeoutMS=15000)
    connection = mongoengine.get_connection()
    connection.admin.command('ping')  # fail fast with a clear error if mongod is unreachable
    for document_class in _document_classes():
        document_class.ensure_indexes()  # unique/TTL indexes really exist (mongomock skips them)
    yield database_name

    connection.drop_database(database_name)
    mongoengine.disconnect_all()
    # Leave the process as the unit suite expects it, in case both ran together.
    mongoengine.connect('matchdb', mongo_client_class=mongomock.MongoClient,
                        uuidRepresentation='standard')


@pytest.fixture(autouse=True)
def clean_database(mongo_database_name):
    """Fresh data for every test while keeping the indexes created once per session."""
    database = mongoengine.get_connection()[mongo_database_name]
    for collection_name in database.list_collection_names():
        if not collection_name.startswith('system.'):
            database[collection_name].delete_many({})
    yield


@pytest.fixture()
def database(mongo_database_name):
    """The pymongo ``Database`` under test (for raw index/collection assertions)."""
    return mongoengine.get_connection()[mongo_database_name]


@pytest.fixture()
def app(mongo_database_name):
    """The Flask app configured like tests/conftest.py's ``app``, minus its DB drop.

    The parent fixture's teardown drops the 'matchdb' database, which against a
    real server could be somebody's data, and dropping a database also discards
    the indexes this package depends on. Hence a separate copy of the config.
    """
    from match_tracks import app as flask_app
    from tests.conftest import DeviceSecretClient

    flask_app._got_first_request = False
    flask_app.config['TESTING'] = True
    flask_app.config['API_TOKENS'] = {'hi-bob': 'bob'}
    flask_app.config['DEVICE_API_KEYS'] = {}
    flask_app.config['RATE_LIMIT_ENABLED'] = True
    flask_app.config['RATE_LIMIT_WRITE_PER_MINUTE'] = 100000
    flask_app.config['RATE_LIMIT_READ_PER_MINUTE'] = 100000
    flask_app.config['RATE_LIMIT_LIVE_PER_MINUTE'] = 100000
    flask_app.config['RATE_LIMIT_COMMENT_PER_MINUTE'] = 100000
    flask_app.config['RATE_LIMIT_BOOTSTRAP_PER_MINUTE'] = 100000
    flask_app.config['JOIN_RATE_LIMIT_ENABLED'] = False  # many devices share one test IP
    flask_app.config['ENTITLEMENTS_ENFORCED'] = False
    flask_app.config['ENTITLEMENT_VERIFIER'] = None
    flask_app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
    flask_app.config['ENTITLEMENT_ALLOWED_ENVIRONMENTS'] = None
    flask_app.config['IMAGERY_PROVIDER'] = None
    flask_app.config['ATTEST_ALLOW_UNVERIFIED'] = True
    flask_app.config['DEVICE_SECRET_DUAL_ACCEPT'] = False
    flask_app.config['LEGACY_SHARED_API_KEYS'] = set()
    flask_app.test_client_class = DeviceSecretClient
    yield flask_app
    from match_tracks.join_rate import reset_join_rate_limiter
    from match_tracks.rate_limit import reset_rate_limiter
    reset_rate_limiter()
    reset_join_rate_limiter()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def run_in_parallel(app):
    """``run(jobs)`` -> results, calling each ``job(client)`` on its own thread.

    Every thread gets its own Flask test client and all threads are released
    together by a barrier, to maximise the overlap of their writes. An exception
    in any job is re-raised in the test.
    """
    def run(jobs):
        barrier = threading.Barrier(len(jobs))
        results = [None] * len(jobs)
        failures = []

        def worker(position, job):
            thread_client = app.test_client()
            try:
                barrier.wait(timeout=30)
                results[position] = job(thread_client)
            except BaseException as failure:  # surfaced below, not swallowed by the thread
                failures.append(failure)

        threads = [threading.Thread(target=worker, args=(position, job))
                   for position, job in enumerate(jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        if failures:
            raise failures[0]
        return results

    return run


@pytest.fixture()
def device_headers_for():
    """``headers(device_id)`` -> X-Device-ID + X-Device-Secret (secret row created first).

    Create these in the test thread before fanning out, so worker threads don't
    race to insert the same DeviceSecret row.
    """
    from tests.conftest import ensure_device_secret

    def build(device_id):
        return {'X-Device-ID': device_id, 'X-Device-Secret': ensure_device_secret(device_id)}

    return build

