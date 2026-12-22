"""Process-boot guards: run the import in a fresh interpreter so ENV is read for real."""

import datetime
import os
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

PROD_REQUIRED = ('ATTEST_APP_ID', 'ATTEST_APPLE_ROOT_CERTS_PATH',
                 'ENTITLEMENT_APPLE_ROOT_CERTS_PATH', 'APPLE_APP_ID_PREFIX', 'APP_STORE_URL',
                 'LEGACY_REGISTRATION_CLOSES_AT')


def _boot(environment, program='import match_tracks'):
    clean = {name: value for name, value in os.environ.items()
             if not name.startswith(('ATTEST_', 'ENTITLEMENT_', 'APPLE_', 'APP_STORE', 'DEV_'))
             and name not in ('ENV', 'API_TOKENS', 'MONGO_URL', 'TRUSTED_PROXY_COUNT',
                              'LEGACY_REGISTRATION_CLOSES_AT')}
    clean.update(environment, PYTHONPATH=str(REPO_ROOT))
    return subprocess.run([sys.executable, '-c', program], cwd=REPO_ROOT, env=clean,
                          capture_output=True, text=True, timeout=60)


def _self_signed_certificate_pem():
    """A throwaway self-signed root, so the boot check has a certificate to load."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Boot Test Root')])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
                   .sign(key, hashes.SHA256()))
    return certificate.public_bytes(serialization.Encoding.PEM)


@pytest.fixture()
def prod_environment(tmp_path):
    attest_root = tmp_path / 'attest-root.pem'
    entitlement_root = tmp_path / 'entitlement-root.pem'
    attest_root.write_bytes(_self_signed_certificate_pem())
    entitlement_root.write_bytes(_self_signed_certificate_pem())
    return {
        'ENV': 'prod', 'API_TOKENS': '{"%s": "ops"}' % ('k' * 32), 'MONGO_URL': 'mongodb://localhost/x',
        'ATTEST_APP_ID': 'ABCDE12345.com.example.app',
        'ATTEST_APPLE_ROOT_CERTS_PATH': str(attest_root),
        'ENTITLEMENT_APPLE_ROOT_CERTS_PATH': str(entitlement_root),
        'APPLE_APP_ID_PREFIX': 'ABCDE12345',
        'APP_STORE_URL': 'https://apps.apple.com/app/matchtracker/id1234567890',
        'TRUSTED_PROXY_COUNT': '1',
        'LEGACY_REGISTRATION_CLOSES_AT': '2027-01-20',
    }


def test_prod_boots_with_complete_configuration(prod_environment):
    result = _boot(prod_environment)
    assert result.returncode == 0, result.stderr


def test_prod_config_reads_the_values_from_the_environment(prod_environment):
    result = _boot(prod_environment, (
        'from match_tracks import app\n'
        'c = app.config\n'
        'print(c["ENTITLEMENT_APPLE_ROOT_CERTS_PATH"], c["APPLE_APP_ID_PREFIX"], c["APP_STORE_URL"])'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(
        f'{prod_environment["ENTITLEMENT_APPLE_ROOT_CERTS_PATH"]} ABCDE12345 '
        'https://apps.apple.com/app/matchtracker/id1234567890')


def test_prod_refuses_to_boot_with_a_short_operator_key(prod_environment):
    prod_environment['API_TOKENS'] = '{"%s": "ops"}' % ('k' * 31)
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and 'at least 32 characters' in result.stderr


@pytest.mark.parametrize('missing', PROD_REQUIRED)
def test_prod_refuses_to_boot_without_each_required_key(prod_environment, missing):
    del prod_environment[missing]
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and missing in result.stderr


@pytest.mark.parametrize('value', ('soon', '2027-13-01', ' '))
def test_prod_refuses_to_boot_with_a_bad_legacy_closing_date(prod_environment, value):
    prod_environment['LEGACY_REGISTRATION_CLOSES_AT'] = value
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'LEGACY_REGISTRATION_CLOSES_AT' in result.stderr


def _date_in(days):
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(days=days)).isoformat()


@pytest.mark.parametrize('days, exit_code, message', (
    (30, 0, '30 day(s) remaining'), (-365, 1, 'the date is in the past'),
    (61, 1, 'more than 60 days ahead')))
def test_the_check_command_judges_the_closing_date(prod_environment, days, exit_code, message):
    prod_environment['LEGACY_REGISTRATION_CLOSES_AT'] = _date_in(days)
    result = _boot(prod_environment,
                   'from match_tracks.check_registration_date import main; main()')
    assert result.returncode == exit_code, result.stderr
    assert message in (result.stderr if exit_code else result.stdout)
    assert 'LEGACY_REGISTRATION_CLOSES_AT is 20' in result.stdout


@pytest.mark.parametrize('days, warning', (
    (30, None), (-1, 'the date is in the past'), (61, 'more than 60 days ahead')))
def test_prod_boots_and_logs_the_closing_date_even_after_it(prod_environment, days, warning):
    prod_environment['LEGACY_REGISTRATION_CLOSES_AT'] = _date_in(days)
    result = _boot(prod_environment)
    assert result.returncode == 0, result.stderr
    [line] = [line for line in result.stdout.splitlines() if 'LEGACY_REGISTRATION' in line]
    assert f'{max(days, 0)} day(s) remaining' in line
    assert ('WARNING' in line) is bool(warning) and (warning or '') in line


@pytest.mark.parametrize('value, expected', (
    ('2027-01-20', '2027-01-20 00:00:00'), ('2027-01-20T12:30:00Z', '2027-01-20 12:30:00'),
    ('2027-01-20T12:30:00+02:00', '2027-01-20 10:30:00'), ('2027-01-20T12:30', '2027-01-20 12:30:00')))
def test_the_legacy_closing_date_is_read_as_utc(prod_environment, value, expected):
    prod_environment['LEGACY_REGISTRATION_CLOSES_AT'] = value
    result = _boot(prod_environment, (
        'from match_tracks import app; print(app.config["LEGACY_REGISTRATION_CLOSES_AT"])'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(expected)


@pytest.mark.parametrize('path_key', ('ATTEST_APPLE_ROOT_CERTS_PATH',
                                       'ENTITLEMENT_APPLE_ROOT_CERTS_PATH'))
def test_prod_refuses_to_boot_when_a_cert_path_does_not_exist(prod_environment, path_key):
    prod_environment[path_key] = '/nonexistent/apple-root.pem'
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert path_key in result.stderr


@pytest.mark.parametrize('proxy_count', (None, '0'))
def test_prod_refuses_to_boot_without_a_trusted_proxy(prod_environment, proxy_count):
    """S16E-1: behind nginx, 0 would put every client in one rate-limit bucket."""
    if proxy_count is None:
        del prod_environment['TRUSTED_PROXY_COUNT']
    else:
        prod_environment['TRUSTED_PROXY_COUNT'] = proxy_count
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'TRUSTED_PROXY_COUNT' in result.stderr


@pytest.mark.parametrize('path_key', ('ATTEST_APPLE_ROOT_CERTS_PATH',
                                       'ENTITLEMENT_APPLE_ROOT_CERTS_PATH'))
@pytest.mark.parametrize('contents', ('empty_directory', 'non_pem_file', 'directory_of_non_pem'))
def test_prod_refuses_to_boot_when_a_cert_path_holds_no_certificate(
        prod_environment, tmp_path, path_key, contents):
    """S16E-3: an existing path with nothing loadable must not pass the boot check."""
    unusable = tmp_path / 'unusable'
    if contents == 'non_pem_file':
        unusable.write_text('not a certificate')
    else:
        unusable.mkdir()
        if contents == 'directory_of_non_pem':
            (unusable / 'root.pem').write_text('not a certificate')
    prod_environment[path_key] = str(unusable)
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and path_key in result.stderr


def test_prod_boots_with_a_directory_of_roots(prod_environment, tmp_path):
    roots = tmp_path / 'roots'
    roots.mkdir()
    (roots / 'apple-root.pem').write_bytes(_self_signed_certificate_pem())
    prod_environment['ATTEST_APPLE_ROOT_CERTS_PATH'] = str(roots)
    result = _boot(prod_environment)
    assert result.returncode == 0, result.stderr


def test_test_environment_does_not_require_the_prod_keys():
    assert _boot({'ENV': 'test'}).returncode == 0
def test_dev_defaults_have_the_unverified_modes_off():
    result = _boot({'ENV': 'dev'}, (
        'from match_tracks import app\n'
        'c = app.config\n'
        'print(c["DEV_ACCEPT_ANY_API_KEY"], c["ATTEST_ALLOW_UNVERIFIED"])'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith('False False')


def test_dev_unverified_modes_are_opt_in():
    result = _boot({'ENV': 'dev', 'DEV_ACCEPT_ANY_API_KEY': '1', 'ATTEST_ALLOW_UNVERIFIED': '1'}, (
        'from match_tracks import app\n'
        'c = app.config\n'
        'print(c["DEV_ACCEPT_ANY_API_KEY"], c["ATTEST_ALLOW_UNVERIFIED"])'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith('True True')


def test_prod_ignores_attest_allow_development(prod_environment):
    """The sandbox AAGUID must stay rejected under ENV=prod even if the flag is set."""
    prod_environment['ATTEST_ALLOW_DEVELOPMENT'] = '1'
    result = _boot(prod_environment, (
        'from match_tracks import app\n'
        'from match_tracks.attest import attest_development_allowed\n'
        'with app.app_context():\n'
        '    print(attest_development_allowed())'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith('False')


def test_dev_environment_honours_attest_allow_development():
    result = _boot({'ENV': 'dev', 'ATTEST_ALLOW_DEVELOPMENT': '1'}, (
        'from match_tracks import app\n'
        'from match_tracks.attest import attest_development_allowed\n'
        'with app.app_context():\n'
        '    print(attest_development_allowed())'))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith('True')


@pytest.mark.parametrize('legacy_keys', ('hi-bob', 'x' * 31, f'{"y" * 40},hi-bob', '["hi-bob"]'))
def test_prod_refuses_to_boot_with_a_weak_legacy_shared_key(prod_environment, legacy_keys):
    prod_environment['LEGACY_SHARED_API_KEYS'] = legacy_keys
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and 'LEGACY_SHARED_API_KEYS' in result.stderr


@pytest.mark.parametrize('dual_accept', ('1', 'true', 'True'))
def test_prod_refuses_to_boot_with_dual_accept_on(prod_environment, dual_accept):
    prod_environment['DEVICE_SECRET_DUAL_ACCEPT'] = dual_accept
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and 'DEVICE_SECRET_DUAL_ACCEPT' in result.stderr


def test_prod_boots_with_dual_accept_off(prod_environment):
    prod_environment['DEVICE_SECRET_DUAL_ACCEPT'] = '0'
    result = _boot(prod_environment)
    assert result.returncode == 0, result.stderr


def test_prod_boots_with_a_long_legacy_shared_key(prod_environment):
    prod_environment['LEGACY_SHARED_API_KEYS'] = 'z' * 32
    result = _boot(prod_environment)
    assert result.returncode == 0, result.stderr
