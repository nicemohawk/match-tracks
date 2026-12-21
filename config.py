import json
import os


def _json_env(name):
    """Parse a JSON-object env var into a dict, or None when unset/blank.

    Malformed JSON raises at import, so a typo fails the boot instead of leaving
    auth unconfigured.
    """
    raw = os.environ.get(name)
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('%s must be a JSON object' % name)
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
    # Admin keys {key: label}, e.g. `dokku config:set match-tracks
    # API_TOKENS='{"<key>":"operator"}'`. Required: the app refuses to boot
    # under ENV=prod without it (see match_tracks/__init__.py).
    API_TOKENS = _json_env('API_TOKENS')


class DevelopmentConfig(Config):
    DEBUG = True
    # Local testing: let the watch/iOS app talk to a local server without
    # provisioning API keys. Set DEV_ACCEPT_ANY_API_KEY=0 in the environment
    # to opt out even in development.
    DEV_ACCEPT_ANY_API_KEY = os.environ.get('DEV_ACCEPT_ANY_API_KEY', '1') not in ('0', 'false', 'False')


class TestingConfig(Config):
    TESTING = True