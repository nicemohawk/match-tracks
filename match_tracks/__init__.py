import os

from flask import Flask

from match_tracks import db as db_module

app = Flask(__name__,  instance_relative_config=True)

app.url_map.strict_slashes = False

env = os.environ.get('ENV')
MINIMUM_OPERATOR_KEY_LENGTH = 32

if env == "prod":
    print("Loading production config")
    app.config.from_object('config.ProductionConfig')
elif env == "test":
    print("Loading testing config")
    app.config.from_object('config.TestingConfig')
elif env == "dev":
    print("Loading development config")
    app.config.from_object('config.DevelopmentConfig')
else:
    raise RuntimeError("ENV must be set to one of prod/test/dev; refusing to start")


try:
    app.config.from_pyfile('config.py')
except FileNotFoundError as err:
    print("No instance config file found")

if env == "prod":
    missing_settings = [name for name, value in (
        ('API_TOKENS', app.config.get('API_TOKENS')),
        ('MONGODB_HOST (MONGO_URL)', app.config.get('MONGODB_HOST')),
        ('LEGACY_REGISTRATION_CLOSES_AT', app.config.get('LEGACY_REGISTRATION_CLOSES_AT')),
    ) if not value]
    if missing_settings:
        raise RuntimeError(
            "ENV=prod requires " + ", ".join(missing_settings) + "; refusing to start")
    # Operator keys are guessed only at the routes' normal rate limit, so they
    # must be long random strings (e.g. `openssl rand -hex 32`).
    if any(len(str(key)) < MINIMUM_OPERATOR_KEY_LENGTH for key in app.config['API_TOKENS']):
        raise RuntimeError(
            f"ENV=prod requires every API_TOKENS key to be at least "
            f"{MINIMUM_OPERATOR_KEY_LENGTH} characters; refusing to start")
    # The legacy shared key (the built-in `hi-bob` the old iOS build fetched)
    # lets any unregistered device id skip attestation, so there is no
    # rollout window in prod: any such key must be long and random.
    if any(len(str(key)) < MINIMUM_OPERATOR_KEY_LENGTH or key == 'hi-bob'
           for key in app.config.get('LEGACY_SHARED_API_KEYS') or ()):
        raise RuntimeError(
            f"ENV=prod requires every LEGACY_SHARED_API_KEYS key to be at least "
            f"{MINIMUM_OPERATOR_KEY_LENGTH} characters and not hi-bob "
            f"(unset it to hard-cut); refusing to start")
    # Dual-accept admits unregistered devices without attestation; hard cut.
    if app.config.get('DEVICE_SECRET_DUAL_ACCEPT'):
        raise RuntimeError(
            "ENV=prod requires DEVICE_SECRET_DUAL_ACCEPT to be off; refusing to start")

if env == "prod":
    missing_apple_settings = [name for name in (
        'ATTEST_APP_ID', 'ATTEST_APPLE_ROOT_CERTS_PATH', 'ENTITLEMENT_APPLE_ROOT_CERTS_PATH',
        'APPLE_APP_ID_PREFIX', 'APP_STORE_URL') if not app.config.get(name)]
    if missing_apple_settings:
        raise RuntimeError(
            "ENV=prod requires " + ", ".join(missing_apple_settings) + "; refusing to start")
    # Load the pinned roots with the verifiers' own loaders: a path that exists
    # but holds no usable certificate would fail every attestation or receipt.
    from match_tracks.attest import _load_pinned_roots
    from match_tracks.entitlements import _load_pinned_root_certificates
    with app.app_context():
        unloadable_certificate_paths = [name for name, load_roots in (
            ('ATTEST_APPLE_ROOT_CERTS_PATH', _load_pinned_roots),
            ('ENTITLEMENT_APPLE_ROOT_CERTS_PATH', _load_pinned_root_certificates))
            if not load_roots()]
    if unloadable_certificate_paths:
        raise RuntimeError(
            "ENV=prod requires certificate paths holding at least one PEM/DER "
            "certificate for " + ", ".join(unloadable_certificate_paths) + "; refusing to start")
    if (app.config.get('TRUSTED_PROXY_COUNT') or 0) < 1:
        # Behind dokku's nginx, 0 makes every client share nginx's address, so
        # one IP's failed-auth budget would be everyone's.
        raise RuntimeError(
            "ENV=prod requires TRUSTED_PROXY_COUNT >= 1 (the number of proxies in "
            "front of gunicorn); refusing to start")

if env == "prod":
    # Logged, never refused: the server must also start after the date.
    from match_tracks.legacy_registration import closing_date_line, closing_date_problem
    registration_closes_at = app.config['LEGACY_REGISTRATION_CLOSES_AT']
    registration_date_problem = closing_date_problem(registration_closes_at)
    print(closing_date_line(registration_closes_at)
          + (f'; WARNING: {registration_date_problem}' if registration_date_problem else ''),
          flush=True)

trusted_proxy_count = app.config.get('TRUSTED_PROXY_COUNT') or 0
if trusted_proxy_count > 0:
    # Trust exactly this many proxy hops so request.remote_addr (the rate
    # limiter's identity for keyless requests) is the real client IP.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxy_count,
                            x_proto=trusted_proxy_count, x_host=trusted_proxy_count)

db_module.init_app(app)

from match_tracks import observability
observability.init_error_reporting(app)
observability.init_request_logging(app)  # before other hooks so every response gets an id

from . import routes  # noqa: F401  (registers the legacy routes on app)

# V2 endpoint modules (see docs/backend-v2-architecture.md).
from match_tracks.live import live_blueprint
from match_tracks.comments import comments_blueprint
from match_tracks.formation import formation_blueprint
from match_tracks.privacy import privacy_blueprint
from match_tracks.memberships import memberships_blueprint
from match_tracks.team_admin import team_admin_blueprint
from match_tracks.entitlements import entitlements_blueprint
from match_tracks.seeding import seeding_blueprint
from match_tracks.events import events_blueprint
from match_tracks.teams import teams_blueprint
from match_tracks.reports import reports_blueprint
from match_tracks.blocks import blocks_blueprint

from match_tracks.auth import reject_invalid_device_ids
app.before_request(reject_invalid_device_ids)

app.register_blueprint(live_blueprint)
app.register_blueprint(comments_blueprint)
app.register_blueprint(formation_blueprint)
app.register_blueprint(privacy_blueprint)
app.register_blueprint(memberships_blueprint)
app.register_blueprint(team_admin_blueprint)
app.register_blueprint(entitlements_blueprint)
app.register_blueprint(seeding_blueprint)
app.register_blueprint(events_blueprint)
app.register_blueprint(teams_blueprint)
app.register_blueprint(reports_blueprint)
app.register_blueprint(blocks_blueprint)
