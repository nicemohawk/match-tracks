"""Indexes declared on the models really exist on a real server.

mongomock ignores unique and TTL indexes, so only these tests prove the
constraints the application code leans on (NotUniqueError handling, TTL expiry).
"""

from datetime import datetime

import pytest
from mongoengine import NotUniqueError
from pymongo.errors import DuplicateKeyError

from match_tracks.models import (AuditLog, CaptainRecovery, CommunityField, DeviceChallenge,
                                 DeviceSecret, DeviceTeamMembership, Entitlement,
                                 IdempotencyRecord, JoinDecline, JoinRequest, Match,
                                 RefusedReceipt)
from tests.integration.conftest import _document_classes

pytestmark = pytest.mark.integration

DAY = 60 * 60 * 24


def find_index(document_class, key_fields):
    """The server-side index on exactly ``key_fields`` (ascending), or None."""
    wanted = [(field, 1) for field in key_fields]
    for definition in document_class._get_collection().index_information().values():
        if list(definition['key']) == wanted:
            return definition
    return None


# --- unique indexes ---------------------------------------------------------------

@pytest.mark.parametrize('document_class, key_fields, sparse', [
    (DeviceTeamMembership, ('device_id', 'team_code'), False),
    (DeviceTeamMembership, ('member_id',), True),
    (JoinRequest, ('device_id', 'team_code'), False),
    (IdempotencyRecord, ('scope', 'key'), False),
    (Entitlement, ('original_transaction_id',), True),
    (CaptainRecovery, ('open_team_code',), True),
    (RefusedReceipt, ('device_id', 'original_transaction_id', 'reason'), False),
])
def test_declared_unique_indexes_exist_on_the_server(document_class, key_fields, sparse):
    definition = find_index(document_class, key_fields)
    assert definition is not None, f'{document_class.__name__}{key_fields} is not indexed'
    assert definition.get('unique') is True
    assert bool(definition.get('sparse')) is sparse


@pytest.mark.parametrize('document_class, key_fields', [
    (Match, ('device_id', 'recorded_at', '_id')),
    (CommunityField, ('device_id', 'created_at', '_id')),
])
def test_legacy_list_page_order_is_indexed(document_class, key_fields):
    """The legacy GET /sessions/ and /fields/ pages sort on these keys."""
    assert find_index(document_class, key_fields) is not None


def test_join_request_device_and_team_pair_is_unique():
    JoinRequest(member_id='member-a', device_id='device-1', team_code='TEAM0001'
                ).save(force_insert=True)
    with pytest.raises(NotUniqueError):
        JoinRequest(member_id='member-b', device_id='device-1', team_code='TEAM0001'
                    ).save(force_insert=True)
    # Another device, or the same device on another team, is a different pair.
    JoinRequest(member_id='member-c', device_id='device-2', team_code='TEAM0001'
                ).save(force_insert=True)
    JoinRequest(member_id='member-d', device_id='device-1', team_code='TEAM0002'
                ).save(force_insert=True)
    assert JoinRequest.objects.count() == 3


def test_membership_device_and_team_pair_is_unique():
    DeviceTeamMembership(device_id='device-1', team_code='TEAM0001').save()
    with pytest.raises(NotUniqueError):
        DeviceTeamMembership(device_id='device-1', team_code='TEAM0001').save()


def test_idempotency_scope_and_key_pair_is_unique():
    IdempotencyRecord(scope='device:a', key='k', team_code='T1').save()
    with pytest.raises(NotUniqueError):
        IdempotencyRecord(scope='device:a', key='k', team_code='T2').save()
    IdempotencyRecord(scope='device:b', key='k', team_code='T3').save()  # other scope: fine


def test_entitlement_original_transaction_id_is_unique_but_sparse():
    Entitlement(original_transaction_id='otid-1', product_id='p').save(force_insert=True)
    with pytest.raises(NotUniqueError):
        Entitlement(original_transaction_id='otid-1', product_id='p').save(force_insert=True)
    with pytest.raises(DuplicateKeyError):  # the same holds below the ODM
        Entitlement._get_collection().insert_one(
            {'original_transaction_id': 'otid-1', 'product_id': 'p'})

    # Legacy rows have no original_transaction_id at all; sparse lets many coexist.
    Entitlement(device_id='d1', product_id='legacy').save(force_insert=True)
    Entitlement(device_id='d2', product_id='legacy').save(force_insert=True)
    assert Entitlement.objects(original_transaction_id=None).count() == 2


def test_device_secret_primary_key_cannot_be_inserted_twice():
    DeviceSecret(device_id='device-1', secret_hash='a').save(force_insert=True)
    with pytest.raises(NotUniqueError):
        DeviceSecret(device_id='device-1', secret_hash='b').save(force_insert=True)


# --- TTL indexes -------------------------------------------------------------------

EXPECTED_TTL = {
    DeviceChallenge: ('created_at', 900),
    JoinRequest: ('requested_at', 30 * DAY),
    JoinDecline: ('declined_at', 7 * DAY),
    AuditLog: ('created_at', 90 * DAY),
    IdempotencyRecord: ('created_at', DAY),
    CaptainRecovery: ('first_confirmed_at', 90 * DAY),
    RefusedReceipt: ('refused_at', 90 * DAY),
}


@pytest.mark.parametrize('document_class', list(EXPECTED_TTL), ids=lambda cls: cls.__name__)
def test_ttl_index_has_the_expected_lifetime(document_class):
    field, seconds = EXPECTED_TTL[document_class]
    definition = find_index(document_class, (field,))
    assert definition is not None, f'no index on {document_class.__name__}.{field}'
    assert definition.get('expireAfterSeconds') == seconds


def test_no_undeclared_ttl_index_and_none_missing_from_this_list():
    """Adding or removing a TTL in models.py must be reflected in EXPECTED_TTL."""
    actual = {}
    for document_class in _document_classes():
        for definition in document_class._get_collection().index_information().values():
            if 'expireAfterSeconds' in definition:
                actual[document_class] = (definition['key'][0][0],
                                          definition['expireAfterSeconds'])
    assert actual == EXPECTED_TTL


def test_ttl_sweeper_can_expire_rows_via_the_indexed_field():
    """The TTL fields hold real datetimes (BSON dates), which is what the sweeper needs."""
    IdempotencyRecord(scope='device:a', key='k', team_code='T').save()
    raw = IdempotencyRecord._get_collection().find_one({})
    assert isinstance(raw['created_at'], datetime)
