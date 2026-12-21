"""StoreKit x5c chain shape: only Apple's App Store signing chain is accepted
(T11-01). Real certificates and signatures, no ALLOW_UNVERIFIED shortcut."""

import base64
import json
from datetime import datetime, timedelta

import pytest

pytest.importorskip('cryptography')
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from match_tracks.entitlements import (InvalidReceipt, decode_verified_jws)  # noqa: E402
from tests import test_entitlements_v4 as v4  # noqa: E402
from tests.helpers import new_uuid  # noqa: E402

LEAF_OID = '1.2.840.113635.100.6.11.1'
INTERMEDIATE_OID = '1.2.840.113635.100.6.2.1'


def _certificate(name, signing_key, public_key, issuer_name, is_ca, marker_oid=None):
    builder = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
               .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
               .public_key(public_key).serial_number(x509.random_serial_number())
               .not_valid_before(datetime.utcnow() - timedelta(days=1))
               .not_valid_after(datetime.utcnow() + timedelta(days=30))
               .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True))
    if marker_oid:
        builder = builder.add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier(marker_oid), b'\x05\x00'),
            critical=False)
    return builder.sign(signing_key, hashes.SHA256())


def _der(certificate):
    return base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()


class Pki:
    """root -> intermediate -> leaf, each knob overridable per test."""

    def __init__(self, tmp_path, leaf_oid=LEAF_OID, intermediate_oid=INTERMEDIATE_OID,
                 leaf_is_ca=False, extra_intermediate=False, include_root=True):
        root_key = ec.generate_private_key(ec.SECP256R1())
        intermediate_key = ec.generate_private_key(ec.SECP256R1())
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())
        self.root = _certificate('Root', root_key, root_key.public_key(), 'Root', True)
        intermediate = _certificate('Inter', root_key, intermediate_key.public_key(), 'Root',
                                    True, intermediate_oid)
        chain_top, chain_top_key, chain_top_name = intermediate, intermediate_key, 'Inter'
        extra = []
        if extra_intermediate:
            extra_key = ec.generate_private_key(ec.SECP256R1())
            extra_certificate = _certificate('Inter2', intermediate_key, extra_key.public_key(),
                                             'Inter', True, intermediate_oid)
            extra = [extra_certificate]
            chain_top, chain_top_key, chain_top_name = extra_certificate, extra_key, 'Inter2'
        leaf = _certificate('Leaf', chain_top_key, self.leaf_key.public_key(), chain_top_name,
                            leaf_is_ca, leaf_oid)
        certificates = [leaf] + extra[::-1] + [intermediate] if extra else [leaf, intermediate]
        if include_root:
            certificates.append(self.root)
        self.x5c = [_der(certificate) for certificate in certificates]
        self.roots_path = tmp_path / 'root.pem'
        self.roots_path.write_bytes(self.root.public_bytes(serialization.Encoding.PEM))

    def sign(self, payload):
        header = v4._b64url(json.dumps({'alg': 'ES256', 'x5c': self.x5c}).encode())
        body = v4._b64url(json.dumps(payload).encode())
        r, s = decode_dss_signature(self.leaf_key.sign(f'{header}.{body}'.encode(),
                                                       ec.ECDSA(hashes.SHA256())))
        return f'{header}.{body}.{v4._b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}'


@pytest.fixture()
def strict(app):
    app.config['ENTITLEMENT_ALLOW_UNVERIFIED'] = False
    yield app
    app.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = None


def _verify(strict_app, pki, payload):
    strict_app.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = str(pki.roots_path)
    with strict_app.app_context():
        return decode_verified_jws(pki.sign(payload))


PAYLOAD = {'bundleId': v4.BUNDLE, 'hello': 'world'}


@pytest.mark.parametrize('include_root', [True, False])
def test_apple_shaped_chain_is_accepted(strict, tmp_path, include_root):
    pki = Pki(tmp_path, include_root=include_root)
    assert _verify(strict, pki, PAYLOAD)['hello'] == 'world'


@pytest.mark.parametrize('options', [
    {'leaf_oid': None},
    {'intermediate_oid': None},
    {'leaf_is_ca': True},
    {'extra_intermediate': True},
], ids=['missing-leaf-oid', 'missing-intermediate-oid', 'leaf-is-ca', 'extra-intermediate'])
def test_non_app_store_chains_are_rejected(strict, tmp_path, options):
    with pytest.raises(InvalidReceipt):
        _verify(strict, Pki(tmp_path, **options), PAYLOAD)


@pytest.mark.parametrize('x5c', [
    ['ZmFrZQ=='] * 4,
    ['A' * 20_000, 'ZmFrZQ=='],
    ['ZmFrZQ==', {'not': 'a string'}],
], ids=['too-many-entries', 'oversized-entry', 'non-string-entry'])
def test_bad_x5c_is_rejected_before_any_certificate_is_parsed(strict, tmp_path,
                                                              monkeypatch, x5c):
    pki = Pki(tmp_path)
    pki.x5c = x5c
    monkeypatch.setattr(x509, 'load_der_x509_certificate',
                        lambda *args: pytest.fail('x5c entry parsed before the cap'))
    with pytest.raises(InvalidReceipt):
        _verify(strict, pki, PAYLOAD)


@pytest.mark.parametrize('header', [['ES256'], 'ES256', 1])
def test_notification_with_a_non_object_header_is_400(client, strict, tmp_path, header):
    strict.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = str(Pki(tmp_path).roots_path)
    signed_payload = '.'.join([v4._b64url(json.dumps(header).encode()),
                               v4._b64url(json.dumps({'a': 1}).encode()), 'AAAA'])
    response = client.post('/appstore/notifications', json={'signedPayload': signed_payload})
    assert response.status_code == 400
    assert response.get_json()['reason'] == 'invalid_notification'


def test_receipt_endpoint_rejects_a_chain_lacking_the_leaf_oid(client, strict, tmp_path):
    pki = Pki(tmp_path, leaf_oid=None)
    strict.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = str(pki.roots_path)
    device_id = new_uuid()
    payload = json.loads(base64.urlsafe_b64decode(v4.transaction_jws().split('.')[1] + '=='))
    response = client.post(f'/devices/{device_id}/receipt', json={'jws': pki.sign(payload)},
                           headers=v4.headers_for(device_id))
    assert response.status_code == 400
    assert v4.entitlement_for() is None


def test_notification_with_a_bad_nested_jws_is_rejected(client, strict, tmp_path):
    good = Pki(tmp_path)
    (tmp_path / 'bad').mkdir()
    bad_pki = Pki(tmp_path / 'bad', leaf_oid=None)
    # Pin both roots so only the chain shape of the nested JWS can reject it.
    pinned = tmp_path / 'both.pem'
    pinned.write_bytes(good.root.public_bytes(serialization.Encoding.PEM)
                       + bad_pki.root.public_bytes(serialization.Encoding.PEM))
    strict.config['ENTITLEMENT_APPLE_ROOT_CERTS_PATH'] = str(pinned)
    nested_payload = json.loads(base64.urlsafe_b64decode(v4.transaction_jws().split('.')[1] + '=='))
    payload = v4.notification_payload('SUBSCRIBED', with_transaction=False)
    payload['data']['signedTransactionInfo'] = bad_pki.sign(nested_payload)
    response = client.post('/appstore/notifications', json={'signedPayload': good.sign(payload)})
    assert response.status_code == 400
    assert v4.entitlement_for() is None
