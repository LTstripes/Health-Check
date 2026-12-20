"""Invented Google LIST pages only, including real refresh and Overview paths."""

import io
import json
from datetime import date
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from healthcheck import cli, owner_refresh
from healthcheck.config import Settings
from healthcheck.db.models import IngestEvent, RawArtifact, SyncStreamState
from healthcheck.google import auth
from healthcheck.google.auth import SCOPE_METRICS, UrllibGoogleHttpTransport
from healthcheck.google.skin_temperature import (
    FIELD,
    MAX_PAGE_BYTES,
    STREAM,
    page,
    read_temperature,
)
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.google.sync import GoogleSyncStatus, run_google_refresh
from healthcheck.profile_backup import create_backup, restore_profile, verify_backup
from healthcheck.web.ui_app import create_ui_app
from test_google_sync_backfill import FakeGoogleHealthTransport, _auth_result, _session
from test_owner_refresh import (
    _established_settings,
    _google_attempt,
    _google_report,
    _patch_providers,
)

TYPE = "daily-sleep-temperature-derivations"
START = date(2025, 2, 1)
END = date(2025, 2, 7)


def _point(day=7, night=34.07, base=33.95):
    return {
        "dataSource": {"recordingMethod": "DERIVED", "device": {"displayName": "Example"}},
        FIELD: {
            "date": {"year": 2025, "month": 2, "day": day},
            "nightlyTemperatureCelsius": night,
            "baselineTemperatureCelsius": base,
            "relativeNightlyStddev30dCelsius": 0.43,
        },
    }


def _fetch(settings, client, **kwargs):
    return run_google_refresh(
        settings,
        start=START,
        end=END,
        streams=[STREAM],
        transport=client,
        auth_result=_auth_result(),
        access_token="synthetic",
        **kwargs,
    )


def _read(settings, start=START, end=END):
    engine, factory = _session(settings)
    try:
        with factory() as session:
            return read_temperature(session, settings.data_dir, start, end)
    finally:
        engine.dispose()


def test_cli_week_only_with_originals_backup_and_card(monkeypatch, tmp_path, capsys):
    settings = Settings(data_dir=tmp_path / "source")
    client = FakeGoogleHealthTransport()
    client.queue(TYPE, {"dataPoints": [_point(1, 32.8, 33)], "nextPageToken": "next"})
    body = json.dumps({"dataPoints": [_point(), _point()]}, indent=2).encode()
    client.queue_raw(TYPE, body, page_token="next")
    service = SimpleNamespace(
        transport=client,
        token_health=_auth_result,
        load_access_token=lambda **kw: ("synthetic", _auth_result()),
        _read_tokens=lambda: SimpleNamespace(granted_scopes=lambda: frozenset({SCOPE_METRICS})),
    )

    monkeypatch.setattr(cli, "GoogleAuthService", lambda settings: service)
    assert (
        cli.main(
            [
                "google-refresh",
                "--data-dir",
                str(settings.data_dir),
                "--stream",
                STREAM,
                "--start",
                START.isoformat(),
                "--end",
                END.isoformat(),
            ]
        )
        == 0
    )
    result = capsys.readouterr().out
    assert "34.07" not in result and "Example" not in result and "next" not in result
    assert len(client.calls) == 2
    for i, call in enumerate(client.calls):
        assert (
            call["method"] == "GET" and call["path"] == f"/v4/users/me/dataTypes/{TYPE}/dataPoints"
        )
        assert parse_qs(urlparse(call["url"]).query) == {
            "filter": [f'{STREAM}.date >= "2025-02-01" AND {STREAM}.date < "2025-02-08"'],
            "pageSize": ["25"],
            **({"pageToken": ["next"]} if i else {}),
        }
    engine, factory = _session(settings)
    try:
        with factory() as session:
            assert not session.scalar(select(SyncStreamState))
            assert len(list(session.scalars(select(IngestEvent)))) == 2
            assert body in [
                (settings.data_dir / "artifacts" / a.relative_storage_path).read_bytes()
                for a in session.scalars(select(RawArtifact))
            ]
    finally:
        engine.dispose()
    assert _read(settings, START, START).delta == "-0,20"
    assert _read(settings, date(2025, 2, 2), date(2025, 2, 6)).day is None
    archive = tmp_path / "test.zip"
    create_backup(settings.data_dir, archive)
    verify_backup(archive)
    restored = tmp_path / "restored"
    restore_profile(archive, restored)
    app, _ = create_ui_app(Settings(data_dir=restored))
    with TestClient(app, base_url="http://127.0.0.1:8120") as web:
        html = web.get("/brief?start_date=2025-02-01&end_date=2025-02-07").text
        assert "data-skin-temperature" in html and 'datetime="2025-02-07"' in html
        assert "+0,12 °C" in html and "Google Health" in html
        assert "34,07" not in html and "0,43" not in html
        assert "За выбранный период нет доступных данных" not in html
    for path in (restored / "artifacts/google").rglob("*.json"):
        if path.read_bytes() == body:
            path.write_bytes(body.replace(b"34.07", b"32.01"))
    assert _read(Settings(data_dir=restored)).unavailable


def test_corrections_conflicts_and_incomplete_acquisition(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    client = FakeGoogleHealthTransport()
    for points, expected in [
        ([_point(), _point()], "+0,12"),
        ([_point(), _point(night=34.00)], None),
        ([_point(night=None), _point(base=None)], None),
        ([_point(night=True)], None),
        ([_point(night=33.95)], "0,00"),
        ([_point(night=33.8)], "-0,15"),
        ([], "-0,15"),
    ]:
        client.queue(TYPE, {"dataPoints": points})
        assert _fetch(settings, client).status == GoogleSyncStatus.SUCCEEDED
        assert _read(settings).delta == expected
    client.queue(TYPE, {"dataPoints": [_point()], "nextPageToken": "more"})
    client.queue(TYPE, 400, page_token="more")
    assert _fetch(settings, client).status == GoogleSyncStatus.FAILED
    assert _read(settings).delta == "-0,15"


@pytest.mark.parametrize("day", [None, True, 1.5, "1", 0, 8, 31])
def test_strict_civil_day_and_exclusive_upper_bound(day):
    with pytest.raises(ValueError):
        page(json.dumps({"dataPoints": [_point(day)]}).encode(), START, date(2025, 2, 8))


def test_no_consent_or_unsupported_requests(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    client = FakeGoogleHealthTransport()
    assert _fetch(settings, client, granted_scopes=frozenset()).attempts[0].status == (
        GoogleSyncStatus.SCOPE_REQUIRED
    )
    for kwargs in ({"query_mode": "reconcile"}, {"data_source_family": "google-wearables"}):
        with pytest.raises(ValueError):
            _fetch(settings, client, **kwargs)
    assert not client.calls


@pytest.mark.parametrize("mode", ["default", "with_hr", "without_hr", "subset"])
def test_routine_refresh_isolates_temperature_failure(monkeypatch, tmp_path, mode):
    calls = []

    def fake_google(settings, **kwargs):
        calls.append(kwargs["streams"])
        if calls[-1] == [STREAM]:
            raise OSError
        return _google_report(
            _google_attempt(
                calls[-1][0], GoogleSyncStatus.SUCCEEDED, page_count=1, request_count=1
            ),
            status=GoogleSyncStatus.SUCCEEDED,
            request_count=1,
        )

    _patch_providers(monkeypatch, owner_refresh, google_fn=fake_google)
    from scripts.stable_release.consumers import STREAMS

    monkeypatch.setattr(
        owner_refresh,
        "_run_steps_catchup",
        lambda *a, **k: {
            "status": "succeeded",
            "request_count": 1,
        },
    )
    options = {}
    if mode != "default":
        streams = list(STREAMS) + (["heart_rate"] if mode == "with_hr" else [])
        options = dict(
            streams=streams if mode != "subset" else ["sleep"],
            trailing_window_days=7,
            include_google_steps=True,
            google_steps_catchup=True,
        )
    report = owner_refresh.run_owner_refresh(_established_settings(tmp_path), **options)
    assert report.status.value == "succeeded"
    if mode == "subset":
        assert [STREAM] not in calls and report.google_temperature is None
    else:
        assert calls[-1] == [STREAM] and calls.count([STREAM]) == 1
        assert report.google_temperature == "failed"


@pytest.mark.parametrize("configured", [None, MAX_PAGE_BYTES * 2, 1024])
def test_temperature_caps_only_its_get_and_discards_overflow(tmp_path, monkeypatch, configured):
    settings = Settings(data_dir=tmp_path / "runtime")
    client = UrllibGoogleHttpTransport(max_response_bytes=configured)
    limit = min(configured or MAX_PAGE_BYTES, MAX_PAGE_BYTES)
    reads = []

    class Body(io.BytesIO):
        headers = {}

        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    first = json.dumps({"dataPoints": [_point()], "nextPageToken": "more"}).encode()
    # Even a syntactically valid JSON prefix is not a complete original.
    bodies = iter([first, b"{}".ljust(limit + 10), b"{}"])
    monkeypatch.setattr(auth, "urlopen", lambda *a, **k: Body(next(bodies)))
    report = _fetch(settings, client)
    assert report.status == GoogleSyncStatus.FAILED
    assert report.attempts[0].error.error_code == "response_limit"
    assert _read(settings).day is None
    assert [p.read_bytes() for p in (settings.data_dir / "artifacts").rglob("*.json")] == [first]
    client.request("GET", "https://synthetic.invalid/")
    assert reads == [limit + 1, limit + 1, -1 if configured is None else configured + 1]


def test_temperature_rejects_oversized_injected_response_and_negative_read(tmp_path):
    settings = Settings(data_dir=tmp_path / "runtime")
    client = FakeGoogleHealthTransport()
    client.queue_raw(TYPE, b"{}".ljust(MAX_PAGE_BYTES + 1))
    assert _fetch(settings, client).status == GoogleSyncStatus.FAILED
    assert not list((settings.data_dir / "artifacts").rglob("*.json"))
    store = ContentAddressedGooglePayloadStore(tmp_path)
    with pytest.raises(ValueError, match="nonnegative"):
        store.read("missing.json", max_bytes=-1)
