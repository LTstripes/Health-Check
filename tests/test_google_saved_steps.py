"""Saved Google Steps through production persistence and actual Statistics GET."""

from datetime import UTC, date, datetime, timedelta
from itertools import count

import pytest
from sqlalchemy import event, select

from healthcheck.db.models import GoogleRecordInterval, GoogleRecordMetric
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.contracts import FAMILY_ALL_SOURCES, INT64_MAX
from healthcheck.google.steps_read import read_saved_steps_window
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.web.owner_presentation import owner_date
from overview_html import parse_overview
from test_garmin_completed_steps import acquire
from test_google_steps_countsum import MISSING, NOW, civil, payload, persist
from test_google_steps_countsum import database as database
from test_sleep_account_cohort import _google
from test_statistics_ui import projection_database as projection_database
from test_statistics_ui import statistics_ui as statistics_ui

END = date(2099, 1, 3)


def read(session, *, days=7, source=None, end=END):
    return read_saved_steps_window(
        session,
        start_date=end - timedelta(days=days - 1),
        end_date=end,
        source_id=source,
    )


def cell(result, day=date(2099, 1, 2)):
    return next(c for c in result["cells"] if c["calendar_date"] == day)


@pytest.mark.parametrize("days", [7, 30])
@pytest.mark.parametrize(
    "value,state,expected",
    [
        ("0", "value", 0),
        (str(INT64_MAX), "value", INT64_MAX),
        (str(2**53 + 1), "value", 2**53 + 1),
        (MISSING, "missing", None),
        (None, "null", None),
        ("1.5", "invalid", None),
    ],
)
def test_typed_integer_states_and_honest_coverage(database, days, value, state, expected):
    _, session, _ = database
    persist(database, payload(value))
    result = read(session, days=days)
    assert len(result["cells"]) == days
    assert (cell(result)["state"], cell(result)["value"]) == (state, expected)
    if expected is not None:
        assert type(cell(result)["value"]) is int
    assert all(result[k] == "unknown" for k in ("coverage", "pagination", "timezone", "finality"))
    assert "total" not in result and "average" not in result
    assert cell(result, END)["state"] == "no_observation"
    assert result["search_complete"]


@pytest.mark.parametrize(
    "value,state", [("0", "value"), (None, "null"), (MISSING, "missing"), ("1.5", "invalid")]
)
def test_current_lower_or_nonvalue_correction_never_restores_old_number(database, value, state):
    _, session, _ = database
    persist(database, payload("999"))
    persist(database, payload(value), epoch=1)
    persist(database, payload("999"), epoch=-1)
    got = cell(read(session))
    assert got["state"] == state
    assert got["value"] == (0 if value == "0" else None)


def test_conflict_barrier_and_later_resolution(database):
    _, session, _ = database
    persist(database, payload("111"))
    persist(database, payload("222"))
    assert cell(read(session))["state"] == "invalid"
    assert cell(read(session))["value"] is None
    session.commit()
    persist(database, payload("111"), epoch=-1)
    assert cell(read(session))["value"] is None
    session.commit()
    persist(database, payload("0"), epoch=1)
    assert cell(read(session))["value"] == 0


def test_equivalent_civil_encodings_remain_ambiguous_no_sum(database):
    _, session, _ = database
    persist(database, payload("17"))
    raw = payload("17")
    del raw["rollupDataPoints"][0]["civilStartTime"]["time"]
    persist(database, raw, epoch=1)
    assert cell(read(session))["state"] == "ambiguous"
    assert cell(read(session))["value"] is None


@pytest.mark.parametrize("kind", ["partial", "nanoseconds", "multi_day", "overlap_before_window"])
def test_non_daily_intervals_block_every_intersected_date(database, kind):
    _, session, _ = database
    raw = payload("10")
    point = raw["rollupDataPoints"][0]
    if kind == "partial":
        point["civilStartTime"]["time"]["hours"] = 12
    elif kind == "nanoseconds":
        point["civilStartTime"]["time"]["nanos"] = 1
    elif kind == "multi_day":
        point["civilEndTime"] = civil(4)
    else:
        point["civilStartTime"] = civil(1)
        point["civilEndTime"] = civil(4)
    persist(database, raw)
    result = read(session, end=date(2099, 1, 8) if kind == "overlap_before_window" else END)
    assert cell(result)["state"] == "unavailable"
    assert cell(result)["value"] is None
    if kind in {"multi_day", "overlap_before_window"}:
        assert cell(result, END)["state"] == "unavailable"


def test_partial_plus_daily_is_ambiguous_not_preferred_or_summed(database):
    _, session, _ = database
    persist(database, payload("100"))
    raw = payload("8")
    raw["rollupDataPoints"][0]["civilStartTime"]["time"]["hours"] = 12
    persist(database, raw, epoch=1)
    assert cell(read(session))["state"] == "ambiguous"


def test_exact_family_selection_no_pooling_or_explicit_fallback(database):
    _, session, _ = database
    _, first = persist(database, payload("5"))
    _, second = persist(database, payload("700"), family=FAMILY_ALL_SOURCES)
    result = read(session)
    assert result["reason"] == "source_selection_required" and not result["cells"]
    assert cell(read(session, source=first.source.id))["value"] == 5
    assert cell(read(session, source=second.source.id))["value"] == 700
    assert read(session, source="unknown-source")["reason"] == "source_not_evidenced"


def test_empty_source_and_window_are_not_zero_or_never_collected(database):
    _, session, _ = database
    assert read(session)["reason"] == "no_saved_source"
    persist(database, payload("0"))
    result = read(session, end=END + timedelta(days=40))
    assert all(c["state"] == "no_observation" and c["value"] is None for c in result["cells"])
    assert result["search_complete"]


def test_retired_rows_do_not_resurrect(database):
    _, session, _ = database
    _, got = persist(database, payload("900"))
    got.records[0].projection_status = "retired"
    got.records[0].retired_at = NOW
    session.commit()
    assert cell(read(session))["state"] == "no_observation"


@pytest.mark.parametrize("mutation", ["metric", "record_key", "interval", "provenance"])
def test_tampered_projection_fails_closed(database, mutation):
    _, session, _ = database
    _, got = persist(database, payload("999"))
    row = got.records[0]
    if mutation == "metric":
        session.scalar(select(GoogleRecordMetric)).value_number = 999.0
    elif mutation == "record_key":
        row.record_identity_key = "forged-record-key"
    elif mutation == "interval":
        session.scalar(select(GoogleRecordInterval)).start_local_wall_time = "2099-01-02T01:00:00"
    else:
        _, other = persist(database, payload("1"), family=FAMILY_ALL_SOURCES)
        row.observation_id = other.observation.id
    session.commit()
    result = read(session, source=got.source.id)
    assert not result["cells"] or all(c["value"] is None for c in result["cells"])


@pytest.mark.parametrize(
    "budget",
    ["MAX_RECORDS", "MAX_CHILDREN", "MAX_SOURCES", "MAX_TEXT_BYTES", "COOPERATIVE_SECONDS"],
)
def test_caps_withhold_all_values_not_prefix(database, monkeypatch, budget):
    _, session, _ = database
    persist(database, payload("5"))
    monkeypatch.setattr("healthcheck.google.steps_read." + budget, 0)
    if budget == "COOPERATIVE_SECONDS":
        ticks = count()
        monkeypatch.setattr("healthcheck.google.steps_read.monotonic", lambda: next(ticks))
    result = read(session)
    assert not result["search_complete"] and not result["cells"]


def test_large_child_text_is_rejected_before_materialization(database):
    _, session, _ = database
    persist(database, payload("5"))
    session.scalar(select(GoogleRecordInterval)).start_temporal_json = "x" * 5000
    session.commit()
    result = read(session)
    assert result["reason"] == "text_budget_exceeded" and not result["cells"]


@pytest.mark.parametrize("span", [0, 1, 6, 8, 29, 31, 365])
def test_unsupported_reader_windows_rejected(database, span):
    _, session, _ = database
    with pytest.raises(ValueError):
        read_saved_steps_window(session, start_date=END - timedelta(days=span - 1), end_date=END)


def test_reader_uses_snapshot_without_dml(database):
    _, session, _ = database
    persist(database, payload("0"))
    statements = []
    engine = session.get_bind()

    def observe(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        assert cell(read(session))["value"] == 0
        assert not session.new and not session.dirty and not session.deleted
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert not set(statements) & {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER"}


@pytest.mark.parametrize("days", [7, 30])
def test_actual_statistics_route_exact_integer_dates_and_unknowns(statistics_ui, days):
    session, paths, client = statistics_ui
    bundle = (paths, session, ContentAddressedGooglePayloadStore(paths.root / "artifacts"))
    _, got = persist(bundle, payload(str(INT64_MAX)))
    response = client.get(
        "/statistics",
        params={
            "days": days,
            "end_date": END.isoformat(),
            "google_steps_source_id": got.source.id,
        },
    )
    assert response.status_code == 200
    html = response.text.split("data-google-steps>", 1)[1]
    assert str(INT64_MAX) in html
    assert 'data-google-steps-date="2099-01-02" data-google-steps-state="value"' in html
    view = response.context["google_steps_view"]
    assert response.context["google_steps"]["coverage"] == "unknown"
    assert view["total"] == str(INT64_MAX) and view["mean"] == f"{INT64_MAX}.0"
    assert view["count"] == 1 and view["days"] == days
    grouped = "9\u202f223\u202f372\u202f036\u202f854\u202f775\u202f807"
    assert f'data-steps-total>{grouped}</dd>' in html
    assert f'data-steps-mean>{grouped}</dd>' in html
    assert f'1 из {days} дней с данными' not in html
    assert 'data-steps-info="google"' in html
    assert f"Точное среднее: {INT64_MAX} / 1" in html
    assert "Это не подтверждение полного сбора" in html
    assert "Поле шагов отсутствует" not in html
    assert f'name="google_steps_source_id" value="{got.source.id}"' in response.text


def test_route_independent_steps_selector_and_unsupported_periods(statistics_ui):
    session, paths, client = statistics_ui
    bundle = (paths, session, ContentAddressedGooglePayloadStore(paths.root / "artifacts"))
    _, got = persist(bundle, payload("13"))
    other = _google(session, paths, wake=END, source="synthetic-independent-sleep")
    session.commit()
    response = client.get(
        "/statistics",
        params={
            "days": 7,
            "end_date": END.isoformat(),
            "google_source_id": other.source.id,
            "google_steps_source_id": got.source.id,
        },
    )
    assert response.status_code == 200 and ">13</td>" in response.text
    for params in [{"period": "30", "steps_period": "all_time"}, {"period": "trailing365"}]:
        params["google_steps_source_id"] = got.source.id
        response = client.get("/statistics", params=params)
        assert response.status_code == 200
        if params.get("steps_period") == "all_time":
            assert response.text.count('data-steps-provider="google"') == 1
            assert 'data-steps-history-state="unsupported_window"' in response.text
            assert "data-google-steps>" not in response.text
        else:
            assert 'data-google-steps-reason="unsupported_window"' in response.text
        assert f'name="google_steps_source_id" value="{got.source.id}"' in response.text


@pytest.mark.parametrize(
    "raw", ["[]", "null", "1", '{"raw_civil_json":"[]"}', "[" * 1100 + "0" + "]" * 1100, b"[]"]
)
def test_malformed_temporal_outer_shape_withholds_all_values(database, raw):
    _, session, _ = database
    persist(database, payload("5"))
    session.scalar(select(GoogleRecordInterval)).start_temporal_json = raw
    session.commit()
    result = read(session)
    assert result["reason"] == "unlocatable_interval"
    assert not result["search_complete"] and not result["cells"]


@pytest.fixture
def completed_steps_sources(statistics_ui, monkeypatch):
    # Moscow is already January 9 while UTC is still January 8.
    now = datetime(2099, 1, 8, 21, 30, tzinfo=UTC)
    today = date(2099, 1, 9)
    monkeypatch.setattr("healthcheck.web.statistics.steps_evaluation_instant", lambda: now)
    monkeypatch.setattr("healthcheck.web.statistics.owner_today", lambda _settings: today)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("healthcheck.web.pages.datetime", FrozenDatetime)
    session, paths, client = statistics_ui
    bundle = (paths, session, ContentAddressedGooglePayloadStore(paths.root / "artifacts"))
    store = ContentAddressedGarminPayloadStore(paths.root / "artifacts")
    for day, value in [(3, 0), (4, 20), (8, 40), (9, 200000)]:
        garmin = acquire(session, store, value, day=date(2099, 1, day), at=now)
        _, google = persist(bundle, payload(str(value), start=civil(day), end=civil(day + 1)))
    return client, today, {
        "garmin_source_id": garmin.source.id, "google_steps_source_id": google.source.id,
    }


def assert_google_window_labels(response, start, end, count, days):
    panel = parse_overview(response.text).one(**{"data-google-steps": None})
    label = f"{owner_date(start)} — {owner_date(end)}"
    assert label in panel.one("caption").text
    assert label in panel.one(classes={"owner-meta"}).text
    assert label in panel.one(**{"data-steps-info": "google"}).text
    assert panel.one(**{"data-coverage-qualifier": f"{count}/{days}"}).text == (
        f"{count} из {days} дней"
    )
    axis = panel.one(classes={"owner-chart-x"})
    assert axis.attrs["data-chart-start"] == start.isoformat()
    assert axis.attrs["data-chart-end"] == end.isoformat()


@pytest.mark.parametrize("selector,days", [
    ({}, 7), ({"period": "7"}, 7), ({"days": 7}, 7),
    ({"period": "30"}, 30), ({"days": 30}, 30),
])
def test_default_google_and_garmin_steps_share_completed_window(
    completed_steps_sources, selector, days,
):
    client, today, sources = completed_steps_sources
    end = today - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    response = client.get("/statistics", params={**sources, **selector})
    assert response.status_code == 200
    google = response.context["google_steps"]
    garmin = response.context["steps"]
    assert google["start_date"] == garmin.start_date == start
    assert google["end_date"] == garmin.end_date == end
    expected_dates = [start + timedelta(days=offset) for offset in range(days)]
    assert [cell["calendar_date"] for cell in google["cells"]] == expected_dates
    assert [cell.calendar_date for cell in garmin.cells] == expected_dates
    view = response.context["google_steps_view"]
    # Zero participates; missing dates and today's unusual value do not.
    assert (view["total"], view["mean"], view["count"], view["days"]) == ("60", "20.0", 3, days)
    assert (view["start"], view["end"]) == (start, end)
    assert all(
        google[key] == "unknown" for key in ("coverage", "pagination", "timezone", "finality")
    )
    # Other Statistics aggregates retain their requested window including today.
    requested = response.context["packet"]["requested_window"]
    assert requested["end_date"] == today.isoformat()
    assert requested["start_date"] == (today - timedelta(days=days - 1)).isoformat()
    assert_google_window_labels(response, start, end, 3, days)
    panel = parse_overview(response.text).one(**{"data-google-steps": None})
    assert panel.one(**{"data-steps-mean": None}).text == "20"
    assert not panel.find(**{"data-google-steps-date": today.isoformat()})


@pytest.mark.parametrize("days", [7, 30])
def test_statistics_display_windows_across_moscow_midnight(
    completed_steps_sources, monkeypatch, days,
):
    client, today, sources = completed_steps_sources
    midnight = datetime(2099, 1, 8, 21, tzinfo=UTC)
    params = {**sources, "period": str(days)}
    for instant, day in [(midnight - timedelta(seconds=1), today - timedelta(days=1)),
                         (midnight, today)]:
        monkeypatch.setattr("healthcheck.web.statistics.steps_evaluation_instant",
                            lambda instant=instant: instant)
        monkeypatch.setattr("healthcheck.web.statistics.owner_today", lambda _, day=day: day)
        response = client.get("/statistics", params=params)
        root = parse_overview(response.text)
        start, end = day - timedelta(days=days), day - timedelta(days=1)
        first = start + timedelta(days=1)
        heading = root.one(classes={"statistics-window"})
        assert f"{owner_date(first)} — {owner_date(day)}" in heading.text
        for side in response.context["packet"]["sides"]:
            assert side["requested_dates"] == {"start_date": str(first), "end_date": str(day)}
        steps = root.one(classes={"statistics-steps"})
        assert "только завершённые дни по Москве" in steps.text
        for provider in ("garmin", "google"):
            panel = steps.one(classes={f"statistics-{provider}-steps"})
            meta = panel.one(classes={"owner-meta"})
            assert f"{owner_date(start)} — {owner_date(end)}" in meta.text
            axis = panel.one(classes={"owner-chart-x"})
            assert (axis.attrs["data-chart-start"], axis.attrs["data-chart-end"]) == (
                str(start), str(end)
            )
        energy = response.context["energy"]
        assert (energy["start"], energy["end"]) == (start, end)
        assert "Только завершённые дни по Москве" in root.one(classes={"statistics-energy"}).text
        monday = start - timedelta(days=start.weekday())
        intensity = root.one(**{"data-statistics-intensity": None})
        assert f"{owner_date(monday)} — {owner_date(end)}" in intensity.text
        assert "только завершённые дни по Москве" in intensity.text

    explicit = client.get("/statistics", params={**params, "end_date": str(today)})
    root = parse_overview(explicit.text)
    garmin = root.one(classes={"statistics-garmin-steps"})
    assert f"Последний завершённый день по Москве — {owner_date(end)}" in garmin.text
    assert owner_date(today) not in garmin.one("caption").text
    assert garmin.one(classes={"owner-chart-x"}).attrs["data-chart-end"] == str(end)
    assert_google_window_labels(explicit, first, today, 4, days)


@pytest.mark.parametrize("days", [7, 30])
def test_google_explicit_historical_window_stays_exact(completed_steps_sources, days):
    client, _, sources = completed_steps_sources
    end = date(2099, 1, 5)
    start = end - timedelta(days=days - 1)
    response = client.get("/statistics", params={
        **sources, "period": str(days), "end_date": str(end),
    })
    assert response.status_code == 200
    google = response.context["google_steps"]
    requested = response.context["packet"]["requested_window"]
    assert google["start_date"] == start == response.context["steps"].start_date
    assert google["end_date"] == end == response.context["steps"].end_date
    assert requested["start_date"] == start.isoformat()
    assert requested["end_date"] == end.isoformat()
    view = response.context["google_steps_view"]
    assert (view["total"], view["mean"], view["count"], view["days"]) == ("20", "10.0", 2, days)
    assert_google_window_labels(response, start, end, 2, days)
    assert "только завершённые дни по Москве" not in response.text.lower()
    assert "Последний завершённый день по Москве" not in response.text


def test_brief_and_statistics_share_google_mean_for_same_seven_days(completed_steps_sources):
    client, _, sources = completed_steps_sources
    statistics = client.get("/statistics", params={**sources, "period": "7"})
    brief = client.get("/brief", params={
        "preset": "7", "garmin_source_id": sources["garmin_source_id"],
    })
    assert statistics.status_code == brief.status_code == 200
    view = statistics.context["google_steps_view"]
    google, = [item for item in brief.context["overview"]["steps"]["items"]
               if item["provider"] == "Google"]
    assert google["technical"]["source_id"] == statistics.context["google_steps"]["source_id"]
    assert google["technical"]["cells"] == statistics.context["google_steps"]["cells"]
    assert (google["count"], google["days"], google["mean_display"]) == (
        view["count"], view["days"], view["mean_display"],
    ) == (3, 7, "20")
    overview_panel = parse_overview(brief.text).one(**{"data-overview-steps": None})
    statistics_panel = parse_overview(statistics.text).one(**{"data-google-steps": None})
    assert overview_panel.one(**{"data-steps-provider": "Google"}).one("strong").text == (
        statistics_panel.one(**{"data-steps-mean": None}).text
    ) == "20"
