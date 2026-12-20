"""Overview source denominators and shared completed periods, with synthetic storage."""

import os
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from healthcheck.config import Settings
from healthcheck.google.contracts import FAMILY_ALL_SOURCES
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.web import overview_body_battery, overview_completed, overview_steps, pages
from healthcheck.web.overview_view import overview_whole_number
from healthcheck.web.steps_presentation import steps_mean_display
from healthcheck.web.ui_app import create_ui_app
from overview_html import Element, parse_overview
from test_garmin_completed_steps import acquire
from test_google_steps_countsum import civil, payload, persist
from test_overview_completed import NOW
from test_stress_baseline import database as database


def seed(database):
    paths, _, session, store = database
    for day, value, status in [(1, 0, "succeeded"), (3, 10, "succeeded"),
                               (5, 999, "partial"), (8, 100000, "succeeded")]:
        saved = acquire(session, store, value, day=date(2099, 1, day),
                at=NOW + timedelta(days=1) if day == 8 else NOW, status=status,
                account="synthetic-stress-account", receipt=status == "succeeded")
    google_db = (paths, session, ContentAddressedGooglePayloadStore(paths.root / "artifacts"))
    for day, value in [(2, "0"), (4, "20"), (6, "40"), (8, "200000")]:
        persist(google_db, payload(value, start=civil(day), end=civil(day + 1)))
    return saved.source.id, Settings(data_dir=paths.root)


def assert_steps_html(html):
    return assert_steps_elements(parse_overview(html))


def assert_steps_elements(document):
    bands = document.find("section", classes={"overview-secondary", "overview-band"})
    assert len(bands) == 2
    recovery, activity = ([child for child in band.children
                           if getattr(child, "tag", None) == "article"] for band in bands)
    assert len(recovery) == len(activity) == 4
    for column, marker in zip(recovery, ["data-overview-period-sleep", "data-overview-body-battery",
                                        "data-overview-rhr", "data-overview-stress"]):
        column.one(**{marker: None})
    activity[0].one(**{"data-overview-steps": None})
    stress = recovery[3].one(**{"data-overview-stress": None})
    hrv = recovery[3].one(**{"data-overview-hrv": None})
    assert recovery[3].children.index(stress) < recovery[3].children.index(hrv)
    steps = document.one(**{"data-overview-steps": None})
    assert len(steps.find(**{"data-steps-reason": ""})) == 2
    # Independent synthetic arithmetic: (0+10)/2=5; (0+20+40)/3=20.
    # Calendar denominator is seven completed days, not eight requested days.
    for provider, mean, count in [("Garmin", "5", 2), ("Google", "20", 3)]:
        item = steps.one(**{"data-steps-provider": provider})
        assert item.one("span", classes={"overview-source"}).text.strip() == provider
        assert item.one("strong").text.strip() == mean
        disclosure = item.one("details", classes={"overview-info"})
        assert disclosure.one("summary").attrs.get("aria-label")
        paragraphs = [p.text.strip() for p in disclosure.find("p")]
        assert f"Дней со значением: {count} из 7." in paragraphs
        assert "Период: 1 января 2099 - 7 января 2099." in paragraphs
    return recovery


def read(database, source_id, *, start=date(2099, 1, 1), end=date(2099, 1, 8), preset=None):
    window = overview_completed.completed_overview_window(
        start=start, end=end, preset=preset, evaluated_at=NOW)
    return overview_steps.read_overview_steps(database[2], paths=database[0], window=window,
        source_id=source_id, evaluated_at=NOW)


def test_actual_readers_separate_denominators_missing_zero_partial_today_and_no_writes(database):
    source_id, _ = seed(database)
    statements = []

    def capture(_conn, _cursor, statement, *_args):
        statements.append(statement.lstrip().split()[0].lower())

    event.listen(database[1], "before_cursor_execute", capture)
    try:
        result = read(database, source_id)
    finally:
        event.remove(database[1], "before_cursor_execute", capture)
    garmin, google = result["items"]
    assert [(row["mean_display"], row["count"], row["days"]) for row in result["items"]] == [
        ("5", 2, 7), ("20", 3, 7)]
    assert garmin["technical"].start_date == google["technical"]["start_date"] == date(2099, 1, 1)
    assert garmin["technical"].end_date == google["technical"]["end_date"] == date(2099, 1, 7)
    assert google["technical"]["coverage"] == google["technical"]["finality"] == "unknown"
    assert not {"insert", "update", "delete", "create", "alter"}.intersection(statements)


@pytest.mark.parametrize("days", [7, 30])
def test_one_google_summary_per_packet_without_statistics_chart(monkeypatch, days):
    from healthcheck.web import steps_presentation
    from healthcheck.web.overview_compare import previous_overview_window
    from test_google_steps_summary import packet

    packets = [packet(0, None, 1, days=days), packet(days=days)]
    monkeypatch.setattr(overview_steps, "read_saved_steps_windows", lambda *a, **kw: packets)
    summarize = overview_steps.summarize_saved_steps_window
    seen = []

    def counted(data):
        seen.append(data)
        return summarize(data)

    def no_chart(*args):
        pytest.fail("Overview does not use the Statistics chart")

    for module in (overview_steps, steps_presentation):
        monkeypatch.setattr(module, "summarize_saved_steps_window", counted)
    monkeypatch.setattr(steps_presentation, "_chart", no_chart)
    window = overview_completed.completed_overview_window(
        start=date(2099, 1, 1), end=date(2099, 1, 8), preset=str(days), evaluated_at=NOW)
    current, previous = overview_steps.read_overview_steps_pair(
        None, paths=None, window=window, previous_window=previous_overview_window(window),
        source_id=None, evaluated_at=NOW)
    assert seen == packets
    google = current["items"][1]
    assert google["mean_value"] == Decimal("0.5")
    assert (google["mean_display"], google["count"]) == ("1", 2)
    missing = previous["items"][1]
    assert missing["mean_value"] is missing["mean_display"] is None
    assert missing["count"] == 0 and missing["reason"] == "no_eligible_observations"


@pytest.mark.parametrize("preset", ["7", "30", "90"])
def test_rolling_dates_are_shared_and_google_never_substitutes_supported_window(database, preset):
    source_id, _ = seed(database)
    result = read(database, source_id, preset=preset)
    assert result["window"]["calendar_days"] == int(preset)
    assert result["window"]["end_date"] == "2099-01-07"
    assert result["items"][0]["technical"].start_date.isoformat() == result["window"]["start_date"]
    google = result["items"][1]
    if preset == "90":
        assert google["technical"] is None and google["mean_display"] is None
        assert google["reason"] == "unsupported_google_period"
    else:
        assert google["technical"]["start_date"].isoformat() == result["window"]["start_date"]


def test_custom_short_window_stays_exact_and_empty_today_has_no_reader_call(database, monkeypatch):
    source_id, _ = seed(database)
    result = read(database, source_id, start=date(2099, 1, 3), end=date(2099, 1, 3))
    assert result["items"][0]["mean_display"] == "10"
    assert result["items"][0]["days"] == 1
    assert result["items"][1]["reason"] == "unsupported_google_period"

    def forbidden(*_args, **_kwargs):
        pytest.fail("today-only period must not query or fall back")

    monkeypatch.setattr(overview_steps, "read_completed_steps_window", forbidden)
    monkeypatch.setattr(overview_steps, "read_saved_steps_window", forbidden)
    result = read(database, source_id, start=date(2099, 1, 8), end=date(2099, 1, 8))
    assert all(row["mean_display"] is None and row["reason"] == "no_completed_days"
               for row in result["items"])


def test_incomplete_reader_prefix_is_withheld_for_each_source(database, monkeypatch):
    source_id, _ = seed(database)
    original = overview_steps.read_completed_steps_window
    google_original = overview_steps.read_saved_steps_window
    monkeypatch.setattr(overview_steps, "read_completed_steps_window", lambda *a, **kw:
        replace(original(*a, **kw), search_complete=False, reason="candidate_cap"))
    monkeypatch.setattr(overview_steps, "read_saved_steps_window", lambda *a, **kw:
        dict(google_original(*a, **kw), search_complete=False, reason="record_cap"))
    assert all(row["mean_display"] is None and row["count"] is None
               for row in read(database, source_id)["items"])


def test_no_garmin_selection_never_autoselects_or_blends_other_account(database):
    source_id, _ = seed(database)
    acquire(database[2], database[3], 9000, account="other-account", receipt=True,
            day=date(2099, 1, 1), at=NOW)
    assert read(database, source_id)["items"][0]["mean_display"] == "5"
    assert read(database, None)["items"][0]["reason"] == "source_not_selected"


def test_zero_only_and_missing_period_are_distinct_and_google_families_never_pool(database):
    source_id, _ = seed(database)
    zero = read(database, source_id, start=date(2098, 12, 27), end=date(2099, 1, 2))
    assert all(row["mean_display"] == "0" and row["count"] == 1 for row in zero["items"])
    missing = read(database, source_id, start=date(2098, 12, 1), end=date(2098, 12, 7))
    assert all(row["mean_display"] is None and row["count"] == 0 for row in missing["items"])
    google_db = (database[0], database[2],
                 ContentAddressedGooglePayloadStore(database[0].root / "artifacts"))
    persist(google_db, payload("999999"), family=FAMILY_ALL_SOURCES)
    ambiguous = read(database, source_id)["items"][1]
    assert ambiguous["mean_display"] is None and ambiguous["reason"] == "source_selection_required"


def test_actual_route_shared_dates_and_four_columns_hrv_under_stress(database, monkeypatch):
    source_id, settings = seed(database)

    class FrozenDatetime(type(NOW)):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(pages, "datetime", FrozenDatetime)
    app, _ = create_ui_app(settings)
    app.state.engine = database[1]
    with TestClient(app, base_url="http://127.0.0.1:8120") as client:
        response = client.get("/brief", params={"start_date": "2099-01-01",
            "end_date": "2099-01-08", "garmin_source_id": source_id})
    assert response.status_code == 200
    overview = response.context["overview"]
    assert overview["steps"]["window"] == overview["completed_window"]
    columns = assert_steps_html(response.text)
    assert "последнее среднее за неделю" in columns[3].text
    if capture_dir := os.environ.get("HC535_CAPTURE_DIR"):
        path = Path(capture_dir)
        path.mkdir(parents=True, exist_ok=True)
        (path / "overview-steps.html").write_text(response.text, encoding="utf-8")
    harmless = response.text.replace(
        'class="overview-secondary overview-band"',
        'data-extra="ok" class="extra overview-secondary overview-band"',
    )
    harmless = harmless.replace('data-steps-provider="Garmin" data-steps-reason=""',
                                'data-steps-reason="" class="extra" data-steps-provider="Garmin"')
    changed = parse_overview(harmless)
    for provider in changed.find(**{"data-steps-provider": "Garmin"}):
        value = provider.one("strong")
        value.children = [Element("span", children=value.children)]
        # Move the first paragraph of the disclosure body to its end.
        body = provider.one("details").one("div")
        paragraph = next(child for child in body.children if getattr(child, "tag", None) == "p")
        body.children.remove(paragraph)
        body.children.append(paragraph)
    assert_steps_elements(changed)
    # Run the full mutation path on original and harmlessly changed markup.
    for html in (response.text, harmless):
        for mutation in ["number", "provider", "visible provider", "denominator", "date",
                         "duplicate value", "duplicate card", "missing label"]:
            document = parse_overview(html)
            steps = document.one(**{"data-overview-steps": None})
            garmin = steps.one(**{"data-steps-provider": "Garmin"})
            if mutation == "number":
                garmin.one("strong").children = ["50.0"]
            elif mutation == "provider":
                garmin.attrs["data-steps-provider"] = "Google"
            elif mutation == "visible provider":
                garmin.one("span", classes={"overview-source"}).children = ["Google"]
            elif mutation in {"denominator", "date"}:
                paragraphs = garmin.one("details").find("p")
                old, new = (("2 из 7.", "2 из 8.") if mutation == "denominator" else
                            ("7 января 2099", "8 января 2099"))
                prefix = "Дней со значением:" if mutation == "denominator" else "Период:"
                target, = [p for p in paragraphs if p.text.strip().startswith(prefix)
                           and old in p.text]
                target.children = [target.text.replace(old, new)]
            elif mutation == "duplicate value":
                garmin.children.append(garmin.one("strong"))
            elif mutation == "duplicate card":
                document.children.append(steps)
            else:
                garmin.one("summary").attrs.pop("aria-label")
            with pytest.raises(AssertionError):
                assert_steps_elements(document)



@pytest.mark.parametrize("value,expected", [("0", "0"), ("10.49", "10"),
                                          ("10.5", "11"), ("60.51", "61")])
def test_mean_display_rounding_only(value, expected):
    precise = Decimal(value)
    assert overview_whole_number(precise) == expected
    assert precise == Decimal(value)


def test_steps_mean_display_rounds_without_float_precision_loss():
    assert steps_mean_display(1, 30) == "0"
    assert steps_mean_display(0, 30) == "0"
    assert steps_mean_display(18446744073709551614, 3) == (
        "6\u202f148\u202f914\u202f691\u202f236\u202f517\u202f205")


def test_stress_and_battery_present_whole_means_without_changing_precision(database, monkeypatch):
    from healthcheck.web.garmin_query import GarminQueryService

    monkeypatch.setattr(GarminQueryService, "scalar_series", lambda *_a, **_kw: {"points": [
        {"analytic_date": "2099-01-01", "value": 10, "status": "usable"},
        {"analytic_date": "2099-01-02", "value": 11, "status": "usable"}]})
    monkeypatch.setattr(overview_body_battery, "read_body_battery_period", lambda *_a: {
        "mean_value": Decimal("60.5"), "mean_exact": {"numerator": 121, "denominator": 2},
        "search": {"complete": True}, "daily_maxima": []})
    result = overview_completed.read_completed_overview(
        database[2], Settings(data_dir=database[0].root),
        start=date(2099, 1, 1), end=date(2099, 1, 7), preset=None,
        source_id="synthetic", evaluated_at=NOW)
    assert result["period_stress"]["mean_value"] == Decimal("10.5")
    assert result["period_stress"]["mean_display"] == "11"
    assert [point["value"] for point in result["period_stress"]["figure"]["points"]] == [10, 11]
    assert result["body_battery"]["selected"]["mean_display"] == "61"
    assert result["body_battery"]["selected"]["mean_exact"] == {"numerator": 121, "denominator": 2}
