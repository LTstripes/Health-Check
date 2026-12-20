"""#702. Synthetic saved payloads, regular Overview entry point and precedence."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from healthcheck.config import Settings
from healthcheck.garmin import sleep_original
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminCollectionScope, GarminPersistenceRepository
from healthcheck.web import overview_completed, overview_history, pages, period_brief_query
from healthcheck.web.ui_app import create_ui_app
from test_body_battery_read import seed_battery
from test_garmin_completed_steps import ABSENT, acquire
from test_overview_completed import IDENTITY
from test_stress_baseline import acquire as stress
from test_stress_baseline import database as database

FIRST = date(2099, 1, 8)
NOW = datetime(2099, 1, 15, 6, tzinfo=UTC)


def daily(db, day, value, *, at=NOW, status="succeeded", account=IDENTITY.source_instance_id,
          peak=71, oxygen=95, steps=ABSENT):
    return acquire(
        db[2], db[3], steps, day=day, at=at, account=account, status=status, window_day=day,
        extra={"averageStressLevel": value, "maxStressLevel": peak, "averageSpo2": oxygen},
    ).source.id


def sleep(db, day, *, original=None):
    body = {"dailySleepDTO": {"calendarDate": day.isoformat(), "sleepTimeSeconds": 24000,
                               "averageRespirationValue": 15.5}}
    result = normalize_garmin_payload(body, stream="sleep", source_identity=IDENTITY)
    saved = GarminPersistenceRepository(db[2], payload_store=db[3]).persist_result(
        result, payload=original or body, source_filename="sleep.json", received_at=NOW,
        collection_scope=GarminCollectionScope(
            surface="sleep", stream="sleep", kind="day_series",
            window_start=day, window_end=day, complete=True,
        ),
    )
    db[2].commit()
    return saved.source.id


@pytest.fixture
def client(database, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(pages, "datetime", Clock)
    monkeypatch.setattr(period_brief_query, "datetime", Clock)
    app, _ = create_ui_app(Settings(data_dir=database[0].root))
    app.state.engine = database[1]
    with TestClient(app, base_url="http://127.0.0.1:8120") as http:
        yield http


def overview(client, source):
    response = client.get("/brief", params={"preset": "7", "garmin_source_id": source})
    assert response.status_code == 200
    return response.context["overview"], response.text


def test_gaps_match_mean_delta_and_disclosure_without_steps_or_writes(database, client):
    for i in range(-7, 7):
        day = FIRST + timedelta(days=i)
        source = daily(database, day, 10 if i < 0 else 20, steps=None)
    stress(database, FIRST, 90, surface="stress")
    # A different account cannot reserve another date or contribute a value.
    stress(database, FIRST + timedelta(days=1), 55, account="other", surface="stress")
    daily(database, FIRST + timedelta(days=2), 88, account="other")
    sleep(database, FIRST)
    statements = []
    event.listen(database[1], "before_cursor_execute",
                 lambda _c, _cu, stmt, *_: statements.append(stmt.lstrip().split()[0].upper()))
    current, html = overview(client, source)
    assert not {"INSERT", "UPDATE", "DELETE"}.intersection(statements)
    data = current["period_stress"]
    assert data["eligible_days"] == 7 and data["mean_value"] == 30
    assert data["summary_days"] == 6 and data["previous_summary_days"] == 7
    assert [p["value"] for p in data["figure"]["points"]] == [90] + [20] * 6
    delta = next(row for row in current["comparison"]["items"] if row["metric"] == "stress")
    assert delta["difference"] == 20
    assert [len(item["days"]) for item in current["history"]] == [6, 7, 1]
    assert "Дополнено из сводок Garmin" in html and "15,5 вдохов/мин" in html
    assert "Дневная сводка" in html and "95 %" in html
    assert current["steps"]["items"][0]["mean_value"] is None


def test_null_collision_early_failed_and_tied_corrected_acquisitions(database, client):
    for i in range(7):
        day = FIRST + timedelta(days=i)
        source = daily(database, day, 50, at=NOW - timedelta(hours=1))
    stress(database, FIRST, None, surface="stress")
    conflict = FIRST + timedelta(days=1)
    stress(database, conflict, 10, record_id="a")
    stress(database, conflict, 60, record_id="b")
    daily(database, FIRST + timedelta(days=2), 22, status="failed")
    # Tied originals disagree on stress even though both have the same absent Steps.
    daily(database, FIRST + timedelta(days=3), 13, at=NOW - timedelta(hours=1))
    daily(database, FIRST + timedelta(days=4), 0)
    daily(database, FIRST + timedelta(days=5), 101, peak=-1, oxygen=False)
    daily(database, FIRST + timedelta(days=6), 99, at=NOW - timedelta(days=1))
    current, _ = overview(client, source)
    data = current["period_stress"]
    assert data["mean_value"] == 25 and data["eligible_days"] == 2
    assert [p["value"] for p in data["figure"]["points"]
            if p.get("from_summary")] == [0, 50]
    assert all("2099-01-13" not in dict(row["days"]) for row in current["history"])


def test_respiration_only_for_verified_unoccupied_wake_date(database, client, monkeypatch):
    source = sleep(database, FIRST)
    sleep(database, FIRST + timedelta(days=1), original={
        "dailySleepDTO": {"calendarDate": FIRST.isoformat(), "sleepTimeSeconds": 24000,
                          "averageRespirationValue": 22}})
    day = FIRST + timedelta(days=2)
    sleep(database, day)
    stress(database, day, None, filename="respiration.json", surface="respiration",
           extra={"avgSleepRespirationValue": None})
    with patch.object(
        sleep_original, "_read_original", wraps=sleep_original._read_original,
    ) as read:
        current, _ = overview(client, source)
    assert current["history"][0]["days"] == [("2099-01-08", 15.5)]
    assert read.call_count == 2
    monkeypatch.setattr(overview_history, "MAX_SLEEP_TOTAL", 1)
    assert not overview(client, source)[0]["history"]


def test_empty_days_and_invalid_or_early_fields_do_not_create_observations(database, client):
    source = daily(database, FIRST, True, peak=None, oxygen="99")
    daily(database, FIRST + timedelta(days=1), 42,
          at=datetime(2099, 1, 9, 20, 59, tzinfo=UTC))
    current, html = overview(client, source)
    assert not current["history"] and current["period_stress"]["mean_value"] is None
    assert "data-archive-vitals" not in html
    today = client.get("/brief?start_date=2099-01-15&end_date=2099-01-15")
    assert today.status_code == 200
    assert not today.context["overview"].get("history")


@pytest.mark.parametrize("length", [366, 367, 400])
def test_daily_limit_is_explicit_and_never_clips_the_period(database, client, length):
    source = daily(database, FIRST, 40)
    stress(database, FIRST + timedelta(days=1), 20, surface="stress")
    end = FIRST + timedelta(days=1)
    page = client.get("/brief", params={
        "start_date": (end - timedelta(days=length - 1)).isoformat(),
        "end_date": end.isoformat(), "garmin_source_id": source,
    })
    assert page.status_code == 200
    data = page.context["overview"]["period_stress"]
    assert data["days"] == length
    assert data["mean_value"] == (30 if length == 366 else 20)
    assert ("Дополнение из дневных сводок доступно" in page.text) == (length > 366)


def test_incomplete_daily_search_never_upgrades_an_early_candidate(database, client):
    source = daily(database, FIRST, 42)
    stress(database, FIRST + timedelta(days=1), 14, surface="stress")
    saved = acquire(database[2], database[3], 0, day=FIRST + timedelta(days=2),
                    account=IDENTITY.source_instance_id, at=NOW,
                    extra={"averageStressLevel": 90})
    digest = saved.raw_payload.content_hash
    path = database[0].payloads / digest[:2] / (digest + ".json")
    assert path.exists()
    path.write_bytes(b"{}")
    current, _ = overview(client, source)
    data = current["period_stress"]
    assert data["mean_value"] == 14 and not data.get("summary_days")
    assert not current["history"]


def morning(db, index, value, *, at=NOW, status="succeeded", account=IDENTITY.source_instance_id):
    return acquire(
        db[2], db[3], ABSENT, day=FIRST + timedelta(days=index), at=at,
        status=status, account=account, extra={"bodyBatteryAtWakeTime": value},
    ).source.id


def test_morning_only_shows_latest_available_zero_and_real_date(database, client):
    source = morning(database, 0, 100)
    morning(database, 1, 0)
    for i, value in enumerate((None, False, -1, 101, "20"), start=2):
        morning(database, i, value)
    morning(database, -1, 60)
    morning(database, 6, 90, account="other-account")
    current, html = overview(client, source)
    battery = current["body_battery"]
    assert battery["wake"] == [("2099-01-09", 0), ("2099-01-08", 100)]
    assert battery["selected"]["mean_value"] is None
    assert not battery["selected"]["daily_maxima"]
    assert not current["history"]
    assert 'При пробуждении · <b>0</b> · <time datetime="2099-01-09">' in html
    assert "Нет данных для дневных максимумов" in html
    assert "Нет пригодных измерений Body Battery" not in html
    assert "Дней со значением — 2 из 7" in html


def test_morning_never_overwrites_max_or_changes_comparison(database, client):
    source = morning(database, 0, 11)
    seed_battery(database[2], database[3], day=FIRST, values=(61, 78), received=NOW,
                 identity=IDENTITY, source_filename="body_battery.json")
    database[2].commit()
    before, _ = overview(client, source)
    morning(database, 2, 89)
    after, html = overview(client, source)
    bb = after["body_battery"]
    assert bb["wake"] == [("2099-01-10", 89), ("2099-01-08", 11)]
    assert bb["selected"]["mean_value"] == 78
    assert bb["figure"] == before["body_battery"]["figure"]
    assert after["comparison"] == before["comparison"]
    assert "Среднее дневных максимумов" in html and "При пробуждении" in html


def test_morning_does_not_use_stale_early_or_unproven_acquisitions(database, client):
    source = morning(database, 0, 70, at=NOW - timedelta(hours=1))
    morning(database, 0, None)
    morning(database, 1, 80, at=datetime(2099, 1, 9, 14, tzinfo=UTC))
    morning(database, 2, 60, status="failed")
    morning(database, 3, 50)
    morning(database, 3, 90)
    current, html = overview(client, source)
    assert not current["body_battery"].get("wake") and "data-bb-wake" not in html


def test_interleaved_stress_is_sorted_before_single_chart_and_keeps_precision(database, client):
    source = daily(database, FIRST + timedelta(days=2), 16.5)
    stress(database, FIRST + timedelta(days=1), 12, surface="stress")
    daily(database, FIRST, 10.5)
    # Observe input to the renderer. Its own sort must not hide an ordering bug.
    with patch.object(
        overview_completed, "dated_chart", wraps=overview_completed.dated_chart,
    ) as render:
        current, _ = overview(client, source)
    inputs = [call.args[0] for call in render.call_args_list
              if call.kwargs["start"] == FIRST and call.kwargs.get("zero_axis") is False]
    rows, = inputs
    assert [(p["date"], p["value"]) for p in rows] == [
        ("2099-01-08", 10.5), ("2099-01-09", 12), ("2099-01-10", 16.5)]
    assert current["period_stress"]["mean_value"] == 13
    assert current["period_stress"]["summary_days"] == 2
    assert [g["start"] for g in current["period_stress"]["figure"]["gaps"]] == ["2099-01-11"]


def test_incomplete_sleep_cannot_supply_respiration_even_with_retained_points(
    database, client, monkeypatch,
):
    source = sleep(database, FIRST)
    daily(database, FIRST, 14)
    original = overview_completed._period_mean

    def fail_sleep(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs["metric_code"] == "sleep_duration_seconds" and result["eligible_days"]:
            assert result["technical"]["points"]
            result.update(reason="read_unavailable", mean_value=None, mean_display=None)
        return result

    monkeypatch.setattr(overview_completed, "_period_mean", fail_sleep)
    with patch.object(sleep_original, "_read_original", side_effect=AssertionError):
        current, html = overview(client, source)
    assert current["period_sleep"]["reason"] == "read_unavailable"
    assert current["period_stress"]["mean_value"] == 14
    assert not any(row["night"] for row in current["history"])
    assert "15,5 вдохов/мин" not in html
