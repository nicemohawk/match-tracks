"""Apple App Attest *attestation* verification for device-secret issuance.

``verify_attestation`` implements the server-side steps from Apple's
"Validating apps that connect to your server" for the one-time attestation
(not the per-request assertions):

1. CBOR-decode the attestation object (fmt ``apple-appattest``).
2. Validate the ``x5c`` chain (credCert, intermediate) up to the Apple App
   Attest Root CA pinned at ``ATTEST_APPLE_ROOT_CERTS_PATH``.
3. nonce = SHA256(authData || SHA256(challenge)) must equal the value in the
   credCert extension ``1.2.840.113635.100.8.2``.
4. authData (``parse_authenticator_data``): AT flag set, rpIdHash ==
   SHA256(app id), counter == 0, aaguid is the production App Attest AAGUID
   (or a development one only when ATTEST_ALLOW_DEVELOPMENT is on),
   credentialId == key id, COSE key and extensions CBOR decoded with no
   trailing bytes; ``apple_validation_category_01``, when present, must be 1.
5. key id == SHA256(credCert public key, X9.62 uncompressed point).

TODO(Ben): ``ATTEST_APP_ID`` must be ``<10-char Apple Team ID>.<bundle id>``
(e.g. ``ABCDE12345.com.nicemohawk.MatchTracker``). The Team ID is not known to
this repo, so issuance fails closed in prod until it is configured. Also bundle
Apple's App Attest Root CA PEM and point ``ATTEST_APPLE_ROOT_CERTS_PATH`` at it.

NOT implemented here (out of scope for issuance): the Apple receipt
(``attStmt.receipt``) is not validated or stored, and per-request assertion
verification / ``sign_count`` tracking is not wired up yet.
"""

import base64
import hashlib
import io
import os
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from flask import current_app

APPATTEST_NONCE_OID = '1.2.840.113635.100.8.2'
AAGUID_PRODUCTION = b'appattest' + b'\x00' * 7
AAGUID_DEVELOPMENT = b'appattestdevelop'
# Apple's validation guide lists only ``appattestdevelop``, but the sandbox
# environment is widely reported to attest with ``appattestsandbox`` (padded).
# Accepted as development only behind ATTEST_ALLOW_DEVELOPMENT.
AAGUID_SANDBOX = b'appattestsandbox'
DEVELOPMENT_AAGUIDS = (AAGUID_DEVELOPMENT, AAGUID_SANDBOX)
ENVIRONMENT_PRODUCTION = 'production'
ENVIRONMENT_DEVELOPMENT = 'development'

AUTH_DATA_FLAG_ATTESTED_CREDENTIAL = 0x40
AUTH_DATA_FLAG_EXTENSIONS = 0x80
VALIDATION_CATEGORY_KEY = 'apple_validation_category_01'
BUNDLE_VERSION_KEY = 'apple_bundle_version_01'
# apple_validation_category_01: 1 = OS-distributed executable.
VALIDATION_CATEGORY_OS_DISTRIBUTED = 1
MAX_ATTESTATION_BYTES = 64 * 1024

# Stored in place of a real public key when the test-only bypass is active.
UNVERIFIED_PLACEHOLDER_PUBLIC_KEY = 'UNVERIFIED-TEST-ONLY'


class VerifiedAttestation(NamedTuple):
    """What a successful ``verify_attestation`` establishes."""
    public_key_pem: str
    environment: str  # 'production' | 'development' (from the AAGUID)
    validation_category: Optional[int]  # None when the OS did not send it
    bundle_version: Optional[str]
    key_id: Optional[str] = None  # canonical spelling, see canonical_key_id


class AttestationError(Exception):
    """Raised for any attestation that cannot be fully verified."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def attest_unverified_allowed():
    """True when the test-only "skip attestation verification" flag is active.

    Hard-disabled whenever the process runs under ``ENV=prod`` regardless of
    config, mirroring ``ENTITLEMENT_ALLOW_UNVERIFIED`` / ``DEV_ACCEPT_ANY_API_KEY``.
    """
    if os.environ.get('ENV') == 'prod':
        return False
    return bool(current_app.config.get('ATTEST_ALLOW_UNVERIFIED'))


def attest_development_allowed():
    """True when sandbox ("appattestdevelop") attestations are accepted.

    Default off. Such attestations are still fully verified against Apple's
    root; the flag only admits development-signed builds (Xcode installs).
    Hard-disabled whenever the process runs under ``ENV=prod`` regardless of
    config, like ``ATTEST_ALLOW_UNVERIFIED``.
    """
    configured = current_app.config.get('ATTEST_ALLOW_DEVELOPMENT')
    if configured is None:
        configured = os.environ.get('ATTEST_ALLOW_DEVELOPMENT', '0')
    if isinstance(configured, str):
        configured = configured.strip().lower() in ('1', 'true', 'yes')
    if configured and os.environ.get('ENV') == 'prod':
        current_app.logger.warning(
            'ATTEST_ALLOW_DEVELOPMENT is set but ignored under ENV=prod')
        return False
    return bool(configured)


def configured_app_id():
    """``<TeamID>.<bundle id>`` from ``ATTEST_APP_ID``, or None when unset."""
    return current_app.config.get('ATTEST_APP_ID') or os.environ.get('ATTEST_APP_ID') or None


def _decode_base64(value, label):
    if not isinstance(value, str) or not value:
        raise AttestationError(f'{label}_missing')
    normalized = value.strip().replace('-', '+').replace('_', '/')
    normalized += '=' * (-len(normalized) % 4)
    try:
        return base64.b64decode(normalized, validate=True)
    except Exception:
        raise AttestationError(f'{label}_malformed')


def canonical_key_id(key_id_b64):
    """One spelling per key: standard-alphabet, padded base64 of the decoded key id.

    ``_decode_base64`` accepts URL-safe, unpadded and whitespace-wrapped forms,
    so the stored (uniquely indexed) value must be re-encoded or one key could
    back several device ids. iOS already sends this form, so it is unchanged.
    """
    return base64.b64encode(_decode_base64(key_id_b64, 'key_id')).decode('ascii')


def _load_pinned_roots():
    from cryptography import x509

    certs_path = current_app.config.get('ATTEST_APPLE_ROOT_CERTS_PATH')
    if not certs_path or not os.path.exists(certs_path):
        return []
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


def _require_currently_valid(certificate, now=None):
    now = now or datetime.now(timezone.utc)
    if now < certificate.not_valid_before_utc or now > certificate.not_valid_after_utc:
        raise AttestationError('certificate_expired_or_not_yet_valid')


def _require_ca(certificate):
    from cryptography import x509

    try:
        constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
    except Exception:
        raise AttestationError('issuer_missing_basic_constraints')
    if not constraints.ca:
        raise AttestationError('issuer_not_ca')


def _verify_signed_by(certificate, issuer):
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    issuer_key = issuer.public_key()
    try:
        if isinstance(issuer_key, ec.EllipticCurvePublicKey):
            issuer_key.verify(certificate.signature, certificate.tbs_certificate_bytes,
                              ec.ECDSA(certificate.signature_hash_algorithm))
        elif isinstance(issuer_key, rsa.RSAPublicKey):
            issuer_key.verify(certificate.signature, certificate.tbs_certificate_bytes,
                              padding.PKCS1v15(), certificate.signature_hash_algorithm)
        else:
            raise AttestationError('unsupported_issuer_key_type')
    except AttestationError:
        raise
    except Exception:
        raise AttestationError('certificate_signature_invalid')


def _verify_chain(chain, trusted_roots, now=None):
    """chain[0] is the credCert; each cert must be signed by the next, and the
    last by (or be) a pinned root. Every cert must be inside its validity window."""
    for certificate in chain:
        _require_currently_valid(certificate, now)
    for child, issuer in zip(chain, chain[1:]):
        _require_ca(issuer)
        _verify_signed_by(child, issuer)

    top = chain[-1]
    for root in trusted_roots:
        if top.tbs_certificate_bytes == root.tbs_certificate_bytes:
            _require_currently_valid(root, now)
            return
        try:
            _require_currently_valid(root, now)
            _require_ca(root)
            _verify_signed_by(top, root)
            return
        except AttestationError:
            continue
    raise AttestationError('chain_not_anchored_at_pinned_root')


def _der_read(data, offset):
    """Read one DER TLV at `offset` -> (tag, content, next_offset)."""
    if offset + 2 > len(data):
        raise AttestationError('nonce_extension_malformed')
    tag = data[offset]
    length = data[offset + 1]
    offset += 2
    if length & 0x80:
        length_bytes = length & 0x7f
        if length_bytes == 0 or length_bytes > 2 or offset + length_bytes > len(data):
            raise AttestationError('nonce_extension_malformed')
        length = int.from_bytes(data[offset:offset + length_bytes], 'big')
        offset += length_bytes
    if offset + length > len(data):
        raise AttestationError('nonce_extension_malformed')
    return tag, data[offset:offset + length], offset + length


def _extension_nonce(credential_certificate):
    """The 32-byte nonce inside SEQUENCE { [1] { OCTET STRING } }."""
    from cryptography import x509

    try:
        extension = credential_certificate.extensions.get_extension_for_oid(
            x509.ObjectIdentifier(APPATTEST_NONCE_OID))
    except x509.ExtensionNotFound:
        raise AttestationError('nonce_extension_missing')
    raw = getattr(extension.value, 'value', None)
    if not isinstance(raw, (bytes, bytearray)):
        raise AttestationError('nonce_extension_malformed')
    tag, sequence, _ = _der_read(bytes(raw), 0)
    if tag != 0x30:
        raise AttestationError('nonce_extension_malformed')
    tag, tagged, _ = _der_read(sequence, 0)
    if tag != 0xA1:
        raise AttestationError('nonce_extension_malformed')
    tag, nonce, _ = _der_read(tagged, 0)
    if tag != 0x04:
        raise AttestationError('nonce_extension_malformed')
    return nonce


class AuthenticatorData(NamedTuple):
    relying_party_hash: bytes
    flags: int
    counter: int
    aaguid: bytes
    credential_id: bytes
    cose_public_key: dict
    extensions: dict


def _decode_validation_category(value):
    """The category as an int, or raises ``validation_category_malformed``.

    Apple documents ``apple_validation_category_01`` as a UInt32. Its own
    sample attestation carries it as a 4-byte CBOR byte string (little endian,
    ``01 00 00 00``), so both encodings are accepted.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, (bytes, bytearray)) and len(value) == 4:
        return int.from_bytes(bytes(value), 'little')
    raise AttestationError('validation_category_malformed')


def parse_authenticator_data(auth_data):
    """Split App Attest authData:

    rpIdHash(32) | flags(1) | counter(4) | aaguid(16) | credIdLen(2) | credentialId
    | COSE public key (CBOR) | extensions (CBOR map).

    The AT flag (0x40) is required. Trailing bytes after the COSE key must be
    exactly one CBOR map (the extensions); anything else is rejected.
    """
    import cbor2

    if len(auth_data) < 55:
        raise AttestationError('auth_data_too_short')
    flags = auth_data[32]
    if not flags & AUTH_DATA_FLAG_ATTESTED_CREDENTIAL:
        raise AttestationError('auth_data_no_attested_credential')
    credential_id_length = int.from_bytes(auth_data[53:55], 'big')
    credential_id = auth_data[55:55 + credential_id_length]
    if len(credential_id) != credential_id_length:
        raise AttestationError('auth_data_malformed')

    stream = io.BytesIO(auth_data[55 + credential_id_length:])
    decoder = cbor2.CBORDecoder(stream)
    try:
        cose_public_key = decoder.decode()
    except Exception:
        raise AttestationError('cose_key_malformed')
    if not isinstance(cose_public_key, dict):
        raise AttestationError('cose_key_malformed')

    extensions = {}
    if stream.tell() < len(stream.getvalue()):
        # Apple's own sample sets only AT yet carries extensions, so their
        # presence is decided by the bytes, not the ED flag.
        try:
            extensions = decoder.decode()
        except Exception:
            raise AttestationError('extensions_malformed')
        if not isinstance(extensions, dict):
            raise AttestationError('extensions_malformed')
        if stream.tell() != len(stream.getvalue()):
            raise AttestationError('auth_data_trailing_bytes')
    elif flags & AUTH_DATA_FLAG_EXTENSIONS:
        raise AttestationError('extensions_missing')

    return AuthenticatorData(
        relying_party_hash=auth_data[0:32], flags=flags,
        counter=int.from_bytes(auth_data[33:37], 'big'), aaguid=auth_data[37:53],
        credential_id=credential_id, cose_public_key=cose_public_key, extensions=extensions)


def verify_attestation(key_id_b64, attestation_b64, challenge, app_id, now=None,
                       client_data_hash=None):
    """Verify an App Attest attestation; return a ``VerifiedAttestation``
    (credCert public key as PEM, AAGUID environment, validation category and
    bundle version from the authData extensions).

    ``now`` overrides the clock used for certificate validity (tests).
    ``client_data_hash`` overrides SHA256(challenge) as the clientDataHash the
    nonce is bound to (tests only: Apple's published sample passes the raw
    challenge bytes as its clientDataHash instead of hashing them).

    Raises ``AttestationError(reason)`` on any failure (including a missing
    pinned root, an unset app id, or a missing dependency — fail closed).
    """
    try:
        return _verify_attestation(key_id_b64, attestation_b64, challenge, app_id, now,
                                   client_data_hash)
    except AttestationError:
        raise
    except Exception as unexpected_error:  # never let a parser quirk pass as success
        raise AttestationError(f'attestation_unverifiable: {type(unexpected_error).__name__}')


def _verify_attestation(key_id_b64, attestation_b64, challenge, app_id, now=None,
                        client_data_hash=None):
    if not app_id:
        raise AttestationError('app_id_not_configured')
    if not isinstance(challenge, str) or not challenge:
        raise AttestationError('challenge_missing')

    try:
        import cbor2
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        raise AttestationError('verifier_dependencies_unavailable')

    key_id = _decode_base64(key_id_b64, 'key_id')
    attestation_bytes = _decode_base64(attestation_b64, 'attestation')
    if len(attestation_bytes) > MAX_ATTESTATION_BYTES:
        raise AttestationError('attestation_too_large')

    # 1. CBOR structure
    try:
        attestation = cbor2.loads(attestation_bytes)
    except Exception:
        raise AttestationError('attestation_not_cbor')
    if not isinstance(attestation, dict) or attestation.get('fmt') != 'apple-appattest':
        raise AttestationError('unexpected_format')
    statement = attestation.get('attStmt')
    auth_data = attestation.get('authData')
    if not isinstance(statement, dict) or not isinstance(auth_data, (bytes, bytearray)):
        raise AttestationError('attestation_malformed')
    auth_data = bytes(auth_data)
    certificate_blobs = statement.get('x5c')
    if not isinstance(certificate_blobs, list) or len(certificate_blobs) < 2:
        raise AttestationError('x5c_missing')
    try:
        chain = [x509.load_der_x509_certificate(bytes(blob)) for blob in certificate_blobs]
    except Exception:
        raise AttestationError('x5c_malformed')

    # 2. Chain to the pinned Apple root
    trusted_roots = _load_pinned_roots()
    if not trusted_roots:
        raise AttestationError('no_pinned_roots_configured')
    _verify_chain(chain, trusted_roots, now)
    credential_certificate = chain[0]

    # 3. Nonce binds the attestation to our challenge
    client_data_hash = client_data_hash or hashlib.sha256(challenge.encode('utf-8')).digest()
    expected_nonce = hashlib.sha256(auth_data + client_data_hash).digest()
    if _extension_nonce(credential_certificate) != expected_nonce:
        raise AttestationError('nonce_mismatch')

    # 4. authData fields
    parsed = parse_authenticator_data(auth_data)
    if parsed.relying_party_hash != hashlib.sha256(app_id.encode('utf-8')).digest():
        raise AttestationError('app_id_mismatch')
    if parsed.counter != 0:
        raise AttestationError('counter_not_zero')
    if parsed.aaguid in DEVELOPMENT_AAGUIDS:
        # Development-signed builds attest in Apple's sandbox; TestFlight and
        # App Store builds always use production. Off unless explicitly enabled.
        if not attest_development_allowed():
            raise AttestationError('development_attestation_not_allowed')
        environment = ENVIRONMENT_DEVELOPMENT
    elif parsed.aaguid == AAGUID_PRODUCTION:
        environment = ENVIRONMENT_PRODUCTION
    else:
        raise AttestationError('aaguid_invalid')
    if parsed.credential_id != key_id:
        raise AttestationError('credential_id_mismatch')

    # Absent on older OS versions, so absence is allowed; a present category
    # must be "OS-distributed executable" unless development is enabled.
    validation_category = None
    if VALIDATION_CATEGORY_KEY in parsed.extensions:
        validation_category = _decode_validation_category(parsed.extensions[VALIDATION_CATEGORY_KEY])
        if (validation_category != VALIDATION_CATEGORY_OS_DISTRIBUTED
                and not attest_development_allowed()):
            raise AttestationError('validation_category_not_allowed')
    bundle_version = parsed.extensions.get(BUNDLE_VERSION_KEY)
    if bundle_version is not None and not isinstance(bundle_version, str):
        raise AttestationError('bundle_version_malformed')

    # 5. key id is the hash of the credCert public key
    public_key = credential_certificate.public_key()
    public_key_point = public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    if hashlib.sha256(public_key_point).digest() != key_id:
        raise AttestationError('key_id_mismatch')

    return VerifiedAttestation(
        public_key_pem=public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii'),
        environment=environment, validation_category=validation_category,
        bundle_version=bundle_version, key_id=base64.b64encode(key_id).decode('ascii'))
