"""The Apple root certificates committed under certs/ are exactly the ones we pinned.

Source: https://www.apple.com/certificateauthority/ (fetched 2026-12-21). A change
to either file must come with a fingerprint change here and in the deploy runbook.
"""
import pathlib

from cryptography import x509
from cryptography.hazmat.primitives import hashes

CERTS_DIRECTORY = pathlib.Path(__file__).resolve().parent.parent / 'certs'

APP_ATTEST_ROOT_SHA256 = '1CB9823BA28BA6AD2D33A006941DE2AE4F513EF1D4E831B9F7E0FA7B6242C932'
APP_STORE_ROOT_SHA256 = '63343ABFB89A6A03EBB57E9B3F5FA7BE7C4F5C756F3017B3A8C488C3653E9179'


def _fingerprint(certificate):
    return certificate.fingerprint(hashes.SHA256()).hex().upper()


def test_app_attest_root_is_the_pinned_apple_certificate():
    files = list((CERTS_DIRECTORY / 'app-attest').iterdir())
    assert [path.name for path in files] == ['Apple_App_Attestation_Root_CA.pem']
    certificate = x509.load_pem_x509_certificate(files[0].read_bytes())
    assert _fingerprint(certificate) == APP_ATTEST_ROOT_SHA256
    assert 'Apple App Attestation Root CA' in certificate.subject.rfc4514_string()


def test_app_store_root_is_the_pinned_apple_certificate():
    files = list((CERTS_DIRECTORY / 'app-store').iterdir())
    assert [path.name for path in files] == ['AppleRootCA-G3.cer']
    certificate = x509.load_der_x509_certificate(files[0].read_bytes())
    assert _fingerprint(certificate) == APP_STORE_ROOT_SHA256
    assert 'Apple Root CA - G3' in certificate.subject.rfc4514_string()


def test_verifiers_load_the_committed_roots(app, monkeypatch):
    from match_tracks import attest, entitlements

    monkeypatch.setitem(app.config, 'ATTEST_APPLE_ROOT_CERTS_PATH', str(CERTS_DIRECTORY / 'app-attest'))
    monkeypatch.setitem(app.config, 'ENTITLEMENT_APPLE_ROOT_CERTS_PATH',
                        str(CERTS_DIRECTORY / 'app-store'))
    with app.app_context():
        attest_roots = attest._load_pinned_roots()
        app_store_roots = entitlements._load_pinned_root_certificates()
    assert [_fingerprint(root) for root in attest_roots] == [APP_ATTEST_ROOT_SHA256]
    assert [_fingerprint(root) for root in app_store_roots] == [APP_STORE_ROOT_SHA256]
