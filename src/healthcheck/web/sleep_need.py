"""Optional Garmin recommendation and stage summary for one selected night on /sleep."""

from datetime import date

from sqlalchemy.orm import Session

from healthcheck.analytics.sleep_source_view import resolve_source_sleep_point
from healthcheck.garmin.normalization import _sleep_milliseconds
from healthcheck.garmin.sleep_original import MAX_SLEEP_BYTES as MAX_SLEEP_BYTES
from healthcheck.garmin.sleep_original import read_selected_original
from healthcheck.runtime import RuntimePaths
from healthcheck.web.owner_presentation import owner_duration

_PHASES = (
    ("light", "Лёгкий"),
    ("deep", "Глубокий"),
    ("rem", "Быстрый (REM)"),
    ("awake", "Бодрствование"),
)


def _exact_duration(seconds: int) -> str:
    whole, remainder = divmod(seconds, 60)
    if not remainder:
        return owner_duration(seconds)
    prefix = f"{owner_duration(whole * 60)} " if whole else ""
    return f"{prefix}{remainder} с"


def _stage_summary(original: dict, metrics: dict) -> dict | None:
    # Never fill gaps or override a surviving chronology, including a legacy one.
    if any(original.get(key) not in (None, []) for key in ("sleepLevels", "levels")):
        return None
    if any(
        interval["interval_kind"] == "sleep_stage"
        for cell in metrics.values()
        for interval in cell["evidence"].get("interval_snapshots", ())
    ):
        return None
    dto = original["dailySleepDTO"]
    total = dto["sleepTimeSeconds"]
    if type(total) is not int or not any(
        dto.get(f"{key}SleepSeconds") is not None for key, _ in _PHASES
    ):
        return None
    quality = metrics["sleep_duration_asleep_seconds"]["evidence"]["quality_inputs"]
    bound = quality["session_bound_validation"]["upper_bound_seconds"]
    # Legacy projections may lack the end metadata. Only use both original GMT
    # endpoints as a consistency check, never to supply an end time or bedtime.
    if bound is None:
        start = _sleep_milliseconds(dto.get("sleepStartTimestampGMT"))
        end = _sleep_milliseconds(dto.get("sleepEndTimestampGMT"))
        if start is not None and end is not None:
            bound = (end - start).total_seconds()
            if end <= start or total > bound:
                return None
    rows = []
    for key, label in _PHASES:
        value = dto.get(f"{key}SleepSeconds")
        if value is None:
            state, text = "missing", "нет данных"
        elif type(value) is not int or not 0 <= value < 2**31 or (
            bound is not None and value > bound
        ):
            state, text, value = "invalid", "не подтверждено", None
        else:
            state, text = "value", _exact_duration(value)
        rows.append({"key": key, "label": label, "state": state, "seconds": value, "text": text})

    # Total sleep excludes awake time. Keep the source's exact figures even if they differ.
    notes = ["Итоги Garmin. Порядок стадий не сохранён."]
    if all(row["state"] == "value" for row in rows[:3]):
        delta = sum(row["seconds"] for row in rows[:3]) - total
        if delta:
            direction = "больше" if delta > 0 else "меньше"
            notes.append(
                f"Сумма трёх стадий на {_exact_duration(abs(delta))} {direction} "
                "общей длительности сна."
            )
    unknown = dto.get("unmeasurableSleepSeconds")
    if type(unknown) is int and 0 < unknown < 2**31 and (bound is None or unknown <= bound):
        notes.append(f"Время без измерений — {_exact_duration(unknown)}.")
    return {"rows": rows, "note": " ".join(notes)}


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
    selected = source["sessions"][0]
    summary = _stage_summary(original, selected["metrics"])
    if summary:
        selected["garmin_stage_summary"] = summary
    need = original["dailySleepDTO"].get("sleepNeed")
    if not isinstance(need, dict) or need.get("calendarDate") != day.isoformat():
        return
    minutes = need.get("actual")
    if type(minutes) is int and 0 < minutes < 2**31:
        selected["sleep_need_minutes"] = minutes
