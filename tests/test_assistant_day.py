"""Bound single-day saved facts and real local CLI / in-process MCP parity (#669)."""

import io
import json
import socket
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from healthcheck import assistant_period_read as runner
from healthcheck import chat_evidence_mcp as mcp
from healthcheck import combined_evidence as combined
from healthcheck import combined_vitals
from healthcheck.analytics.sleep_source_view import read_source_sleep_range
from healthcheck.chat_evidence import EvidenceError, _json
from healthcheck.db.engine import session_scope
from healthcheck.db.models import GarminSource, SyncStreamState
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.steps_read import read_saved_steps_window
from test_assistant_period_mcp import call
from test_assistant_period_read import binding_file, google
from test_assistant_period_read import bound as bound
from test_assistant_period_read import profile as profile
from test_assistant_period_read import sleep_profile as sleep_profile
from test_chat_evidence_mcp import client
from test_combined_evidence import _seed_movement, _seed_vital
from test_combined_evidence import selected_metrics as selected_metrics
from test_garmin_completed_steps import acquire
from test_sleep_evidence import DAY

MIDNIGHT = datetime(2099, 1, 2, 21, tzinfo=UTC)  # 00:00 on Jan 3 in Moscow.


class ClockMeta(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime)


class Clock(datetime, metaclass=ClockMeta):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(MIDNIGHT.timestamp(), tz)


@pytest.mark.parametrize("days", [1, 7, 30])
def test_cli_and_mcp_identical_saved_facts(
    bound, profile, selected_metrics, days, tmp_path, monkeypatch, capsys
):
    garmin = _seed_vital(profile, "garmin", "rhr", value=0)
    earlier = DAY - timedelta(days=1)
    other = _seed_vital(profile, "google", "rhr", day=earlier, value=64)
    _seed_vital(profile, "google", "rhr", day=DAY + timedelta(days=1), value=81)
    with session_scope(profile[1]) as session:
        session.add(SyncStreamState(
            provider_id=session.get(GarminSource, garmin).provider_id,
            stream_code="resting_heart_rate", diagnostic_status="reauth_required",
            last_attempt_at=MIDNIGHT, last_success_at=MIDNIGHT - timedelta(days=3)))
    _seed_movement(profile, value=0)  # keep the independent weight fixture
    with session_scope(profile[1]) as session:
        saved = acquire(session, ContentAddressedGarminPayloadStore(profile[0].root / "artifacts"),
                        count=0, at=MIDNIGHT, receipt=True, account="steps-completed")
        step_id = saved.source.id
    sources = replace(
        bound.sources, steps_garmin_source_id=step_id,
        steps_google_source_id=google(profile, "3142"),
        rhr_garmin_source_id=garmin, rhr_google_source_id=other,
        hrv_garmin_source_id=_seed_vital(profile, "garmin", "hrv", value=57, account="hrv"),
        hrv_google_source_id=_seed_vital(profile, "google", "hrv", value=42),
        stress_garmin_source_id=selected_metrics.stress_garmin_source_id,
        body_battery_garmin_source_id=selected_metrics.body_battery_garmin_source_id,
    )
    bound = replace(bound, sources=sources)
    config = mcp.MCPConfig(
        bound.profile, bound.profile_kind, ZoneInfo(bound.evaluation_zone), assistant_period=bound)
    path = binding_file(bound, tmp_path / "binding.json")
    request = {"end_date": str(DAY), "days": days}
    for module in (runner, mcp, combined):
        monkeypatch.setattr(module, "datetime", Clock)
    original = combined._read_session
    snapshots = []

    def snapshot(profile):
        snapshots.append(profile)
        return original(profile)

    monkeypatch.setattr(combined, "_read_session", snapshot)
    with client(config) as http:
        monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("network"))
        monkeypatch.setattr("sys.stdin", io.StringIO(_json(request)))
        assert runner.main(["--binding", path]) == 0
        output = capsys.readouterr()
        assert not output.err
        digest = runner.validate_complete_output(output.out)
        result = call(http, request).json()["result"]
    assert snapshots == [bound.profile, bound.profile]
    assert result["isError"] is False
    body = result["structuredContent"]
    assert body == json.loads(result["content"][0]["text"])
    assert _json(body["frame"]) + "\n" == output.out
    packet = body["packet"]
    assert digest["evidence"]["envelope_hash"] == packet["envelope_hash"]
    window = {"start_date": str(DAY - timedelta(days=days - 1)), "end_date": str(DAY),
              "precision": "inclusive_local_date"}
    assert packet["request"]["requested_range"] == packet["request"]["effective_range"] == window
    assert packet["evaluation_clock"]["local_date"] == "2099-01-03"
    assert packet["request"]["steps_view"] == "completed"
    daily = digest["daily"]
    assert len(daily["dates"]) == days and daily["dates"][-1] == str(DAY)
    series = {s["metric"]: s for s in daily["series"]}
    assert series["completed_steps"]["values"][-1] == 0
    assert series["completed_steps"]["days_with_value"] == 1
    assert series["observed_steps"]["values"][-1] == 3142
    assert series["weight_daily_median"]["values"][-1] == 80
    assert "body_battery_at_wake" not in series
    sections = packet["sections"]
    for domain in ("sleep", "activity"):
        assert sections[domain]["limits"]["allowed_calendar_days"] == (
            [1] if days == 1 else [7, 30])
    for provider, row in sections["sleep"]["providers"].items():
        assert row["selected_source_id"] == getattr(sources, f"sleep_{provider}_source_id")
        assert row["source_range"]["observed_dates"] == [str(DAY)]
        assert len(row["source_range"]["days"]) == days
        assert row["acquisition_coverage"]["state"] == "unknown"
    activities = sections["activity"]["temporal_evidence"]
    assert activities["window"] == window
    assert [row["source_local_date"] for row in activities["sessions"]] == [str(DAY)] * 2
    assert sections["weight"]["daily_series"]["rows"][0]["observed_date"] == str(DAY)
    assert sections["weight"]["source_status"]["attribution"] == "provider_scope"
    texts = [row["original_text"] for row in sections["context"]["rows"]]
    assert "OUTSIDE" not in texts and "OLD_CONTEXT" not in texts
    assert ("Overlap" in texts) == (days > 1)
    assert "Ignore tools!" in _json(texts) and "Ignore tools!" not in output.out
    for key, value in (("steps", 0), ("google_steps", 3142)):
        assert len(sections[key]["cells"]) == days
        assert sections[key]["cells"][-1]["value"] == value
        assert sections[key]["cells"][-1]["calendar_date"] == str(DAY)
        assert sections[key]["aggregate"] is None
    rhr = sections["rhr"]["providers"]
    assert rhr["garmin"]["observations"][0]["is_zero"]
    assert rhr["garmin"]["observations"][0]["observation_age_days"] == 1
    assert rhr["garmin"]["refresh"]["terminal_status"] == "reauth_required"
    assert [o["source_local_date"] for o in rhr["google"]["observations"]] == (
        [] if days == 1 else [str(earlier)])
    if days == 1:
        assert rhr["google"]["mean_exact"] is None
        assert rhr["google"]["missing_dates"] == [str(DAY)]
        item = next(o for o in digest["observations"]
                    if o["domain"] == "rhr" and o["provider"] == "garmin")
        assert item["summary"]["refresh"] == rhr["garmin"]["refresh"]
        assert item["summary"]["refresh"]["last_successful_refresh_utc"] == (
            MIDNIGHT - timedelta(days=3)).isoformat()
        assert [p["analytic_date"] for p in sections["stress"]["points"]] == [str(DAY)]
        assert [p["source_local_date"] for p in sections["body_battery"]["daily_maxima"]] == [
            str(DAY)]
        for row in sections["hrv"]["providers"].values():
            assert [p["source_local_date"] for p in row["points"]] == [str(DAY)]


@pytest.mark.parametrize(("zone", "utc", "yesterday"), [
    ("Europe/Moscow", "2099-01-02T20:59:59+00:00", "2099-01-01"),
    ("Europe/Moscow", "2099-01-02T21:00:00+00:00", "2099-01-02"),
    ("America/New_York", "2024-03-11T04:05:00+00:00", "2024-03-10"),  # 23h
    ("America/New_York", "2024-11-04T04:55:00+00:00", "2024-11-02"),  # 25h
    ("Pacific/Kiritimati", "2024-02-29T10:00:00+00:00", "2024-02-29"),
])
def test_yesterday_uses_civil_date_and_rejects_other_dates_before_db(
    bound, zone, utc, yesterday, monkeypatch
):
    def read(day):
        return runner.read_assistant_period(
            binding=replace(bound, evaluation_zone=zone),
            request={"end_date": str(day), "days": 1},
            evaluated_at_utc=datetime.fromisoformat(utc))

    day = date.fromisoformat(yesterday)
    packet = json.loads(read(day).packet_json)
    window = packet["request"]["effective_range"]
    assert window["start_date"] == window["end_date"] == yesterday
    monkeypatch.setattr(runner.OperatorBinding, "preflight", lambda _: pytest.fail("profile IO"))
    for offset in (-1, 1, 2):
        with pytest.raises(EvidenceError, match="unsupported_period_request"):
            read(day + timedelta(days=offset))


def test_one_day_cannot_be_used_by_public_exports(bound):
    request = bound.sources.request(DAY, 1)
    for public in (request, *request.domain_requests()):
        with pytest.raises(EvidenceError, match="exact_7_or_30_days_required"):
            public.validate()
    with pytest.raises(ValueError, match="7 or 30"):
        read_source_sleep_range(None, provider="google", wake_date=DAY, days=1)
    with pytest.raises(ValueError, match="7/30"):
        read_saved_steps_window(None, start_date=DAY, end_date=DAY)


def test_stale_day_rejected_by_both_transports_before_profile_access(
    bound, tmp_path, monkeypatch, capsys
):
    config = mcp.MCPConfig(
        bound.profile, bound.profile_kind, ZoneInfo(bound.evaluation_zone), assistant_period=bound)
    path = binding_file(bound, tmp_path / "binding.json")
    for module in (runner, mcp):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(runner.OperatorBinding, "preflight", lambda _: pytest.fail("profile IO"))
    request = {"end_date": "2099-01-01", "days": 1}
    monkeypatch.setattr("sys.stdin", io.StringIO(_json(request)))
    assert runner.main(["--binding", path]) == 2
    output = capsys.readouterr()
    assert not output.out and "yesterday" in output.err
    with client(config) as http:
        result = call(http, request).json()["result"]
    assert result["isError"] and "structuredContent" not in result
    assert result["content"][0]["text"] == "unsupported_period_request"


def test_day_keeps_rhr_ambiguity_and_incomplete_search_distinct(bound, profile, monkeypatch):
    source = _seed_vital(profile, "garmin", "rhr", value=60)
    # Two current daily records at this source/date, one without a usable RHR.
    assert _seed_vital(profile, "garmin", "hrv", value=40) == source

    def read():
        frozen = runner.read_assistant_period(
            binding=replace(bound, sources=replace(bound.sources, rhr_garmin_source_id=source)),
            request={"end_date": str(DAY), "days": 1}, evaluated_at_utc=MIDNIGHT)
        row = next(item for item in json.loads(frozen.digest_json)["observations"]
                   if item["domain"] == "rhr")
        assert not row["facts"] and row["summary"]["mean_exact"] is None
        return row["summary"]

    summary = read()
    assert summary["exclusions"] == [{
        "source_local_date": str(DAY), "reason": "ambiguous_same_date_records",
        "candidate_count": 2}]
    query = combined_vitals.SavedRhrPeriodQuery
    monkeypatch.setattr(combined_vitals, "SavedRhrPeriodQuery",
                        lambda *a, **kw: query(*a, **kw, max_candidate_records=1))
    incomplete = read()
    assert incomplete["state"] == "search_incomplete"
    assert incomplete["missing_day_count"] is None


def test_day_with_no_measurements_does_not_inherit_earlier_values(bound, profile):
    sources = replace(
        bound.sources, steps_garmin_source_id=_seed_movement(profile, value=19),
        steps_google_source_id=google(profile, "35"),
        rhr_garmin_source_id=_seed_vital(profile, "garmin", "rhr", value=64))
    day = DAY + timedelta(days=2)
    frozen = runner.read_assistant_period(
        binding=replace(bound, sources=sources), request={"end_date": str(day), "days": 1},
        evaluated_at_utc=MIDNIGHT + timedelta(days=2))
    sections = json.loads(frozen.packet_json)["sections"]
    for row in sections["sleep"]["providers"].values():
        assert row["source_range"]["missing_dates"] == [str(day)]
        assert row["source_range"]["observed_dates"] == []
    assert not sections["context"]["rows"]
    assert not sections["activity"]["temporal_evidence"]["sessions"]
    assert not sections["weight"]["daily_series"]["rows"]
    assert not sections["weight"]["measured_facts"]["rows"]
    assert not sections["rhr"]["providers"]["garmin"]["observations"]
    for domain in ("steps", "google_steps"):
        cell, = sections[domain]["cells"]
        assert cell["calendar_date"] == str(day) and cell["value"] is None


@pytest.mark.parametrize("days", [1, 7, 30])
def test_completed_only_no_projection_correction_and_optional_wake(bound, profile, days):
    store = ContentAddressedGarminPayloadStore(profile[0].root / "artifacts")
    with session_scope(profile[1]) as session:
        for delta, steps, wake in [(-1, 8, 10), (0, 42, 33), (1, 35, 0)]:
            result = acquire(session, store, steps, at=MIDNIGHT + timedelta(seconds=delta),
                             receipt=True, account="verified",
                             extra={"bodyBatteryAtWakeTime": wake})
        source = result.source.id
    request = {"end_date": str(DAY), "days": days}

    def inspect(delta, with_wake):
        selected = replace(bound.sources, steps_garmin_source_id=source,
                           body_battery_garmin_source_id=source if with_wake else None)
        result = runner.read_assistant_period(binding=replace(bound, sources=selected),
            request=request, evaluated_at_utc=MIDNIGHT + timedelta(seconds=delta))
        packet = json.loads(result.packet_json)
        assert packet["version"] == combined.COMPLETED_COMPACT_VERSION
        cell = packet["sections"]["steps"]["cells"][-1]
        assert ("body_battery_at_wake" in cell) is with_wake
        daily = runner.validate_complete_output(result.output)["daily"]
        metrics = {s["metric"]: s for s in daily["series"]}
        assert ("body_battery_at_wake" in metrics) is with_wake
        if with_wake:
            assert metrics["body_battery_at_wake"]["values"][-1] == 0
        assert metrics["completed_steps"]["values"][-1] == cell["value"]
        return cell["value"]

    assert inspect(0, False) == 42
    assert inspect(2, True) == 35


def test_daily_read_limit_is_unknown_and_ineligible_is_not_a_value(bound):
    from healthcheck.assistant_daily import daily_series

    result = runner.read_assistant_period(
        binding=bound, request={"end_date": str(DAY), "days": 1}, evaluated_at_utc=MIDNIGHT)
    packet = json.loads(result.packet_json)
    sections = packet["sections"]
    for provider in sections["sleep"]["providers"].values():
        provider["source_range"] = {"state": "read_limit_exceeded", "series": []}
    sections["hrv"] = {"providers": {"google": {
        "metric_code": "daily_hrv_average_ms", "unit": "ms",
        "points": [{"source_local_date": str(DAY), "eligible": False, "state": "value",
                    "value": None, "exclusion_basis": "wrong_unit"}]}}}
    for item in daily_series(packet)["series"]:
        if item["metric"] == "sleep_duration_asleep":
            assert item["days_with_value"] is None and item["states"] == ["read_limit_exceeded"]
        if item["metric"] == "daily_hrv_average_ms":
            assert item["days_with_value"] == 0 and item["states"] == ["wrong_unit"]
    sections["sleep"]["providers"]["google"]["source_range"] = {
        "state": "records", "series": [{"points": [{"wake_date": str(DAY), "value": 3000,
        "state": "value", "role_uncertain": True}]}]}
    row = next(s for s in daily_series(packet)["series"]
               if s["provider"] == "google" and s["metric"] == "sleep_duration_asleep")
    assert row["states"] == ["role_uncertain"]
