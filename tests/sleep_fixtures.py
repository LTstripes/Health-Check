"""Shared synthetic test setup; callers retain their fixture scope and names."""

from __future__ import annotations

from fixture_database import copy_migrated_database
from healthcheck.config import Settings
from healthcheck.db.engine import create_session_factory, create_sqlite_engine
from healthcheck.runtime import prepare_runtime


def sleep_database(tmp_path, request, tmp_path_factory):
    paths = prepare_runtime(Settings(data_dir=tmp_path / "runtime"))
    copy_migrated_database(paths, request, tmp_path_factory)
    engine = create_sqlite_engine(paths)
    try:
        with create_session_factory(engine)() as session:
            yield session, paths
    finally:
        engine.dispose()
