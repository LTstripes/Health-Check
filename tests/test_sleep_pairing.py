"""Persisted sleep fixture helpers and Google source identity regressions."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from healthcheck.analytics.sleep_source_view import read_source_sleep_night
from healthcheck.db.models import GoogleSource, GoogleSourceRecord
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.contracts import (
    GoogleQueryContext,
    GoogleQueryMode,
    GoogleSourceIdentity,
    GoogleSourceKind,
    GoogleStream,
)
from healthcheck.google.normalization import normalize_google_payload
from healthcheck.google.persistence import GooglePersistenceRepository
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from sleep_fixtures import sleep_database

GARMIN_SLEEP_FIXTURE = Path(__file__).parent / "fixtures" / "garmin" / "sleep.json"
FITBIT_SOURCE = "users/me/dataSources/raw:com.google.sleep:com.fitbit.Fitbit:synthetic"


@pytest.fixture
def pairing_database(tmp_path, request, tmp_path_factory):
    yield from sleep_database(tmp_path, request, tmp_path_factory)


def _persist_garmin(session, paths):
    payload = json.loads(GARMIN_SLEEP_FIXTURE.read_text(encoding="utf-8"))
    result = normalize_garmin_payload(payload)
    outcome = GarminPersistenceRepository(
        session,
        payload_store=ContentAddressedGarminPayloadStore(paths.root / "garmin-artifacts"),
    ).persist_result(result, payload=GARMIN_SLEEP_FIXTURE.read_bytes())
    return outcome


def _google_identity(
    *, family: str | None = None, source_instance_id: str = FITBIT_SOURCE
) -> GoogleSourceIdentity:
    if family is not None:
        return GoogleSourceIdentity(
            source_kind=GoogleSourceKind.FAMILY_AGGREGATE,
            source_instance_id=family,
        )
    return GoogleSourceIdentity(
        source_kind=GoogleSourceKind.DATA_SOURCE,
        source_instance_id=source_instance_id,
        platform="fitbit",
        recording_method="automatic",
    )


def _google_payload(
    *,
    name: str,
    main: bool | None = True,
    nap: bool | None = False,
    manually_edited: bool | None = False,
    data_source: bool = True,
) -> dict[str, object]:
    metadata = {
        key: value
        for key, value in {
            "main": main,
            "nap": nap,
            "manuallyEdited": manually_edited,
            "externalId": name,
        }.items()
        if value is not None
    }
    component: dict[str, object] = {
        "interval": {
            "startTime": "2099-01-01T22:00:00Z",
            "startUtcOffset": "10800s",
            "endTime": "2099-01-02T05:00:00Z",
            "endUtcOffset": "10800s",
            "civilStartTime": {"date": "2099-01-02", "time": "01:00:00", "zone": "Europe/Moscow"},
            "civilEndTime": {"date": "2099-01-02", "time": "08:00:00", "zone": "Europe/Moscow"},
        },
        "type": "STAGES",
        "stages": [],
        "outOfBedSegments": [],
        "metadata": metadata,
        "summary": {
            "minutesInSleepPeriod": "420",
            "minutesAfterWakeUp": "0",
            "minutesToFallAsleep": "10",
            "minutesAsleep": "410",
            "minutesAwake": "10",
            "stagesSummary": [],
        },
        "updateTime": "2099-01-02T08:04:00Z",
    }
    point: dict[str, object] = {"name": name, "sleep": component}
    if data_source:
        point["dataSource"] = {
            "recordingMethod": "AUTOMATIC",
            "platform": "fitbit",
            "device": {
                "formFactor": "WATCH",
                "manufacturer": "Fitbit",
                "displayName": "Fitbit Synthetic Watch",
            },
        }
    return {"dataPoints": [point]}


def _persist_google(
    session,
    paths,
    *,
    identity,
    payload,
    family=None,
    query_mode=GoogleQueryMode.LIST,
):
    query = GoogleQueryContext(
        query_mode=query_mode,
        data_source_family=family,
    )
    result = normalize_google_payload(
        payload,
        stream=GoogleStream.SLEEP,
        query=query,
        source_identity=identity,
    )
    return GooglePersistenceRepository(
        session,
        payload_store=ContentAddressedGooglePayloadStore(paths.root / "google-artifacts"),
    ).persist_result(result, payload=payload, received_at=datetime(2099, 1, 2, tzinfo=UTC))


def test_list_and_reconcile_share_explicit_source_identity(pairing_database):
    session, paths = pairing_database
    _persist_garmin(session, paths)
    payload = _google_payload(name="fitbit-list-reconcile")
    identity = _google_identity()
    _persist_google(
        session,
        paths,
        identity=identity,
        payload=payload,
        query_mode=GoogleQueryMode.LIST,
    )
    _persist_google(
        session,
        paths,
        identity=identity,
        payload=payload,
        query_mode=GoogleQueryMode.RECONCILE,
    )
    session.commit()

    assert session.scalar(select(func.count()).select_from(GoogleSource)) == 1
    assert session.scalar(select(func.count()).select_from(GoogleSourceRecord)) == 1


def test_source_query_is_host_timezone_invariant(pairing_database, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("runtime TZ switching is unavailable on this host")

    session, paths = pairing_database
    _persist_garmin(session, paths)
    _persist_google(
        session,
        paths,
        identity=_google_identity(),
        payload=_google_payload(name="fitbit-current"),
    )
    session.commit()

    original_tz = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
        first = read_source_sleep_night(session, provider="google", wake_date=date(2099, 1, 2))
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        time.tzset()
        second = read_source_sleep_night(session, provider="google", wake_date=date(2099, 1, 2))
    finally:
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        time.tzset()

    assert first == second
    assert len(first["sources"]) == 1
