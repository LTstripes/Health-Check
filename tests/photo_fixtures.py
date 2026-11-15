"""Shared synthetic test setup; callers retain their fixture scope and names."""

from __future__ import annotations

import json

from fixture_database import copy_migrated_database
from healthcheck.config import Settings
from healthcheck.db.engine import create_sqlite_engine
from healthcheck.ingestion.photo.fake import FakeImageMeasurementExtractor
from healthcheck.ingestion.photo.synthetic import weigh_in_payload
from healthcheck.runtime import prepare_runtime


def photo_environment(tmp_path, request, tmp_path_factory):
    settings = Settings(data_dir=tmp_path / "runtime")
    paths = prepare_runtime(settings)
    copy_migrated_database(paths, request, tmp_path_factory)
    engine = create_sqlite_engine(paths)
    extractor = FakeImageMeasurementExtractor()
    try:
        yield settings, paths, engine, extractor
    finally:
        engine.dispose()


def _structured_payload(**kwargs) -> dict:
    payload = json.loads(json.dumps(weigh_in_payload(**kwargs)))
    payload.setdefault("source_timezone", None)
    payload.setdefault("source_utc_offset_minutes", None)
    for group in payload["groups"]:
        group.setdefault("source_timestamp", None)
        for field in group["fields"]:
            field.setdefault("source_local_date", None)
            field.setdefault("source_timestamp", None)
            field.setdefault("temporal_precision", None)
            field.setdefault("evidence_region", None)
            field.setdefault("algorithm_code", None)
            field.setdefault("algorithm_version", None)
    return payload
