"""Optional Garmin recommendation for one already selected night on /sleep."""

from datetime import date

from sqlalchemy.orm import Session

from healthcheck.analytics.sleep_source_view import resolve_source_sleep_point
from healthcheck.garmin.sleep_original import MAX_SLEEP_BYTES as MAX_SLEEP_BYTES
from healthcheck.garmin.sleep_original import read_selected_original
from healthcheck.runtime import RuntimePaths


def add_sleep_need(
    session: Session, paths: RuntimePaths, packet: dict, *, source_id: str, day: date,
    requested_record: str | None = None,
) -> None:
    """Keep the original selection and all its metrics, including on evidence failure."""
    if packet["provider"] != "garmin" or len(packet["sources"]) != 1:
        return
    source = packet["sources"][0]
    if source["source"]["source_id"] != source_id or source["ambiguous"]:
        return
    point = resolve_source_sleep_point(source, provider="garmin")
    if point["state"] != "value" or (
        requested_record is not None and requested_record != point["record_id"]
    ):
        return

    original = read_selected_original(session, paths.root, point, source_id=source_id, day=day)
    if original is None:
        return
    need = original["dailySleepDTO"].get("sleepNeed")
    if not isinstance(need, dict) or need.get("calendarDate") != day.isoformat():
        return
    minutes = need.get("actual")
    if type(minutes) is int and 0 < minutes < 2**31:
        source["sessions"][0]["sleep_need_minutes"] = minutes
