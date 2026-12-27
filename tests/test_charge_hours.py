"""Independent exact slots from a synthetic stress original, including current-day gaps."""

from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import select

from healthcheck.analytics.similar_mornings import Morning, Reading, charge_hours, compare
from healthcheck.db.models import RawArtifact
from healthcheck.garmin import charge_observations as reader
from test_charge_observations import DAY, NOW, milliseconds, seed_morning, seed_samples
from test_charge_ui import desktop as desktop
from test_stress_baseline import acquire
from test_stress_baseline import database as database


def detail_payload(day, value=36):
    start = datetime.combine(day, time())
    end = start + timedelta(days=1)
    return {
        "calendarDate": str(day),
        "startTimestampLocal": start.isoformat(),
        "startTimestampGMT": (start - timedelta(hours=3)).isoformat(),
        "endTimestampLocal": end.isoformat(),
        "endTimestampGMT": (end - timedelta(hours=3)).isoformat(),
        "bodyBatteryValueDescriptorsDTOList": [
            {"bodyBatteryValueDescriptorIndex": i, "bodyBatteryValueDescriptorKey": k}
            for i, k in enumerate(("timestamp", "bodyBatteryStatus", "bodyBatteryLevel",
                                   "bodyBatteryVersion"))
        ],
        "bodyBatteryValuesArray": [
            [milliseconds(day, hour - 3), "MEASURED", level, 3.0]
            for hour, level in ((12, value), (16, 77), (20, 0), (22, 12))
        ],
    }


def detail(db, day, value=36, **kwargs):
    return acquire(db, day, surface="stress", extra=detail_payload(day, value), **kwargs).source.id


def test_exact_slots_today_no_future_zeros_and_no_afternoon_replacement(database):
    source = detail(database, DAY)
    read = reader.read_detailed_hours
    assert read(*database[2:], "wrong", [DAY], NOW) == {}
    assert list(read(*database[2:], source, [DAY], NOW)[DAY]) == [12]
    past = read(*database[2:], source, [DAY], NOW + timedelta(days=1))[DAY]
    assert {h: r.level for h, r in past.items()} == {12: 36, 20: 0, 22: 12}
    with pytest.raises(ValueError):
        read(*database[2:], source, [DAY + timedelta(days=1)], NOW)
    with pytest.raises(ValueError):
        read(*database[2:], source, [DAY] * 14, NOW)


@pytest.mark.parametrize("cell,value", [
    (0, milliseconds(DAY, 9) + 1), (1, "MODELED"), (1, "RESET"), (1, None),
    (2, False), (2, None), (2, 101), (2, -1),
])
def test_no_nearest_or_estimated_fallback(cell, value):
    payload = detail_payload(DAY)
    payload["bodyBatteryValuesArray"][0][cell] = value
    assert not reader._measured_hours(payload, DAY, NOW)


def test_short_window_valid_only_today():
    payload = detail_payload(DAY)
    payload.update(endTimestampGMT=f"{DAY}T10:00:00", endTimestampLocal=f"{DAY}T13:00:00")
    payload["bodyBatteryValuesArray"] = payload["bodyBatteryValuesArray"][:1]
    assert reader._measured_hours(payload, DAY, NOW)[12].level == 36
    assert not reader._measured_hours(payload, DAY, NOW + timedelta(days=1))


@pytest.mark.parametrize("extra", [
    {"startTimestampLocal": str(DAY)},
    {"endTimestampLocal": str(DAY + timedelta(days=1))},
    {"startTimestampGMT": str(DAY - timedelta(days=1))},
    {"utcOffsetMinutes": 120}, {"timeZoneId": "UTC"}, {"timeZone": "Unknown/Nowhere"},
    {"sourceUtcOffsetMinutes": 180, "utcOffset": "-01:00"},
    {"timeZone": "Europe/Moscow", "timezone": "UTC"},
])
def test_both_series_reject_date_only_or_conflicting_time_evidence(extra):
    body = detail_payload(DAY)
    body.update(extra)
    assert not reader._measured_hours(body, DAY, NOW)
    body["date"] = body.pop("calendarDate")
    body["bodyBatteryValueDescriptorDTOList"] = body.pop("bodyBatteryValueDescriptorsDTOList")
    assert not reader._samples(body, DAY, NOW)


def test_stress_original_zone_checked_even_when_parent_loses_zone(database):
    source = detail(database, DAY, zone="UTC")
    assert not reader.read_detailed_hours(*database[2:], source, [DAY], NOW).get(DAY)


@pytest.mark.parametrize("fault", ["duplicate", "descriptor", "wrong_day", "timezone", "digest"])
def test_reject_conflicts_and_bad_artifact(database, fault):
    body = detail_payload(DAY)
    if fault == "duplicate":
        body["bodyBatteryValuesArray"].append(body["bodyBatteryValuesArray"][0])
    elif fault == "descriptor":
        body["bodyBatteryValueDescriptorsDTOList"][0]["bodyBatteryValueDescriptorIndex"] = 1
    elif fault == "timezone":
        body["endTimestampGMT"] = f"{DAY}T22:00:00"
    elif fault == "wrong_day":
        body["date"] = str(DAY - timedelta(days=1))
    source = acquire(database, DAY, surface="stress", extra=body).source.id
    if fault == "digest":
        file = database[2].scalar(select(RawArtifact))
        (database[3].artifacts_root / file.relative_storage_path).write_bytes(b"{}")
    result = reader.read_detailed_hours(*database[2:], source, [DAY], NOW)
    assert not result.get(DAY)


def test_hour_denominators_change_median_and_noon_before_wake():
    target = Morning(DAY, 20, 25200, 450)
    others = [Morning(DAY - timedelta(days=i), 20 + i, 25200, 450 if i < 6 else 720)
              for i in range(1, 8)]
    values = {m.day: {12: Reading(datetime.combine(m.day, time(12), reader.ZONE), 25)}
              for m in [target, *others]}
    comparison = compare(others, {})
    noon, afternoon, evening, _ = charge_hours(target, None, comparison, values)
    assert (noon.measured, noon.typical, noon.typical_change, noon.change) == (5, 25, 2, 5)
    assert afternoon.reading is None and evening.typical is None
    del values[others[0].day]
    noon = charge_hours(target, None, comparison, values)[0]
    assert noon.measured == 4 and noon.typical is None and noon.typical_change is None


def test_detail_route_keeps_same_cohort_and_distinct_series(database, desktop):
    for age in range(7):
        day = DAY - timedelta(days=age)
        seed_morning(database, day, 70)
        seed_samples(database, day)
        detail(database, day, 51 if age == 0 else 48)
    response = desktop.get("/statistics/charge")
    assert response.status_code == 200
    noon, afternoon, evening, late = response.context["view"]["hours"]
    assert (noon.reading.level, noon.typical, noon.change) == (51, 48, -19)
    assert afternoon.typical == 23 and afternoon.reading.level == 23
    assert evening.reading is None and (evening.typical, evening.measured) == (0, 6)
    assert late.typical_change == -58
    assert "Обычно от подъёма" in response.text and "+3" in response.text
    assert "−58" in response.text and "6 из 6" in response.text
