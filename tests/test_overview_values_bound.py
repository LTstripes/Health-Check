"""Synthetic-only fail-closed bounds for the Overview Garmin value read."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from healthcheck.db.engine import create_sqlite_engine
from healthcheck.db.models import GarminRecordMetric, GarminSourceRecord
from healthcheck.web import overview_view
from test_garmin_query_dashboard import _ui
from test_period_brief_ui import seed_overview_v2

DAY = date(2099, 1, 2)
NEXT = date(2099, 1, 3)
RHR = "resting_heart_rate_bpm"
HRV = "hrv_weekly_average_ms"


@pytest.fixture(scope="module")
def values_engine(tmp_path_factory):
    _, _, paths = _ui(tmp_path_factory.mktemp("overview-values-bound"))
    seed_overview_v2(paths)
    engine = create_sqlite_engine(paths)
    yield engine
    engine.dispose()


@pytest.fixture
def stored(values_engine, monkeypatch):
    monkeypatch.setattr(overview_view, "MAX_OVERVIEW_GARMIN_VALUE_ROWS", 5)
    with Session(values_engine, autoflush=False) as session:
        rows = session.execute(
            select(GarminSourceRecord, GarminRecordMetric)
            .join(GarminRecordMetric, GarminRecordMetric.record_id == GarminSourceRecord.id)
            .where(GarminRecordMetric.metric_code.in_(
                [item[0] for item in overview_view.GARMIN_OVERVIEW_METRICS],
            ))
        ).all()
        assert len(rows) == 5
        assert len({record.garmin_source_id for record, _ in rows}) == 1
        yield session, {metric.metric_code: (record, metric) for record, metric in rows}
        session.rollback()


def _read(stored):
    session, rows = stored
    session.flush()
    return overview_view.read_overview_values(
        session, start=DAY, end=NEXT, selected_id=rows[RHR][0].garmin_source_id,
    )


def _duplicate(stored, code, *, day, value):
    session, rows = stored
    record, metric = rows[code]
    duplicate = GarminSourceRecord(**{
        column.name: getattr(record, column.name) for column in record.__table__.columns
        if column.name not in {"id", "idempotency_key", "source_local_date"}
    }, idempotency_key=f"synthetic-bound-{uuid4()}", source_local_date=day)
    session.add(duplicate)
    session.flush()
    session.add(GarminRecordMetric(**{
        column.name: getattr(metric, column.name) for column in metric.__table__.columns
        if column.name not in {"id", "record_id", "value_number"}
    }, record_id=duplicate.id, value_number=value))
    session.flush()
    return duplicate


def test_exact_cap_computes_all_cells_and_limits_the_query(stored):
    session, rows = stored
    statements = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if "JOIN garmin_record_metrics" in statement and HRV in parameters:
            statements.append((statement, parameters))

    event.listen(session.bind, "before_cursor_execute", capture)
    try:
        result = _read(stored)
    finally:
        event.remove(session.bind, "before_cursor_execute", capture)

    assert result["garmin_bound_exceeded"] is False
    assert len(statements) == 1
    sql, parameters = statements[0]
    assert (
        "ORDER BY garmin_source_records.source_local_date, garmin_source_records.id, "
        "garmin_record_metrics.id"
    ) in sql
    assert "LIMIT ? OFFSET ?" in sql
    assert parameters[-2:] == (6, 0)
    assert {code: cell["value"] for code, cell in result["garmin"].items()} == {
        RHR: 52, HRV: 60.123456, "spo2_daily_average": 98,
        "respiration_bpm": 14.123456, "stress_daily_average": 0,
    }
    assert all(cell["date"] == DAY.isoformat() for cell in result["garmin"].values())
    assert result["garmin"][RHR]["state"] == "partial"
    assert result["garmin"]["respiration_bpm"]["note"] == (
        "Снимок; суточное среднее не подтверждено"
    )
    assert {row["record_id"] for row in result["technical"]["garmin"]} == {
        record.id for record, _ in rows.values()
    }


def test_cap_plus_one_withholds_all_garmin_without_affecting_google_or_training(stored):
    before = _read(stored)
    _duplicate(stored, HRV, day=NEXT, value=88)
    result = _read(stored)

    assert result["garmin_bound_exceeded"] is True
    assert result["garmin"] == {
        code: {
            "label": label, "state": "unavailable", "value": None, "date": None,
            "note": "Garmin: слишком много записей за период; значение не показано.",
        }
        for code, _capability, _unit, label in overview_view.GARMIN_OVERVIEW_METRICS
    }
    assert result["technical"]["garmin"] == []
    assert result["google"] == before["google"]
    assert any(
        cell["latest"] is not None and cell["latest"].eligible
        for source in result["google"]["sources"] for cell in source["metrics"].values()
    )
    assert result["technical"]["google"] == before["technical"]["google"]
    assert result["training"] == before["training"]


def test_below_cap_preserves_date_only_ambiguity_and_source(stored, monkeypatch):
    monkeypatch.setattr(overview_view, "MAX_OVERVIEW_GARMIN_VALUE_ROWS", 7)
    duplicate = _duplicate(stored, RHR, day=DAY, value=99)
    result = _read(stored)

    assert result["garmin_bound_exceeded"] is False
    assert result["garmin"][RHR] == {
        "label": "Пульс в покое", "state": "unknown", "value": None,
        "date": DAY.isoformat(),
        "note": "Garmin: несколько снимков; единое значение не выбрано.",
    }
    assert result["garmin"][HRV]["value"] == 60.123456
    assert {row["record_id"] for row in result["technical"]["garmin"]
            if row["metric_code"] == RHR} == {stored[1][RHR][0].id, duplicate.id}
    assert duplicate.garmin_source_id == stored[1][RHR][0].garmin_source_id


def test_no_selected_source_does_not_exceed_bound(stored):
    result = overview_view.read_overview_values(
        stored[0], start=DAY, end=NEXT, selected_id=None,
    )
    assert result["garmin_bound_exceeded"] is False
    assert result["garmin"] == {}
    assert result["technical"]["garmin"] == []


@pytest.mark.parametrize("case", ["exact", "hidden_overflow", "collision", "legacy", "mixed"])
def test_visible_hrv_matches_full_reader_with_shared_cap(stored, monkeypatch, case):
    from datetime import UTC, datetime

    session, rows = stored
    if case == "hidden_overflow":
        _duplicate(stored, "spo2_daily_average", day=NEXT, value=94)
    elif case in {"collision", "mixed"}:
        monkeypatch.setattr(overview_view, "MAX_OVERVIEW_GARMIN_VALUE_ROWS", 6)
        two = _duplicate(stored, HRV, day=DAY, value=77)
        rows[HRV][0].source_timestamp_utc = datetime(2099, 1, 2, 9, tzinfo=UTC)
        two.source_timestamp_utc = None if case == "mixed" else rows[HRV][0].source_timestamp_utc
    elif case == "legacy":
        rows[HRV][0].surface_code = None
    full = _read(stored)

    def unexpected(*args, **kwargs):
        pytest.fail("a hidden diagnostic was read after primary evidence was established")

    monkeypatch.setattr(overview_view, "_google_values", unexpected)
    monkeypatch.setattr(overview_view, "training_overview_for_selection", unexpected)
    visible, present = overview_view.read_overview_card(
        session, start=DAY, end=NEXT, selected_id=rows[HRV][0].garmin_source_id,
        known_evidence=True,
    )
    assert present and visible == {HRV: full["garmin"][HRV]}
    if case in {"hidden_overflow", "collision", "mixed"}:
        assert visible[HRV]["value"] is None
