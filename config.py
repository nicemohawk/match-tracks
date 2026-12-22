import json
import os
from datetime import datetime, timezone


def _json_env(name):
    """Parse a JSON-object env var into a dict, or None if unset/blank.

    Lets prod set API_TOKENS / DEVICE_API_KEYS via `dokku config:set` without
    baking secrets into instance/config.py. Raises on malformed JSON so a typo
    fails the boot (fail-closed) rather than silently leaving auth unconfigured.
    """
    raw = os.environ.get(name)
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('%s must be a JSON object, got %r' % (name, type(value).__name__))
    return value


def _list_env(name):
    """Parse an env var holding a JSON list or comma-separated values into a set."""
    raw = (os.environ.get(name) or '').strip()
    if not raw:
        return set()
    if raw.startswith('['):
        value = json.loads(raw)
        if not isinstance(value, list):
            raise ValueError('%s must be a JSON list' % name)
        return {str(item) for item in value if str(item)}
    return {item.strip() for item in raw.split(',') if item.strip()}


def _utc_datetime_env(name):
    """Parse an ISO 8601 date (its midnight) or datetime env var into naive UTC.

    None if unset/blank. A value without an offset is UTC. Raises on anything
    else, so a typo fails the boot.
    """
    raw = (os.environ.get(name) or '').strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError('%s must be an ISO 8601 date or datetime, got %r' % (name, raw))
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class Config(object):
    DEBUG = False
    TESTING = False
    MONGODB_DB = 'matchdb'
    # Accept any "Authorization: APIKey ..." value as an admin principal.
    # Off everywhere by default; turned on only in DevelopmentConfig below.
    # match_tracks.auth additionally hard-disables it whenever ENV=prod.
    DEV_ACCEPT_ANY_API_KEY = False
    # Device credentials (App Attest + per-device secret). See match_tracks/attest.py.
    # TODO(Ben): ATTEST_APP_ID is "<10-char Apple Team ID>.com.nicemohawk.MatchTracker";
    # unset => secret issuance fails closed in prod.
    ATTEST_APP_ID = os.environ.get('ATTEST_APP_ID')
    ATTEST_APPLE_ROOT_CERTS_PATH = os.environ.get('ATTEST_APPLE_ROOT_CERTS_PATH')
    # Test/dev only; match_tracks.attest hard-disables it whenever ENV=prod.
    ATTEST_ALLOW_UNVERIFIED = False
    # Accept sandbox ("appattestdevelop") attestations from Xcode-signed builds.
    # Still fully verified; leave off in prod (TestFlight/App Store use production).
    ATTEST_ALLOW_DEVELOPMENT = os.environ.get('ATTEST_ALLOW_DEVELOPMENT', '0') in ('1', 'true', 'True')
    # Migration window: accept device-route calls with no X-Device-Secret. A
    # presented secret is always validated. Leave off once clients send it.
    DEVICE_SECRET_DUAL_ACCEPT = os.environ.get('DEVICE_SECRET_DUAL_ACCEPT', '0') in ('1', 'true', 'True')
    # Shared API keys shipped in older app builds. Only honored while
    # DEVICE_SECRET_DUAL_ACCEPT is on, only on app routes (with X-Device-ID),
    # and never grant operator/admin access. JSON list or comma-separated.
    LEGACY_SHARED_API_KEYS = _list_env('LEGACY_SHARED_API_KEYS')
    # When registration of pre-1.0 devices closes (ISO 8601, UTC). Required by
    # ENV=prod; None elsewhere means it stays open.
    LEGACY_REGISTRATION_CLOSES_AT = _utc_datetime_env('LEGACY_REGISTRATION_CLOSES_AT')


    # --- Request-abuse limits ---
    # Flask answers 413 for any request body larger than this (bytes). Only the
    # session and field upload routes allow the larger upload cap (batched
    # offline uploads); every other route, unauthenticated ones included, keeps
    # the small default so a body can't be used to exhaust worker memory.
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', 2 * 1024 * 1024))
    MAX_UPLOAD_CONTENT_LENGTH = int(os.environ.get('MAX_UPLOAD_CONTENT_LENGTH',
                                                   16 * 1024 * 1024))
    # How many reverse proxies sit in front of the app and append to
    # X-Forwarded-*. 0 trusts nothing (remote_addr is the socket peer). Set to 1
    # behind dokku's nginx so the rate limiter keys on the real client IP.
    TRUSTED_PROXY_COUNT = int(os.environ.get('TRUSTED_PROXY_COUNT', 0))
    # Per-request payload caps; exceeding one is a 400 (see match_tracks/payload_limits.py).
    MAX_TRACK_POINTS = int(os.environ.get('MAX_TRACK_POINTS', 50000))  # points per track
    MAX_EVENTS_PER_REQUEST = int(os.environ.get('MAX_EVENTS_PER_REQUEST', 2000))  # events per session / live post
    MAX_STRING_LENGTH = int(os.environ.get('MAX_STRING_LENGTH', 4000))  # any free-text field
    MAX_SESSIONS_PER_UPLOAD = int(os.environ.get('MAX_SESSIONS_PER_UPLOAD', 200))  # sessions per POST
    MAX_FIELDS_PER_UPLOAD = int(os.environ.get('MAX_FIELDS_PER_UPLOAD', 200))  # fields per POST
    # Stored matches per device; sessions that would add more are rejected per session.
    MAX_MATCHES_PER_DEVICE = int(os.environ.get('MAX_MATCHES_PER_DEVICE', 20000))
    # Default and maximum page size of the legacy GET /devices/<id>/sessions/ and /fields/.
    LEGACY_LIST_PAGE_SIZE = int(os.environ.get('LEGACY_LIST_PAGE_SIZE', 200))
    # Largest radius_m a POST /fields/seed-request may ask for (meters); more is a 400.
    SEED_REQUEST_MAX_RADIUS_M = int(os.environ.get('SEED_REQUEST_MAX_RADIUS_M', 5000))
    # Hard ceiling on tracked rate-limit buckets (oldest/idle evicted first).
    RATE_LIMIT_MAX_BUCKETS = int(os.environ.get('RATE_LIMIT_MAX_BUCKETS', 50000))

    # Apple environments whose purchases grant entitlements. Production AND Sandbox
    # by default because App Review buys in Sandbox against the production server
    # (every review, so keep it). Comma-separated or JSON list.
    ENTITLEMENT_ALLOWED_ENVIRONMENTS = _list_env('ENTITLEMENT_ALLOWED_ENVIRONMENTS') or {
        'Production', 'Sandbox'}
    # D14: a Sandbox entitlement lasts at most this many days from when it is
    # applied (a newer Sandbox transaction renews it); 0 rejects Sandbox outright.
    ENTITLEMENT_SANDBOX_MAX_DAYS = int(os.environ.get('ENTITLEMENT_SANDBOX_MAX_DAYS', 7))

    # Last day (ISO date, UTC) of the complimentary Team features given to every
    # team that existed at launch; read on each check. "none" switches it off.
    LEGACY_TEAM_COMPLIMENTARY_EXPIRES = os.environ.get('LEGACY_TEAM_COMPLIMENTARY_EXPIRES',
                                                       '2027-12-31')

    # Unauthenticated device bootstrap (challenge, secret issuance): requests/minute per client IP.
    RATE_LIMIT_BOOTSTRAP_PER_MINUTE = int(os.environ.get('RATE_LIMIT_BOOTSTRAP_PER_MINUTE', 20))

    # StoreKit/App Store JWS roots (PEM file or directory), the Apple Team ID used in
    # the apple-app-site-association document, and the App Store listing the
    # /join/<code> page links to. ENV=prod refuses to boot without them
    # (match_tracks/__init__.py). Leave unset elsewhere to keep teams.py's placeholders.
    ENTITLEMENT_APPLE_ROOT_CERTS_PATH = os.environ.get('ENTITLEMENT_APPLE_ROOT_CERTS_PATH')
    if os.environ.get('APPLE_APP_ID_PREFIX'):
        APPLE_APP_ID_PREFIX = os.environ['APPLE_APP_ID_PREFIX']
    if os.environ.get('APP_STORE_URL'):
        APP_STORE_URL = os.environ['APP_STORE_URL']

    # Failed authentication (bad device secret / operator key), per client IP; once
    # spent, that IP gets 429 on authenticated routes until the bucket refills.
    RATE_LIMIT_AUTH_FAILURES_PER_MINUTE = int(
        os.environ.get('RATE_LIMIT_AUTH_FAILURES_PER_MINUTE', 30))

    # Optional error reporting (see match_tracks/observability.py); unset => off.
    SENTRY_DSN = os.environ.get('SENTRY_DSN')

    # Length of server-generated team join codes (see memberships.generate_unique_team_code).
    TEAM_CODE_LENGTH = int(os.environ.get('TEAM_CODE_LENGTH', 8))


class ProductionConfig(Config):
    MONGODB_HOST = os.environ.get('MONGO_URL', None)
    # Admin keys {key: label} and device keys {key: device_id}, from the env so
    # they can be set with `dokku config:set` (JSON). The boot guard in
    # match_tracks/__init__.py refuses to start if API_TOKENS is empty.
    API_TOKENS = _json_env('API_TOKENS')
    DEVICE_API_KEYS = _json_env('DEVICE_API_KEYS') or {}


class DevelopmentConfig(Config):
    DEBUG = True
    # Both unverified-credential modes are OFF by default, even in development.
    # scripts/dev-server.sh opts in explicitly (exports =1); set them yourself to
    # run another way. Both are ignored whenever ENV=prod.
    #
    # Accept any "Authorization: APIKey ..." value as an admin principal, so a
    # local app can talk to a local server without provisioning keys.
    DEV_ACCEPT_ANY_API_KEY = os.environ.get('DEV_ACCEPT_ANY_API_KEY', '0') in ('1', 'true', 'True')
    # Let a local device register without real App Attest material.
    ATTEST_ALLOW_UNVERIFIED = os.environ.get('ATTEST_ALLOW_UNVERIFIED', '0') in ('1', 'true', 'True')


class TestingConfig(Config):
    TESTING = True