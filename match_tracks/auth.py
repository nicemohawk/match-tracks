"""Authentication and team-scoping for the Match Tracks API.

Two disjoint authentication schemes:

* Operator routes use ``@auth.login_required``: only admin keys
  (``current_app.config['API_TOKENS']``, key -> label), presented as
  ``Authorization: APIKey {key}``, are accepted.
* App (device) routes use ``@device_auth_required``: the caller proves it is a
  device with ``X-Device-ID`` + ``X-Device-Secret``. No ``Authorization`` header
  is needed, and admin keys are NOT accepted. During the migration window
  (``DEVICE_SECRET_DUAL_ACCEPT``) a legacy shared key
  (``LEGACY_SHARED_API_KEYS``) or per-device key (``DEVICE_API_KEYS``) may
  stand in for the secret; the resulting principal is never admin.
* Bootstrap routes (device challenge, secret issuance) need no credentials;
  App Attest is the proof.

Team-scoping: reading a team's stats requires membership of that team
(a device_teams row, or the device's ``Player`` default team).
"""

import hashlib
import hmac
import os
import uuid
from datetime import datetime
from functools import wraps

from flask import current_app, g, jsonify, request
from flask_httpauth import HTTPTokenAuth

from match_tracks.rate_limit import (auth_failure_response, auth_failures_exhausted,
                                     record_auth_failure)


auth = HTTPTokenAuth(scheme='APIKey')


def wrong_credential_denial(denial):
    """`denial` for a presented-but-wrong credential, or 429 once this IP has
    used up its failed-authentication budget. Only wrong credentials spend it;
    the 429 is decided after the credential check, so a valid one never gets it."""
    if auth_failures_exhausted():
        return auth_failure_response()
    record_auth_failure()
    return denial


@auth.error_handler
def operator_authentication_failed(status):
    """A presented-but-rejected operator key spends the failed-auth budget."""
    denial = ('Unauthorized Access', status)
    if status == 401 and _presented_api_key():
        return wrong_credential_denial(denial)
    return denial

# One-shot guard so the loud dev-mode warning is logged only once per process.
_dev_mode_warning_emitted = False


def dev_accept_any_key_enabled():
    """True when the "accept any APIKey" local-testing override is active.

    Enabled by the ``DEV_ACCEPT_ANY_API_KEY`` config flag (on by default under
    ``DevelopmentConfig``). Hard-disabled whenever the process runs under the
    production environment (``ENV=prod``) regardless of config, so a stray flag
    in an instance config can never open authentication on a deployed server.
    """
    if os.environ.get('ENV') == 'prod':
        return False
    return bool(current_app.config.get('DEV_ACCEPT_ANY_API_KEY'))


def _warn_dev_mode_once():
    global _dev_mode_warning_emitted
    if _dev_mode_warning_emitted:
        return
    _dev_mode_warning_emitted = True
    try:
        current_app.logger.warning(
            'DEV_ACCEPT_ANY_API_KEY is ON: every "Authorization: APIKey ..." '
            'value is accepted as an admin principal. Local testing only — this '
            'must never run in production.')
    except Exception:
        pass


@auth.verify_token
def verify_token(token):
    """Operator authentication: admin keys only (device keys never qualify)."""
    if not token:
        return None

    admin_tokens = current_app.config.get('API_TOKENS') or {}
    if token in admin_tokens:
        return {'key': token, 'admin': True, 'device_id': None}

    # Local-testing escape hatch: any otherwise-unknown key is accepted as an
    # admin principal so an operator can hit a local server without
    # provisioning keys.
    if dev_accept_any_key_enabled():
        _warn_dev_mode_once()
        return {'key': token, 'admin': True, 'device_id': None, 'dev': True}

    return None


def current_principal():
    """The principal of the authenticated request: the device principal set by
    ``device_auth_required``, else the operator principal from ``login_required``.
    """
    return g.get('device_principal') or auth.current_user()


def is_valid_device_id(value):
    """True when `value` is a canonical UUID string (any case, hyphenated)."""
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except (ValueError, AttributeError, TypeError):
        return False


def invalid_device_id_response():
    return jsonify({'reason': 'invalid_device_id'}), 400


def reject_invalid_device_ids():
    """``before_request`` hook: 400 ``invalid_device_id`` when a device-scoped
    path (``/devices/<identifier|device_id>/...``) or the ``X-Device-ID`` header
    carries something that is not a UUID. Runs ahead of auth so a malformed id
    never reaches a lookup, key comparison or DB query.
    """
    view_args = request.view_args or {}
    for argument_name in ('identifier', 'device_id'):
        if argument_name in view_args and not is_valid_device_id(view_args[argument_name]):
            return invalid_device_id_response()
    header_device_id = request.headers.get('X-Device-ID')
    if header_device_id is not None and not is_valid_device_id(header_device_id):
        return invalid_device_id_response()
    return None


def effective_device_id():
    """The device acting in the current request, or None.

    App routes: the device authenticated by ``device_auth_required``. Operator
    routes: always None. An operator is not a device, and ``X-Device-ID`` on an
    operator request is an unauthenticated claim that must never feed
    authorization or audit attribution.
    """
    principal = current_principal()
    if not principal or principal.get('admin'):
        return None
    return principal.get('device_id')


def hash_device_secret(secret):
    """SHA-256 hex of a device secret (V3 §1). The plaintext is never stored."""
    return hashlib.sha256(str(secret).encode('utf-8')).hexdigest()


def dual_accept_enabled():
    """True during the migration window where a missing secret is tolerated."""
    return bool(current_app.config.get('DEVICE_SECRET_DUAL_ACCEPT'))


def _presented_api_key():
    parts = request.headers.get('Authorization', '').split(None, 1)
    if len(parts) == 2 and parts[0] == 'APIKey':
        return parts[1]
    return None


def _authenticate_device():
    """Principal dict for the calling device, or a ``(response, status)`` denial."""
    from match_tracks.models import DeviceSecret

    header_device_id = request.headers.get('X-Device-ID')
    if header_device_id and not is_valid_device_id(header_device_id):
        return invalid_device_id_response()
    device_id = header_device_id.lower() if header_device_id else None

    presented_secret = request.headers.get('X-Device-Secret')
    if presented_secret:
        if not device_id:
            return jsonify({'reason': 'device_auth_required'}), 401
        record = DeviceSecret.objects(device_id=device_id).first()
        # An unknown or erased device spends the budget like a wrong secret, so
        # the 403-vs-429 answer can't reveal which device ids have registered.
        if record is None or not hmac.compare_digest(
                record.secret_hash, hash_device_secret(presented_secret)):
            return wrong_credential_denial((jsonify({'reason': 'device_secret_invalid'}), 403))
        # An erasure that has begun can be finished, also after a revocation.
        if record.revoked_at is not None and record.erasing_at is None:
            return jsonify({'reason': 'device_secret_revoked'}), 403
        return {'device_id': device_id, 'admin': False, 'erasing': record.erasing_at is not None}

    # Migration window: a legacy shared key (or a per-device key) in place of a
    # secret. Never admin, and never valid for a device that has a secret.
    if dual_accept_enabled():
        api_key = _presented_api_key()
        if api_key:
            legacy_keys = current_app.config.get('LEGACY_SHARED_API_KEYS') or ()
            device_keys = current_app.config.get('DEVICE_API_KEYS') or {}
            legacy_device_id = None
            if api_key in legacy_keys and device_id:
                legacy_device_id = device_id
            elif api_key in device_keys and device_id in (None, device_keys[api_key]):
                legacy_device_id = device_keys[api_key]
            elif dev_accept_any_key_enabled() and device_id:
                _warn_dev_mode_once()
                legacy_device_id = device_id
            if legacy_device_id:
                # The legacy key only covers devices that never registered a
                # secret (revoked or not), so registering protects the device.
                if DeviceSecret.objects(device_id=legacy_device_id).first() is not None:
                    return jsonify({'reason': 'device_secret_required'}), 401
                return {'device_id': legacy_device_id, 'admin': False, 'legacy': True}

    # Pre-1.0 apps send only an API key. They take 401 to mean the player was
    # removed from the team, and other errors as a reason to try again later.
    # The answer is the same for every key.
    if _presented_api_key() is not None:
        return jsonify({'reason': 'upgrade_required'}), 426
    return jsonify({'reason': 'device_auth_required'}), 401


def device_auth_required(view_function):
    """Authenticate an app route by ``X-Device-ID`` + ``X-Device-Secret``.

    Sets the principal to ``{'device_id', 'admin': False}`` (plus ``legacy`` when
    admitted by the dual-accept window). The ``Authorization`` header is ignored
    when a valid secret is presented, and an admin key alone is never enough.

    Once the device's erasure has begun, every request gets ``409
    erasure_in_progress``. One that was already running removes what it wrote.
    """
    @wraps(view_function)
    def wrapped(*args, **kwargs):
        started_at = datetime.utcnow()  # before the secret is read, see _erased_meanwhile
        outcome = _authenticate_device()
        if isinstance(outcome, tuple):
            return outcome
        if outcome.get('erasing'):
            return _erasure_in_progress()
        g.device_principal = outcome
        if request.method in ('GET', 'HEAD', 'OPTIONS') or outcome.get('legacy'):
            return view_function(*args, **kwargs)
        try:
            response = view_function(*args, **kwargs)
        except Exception:
            if _erased_meanwhile(outcome['device_id'], started_at):
                return _erasure_in_progress()
            raise
        if _erased_meanwhile(outcome['device_id'], started_at):
            return _erasure_in_progress()
        return response

    return wrapped


def erasure_auth_required(view_function):
    """``device_auth_required`` for the erasure itself, which may be sent again."""
    @wraps(view_function)
    def wrapped(*args, **kwargs):
        outcome = _authenticate_device()
        if isinstance(outcome, tuple):
            return outcome
        g.device_principal = outcome
        return view_function(*args, **kwargs)

    return wrapped


def _erasure_in_progress():
    return jsonify({'reason': 'erasure_in_progress'}), 409


def _erased_meanwhile(device_id, started_at):
    """True when the device's erasure began after ``started_at``; repeats its deletes.

    The erasure marks the secret before it deletes anything, so a request that
    still finds the secret unmarked here wrote its rows in time to be deleted.
    """
    from match_tracks.models import AuditLog, DeviceSecret
    from match_tracks.privacy import erase_device_records

    secret = DeviceSecret.objects(device_id=device_id).first()
    if secret is not None:
        erasing_since = secret.erasing_at
    else:  # finished, if it left its audit entry; a secret can also be deleted by hand
        entry = AuditLog.objects(action='device_deleted', subject_device_id=device_id,
                                 created_at__gte=started_at).first()
        erasing_since = started_at if entry else None
    if erasing_since is None:
        return False
    erase_device_records(device_id, erasing_since)
    return True


def bootstrap_device_denial(identifier):
    """None when an unauthenticated bootstrap call may act for device `identifier`.

    ``X-Device-ID``, when sent, must name the path device; attestation is the
    actual proof.
    """
    header_device_id = request.headers.get('X-Device-ID')
    if header_device_id and header_device_id.lower() != str(identifier).lower():
        return jsonify({'reason': 'not_your_device'}), 403
    return None


def principal_may_read_team(principal, team_code):
    """Return True if `principal` is allowed to read `team_code`'s stats.

    A device may read teams it belongs to: an active device_teams membership
    row (``migrate_v3`` gives V1 default-team members one). Unknown devices and
    admin keys (which do not reach app routes) are denied.
    """
    if not principal:
        return False

    device_id = principal.get('device_id')
    if not device_id:
        return False

    from match_tracks.memberships import is_member  # avoid import cycle
    return is_member(device_id, team_code)
