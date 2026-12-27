"""Optional local comparisons over invented observations only."""

from datetime import UTC, date, datetime, timedelta

import pytest
from scripts.weekly_patterns import comparisons as extra
from scripts.weekly_patterns.history import History, read
from scripts.weekly_patterns.report import render, replace_block

from healthcheck.db.engine import session_scope
from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.garmin.sync import _collection_scope, _prepare_normalization_result
from healthcheck.saved_sleep_analysis import analyze_saved_sleep
from healthcheck.web.saved_patterns import parse_report
from test_saved_sleep_analysis import event, request, sections
from test_sleep_evidence import profile as profile
from test_sleep_production_shape import DAY, SOURCE, SURFACE, production_sleep

END = date(2026, 10, 15)


@pytest.mark.parametrize("seconds,stages", [(28800, True), (28801, True), (28800, False)])
def test_optional_read_exact_garmin_source_in_same_snapshot(profile, seconds, stages):
    paths, engine = profile[:2]
    with session_scope(engine) as session:
        raw = production_sleep()
        raw["dailySleepDTO"]["sleepTimeSeconds"] = seconds
        if not stages:
            raw.pop("sleepLevels")
        normalized = normalize_garmin_payload(raw, stream="sleep", source_identity=SOURCE)
        saved = GarminPersistenceRepository(
            session, payload_store=ContentAddressedGarminPayloadStore(paths.root / "artifacts")
        ).persist_result(
            _prepare_normalization_result(SURFACE, raw, normalized, day=DAY),
            payload=raw,
            source_filename="sleep.json",
            collection_scope=_collection_scope(
                SURFACE,
                day=DAY,
                window_start=DAY,
                window_end=DAY,
                fetch_complete=True,
                coverage_status="present",
            ),
        )
        source = saved.source.id
    clock = datetime(2099, 1, 3, 9, tzinfo=UTC)
    _, ordinary = read(paths.root, source, clock)
    end, extended = read(paths.root, source, clock, comparisons=True)
    assert end == DAY and extended.days == ordinary.days
    assert not ordinary.comparisons
    if seconds > 28800:
        assert "sleep" not in ordinary.days[str(end)]
        assert "длительность сна не подтверждена" in extended.exclusions[str(end), "sleep"]
        assert "Нет ночей" in " ".join(extended.comparisons)
        return
    assert ordinary.days[str(end)]["sleep"] == 8
    text = render(extended, end)
    parse_report(text, end)
    assert "Режим сна Garmin" in text.decode()
    if stages:
        assert "UTC+01:00 | 0 | — | 1 | — | 1 | — | 0 | —" in text.decode()
    else:
        assert "Нет ночей" in text.decode()
    assert b"OLD_CONTEXT" not in text and b"Corrected" not in text
    assert text == render(extended, end)
    assert "Режим сна Garmin" not in render(ordinary, end).decode()


def _nights():
    packet = sections(count=14, provider="garmin")
    analyze_saved_sleep(packet, request())
    inputs = packet["sleep_analysis_inputs"]
    assert len(inputs["nights"]) == 14
    return inputs


def test_two_windows_do_not_mix_clock_regimes_or_cross_midnight_linearly():
    inputs = _nights()
    rows = inputs["nights"]
    for i, row in enumerate(rows):
        row["start"]["clock_minutes"] = 1430 if i % 2 else 10
        row["partition"]["local_clock_regime"] = {
            "kind": "explicit_fixed_offset",
            "minutes": 60 if i < 7 else 180,
        }
    changes = extra.travel_night_reasons(inputs)
    assert set(changes) == {"night-7", "night-8"}
    h = History()
    for row in rows:
        h.put(row["wake_date"], "sleep", 7)
    text = "\n".join(extra._night_summary(rows, changes, END, h))
    assert "UTC+01:00 | 7 | 9,9 | 0 | —" in text
    assert "UTC+03:00 | 0 | — | 5 | 9,8 | 5 | 7 ч 00 мин | 2 | —" in text


def test_event_time_required_first_night_only_and_no_double_count():
    inputs = _nights()
    nights = inputs["nights"]
    first = event("2026-10-14T19:00:00+00:00")
    first["original_text"] = "DO-NOT-EXPORT"
    context = {
        "has_more": False,
        "rows": [
            first,
            event("2026-10-14T20:00:00+00:00", number=2),
            event("2026-10-12T20:00:00+00:00", number=3, precision="date"),
        ],
    }
    lines = extra._event_summary(inputs, nights, {}, context, END)
    text = "\n".join(lines)
    assert "DO-NOT-EXPORT" not in text and "event-1" not in text
    assert text.count("15.10.2026") == 1 and "13.10.2026" not in text
    assert "| 15.10.2026 | 13 | +7,0 |" in text
    assert "Нет подходящих пар" in extra._event_summary(inputs, nights[:-1], {}, context, END)[-1]
    context["has_more"] = True
    assert "пропущено" in extra._event_summary(inputs, nights, {}, context, END)[0]


def test_weight_keeps_actual_dates_confirmed_methods_and_prior_day_zero():
    history = History()
    history.put("2026-10-10", "steps", 0)
    history.put("2026-10-11", "sleep", 6.5)
    history.put("2026-10-11", "steps", 200)
    daily, raw = [], []
    for index, (day, kg, device) in enumerate(
        [
            (1, 75, "one"),
            (11, 74.5, "one"),
            (12, 78, "two"),
            (13, 50, "two"),
            (14, 76, "two"),
            (15, 76, "two"),
        ]
    ):
        key = str(index)
        stamp = str(date(2026, 10, day))
        daily.append(
            {"observed_date": stamp, "median_kg": kg, "evidence_ids": [key], "observation_count": 1}
        )
        raw.append(
            {
                "evidence_id": key,
                "canonical_selected": day != 13,
                "observed_date": stamp,
                "provenance": {
                    "provider_code": "scale",
                    "device_code": device,
                    "compatibility_group": "same",
                    "algorithm_version": "1",
                    "algorithm_code": "sample",
                    "input_method": "photo",
                },
            }
        )
    canonical = {"available": True, "fresh": True, "stale": False}
    packet = {
        "derived_results": {"canonical": canonical},
        "measured_facts": {"rows": raw},
        "daily_series": {"rows": daily},
    }
    rows, skipped = extra._weight_rows(packet, history, END - timedelta(days=29), END)
    assert len(rows) == 5 and skipped == 1
    assert rows[1] == ["11.10.2026", "74,50", "−0,50", "6 ч 30 мин", "0"]
    assert rows[2][2:] == ["—", "—", "200"]
    assert rows[3][2] == "—" and rows[4][2] == "+0,00"
    canonical["stale"] = True
    with pytest.raises(ValueError, match="unverified"):
        extra._weight_rows(packet, history, END - timedelta(days=29), END)


def test_unavailable_context_does_not_erase_other_sections(monkeypatch):
    inputs = _nights()
    history = History()
    for night in inputs["nights"]:
        history.sleep_records[night["wake_date"]] = night["record_id"]
        history.put(night["wake_date"], "sleep", 8)
    monkeypatch.setattr(extra, "_sleep_inputs", lambda *_: inputs)

    def fail(*a, **kw):
        raise ValueError("DO-NOT-EXPORT")

    monkeypatch.setattr(extra, "read_sleep_context", fail)
    monkeypatch.setattr(
        extra,
        "read_weight",
        lambda *_: {
            "derived_results": {"canonical": {"available": True, "fresh": True, "stale": False}},
            "measured_facts": {"rows": []},
            "daily_series": {"rows": []},
        },
    )
    lines = extra.describe(None, None, "synthetic", None, END, history, {})
    assert "Сравнение событий со сном недоступно." in lines
    assert "## Измерения веса за 30 дней" in lines
    assert "## Режим сна Garmin за 30 дней" in lines
    assert "DO-NOT-EXPORT" not in str(lines)
    assert history.read_issues == {"события за неделю"}


@pytest.mark.parametrize("limit", [
    "events", "weight_input_rows_exceed_limit", "weight_selected_points_exceed_max",
])
def test_optional_read_limit_prevents_replacing_complete_report(monkeypatch, limit):
    history = History()
    history.put(str(END), "steps", 0)
    saved = render(history, END)
    monkeypatch.setattr(extra, "_sleep_inputs", lambda *_: _nights())
    monkeypatch.setattr(extra, "read_sleep_context", lambda *a, **kw: {
        "has_more": limit == "events", "rows": [],
    })

    def weight(*args):
        if limit != "events":
            raise extra.EvidenceError(limit)
        return {
            "derived_results": {"canonical": {"available": True, "fresh": True, "stale": False}},
            "measured_facts": {"rows": []},
            "daily_series": {"rows": []},
        }

    monkeypatch.setattr(extra, "read_weight", weight)
    history.comparisons = extra.describe(None, None, "synthetic", None, END, history, {})
    assert history.read_issues == {"события за неделю" if limit == "events" else "измерения веса"}
    preview = render(history, END)
    assert "## Режим сна Garmin" in preview.decode()
    assert "Предварительный расчёт" in preview.decode()
    with pytest.raises(ValueError):
        replace_block(saved, preview, END)
