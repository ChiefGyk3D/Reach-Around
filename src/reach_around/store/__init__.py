# SPDX-License-Identifier: Apache-2.0
"""The append-only snapshot store."""

from __future__ import annotations

from collections.abc import Mapping

from reach_around.config.models import StoreConfig
from reach_around.store.base import Db, SqlStore, Store
from reach_around.store.d1_ingest import D1IngestStore
from reach_around.store.migrate import Migration, MigrationStatus
from reach_around.store.models import (
    Access,
    Coverage,
    Kind,
    Observation,
    Refusal,
    Run,
    SeriesKey,
    Source,
    StoreError,
    WriteResult,
    local_day,
)
from reach_around.store.sqlite import SqliteStore

__all__ = [
    "Access",
    "Coverage",
    "D1IngestStore",
    "Db",
    "Kind",
    "Migration",
    "MigrationStatus",
    "Observation",
    "Refusal",
    "Run",
    "SeriesKey",
    "Source",
    "SqlStore",
    "SqliteStore",
    "Store",
    "StoreError",
    "WriteResult",
    "local_day",
    "open_store",
]


def open_store(
    config: StoreConfig, env: Mapping[str, str], *, migrate: bool = True
) -> Store:
    """Open the configured store, migrating it unless ``migrate`` is false."""
    if config.kind == "postgres":
        if type(config.dsn_env) is not str or config.dsn_env != "REACH_AROUND_DSN":
            raise StoreError("bad_connection_setting")
        # Seam for Task 3: PostgresStore(env[config.dsn_env]) goes here.
        raise StoreError("the postgres store is not available in this build")
    store = SqliteStore(config.path)
    backend: Store = store
    try:
        if config.kind == "d1_ingest":
            backend = D1IngestStore(
                store,
                host=env.get("SNAPSHOTS_INGEST_HOST", ""),
                client_id=env.get("CF_ACCESS_CLIENT_ID", ""),
                client_secret=env.get("CF_ACCESS_CLIENT_SECRET", ""),
                owner_platforms=frozenset(
                    env.get("SNAPSHOTS_OWNER_PLATFORMS", "").split(",")
                ),
            )
        if migrate:
            backend.migrate()
        return backend
    except Exception:
        store.close()
        raise
