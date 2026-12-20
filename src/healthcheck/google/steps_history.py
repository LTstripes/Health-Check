"""Manual bounded Steps history acquisition or offline readback. Never scheduled."""

import argparse
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from healthcheck.config import Settings
from healthcheck.db.models import (
    GooglePayloadObservation,
    GooglePayloadStatus,
    GoogleRawPayload,
    RawArtifact,
)
from healthcheck.db.repositories import canonical_json, repositories_for
from healthcheck.external_runtime_lock import ExternalRuntimeOperationLock
from healthcheck.google.auth import GoogleAuthService, GoogleOAuthError, UrllibGoogleHttpTransport
from healthcheck.google.contracts import GOOGLE_PROVIDER_CODE, decode_count_sum_metric
from healthcheck.google.persistence import google_persistence_for
from healthcheck.google.steps import MAX_RESPONSE_BYTES, STEPS_URL, extract_context
from healthcheck.google.steps_history_contract import (
    CONTRACT,
    DAY,
    NORMALIZATION,
    HistoryBatch,
    check_projection,
    history_batches,
    normalize_history,
)
from healthcheck.google.steps_read import _read_saved_steps_days
from healthcheck.google.storage import ContentAddressedGooglePayloadStore
from healthcheck.google.sync import _google_execution_resources
from healthcheck.runtime import resolve_runtime_paths
from healthcheck.web.read_snapshot import ensure_read_snapshot


def _save(resources, batch, body):
    context = batch.context()
    result = normalize_history(body, context=context)
    with resources.factory() as session:
        repos = repositories_for(session)
        provider = repos.providers.get_or_create(
            GOOGLE_PROVIDER_CODE, "Google Health", "health_api"
        )
        run = repos.sync.create_run(provider_id=provider.id, stream_code=CONTRACT)
        outcome = google_persistence_for(session, payload_store=resources.store).persist_result(
            result,
            payload=body,
            received_at=datetime.now(UTC),
            sync_run_id=run.id,
            observation_diagnostics=(context,),
        )
        projected = sum(
            row.observation_id == outcome.observation.id and row.record_status == "ok"
            for row in outcome.records
        )
        ok = result.status is GooglePayloadStatus.OK and projected == batch.days
        repos.sync.finish_run(
            run.id,
            status="succeeded" if ok else "partial",
            received_count=len(result.records),
            accepted_count=projected,
            diagnostic_reason="observed_only_coverage_unknown",
        )
        session.commit()
    return result, projected == len(result.records)


def _record(report, batch, result, current):
    values = sum(decode_count_sum_metric(r.metrics[0]).value is not None for r in result.records)
    status = result.status.value if current else "projection_mismatch"
    report["batches"].append(
        {
            "days": batch.days,
            "status": status,
            "value_days": values,
            "missing_buckets": None if status == "invalid" else batch.days - len(result.records),
            "nonvalue_buckets": len(result.records) - values,
        }
    )
    if status == "ok" and report["committed_days"] == report["processed_days"]:
        report["committed_days"] += batch.days
    report["processed_days"] += batch.days
    if result.status is GooglePayloadStatus.INVALID:
        return "response_invalid"
    return None if current else "projection_mismatch"


def _apply(settings, batches, report):
    auth = GoogleAuthService(settings, include_steps=True)
    token, grant = auth.load_steps_access_token()
    if not token or not grant.ok:
        return "steps_grant_required"
    with ExternalRuntimeOperationLock(resolve_runtime_paths(settings)):
        token, grant = auth.load_steps_access_token(refresh_if_needed=True)
        report["auth_refresh_attempted"] = grant.refresh_attempted
        report["auth_refresh_succeeded"] = grant.refresh_succeeded
        if not token or not grant.ok:
            return "steps_auth_failed"
        http = UrllibGoogleHttpTransport(
            max_response_bytes=MAX_RESPONSE_BYTES, follow_redirects=False
        )
        with _google_execution_resources(settings) as resources:
            for batch in batches:
                report["request_count"] += 1
                try:
                    response = http.request(
                        "POST",
                        STEPS_URL,
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                        json_body=batch.context()["request"],
                        timeout=30.0,
                    )
                except (GoogleOAuthError, OSError, HTTPException):
                    return "transport_failed"
                if response.status != 200:
                    report["http_status"] = response.status
                    return "provider_rejected"
                if not isinstance(response.body, bytes) or len(response.body) > MAX_RESPONSE_BYTES:
                    return "response_limit"
                reason = _record(report, batch, *_save(resources, batch, response.body))
                if reason:
                    return reason
    return None


def _latest_originals(session, batch):
    # Two rows suffice to detect a tie at the latest receipt. Never prefer an
    # older successful acquisition over a rejected or partial response.
    return session.scalars(
        select(GooglePayloadObservation)
        .where(
            GooglePayloadObservation.source_contract_version == CONTRACT,
            GooglePayloadObservation.normalization_contract_version == NORMALIZATION,
            GooglePayloadObservation.diagnostics_json.contains(canonical_json(batch.context())),
        )
        .order_by(GooglePayloadObservation.received_at.desc())
        .limit(2)
    ).all()


def _read_original(session, store, batch, obs):
    context = extract_context(obs.diagnostics_json, HistoryBatch.from_context)
    raw = session.get(GoogleRawPayload, obs.google_raw_payload_id)
    artifact = session.get(RawArtifact, obs.raw_artifact_id)
    if (
        raw is None
        or artifact is None
        or raw.raw_artifact_id != artifact.id
        or raw.google_source_id != obs.google_source_id
        or raw.stream_code != "steps"
        or artifact.byte_size > MAX_RESPONSE_BYTES
    ):
        raise ValueError("history evidence mismatch")
    content = store.read(artifact.relative_storage_path)
    if (
        len(content) != artifact.byte_size
        or not hashlib.sha256(content).hexdigest() == artifact.content_hash == raw.content_hash
    ):
        raise ValueError("history artifact mismatch")
    result = normalize_history(content, context=context)
    run = check_projection(session, obs, result)
    current = run.status == ("succeeded" if result.status is GooglePayloadStatus.OK else "partial")
    if result.records:
        # Same evaluator as Statistics. Include only requested days and require
        # both metric and provenance agreement, even for an explicit zero.
        days = [batch.start + DAY * i for i in range(batch.days)]
        packet = _read_saved_steps_days(session, days=days, source_id=obs.google_source_id)
        cells = {c["calendar_date"]: c for c in packet["cells"]}
        current &= packet["search_complete"]
        for record in result.records:
            cell = cells.get(record.interval.start.local_date)
            count = decode_count_sum_metric(record.metrics[0])
            if (
                not cell
                or cell["state"] != count.state.value
                or cell["value"] != count.value
                or len(cell["evidence"]) != 1
                or cell["evidence"][0]["observation_id"] != obs.id
            ):
                current = False
                break
    return result, current


def _verify(settings, batches, report):
    paths = resolve_runtime_paths(settings)
    store = ContentAddressedGooglePayloadStore(paths.root / "artifacts")
    uri = paths.database.as_uri() + "?mode=ro"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    try:
        with Session(engine) as session:
            ensure_read_snapshot(session)
            for batch in batches:
                latest = _latest_originals(session, batch)
                if not latest:
                    return "batch_not_found"
                if len(latest) == 2 and latest[0].received_at == latest[1].received_at:
                    return "ambiguous_batch"
                original = _read_original(session, store, batch, latest[0])
                reason = _record(report, batch, *original)
                if reason:
                    return reason
    finally:
        engine.dispose()
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True, help="inclusive civil date")
    parser.add_argument("--data-dir", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    for action in ("dry-run", "apply", "verify"):
        mode.add_argument("--" + action, action="store_true")
    args = parser.parse_args(argv)
    report = {
        "contract_version": CONTRACT,
        "coverage": "unknown",
        "pagination": "unknown",
        "request_count": 0,
        "committed_days": 0,
        "processed_days": 0,
        "batches": [],
    }
    try:
        batches = history_batches(args.start, args.end)
        if not args.dry_run and (not args.data_dir or not args.data_dir.is_absolute()):
            raise ValueError("explicit absolute profile required")
    except ValueError:
        print(json.dumps(dict(report, status="invalid_request")))
        return 2
    report["planned_batch_days"] = [b.days for b in batches]
    status = "planned"
    if not args.dry_run:
        try:
            settings = Settings(data_dir=args.data_dir)
            reason = (_apply if args.apply else _verify)(settings, batches, report)
        except (ValueError, RuntimeError, OSError, SQLAlchemyError, sqlite3.Error):
            reason = "operation_failed"
        if reason:
            report["reason"] = reason
            status = "failed"
        elif report["committed_days"] != sum(report["planned_batch_days"]):
            status = "partial"
        else:
            status = "observed" if args.apply else "verified"
    print(json.dumps(dict(report, status=status), sort_keys=True))
    return 0 if status in {"planned", "observed", "verified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
