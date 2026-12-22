"""Device credentials: App Attest issuance, secret enforcement, rotate/revoke.

Attestation verification is exercised against a synthetic Apple-shaped chain
(self-made root + intermediate + credCert) pinned via
ATTEST_APPLE_ROOT_CERTS_PATH, so the real verifier runs without Apple's CA.
"""

import base64
import datetime
import hashlib
import pathlib

import cbor2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from match_tracks import attest
from match_tracks.models import DeviceChallenge, DeviceSecret
from tests.conftest import STANDARD_DEVICE_ID

DEVICE = '22222222-2222-4222-8222-222222222222'
APP_ID = 'ABCDE12345.com.nicemohawk.MatchTracker'


# --- issuance: challenge -> secret ----------------------------------------

def test_challenge_then_issue_happy_path(bare_client, device_key):
    headers = device_key('k-issue', DEVICE)
    challenge_response = bare_client.get('/devices/challenge', headers=headers)
    assert challenge_response.status_code == 200
    challenge = challenge_response.get_json()['challenge']
    assert challenge_response.get_json()['expires_at']
    assert DeviceChallenge.objects(challenge=challenge).first() is not None

    issued = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                              json={'key_id': 'abc', 'attestation': 'x', 'challenge': challenge})
    assert issued.status_code == 201
    record = DeviceSecret.objects(device_id=DEVICE).first()
    assert record.attest_key_id == 'abc='  # canonical (padded) spelling
    assert record.attest_public_key == attest.UNVERIFIED_PLACEHOLDER_PUBLIC_KEY
    assert DeviceChallenge.objects(challenge=challenge).first() is None  # consumed


def test_challenge_replay_is_409(bare_client, device_key):
    headers = device_key('k-replay', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    body = {'key_id': 'abc', 'attestation': 'x', 'challenge': challenge}
    assert bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json=body).status_code == 201
    DeviceSecret.objects(device_id=DEVICE).delete()
    replay = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json=body)
    assert replay.status_code == 409
    assert replay.get_json()['reason'] == 'challenge_invalid_or_used'


def test_challenge_bound_to_requesting_device(bare_client, device_key):
    issuer = device_key('k-a', DEVICE)
    other_device = '33333333-3333-4333-8333-333333333333'
    other = device_key('k-b', other_device)
    challenge = bare_client.get('/devices/challenge', headers=issuer).get_json()['challenge']
    stolen = bare_client.post(f'/devices/{other_device}/secret', headers=other,
                              json={'key_id': 'k', 'attestation': 'x', 'challenge': challenge})
    assert stolen.status_code == 409


def test_issue_racing_a_concurrent_issuance_is_409_and_keeps_the_first_row(
        bare_client, device_key, monkeypatch):
    """S02 race: a row created between the existence check and the save must not
    be silently replaced."""
    from match_tracks import memberships
    headers = device_key('k-race', DEVICE)
    real_verification = memberships._verified_attestation

    def verification_that_loses_the_race(identifier_device_id, body):
        outcome = real_verification(identifier_device_id, body)
        DeviceSecret(device_id=DEVICE, secret_hash='winner-hash').save()
        return outcome

    monkeypatch.setattr(memberships, '_verified_attestation', verification_that_loses_the_race)
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={})
    assert response.status_code == 409
    assert response.get_json()['reason'] == 'secret_already_issued'
    assert DeviceSecret.objects(device_id=DEVICE).first().secret_hash == 'winner-hash'


def test_issue_requires_attestation_when_bypass_off(app, bare_client, device_key):
    app.config['ATTEST_ALLOW_UNVERIFIED'] = False
    headers = device_key('k-req', DEVICE)
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'attestation_required'


def test_issue_fails_closed_without_app_id(app, bare_client, device_key):
    app.config['ATTEST_ALLOW_UNVERIFIED'] = False
    app.config['ATTEST_APP_ID'] = None
    headers = device_key('k-noapp', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                json={'key_id': 'k', 'attestation': 'x', 'challenge': challenge})
    assert response.status_code == 503


def test_unverified_bypass_hard_disabled_in_prod(app, monkeypatch):
    app.config['ATTEST_ALLOW_UNVERIFIED'] = True
    monkeypatch.setenv('ENV', 'prod')
    with app.app_context():
        assert attest.attest_unverified_allowed() is False


def test_issue_still_requires_actor_check(bare_client, device_key):
    headers = device_key('k-actor', DEVICE)
    response = bare_client.post('/devices/44444444-4444-4444-8444-444444444444/secret',
                                headers=headers, json={})
    assert response.status_code == 403


# --- enforcement ------------------------------------------------------------

def test_secret_required_when_dual_accept_off(bare_client, device_key):
    headers = device_key('k-enf', STANDARD_DEVICE_ID)
    response = bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=headers)
    assert response.status_code == 401
    assert response.get_json()['reason'] == 'device_auth_required'


def test_secret_accepted_with_fixture_headers(bare_client, device_key, issue_device_secret):
    headers = device_key('k-ok', STANDARD_DEVICE_ID)
    headers['X-Device-Secret'] = issue_device_secret(STANDARD_DEVICE_ID)
    assert bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=headers).status_code == 200


def test_missing_secret_allowed_when_dual_accept_on(app, bare_client, device_key):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    headers = {**device_key('k-dual', STANDARD_DEVICE_ID), 'Authorization': 'APIKey k-dual'}
    assert bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=headers).status_code == 200


def test_presented_secret_always_validated_under_dual_accept(app, bare_client, device_key,
                                                               issue_device_secret):
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    issue_device_secret(STANDARD_DEVICE_ID)
    headers = {**device_key('k-dual2', STANDARD_DEVICE_ID), 'Authorization': 'APIKey k-dual2'}
    headers['X-Device-Secret'] = 'wrong'
    response = bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=headers)
    assert response.status_code == 403


def test_admin_key_alone_rejected_on_app_route(bare_client, admin_headers):
    response = bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=admin_headers)
    assert response.status_code == 426


def test_admin_key_with_valid_device_secret_passes(bare_client, admin_headers, device_secret_headers):
    headers = {**admin_headers, **device_secret_headers(STANDARD_DEVICE_ID)}
    assert bare_client.get(f'/devices/{STANDARD_DEVICE_ID}/teams', headers=headers).status_code == 200


@pytest.mark.parametrize('method,path', [
    ('get', '/devices/{d}/sessions/'), ('get', '/devices/{d}/fields/'),
    ('get', '/devices/{d}/matches'), ('post', '/devices/{d}/live'),
    ('post', '/devices/{d}/receipt'), ('get', '/devices/{d}/entitlements'),
    ('post', '/devices/{d}/consent'), ('delete', '/devices/{d}'),
    ('put', '/devices/{d}/player'), ('get', '/devices/{d}/'), ('put', '/devices/{d}/'),
    ('post', '/devices/{d}/teams'), ('get', '/devices/{d}/teams'),
])
def test_every_device_route_rejects_admin_without_secret(bare_client, admin_headers, method, path):
    response = getattr(bare_client, method)(path.format(d=STANDARD_DEVICE_ID),
                                            headers=admin_headers, json={})
    assert response.status_code == 426, path


# --- rotation / revocation ----------------------------------------------------

def test_rotate_invalidates_old_secret(bare_client, device_key):
    headers = device_key('k-rot', DEVICE)
    old = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={}).get_json()['secret']
    rotated = bare_client.post(f'/devices/{DEVICE}/secret/rotate',
                               headers={**headers, 'X-Device-Secret': old})
    assert rotated.status_code == 200
    new = rotated.get_json()['secret']
    assert new != old
    assert DeviceSecret.objects(device_id=DEVICE).first().rotated_at is not None

    stale = bare_client.get(f'/devices/{DEVICE}/teams', headers={**headers, 'X-Device-Secret': old})
    assert stale.status_code == 403
    fresh = bare_client.get(f'/devices/{DEVICE}/teams', headers={**headers, 'X-Device-Secret': new})
    assert fresh.status_code == 200


def test_rotate_requires_current_secret(bare_client, device_key):
    headers = device_key('k-rot2', DEVICE)
    bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={})
    assert bare_client.post(f'/devices/{DEVICE}/secret/rotate', headers=headers).status_code == 401
    wrong = bare_client.post(f'/devices/{DEVICE}/secret/rotate',
                             headers={**headers, 'X-Device-Secret': 'nope'})
    assert wrong.status_code == 403


def test_rotate_by_fresh_attestation_is_refused(bare_client, device_key):
    """S09-01: a lost secret is not recoverable by re-attesting (anyone with the
    app can attest for a claimed device id)."""
    headers = device_key('k-rot3', DEVICE)
    original = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                json={}).get_json()['secret']
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    response = bare_client.post(f'/devices/{DEVICE}/secret/rotate', headers=headers,
                                json={'key_id': 'k', 'attestation': 'x', 'challenge': challenge})
    assert response.status_code == 401
    record = DeviceSecret.objects(device_id=DEVICE).first()
    assert record.rotated_at is None
    from match_tracks.auth import hash_device_secret
    assert record.secret_hash == hash_device_secret(original)


def test_rotate_another_devices_path_with_own_secret_is_403(bare_client, device_key):
    headers = device_key('k-rot4', DEVICE)
    secret = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                              json={}).get_json()['secret']
    victim = '33333333-3333-4333-8333-333333333333'
    response = bare_client.post(f'/devices/{victim}/secret/rotate',
                                headers={**headers, 'X-Device-Secret': secret})
    assert response.status_code == 403


def test_revoke_then_403(bare_client, device_key, admin_headers):
    headers = device_key('k-rev', DEVICE)
    secret = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={}).get_json()['secret']
    device_headers = {**headers, 'X-Device-Secret': secret}
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=device_headers).status_code == 200

    assert bare_client.delete(f'/devices/{DEVICE}/secret', headers=device_headers).status_code == 401
    assert bare_client.delete(f'/devices/{DEVICE}/secret', headers=admin_headers).status_code == 204
    assert DeviceSecret.objects(device_id=DEVICE).first().revoked_at is not None

    denied = bare_client.get(f'/devices/{DEVICE}/teams', headers=device_headers)
    assert denied.status_code == 403
    assert denied.get_json()['reason'] == 'device_secret_revoked'
    assert bare_client.post(f'/devices/{DEVICE}/secret/rotate',
                            headers=device_headers).status_code == 403


def test_revoked_denied_even_under_dual_accept_without_secret(app, bare_client, device_key, admin_headers):
    headers = device_key('k-rev2', DEVICE)
    bare_client.post(f'/devices/{DEVICE}/secret', headers=headers, json={})
    bare_client.delete(f'/devices/{DEVICE}/secret', headers=admin_headers)
    app.config['DEVICE_SECRET_DUAL_ACCEPT'] = True
    assert bare_client.get(f'/devices/{DEVICE}/teams', headers=headers).status_code == 401


# --- real attestation verification against a synthetic chain ------------------

def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _der_nonce_extension(nonce):
    inner = b'\x04\x20' + nonce
    tagged = b'\xa1' + bytes([len(inner)]) + inner
    return b'\x30' + bytes([len(tagged)]) + tagged


def _cose_public_key(public_key):
    numbers = public_key.public_numbers()
    return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, 'big'),
                        -3: numbers.y.to_bytes(32, 'big')})


def _build_attestation(challenge, *, app_id=APP_ID, counter=0, aaguid=attest.AAGUID_PRODUCTION,
                       tamper_nonce=False, root_override=None, expired_leaf=False,
                       flags=0x40, extensions=None, trailing=b''):
    now = datetime.datetime.now(datetime.timezone.utc)
    root_key = ec.generate_private_key(ec.SECP384R1())
    inter_key = ec.generate_private_key(ec.SECP384R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())

    def issue(subject, public_key, issuer_name, signer, ca, not_after=None, extra=None):
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer_name)
                   .public_key(public_key).serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(not_after or now + datetime.timedelta(days=30))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if extra:
            builder = builder.add_extension(*extra)
        return builder.sign(signer, hashes.SHA384())

    root = issue(_name('Test Root'), root_key.public_key(), _name('Test Root'), root_key, True)
    inter = issue(_name('Test Inter'), inter_key.public_key(), _name('Test Root'), root_key, True)

    key_point = leaf_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    key_id = hashlib.sha256(key_point).digest()
    auth_data = (hashlib.sha256(app_id.encode()).digest() + bytes([flags]) + counter.to_bytes(4, 'big')
                 + aaguid + len(key_id).to_bytes(2, 'big') + key_id
                 + _cose_public_key(leaf_key.public_key())
                 + (cbor2.dumps(extensions) if extensions is not None else b'') + trailing)
    nonce = hashlib.sha256(auth_data + hashlib.sha256(challenge.encode()).digest()).digest()
    if tamper_nonce:
        nonce = bytes(32)
    leaf = issue(_name('Leaf'), leaf_key.public_key(), _name('Test Inter'), inter_key, False,
                 not_after=(now - datetime.timedelta(hours=1)) if expired_leaf else None,
                 extra=(x509.UnrecognizedExtension(
                     x509.ObjectIdentifier(attest.APPATTEST_NONCE_OID),
                     _der_nonce_extension(nonce)), False))
    attestation = cbor2.dumps({
        'fmt': 'apple-appattest',
        'attStmt': {'x5c': [leaf.public_bytes(serialization.Encoding.DER),
                            inter.public_bytes(serialization.Encoding.DER)], 'receipt': b''},
        'authData': auth_data})
    pinned = root_override or root
    return (base64.b64encode(key_id).decode(), base64.b64encode(attestation).decode(),
            pinned.public_bytes(serialization.Encoding.PEM), leaf_key)


@pytest.fixture()
def pinned_app(app, tmp_path):
    def configure(root_pem):
        path = tmp_path / 'root.pem'
        path.write_bytes(root_pem)
        app.config['ATTEST_APPLE_ROOT_CERTS_PATH'] = str(path)
        app.config['ATTEST_APP_ID'] = APP_ID
        app.config['ATTEST_ALLOW_UNVERIFIED'] = False
        app.config['ATTEST_ALLOW_DEVELOPMENT'] = False
    return configure


def test_verify_attestation_accepts_valid_chain(app, pinned_app):
    key_id, attestation, root_pem, leaf_key = _build_attestation('challenge-1')
    pinned_app(root_pem)
    with app.app_context():
        verified = attest.verify_attestation(key_id, attestation, 'challenge-1', APP_ID)
    pem = verified.public_key_pem
    expected = leaf_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    assert pem == expected


@pytest.mark.parametrize('kwargs,challenge,reason', [
    ({'tamper_nonce': True}, 'c', 'nonce_mismatch'),
    ({'app_id': 'OTHER.app'}, 'c', 'app_id_mismatch'),
    ({'counter': 1}, 'c', 'counter_not_zero'),
    ({'aaguid': b'x' * 16}, 'c', 'aaguid_invalid'),
    ({'expired_leaf': True}, 'c', 'certificate_expired_or_not_yet_valid'),
    ({}, 'different-challenge', 'nonce_mismatch'),
])
def test_verify_attestation_rejects(app, pinned_app, kwargs, challenge, reason):
    key_id, attestation, root_pem, _ = _build_attestation('c', **kwargs)
    pinned_app(root_pem)
    with app.app_context(), pytest.raises(attest.AttestationError) as failure:
        attest.verify_attestation(key_id, attestation, challenge, APP_ID)
    assert failure.value.reason == reason


def test_development_attestation_rejected_by_default(app, pinned_app):
    key_id, attestation, root_pem, _ = _build_attestation(
        'c', aaguid=attest.AAGUID_DEVELOPMENT)
    pinned_app(root_pem)
    with app.app_context(), pytest.raises(attest.AttestationError) as failure:
        attest.verify_attestation(key_id, attestation, 'c', APP_ID)
    assert failure.value.reason == 'development_attestation_not_allowed'


def test_development_attestation_accepted_when_flag_on(app, pinned_app):
    key_id, attestation, root_pem, _ = _build_attestation(
        'c', aaguid=attest.AAGUID_DEVELOPMENT)
    pinned_app(root_pem)
    app.config['ATTEST_ALLOW_DEVELOPMENT'] = True
    with app.app_context():
        assert attest.verify_attestation(key_id, attestation, 'c', APP_ID)


def test_production_attestation_accepted_with_development_flag_on(app, pinned_app):
    key_id, attestation, root_pem, _ = _build_attestation('c')
    pinned_app(root_pem)
    app.config['ATTEST_ALLOW_DEVELOPMENT'] = True
    with app.app_context():
        assert attest.verify_attestation(key_id, attestation, 'c', APP_ID)


def test_verify_attestation_rejects_wrong_root(app, pinned_app):
    _, _, other_root_pem, _ = _build_attestation('c')
    key_id, attestation, _, _ = _build_attestation('c')
    pinned_app(other_root_pem)
    with app.app_context(), pytest.raises(attest.AttestationError) as failure:
        attest.verify_attestation(key_id, attestation, 'c', APP_ID)
    assert failure.value.reason == 'chain_not_anchored_at_pinned_root'


def test_verify_attestation_rejects_key_id_mismatch(app, pinned_app):
    _, attestation, root_pem, _ = _build_attestation('c')
    pinned_app(root_pem)
    with app.app_context(), pytest.raises(attest.AttestationError):
        attest.verify_attestation(base64.b64encode(b'z' * 32).decode(), attestation, 'c', APP_ID)


def test_verify_attestation_fails_closed_without_root(app):
    key_id, attestation, _, _ = _build_attestation('c')
    app.config['ATTEST_APPLE_ROOT_CERTS_PATH'] = None
    with app.app_context(), pytest.raises(attest.AttestationError) as failure:
        attest.verify_attestation(key_id, attestation, 'c', APP_ID)
    assert failure.value.reason == 'no_pinned_roots_configured'


def test_issue_endpoint_with_real_attestation(app, pinned_app, bare_client, device_key):
    headers = device_key('k-real', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    key_id, attestation, root_pem, _ = _build_attestation(challenge)
    pinned_app(root_pem)
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                json={'key_id': key_id, 'attestation': attestation,
                                      'challenge': challenge})
    assert response.status_code == 201
    record = DeviceSecret.objects(device_id=DEVICE).first()
    assert record.attest_key_id == key_id
    assert record.attest_public_key.startswith('-----BEGIN PUBLIC KEY-----')


def _url_safe_unpadded(standard_base64):
    return standard_base64.replace('+', '-').replace('/', '_').rstrip('=')


def test_issue_endpoint_stores_the_canonical_key_id(app, pinned_app, bare_client, device_key):
    """S16D-1: a URL-safe, unpadded spelling is stored as standard padded base64."""
    headers = device_key('k-canonical', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    key_id, attestation, root_pem, _ = _build_attestation(challenge)
    pinned_app(root_pem)
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                json={'key_id': f' {_url_safe_unpadded(key_id)} ',
                                      'attestation': attestation, 'challenge': challenge})
    assert response.status_code == 201
    assert DeviceSecret.objects(device_id=DEVICE).first().attest_key_id == key_id


def test_canonical_key_id_leaves_the_ios_spelling_unchanged():
    ios_key_id = base64.b64encode(bytes(range(250, 256)) + b'\xfb' * 26).decode()
    assert ios_key_id.endswith('=') and ('+' in ios_key_id or '/' in ios_key_id)
    assert attest.canonical_key_id(ios_key_id) == ios_key_id
    assert attest.canonical_key_id(_url_safe_unpadded(ios_key_id)) == ios_key_id


def test_a_respelled_key_id_cannot_back_a_second_device(bare_client, device_key):
    """S16D-1: the unique index sees one spelling per key."""
    key_id = base64.b64encode(b'\xfb\xff' * 16).decode()
    other_device = '33333333-3333-4333-8333-333333333333'
    for device_id, spelling, expected_status in ((DEVICE, key_id, 201),
                                                 (other_device, _url_safe_unpadded(key_id), 409)):
        headers = device_key(f'k-{device_id}', device_id)
        challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
        response = bare_client.post(f'/devices/{device_id}/secret', headers=headers,
                                    json={'key_id': spelling, 'attestation': 'x',
                                          'challenge': challenge})
        assert response.status_code == expected_status
    assert response.get_json()['reason'] == 'attest_key_already_registered'


def test_issue_endpoint_rejects_bad_attestation(app, pinned_app, bare_client, device_key, caplog):
    headers = device_key('k-bad', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    key_id, attestation, root_pem, _ = _build_attestation(challenge, tamper_nonce=True)
    pinned_app(root_pem)
    with caplog.at_level('WARNING'):
        response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                    json={'key_id': key_id, 'attestation': attestation,
                                          'challenge': challenge})
    assert response.status_code == 403
    # The verifier's reason is logged server-side, never returned to the client.
    assert response.get_json() == {'reason': 'attestation_invalid'}
    assert 'nonce_mismatch' in caplog.text
    assert DeviceSecret.objects(device_id=DEVICE).first() is None


# --- authData: COSE key, extensions, validation category ----------------------

def _verify_built(app, pinned_app, **build_kwargs):
    key_id, attestation, root_pem, _ = _build_attestation('c', **build_kwargs)
    pinned_app(root_pem)
    with app.app_context():
        return attest.verify_attestation(key_id, attestation, 'c', APP_ID)


def test_verified_attestation_reports_environment_category_and_bundle_version(app, pinned_app):
    verified = _verify_built(app, pinned_app, flags=0xC0, extensions={
        'apple_validation_category_01': 1, 'apple_bundle_version_01': '42'})
    assert (verified.environment, verified.validation_category, verified.bundle_version) == (
        'production', 1, '42')


def test_extensions_are_optional(app, pinned_app):
    verified = _verify_built(app, pinned_app)
    assert (verified.validation_category, verified.bundle_version) == (None, None)


@pytest.mark.parametrize('kwargs,reason', [
    ({'flags': 0x00}, 'auth_data_no_attested_credential'),
    ({'flags': 0xC0}, 'extensions_missing'),
    ({'extensions': {'apple_validation_category_01': 2}}, 'validation_category_not_allowed'),
    ({'extensions': {'apple_validation_category_01': 'x'}}, 'validation_category_malformed'),
    ({'extensions': {'apple_bundle_version_01': 7}}, 'bundle_version_malformed'),
    ({'extensions': {}, 'trailing': b'\x00'}, 'auth_data_trailing_bytes'),
    ({'trailing': b'\x01'}, 'extensions_malformed'),
])
def test_auth_data_rejections(app, pinned_app, kwargs, reason):
    with pytest.raises(attest.AttestationError) as failure:
        _verify_built(app, pinned_app, **kwargs)
    assert failure.value.reason == reason


def test_other_validation_category_allowed_only_in_development_mode(app, pinned_app):
    key_id, attestation, root_pem, _ = _build_attestation(
        'c', extensions={'apple_validation_category_01': 2})
    pinned_app(root_pem)
    app.config['ATTEST_ALLOW_DEVELOPMENT'] = True
    with app.app_context():
        assert attest.verify_attestation(key_id, attestation, 'c', APP_ID).validation_category == 2


def test_sandbox_aaguid_is_development_behind_the_flag(app, pinned_app):
    with pytest.raises(attest.AttestationError) as failure:
        _verify_built(app, pinned_app, aaguid=attest.AAGUID_SANDBOX)
    assert failure.value.reason == 'development_attestation_not_allowed'
    key_id, attestation, root_pem, _ = _build_attestation('c', aaguid=attest.AAGUID_SANDBOX)
    pinned_app(root_pem)
    app.config['ATTEST_ALLOW_DEVELOPMENT'] = True
    with app.app_context():
        assert attest.verify_attestation(key_id, attestation, 'c', APP_ID).environment == 'development'


def test_issue_stores_attestation_metadata(app, pinned_app, bare_client, device_key):
    headers = device_key('k-meta', DEVICE)
    challenge = bare_client.get('/devices/challenge', headers=headers).get_json()['challenge']
    key_id, attestation, root_pem, _ = _build_attestation(challenge, extensions={
        'apple_validation_category_01': 1, 'apple_bundle_version_01': '7'})
    pinned_app(root_pem)
    response = bare_client.post(f'/devices/{DEVICE}/secret', headers=headers,
                                json={'key_id': key_id, 'attestation': attestation,
                                      'challenge': challenge})
    assert response.status_code == 201
    record = DeviceSecret.objects(device_id=DEVICE).first()
    assert (record.attest_environment, record.attest_validation_category,
            record.attest_bundle_version) == ('production', 1, '7')


# --- Apple's published sample (Attestation Object Validation Guide) -----------

FIXTURES = pathlib.Path(__file__).parent / 'fixtures'
SAMPLE_APP_ID = '1234567890.com.example.myapp'
SAMPLE_CHALLENGE = 'example_server_challenge'
SAMPLE_KEY_ID = 'zgSY9YSD+7TaDXssY6WlOPVS1K3Lmk+pFhlcSWE+ZV0='
# The sample's leaf is valid 2026-04-20T18:13:12Z .. 2026-04-23T18:13:12Z.
SAMPLE_NOW = datetime.datetime(2026, 4, 21, tzinfo=datetime.timezone.utc)


def _sample_attestation():
    return (FIXTURES / 'apple_sample_attestation.b64').read_text().strip()


def _pin_sample_intermediate(app, tmp_path):
    """Pin Apple's "Application Attestation CA 1" (the sample's intermediate)."""
    der = base64.b64decode((FIXTURES / 'apple_sample_intermediate.b64').read_text().strip())
    pem = x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM)
    path = tmp_path / 'apple-intermediate.pem'
    path.write_bytes(pem)
    app.config['ATTEST_APPLE_ROOT_CERTS_PATH'] = str(path)


def test_apple_sample_attestation_known_answers(app, tmp_path):
    _pin_sample_intermediate(app, tmp_path)
    attestation_object = cbor2.loads(base64.b64decode(_sample_attestation()))
    auth_data = attestation_object['authData']
    parsed = attest.parse_authenticator_data(auth_data)

    # Apple's page says clientDataHash = SHA256(challenge), but its sample appends
    # the raw challenge bytes (no hash), and the nonce is built from those.
    client_data_hash = SAMPLE_CHALLENGE.encode()
    assert base64.b64encode(hashlib.sha256(auth_data + client_data_hash).digest()).decode() == \
        'h7fQbZOkKU5G8BHma2zEAPC6sgcpl2xhlYC0KuYL/24='  # nonce
    assert base64.b64encode(parsed.relying_party_hash).decode() == \
        '9EZtaPketsEGIMt+Y8coMkRoXuHWRntUFg51MXIFfwM='
    assert parsed.relying_party_hash == hashlib.sha256(SAMPLE_APP_ID.encode()).digest()
    assert parsed.counter == 0
    assert parsed.aaguid == attest.AAGUID_PRODUCTION
    assert base64.b64encode(parsed.credential_id).decode() == SAMPLE_KEY_ID
    assert parsed.cose_public_key[3] == -7  # ES256

    with app.app_context():
        verified = attest.verify_attestation(
            SAMPLE_KEY_ID, _sample_attestation(), SAMPLE_CHALLENGE, SAMPLE_APP_ID,
            now=SAMPLE_NOW, client_data_hash=SAMPLE_CHALLENGE.encode())
    assert verified.environment == 'production'
    assert verified.validation_category == 1
    # Apple's page says "1.0"; the sample's authData actually carries "1".
    assert verified.bundle_version == '1'
    # (verification above also proved SHA256(credCert point) == key id.)


def test_apple_sample_rejected_outside_leaf_validity(app, tmp_path):
    _pin_sample_intermediate(app, tmp_path)
    with app.app_context(), pytest.raises(attest.AttestationError) as failure:
        attest.verify_attestation(SAMPLE_KEY_ID, _sample_attestation(), SAMPLE_CHALLENGE,
                                  SAMPLE_APP_ID, client_data_hash=SAMPLE_CHALLENGE.encode())
    assert failure.value.reason == 'certificate_expired_or_not_yet_valid'


# --- one attested key, one device id --------------------------------------------

def test_attested_key_id_is_unique_across_device_ids(app):
    from mongoengine.errors import NotUniqueError
    DeviceSecret(device_id=DEVICE, secret_hash='a', attest_key_id='one-key').save(force_insert=True)
    with pytest.raises(NotUniqueError):
        DeviceSecret(device_id='33333333-3333-4333-8333-333333333333', secret_hash='b',
                     attest_key_id='one-key').save(force_insert=True)


def test_issue_with_already_registered_key_is_409(bare_client, device_key):
    other_device = '33333333-3333-4333-8333-333333333333'
    first_headers = device_key('k-uq-a', DEVICE)
    first_challenge = bare_client.get('/devices/challenge', headers=first_headers).get_json()['challenge']
    body = {'key_id': 'shared-key', 'attestation': 'x', 'challenge': first_challenge}
    assert bare_client.post(f'/devices/{DEVICE}/secret', headers=first_headers,
                            json=body).status_code == 201

    second_headers = device_key('k-uq-b', other_device)
    second_challenge = bare_client.get('/devices/challenge',
                                       headers=second_headers).get_json()['challenge']
    duplicate = bare_client.post(f'/devices/{other_device}/secret', headers=second_headers,
                                 json={**body, 'challenge': second_challenge})
    assert duplicate.status_code == 409
    assert duplicate.get_json()['reason'] == 'attest_key_already_registered'
    assert DeviceSecret.objects(device_id=other_device).first() is None


def test_rows_without_an_attested_key_do_not_collide(app):
    DeviceSecret(device_id=DEVICE, secret_hash='a').save(force_insert=True)
    DeviceSecret(device_id='33333333-3333-4333-8333-333333333333',
                 secret_hash='b').save(force_insert=True)
