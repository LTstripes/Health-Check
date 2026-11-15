from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from healthcheck.config import Settings
from healthcheck.db.engine import create_sqlite_engine
from healthcheck.logging import configure_logging, log_event
from healthcheck.runtime import prepare_runtime
from healthcheck.web.ingest_app import create_ingest_app
from healthcheck.web.ui_app import create_ui_app


def test_default_and_explicit_listener_ports(monkeypatch):
    monkeypatch.delenv("HEALTHCHECK_UI_PORT", raising=False)
    monkeypatch.delenv("HEALTHCHECK_INGEST_PORT", raising=False)

    defaults = Settings()
    assert defaults.ui_port == 8120
    assert defaults.ingest_port == 8121

    overrides = Settings(ui_port=9120, ingest_port=9121)
    assert overrides.ui_port == 9120
    assert overrides.ingest_port == 9121


def test_runtime_override_creates_external_layout(tmp_path, monkeypatch):
    runtime = tmp_path / "Health-Check"
    monkeypatch.setenv("HEALTHCHECK_DATA_DIR", str(runtime))

    paths = prepare_runtime(Settings())

    assert paths.root == runtime.resolve()
    assert paths.config.is_file()
    assert paths.photos.is_dir()
    assert paths.payloads.is_dir()
    assert paths.logs.is_dir()
    assert not (tmp_path / "healthcheck.db").exists()


def test_listener_health_endpoints_are_non_sensitive(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    ui_app, paths = create_ui_app(settings)
    ingest_app, _ = create_ingest_app(settings)

    with TestClient(
        ui_app, base_url="http://127.0.0.1:8120", headers={"Origin": "http://127.0.0.1:8120"}
    ) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "service": "loopback-ui"}
        assert not paths.database.exists()
        entry = client.get("/", follow_redirects=False)
        assert entry.status_code == 307 and entry.headers["location"] == "/brief"
        legacy = client.get("/?view=history", follow_redirects=False)
        assert legacy.status_code == 307
        assert legacy.headers["location"] == "/weight?view=history"
        assert not paths.database.exists()

        # The Weight shell tolerates an unmigrated store; Overview reports its
        # existing storage error instead of fabricating an empty period.
        weight = client.get("/weight")
        assert weight.status_code == 200
        assert weight.context["payload"]["unavailable_reason"] == "database_unavailable"
        assert weight.context["payload"]["current"]["value_kg"] is None
        overview = client.get("/brief")
        assert overview.status_code == 503
        assert overview.context["code"] == "database_unavailable"
        assert overview.context["message"] == "Локальное хранилище данных не готово."
        assert 'role="alert"' in overview.text
        for page in (weight, overview):
            assert str(paths.root) not in page.text
            assert "no such table" not in page.text
            assert "SELECT " not in page.text
        assert client.get("/healthz").json() == {"status": "ok", "service": "loopback-ui"}

    with TestClient(ingest_app) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "service": "ingest"}
        assert client.get("/api/ingest/openscale").status_code == 405


def test_ingest_app_exposes_only_liveness_and_openscale_ingest(tmp_path):
    app, _ = create_ingest_app(Settings(data_dir=tmp_path / "runtime"))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/ingest/openscale").status_code == 405
        assert client.post("/api/ingest/openscale", content=b"{}").status_code in {401, 503}


@pytest.mark.parametrize(
    ("app_factory", "route", "method", "expected_status"),
    [
        (create_ingest_app, route, method, 404)
        for route in (
            "/",
            "/imports",
            "/imports/demo",
            "/api/imports",
            "/api/imports/photos",
            "/api/weight/series",
            "/api/weight/summary",
            "/api/artifacts/demo",
            "/static/dashboard.js",
            "/static/dashboard.css",
            "/favicon.ico",
            "/static/favicon-16x16.png",
            "/static/favicon-32x32.png",
            "/settings",
        )
        for method in ("GET", "POST")
    ]
    + [(create_ui_app, "/api/ingest/openscale", "POST", 404)],
)
def test_listener_route_deny_matrix(tmp_path, app_factory, route, method, expected_status):
    app, _ = app_factory(Settings(data_dir=tmp_path / "runtime"))
    with TestClient(app, base_url="http://127.0.0.1:8120") as client:
        content = b"{}" if route == "/api/ingest/openscale" else None
        assert client.request(method, route, content=content).status_code == expected_status


def test_sqlite_bootstrap_enables_wal_and_foreign_keys(tmp_path):
    paths = prepare_runtime(Settings(data_dir=tmp_path / "runtime"))
    engine = create_sqlite_engine(paths)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    engine.dispose()
    assert paths.database.is_file()


def test_structured_log_drops_arbitrary_health_and_secret_fields(tmp_path):
    paths = prepare_runtime(Settings(data_dir=tmp_path / "runtime"))
    log_path = configure_logging(paths.logs)
    log_event("synthetic_request", token="secret-token", measurement="72.4", status="ok")

    record = json.loads(log_path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert record == {
        "event": "synthetic_request",
        "level": "INFO",
        "status": "ok",
        "timestamp": record["timestamp"],
    }
    assert "secret-token" not in log_path.read_text(encoding="utf-8")
    assert "72.4" not in log_path.read_text(encoding="utf-8")


def test_no_database_is_created_by_health_only(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    app, _ = create_ui_app(settings)
    with TestClient(
        app, base_url="http://127.0.0.1:8120", headers={"Origin": "http://127.0.0.1:8120"}
    ) as client:
        assert client.get("/healthz").status_code == 200
    assert not (tmp_path / "runtime" / "healthcheck.db").exists()


def test_public_and_unspecified_ingest_binds_fail_closed():
    with pytest.raises(ValidationError):
        Settings(ingest_host="0.0.0.0")
    with pytest.raises(ValidationError):
        Settings(ingest_host="8.8.8.8")
    with pytest.raises(ValidationError):
        Settings(ingest_host="192.168.1.10")


def test_private_lan_bind_requires_trusted_opt_in():
    settings = Settings(
        ingest_host="192.168.1.10",
        trusted_private_lan_http=True,
    )
    warning = settings.ingest_binding_warning()
    assert warning is not None
    assert "plain private-LAN HTTP" in warning
