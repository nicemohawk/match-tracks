"""Process-boot guards: run the import in a fresh interpreter so ENV is read for real."""

import os
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

PROD_REQUIRED = ('ATTEST_APP_ID', 'ATTEST_APPLE_ROOT_CERTS_PATH',
                 'ENTITLEMENT_APPLE_ROOT_CERTS_PATH', 'APPLE_APP_ID_PREFIX', 'APP_STORE_URL')


def _boot(environment, program='import match_tracks'):
    clean = {name: value for name, value in os.environ.items()
             if not name.startswith(('ATTEST_', 'ENTITLEMENT_', 'APPLE_', 'APP_STORE', 'DEV_'))
             and name not in ('ENV', 'API_TOKENS', 'MONGO_URL', 'TRUSTED_PROXY_COUNT')}
    clean.update(environment, PYTHONPATH=str(REPO_ROOT))
    return subprocess.run([sys.executable, '-c', program], cwd=REPO_ROOT, env=clean,
                          capture_output=True, text=True, timeout=60)


@pytest.fixture()
def prod_environment(tmp_path):
    attest_root = tmp_path / 'attest-root.pem'
    entitlement_root = tmp_path / 'entitlement-root.pem'
    attest_root.write_text('x')
    entitlement_root.write_text('x')
    return {
        'ENV': 'prod', 'API_TOKENS': '{"k": "ops"}', 'MONGO_URL': 'mongodb://localhost/x',
        'ATTEST_APP_ID': 'ABCDE12345.com.example.app',
        'ATTEST_APPLE_ROOT_CERTS_PATH': str(attest_root),
        'ENTITLEMENT_APPLE_ROOT_CERTS_PATH': str(entitlement_root),
        'APPLE_APP_ID_PREFIX': 'ABCDE12345',
        'APP_STORE_URL': 'https://apps.apple.com/app/matchtracker/id1234567890',
        'TRUSTED_PROXY_COUNT': '1',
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


@pytest.mark.parametrize('missing', PROD_REQUIRED)
def test_prod_refuses_to_boot_without_each_required_key(prod_environment, missing):
    del prod_environment[missing]
    result = _boot(prod_environment)
    assert result.returncode != 0
    assert 'RuntimeError' in result.stderr and missing in result.stderr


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
