"""Synthetic saved-store, frozen renderer and MCP checks for the weekly digest."""

import hashlib
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from healthcheck import combined_evidence, combined_movement
from healthcheck import weekly_digest as weekly
from healthcheck.chat_evidence import EvidenceError, _json
from healthcheck.chat_evidence_mcp import MCPConfig, create_app
from healthcheck.db.engine import session_scope
from healthcheck.db.models import GarminRecordMetric, GoogleRecordMetric
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from test_chat_evidence_mcp import HEADERS, rpc
from test_combined_evidence import (
    _seed_completed_steps,
    _seed_movement,
)
from test_combined_evidence import profile as _combined_profile
from test_google_steps_countsum import payload, persist
from test_period_summary import _activity
from test_sleep_evidence import profile as _sleep_profile

sleep_profile = _sleep_profile
profile = _combined_profile
END = date(2099, 1, 4)
CLOCK = datetime(2099, 1, 4, 17, tzinfo=UTC)


def config(profile, **changes):
    request = profile[2]
    return replace(weekly.WeeklyDigestConfig(
        request.activity_garmin_source_id, request.sleep_garmin_source_id,
        request.sleep_google_source_id), **changes)


def read(profile, **kwargs):
    return weekly.get_weekly_digest_evidence(
        profile=profile[0].root, profile_kind="synthetic",
        config=kwargs.pop("config", config(profile)),
        week_end=kwargs.pop("week_end", END),
        evaluated_at_utc=kwargs.pop("clock", CLOCK), **kwargs)


def assert_frozen_render(packet):
    before = deepcopy(packet)
    encoded = weekly.encode_weekly_digest(packet)
    text = weekly.render_weekly_digest(packet)

    def freeze(value):
        if isinstance(value, dict):
            return MappingProxyType({key: freeze(item) for key, item in value.items()})
        if isinstance(value, list):
            return tuple(freeze(item) for item in value)
        return value

    assert weekly.render_weekly_digest(freeze(packet)) == text
    assert packet == before
    assert weekly.encode_weekly_digest(packet) == encoded
    assert weekly.render_weekly_digest(packet) == text == packet["text"]
    assert packet["digest_hash"] == before["digest_hash"]


def seed_google(profile, value="0"):
    with session_scope(profile[1]) as session:
        _, saved = persist((profile[0], session, ContentAddressedGooglePayloadStore(
            profile[0].root / "artifacts")), payload(value))
        return saved.source.id


def test_weight_reaches_weekly_packet_and_text_with_provenance(profile):
    _seed_movement(profile)
    packet = read(profile)
    weight = packet["evidence"]["sections"]["weight"]
    assert packet["version"] == "health-weekly-digest-v2"
    assert config(profile).request(END).include_weight is True
    assert len(weight["measured_facts"]["rows"]) == 1
    fact = weight["measured_facts"]["rows"][0]
    assert fact["canonical_selected"] is True
    assert fact["provenance"]["input_method"] == "photo_import"
    assert fact["provenance"]["evidence_id"] == fact["evidence_id"]
    assert fact["provenance"]["temporal_precision"] == "date"
    assert fact["provenance"]["source_timestamp_utc"] is None
    assert weight["daily_series"]["rows"][0]["observed_date"] == fact["observed_date"]
    assert weight["daily_series"]["rows"][0]["median_kg"] == 80.0
    assert not weight["measured_facts"]["truncated"]
    assert "80 кг" in packet["text"]
    assert "дневная медиана" in packet["text"]
    assert "Даты без измерений не заполнены; темп изменения за неделю не рассчитывался." in (
        packet["text"])
    assert_frozen_render(packet)


def test_weight_missing_is_disclosed_without_zero_or_carry_forward(profile):
    _seed_movement(profile)
    packet = read(profile, week_end=END + timedelta(days=7), clock=CLOCK + timedelta(days=7))
    weight = packet["evidence"]["sections"]["weight"]
    assert weight["measured_facts"]["rows"] == []
    assert weight["daily_series"]["rows"] == []
    assert "это не нулевой вес" in packet["text"]
    assert "80 кг" not in packet["text"]
    assert "0 кг" not in packet["text"]
    assert_frozen_render(packet)


def test_weight_limit_rejects_entire_weekly_read(profile, monkeypatch):
    from healthcheck import chat_evidence

    _seed_movement(profile)
    monkeypatch.setattr(chat_evidence, "MAX_WEIGHT_INPUT_ROWS", 0)
    with pytest.raises(EvidenceError, match="weight_input_rows_exceed_limit"):
        read(profile)


def test_legacy_weekly_packet_without_weight_remains_renderable(profile):
    packet = read(profile)
    legacy = deepcopy(packet)
    legacy["version"] = "health-weekly-digest-v1"
    legacy["evidence"]["sections"].pop("weight")
    legacy["text"] = weekly.render_weekly_digest(legacy)
    assert "Вес:" not in legacy["text"]
    assert_frozen_render(legacy)


def test_one_snapshot_exact_sources_frozen_renderer_hash_readonly(profile, monkeypatch):
    steps = _seed_movement(profile)
    google_steps = seed_google(profile, "123")
    cfg = config(profile, steps_garmin_source_id=steps, steps_google_source_id=google_steps)
    original = combined_evidence._read_session
    sessions = []
    @contextmanager
    def inspected(root):
        with original(root) as session:
            sessions.append(session)
            yield session
    monkeypatch.setattr(combined_evidence, "_read_session", inspected)
    def fingerprint():
        # SQLite's read coordination may update -shm; no application write.
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in profile[0].root.rglob("*")
                if p.is_file() and not p.name.endswith("-shm")}
    before = fingerprint()
    packet = read(profile, config=cfg)
    assert len(sessions) == 1
    assert fingerprint() == before
    assert packet["evidence"]["request"]["days"] == 7
    assert cfg.request(END).projection == "compact"
    assert packet["evidence"]["snapshot"] == "one_sqlite_read_transaction"
    assert packet["evidence"]["sections"]["google_steps"]["source_id"] == google_steps
    assert "source_choices" not in weekly.encode_weekly_digest(packet)
    assert packet["text"] == weekly.render_weekly_digest(packet)
    assert len(sessions) == 1  # frozen renderer never reads
    body = dict(packet)
    digest = body.pop("digest_hash")
    assert hashlib.sha256(_json(body).encode()).hexdigest() == digest
    assert packet["delivery"]["schedule_enabled"] is False
    assert packet["collection_freshness"]["state"] == "unknown"
    assert packet["period"]["as_of"] == "2099-01-04T20:00:00+03:00"
    assert packet["period"]["sunday_incomplete"] is True
    assert "итог предварительный" in packet["text"]
    assert "1 из 7 дат" in packet["text"]
    assert "0 шагов" in packet["text"] and "123 шагов" in packet["text"]
    assert_frozen_render(packet)


def test_reuses_activity_reducers_invalid_field_does_not_remove_session(profile):
    with session_scope(profile[1]) as session:
        metric = session.scalar(select(GarminRecordMetric).where(
            GarminRecordMetric.metric_code == "distance_meters"))
        metric.state, metric.value_number = "invalid", None
        _activity(session, profile[0], day=date(2099, 1, 3), kind="soccer")
    packet = read(profile)
    cell = packet["evidence"]["sections"]["activity"]["providers"]["garmin"]["metrics"]
    assert cell["activity_session_count"]["aggregation"]["value"] == 3
    assert "3 тренировки" in packet["text"] and "футбол" in packet["text"]
    assert "Велосипед:" not in packet["text"]
    assert "Теннис:" in packet["text"]


def test_empty_week_is_unknown_not_no_activity_or_zero_steps(profile):
    packet = read(profile, week_end=END + timedelta(days=7),
                  clock=CLOCK + timedelta(days=7))
    assert "0 тренировок" not in packet["text"]
    assert "0 шагов" not in packet["text"]
    assert "нет" in packet["text"]
    assert "пригодной длительности" in packet["text"]
    assert packet["comparison"]["state"] == "not_performed"
    assert "надёжного количества записей за период нет" in packet["text"]
    assert_frozen_render(packet)


def test_completed_steps_excludes_unfinished_sunday(profile):
    identity = _seed_completed_steps(profile)
    _seed_completed_steps(profile, day=END, at=CLOCK)
    packet = read(profile, config=config(
        profile, steps_garmin_source_id=identity, steps_view="completed"))
    steps = packet["evidence"]["sections"]["steps"]
    assert steps["completed_day_count"] == 6
    assert steps["excluded_uncompleted_day_count"] == 1
    assert all(str(cell["calendar_date"]) != str(END) for cell in steps["cells"])
    assert "1 из 6 дат" in packet["text"]
    assert "Незавершённые даты исключены" in packet["text"]


@pytest.mark.parametrize("offset", [timedelta(minutes=1), timedelta(days=2)])
def test_late_read_uses_actual_clock_never_sunday_time_travel(profile, offset):
    packet = read(profile, clock=CLOCK + offset)
    assert packet["period"]["late_read"] is True
    assert packet["period"]["as_of"] == (CLOCK + offset).astimezone(weekly.MOSCOW).isoformat()
    assert "не восстановление на 20:00" in packet["text"]
    assert_frozen_render(packet)
    assert packet["period"]["sunday_incomplete"] == (offset < timedelta(days=1))


@pytest.mark.parametrize("end,clock,reason", [
    (date(2099, 1, 2), CLOCK, "weekly_end_must_be_sunday"),
    (True, CLOCK, "weekly_end_must_be_sunday"),
    (END + timedelta(days=7), CLOCK, "future_week_not_available"),
    (END, datetime(2099, 1, 4), "aware_evaluation_clock_required"),
])
def test_window_arguments_rejected_before_read(profile, monkeypatch, end, clock, reason):
    def forbidden(**kwargs):
        pytest.fail("invalid window must not read")
    monkeypatch.setattr(weekly, "read_combined_evidence", forbidden)
    with pytest.raises(EvidenceError, match=reason):
        read(profile, week_end=end, clock=clock)


@pytest.mark.parametrize("field", ["activity_garmin_source_id", "sleep_google_source_id",
                                   "steps_garmin_source_id", "steps_google_source_id"])
def test_invalid_explicit_source_fails_no_fallback(profile, field):
    with pytest.raises(EvidenceError, match="selected_source_unavailable"):
        read(profile, config=config(profile, **{field: "nonexistent"}))


def test_google_closed_projection_caps_and_output_budget(profile, monkeypatch):
    from healthcheck.google import steps_read
    identity = seed_google(profile)
    cfg = config(profile, steps_google_source_id=identity)
    original = steps_read.read_saved_steps_window
    def injected(*args, **kwargs):
        result = original(*args, **kwargs)
        result["raw_body"] = "POISON_PRIVATE"
        result["source_choices"] = [{"source_id": "POISON_UNRELATED"}]
        if result["cells"]:
            result["cells"][0]["gps"] = "POISON_ROUTE"
        return result
    monkeypatch.setattr(steps_read, "read_saved_steps_window", injected)
    assert "POISON" not in weekly.encode_weekly_digest(read(profile, config=cfg))
    monkeypatch.setattr(steps_read, "MAX_RECORDS", 0)
    with pytest.raises(EvidenceError, match="google_steps_search_incomplete"):
        read(profile, config=cfg)
    monkeypatch.setattr(steps_read, "MAX_RECORDS", 4096)
    monkeypatch.setattr(weekly, "MAX_OUTPUT_BYTES", 1)
    with pytest.raises(EvidenceError, match="output_exceeds_byte_limit"):
        read(profile)


def test_google_nested_non_scalar_rejected(profile, monkeypatch):
    original = combined_movement.read_google_steps
    # Public projection rejects future nested scalar fields before weekly rendering.
    from healthcheck.google import steps_read
    saved = steps_read.read_saved_steps_window
    def injected(*args, **kwargs):
        result = saved(*args, **kwargs)
        result["cells"][0]["value"] = {"secret": "POISON"}
        return result
    identity = seed_google(profile)
    monkeypatch.setattr(steps_read, "read_saved_steps_window", injected)
    with pytest.raises(EvidenceError, match="unsupported_evidence_value"):
        read(profile, config=config(profile, steps_google_source_id=identity))
    assert original is combined_movement.read_google_steps


def test_frozen_retry_offline_failure_does_not_fabricate_digest(profile, monkeypatch):
    packet = read(profile)
    encoded = weekly.encode_weekly_digest(packet)
    def offline(**kwargs):
        raise EvidenceError("evidence_read_failed")
    monkeypatch.setattr(weekly, "read_combined_evidence", offline)
    assert weekly.encode_weekly_digest(packet) == encoded
    assert weekly.render_weekly_digest(packet) == packet["text"]
    with pytest.raises(EvidenceError, match="evidence_read_failed"):
        read(profile)


def test_mcp_opt_in_exact_arguments_and_errors(profile, monkeypatch):
    from healthcheck import chat_evidence_mcp as mcp
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return CLOCK.astimezone(tz)
    monkeypatch.setattr(mcp, "datetime", Clock)
    cfg = MCPConfig(profile[0].root, "synthetic", ZoneInfo("Europe/Moscow"))
    with TestClient(create_app(cfg), base_url="http://127.0.0.1", headers=HEADERS) as http:
        assert len(rpc(http, "tools/list").json()["result"]["tools"]) == 1
        assert "error" in rpc(http, "tools/call", {
            "name": "get_weekly_digest_evidence", "arguments": {"week_end": str(END)}}).json()
    with TestClient(create_app(replace(cfg, weekly_digest=config(profile))),
                    base_url="http://127.0.0.1", headers=HEADERS) as http:
        tools = rpc(http, "tools/list").json()["result"]["tools"]
        assert len(tools) == 2
        assert set(tools[1]["inputSchema"]["properties"]) == {"week_end"}
        def call(args):
            return rpc(http, "tools/call", {
                "name": "get_weekly_digest_evidence", "arguments": args}).json()
        result = call({"week_end": str(END)})["result"]
        assert not result["isError"] and result["structuredContent"]["version"] == weekly.VERSION
        assert result["content"][0]["text"] == result["structuredContent"]["text"]
        for extra in ("profile", "sources", "days", "sql", "domains"):
            assert "error" in call({"week_end": str(END), extra: "invalid"})
        assert call({"week_end": "2099-02-31"})["result"]["isError"]
        assert call({"week_end": "2099-01-02"})["result"]["isError"]
        monkeypatch.setattr(mcp, "MAX_OUTPUT_BYTES", 128)
        result = call({"week_end": str(END)})["result"]
        assert result == mcp._tool_error("output_exceeds_byte_limit")


@pytest.mark.parametrize("role", ["nap", "unknown", "collision", "invalid_duration"])
def test_sleep_accepted_roles_and_duration_gates(profile, role):
    from test_sleep_metrics import _google_sleep_payload, _persist_google
    with session_scope(profile[1]) as session:
        if role == "collision":
            _persist_google(session, profile[0], payload=_google_sleep_payload(name="second-main"))
        elif role == "invalid_duration":
            metric = session.scalar(select(GoogleRecordMetric).where(
                GoogleRecordMetric.metric_code == "sleep_summary_minutes_asleep"))
            metric.state, metric.value_number, metric.value_text = "invalid", None, None
        else:
            for metric in session.scalars(select(GoogleRecordMetric).where(
                GoogleRecordMetric.metric_code.in_(("sleep_metadata_main", "sleep_metadata_nap"))
            )):
                if role == "nap":
                    metric.value_text = "true" if metric.metric_code.endswith("nap") else "false"
                else:
                    metric.state, metric.value_text = "missing", None
    packet = read(profile)
    assert "Сон Google: пригодной длительности основного сна нет" in packet["text"]
    assert packet["evidence"]["sections"]["sleep"]["providers"]["google"]["source_range"]
    assert_frozen_render(packet)


def test_full_activity_and_google_steps_seven_dates_no_cross_source_sum(profile):
    from test_google_steps_countsum import civil
    with session_scope(profile[1]) as session:
        for day in range(7):
            current = END - timedelta(days=6 - day)
            _activity(session, profile[0], day=current, kind="walking", suffix=str(day))
        # Seven Google civil dates, exact family, each observed rather than finalized.
        store = ContentAddressedGooglePayloadStore(profile[0].root / "artifacts")
        from healthcheck.google.persistence import GooglePersistenceRepository
        from test_google_steps_countsum import normalize
        for day in range(5, 12):
            raw = payload(str(day), start=civil(day), end=civil(day + 1))
            saved = GooglePersistenceRepository(session, payload_store=store).persist_result(
                normalize(raw), payload=raw, received_at=CLOCK)
        identity = saved.source.id
    packet = read(profile, week_end=date(2099, 1, 11), clock=CLOCK + timedelta(days=7),
                  config=config(profile, steps_google_source_id=identity))
    # Seven observed days still do not prove provider coverage/finality.
    assert "7 из 7 дат" in packet["text"]
    assert "Недельные сумма и среднее не рассчитаны" in packet["text"]
    assert "11 шагов" in packet["text"]
    full = read(profile)
    assert "Даты с записями: 7 из 7" in full["text"]
    assert "Это не подтверждает полноту реальной активности" in full["text"]


def _seed_dense_sleep(profile):
    from test_sleep_metrics import _google_sleep_payload, _persist_google, _stage

    def fmt(dt):
        return dt.isoformat().replace("+00:00", "Z")

    end = END + timedelta(days=7)
    with session_scope(profile[1]) as session:
        for day in range(7):
            wake = end - timedelta(days=6 - day)
            start = datetime.combine(wake, datetime.min.time(), UTC) - timedelta(hours=2)
            stages = [
                _stage(fmt(start + timedelta(minutes=14 * i)),
                       fmt(start + timedelta(minutes=14 * (i + 1))), "LIGHT")
                for i in range(30)
            ]
            raw = _google_sleep_payload(
                name=f"dense-{wake}", stages=stages, stages_status="SUCCEEDED")
            sleep = raw["dataPoints"][0]["sleep"]
            sleep["interval"].update(
                startTime=fmt(start), endTime=fmt(start + timedelta(hours=7)),
                civilStartTime={"date": str(wake), "time": "01:00:00", "zone": "Europe/Moscow"},
                civilEndTime={"date": str(wake), "time": "08:00:00", "zone": "Europe/Moscow"})
            sleep["updateTime"] = fmt(start + timedelta(hours=8))
            _persist_google(session, profile[0], payload=raw)
    return end


@pytest.mark.parametrize("view", ["observed", "completed"])
def test_compact_preserves_every_renderer_input(profile, view):
    steps = _seed_completed_steps(profile) if view == "completed" else _seed_movement(profile)
    google = seed_google(profile, "123")
    cfg = config(profile, steps_garmin_source_id=steps,
                 steps_google_source_id=google, steps_view=view)
    kwargs = dict(profile=profile[0].root, profile_kind="synthetic",
                  evaluated_at_utc=CLOCK, evaluation_local_date=END)
    detailed = combined_evidence.read_combined_evidence(
        **kwargs, request=replace(cfg.request(END), projection="detailed"))
    compact = read(profile, config=cfg)
    for section in ("activity", "steps", "google_steps"):
        assert compact["evidence"]["sections"][section] == detailed["sections"][section]
    for provider in ("garmin", "google"):
        assert (compact["evidence"]["sections"]["sleep"]["providers"][provider]
                ["source_range"]["series"] == detailed["sections"]["sleep"]
                ["providers"][provider]["source_range"]["series"])
    assert weekly.render_weekly_digest({**compact, "evidence": detailed}) == compact["text"]
    assert_frozen_render(compact)


def test_dense_persisted_sleep_compact_adapter_mcp(profile, monkeypatch):
    from healthcheck import chat_evidence_mcp as mcp

    end = _seed_dense_sleep(profile)
    clock = CLOCK + timedelta(days=7)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    cfg = config(profile)
    measured = []
    original = combined_evidence.encode_combined_evidence

    def encode(packet):
        measured.append(len(_json(packet).encode("utf-8")))
        return original(packet)

    monkeypatch.setattr(combined_evidence, "encode_combined_evidence", encode)
    with pytest.raises(EvidenceError, match="output_exceeds_byte_limit"):
        combined_evidence.read_combined_evidence(
            profile=profile[0].root, profile_kind="synthetic",
            request=replace(cfg.request(end), projection="detailed"),
            evaluated_at_utc=clock, evaluation_local_date=end)
    packet = read(profile, config=cfg, week_end=end, clock=clock)
    assert measured[0] > weekly.MAX_OUTPUT_BYTES
    assert measured[1] < weekly.MAX_OUTPUT_BYTES
    assert len(weekly.encode_weekly_digest(packet).encode("utf-8")) < weekly.MAX_OUTPUT_BYTES
    points = packet["evidence"]["sections"]["sleep"]["providers"]["google"][
        "source_range"]["series"][0]["points"]
    eligible = [p for p in points if p["state"] == "value" and p["value"] is not None
                and not p["role_uncertain"]]
    assert len(eligible) == 7
    assert "Сон Google: пригодная длительность за 7 из 7 ночей" in packet["text"]
    assert {str(p["wake_date"]) for p in eligible} == {
        str(end - timedelta(days=i)) for i in range(7)}

    monkeypatch.setattr(mcp, "datetime", Clock)
    with TestClient(create_app(MCPConfig(profile[0].root, "synthetic",
                    ZoneInfo("Europe/Moscow"), weekly_digest=cfg)),
                    base_url="http://127.0.0.1", headers=HEADERS) as http:
        result = rpc(http, "tools/call", {"name": "get_weekly_digest_evidence",
                     "arguments": {"week_end": str(end)}}).json()["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["evidence"]["sections"] == packet["evidence"]["sections"]
        assert result["structuredContent"]["period"] == packet["period"]
        assert result["structuredContent"]["text"] == packet["text"]
        assert result["content"][0]["text"] == packet["text"]


@pytest.mark.parametrize("scenario", ["activity_incomplete", "activity_zero", "uncertain_role"])
def test_renderer_reuses_guarded_facts_from_frozen_packet(profile, monkeypatch, scenario):
    packet = read(profile)
    sections = packet["evidence"]["sections"]
    count = sections["activity"]["providers"]["garmin"]["metrics"]["activity_session_count"]
    if scenario == "activity_incomplete":
        count["search"]["complete"] = False
    elif scenario == "activity_zero":
        count["aggregation"]["value"] = 0
    else:
        for item in sections["sleep"]["providers"].values():
            if item["source_range"]:
                for series in item["source_range"]["series"]:
                    for point in series["points"]:
                        point["role_uncertain"] = True
    packet["text"] = weekly.render_weekly_digest(packet)
    packet.pop("digest_hash")
    packet["digest_hash"] = hashlib.sha256(_json(packet).encode()).hexdigest()

    def forbidden(*args, **kwargs):
        pytest.fail("renderer must not read evidence")

    monkeypatch.setattr(weekly, "read_combined_evidence", forbidden)
    assert_frozen_render(packet)
    if scenario == "activity_incomplete":
        assert "Занятия Garmin: надёжного количества записей за период нет." in packet["text"]
    elif scenario == "activity_zero":
        assert "подтверждённых занятий нет" in packet["text"]
    else:
        for provider in ("Garmin", "Google"):
            assert f"Сон {provider}: пригодной длительности основного сна нет" in packet["text"]


@pytest.mark.parametrize("offset", [0, 7])
def test_weekly_empty_and_zero_steps_by_source(profile, offset):
    steps = _seed_movement(profile)
    google = seed_google(profile, "0")
    cfg = config(profile, steps_garmin_source_id=steps, steps_google_source_id=google)
    clock, end = CLOCK + timedelta(days=offset), END + timedelta(days=offset)
    packet = read(profile, config=cfg, week_end=end, clock=clock)
    assert_frozen_render(packet)
    for provider in ("Garmin", "Google"):
        if offset:
            assert f"Шаги {provider}: пригодных наблюдений нет" in packet["text"]
        else:
            assert f"Шаги {provider}: наблюдения за 1 из 7 дат" in packet["text"]
    assert packet["text"].count("0 шагов.") == (0 if offset else 2)
