"""Local-only presentation of a single Garmin account's morning history."""

from datetime import date, timedelta

from sqlalchemy import select

from healthcheck.analytics.similar_mornings import (
    LOOKBACK,
    afternoon,
    charge_hours,
    compare,
    evening_check,
    similar_mornings,
)
from healthcheck.db.models import GarminSource
from healthcheck.garmin.charge_observations import (
    ZONE,
    IncompleteChargeRead,
    read_detailed_hours,
    read_evening_window,
    read_mornings,
    read_samples,
)
from healthcheck.web.read_snapshot import ensure_read_snapshot


def charge_query(params, today):
    dates = params.getlist("day")
    ids = params.getlist("garmin_source_id")
    day = date.fromisoformat(dates[0]) if dates else today
    if (dates and dates != [str(day)] or not date.min + timedelta(days=LOOKBACK) <= day <= today
            or len(ids) > 1 or ids and (not ids[0].strip() or len(ids[0]) > 128)):
        raise ValueError("invalid selection")
    return day, ids[0] if ids else None


def charge_view(session, store, day, requested, at):
    ensure_read_snapshot(session)
    inventory = select(GarminSource.id, GarminSource.device_model).where(
        GarminSource.provider_code == "garmin_connect",
    ).order_by(GarminSource.id)
    items = session.execute(inventory.limit(33)).all()
    if len(items) > 32:
        if not requested:
            raise IncompleteChargeRead("source inventory")
        items = session.execute(inventory.where(GarminSource.id == requested)).all()
    sources = {}
    for i, (identity, model) in enumerate(items, 1):
        label = f"Garmin · {model}" if model else "Garmin Connect"
        sources[identity] = f"{label} · источник {i}" if len(items) > 1 else label
    # No cross-account discovery. Even an empty second account requires a choice.
    source = requested or (items[0].id if len(items) == 1 else None)
    today = at.astimezone(ZONE).date()
    result = {
        "sources": sources, "day": day, "today": today, "yesterday": today - timedelta(days=1),
        "start": day - timedelta(days=LOOKBACK), "end": day - timedelta(days=1),
    }
    if source not in sources:
        return dict(result, state="missing" if requested else "choose" if sources else "empty")
    history = read_mornings(session, store, source, day, at)
    target = history.pop(day)
    matches = similar_mornings(target, history)
    dates = [day, *(m.day for m in matches)]
    samples = read_samples(session, store, source, dates, at)
    window = None
    if day < today:
        try:
            window = read_evening_window(session, store, source, day, at)
        except IncompleteChargeRead:
            # The smaller morning cohort can still be read independently.
            pass
    detailed = (read_detailed_hours(session, store, source, dates, at) if window is None
                else {d: window[d] for d in dates if d in window})
    points = samples.get(day, ())
    actual = afternoon(points)
    comparison = compare(matches, samples)
    hours = charge_hours(target, actual, comparison, detailed)
    morning_estimate = next(slot.typical for slot in hours if slot.hour == 20)
    evening = evening_check(day, morning_estimate, window) if window is not None else None
    available = [d for d, morning in history.items() if morning.comparable]
    return dict(result, state="ok", selected=source, target=target, points=points,
                actual=actual, comparison=comparison, detailed=detailed,
                hours=hours, evening=evening,
                mornings=len(available), latest=max(available, default=None))
