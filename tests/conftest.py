"""Shared test fixtures. Nothing here reads the real .env or touches the network."""

import mongomock
import mongomock.collection
import pytest

from autotrade.config import Settings
from autotrade.db import mongo

def _patch_mongomock_bulk_update() -> None:
    """Test-only shim: newer pymongo passes `sort=` to bulk updates, which
    mongomock 4.3 doesn't accept. Drop it (we never use sort in bulk writes)."""
    builder = mongomock.collection.BulkOperationBuilder
    original = builder.add_update
    if getattr(original, "_autotrade_patched", False):
        return

    def add_update(self, *args, sort=None, **kwargs):
        return original(self, *args, **kwargs)

    add_update._autotrade_patched = True
    builder.add_update = add_update


_patch_mongomock_bulk_update()

FAKE_SECRETS = {
    "angel_api_key": "fake-api-key-123",
    "angel_client_code": "C123456",
    "angel_pin": "fake-pin-9876",
    "angel_totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
    "mongodb_uri": "mongodb://tester:fake-db-password@localhost:27017/",
}


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS)


@pytest.fixture
def mongo_client():
    client = mongomock.MongoClient(tz_aware=True)
    yield client
    client.close()


@pytest.fixture
def db(mongo_client):
    database = mongo_client["autotrade_test"]
    mongo.ensure_indexes(database)
    return database
