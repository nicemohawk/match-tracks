"""App Store subscriptions: Plus (device) and Team (per team) entitlements.

A subscription is one ``Entitlement`` row keyed by Apple's
``originalTransactionId``. It is created or refreshed from two Apple-signed
sources, both verified by the same JWS/x5c verifier:

* the device's StoreKit 2 signed transaction (``POST /devices/<id>/receipt``),
  which also links the row to the paying device;
* App Store Server Notifications V2 (``POST /appstore/notifications``), which
  keep status/expiry current even when the app is never opened.

Plus belongs to the device and is only recorded. A Team subscription is
attached by its payer to ONE team they captain/own; every member of that team
then gets Team features (``require_team_features``) while it is active.

Verification is pluggable via ``app.config['ENTITLEMENT_VERIFIER']`` (tests
inject fakes for receipts); the default decodes the JWS and verifies the ES256
signature against an x5c chain that must terminate at a pinned Apple root
(``ENTITLEMENT_APPLE_ROOT_CERTS_PATH``).
"""

import base64
import json
import hmac
import os
from datetime import date, datetime, timedelta

from flask import Blueprint, current_app, jsonify
from mongoengine import NotUniqueError

from match_tracks.auth import (auth, current_principal, device_auth_required,
                               effective_device_id, hash_device_secret,
                               is_valid_device_id)
from match_tracks.json_body import json_object
from match_tracks.memberships import (actor_denial, canonical_team_code,
                                      device_owns_team, log_audit,
                                      principal_owns_team, role_of)
from match_tracks.models import (AppStoreNotification, DeviceSecret,
                                 DeviceTeamMembership, Entitlement, RefusedReceipt, Team)
from match_tracks import payload_limits
from match_tracks.rate_limit import rate_limited

entitlements_blueprint = Blueprint('entitlements', __name__)

TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
DEFAULT_BUNDLE_ID = 'com.nicemohawk.MatchTracker'
EPOCH = datetime(1970, 1, 1)

# Only OUR products grant anything: a valid Apple-signed receipt for another
# app's ".team." product must not unlock features here. One place for the
# product -> kind map; ``ENTITLEMENT_PRODUCT_KINDS`` (dict) extends/overrides
# it and ``ENTITLEMENT_ALLOWED_TEAM_PRODUCT_IDS`` replaces the team products.
DEFAULT_PRODUCT_KINDS = {
    'com.nicemohawk.MatchTracker.plus.yearly': 'plus',
    'com.nicemohawk.MatchTracker.plus.monthly': 'plus',
    'com.nicemohawk.MatchTracker.team.yearly': 'team',
    # Legacy: still verified and honored, no longer offered for sale.
    'com.nicemohawk.MatchTracker.team.monthly': 'team',
}

STATUS_ACTIVE = 'active'
STATUS_GRACE = 'grace'
STATUS_BILLING_RETRY = 'billing_retry'
STATUS_EXPIRED = 'expired'
STATUS_REFUNDED = 'refunded'
STATUS_REVOKED = 'revoked'

LEGACY_REFERENCE_PREFIX = 'legacy-'
# Grandfathered teams (T11-06): the row's ``source`` and ``product_id``.
LEGACY_COMPLIMENTARY_SOURCE = 'legacy_complimentary'
DEFAULT_ALLOWED_ENVIRONMENTS = ('Production', 'Sandbox')
SANDBOX = 'Sandbox'
DEFAULT_SANDBOX_MAX_DAYS = 7

# Apple's marker extensions on StoreKit/App Store signing certificates.
APPLE_STOREKIT_LEAF_OID = '1.2.840.113635.100.6.11.1'
APPLE_STOREKIT_INTERMEDIATE_OID = '1.2.840.113635.100.6.2.1'
# Apple's StoreKit certificates are 1-2 KB of DER (under 3 KB of base64).
MAX_X5C_ENTRY_LENGTH = 8192


def product_kinds():
    """The effective product id -> kind (``plus``|``team``) map."""
    kinds = dict(DEFAULT_PRODUCT_KINDS)
    configured_team_products = current_app.config.get('ENTITLEMENT_ALLOWED_TEAM_PRODUCT_IDS')
    if configured_team_products:
        kinds = {product_id: kind for product_id, kind in kinds.items() if kind != 'team'}
        kinds.update({product_id: 'team' for product_id in configured_team_products})
    kinds.update(current_app.config.get('ENTITLEMENT_PRODUCT_KINDS') or {})
    return kinds


def product_kind(product_id):
    """``plus``, ``team`` or None for a product this app does not sell."""
    return product_kinds().get(product_id)


def allowed_environments():
    """Apple environments whose transactions may grant anything here.

    ``ENTITLEMENT_ALLOWED_ENVIRONMENTS`` (iterable); default Production and
    Sandbox, because App Review purchases in Sandbox against the production
    server at every review. ``ENTITLEMENT_SANDBOX_MAX_DAYS=0`` removes Sandbox.
    """
    configured = current_app.config.get('ENTITLEMENT_ALLOWED_ENVIRONMENTS')
    environments = set(configured) if configured else set(DEFAULT_ALLOWED_ENVIRONMENTS)
    if sandbox_max_days() <= 0:
        environments.discard(SANDBOX)
    return environments


def sandbox_max_days():
    return int(current_app.config.get('ENTITLEMENT_SANDBOX_MAX_DAYS', DEFAULT_SANDBOX_MAX_DAYS))


def _capped_expiry(environment, expires_at, now, original_transaction_id):
    """D14: a free Sandbox purchase (App Review, TestFlight) grants at most
    ``ENTITLEMENT_SANDBOX_MAX_DAYS`` from when it is applied; logged so
    Sandbox grants can be counted."""
    if environment != SANDBOX:
        return expires_at
    current_app.logger.info('sandbox entitlement: originalTransactionId %s applied',
                            original_transaction_id)
    return min(expires_at, now + timedelta(days=sandbox_max_days()))


def expected_bundle_id():
    return current_app.config.get('ENTITLEMENT_BUNDLE_ID', DEFAULT_BUNDLE_ID)


class VerifierUnavailable(Exception):
    """No way to verify signatures in this deployment."""


class InvalidReceipt(Exception):
    """The JWS is structurally invalid or fails verification."""


def _base64url_decode(segment):
    padding = '=' * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _datetime_from_milliseconds(value):
    """Naive-UTC datetime from epoch milliseconds, or None when absent/invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return EPOCH + timedelta(milliseconds=value)


def entitlement_unverified_allowed():
    """True when unsigned receipts are accepted (development only).

    Hard-disabled whenever the process runs under ``ENV=prod`` regardless of
    config, exactly like ``ATTEST_ALLOW_UNVERIFIED`` / ``DEV_ACCEPT_ANY_API_KEY``.
    """
    if os.environ.get('ENV') == 'prod':
        return False
    return bool(current_app.config.get('ENTITLEMENT_ALLOW_UNVERIFIED', False))


def decode_verified_jws(jws_string, require_bundle_id=True):
    """Decode a StoreKit/App Store JWS and verify it; return its claims dict.

    Security model: a JWS is only trusted when its x5c certificate chain
    terminates at a PINNED root certificate loaded from the PEM file(s) at
    ``ENTITLEMENT_APPLE_ROOT_CERTS_PATH`` (deployments bundle Apple's root
    CAs there). Verifying against the leaf certificate alone would trust
    whatever certificate the sender minted, so without pinned roots (or the
    ``cryptography`` package) strict mode refuses with VerifierUnavailable
    rather than pretending to verify. ``ENTITLEMENT_ALLOW_UNVERIFIED=True``
    (development only) skips signature checking entirely.
    """
    try:
        header_segment, payload_segment, signature_segment = jws_string.split('.')
        header = json.loads(_base64url_decode(header_segment))
        payload = json.loads(_base64url_decode(payload_segment))
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise ValueError('JWS header or payload is not an object')
    except (ValueError, KeyError, TypeError, AttributeError) as parse_error:
        raise InvalidReceipt(str(parse_error))

    # Bind the payload to THIS app: an Apple-signed receipt for another
    # bundle must not be replayable here. StoreKit 2 transactions always carry
    # bundleId, so a missing one is rejected too. Payloads that legitimately
    # have none (the notification envelope, whose ``data`` carries it, and
    # renewal info) pass ``require_bundle_id=False``.
    payload_bundle_id = payload.get('bundleId')
    if payload_bundle_id is None:
        if require_bundle_id:
            raise InvalidReceipt('receipt has no bundleId')
    elif payload_bundle_id != expected_bundle_id():
        raise InvalidReceipt(
            f'receipt is for bundle {payload_bundle_id!r}, not this app')

    allow_unverified = entitlement_unverified_allowed()

    if not allow_unverified:
        try:
            from cryptography import x509  # noqa: F401
        except ImportError:
            raise VerifierUnavailable(
                'cryptography package unavailable and unverified receipts are disabled')

        trusted_roots = _load_pinned_root_certificates()
        if not trusted_roots:
            raise VerifierUnavailable(
                'no pinned Apple root certificates configured '
                '(set ENTITLEMENT_APPLE_ROOT_CERTS_PATH) and unverified receipts '
                'are disabled')

        _verify_jws_signature(header, header_segment, payload_segment,
                              signature_segment, trusted_roots)

    return payload


def transaction_from_payload(payload):
    """Normalize verified StoreKit transaction claims.

    Returns ``{'product_id', 'original_transaction_id', 'transaction_id',
    'expires_at' (datetime), 'environment', 'signed_at' (datetime|None),
    'revoked' (bool), 'app_account_token' (lowercase str|None), 'family_shared'
    (bool)}``; raises InvalidReceipt when essentials are missing.
    """
    try:
        product_id = payload['productId']
        original_transaction_id = str(payload['originalTransactionId'])
        expires_at = _datetime_from_milliseconds(payload['expiresDate'])
    except (KeyError, TypeError, ValueError) as parse_error:
        raise InvalidReceipt(f'missing transaction field: {parse_error}')
    if expires_at is None or not isinstance(product_id, str):
        raise InvalidReceipt('malformed transaction')
    transaction_id = payload.get('transactionId')
    app_account_token = payload.get('appAccountToken')
    return {
        'app_account_token': (str(app_account_token).lower() if app_account_token else None),
        'product_id': product_id,
        'original_transaction_id': original_transaction_id,
        'transaction_id': str(transaction_id) if transaction_id is not None else None,
        'expires_at': expires_at,
        'environment': payload.get('environment'),
        'signed_at': _datetime_from_milliseconds(payload.get('signedDate')),
        'revoked': payload.get('revocationDate') is not None,
        'family_shared': payload.get('inAppOwnershipType') == 'FAMILY_SHARED',
    }


def default_jws_verifier(jws_string):
    """Verify a StoreKit 2 signed transaction and return its normalized fields."""
    return transaction_from_payload(decode_verified_jws(jws_string))


def _load_pinned_root_certificates():
    """Load trusted root certificates from ENTITLEMENT_APPLE_ROOT_CERTS_PATH."""
    import os

    from cryptography import x509

    certs_path = current_app.config.get('ENTITLEMENT_APPLE_ROOT_CERTS_PATH')
    if not certs_path or not os.path.exists(certs_path):
        return []

    pem_paths = []
    if os.path.isdir(certs_path):
        pem_paths = [os.path.join(certs_path, name)
                     for name in sorted(os.listdir(certs_path))
                     if name.endswith(('.pem', '.crt', '.cer'))]
    else:
        pem_paths = [certs_path]

    roots = []
    for pem_path in pem_paths:
        with open(pem_path, 'rb') as pem_file:
            data = pem_file.read()
        try:
            roots.extend(x509.load_pem_x509_certificates(data))
        except ValueError:
            try:
                roots.append(x509.load_der_x509_certificate(data))
            except ValueError:
                continue
    return roots


def _verify_jws_signature(header, header_segment, payload_segment,
                          signature_segment, trusted_roots):
    """Verify the x5c chain to a pinned root, then the ES256 JWS signature.

    Beyond raw signatures, every certificate must be inside its validity
    window and every issuer must be a CA (basicConstraints), and the JWS
    ``alg`` is pinned to ES256 — StoreKit 2's only algorithm — to prevent
    algorithm-confusion tricks.
    """
    import base64 as base64_module

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    if header.get('alg') != 'ES256':
        raise InvalidReceipt(f"unsupported JWS alg {header.get('alg')!r}")

    # Shape first, so an unauthenticated caller cannot make us decode and parse
    # an arbitrary number or size of certificates.
    x5c = header.get('x5c')
    if not (isinstance(x5c, list) and len(x5c) in (2, 3)
            and all(isinstance(entry, str) and len(entry) <= MAX_X5C_ENTRY_LENGTH
                    for entry in x5c)):
        raise InvalidReceipt('x5c chain must be leaf + intermediate (+ root)')
    try:
        chain = [x509.load_der_x509_certificate(base64_module.b64decode(entry))
                 for entry in x5c]
    except InvalidReceipt:
        raise
    except Exception as parse_error:
        raise InvalidReceipt(f'malformed x5c chain: {parse_error}')

    _require_app_store_chain_shape(chain)
    for certificate in chain:
        _require_certificate_currently_valid(certificate)

    try:
        # Each certificate must be signed by the next one up (which must be a
        # CA); the last link must be signed by (or be) a pinned root.
        for child, issuer in zip(chain, chain[1:]):
            _require_certificate_authority(issuer)
            _verify_certificate_signature(child, issuer)
        top_of_chain = chain[-1]
        trusted = False
        for root in trusted_roots:
            if top_of_chain.tbs_certificate_bytes == root.tbs_certificate_bytes:
                trusted = True
                break
            try:
                _require_certificate_authority(root)
                _verify_certificate_signature(top_of_chain, root)
                trusted = True
                break
            except Exception:
                continue
        if not trusted:
            raise InvalidReceipt('x5c chain does not terminate at a pinned root')

        leaf_certificate = chain[0]
        signing_input = f'{header_segment}.{payload_segment}'.encode()
        raw_signature = _base64url_decode(signature_segment)
        half = len(raw_signature) // 2
        der_signature = encode_dss_signature(
            int.from_bytes(raw_signature[:half], 'big'),
            int.from_bytes(raw_signature[half:], 'big'))
        leaf_certificate.public_key().verify(
            der_signature, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidReceipt:
        raise
    except Exception as verification_error:
        raise InvalidReceipt(f'signature verification failed: {verification_error}')


def _require_app_store_chain_shape(chain):
    """Raise InvalidReceipt unless `chain` is Apple's StoreKit signing chain.

    Exactly leaf + intermediate (+ the root itself); the leaf carries Apple's
    "App Store Receipt Signing" marker OID and is not a CA; the intermediate
    carries the "WWDR intermediate for App Store" marker OID and is a CA. Any
    other developer certificate that chains to Apple's root (Apple Pay, etc.)
    lacks these and must not be able to sign receipts.
    """
    from cryptography import x509

    if len(chain) not in (2, 3):
        raise InvalidReceipt('x5c chain must be leaf + intermediate (+ root)')
    leaf_certificate, intermediate_certificate = chain[0], chain[1]

    def has_extension(certificate, dotted_oid):
        try:
            certificate.extensions.get_extension_for_oid(x509.ObjectIdentifier(dotted_oid))
            return True
        except x509.ExtensionNotFound:
            return False

    if not has_extension(leaf_certificate, APPLE_STOREKIT_LEAF_OID):
        raise InvalidReceipt('leaf certificate lacks the App Store signing marker')
    if not has_extension(intermediate_certificate, APPLE_STOREKIT_INTERMEDIATE_OID):
        raise InvalidReceipt('intermediate certificate lacks the App Store marker')
    try:
        leaf_is_authority = leaf_certificate.extensions.get_extension_for_class(
            x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        leaf_is_authority = False
    if leaf_is_authority:
        raise InvalidReceipt('leaf certificate must not be a CA')
    _require_certificate_authority(intermediate_certificate)


def _require_certificate_currently_valid(certificate):
    """Raise InvalidReceipt when `certificate` is outside its validity window."""
    now = datetime.utcnow()
    try:  # cryptography >= 42 deprecates the naive properties
        not_before = certificate.not_valid_before_utc.replace(tzinfo=None)
        not_after = certificate.not_valid_after_utc.replace(tzinfo=None)
    except AttributeError:
        not_before = certificate.not_valid_before
        not_after = certificate.not_valid_after
    if now < not_before or now > not_after:
        raise InvalidReceipt('certificate in x5c chain is expired or not yet valid')


def _require_certificate_authority(certificate):
    """Raise InvalidReceipt unless `certificate` is marked as a CA."""
    from cryptography import x509

    try:
        basic_constraints = certificate.extensions.get_extension_for_class(
            x509.BasicConstraints).value
    except Exception:
        raise InvalidReceipt('issuer certificate lacks basicConstraints')
    if not basic_constraints.ca:
        raise InvalidReceipt('issuer certificate is not a CA')


def _verify_certificate_signature(certificate, issuer):
    """Raise unless `certificate` was signed by `issuer`'s key (EC or RSA)."""
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    issuer_public_key = issuer.public_key()
    if isinstance(issuer_public_key, rsa.RSAPublicKey):
        issuer_public_key.verify(
            certificate.signature, certificate.tbs_certificate_bytes,
            padding.PKCS1v15(), certificate.signature_hash_algorithm)
    elif isinstance(issuer_public_key, ec.EllipticCurvePublicKey):
        issuer_public_key.verify(
            certificate.signature, certificate.tbs_certificate_bytes,
            ec.ECDSA(certificate.signature_hash_algorithm))
    else:
        raise InvalidReceipt('unsupported issuer key type in x5c chain')


# --- status model -------------------------------------------------------------

def is_active(entitlement, now=None):
    """Whether the subscription currently grants access.

    ``active`` -> before ``expires_at`` (or no expiry); ``grace`` -> before
    ``grace_until``; every other status is inactive. Legacy rows (no status
    stored) read as ``active`` until their expiry.
    """
    now = now or datetime.utcnow()
    status = entitlement.status or STATUS_ACTIVE
    if status == STATUS_ACTIVE:
        return entitlement.expires_at is None or entitlement.expires_at > now
    if status == STATUS_GRACE:
        return entitlement.grace_until is not None and entitlement.grace_until > now
    return False


def effective_status(entitlement, now=None):
    """The stored status, with a lapsed active/grace reported as ``expired``."""
    status = entitlement.status or STATUS_ACTIVE
    if status in (STATUS_ACTIVE, STATUS_GRACE) and not is_active(entitlement, now):
        return STATUS_EXPIRED
    return status


def entitlement_reference(entitlement):
    """The id the app uses in paths: Apple's originalTransactionId (legacy rows
    that predate it are addressed as ``legacy-<object id>``)."""
    return entitlement.original_transaction_id or f'{LEGACY_REFERENCE_PREFIX}{entitlement.pk}'


def find_entitlement(reference):
    if reference.startswith(LEGACY_REFERENCE_PREFIX):
        try:
            return Entitlement.objects(pk=reference[len(LEGACY_REFERENCE_PREFIX):]).first()
        except Exception:
            return None
    return Entitlement.objects(original_transaction_id=reference).first()


def _kind_of(entitlement):
    # Always from the product map (never the stored field alone): a row for a
    # product this app does not sell grants nothing.
    return product_kind(entitlement.product_id)


def has_active_team_entitlement(device_id):
    """True when the device PAYS for an active subscription to one of OUR team
    products (exact product-id match — never a substring test)."""
    if not device_id:
        return False
    now = datetime.utcnow()
    return any(_kind_of(entitlement) == 'team' and is_active(entitlement, now)
               for entitlement in Entitlement.objects(device_id=device_id.lower()))


# --- team features gate -------------------------------------------------------

def legacy_complimentary_until():
    """When grandfathered teams' complimentary Team features end, or None when off.

    Read from ``LEGACY_TEAM_COMPLIMENTARY_EXPIRES`` (ISO date: the last covered
    day, UTC) on every check, so ops can shorten, extend or remove it with a
    config change alone. ``none`` switches it off; an unparseable value is
    logged and also switches it off (fails closed).
    """
    configured = str(current_app.config.get('LEGACY_TEAM_COMPLIMENTARY_EXPIRES') or 'none').strip()
    if configured.lower() == 'none':
        return None
    try:
        last_day = date.fromisoformat(configured)
    except ValueError:
        current_app.logger.error('LEGACY_TEAM_COMPLIMENTARY_EXPIRES %r is not an ISO date; '
                                 'complimentary Team features are off', configured)
        return None
    return datetime.combine(last_day + timedelta(days=1), datetime.min.time())


def team_features(team_code, now=None):
    """``(active, until)`` for a team's Team features.

    Active while any attached team subscription is active; ``until`` is the
    latest moment such a subscription covers (None when unknown/not active).
    Otherwise a grandfathered team is active until the complimentary period
    ends: a real subscription always takes precedence. An active Production
    subscription also takes precedence over Sandbox ones (D14).
    """
    now = now or datetime.utcnow()
    until = None
    active = False
    production_active = False
    complimentary = False
    if not team_code:
        return False, None
    for entitlement in Entitlement.objects(team_code=team_code):
        if entitlement.source == LEGACY_COMPLIMENTARY_SOURCE:
            complimentary = True
            continue
        if _kind_of(entitlement) != 'team' or not is_active(entitlement, now):
            continue
        if entitlement.environment != SANDBOX and not production_active:
            production_active, until = True, None  # forget Sandbox coverage
        elif entitlement.environment == SANDBOX and production_active:
            continue
        active = True
        covered_until = (entitlement.grace_until if entitlement.status == STATUS_GRACE
                         else entitlement.expires_at)
        if covered_until is not None and (until is None or covered_until > until):
            until = covered_until
    if not active and complimentary:
        complimentary_until = legacy_complimentary_until()
        if complimentary_until is not None and complimentary_until > now:
            return True, complimentary_until
    return active, until


def entitlements_enforced():
    return current_app.config.get('ENTITLEMENTS_ENFORCED', True)


def team_features_summary(team_code):
    """``(team_features: bool, until: datetime|None)`` as the app should show it.

    With enforcement off (dev/test) every team has features.
    """
    if not entitlements_enforced():
        return True, None
    return team_features(team_code)


def require_team_features(team_code):
    """None when the team's Team features are active; else ``(response, 402)``.

    Call AFTER authentication and membership so a non-member still gets 403.
    """
    if not entitlements_enforced():
        return None
    active, _ = team_features(team_code)
    if active:
        return None
    return jsonify({'reason': 'team_subscription_required', 'paywall': 'team'}), 402


# --- JSON ----------------------------------------------------------------------

def _format(value):
    return value.strftime(TIMESTAMP_FORMAT) if value else None


def entitlements_json(device_id):
    """Body of GET entitlements (and the receipt / attach responses)."""
    now = datetime.utcnow()
    rows = list(Entitlement.objects(device_id=device_id))

    plus_rows = [row for row in rows if _kind_of(row) == 'plus']
    team_rows = [row for row in rows if _kind_of(row) == 'team']

    plus = None
    if plus_rows:
        best = max(plus_rows, key=lambda row: (is_active(row, now), row.environment != SANDBOX,
                                               row.expires_at or datetime.min))
        plus = {'product_id': best.product_id,
                'status': effective_status(best, now),
                'expires_at': _format(best.expires_at),
                'environment': best.environment}

    team_subscriptions = []
    for row in sorted(team_rows, key=lambda row: row.expires_at or datetime.min):
        team_subscriptions.append({
            'original_transaction_id': entitlement_reference(row),
            'product_id': row.product_id,
            'status': effective_status(row, now),
            'expires_at': _format(row.expires_at),
            'environment': row.environment,
            'team_code': row.team_code,
        })

    # Pre-v4 shape, kept for older app builds: "does this device pay for Team".
    newest_team_expiry = max((row.expires_at for row in team_rows if row.expires_at),
                             default=None)
    return {
        'plus': plus,
        'team_subscriptions': team_subscriptions,
        'team': {'active': any(is_active(row, now) for row in team_rows),
                 'expires_at': _format(newest_team_expiry)},
    }


# --- attaching a team subscription ----------------------------------------------

def _team_covered_by_other(team_code, entitlement, now):
    """True when a DIFFERENT active team subscription already covers the team.
    Sandbox coverage never blocks a Production subscription (D14)."""
    return any(other.pk != entitlement.pk and _kind_of(other) == 'team'
               and is_active(other, now)
               and (other.environment != SANDBOX or entitlement.environment == SANDBOX)
               for other in Entitlement.objects(team_code=team_code))


def _manageable_teams(device_id):
    """Non-archived teams the device captains or owns."""
    codes = {membership.team_code for membership in DeviceTeamMembership.objects(
        device_id=device_id, role='captain', removed_at=None)}
    codes |= {team.code for team in Team.objects(owner_device_id=device_id)
              if device_owns_team(device_id, team)}
    teams = (Team.objects(code=code).first() for code in sorted(codes))
    return [team for team in teams if team is not None and not team.archived]


def _device_manages(device_id, team):
    return role_of(device_id, team.code) == 'captain' or device_owns_team(device_id, team)


def _caller_manages(team):
    return role_of(effective_device_id(), team.code) == 'captain' or principal_owns_team(team)


def _payer_loses_team(entitlement, payer_device_id):
    """True when the attached team is one `payer_device_id` may not manage."""
    team = Team.objects(code=entitlement.team_code).first() if entitlement.team_code else None
    return team is not None and not _device_manages(payer_device_id, team)


def _detach_if_payer_cannot_manage(entitlement, now):
    """After the payer changed: the team stays attached only if the new payer
    may manage it. Returns whether it was detached."""
    detaches_team = _payer_loses_team(entitlement, entitlement.device_id)
    if detaches_team:
        _detach(entitlement, now)
    return detaches_team


def attached_team_subscriptions(team_code, device_id):
    """The App Store Team subscriptions attached to a team, for an operator,
    each saying whether `device_id` is its payer."""
    return [{'original_transaction_id': entitlement_reference(entitlement),
             'status': effective_status(entitlement),
             'expires_at': _format(entitlement.expires_at),
             'payer_is_new_captain': entitlement.device_id == device_id}
            for entitlement in Entitlement.objects(team_code=team_code)
            if entitlement.source != LEGACY_COMPLIMENTARY_SOURCE and _kind_of(entitlement) == 'team']


def _attach(entitlement, team, now):
    previous_code = entitlement.team_code
    entitlement.team_code = team.code
    entitlement.updated_at = now
    entitlement.save()
    reference = entitlement_reference(entitlement)
    log_audit(team.code, 'team_subscription_attached', detail=f'original_transaction_id={reference}')
    if previous_code:
        log_audit(team.code, 'team_subscription_moved',
                  detail=f'original_transaction_id={reference} from={previous_code}')


def _detach(entitlement, now):
    previous_code = entitlement.team_code
    entitlement.team_code = None
    entitlement.updated_at = now
    entitlement.save()
    log_audit(previous_code, 'team_subscription_detached',
              detail=f'original_transaction_id={entitlement_reference(entitlement)}')


def _auto_attach(entitlement, now):
    """Attach a fresh active team subscription when the payer captains/owns
    exactly one team (and no other active subscription already covers it)."""
    if (entitlement.team_code or _kind_of(entitlement) != 'team'
            or not is_active(entitlement, now)):
        return
    teams = _manageable_teams(entitlement.device_id)
    if len(teams) == 1 and not _team_covered_by_other(teams[0].code, entitlement, now):
        _attach(entitlement, teams[0], now)


# --- applying Apple data ----------------------------------------------------------

def _entitlement_for(product_id, kind, original_transaction_id, environment,
                     app_account_token=None):
    """The row for an originalTransactionId, created (as expired) if unknown.

    Atomic upsert, so concurrent receipt + notification cannot duplicate it.
    """
    insert_fields = {'set_on_insert__product_id': product_id,
                     'set_on_insert__kind': kind,
                     'set_on_insert__status': STATUS_EXPIRED,
                     'set_on_insert__environment': environment}
    if app_account_token:
        insert_fields['set_on_insert__app_account_token'] = app_account_token
    Entitlement.objects(original_transaction_id=original_transaction_id).update_one(
        upsert=True, **insert_fields)
    return Entitlement.objects(original_transaction_id=original_transaction_id).first()


def _is_stale(entitlement, signed_at):
    """True when this payload is not newer than the newest one already applied."""
    return (signed_at is not None and entitlement.last_signed_at is not None
            and signed_at <= entitlement.last_signed_at)


def _save_if_newer(entitlement, signed_at):
    """Write ``entitlement``'s unsaved changes unless a payload signed at or after
    ``signed_at`` was applied since the row was read, then reload it.

    The staleness test and the write are one atomic update, so an older
    receipt racing a newer notification can never restore a refunded or
    expired row (T11-08). Returns whether the changes were written.
    """
    sets, unsets = entitlement._delta()
    query = {'_id': entitlement.pk}
    if signed_at is not None:
        query['$or'] = [{'last_signed_at': None}, {'last_signed_at': {'$lt': signed_at}}]
    update = {operator: fields for operator, fields in (('$set', sets), ('$unset', unsets))
              if fields}
    written = (not update or Entitlement._get_collection().update_one(
        query, update).matched_count == 1)
    entitlement.reload()
    return written


def _receipt_binding_denial(existing, token, device_id):
    """None when device ``device_id`` may submit this transaction, else
    ``(reason, status)``. ``existing`` is the row (or None), ``token`` the
    transaction's lowercase ``appAccountToken`` (or None).

    A token already stored on the row also binds a token-less transaction, so
    stripping the token never opens a claim. A token-less row whose payer was
    erased is not claimable at all (nothing ties it to a device any more); the
    operator payer route restores it (S32-2).
    """
    stored_token = existing.app_account_token if existing is not None else None
    if token and stored_token and token != stored_token:
        return 'account_token_conflict', 409
    binding_token = token or stored_token
    payer = existing.device_id if existing is not None else None
    existing_erased_at = existing.device_erased_at if existing is not None else None
    if binding_token:
        # The token's device may not claim back a row that was moved away from
        # it, by its owner with proof (S12B-1) or by an operator.
        moved_away = existing is not None and existing.payer_moved_by is not None
        if payer == device_id or (binding_token == device_id and not moved_away):
            return None
        return 'account_token_mismatch', 403
    if payer == device_id or (payer is None and existing_erased_at is None):
        return None  # legacy purchase: the first device to submit claims it
    return 'subscription_claimed', 403


def _absorb_legacy_rows(entitlement, now):
    """Fold the payer's pre-v4 rows (no originalTransactionId) for the same
    product into ``entitlement`` (not saved): carry over a team attachment the
    new row lacks, then delete them, so one Apple subscription can never cover
    two teams (T11-04)."""
    legacy_rows = Entitlement.objects(device_id=entitlement.device_id,
                                      product_id=entitlement.product_id,
                                      original_transaction_id=None)
    for legacy_row in legacy_rows:
        if legacy_row.team_code and not entitlement.team_code:
            entitlement.team_code = legacy_row.team_code
            log_audit(legacy_row.team_code, 'team_subscription_attached',
                      detail=(f'original_transaction_id={entitlement.original_transaction_id} '
                              f'absorbed={entitlement_reference(legacy_row)}'))
        elif legacy_row.team_code and legacy_row.team_code != entitlement.team_code:
            log_audit(legacy_row.team_code, 'team_subscription_detached',
                      detail=(f'original_transaction_id={entitlement_reference(legacy_row)} '
                              f'absorbed_into={entitlement.original_transaction_id}'))
        legacy_row.delete()


def _apply_receipt(transaction, device_id, now):
    """Apply a verified receipt from ``device_id``; returns ``(entitlement,
    None)`` or ``(None, (reason, status))`` with nothing stored on a denial."""
    kind = product_kind(transaction['product_id'])
    token = transaction.get('app_account_token')
    existing = Entitlement.objects(
        original_transaction_id=transaction['original_transaction_id']).first()
    denial = _receipt_binding_denial(existing, token, device_id)
    if denial:
        return None, denial

    entitlement = _entitlement_for(transaction['product_id'], kind,
                                   transaction['original_transaction_id'],
                                   transaction['environment'], token)
    if entitlement.device_id is None:
        # Claim the payer atomically: of two racing first submissions only one
        # links, and the other is judged again against the winner (S12B-3).
        claim = {'set__device_id': device_id}
        if not (token or entitlement.app_account_token):
            claim['set__claimed_without_token'] = True
        claimed = Entitlement.objects(pk=entitlement.pk, device_id=None).update_one(**claim)
        entitlement.reload()
        if not claimed:
            denial = _receipt_binding_denial(entitlement, token, device_id)
            if denial:
                return None, denial

    if _is_earlier_transaction(entitlement, transaction):
        current_app.logger.info(
            'receipt for earlier transaction %s of originalTransactionId %s; '
            'access from transaction %s kept', transaction['transaction_id'],
            transaction['original_transaction_id'], entitlement.transaction_id)
    elif not _is_stale(entitlement, transaction['signed_at']):
        if transaction['revoked']:
            status = STATUS_REVOKED
        elif transaction['expires_at'] > now:
            status = STATUS_ACTIVE
        elif entitlement.status in (STATUS_GRACE, STATUS_BILLING_RETRY):
            status = entitlement.status  # renewal trouble Apple already told us about
        else:
            status = STATUS_EXPIRED
        entitlement.status = status
        entitlement.expires_at = transaction['expires_at']
        if status == STATUS_ACTIVE:
            entitlement.grace_until = None
        if status == STATUS_REVOKED:
            entitlement.revoked_at = entitlement.revoked_at or now
        entitlement.transaction_id = transaction['transaction_id']
        entitlement.environment = transaction['environment'] or entitlement.environment
        if transaction['signed_at'] is not None:
            entitlement.last_signed_at = transaction['signed_at']
        entitlement.kind = kind
        entitlement.product_id = transaction['product_id']
        entitlement.updated_at = now
        _save_if_newer(entitlement, transaction['signed_at'])  # reloads the row

    if token and not entitlement.app_account_token and entitlement.device_erased_at is None:
        entitlement.app_account_token = token
    if entitlement.device_id != device_id:
        # Only reached when the binding rules allowed it: the original
        # purchaser (token == device) claiming a row another device had claimed
        # without a token. The team stays attached only if the new payer manages it.
        entitlement.device_id = device_id
        _detach_if_payer_cannot_manage(entitlement, now)
    if is_active(entitlement, now):
        # Judged on the reloaded row, which holds the newest state even when a
        # notification beat this receipt (S20B-1); a lapsed row must not delete
        # a working legacy row (S14-5).
        _absorb_legacy_rows(entitlement, now)
    entitlement.updated_at = now
    entitlement.save()

    _auto_attach(entitlement, now)
    return entitlement, None


def _record_refused_receipt(original_transaction_id, device_id, reason, now):
    """Keep the latest time this device's signed receipt was refused for `reason`."""
    refused = RefusedReceipt.objects(original_transaction_id=original_transaction_id,
                                     device_id=device_id, reason=reason)
    try:
        refused.update_one(upsert=True, set__refused_at=now)
    except NotUniqueError:
        pass  # a concurrent refusal just wrote the same row
    # Erasure deletes the secret, then these rows: one that ran since this
    # request authenticated may have missed this row, which must not outlive it.
    if DeviceSecret.objects(device_id=device_id).first() is None:
        refused.delete()


# SUBMIT a StoreKit receipt
@entitlements_blueprint.route('/devices/<identifier>/receipt', methods=['POST'])
@device_auth_required
@rate_limited('write')
def submit_receipt(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    json_data = json_object()
    jws_string = json_data.get('jws')
    if not jws_string:
        return jsonify({'reason': 'jws_required'}), 400

    verifier = current_app.config.get('ENTITLEMENT_VERIFIER') or default_jws_verifier
    try:
        verified = verifier(jws_string)
    except VerifierUnavailable:
        return jsonify({'reason': 'verifier_unavailable'}), 503
    except Exception:
        return jsonify({'reason': 'invalid_receipt'}), 400

    # Store only products this app sells; a foreign product id — even inside a
    # legitimately signed receipt — grants nothing and is rejected outright.
    if (product_kind(verified.get('product_id')) is None
            or not verified.get('original_transaction_id')
            or verified.get('expires_at') is None):
        return jsonify({'reason': 'invalid_receipt'}), 400

    if verified.get('environment') not in allowed_environments():
        return jsonify({'reason': 'environment_not_allowed'}), 400

    # Family Sharing is off for 1.0 (T11-12): a family member's transaction grants nothing.
    if verified.get('family_shared'):
        current_app.logger.info('receipt for originalTransactionId %s is FAMILY_SHARED; not granted',
                                verified['original_transaction_id'])
        return jsonify({'reason': 'family_shared_not_supported'}), 403

    device_id = str(identifier).lower()
    now = datetime.utcnow()
    original_transaction_id = str(verified['original_transaction_id'])
    _, denial = _apply_receipt({
        'app_account_token': (str(verified['app_account_token']).lower()
                              if verified.get('app_account_token') else None),
        'product_id': verified['product_id'],
        'original_transaction_id': original_transaction_id,
        'transaction_id': verified.get('transaction_id'),
        'expires_at': _capped_expiry(verified.get('environment'), verified['expires_at'],
                                     now, original_transaction_id),
        'environment': verified.get('environment'),
        'signed_at': verified.get('signed_at'),
        'revoked': bool(verified.get('revoked')),
    }, device_id, now)
    if denial:  # always about whose subscription it is (_receipt_binding_denial)
        reason, status = denial
        _record_refused_receipt(original_transaction_id, device_id, reason, now)
        return jsonify({'reason': reason}), status

    return jsonify(entitlements_json(device_id))


# READ entitlements
@entitlements_blueprint.route('/devices/<identifier>/entitlements', methods=['GET'])
@device_auth_required
@rate_limited('read')
def get_entitlements(identifier):
    denial = actor_denial(identifier)
    if denial:
        return denial

    return jsonify(entitlements_json(str(identifier).lower()))


def _payer_entitlement_or_denial(identifier, original_transaction_id):
    """``(entitlement, None)`` for the paying device, else ``(None, denial)``."""
    entitlement = find_entitlement(original_transaction_id)
    if entitlement is None:
        return None, (jsonify({'reason': 'unknown_entitlement'}), 404)
    if entitlement.device_id != str(identifier).lower():
        return None, (jsonify({'reason': 'not_payer'}), 403)
    return entitlement, None


# ATTACH (or move) a team subscription to a team the payer captains/owns
@entitlements_blueprint.route(
    '/devices/<identifier>/entitlements/<original_transaction_id>/team', methods=['PUT'])
@device_auth_required
@rate_limited('write')
def attach_team_subscription(identifier, original_transaction_id):
    denial = actor_denial(identifier)
    if denial:
        return denial
    entitlement, denial = _payer_entitlement_or_denial(identifier, original_transaction_id)
    if denial:
        return denial
    if _kind_of(entitlement) != 'team':
        return jsonify({'reason': 'not_a_team_subscription'}), 400

    presented_code = json_object().get('team_code')
    if not presented_code or not isinstance(presented_code, str):
        return jsonify({'reason': 'team_code_required'}), 400
    team = Team.objects(code=canonical_team_code(presented_code)).first()
    if team is None or not _caller_manages(team):  # no team-existence oracle
        return jsonify({'reason': 'not_team_captain'}), 403

    now = datetime.utcnow()
    if not is_active(entitlement, now):
        return jsonify({'reason': 'entitlement_inactive'}), 409
    if entitlement.team_code == team.code:
        return jsonify(entitlements_json(entitlement.device_id))  # already there
    if _team_covered_by_other(team.code, entitlement, now):
        return jsonify({'reason': 'team_already_covered'}), 409

    _attach(entitlement, team, now)
    return jsonify(entitlements_json(entitlement.device_id))


# DETACH a team subscription from its team
@entitlements_blueprint.route(
    '/devices/<identifier>/entitlements/<original_transaction_id>/team', methods=['DELETE'])
@device_auth_required
@rate_limited('write')
def detach_team_subscription(identifier, original_transaction_id):
    denial = actor_denial(identifier)
    if denial:
        return denial
    entitlement, denial = _payer_entitlement_or_denial(identifier, original_transaction_id)
    if denial:
        return denial
    if entitlement.team_code:
        _detach(entitlement, datetime.utcnow())
    return '', 204


# TRANSFER a subscription to a new device id (reinstall that lost the Keychain, new phone)
@entitlements_blueprint.route(
    '/devices/<identifier>/entitlements/<original_transaction_id>/transfer', methods=['POST'])
@device_auth_required
@rate_limited('write')
def transfer_subscription(identifier, original_transaction_id):
    denial = actor_denial(identifier)
    if denial:
        return denial

    json_data = json_object()
    from_device_id = json_data.get('from_device_id')
    from_device_secret = json_data.get('from_device_secret')
    if not (isinstance(from_device_id, str) and isinstance(from_device_secret, str)
            and from_device_secret):
        return jsonify({'reason': 'transfer_proof_required'}), 400
    if not is_valid_device_id(from_device_id):
        return jsonify({'reason': 'invalid_device_id'}), 400
    from_device_id = from_device_id.lower()
    new_device_id = str(identifier).lower()
    if from_device_id == new_device_id:
        return jsonify({'reason': 'same_device'}), 400

    # Proof first, so a wrong secret reveals nothing about who pays or which
    # originalTransactionIds exist; an unknown one then reads as not_payer (S12B-2).
    record = DeviceSecret.objects(device_id=from_device_id).first()
    if record is None or not hmac.compare_digest(
            record.secret_hash, hash_device_secret(from_device_secret)):
        return jsonify({'reason': 'transfer_proof_invalid'}), 403
    if record.revoked_at is not None:
        return jsonify({'reason': 'device_secret_revoked'}), 403
    entitlement = find_entitlement(original_transaction_id)
    if entitlement is None or entitlement.device_id != from_device_id:
        return jsonify({'reason': 'not_payer'}), 403

    now = datetime.utcnow()
    entitlement.device_id = new_device_id
    entitlement.payer_moved_by = 'transfer'
    entitlement.updated_at = now
    entitlement.save()
    log_audit(entitlement.team_code, 'subscription_transferred',
              detail=(f'original_transaction_id={entitlement_reference(entitlement)} '
                      f'from_device_id={from_device_id}'),
              subject_device_id=new_device_id)
    _detach_if_payer_cannot_manage(entitlement, now)
    return jsonify(entitlements_json(new_device_id))


# OPERATOR reassigns a subscription's payer (admin APIKey only)
@entitlements_blueprint.route(
    '/operator/entitlements/<original_transaction_id>/payer', methods=['POST'])
@auth.login_required
@rate_limited('write')
def operator_reassign_payer(original_transaction_id):
    """Body ``{device_id, reason, dry_run?}``. The only path for a token-less
    purchase claimed by the wrong device, or a transfer whose old secret is lost.

    ``detaches_team`` says whether the team loses the subscription, and
    ``refused_receipts`` when the target device's own receipt for it was refused.
    """
    principal = current_principal()
    if not (principal and principal.get('admin')):
        return jsonify({'reason': 'admin_required'}), 403
    entitlement = find_entitlement(original_transaction_id)
    if entitlement is None:
        return jsonify({'reason': 'unknown_entitlement'}), 404

    json_data = json_object()
    limit_denial = payload_limits.check_strings(json_data, ('reason',))
    if limit_denial:
        return limit_denial
    new_device_id = json_data.get('device_id')
    reason = json_data.get('reason')
    if not (isinstance(new_device_id, str) and is_valid_device_id(new_device_id)):
        return jsonify({'reason': 'invalid_device_id'}), 400
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({'reason': 'reason_required'}), 400
    dry_run = json_data.get('dry_run', False)
    if not isinstance(dry_run, bool):
        return jsonify({'reason': 'invalid_dry_run'}), 400
    new_device_id = new_device_id.lower()

    reference = entitlement_reference(entitlement)
    detaches_team = _payer_loses_team(entitlement, new_device_id)
    answer = {
        'dry_run': dry_run,
        'original_transaction_id': reference,
        'previous_device_id': entitlement.device_id,
        'device_id': new_device_id,
        'team_code': None if detaches_team else entitlement.team_code,
        'detaches_team': detaches_team,
        'refused_receipts': [
            {'reason': refused.reason, 'refused_at': _format(refused.refused_at)}
            for refused in RefusedReceipt.objects(
                original_transaction_id=reference, device_id=new_device_id).order_by('-refused_at')],
    }
    if dry_run:
        return jsonify(answer)

    operator = (current_app.config.get('API_TOKENS') or {}).get(principal.get('key'), 'admin')
    now = datetime.utcnow()
    entitlement.device_id = new_device_id
    # Moved back to the device that bought it, the row is as if never moved.
    entitlement.payer_moved_by = (
        None if new_device_id == entitlement.app_account_token else 'operator')
    entitlement.updated_at = now
    entitlement.save()
    log_audit(entitlement.team_code, 'subscription_payer_reassigned',
              detail=(f'original_transaction_id={reference} '
                      f'from_device_id={answer["previous_device_id"]} '
                      f'operator={operator} reason={reason}'),
              subject_device_id=new_device_id)
    detached = _detach_if_payer_cannot_manage(entitlement, now)
    return jsonify({**answer, 'team_code': entitlement.team_code, 'detaches_team': detached})


# --- App Store Server Notifications V2 --------------------------------------------

# Notification types that change an entitlement. Every other type (TEST,
# SUMMARY, DID_CHANGE_RENEWAL_PREF, OFFER_REDEEMED, PRICE_INCREASE, ...) is
# logged, recorded and acknowledged with 200 so Apple does not retry it.
HANDLED_NOTIFICATION_TYPES = frozenset({
    'SUBSCRIBED', 'DID_RENEW', 'EXPIRED', 'GRACE_PERIOD_EXPIRED', 'DID_FAIL_TO_RENEW',
    'REFUND', 'REVOKE', 'REFUND_REVERSED', 'RENEWAL_EXTENDED', 'DID_CHANGE_RENEWAL_STATUS',
})

# Outcome of a handled notification about an earlier, superseded transaction.
EARLIER_TRANSACTION_OUTCOMES = {
    'REFUND': 'earlier_transaction_refunded',
    'REFUND_REVERSED': 'earlier_transaction_reversed',
    'REVOKE': 'earlier_transaction_revoked',
}


def _apply_notification(entitlement, notification_type, subtype, transaction,
                        renewal_info, now):
    """Mutate ``entitlement`` (not saved) for one HANDLED notification type."""
    expires_at = transaction['expires_at']
    still_valid = expires_at > now

    if notification_type in ('SUBSCRIBED', 'DID_RENEW'):
        entitlement.status = STATUS_ACTIVE
        entitlement.expires_at = expires_at
        entitlement.grace_until = None
        entitlement.revoked_at = None
    elif notification_type == 'EXPIRED' or notification_type == 'GRACE_PERIOD_EXPIRED':
        entitlement.status = STATUS_EXPIRED
        entitlement.expires_at = expires_at
        entitlement.grace_until = None
    elif notification_type == 'DID_FAIL_TO_RENEW':
        entitlement.expires_at = expires_at
        if subtype == 'GRACE_PERIOD':
            entitlement.status = STATUS_GRACE
            entitlement.grace_until = _datetime_from_milliseconds(
                (renewal_info or {}).get('gracePeriodExpiresDate'))
        else:
            entitlement.status = STATUS_BILLING_RETRY
            entitlement.grace_until = None
    elif notification_type in ('REFUND', 'REVOKE'):
        entitlement.status = (STATUS_REFUNDED if notification_type == 'REFUND'
                              else STATUS_REVOKED)
        entitlement.expires_at = expires_at
        entitlement.revoked_at = now
    elif notification_type == 'REFUND_REVERSED':
        entitlement.status = STATUS_ACTIVE if still_valid else STATUS_EXPIRED
        entitlement.expires_at = expires_at
        entitlement.grace_until = None
        entitlement.revoked_at = None
    elif notification_type == 'RENEWAL_EXTENDED':
        entitlement.expires_at = expires_at
        if entitlement.status in (STATUS_ACTIVE, STATUS_EXPIRED):
            entitlement.status = STATUS_ACTIVE if still_valid else STATUS_EXPIRED
    elif notification_type == 'DID_CHANGE_RENEWAL_STATUS':
        if entitlement.expires_at is None:  # first sight of this subscription
            entitlement.status = STATUS_ACTIVE if still_valid else STATUS_EXPIRED
            entitlement.expires_at = expires_at
        if subtype == 'AUTO_RENEW_ENABLED':
            entitlement.auto_renew = True
        elif subtype == 'AUTO_RENEW_DISABLED':
            entitlement.auto_renew = False

    if (renewal_info and notification_type != 'DID_CHANGE_RENEWAL_STATUS'
            and renewal_info.get('autoRenewStatus') in (0, 1)):
        entitlement.auto_renew = bool(renewal_info['autoRenewStatus'])


def _is_earlier_transaction(entitlement, transaction):
    """True when ``transaction`` is not the one the row now grants from AND it
    ended before the stored expiry: a past period. A receipt or notification
    for it (refunded, reversed, revoked or just re-signed) never regresses the
    row's status, expiry, transaction, product or kind (T11-11, S20A-1, S20A-2).

    When in doubt (no stored transaction id or expiry, or the transaction runs
    as long as the current one) it applies, so a newer transaction still
    renews and a refund of the current one still revokes. A refunded or
    revoked row grants nothing to protect, so a resubscription whose first
    period ends before the refunded one's expiry still applies (S22-1).
    """
    transaction_id = transaction['transaction_id']
    return (entitlement.status not in (STATUS_REFUNDED, STATUS_REVOKED)
            and transaction_id is not None and entitlement.transaction_id is not None
            and transaction_id != entitlement.transaction_id
            and entitlement.expires_at is not None
            and transaction['expires_at'] < entitlement.expires_at)


def _record_notification(notification_uuid, notification_type, subtype,
                         original_transaction_id, signed_at, environment):
    from mongoengine import NotUniqueError
    try:
        AppStoreNotification(
            notification_uuid=notification_uuid, notification_type=notification_type,
            subtype=subtype, original_transaction_id=original_transaction_id,
            signed_date=signed_at, environment=environment).save(force_insert=True)
    except NotUniqueError:
        pass  # a concurrent duplicate recorded it first


def _notification_environment_outcome(notification_uuid, environment, original_transaction_id):
    """``'recorded'`` when the notification may be applied, else the reason it is
    only recorded: an environment this server does not honor, or one that
    differs from the environment already stored for that subscription."""
    if environment not in allowed_environments():
        reason = 'environment_not_allowed'
    else:
        known_row = Entitlement.objects(
            original_transaction_id=original_transaction_id).first()
        if known_row is None or not known_row.environment or known_row.environment == environment:
            return 'recorded'
        reason = 'environment_mismatch'
    current_app.logger.warning(
        'appstore notification %s: %s (%r) for originalTransactionId %s; not applied',
        notification_uuid, reason, environment, original_transaction_id)
    return reason


# RECEIVE an App Store Server Notification V2 (public: Apple signs, we verify)
@entitlements_blueprint.route('/appstore/notifications', methods=['POST'])
@rate_limited('appstore', unauthenticated=True)
def receive_appstore_notification():
    signed_payload = json_object().get('signedPayload')
    if not signed_payload or not isinstance(signed_payload, str):
        return jsonify({'reason': 'signed_payload_required'}), 400

    try:
        payload = decode_verified_jws(signed_payload, require_bundle_id=False)
        notification_uuid = payload.get('notificationUUID')
        notification_type = payload.get('notificationType')
        if not notification_uuid or not notification_type:
            raise InvalidReceipt('notification lacks a uuid or type')
        subtype = payload.get('subtype')
        signed_at = _datetime_from_milliseconds(payload.get('signedDate'))
        data = payload.get('data') or {}
        # Summary notifications (RENEWAL_EXTENSION/SUMMARY) carry ``summary``,
        # not ``data``; either way this app's bundleId is required.
        bundle_id = (data or payload.get('summary') or {}).get('bundleId')
        if bundle_id != expected_bundle_id():
            return jsonify({'reason': 'wrong_bundle'}), 400

        transaction = None
        if data.get('signedTransactionInfo'):
            transaction = transaction_from_payload(
                decode_verified_jws(data['signedTransactionInfo']))
        renewal_info = (decode_verified_jws(data['signedRenewalInfo'], require_bundle_id=False)
                        if data.get('signedRenewalInfo') else None)
    except VerifierUnavailable:
        return jsonify({'reason': 'verifier_unavailable'}), 503  # Apple retries
    except InvalidReceipt:
        return jsonify({'reason': 'invalid_notification'}), 400

    if AppStoreNotification.objects(notification_uuid=notification_uuid).first():
        return jsonify({'status': 'duplicate'}), 200

    environment = data.get('environment') or (transaction or {}).get('environment')
    original_transaction_id = (transaction or {}).get('original_transaction_id')
    outcome = 'recorded'

    kind = product_kind(transaction['product_id']) if transaction else None
    if (notification_type in HANDLED_NOTIFICATION_TYPES and transaction is not None
            and kind is not None):
        now = datetime.utcnow()
        token = transaction.get('app_account_token')
        outcome = _notification_environment_outcome(
            notification_uuid, environment, original_transaction_id)
        if outcome == 'recorded' and transaction.get('family_shared'):
            current_app.logger.info(
                'appstore notification %s: FAMILY_SHARED transaction for '
                'originalTransactionId %s; not applied', notification_uuid,
                original_transaction_id)
            outcome = 'family_shared_not_supported'
    if (outcome == 'recorded' and notification_type in HANDLED_NOTIFICATION_TYPES
            and transaction is not None and kind is not None):
        transaction['expires_at'] = _capped_expiry(environment, transaction['expires_at'],
                                                   now, original_transaction_id)
        entitlement = _entitlement_for(transaction['product_id'], kind,
                                       original_transaction_id, environment, token)
        if token and entitlement.app_account_token and token != entitlement.app_account_token:
            # Apple-signed, so not an attack on us to retry: log, record, ack.
            current_app.logger.warning(
                'appstore notification %s: appAccountToken differs from the one bound '
                'to originalTransactionId %s; not applied',
                notification_uuid, original_transaction_id)
            outcome = 'token_conflict'
        elif _is_stale(entitlement, signed_at):
            outcome = 'stale'
        elif _is_earlier_transaction(entitlement, transaction):
            current_app.logger.warning(
                'appstore notification %s: %s of earlier transaction %s for '
                'originalTransactionId %s; access from transaction %s kept',
                notification_uuid, notification_type, transaction['transaction_id'],
                original_transaction_id, entitlement.transaction_id)
            outcome = EARLIER_TRANSACTION_OUTCOMES.get(notification_type,
                                                       'earlier_transaction_ignored')
        else:
            if (token and not entitlement.app_account_token and entitlement.device_id is None
                    and entitlement.device_erased_at is None):
                entitlement.app_account_token = token
            _apply_notification(entitlement, notification_type, subtype,
                                transaction, renewal_info, now)
            entitlement.transaction_id = transaction['transaction_id']
            entitlement.kind = kind
            entitlement.product_id = transaction['product_id']
            entitlement.environment = environment or entitlement.environment
            if signed_at is not None:
                entitlement.last_signed_at = signed_at
            entitlement.updated_at = now
            outcome = 'applied' if _save_if_newer(entitlement, signed_at) else 'stale'

    if notification_type not in HANDLED_NOTIFICATION_TYPES:
        current_app.logger.info(
            'appstore notification %s: %s/%s is not handled; acknowledged unchanged',
            notification_uuid, notification_type, subtype)
    _record_notification(notification_uuid, notification_type, subtype,
                         original_transaction_id, signed_at, environment)
    return jsonify({'status': outcome}), 200
