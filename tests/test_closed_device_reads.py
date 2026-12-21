"""Hotfix commit 2: device reads need auth, and only the device itself or an admin."""

from tests.helpers import register_device


def test_device_list_route_is_gone(client, admin_headers):
    assert client.get('/devices/').status_code in (404, 405)
    assert client.get('/devices/', headers=admin_headers).status_code in (404, 405)


def test_device_reads_require_auth(client, admin_headers):
    device_uuid = register_device(client, admin_headers)
    for path in (f'/devices/{device_uuid}/', f'/devices/{device_uuid}/sessions/',
                 f'/devices/{device_uuid}/fields/'):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=admin_headers).status_code == 200, path


def test_device_key_reads_only_its_own_device(client, admin_headers, device_key):
    own_uuid = register_device(client, admin_headers)
    other_uuid = register_device(client, admin_headers)
    own_headers = device_key('closed-reads-key', own_uuid)
    assert client.get(f'/devices/{own_uuid}/sessions/', headers=own_headers).status_code == 200
    for path in (f'/devices/{other_uuid}/', f'/devices/{other_uuid}/sessions/',
                 f'/devices/{other_uuid}/fields/'):
        assert client.get(path, headers=own_headers).status_code == 403, path
