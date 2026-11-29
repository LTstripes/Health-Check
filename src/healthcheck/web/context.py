"""Bounded dashboard adapter over Context v0; no providers or migrations."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import parse_qs
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from healthcheck.context import (
    ContextConflictError,
    ContextService,
    ContextValidationError,
    parse_date_only,
    parse_interval,
    parse_timestamp,
)
from healthcheck.context.service import ContextRevisionView, TemporalValue
from healthcheck.db.engine import session_scope
from healthcheck.db.models import ContextEventHead, ContextEventRevision
from healthcheck.owner_time import owner_today
from healthcheck.web.common import request_engine
from healthcheck.web.context_time import (
    fold_choices,
    occurrences,
    resolve_timestamp,
    source_parts,
    zone_choices,
)
from healthcheck.web.owner_presentation import owner_date_range, owner_plural, owner_short_date
from healthcheck.web.pages import templates
from healthcheck.web.read_snapshot import ensure_read_snapshot

router = APIRouter()
FORM_FIELDS = frozenset(
    {
        "original_text",
        "event_date",
        "event_time",
        "timezone_name",
        "occurrence",
        "end_date",
        "end_time",
        "end_occurrence",
        "operation_id",
        "expected_revision_id",
    }
)
MAX_FORM_BYTES = 64 * 1024
LIST_LIMIT = 50
ERRORS = {
    422: "Проверь текст (1–4000 символов), даты и время. Для времени выбери город / "
    "часовой пояс. Несуществующее время и историческое смещение с секундами не принимаются. "
    "Если время повторяется, выбери вхождение отдельно для каждой границы. "
    "Границы интервала должны иметь одинаковую точность. Черновик сохранён ниже.",
    409: "Запись уже изменена или ключ повтора использован для другого ввода. "
    "Черновик сохранён ниже. Открой актуальную запись и сравни изменения перед повтором.",
    404: "Запись не найдена.",
    503: "Хранилище комментариев недоступно. Черновик можно сохранить и повторить позже.",
}


def context_heading(view: ContextRevisionView) -> dict[str, str]:
    """Compact labels from explicit local dates; never infer an event instant."""
    temporal = view.temporal
    start, end = temporal.start_local_date, temporal.end_local_date
    months = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
    label = owner_short_date(start)
    detail = weekdays[start.weekday()]
    if end:
        label = (f"{start.day}–{owner_short_date(end)}"
                 if (start.year, start.month) == (end.year, end.month)
                 else owner_date_range(start, end))
        days = (end - start).days + 1
        detail += (f"–{weekdays[end.weekday()]} · {days} "
                   + owner_plural(days, "день", "дня", "дней"))
    if temporal.start_source_timestamp:
        # source_parts retains the explicit wall clock, including legacy offsets.
        detail += " · " + source_parts(temporal.start_source_timestamp)[1][:5]
        if temporal.end_source_timestamp:
            detail += "–" + source_parts(temporal.end_source_timestamp)[1][:5]
        if temporal.start_timezone and temporal.start_timezone != "Europe/Moscow":
            detail += " · " + temporal.start_timezone
    return {"date": label, "detail": detail, "month": f"{months[start.month - 1]} {start.year}"}


def _window_start(last: date, days: int) -> date:
    return last - timedelta(days=min(days - 1, last.toordinal() - 1))


def context_presets(end: str | None) -> list[dict[str, str]]:
    """Inclusive display links anchored to the currently displayed end date."""
    try:
        last = date.fromisoformat(end or "")
    except ValueError:
        return []
    presets = []
    for days, label in ((30, "30 дней"), (90, "90 дней"), (365, "Год")):
        first = _window_start(last, days)
        presets.append({"label": label, "start": first.isoformat(), "end": last.isoformat()})
    return presets


def _render(request: Request, *, status: int = 200, **context):
    form = context.get("form") or {}
    context.update(zones=zone_choices(), folds=fold_choices(form), zone_keys=dict(zone_choices()))
    context.update(context_heading=context_heading, presets=context_presets(context.get("to_date")))
    response = templates.TemplateResponse(
        request, "context.html", {"page": "context", **context}, status_code=status
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _blank(settings):
    return {"event_date": owner_today(settings).isoformat(), "operation_id": str(uuid4())}


def _identifier(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ContextValidationError("invalid identifier") from exc


def _temporal(form: dict[str, str]) -> TemporalValue:
    start_date = form.get("event_date", "")
    clock = form.get("event_time", "")
    zone = form.get("timezone_name", "") or None
    end_date = form.get("end_date", "")
    end_clock = form.get("end_time", "")
    occurrence = form.get("occurrence", "")
    end_occurrence = form.get("end_occurrence", "")
    if not clock:
        if zone or end_clock or occurrence or end_occurrence:
            raise ContextValidationError("date only must not carry time context")
        return parse_interval(start_date, end_date) if end_date else parse_date_only(start_date)
    if not zone:
        raise ContextValidationError("explicit zone required for changed time")
    start = resolve_timestamp(start_date, clock, zone, occurrence)
    if end_date:
        if not end_clock:
            raise ContextValidationError("complete interval endpoint required")
        end = resolve_timestamp(end_date, end_clock, zone, end_occurrence)
        return parse_interval(start, end, timezone_name=zone)
    if end_clock or end_occurrence:
        raise ContextValidationError("end date required")
    return parse_timestamp(start, timezone_name=zone)


def _form_for(view: ContextRevisionView) -> dict[str, str]:
    value = view.temporal
    form = {"operation_id": str(uuid4())}
    form.update(
        original_text=view.original_text,
        event_date=value.start_local_date.isoformat(),
        expected_revision_id=view.revision_id,
    )
    for prefix, timestamp in (
        ("", value.start_source_timestamp),
        ("end_", value.end_source_timestamp),
    ):
        if timestamp:
            day, clock, offset = source_parts(timestamp)
            form["event_time" if not prefix else "end_time"] = clock
            if value.start_timezone:
                try:
                    choices = occurrences(day, clock, value.start_timezone)
                    if len(choices) == 2:
                        form[prefix + "occurrence"] = next(
                            key
                            for key, candidate in choices
                            if candidate == ("+00:00" if offset == "Z" else offset)
                        )
                except (ContextValidationError, StopIteration):
                    pass  # Unchanged edits retain the authoritative original, never guess.
    if value.end_local_date:
        form["end_date"] = value.end_local_date.isoformat()
    form["timezone_name"] = value.start_timezone or ""
    if value.start_source_timestamp and not value.start_timezone:
        form["legacy_time"] = value.start_source_timestamp
    return form


def _unchanged_time(form: dict[str, str], original: ContextRevisionView) -> bool:
    saved = _form_for(original)
    return all(
        form.get(key, "") == saved.get(key, "")
        for key in (
            "event_date",
            "event_time",
            "end_date",
            "end_time",
            "timezone_name",
            "occurrence",
            "end_occurrence",
        )
    )


def _view(service: ContextService, event_id: str) -> ContextRevisionView | None:
    # The adapter selects one head; the existing v0 projection preserves time/tag provenance.
    head = service.session.get(ContextEventHead, event_id)
    row = service.session.get(ContextEventRevision, head.revision_id) if head else None
    return service._view(row) if row else None


@router.get("/context")
def context_list(request: Request):
    form = _blank(request.app.state.settings)
    today = date.fromisoformat(form["event_date"])
    start = request.query_params.get("from_date", _window_start(today, 30).isoformat())
    end = request.query_params.get("to_date", today.isoformat())
    try:
        from_date = parse_date_only(start).start_local_date
        to_date = parse_date_only(end).start_local_date
        with session_scope(request_engine(request)) as session:
            ensure_read_snapshot(session)
            items = ContextService(session).list(
                from_date=from_date, to_date=to_date, limit=LIST_LIMIT + 1
            )
        return _render(
            request,
            form=form,
            items=items[:LIST_LIMIT],
            has_more=len(items) > LIST_LIMIT,
            from_date=start,
            to_date=end,
        )
    except ContextValidationError:
        return _render(
            request, status=422, form=form, error=ERRORS[422], from_date=start, to_date=end
        )
    except SQLAlchemyError:
        return _render(request, status=503, form=form, error=ERRORS[503])


@router.get("/context/{event_id}")
def context_event(request: Request, event_id: str):
    try:
        event_id = _identifier(event_id)
        with session_scope(request_engine(request)) as session:
            ensure_read_snapshot(session)
            service = ContextService(session)
            current = _view(service, event_id)
            if current is None:
                return _render(request, status=404, error=ERRORS[404])
            history = ()
            has_more = False
            if request.query_params.get("history") == "1":
                rows = session.scalars(
                    select(ContextEventRevision)
                    .where(ContextEventRevision.event_id == event_id)
                    .order_by(ContextEventRevision.revision_number.desc())
                    .limit(LIST_LIMIT + 1)
                )
                views = tuple(service._view(row) for row in rows)
                history, has_more = views[:LIST_LIMIT], len(views) > LIST_LIMIT
        saved = request.query_params.get("saved")
        return _render(
            request,
            current=current,
            form=_form_for(current),
            history=history,
            has_more=has_more,
            saved=saved if saved == current.revision_id else None,
            saved_older=bool(saved and saved != current.revision_id),
        )
    except ContextValidationError:
        return _render(request, status=422, error=ERRORS[422])
    except SQLAlchemyError:
        return _render(request, status=503, error=ERRORS[503])


async def _read_form(request: Request) -> dict[str, str]:
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise ContextValidationError("unsupported form encoding")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_FORM_BYTES:
            raise ContextValidationError("form too large")
        body.extend(chunk)
    try:
        parsed = parse_qs(
            body.decode("utf-8", errors="strict"),
            keep_blank_values=True,
            max_num_fields=len(FORM_FIELDS),
            encoding="utf-8",
            errors="strict",
        )
    except (ValueError, UnicodeError) as exc:
        raise ContextValidationError("invalid form") from exc
    if parsed.keys() - FORM_FIELDS or any(len(values) != 1 for values in parsed.values()):
        raise ContextValidationError("unsupported or duplicate fields")
    form = {key: values[0] for key, values in parsed.items()}
    # The service enforces 4000 code points; retain a bounded invalid text draft for correction.
    if any(len(value) > 100 for key, value in form.items() if key != "original_text"):
        raise ContextValidationError("field too large")
    return form


async def _save(request: Request, event_id: str | None = None):
    form = None
    try:
        form = await _read_form(request)
        operation_id = form.get("operation_id", "")
        with session_scope(request_engine(request)) as session:
            # Serialize optimistic head check + service write, including simultaneous retries.
            session.execute(text("BEGIN IMMEDIATE"))
            service = ContextService(session)
            if event_id:
                event_id = _identifier(event_id)
                existing = session.scalar(
                    select(ContextEventRevision).where(
                        ContextEventRevision.operation_id == operation_id
                    )
                )
                if existing is None:
                    current = _view(service, event_id)
                    if current is None:
                        return _render(request, status=404, error=ERRORS[404], form=form)
                    if current.revision_id != form.get("expected_revision_id"):
                        raise ContextConflictError("stale editor")
                # Bind preservation to the submitted editor revision, even on an old retry.
                expected = session.get(
                    ContextEventRevision, _identifier(form.get("expected_revision_id", ""))
                )
                if expected is None or expected.event_id != event_id:
                    raise ContextConflictError("invalid editor revision")
                temporal = (
                    None if _unchanged_time(form, service._view(expected)) else _temporal(form)
                )
                result = service.revise(
                    event_id,
                    text=form.get("original_text", ""),
                    temporal=temporal,
                    capture_source="dashboard",
                    operation_id=operation_id,
                )
            else:
                result = service.add(
                    text=form.get("original_text", ""),
                    temporal=_temporal(form),
                    capture_source="dashboard",
                    operation_id=operation_id,
                )
        response = RedirectResponse(
            f"/context/{result.event_id}?saved={result.revision_id}", status_code=303
        )
        response.headers["Cache-Control"] = "no-store"
        return response
    except ContextConflictError:
        status = 409
    except ContextValidationError:
        status = 422
    except SQLAlchemyError:
        status = 503
    return _render(
        request, status=status, error=ERRORS[status], form=form, editing_event_id=event_id
    )


@router.post("/context")
async def context_add(request: Request):
    return await _save(request)


@router.post("/context/{event_id}")
async def context_revise(request: Request, event_id: str):
    return await _save(request, event_id)
