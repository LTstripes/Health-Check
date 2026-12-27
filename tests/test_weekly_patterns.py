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


def test_history_timeout_preserves_week_and_baseline_without_prefix_or_replacement(
    profile, monkeypatch,
):
    from dataclasses import replace

    from scripts.weekly_patterns import history

    from healthcheck.db.engine import session_scope
    from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
    from test_garmin_completed_steps import BOUNDARY, DAY, acquire

    store = ContentAddressedGarminPayloadStore(profile[0].root / "artifacts")
    with session_scope(profile[1]) as session:
        for age in (*range(8), 96, 97):
            saved = acquire(
                session, store, count=age, at=BOUNDARY - timedelta(days=age),
                day=DAY - timedelta(days=age), account="separate-windows", receipt=True,
                extra={"bodyBatteryAtWakeTime": 0, "restingHeartRate": 51,
                       "vigorousIntensityMinutes": 0, "activeKilocalories": 100},
            )
        source = saved.source.id

    def run():
        return history.read(profile[0].root, source, BOUNDARY)[1]

    normal = run()
    assert not normal.read_issues
    assert normal.days[str(DAY - timedelta(days=97))]["steps"] == 97
    full = render(normal, DAY)
    assert render(run(), DAY) == full
    original = history.read_completed_steps_all_time
    with monkeypatch.context() as lowered:
        lowered.setattr("healthcheck.garmin.completed_steps_read.MAX_ALL_TIME_ARTIFACTS", 1)
        capped = run()
        assert "архив дневных сводок Garmin" in capped.read_issues
        assert render(capped, DAY).count(b"(7/7)") == 5
        assert "steps" not in capped.days[str(DAY - timedelta(days=97))]

    def timeout(*args, **kwargs):
        # Even if an incomplete reader exposes cells, none are trusted.
        return replace(original(*args, **kwargs), search_complete=False,
                       reason="time_limit_exceeded")

    monkeypatch.setattr(history, "read_completed_steps_all_time", timeout)
    preview = run()
    assert preview.read_issues and "steps" not in preview.days[str(DAY - timedelta(days=97))]
    for age in (*range(8), 96):
        day = str(DAY - timedelta(days=age))
        assert preview.days[day] == normal.days[day]
        assert preview.days[day]["steps"] == age
    report = render(preview, DAY)
    assert report.count(b"(7/7)") == 5
    assert "Предварительный расчёт" in report.decode()
    assert "Вся доступная история" not in report.decode()
    with pytest.raises(ValueError, match="incomplete read"):
        replace_block(full, report, DAY)

    windows = history.read_completed_steps_windows

    def limited(*args, **kwargs):
        recent, prior = windows(*args, **kwargs)
        return recent, replace(prior, search_complete=False)

    monkeypatch.setattr(history, "read_completed_steps_windows", limited)
    partial = run()
    assert render(partial, DAY).count(b"(7/7)") == 5
    assert "steps" not in partial.days[str(DAY - timedelta(days=7))]
    assert "чтение не завершено (90)" in render(partial, DAY).decode()
    monkeypatch.setattr(history, "read_completed_steps_windows",
                        lambda *a, **kw: limited(*a, **kw)[::-1])
    with pytest.raises(ValueError, match="weekly Garmin"):
        run()


def test_prevent_same_week_loss_even_when_other_records_are_fresh():
    h = History()
    for i in range(8):
        day = str(END - timedelta(days=i))
        h.put(day, "steps", 0)
        h.put(day, "hrv", 50)
    saved = b"manual\r\n" + render(h, END) + b"footer"
    h.exclude(day, "steps", "нет записи")
    with pytest.raises(ValueError, match="coverage regression"):
        replace_block(saved, render(h, END), END)
    later = END + timedelta(days=7)
    updated = replace_block(saved, render(h, later), later)
    assert updated == b"manual\r\n" + render(h, later) + b"footer"
    with pytest.raises(ValueError, match="newer report"):
        replace_block(updated, render(h, END), END)


def test_incomplete_cli_requires_explicit_preview(monkeypatch, capsys):
    import sys

    from scripts.weekly_patterns import __main__ as cli

    h = History()
    h.put(str(END), "steps", 0)
    h.read_issues.add("архив дневных сводок Garmin")
    monkeypatch.setattr(cli, "read", lambda *a, **kw: (END, h))
    monkeypatch.setattr(sys, "argv", ["weekly", "--profile", ".", "--garmin-source", "test"])
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert capsys.readouterr().out == ""
    sys.argv.append("--preview-incomplete")
    cli.main()
    assert "Предварительный расчёт" in capsys.readouterr().out


def test_personal_ranges_exclude_week_and_preserve_window_boundaries_and_zeros():
    h = History()
    for i in range(98):
        day = str(END - timedelta(days=i))
        if i < 7:
            h.put(day, "wake", 0)
            h.put(day, "sleep", 6.5)
            h.put(day, "hrv", 50)
        else:
            h.put(day, "wake", i - 7)
            h.put(day, "sleep", 7)
            h.put(day, "hrv", 40 if i < 35 else 45)
    h.put(str(END + timedelta(days=1)), "hrv", 999)
    blocks = parse_report(render(h, END), END)
    rows, = [b.rows for b in blocks if b.kind == "table" and b.rows[0][1] == "Неделя"]
    assert rows[1][1:] == ("0,0 (7/7)", "13,5 (28/28)", "6,8 – 20,2", "−13,5")
    assert rows[2][2:] == ("44,5 (90/90)", "22,2 – 66,8", "−44,5")
    assert rows[3][4] == rows[4][4] == "−30 мин"
    assert [row[4] for row in rows[5:]] == ["+10,0", "+5,0"]


def test_personal_ranges_require_a_majority_in_each_calendar_window():
    h = History()
    for i in (*range(3), *range(7, 21), *range(35, 66)):
        h.put(str(END - timedelta(days=i)), "hrv", 42)
    first = render(h, END).decode()
    assert "— (3/7) | — (14/28) | — | —" in first
    assert "— (3/7) | — (45/90) | — | —" in first
    h.put(str(END - timedelta(days=21)), "hrv", 42)
    second = render(h, END).decode()
    assert "— (3/7) | 42,0 (15/28) | 42,0 – 42,0 | —" in second
    h.put(str(END - timedelta(days=3)), "hrv", 40)
    third = render(h, END).decode()
    assert "42,0 (4/7) | 42,0 (46/90) | 42,0 – 42,0 | +0,0" in third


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
