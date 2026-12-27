"""Synthetic Garmin evidence through production persistence, without provider calls."""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import select

from healthcheck.db.models import GarminSourceRecord, RawArtifact
from healthcheck.garmin import charge_observations as reader
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminCollectionScope, GarminPersistenceRepository
from healthcheck.garmin.sync import _normalize_provider_payload, _prepare_normalization_result
from test_body_battery_read import SURFACE, duplicate, sample
from test_garmin_completed_steps import acquire
from test_overview_completed import IDENTITY
from test_sleep_production_shape import SURFACE as SLEEP
from test_stress_baseline import database as database

DAY = date(2099, 4, 20)
NOW = datetime(2099, 4, 20, 15, tzinfo=UTC)


def milliseconds(day, hour):
    return int(datetime.combine(day, time(hour), UTC).timestamp() * 1000)


def seed_morning(db, day, level=66, offset=3):
    session, store = db[2:]
    repo = GarminPersistenceRepository(session, payload_store=store)
    if day == DAY:
        payload = {"calendarDate": str(day), "bodyBatteryAtWakeTime": level, "totalSteps": 15}
        result = repo.persist_result(
            normalize_garmin_payload(payload, stream="daily_health", source_identity=IDENTITY),
            payload=payload, received_at=NOW, collection_scope=GarminCollectionScope(
                "daily_summary", "daily_health", "day_singleton", day, day, True),
        )
    else:
        result = acquire(session, store, day=day, window_day=day, at=NOW,
                         account=IDENTITY.source_instance_id,
                         extra={"bodyBatteryAtWakeTime": level})
    start = milliseconds(day, 0)
    end = milliseconds(day, 8)
    body = {"dailySleepDTO": {
        "calendarDate": str(day), "sleepTimeSeconds": 27600,
        "sleepStartTimestampLocal": start, "sleepStartTimestampGMT": start - 10800000,
        "sleepEndTimestampLocal": end, "sleepEndTimestampGMT": end - offset * 3600000,
    }}
    begin = datetime.combine(day, time()) - timedelta(hours=3)
    body["sleepLevels"] = [
        {"startGMT": (begin + timedelta(hours=i)).isoformat(),
         "endGMT": (begin + timedelta(hours=i + 2)).isoformat(), "activityLevel": i / 2}
        for i in range(0, 8, 2)
    ]
    normalized = normalize_garmin_payload(body, stream="sleep", source_identity=IDENTITY)
    repo.persist_result(
        _prepare_normalization_result(SLEEP, body, normalized, day=day),
        payload=body, source_filename="sleep.json", received_at=NOW,
    )
    session.commit()
    return result.source.id


def seed_samples(db, day=DAY, *, end_hour=24, offset=3, levels=(48, 23, 0)):
    session, store = db[2:]
    start = datetime.combine(day, time())
    end = start + timedelta(hours=end_hour)
    body = {
        "date": str(day), "startTimestampLocal": start.isoformat(),
        "startTimestampGMT": (start - timedelta(hours=3)).isoformat(),
        "endTimestampLocal": end.isoformat(),
        "endTimestampGMT": (end - timedelta(hours=offset)).isoformat(),
        "bodyBatteryValueDescriptorDTOList": [
            {"bodyBatteryValueDescriptorIndex": i, "bodyBatteryValueDescriptorKey": k}
            for i, k in enumerate(("timestamp", "bodyBatteryLevel"))
        ],
        "bodyBatteryValuesArray": [
            [milliseconds(day, h), value] for h, value in zip((5, 13, 17), levels)
        ],
    }
    adapted = _normalize_provider_payload(SURFACE, body, day=day)
    normalized = normalize_garmin_payload(adapted, stream="intraday", source_identity=IDENTITY)
    result = _prepare_normalization_result(SURFACE, body, normalized, day=day)
    saved = GarminPersistenceRepository(session, payload_store=store).persist_result(
        result, payload=body, received_at=NOW, collection_scope=GarminCollectionScope(
            surface="body_battery", stream="intraday", kind="day_series",
            window_start=day, window_end=day, complete=True,
            source_path_prefixes=("payload.bodyBatteryValuesArray",),
        ),
    )
    session.commit()
    return saved.source.id


def test_today_and_completed_mornings_are_separate(database):
    prior = DAY - timedelta(days=1)
    travel = DAY - timedelta(days=2)
    source = seed_morning(database, prior, 0)
    seed_morning(database, travel, offset=2)
    seed_morning(database, DAY)
    history = reader.read_mornings(*database[2:], source, DAY, NOW)
    assert history[DAY].complete and history[DAY].charge == 66
    assert history[DAY].wake_clock == "08:00"
    assert history[prior].charge == 0 and history[prior].sleep_seconds == 27600
    assert history[travel].wake_minute is None
    assert sum(m.complete for m in history.values()) == 2


def test_partial_today_no_future_or_scalar_alias(database):
    source = seed_samples(database)
    points = reader.read_samples(*database[2:], source, [DAY], NOW)
    assert [(p.clock, p.level) for p in points[DAY]] == [("08:00", 48), ("16:00", 23)]
    assert reader.read_samples(*database[2:], "other", [DAY], NOW) == {}
    assert reader.read_samples(*database[2:], source, [DAY], NOW + timedelta(days=1))[
        DAY][-1].level == 0


def test_original_duplicate_policy_and_ambiguous_descriptors():
    pair = [milliseconds(DAY, 13), 0]
    body = {
        "date": str(DAY), "startTimestampLocal": f"{DAY}T00:00:00",
        "startTimestampGMT": f"{DAY - timedelta(days=1)}T21:00:00",
        "endTimestampLocal": f"{DAY}T18:00:00", "endTimestampGMT": f"{DAY}T15:00:00",
        "bodyBatteryValueDescriptorDTOList": [
            {"bodyBatteryValueDescriptorIndex": i, "bodyBatteryValueDescriptorKey": k}
            for i, k in enumerate(("timestamp", "bodyBatteryLevel"))
        ],
        "bodyBatteryValuesArray": [pair, pair],
    }
    assert list(reader._samples([body], DAY, NOW)) == [0]
    assert not reader._samples(dict(body, bodyBatteryValuesArray=[pair, [pair[0], 9]]), DAY, NOW)
    body["bodyBatteryValueDescriptorDTOList"][0]["index"] = 1
    assert not reader._samples(body, DAY, NOW)


@pytest.mark.parametrize("fault", [
    "digest", "unit", "path", "collision", "value", "instant", "index", "parent_zone",
    "parent_offset", "sample_zone",
])
def test_reject_bad_evidence(database, fault):
    source = seed_samples(database)
    session, store = database[2:]
    record, metric = sample((session, store), DAY)
    if fault == "digest":
        file = session.scalar(select(RawArtifact))
        (store.artifacts_root / file.relative_storage_path).write_bytes(b"{}")
    elif fault == "collision":
        duplicate((session, store), record, metric)
    elif fault == "unit":
        metric.unit = "percent"
    elif fault == "path":
        metric.field_path = "payload.bodyBattery"
    elif fault == "value":
        metric.value_number = 99
    elif fault == "index":
        record.record_index += 1
    elif fault == "sample_zone":
        record.source_timezone = "UTC"
    elif fault.startswith("parent_"):
        parent = session.scalar(select(GarminSourceRecord).where(
            GarminSourceRecord.source_path == "payload"))
        if fault == "parent_zone":
            parent.source_timezone = "UTC"
        else:
            parent.source_utc_offset_minutes = 120
    else:
        record.source_timestamp_utc += timedelta(minutes=1)
    session.flush()
    assert reader.read_samples(session, store, source, [DAY], NOW + timedelta(days=1))[DAY] == ()


@pytest.mark.parametrize("missing", [1, 2])
def test_unrelated_evening_gap_cannot_delete_afternoon(database, missing):
    source = seed_samples(database)
    session, store = database[2:]
    row = session.scalar(select(GarminSourceRecord).where(
        GarminSourceRecord.source_path == f"payload.bodyBatteryValuesArray[{missing}]"))
    row.projection_status, row.retired_at, row.retire_reason = "retired", NOW, "synthetic"
    session.flush()
    result = reader.read_samples(session, store, source, [DAY], NOW + timedelta(days=1))[DAY]
    assert [r.level for r in result] == ([48, 23] if missing == 2 else [])


def test_zone_change_partial_archive_and_limits(database, monkeypatch):
    first, second = DAY - timedelta(days=1), DAY - timedelta(days=2)
    source = seed_samples(database, first, offset=5)
    seed_samples(database, second, end_hour=18, levels=(50, 40))
    seed_samples(database, end_hour=18, levels=(50, 40))
    points = reader.read_samples(*database[2:], source, [first, second, DAY], NOW)
    assert not points[first] and not points[second] and len(points[DAY]) == 2
    monkeypatch.setattr(reader, "MAX_PERIOD_RECORDS", 1)
    with pytest.raises(reader.IncompleteChargeRead):
        reader.read_samples(*database[2:], source, [first, DAY], NOW)
