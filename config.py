import json
import os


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


class Config(object):
    DEBUG = False
    TESTING = False
    MONGODB_DB = 'matchdb'
    # Accept any "Authorization: APIKey ..." value as an admin principal.
    # Off everywhere by default; turned on only in DevelopmentConfig below.
    # match_tracks.auth additionally hard-disables it whenever ENV=prod.
    DEV_ACCEPT_ANY_API_KEY = False


class ProductionConfig(Config):
    MONGODB_HOST = os.environ.get('MONGO_URL', None)
    # Admin keys {key: label} and device keys {key: device_id}, from the env so
    # they can be set with `dokku config:set` (JSON). The boot guard in
    # match_tracks/__init__.py refuses to start if API_TOKENS is empty.
    API_TOKENS = _json_env('API_TOKENS')
    DEVICE_API_KEYS = _json_env('DEVICE_API_KEYS') or {}


class DevelopmentConfig(Config):
    DEBUG = True
    # Local testing: let the watch/iOS app talk to a local server without
    # provisioning API keys. Set DEV_ACCEPT_ANY_API_KEY=0 in the environment
    # to opt out even in development.
    DEV_ACCEPT_ANY_API_KEY = os.environ.get('DEV_ACCEPT_ANY_API_KEY', '1') not in ('0', 'false', 'False')


class TestingConfig(Config):
    TESTING = True