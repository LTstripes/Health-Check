"""Completed dates only. The second cohort knows the level at 16:00 and nothing later."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from healthcheck.analytics.similar_mornings import Reading, evening_check
from healthcheck.db.models import GarminRawPayload, GarminSourceRecord
from healthcheck.garmin import charge_observations as reader
from healthcheck.web import charge, statistics
from test_charge_hours import detail_payload
from test_charge_observations import DAY, NOW, seed_morning, seed_samples
from test_charge_ui import URL
from test_charge_ui import desktop as desktop
from test_stress_baseline import acquire
from test_stress_baseline import database as database

PAST = DAY - timedelta(days=1)


def prior(age):
    return PAST - timedelta(days=age)


def slots(age, anchor, outcome):
    return {h: Reading(datetime.combine(prior(age), time(h), reader.ZONE), value)
            for h, value in ((16, anchor), (20, outcome)) if value is not None}


def test_order_inclusive_bounds_and_no_lookahead():
    window = {prior(i): slots(i, level, 10) for i, level in [
        (-1, 50), (0, 50), (1, 40), (2, 60), (3, 61), (4, 48), (6, 49),
        (9, None), (180, 50), (181, 50),
    ]}
    result = evening_check(PAST, None, window)
    assert [d for d, _, _ in result.rows] == [prior(i) for i in (180, 6, 4, 1, 2)]
    assert result.updated == result.actual == 10 and result.morning_error is None


def test_freeze_twelve_even_with_missing_outcomes_and_zeros():
    window = {prior(i): slots(i, 0, 0 if i > 6 else None) for i in range(14)}
    sparse = evening_check(PAST, 55, window)
    assert sparse.anchor == 0 and sparse.updated is None and sparse.measured == 6
    assert [d for d, _, _ in sparse.rows] == [prior(i) for i in range(1, 13)]
    window[prior(3)] = slots(3, 0, 0)
    complete = evening_check(PAST, 55, window)
    assert complete.updated == 0 and complete.actual is None and complete.updated_error is None
    window[PAST] = slots(0, 0, 0)
    changed = evening_check(PAST, 12, window)
    assert changed.rows == complete.rows and changed.updated == changed.updated_error == 0
    assert changed.morning_error == 12


def test_fractional_boundary_ties_and_even_median_before_display_rounding():
    levels = [22.2, 32.2, 12.2, 32.2001, 12.1999, 22, 23, 22, 23]
    window = {prior(i): slots(i, x, 0.1 if i % 2 else 0.2) for i, x in enumerate(levels)}
    result = evening_check(PAST, Decimal("0.25"), window)
    assert [d for d, _, _ in result.rows] == [prior(i) for i in (5, 7, 6, 8, 1, 2)]
    assert result.updated == Decimal("0.15")
    assert result.morning_error == result.updated_error == Decimal("0.05")
    assert result.improvement == 0


def test_four_are_too_few_and_a_missing_anchor_does_not_hide_the_fact():
    window = {prior(i): slots(i, 39, 28) for i in range(5)}
    assert evening_check(PAST, 22, window).updated is None
    window[PAST] = slots(0, None, 30)
    result = evening_check(PAST, 22, window)
    assert not result.rows and result.actual == 30 and result.morning_error == 8
    assert result.updated is None and result.updated_error is None


def seed(db, day, anchor, evening, *, status="MEASURED", delta_ms=0, **kwargs):
    body = detail_payload(day)
    row = body["bodyBatteryValuesArray"][1]
    row[0] += delta_ms
    row[1:3] = [status, anchor]
    body["bodyBatteryValuesArray"][2][2] = evening
    return acquire(db, day, surface="stress", extra=body, **kwargs).source.id


def test_full_window_batched_originals_exact_source_and_instant(database):
    identity = seed(database, PAST, 50, 0)
    seed(database, prior(1), 40, 20, status="MODELED")
    seed(database, prior(2), 40, 21, delta_ms=1)
    seed(database, prior(3), 40, 22, status="RESET")
    seed(database, prior(4), 40, 23, zone="UTC")
    seed(database, prior(5), 40, 24, account="other-account")
    seed(database, prior(6), 40, 25)
    seed(database, prior(180), 44, 30)
    seed(database, prior(181), 44, 31)
    seed(database, DAY, 44, 32)
    queries = []
    event.listen(database[1], "before_cursor_execute",
                 lambda _c, _cur, sql, *_: queries.append(sql) if "SELECT" in sql else None)
    result = reader.read_evening_window(*database[2:], identity, PAST, NOW)
    assert len(queries) <= 3
    assert result[PAST][16].level == 50 and result[PAST][20].level == 0
    assert result[prior(180)][16].level == 44
    assert all(16 not in result.get(prior(i), {}) for i in (1, 2, 3, 4, 5))
    assert not {prior(181), DAY}.intersection(result)
    for invalid in (DAY, DAY + timedelta(days=1)):
        with pytest.raises(ValueError):
            reader.read_evening_window(*database[2:], identity, invalid, NOW)


def test_hash_damage_is_local_to_the_day(database):
    source = seed(database, PAST, 33, 8)
    original = database[2].scalar(select(GarminRawPayload))
    digest = original.content_hash
    (database[3].artifacts_root / f"payloads/{digest[:2]}/{digest}.json").write_bytes(b"{}")
    seed(database, prior(1), 34, 9)
    result = reader.read_evening_window(*database[2:], source, PAST, NOW)
    assert not result.get(PAST)
    assert result[prior(1)][16].level == 34


def test_duplicate_parent_with_unavailable_original_excludes_date(database):
    source = seed(database, PAST, 30, 20)
    other = seed(database, PAST, 29, 27, account="separate")
    session = database[2]
    record = GarminSourceRecord
    parent = session.scalar(select(record).where(
        record.garmin_source_id == source, record.source_path == "payload",
    ))
    unrelated = session.scalar(select(GarminRawPayload.id).where(
        GarminRawPayload.garmin_source_id == other,
    ))
    fields = {c.name: getattr(parent, c.name) for c in record.__table__.columns
              if c.name not in {"id", "idempotency_key", "raw_payload_id"}}
    session.add(record(**fields, raw_payload_id=unrelated, idempotency_key="synthetic-duplicate"))
    session.flush()
    window = reader.read_evening_window(*database[2:], source, PAST, NOW)
    assert not window.get(PAST)


@pytest.mark.parametrize(("offset", "message"), [
    (0.004, "Разница меньше 0,01 балла"),
    (0.01, "Разница 0,01 балла"),
])
def test_exact_match_is_decided_before_rounding(database, desktop, offset, message):
    for i in range(7):
        seed_morning(database, prior(i), 62)
        seed(database, prior(i), 60 if i else 30, 20 + offset if i else 20)
        seed(database, prior(10 + i), 30, 20)
    page = desktop.get(URL, params={"day": str(PAST)})
    check = page.context["view"]["evening"]
    assert check.improvement == Decimal(str(offset))
    assert page.text.count("Точное совпадение") == 1
    assert message in page.text and "Уточнение по 16:00 ближе к факту" in page.text
    assert "одинаково близки" not in page.text


@pytest.mark.parametrize(("actual", "label"), [
    (20, "Точное совпадение"),
    (21, "Уточнение по 16:00 ближе к факту на 18 баллов"),
    (30, "Оба ориентира одинаково близки к факту"),
    (39, "Утренний ориентир ближе к факту на 18 баллов"),
])
def test_yesterday_preserves_morning_cohort_and_compares_errors(database, desktop, actual, label):
    source = seed_morning(database, PAST, 62)
    seed_samples(database, PAST, levels=(60, 31, 20))
    seed(database, PAST, 30, actual)
    for i in range(1, 7):
        seed_morning(database, prior(i), 62)
        seed(database, prior(i), 60, 40)
        seed(database, prior(10 + i), 30, 20)
    writes = []
    event.listen(database[1], "before_cursor_execute",
                 lambda _c, _cur, sql, *_: writes.append(sql)
                 if sql.strip().split()[0].upper() in {"UPDATE", "INSERT", "DELETE"} else None)
    today = desktop.get(URL)
    assert f'?day={PAST}&amp;garmin_source_id={source}">Вчера</a>' in today.text
    assert 'id="evening"' not in today.text
    response = desktop.get(URL, params={"day": str(PAST), "garmin_source_id": source})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    view = response.context["view"]
    check = view["evening"]
    assert (check.morning, check.updated, check.actual, check.anchor) == (40, 20, actual, 30)
    assert check.measured == 6 and view["actual"].level == 31
    assert view["hours"][2].typical == 40
    assert label in response.text
    assert "Разница " in response.text
    assert f'?day={prior(11)}&amp;garmin_source_id={source}#evening' in response.text
    assert not writes


def test_no_wake_or_evening_required_for_independent_estimate(database, desktop):
    seed(database, PAST, 32, None)
    for i in range(1, 6):
        seed(database, prior(i), 32, 0)
    page = desktop.get(URL, params={"day": str(PAST)})
    check = page.context["view"]["evening"]
    assert check.updated == 0 and check.morning is check.actual is None
    assert "Нет замера в 20:00" in page.text and "ближе к факту" not in page.text


def test_same_rounding_for_readings_quartiles_medians_and_differences(database, desktop):
    for i in range(6):
        seed_morning(database, prior(i), 62)
        seed_samples(database, prior(i), levels=(60, 2.675 if i else 5, 0))
        seed(database, prior(i), 31, 2.675)
    page = desktop.get(URL, params={"day": str(PAST)})
    view = page.context["view"]
    assert view["comparison"].quartiles[1] == view["hours"][1].typical == Decimal("2.675")
    assert view["hours"][1].deviation == Decimal("2.325")
    assert page.text.count("Точное совпадение") == 2
    assert "2,67" not in page.text and "2,68" in page.text
    assert page.text.count("+2,32") == 2
    assert page.text.count("<dd>2,68</dd>") == 3


def test_missing_exact_anchor_never_uses_separate_series(database, desktop):
    seed_samples(database, PAST)
    seed(database, PAST, 50, 6, delta_ms=-60_000)
    page = desktop.get(URL, params={"day": str(PAST)})
    assert "Нет подтверждённого замера ровно в 16:00" in page.text
    assert page.context["view"]["actual"].level == 23
    assert page.context["view"]["evening"].anchor is None


def test_no_expanded_today_search_and_separate_failure(database, desktop, monkeypatch):
    seed(database, PAST, 30, 4)
    calls = []

    def incomplete(_session, _store, _source, day, _at):
        calls.append(day)
        raise reader.IncompleteChargeRead("synthetic")

    monkeypatch.setattr(charge, "read_evening_window", incomplete)
    monkeypatch.setattr(statistics, "steps_evaluation_instant",
                        lambda: datetime.combine(PAST, time(21), UTC))
    today = desktop.get(URL)
    assert today.context["view"]["day"] == DAY and not calls
    page = desktop.get(URL, params={"day": str(PAST)})
    assert page.status_code == 200 and calls == [PAST]
    assert "Не удалось проверить весь период" in page.text and "synthetic" not in page.text
    assert page.context["view"]["hours"][2].reading.level == 4
    assert page.context["view"]["evening"] is None
