"""Shared synthetic test setup; callers retain their fixture scope and names."""

from __future__ import annotations

from datetime import UTC, datetime

from fixture_database import copy_migrated_database
from healthcheck.config import Settings
from healthcheck.db.engine import create_session_factory, create_sqlite_engine
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.runtime import prepare_runtime


def garmin_database(tmp_path, request, tmp_path_factory):
    paths = prepare_runtime(Settings(data_dir=tmp_path / "runtime"))
    copy_migrated_database(paths, request, tmp_path_factory)
    engine = create_sqlite_engine(paths)
    try:
        factory = create_session_factory(engine)
        with factory() as session:
            yield paths, session, ContentAddressedGarminPayloadStore(paths.root / "artifacts")
    finally:
        engine.dispose()


def persist_garmin(session, store, payload: dict, *, received_at: datetime | None = None):
    result = normalize_garmin_payload(payload)
    assert result.records, result.diagnostics
    outcome = GarminPersistenceRepository(session, payload_store=store).persist_result(
        result,
        payload=payload,
        received_at=received_at or datetime(2099, 1, 1, 12, tzinfo=UTC),
        source_contract_version=payload.get("fixture_contract_version"),
    )
    session.flush()
    return outcome
