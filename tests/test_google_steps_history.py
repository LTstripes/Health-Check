"""Manual Google Steps history. Synthetic profiles, bytes and transports only."""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from healthcheck.db.models import (
    GoogleNormalizationAttempt,
    GooglePayloadObservation,
    GoogleRawPayload,
    GoogleSourceRecord,
    SyncRun,
    SyncStreamState,
)
from healthcheck.google import steps_history as history
from healthcheck.google.auth import STEPS_SCOPE_ORDER, GoogleHttpResponse
from healthcheck.google.contracts import FAMILY_GOOGLE_WEARABLES
from healthcheck.google.replay import replay_google_observations
from healthcheck.google.steps import STEPS_URL, StepsPlan
from healthcheck.google.steps_history_contract import (
    DAY,
    HistoryBatch,
    history_batches,
    normalize_history,
)
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from test_google_steps_acquisition import (
    SECRET,
    Transport,
    granted,
    oauth_response,
    payload,
    response,
    service,
)
from test_statistics_ui import projection_database as projection_database
from test_statistics_ui import statistics_ui as statistics_ui

START = date(2096, 1, 1)


def point(index, count=None):
    return payload(
        str(index) if count is None else count, body_plan=StepsPlan(START + DAY * index)
    )["rollupDataPoints"][0]


def page(*points):
    return {"rollupDataPoints": list(points)}


@pytest.fixture
def invoke(monkeypatch, capsys):
    data = Transport()
    monkeypatch.setattr(history, "GoogleAuthService", lambda *a, **kw: granted())

    def transport(**kwargs):
        assert kwargs == {
            "max_response_bytes": history.MAX_RESPONSE_BYTES,
            "follow_redirects": False,
        }
        return data

    monkeypatch.setattr(history, "UrllibGoogleHttpTransport", transport)

    def run(path, *responses, first=0, days=114, mode="--apply", code=0):
        data.responses.extend(responses)
        calls = len(data.calls)
        start = START + first * DAY
        status = history.main(
            [
                "--start",
                str(start),
                "--end",
                str(start + (days - 1) * DAY),
                "--data-dir",
                str(path),
                mode,
            ]
        )
        out = capsys.readouterr().out
        assert status == code, out
        assert SECRET not in out and str(start) not in out and str(path) not in out
        report = json.loads(out)
        assert report["request_count"] == len(data.calls) - calls <= 2
        return report

    run.data = data
    return run


def test_plan_and_limits(invoke, tmp_path, monkeypatch):
    monkeypatch.setattr(history, "GoogleAuthService", lambda *a, **k: pytest.fail("auth"))
    path = tmp_path / "absent"
    assert invoke(path, mode="--dry-run")["planned_batch_days"] == [90, 24]
    assert invoke(path, days=180, mode="--dry-run")["planned_batch_days"] == [90, 90]
    for days in (0, 181):
        invoke(path, days=days, code=2)
    invoke("relative", code=2)
    assert not path.exists()
    for start in ("20960101", "2096-02-31", "9999-12-31"):
        with pytest.raises(ValueError):
            history_batches(start, "9999-12-30")


def test_two_pages_one_refresh_stats_and_offline_replay(statistics_ui, invoke, monkeypatch):
    session, paths, client = statistics_ui
    auth, _, browser, oauth = service(
        paths.root, scopes=STEPS_SCOPE_ORDER, include_steps=True, response=oauth_response()
    )
    monkeypatch.setattr(history, "GoogleAuthService", lambda *a, **k: auth)
    responses = [
        response(page(*(point(i) for i in reversed(range(lo, hi)))))
        for lo, hi in ((0, 90), (90, 114))
    ]
    report = invoke(paths.root, *responses)
    assert report["committed_days"] == 114 and report["status"] == "observed"
    assert report["coverage"] == report["pagination"] == "unknown"
    assert len(oauth.calls) == 1 and not browser
    calls = invoke.data.calls
    assert len(calls) == 2
    for (method, url, kwargs), lo, hi in zip(calls, (0, 90), (90, 114), strict=True):
        assert (method, url) == ("POST", STEPS_URL)
        assert kwargs["headers"]["Authorization"] == "Bearer synthetic-new"
        assert kwargs["json_body"] == {
            "dataSourceFamily": FAMILY_GOOGLE_WEARABLES,
            "pageSize": hi - lo,
            "windowSizeDays": 1,
            "range": {"start": point(lo)["civilStartTime"], "end": point(hi - 1)["civilEndTime"]},
        }
    assert session.scalar(select(SyncStreamState)) is None
    observations = session.scalars(
        select(GooglePayloadObservation).order_by(GooglePayloadObservation.received_at)
    ).all()
    store = ContentAddressedGooglePayloadStore(paths.root / "artifacts")
    for obs, reply, call in zip(observations, responses, calls, strict=True):
        assert (
            store.read(session.get(history.RawArtifact, obs.raw_artifact_id).relative_storage_path)
            == reply.body
        )
        assert json.loads(obs.diagnostics_json)[0]["request"] == call[2]["json_body"]
        assert session.get(SyncRun, obs.sync_run_id).status == "succeeded"
    for days in (7, 30):
        html = client.get(
            "/statistics",
            params={
                "period": days,
                "end_date": str(START + DAY * 93),
            },
        ).text
        for i in (89, 90):
            row = html.split(f'data-google-steps-date="{START + i * DAY}"', 1)[1].split("</tr>")[0]
            assert f"data-google-steps-value>{i}<" in row
    assert invoke(paths.root, mode="--verify")["status"] == "verified"
    replay = replay_google_observations(
        session, payload_store=store, observation_ids=[o.id for o in observations]
    )
    assert all(o.replayed for o in replay)
    assert [len(o.records) for o in replay] == [90, 24]
    assert session.scalar(select(func.count()).select_from(GoogleNormalizationAttempt)) == 2
    assert session.scalar(select(func.count()).select_from(GoogleSourceRecord)) == 114
    assert len(calls) == 2 and len(oauth.calls) == 1


def test_interrupted_resume_repeat_and_correction(projection_database, invoke):
    session, paths = projection_database
    head = response(page(*(point(i) for i in range(90))))
    tail = response(page(point(90)))
    failed = invoke(paths.root, head, OSError(SECRET), days=91, code=1)
    assert failed["committed_days"] == 90 and failed["reason"] == "transport_failed"
    assert invoke(paths.root, days=91, mode="--verify", code=1)["committed_days"] == 90
    for _ in range(2):
        invoke(paths.root, tail, first=90, days=1)
    invoke(paths.root, response(page(point(90, "0"))), first=90, days=1)
    assert invoke(paths.root, days=91, mode="--verify")["committed_days"] == 91
    assert session.scalar(select(func.count()).select_from(GoogleSourceRecord)) == 91
    assert session.scalar(select(func.count()).select_from(GoogleRawPayload)) == 3
    assert session.scalar(select(func.count()).select_from(GooglePayloadObservation)) == 4


def test_gaps_and_nonvalues_retain_other_dates(projection_database, invoke):
    session, paths = projection_database
    missing, null = point(0), point(2)
    del missing["steps"]
    null["steps"]["countSum"] = None
    first = response(page(missing, null, point(3, "0")))
    second = response(page(point(90, "9007199254740993")))
    report = invoke(paths.root, first, second, days=91, code=1)
    assert report["status"] == "partial"
    assert report["processed_days"] == 91 and report["committed_days"] == 0
    assert report["batches"][0] == {
        "days": 90,
        "status": "partial",
        "value_days": 1,
        "missing_buckets": 87,
        "nonvalue_buckets": 2,
    }
    verified = invoke(paths.root, days=91, mode="--verify", code=1)
    assert verified["status"] == "partial" and verified["batches"] == report["batches"]
    assert session.scalar(select(func.count()).select_from(GoogleSourceRecord)) == 4


@pytest.mark.parametrize(
    "body",
    [
        page(point(0), point(0)),
        page(point(0), point(2)),
        page(point(0), point(1), point(2)),
        page(point(0), dict(point(1), civilEndTime=point(2)["civilEndTime"])),
        page(
            point(0),
            dict(point(1), civilStartTime=dict(point(1)["civilStartTime"], time={"nanos": 1})),
        ),
        page(point(0), point(1, "-1")),
        page(point(0), None),
        dict(page(point(0)), nextPageToken=SECRET),
        dict(page(point(0)), nextPageToken=""),
        b'{"rollupDataPoints":[],"rollupDataPoints":[]}',
        b"{",
    ],
)
def test_invalid_page_has_no_usable_prefix(body):
    context = HistoryBatch(START, START + DAY).context()
    result = normalize_history(response(body).body, context=context)
    assert not result.records and result.status.value == "invalid"


def test_rejected_page_replay_and_context_tampering(projection_database, invoke):
    session, paths = projection_database
    bad = response(page(point(0), point(0)))
    report = invoke(paths.root, bad, code=1)
    assert report["request_count"] == 1 and report["reason"] == "response_invalid"
    verified = invoke(paths.root, mode="--verify", code=1)
    assert verified["status"] == "failed" and verified["reason"] == "response_invalid"
    obs = session.scalar(select(GooglePayloadObservation))
    store = ContentAddressedGooglePayloadStore(paths.root / "artifacts")
    replay = replay_google_observations(
        session,
        payload_store=store,
        observation_ids=[obs.id],
        normalization_contract_version="synthetic-history-replay-v2",
    )
    assert not replay[0].records
    assert session.scalar(select(GoogleSourceRecord)) is None
    obs.diagnostics_json = json.dumps([HistoryBatch(START, START + DAY).context()])
    with pytest.raises(ValueError, match="original projection"):
        replay_google_observations(session, payload_store=store, observation_ids=[obs.id])
    obs.source_contract_version = "offline"
    with pytest.raises(ValueError, match="source contract"):
        replay_google_observations(session, payload_store=store, observation_ids=[obs.id])


def test_verify_fails_when_a_later_batch_replaced_a_day(projection_database, invoke):
    _, paths = projection_database
    invoke(paths.root, response(page(point(0), point(1))), days=2)
    invoke(paths.root, response(page(point(1, "42"))), first=1, days=1)
    verified = invoke(paths.root, mode="--verify", days=2, code=1)
    assert verified["status"] == "failed" and verified["reason"] == "projection_mismatch"
    assert verified["committed_days"] == 0


def test_verify_rejects_tied_latest_receipts(projection_database, invoke, monkeypatch):
    _, paths = projection_database
    instant = datetime(2096, 2, 1, tzinfo=UTC)
    monkeypatch.setattr(history, "datetime", SimpleNamespace(now=lambda tz: instant))
    invoke(paths.root, response(page(point(0))), days=1)
    invoke(paths.root, response(page()), days=1, code=1)
    verified = invoke(paths.root, mode="--verify", days=1, code=1)
    assert verified["status"] == "failed" and verified["reason"] == "ambiguous_batch"
    assert verified["committed_days"] == 0


@pytest.mark.parametrize("code", [302, 401, 403, 429, 500, 503])
def test_no_http_retries(tmp_path, invoke, code):
    report = invoke(tmp_path, GoogleHttpResponse(code, SECRET.encode()), code=1)
    assert report["request_count"] == 1 and report["http_status"] == code


def test_no_grant_no_runtime_or_network(invoke, monkeypatch, tmp_path):
    auth, saved, browser, oauth = service(tmp_path, include_steps=True)
    monkeypatch.setattr(history, "GoogleAuthService", lambda *a, **k: auth)
    path = tmp_path / "absent"
    assert invoke(path, code=1)["reason"] == "steps_grant_required"
    assert not path.exists() and not oauth.calls and not browser and len(saved) == 1
    assert not invoke.data.calls


def test_corrupted_original_fails_verification(projection_database, invoke):
    session, paths = projection_database
    invoke(paths.root, response(page(point(0))), days=1)
    obs = session.scalar(select(GooglePayloadObservation))
    artifact = session.get(history.RawArtifact, obs.raw_artifact_id)
    (paths.root / "artifacts" / artifact.relative_storage_path).write_bytes(
        response(page(point(0, "1"))).body
    )
    assert invoke(paths.root, mode="--verify", days=1, code=1)["committed_days"] == 0
    assert len(invoke.data.calls) == 1


def test_oversize_and_empty_never_succeed(projection_database, invoke):
    session, paths = projection_database
    oversized = response(b"x" * (history.MAX_RESPONSE_BYTES + 1))
    assert invoke(paths.root, oversized, days=1, code=1)["reason"] == "response_limit"
    assert session.scalar(select(GooglePayloadObservation)) is None
    assert invoke(paths.root, response(page()), days=1, code=1)["status"] == "partial"
    assert session.scalar(select(GoogleSourceRecord)) is None
