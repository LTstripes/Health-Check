"""Local GET-only routes for archived R05 sleep observations."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from healthcheck.analytics.sleep_agreement_report import SleepAgreementArchive
from healthcheck.db.engine import session_scope
from healthcheck.logging import log_event
from healthcheck.web.common import database_unavailable, request_engine
from healthcheck.web.read_snapshot import ensure_read_snapshot

router = APIRouter()
ARCHIVE_PATH = "/api/agreement/archive"


def _json(payload: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(content=jsonable_encoder(payload), status_code=status_code)


def _archive_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, ValueError):
        return _json({"available": False, "reason": "invalid_snapshot"}, status_code=409)
    if isinstance(exc, SQLAlchemyError) and database_unavailable(exc):
        return _json({"available": False, "reason": "database_unavailable"}, status_code=503)
    log_event("archive_read_error", operation="agreement_archive", status="error")
    return _json({"available": False, "reason": "archive_read_error"}, status_code=500)


@router.get("/api/agreement/report")
def retired_report() -> JSONResponse:
    return _json({"code": "agreement_retired", "archive": ARCHIVE_PATH}, status_code=410)


@router.get(ARCHIVE_PATH)
def agreement_archive(request: Request) -> JSONResponse:
    try:
        with session_scope(request_engine(request)) as session:
            ensure_read_snapshot(session)
            return _json(SleepAgreementArchive(session).index())
    except Exception as exc:
        return _archive_error(exc)


@router.get("/api/agreement/report/{run_id}/nights")
def agreement_report_nights(
    request: Request,
    run_id: str,
    wake_date: date | None = Query(default=None),
    metric_code: str | None = Query(default=None),
) -> JSONResponse:
    try:
        with session_scope(request_engine(request)) as session:
            ensure_read_snapshot(session)
            return _json(
                SleepAgreementArchive(session).night_detail(
                    run_id, wake_date=wake_date, metric_code=metric_code
                )
            )
    except KeyError:
        return _json({"available": False, "reason": "run_not_found"}, status_code=404)
    except Exception as exc:
        return _archive_error(exc)
