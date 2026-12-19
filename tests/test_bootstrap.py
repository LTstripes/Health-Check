from __future__ import annotations

import json
from importlib.util import find_spec

import pytest
from fastapi.testclient import TestClient

from healthcheck import cli
from healthcheck.config import Settings
from healthcheck.db.engine import create_sqlite_engine
from healthcheck.logging import configure_logging, log_event
from healthcheck.runtime import prepare_runtime
from healthcheck.web.ui_app import create_ui_app


def test_retired_asgi_entrypoint_is_absent():
    assert find_spec("healthcheck.web.ingest_app") is None


def test_only_ui_settings_remain(monkeypatch):
    monkeypatch.delenv("HEALTHCHECK_UI_PORT", raising=False)
    monkeypatch.setenv("HEALTHCHECK_INGEST_ENABLED", "true")
    monkeypatch.setenv("HEALTHCHECK_INGEST_PORT", "invalid")
    monkeypatch.setenv("HEALTHCHECK_OPENSCALE_INGEST_TOKEN", "synthetic")
    defaults = Settings()
    assert defaults.ui_port == 8120
    assert Settings(ui_port=9120).ui_port == 9120
    assert not any(
        name.startswith(("ingest_", "openscale_")) or name == "trusted_private_lan_http"
        for name in Settings.model_fields
    )


@pytest.mark.parametrize("argv", [
    ["serve", "--app", "ingest"],
    ["--app=ingest", "serve"],
    ["serve", "--host", "127.0.0.1"],
    ["smoke", "--ingest-url", "http://127.0.0.1:8121"],
])
def test_retired_commands_fail_before_any_startup(argv, monkeypatch):
    monkeypatch.setattr(cli, "prepare_runtime", lambda _: pytest.fail("must not prepare"))
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **kw: pytest.fail("must not serve"))
    monkeypatch.setattr(cli, "run_smoke", lambda **kw: pytest.fail("must not probe"))
    with pytest.raises(SystemExit) as result:
        cli.main(argv)
    assert result.value.code == 2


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


def test_ui_health_endpoint_is_non_sensitive(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    ui_app, paths = create_ui_app(settings)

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
