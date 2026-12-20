"""Synthetic weekly recovery, coverage and sensitivity checks."""

from datetime import date, timedelta

import numpy as np
import pytest
from scripts.weekly_patterns.history import History
from scripts.weekly_patterns.model import Data, shift
from scripts.weekly_patterns.report import direction, rank_link, render, replace_block, stability

from healthcheck.web.saved_patterns import parse_report
from test_combined_evidence import profile as profile
from test_sleep_evidence import profile as sleep_profile  # noqa: F401

END = date(2099, 3, 3)


def test_partial_week_keeps_conflict_local_and_no_zero_substitution():
    h = History()
    for i in range(1, 9):
        day = str(END - timedelta(days=i))
        h.put(day, "steps", 0)
        h.put(day, "night", 47)
    h.put(day, "sleep_hrv", 54)
    h.resolve_nights()
    assert "hrv" not in h.days[day]
    assert h.days[day]["steps"] == 0
    report = render(h, END)
    assert parse_report(report, END)
    s = report.decode()
    assert "0 (6/7)" in s and "расхождение HRV" in s and "отстают" in s
    assert "None" not in s and "nan" not in s
    assert render(h, END) == report
    before = b"manual\r\n" + report + b"after"
    after = replace_block(before, report, END)
    assert before == after
    with pytest.raises(ValueError):
        replace_block(before + report, report, END)
    with pytest.raises(ValueError):
        render(History(), END)


def test_levels_and_daily_changes_are_distinct_and_gaps_are_not_bridged():
    x = np.array([1, 2, 3, 4, np.nan, 8, 9, 10], float)
    y = np.array([2, 1, 3, 3, 4, 6, 7, 4], float)
    assert direction(x, y) == (2, 4, 1, 2)
    assert rank_link(x, y) is None
    assert rank_link(np.ones(20), np.arange(20)) is None
    assert np.isnan(shift(x, 1)[3]) and np.isnan(shift(x, 1)[-1])
    positive = dict(lo=1, hi=3)
    assert stability([positive] * 5) == "устойчиво"
    assert stability([positive] * 4 + [None]) == "предварительно"
    assert stability([positive] * 4 + [dict(lo=-2, hi=-1)]) == "противоречиво"


def test_long_history_and_common_nights():
    h = History()
    rng = np.random.default_rng(55)
    for i in range(210):
        day = str(END - timedelta(days=i))
        for key, value in (
            ("steps", int(rng.integers(0, 20000))),
            ("sleep", 7),
            ("bed", 0),
            ("gsleep", 8 if i < 12 else 7.5),
            ("hrv", int(rng.integers(30, 80))),
            ("ghrv", int(rng.integers(20, 70))),
            ("vig", int(rng.choice([0, 60]))),
        ):
            h.put(day, key, value)
    data = Data(h.days)
    assert data.calc("steps", "hrv", 1)["n"] == 209
    s = render(h, END).decode()
    assert "Все общие ночи | 210" in s and "Расхождение менее часа | 198" in s
    assert "Первая ночь" in s and "nan" not in s


def test_read_only_week_with_post_boundary_original_and_missing_google_fields(profile):
    from scripts.weekly_patterns.history import read

    from healthcheck.db.engine import session_scope
    from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
    from test_garmin_completed_steps import BOUNDARY, DAY, acquire

    store = ContentAddressedGarminPayloadStore(profile[0].root / "artifacts")
    with session_scope(profile[1]) as session:
        first = acquire(
            session,
            store,
            count=800,
            at=BOUNDARY - timedelta(seconds=1),
            account="synthetic-week",
            receipt=True,
        )
        source = first.source.id
        acquire(
            session,
            store,
            count=0,
            at=BOUNDARY,
            account="synthetic-week",
            receipt=True,
            extra={"bodyBatteryAtWakeTime": 0, "vigorousIntensityMinutes": 15},
        )
    end, h = read(profile[0].root, source, BOUNDARY)
    assert end == DAY
    assert h.days[str(DAY)]["wake"] == h.days[str(DAY)]["steps"] == 0
    assert h.days[str(DAY)]["vig"] == 15
    assert "ghrv" not in h.days[str(DAY)]
    assert parse_report(render(h, end), end)


def test_each_available_series_can_stand_alone_and_zero_is_real():
    h = History()
    h.put(str(END), "wake", 0)
    s = render(h, END).decode()
    assert "Есть данные за вчера." in s and "0,0 (1/1)" in s


def test_sports_exact_membership_and_simultaneous_types():
    from scripts.weekly_patterns.history import sports_present

    assert sports_present([("tennis", 1), ("cycling", 1)]) == (True, True)
    assert sports_present([("tennis_v2", 1), ("indoor_cycling", 1)]) == (True, False)


def test_distinct_google_accounts_and_untrusted_nap(profile):
    from scripts.weekly_patterns.history import GoogleSources, google_rows
    from sqlalchemy import select

    from healthcheck.db.engine import session_scope
    from healthcheck.db.models import GoogleRecordMetric
    from test_combined_evidence import _seed_vital
    from test_sleep_evidence import DAY

    selected = _seed_vital(profile, "google", "hrv", account="first", value=52)
    other = _seed_vital(
        profile, "google", "hrv", day=DAY - timedelta(days=1), account="other", value=44
    )
    assert selected != other
    with session_scope(profile[1]) as session:
        nap = session.scalar(
            select(GoogleRecordMetric).where(GoogleRecordMetric.metric_code == "sleep_metadata_nap")
        )
        nap.value_text = "true"
        nap.state = "value"
        session.flush()
        h = History()
        google_rows(
            session, h, DAY, GoogleSources(sleep=profile[2].sleep_google_source_id, hrv=selected)
        )
        assert h.days[str(DAY)]["ghrv"] == 52 and "gsleep" not in h.days[str(DAY)]
        assert not any("ghrv" in v for d, v in h.days.items() if d != str(DAY))


def test_missing_exercise_does_not_break_google_hrv_or_garmin(profile):
    from scripts.weekly_patterns.history import GoogleSources, google_rows

    from healthcheck.db.engine import session_scope
    from test_combined_evidence import _seed_vital
    from test_sleep_evidence import DAY

    source = _seed_vital(profile, "google", "hrv", value=51)
    h = History()
    h.put(str(DAY), "steps", 35)
    with session_scope(profile[1]) as session:
        google_rows(session, h, DAY, GoogleSources(hrv=source, exercise="missing"))
    assert not h.exercise_complete and h.days[str(DAY)]["ghrv"] == 51
    assert "Проверка занятий Google пропущена" in render(h, DAY).decode()
