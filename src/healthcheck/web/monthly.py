"""Calendar-month review built from saved data on one read snapshot."""

from calendar import monthrange
from datetime import date, timedelta

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError

from healthcheck.analytics.activity_period_sessions import read_activity_period_sessions
from healthcheck.analytics.period_summary import read_sleep_source_selection
from healthcheck.context.service import ContextService
from healthcheck.db.engine import session_scope
from healthcheck.owner_time import owner_today
from healthcheck.web.common import request_engine
from healthcheck.web.garmin_query import GarminQueryService
from healthcheck.web.pages import render
from healthcheck.web.query import WeightQueryService
from healthcheck.web.read_snapshot import ensure_read_snapshot

router = APIRouter()
EVENT_LIMIT = 10


def month_windows(month, today):
    start = date.fromisoformat(month + "-01")
    if start.isoformat()[:7] != month or start > today or start == date.min:
        raise ValueError("invalid month")
    last = start.replace(day=monthrange(start.year, start.month)[1])
    previous_end = start - timedelta(days=1)
    previous = previous_end.replace(day=1)
    ongoing = start == today.replace(day=1)
    if ongoing:
        previous_end = previous.replace(day=min(today.day, previous_end.day))
    return ((start, min(last, today)), (previous, previous_end)), ongoing


def weight_period(series, start, end):
    days = [
        point
        for point in series["daily_points"]
        if start.isoformat() <= point["observed_date"] <= end.isoformat()
    ]
    trend = [
        point
        for point in series["trend_points"]
        if start.isoformat() <= point["observed_date"] <= end.isoformat()
    ]
    return {
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
        "count": sum(point["observation_count"] for point in days),
        "days": len(days),
        "trend": trend[-1] if series["trend_available"] and trend else None,
        "stale": series["canonical"]["stale"],
    }


def read_month(session, start, end, series, activity_source, sleep_sources):
    sleep = {
        provider: read_sleep_source_selection(
            session,
            provider=provider,
            start=start,
            end=end,
            source_id=source_id,
            preserve_sql_guard=False,
        )
        for provider, source_id in sleep_sources.items()
    }
    active_days = None
    if activity_source:
        sessions = read_activity_period_sessions(
            session,
            source_id=activity_source,
            start_date=start,
            end_date=end,
            metric_code="activity_session_count",
            sport="all",
        )
        if sessions["complete"]:
            active_days = len({item["source_local_date"] for item in sessions["sessions"]})
    events = ContextService(session).list(from_date=start, to_date=end, limit=EVENT_LIMIT + 1)
    return {
        "start": start,
        "end": end,
        "day_count": (end - start).days + 1,
        "weight": weight_period(series, start, end),
        "active_days": active_days,
        "sleep": sleep,
        "events": events[:EVENT_LIMIT],
        "more_events": len(events) > EVENT_LIMIT,
    }


@router.get("/monthly")
def monthly_review(
    request: Request,
    month: str | None = None,
    garmin_source_id: str = "",
    garmin_sleep_source_id: str = "",
    google_sleep_source_id: str = "",
):
    settings = request.app.state.settings
    today = owner_today(settings)
    selected = today.isoformat()[:7] if month is None else month
    context = {
        "page": "brief",
        "today": today,
        "month": selected,
        "periods": [],
        "garmin_source_id": garmin_source_id,
        "garmin_sleep_source_id": garmin_sleep_source_id,
        "google_sleep_source_id": google_sleep_source_id,
    }
    try:
        windows, context["ongoing"] = month_windows(selected, today)
    except (ValueError, OverflowError):
        context["error"] = "Выбери существующий месяц до текущего включительно."
        return render(request, "monthly.html", context, status_code=422)
    try:
        with session_scope(request_engine(request)) as session:
            ensure_read_snapshot(session)
            activity = GarminQueryService(session, settings).resolve_source(garmin_source_id)
            # The established trend has memory of older measurements. Filter
            # display dates only after computing it over available history.
            series = WeightQueryService(session, settings).series(end_date=windows[0][1])
            sources = {
                "garmin": garmin_sleep_source_id or None,
                "google": google_sleep_source_id or None,
            }
            for start, end in windows:
                period = read_month(
                    session, start, end, series, activity["selected_source_id"], sources
                )
                context["periods"].append(period)
                for provider, cell in period["sleep"].items():
                    sources[provider] = (
                        sources[provider] or cell["source_selection"]["selected_source_id"]
                    )
            context["garmin_options"] = activity["sources"]
            context["activity"] = activity
            google_options = {}
            for period in context["periods"]:
                for item in period["sleep"]["google"]["source_selection"]["options"]:
                    source = item["source_identity"]
                    google_options[source["source_id"]] = source
            context["google_options"] = google_options.values()
    except ValueError:
        context["error"] = "Выбранный источник недоступен. Открой обзор с автоматическим выбором."
        return render(request, "monthly.html", context, status_code=422)
    except SQLAlchemyError:
        context["error"] = "Не удалось прочитать сохранённые данные."
        return render(request, "monthly.html", context, status_code=503)
    return render(request, "monthly.html", context)
