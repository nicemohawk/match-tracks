"""Shared pytest fixtures: Flask test client wired to an in-memory mongomock DB.

Run the suite with:
    ENV=test PYTHONPATH=. .venv/bin/python -m pytest tests/
"""

import re

import mongoengine
import mongomock
import pytest
from flask.testing import FlaskClient

# Importing the package connects mongoengine to the (possibly absent) local
# mongod; we immediately swap the default connection for mongomock.
from match_tracks import app as flask_app

# mongoengine 0.29 removed the `mongomock://` URI, so wire mongomock in via the
# mongo_client_class argument instead.
mongoengine.disconnect_all()
mongoengine.connect('matchdb', mongo_client_class=mongomock.MongoClient,
                    uuidRepresentation='standard')

ADMIN_API_KEY = 'hi-bob'

# The standard test device used by the secret fixtures.
STANDARD_DEVICE_ID = '11111111-1111-4111-8111-111111111111'

_DEVICE_PATH = re.compile(r'^/devices/([^/]+)')
# Bootstrap/credential routes must see the request exactly as the app does.
_NO_AUTO_SECRET = re.compile(r'^/devices/(challenge$|[^/]+/secret)')


def ensure_device_secret(device_id):
    """Plaintext secret for `device_id`, creating its DeviceSecret row if absent.

    Deterministic so every fixture agrees on the value. The row is written
    directly (the issuance endpoint has its own dedicated tests).
    """
    from match_tracks.auth import hash_device_secret
    from match_tracks.models import DeviceSecret
    device_id = str(device_id).lower()
    plaintext = f'test-secret-{device_id}'
    if DeviceSecret.objects(device_id=device_id).first() is None:
        DeviceSecret(device_id=device_id, secret_hash=hash_device_secret(plaintext),
                     attest_key_id='test-key', attest_public_key='UNVERIFIED-TEST-ONLY').save()
    return plaintext


class DeviceSecretClient(FlaskClient):
    """Test client that, like the apps, presents the acting device's identity.

    The server authenticates app routes by ``X-Device-ID`` + ``X-Device-Secret``
    alone; this client supplies both (when the test did not set them itself) for
    the device named by the path, the ``X-Device-ID`` header or the device API
    key. Admin ``Authorization`` headers are passed through untouched.
    Use the ``bare_client`` fixture to exercise requests with no secret.
    """

    def open(self, *args, **kwargs):
        headers = dict(kwargs.get('headers') or {})
        lowered = {name.lower(): value for name, value in headers.items()}
        path = args[0] if args and isinstance(args[0], str) else ''
        path = path.split('?', 1)[0]
        if 'x-device-secret' not in lowered and not _NO_AUTO_SECRET.match(path):
            # The acting device: X-Device-ID, else the device API key, else the path.
            device_id = lowered.get('x-device-id')
            if not device_id:
                authorization = lowered.get('authorization', '')
                key = authorization.split(' ', 1)[-1]
                device_id = flask_app.config.get('DEVICE_API_KEYS', {}).get(key)
            path_match = _DEVICE_PATH.match(path)
            if not device_id and path_match:
                device_id = path_match.group(1)
            if device_id:
                headers['X-Device-Secret'] = ensure_device_secret(device_id)
                if 'x-device-id' not in lowered:
                    headers['X-Device-ID'] = device_id
                kwargs['headers'] = headers
        return super().open(*args, **kwargs)


@pytest.fixture()
def app():
    # Several suites register throwaway routes via app.add_url_rule at test time
    # (test_auth_rate_limit, test_entitlements, test_memberships). Flask 3.x locks
    # setup methods once the app has served its first request, so clear that flag
    # before each test to keep the dynamic-registration pattern working. Harness
    # only — no effect on request handling or responses.
    flask_app._got_first_request = False
    flask_app.config['TESTING'] = True
    # Auth/rate-limit knobs honored by match_tracks.auth / match_tracks.rate_limit.
    flask_app.config['API_TOKENS'] = {ADMIN_API_KEY: 'bob'}
    flask_app.config['DEVICE_API_KEYS'] = {}
    flask_app.config['RATE_LIMIT_ENABLED'] = True
    flask_app.config['RATE_LIMIT_WRITE_PER_MINUTE'] = 10000
    flask_app.config['RATE_LIMIT_READ_PER_MINUTE'] = 10000
    # V2 knobs (docs/backend-v2-architecture.md).
    flask_app.config['RATE_LIMIT_LIVE_PER_MINUTE'] = 10000
    flask_app.config['RATE_LIMIT_COMMENT_PER_MINUTE'] = 10000
    flask_app.config['ENTITLEMENTS_ENFORCED'] = False
    flask_app.config['ENTITLEMENT_VERIFIER'] = None
    flask_app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
    flask_app.config['IMAGERY_PROVIDER'] = None
    # Device credentials: issuance needs no real attestation in tests, but the
    # secret is enforced on every device route (no dual-accept window).
    flask_app.config['ATTEST_ALLOW_UNVERIFIED'] = True
    flask_app.config['DEVICE_SECRET_DUAL_ACCEPT'] = False
    flask_app.config['LEGACY_SHARED_API_KEYS'] = set()
    flask_app.test_client_class = DeviceSecretClient
    yield flask_app
    # Isolate tests: wipe every collection and any rate-limiter state.
    connection = mongoengine.get_connection()
    connection.drop_database('matchdb')
    try:
        from match_tracks.rate_limit import reset_rate_limiter
        reset_rate_limiter()
    except ImportError:
        pass
    try:
        from match_tracks.join_rate import reset_join_rate_limiter
        reset_join_rate_limiter()
    except ImportError:
        pass


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def bare_client(app):
    """A client that never adds X-Device-Secret (for enforcement tests)."""
    return FlaskClient(app, app.response_class)


@pytest.fixture()
def issue_device_secret(app):
    """``issue(device_id=STANDARD_DEVICE_ID)`` -> plaintext secret for that device."""
    return lambda device_id=STANDARD_DEVICE_ID: ensure_device_secret(device_id)


@pytest.fixture()
def device_secret_headers(app):
    """``headers(device_id=STANDARD_DEVICE_ID)`` -> X-Device-ID + X-Device-Secret."""
    def build(device_id=STANDARD_DEVICE_ID):
        return {'X-Device-ID': str(device_id),
                'X-Device-Secret': ensure_device_secret(device_id)}
    return build


@pytest.fixture()
def admin_headers():
    return {'Authorization': f'APIKey {ADMIN_API_KEY}'}


@pytest.fixture()
def device_headers(app):
    """Headers for the standard test device (``X-Device-ID``; the client adds the secret)."""
    return {'X-Device-ID': STANDARD_DEVICE_ID}


@pytest.fixture()
def device_key(app):
    """``register(key, device_uuid)`` -> headers identifying that device.

    Returns ``X-Device-ID`` only (``DeviceSecretClient`` adds the matching
    ``X-Device-Secret``); app routes take no ``Authorization``. The key is still
    registered in ``DEVICE_API_KEYS`` for tests of the legacy dual-accept path,
    which build their own ``Authorization`` header.
    """

    def register(key, device_uuid):
        app.config['DEVICE_API_KEYS'][key] = device_uuid
        return {'X-Device-ID': device_uuid}

    return register


@pytest.fixture()
def membership(app):
    """Create a device→team membership row directly (V2 fixture)."""

    def join(device_uuid, team_code):
        from match_tracks.models import DeviceTeamMembership, Team
        if Team.objects(code=team_code).first() is None:
            Team(code=team_code).save()
        if DeviceTeamMembership.objects(device_id=device_uuid.lower(),
                                        team_code=team_code).first() is None:
            DeviceTeamMembership(device_id=device_uuid.lower(), team_code=team_code).save()

    return join


@pytest.fixture()
def grant_entitlement(app):
    """Grant (or expire) a team entitlement for a device (V2 fixture)."""

    def grant(device_uuid, expires_at):
        from match_tracks.models import Entitlement
        Entitlement.objects(device_id=device_uuid.lower(),
                            product_id='com.nicemohawk.MatchTracker.team.monthly').update_one(
            set__expires_at=expires_at, set__environment='test', upsert=True)

    return grant
