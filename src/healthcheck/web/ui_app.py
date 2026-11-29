"""Loopback-only UI/read/import application composition."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from healthcheck.app import create_base_app
from healthcheck.config import Settings
from healthcheck.ingestion.photo.errors import PhotoImportError
from healthcheck.ingestion.photo.extractor import ImageMeasurementExtractor
from healthcheck.ingestion.photo.vision import build_photo_extractor
from healthcheck.logging import log_event
from healthcheck.web.activity_detail import router as activity_detail_router
from healthcheck.web.activity_period import router as activity_period_router
from healthcheck.web.agreement import router as agreement_router
from healthcheck.web.analysis_export import router as analysis_export_router
from healthcheck.web.common import wants_html
from healthcheck.web.context import router as context_router
from healthcheck.web.garmin import router as garmin_router
from healthcheck.web.home_auth import HomeAuth, home_guard
from healthcheck.web.imports import router as import_router
from healthcheck.web.labs import router as labs_router
from healthcheck.web.monthly import router as monthly_router
from healthcheck.web.pages import html_http_error, render_error, templates
from healthcheck.web.pages import router as pages_router
from healthcheck.web.period_brief import router as period_brief_router
from healthcheck.web.sleep_settings import router as sleep_settings_router
from healthcheck.web.source_freshness import router as source_freshness_router
from healthcheck.web.statistics import router as statistics_router
from healthcheck.web.trip_passport import router as trip_passport_router
from healthcheck.web.ui_guard import ui_guard_middleware
from healthcheck.web.weekly_preview import weekly_preview_presentation
from healthcheck.web.weight import router as weight_router
from healthcheck.weekly_digest import WeeklyDigestConfig

WEB_DIR = Path(__file__).resolve().parent
templates.env.globals["weekly_preview_presentation"] = weekly_preview_presentation


def create_ui_app(
    settings: Settings | None = None,
    *,
    photo_extractor: ImageMeasurementExtractor | None = None,
    weekly_digest: WeeklyDigestConfig | None = None,
    profile_kind: str | None = None,
) -> tuple[FastAPI, object]:
    resolved = settings or Settings()
    home_auth = HomeAuth.configure(resolved) if resolved.ui_mode == "home-server" else None
    app, paths = create_base_app(
        resolved,
        service="home-server-ui" if home_auth is not None else "loopback-ui",
        title="Health-Check local runtime",
    )
    app.state.home_auth = home_auth
    if weekly_digest is not None:
        from datetime import date

        from healthcheck.chat_evidence import PROFILE_KINDS

        weekly_digest.request(date(2099, 1, 4))
        if profile_kind not in PROFILE_KINDS:
            raise ValueError("explicit_profile_classification_required")
    app.state.weekly_digest = weekly_digest
    app.state.weekly_profile_kind = profile_kind
    app.state.photo_extractor = (
        photo_extractor if photo_extractor is not None else build_photo_extractor(resolved)
    )
    app.include_router(import_router)
    app.include_router(labs_router)
    app.include_router(weight_router)
    app.include_router(garmin_router)
    app.include_router(activity_detail_router)
    app.include_router(activity_period_router)
    app.include_router(agreement_router)
    app.include_router(period_brief_router)
    app.include_router(monthly_router)
    app.include_router(analysis_export_router)
    app.include_router(source_freshness_router)
    app.include_router(context_router)
    app.include_router(trip_passport_router)
    app.include_router(statistics_router)
    app.include_router(pages_router)
    app.include_router(sleep_settings_router)
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    app.middleware("http")(home_guard if home_auth is not None else ui_guard_middleware)

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "favicon.ico", media_type="image/vnd.microsoft.icon"
        )

    @app.exception_handler(PhotoImportError)
    async def photo_import_error_handler(request: Request, exc: PhotoImportError) -> JSONResponse:
        log_event("photo_import_error", operation="photo_import", status="error", reason=exc.code)
        if wants_html(request):
            return render_error(
                request, code=exc.code, message=exc.message, status_code=exc.status_code
            )
        return JSONResponse(
            status_code=exc.status_code, content={"code": exc.code, "message": exc.message}
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, _exc: RequestValidationError):
        log_event("invalid_request", operation="request", status="error", reason="invalid_request")
        if wants_html(request):
            return render_error(
                request,
                code="invalid_request",
                message="request could not be parsed",
                status_code=422,
            )
        return JSONResponse(
            status_code=422,
            content={"code": "invalid_request", "message": "request could not be parsed"},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        if (
            request.url.path == "/api/source-freshness"
            and exc.status_code == 503
            and exc.detail == "database_unavailable"
        ):
            return JSONResponse(status_code=503, content={"code": "database_unavailable"})
        html = html_http_error(request, exc.status_code, str(exc.detail))
        if html is not None:
            return html
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": "http_error", "message": "request failed"},
        )

    @app.exception_handler(SQLAlchemyError)
    async def sqlalchemy_error_handler(_request: Request, _exc: SQLAlchemyError) -> JSONResponse:
        log_event(
            "persistence_error",
            operation="photo_import",
            status="error",
            reason="persistence_error",
        )
        return JSONResponse(
            status_code=500,
            content={"code": "persistence_error", "message": "request failed"},
        )

    @app.exception_handler(Exception)
    async def unsanitized_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        if isinstance(
            exc, (PhotoImportError, RequestValidationError, StarletteHTTPException, SQLAlchemyError)
        ):
            raise exc
        log_event(
            "unhandled_error",
            operation="request",
            status="error",
            reason=type(exc).__name__,
        )
        return JSONResponse(
            status_code=500, content={"code": "internal_error", "message": "request failed"}
        )

    return app, paths


def __getattr__(name: str):
    # Preserve the ASGI :app entrypoint without constructing an app on CLI import.
    if name == "app":
        return create_ui_app()[0]
    raise AttributeError(name)
