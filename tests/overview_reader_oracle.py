"""Full detail path used to verify the compact Overview HTML projection."""

from datetime import date

from healthcheck.db.engine import session_scope
from healthcheck.web.common import request_engine
from healthcheck.web.overview_view import read_overview_values
from healthcheck.web.read_snapshot import ensure_read_snapshot


def detailed_for_response(response):
    period = response.context["brief"]["period"]
    source_id = response.context["source_selection"].get("selected_source_id")
    with session_scope(request_engine(response.context["request"])) as session:
        ensure_read_snapshot(session)
        return read_overview_values(
            session, start=date.fromisoformat(period["start_date"]),
            end=date.fromisoformat(period["end_date"]), selected_id=source_id,
            paths=response.context["request"].app.state.runtime_paths,
        )


def reference_card(session, *, start, end, selected_id, known_evidence, sole_source=False,
                   paths=None):
    full = read_overview_values(session, start=start, end=end, selected_id=selected_id, paths=paths)
    present = (
        known_evidence or any(cell["value"] is not None for cell in full["garmin"].values())
        or any(cell["latest"] is not None for source in full["google"]["sources"]
               for cell in source["metrics"].values())
        or full["training"]["status"] == "available"
    )
    card = {key: cell for key, cell in full["garmin"].items() if key == "hrv_weekly_average_ms"}
    return card, present
