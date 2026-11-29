from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from healthcheck.db.engine import create_sqlite_engine, session_scope
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.garmin.training import persist_training_payload
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.web import overview_view, pages, period_brief_query
from overview_reader_oracle import reference_card
from test_garmin_query_dashboard import _ui
from test_garmin_training_owner_view import _status
from test_google_daily_vitals import RR, _daily_record, _persist


@pytest.mark.parametrize("fixture", ["empty", "google", "training"])
def test_sparse_page_preserves_html_and_one_snapshot(tmp_path, monkeypatch, fixture):
    app, _, paths = _ui(tmp_path)
    app.state.engine = create_sqlite_engine(paths)
    day = date(2026, 1, 2)
    with session_scope(app.state.engine) as session:
        if fixture == "google":
            _persist(session, ContentAddressedGooglePayloadStore(paths.root / "artifacts"),
                     _daily_record(metric_code=RR, local_date=day, value=16))
        if fixture == "training":
            persist_training_payload(
                session, ContentAddressedGarminPayloadStore(paths.root / "artifacts"),
                surface="training_status", requested_date=day, payload=_status(str(day)),
                received_at=datetime(2026, 1, 2, 19, tzinfo=UTC),
            )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 3, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(pages, "datetime", Clock)
    monkeypatch.setattr(period_brief_query, "datetime", Clock)
    params = {"start_date": day.isoformat(), "end_date": day.isoformat()}
    calls = {}

    def observe(name):
        original = getattr(overview_view, name)

        def capture(session, *args, **kwargs):
            driver = session.connection().connection.driver_connection
            assert driver.in_transaction
            calls[name] = session.get_transaction()
            return original(session, *args, **kwargs)

        monkeypatch.setattr(overview_view, name, capture)

    try:
        with TestClient(app, base_url="http://127.0.0.1:8120") as client:
            with patch.object(pages, "read_overview_card", reference_card):
                before = client.get("/brief", params=params)
            for name in ("_garmin_values", "_google_values", "training_overview_for_selection"):
                observe(name)
            after = client.get("/brief", params=params)
        assert before.status_code == after.status_code == 200
        assert after.text == before.text
        assert after.context["brief_has_usable_evidence"] == (fixture != "empty")
        assert "_google_values" in calls
        assert ("training_overview_for_selection" in calls) == (fixture != "google")
        assert len(set(calls.values())) == 1
    finally:
        app.state.engine.dispose()
