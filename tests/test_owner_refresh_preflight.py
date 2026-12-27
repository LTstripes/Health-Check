"""Count actual SQLite integrity scans across real collectors with synthetic transports."""

import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, event

from healthcheck import owner_refresh
from healthcheck.config import Settings
from healthcheck.db.engine import migrate_database
from healthcheck.garmin import sync as garmin_sync
from healthcheck.garmin.auth import GarminAuthResult, GarminAuthStatus
from healthcheck.google import steps
from healthcheck.google.auth import ALLOWED_SCOPES
from healthcheck.runtime import prepare_runtime, resolve_runtime_paths
from test_garmin_incremental_sync import _DatedStepsClient
from test_garmin_training import _Client as TrainingClient
from test_google_steps_acquisition import Transport, granted, response
from test_google_steps_refresh import raw, set_clock
from test_google_sync_backfill import FakeGoogleHealthTransport, _auth_result
from test_owner_refresh import _established_settings


@pytest.fixture
def count_checks():
    checks = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        if statement.strip().lower() == "pragma foreign_key_check":
            checks.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield checks
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def test_shared_preflight_across_collectors_and_steps_dates(monkeypatch, tmp_path, count_checks):
    settings = _established_settings(tmp_path)
    count_checks.clear()
    day = date(2099, 1, 2)
    set_clock(monkeypatch, day)
    monkeypatch.setattr(garmin_sync, "owner_today", lambda _settings: day)

    class GarminClient(_DatedStepsClient):
        get_training_status = TrainingClient.get_training_status
        get_training_readiness = TrainingClient.get_training_readiness

    client = GarminClient()
    auth = GarminAuthResult(status=GarminAuthStatus.AUTHENTICATED)
    monkeypatch.setattr(owner_refresh, "GarminAuthService", lambda *a, **k: SimpleNamespace(
        load_existing=lambda: (client, auth),
    ))
    google = SimpleNamespace(
        transport=FakeGoogleHealthTransport(), token_health=_auth_result,
        load_access_token=lambda **k: ("synthetic", _auth_result()),
        _read_tokens=lambda: SimpleNamespace(granted_scopes=lambda: ALLOWED_SCOPES),
    )
    monkeypatch.setattr(
        owner_refresh, "GoogleAuthService",
        lambda *a, include_steps=False, **k: granted() if include_steps else google,
    )
    def acquire(settings, plan, **kwargs):
        return steps.acquire_steps(
            settings, plan, transport=Transport(response(raw(plan.day))), **kwargs,
        )
    monkeypatch.setattr(owner_refresh, "acquire_steps", acquire)

    for selected_day, expected_dates in ((day, 1), (date(2099, 1, 4), 2)):
        set_clock(monkeypatch, selected_day)
        report = owner_refresh.run_owner_refresh(
            settings, include_google_steps=True, google_steps_catchup=True,
            streams=("sleep", "hrv", "daily_hrv", "daily_resting_hr", "spo2", "daily_spo2",
                     "respiratory_rate_sleep", "daily_respiratory_rate"),
        )
        assert report.status == "succeeded", (
            report.garmin.status, report.garmin_training["status"], report.google.status,
            report.google_wearables_sleep.status, report.google_steps["status"],
            [(a.surface, a.status, a.failure_stage) for a in report.garmin.attempts
             if a.status not in {"succeeded", "empty"}],
        )
        assert report.google_steps["attempted_date_count"] == expected_dates
        assert report.google_steps["pending_date_count"] == 0
        assert len(count_checks) == 1
        count_checks.clear()
        preflight = report.timing["phases"]["sqlite_preflight"]
        assert set(preflight) == {"duration_ms", "foreign_key_check_ms", "process_cpu_ms"}
        assert preflight["process_cpu_ms"] >= 0
        normal = report.timing["phases"]["garmin_normal"]
        assert normal["duration_ms"] == sum(
            normal[key] for key in ("authorization_ms", "provider_calls_ms", "other_ms")
        )
        assert type(preflight["foreign_key_check_ms"]) is int
        assert 0 <= preflight["foreign_key_check_ms"] <= preflight["duration_ms"]
        timing = report.timing["phases"]["google_steps"]
        assert all(isinstance(timing[k], int) for k in ("authorization_ms", "data_http_ms",
                                                        "persistence_ms"))
        assert timing["retry_backoff_ms"] is None

    standalone = steps.acquire_steps(
        settings, steps.StepsPlan(day), auth_service=granted(),
        transport=Transport(response(raw(day))),
    )
    assert standalone["status"] == "observed"
    assert len(count_checks) == 1
    count_checks.clear()
    garmin_sync.GarminIncrementalSync(settings, client=client, auth_result=auth).run(
        as_of=day, trailing_window_days=1,
    )
    assert len(count_checks) == 1
    count_checks.clear()
    training = owner_refresh.GarminTrainingSync(settings, client=client, auth_result=auth)
    training.run(start=day, end=day)
    assert len(count_checks) == 1
    count_checks.clear()
    owner_refresh.run_google_refresh(
        settings, start=day, end=day, auth_service=google, streams=["sleep"],
    )
    assert len(count_checks) == 1


def test_garmin_client_timing_includes_errors_and_each_page_once(monkeypatch, tmp_path):
    from test_garmin_incremental_sync import AS_OF, FakeSyncClient

    pages = iter([[{}] * garmin_sync.ACTIVITY_PAGE_SIZE, []])
    client = FakeSyncClient(
        errors={"get_sleep_data": TimeoutError("private")},
        responses={"connectapi": lambda *a, **k: next(pages)},
    )
    timing = garmin_sync.GarminPhaseTiming(authorization_ns=2_000_000)
    sync = garmin_sync.GarminIncrementalSync(
        Settings(data_dir=tmp_path / "unused"), client=client, phase_timing=timing,
    )
    ticks = iter([0, 1_900_000, 5_000_000, 5_200_000, 9_000_000, 10_100_000])
    monkeypatch.setattr(garmin_sync, "monotonic_ns", ticks.__next__)
    surfaces = {s.code: s for s in garmin_sync.PRODUCTION_SYNC_SURFACES}
    budget = garmin_sync._SyncBudget(max_requests=3)
    assert sync._fetch(surfaces["sleep"], AS_OF, AS_OF, AS_OF, budget)[1] is not None
    assert sync._fetch(surfaces["activities"], None, AS_OF, AS_OF, budget)[2] == 2
    assert sync._fetch(surfaces["sleep"], AS_OF, AS_OF, AS_OF, budget)[2] == 0
    assert len(client.calls) == 3
    assert timing.as_dict(15) == {
        "duration_ms": 15, "authorization_ms": 2, "provider_calls_ms": 3, "other_ms": 10,
    }


def test_invalid_foreign_key_stops_before_auth_and_retry_scans_again(
    monkeypatch, tmp_path, count_checks,
):
    settings = _established_settings(tmp_path)
    count_checks.clear()
    with sqlite3.connect(resolve_runtime_paths(settings).database) as conn:
        conn.execute("CREATE TABLE synthetic_parent (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE synthetic_child (id INTEGER REFERENCES synthetic_parent)")
        conn.execute("INSERT INTO synthetic_child VALUES (1)")
    monkeypatch.setattr(owner_refresh, "GarminAuthService", lambda *a, **k: pytest.fail("auth"))
    for expected in (1, 2):
        with pytest.raises(
            owner_refresh.OwnerRefreshRuntimeError, match="database_preparation_failed",
        ):
            owner_refresh.run_owner_refresh(settings)
        assert len(count_checks) == expected


@pytest.mark.parametrize(
    ("initial", "during", "fail"),
    [
        (-2000, -131072, False),
        (500, -131072, True),
        (16384, 16384, False),  # 16,384 pages at 8 KiB already provide 128 MiB.
        (-196608, -196608, False),
    ],
)
def test_cache_is_scoped_to_full_check(tmp_path, initial, during, fail):
    paths = prepare_runtime(Settings(data_dir=tmp_path / "runtime"))
    observed = []

    def configure(db, _record):
        db.execute("PRAGMA page_size=8192")
        db.execute(f"PRAGMA main.cache_size={initial}")

    def observe(_conn, cursor, statement, _params, _context, _many):
        if statement == "PRAGMA foreign_key_check":
            observed.append(cursor.connection.execute("PRAGMA main.cache_size").fetchone()[0])
            if fail:
                raise RuntimeError("synthetic check failure")
        elif observed and statement == "PRAGMA foreign_keys=ON":
            observed.append(cursor.connection.execute("PRAGMA main.cache_size").fetchone()[0])

    event.listen(Engine, "connect", configure)
    event.listen(Engine, "before_cursor_execute", observe)
    try:
        if fail:
            with pytest.raises(RuntimeError, match="synthetic check failure"):
                migrate_database(paths)
        else:
            migrate_database(paths)
        assert observed == [during, initial]
    finally:
        event.remove(Engine, "before_cursor_execute", observe)
        event.remove(Engine, "connect", configure)
