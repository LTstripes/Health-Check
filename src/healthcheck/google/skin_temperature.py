"""Google daily sleep temperature. Keep raw LIST pages, project only at read time."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from healthcheck.db.models import GoogleSource, IngestBatch, IngestEvent, RawArtifact, SyncRun
from healthcheck.db.repositories import repositories_for
from healthcheck.google.contracts import GOOGLE_PROVIDER_CODE, GoogleSourceIdentity
from healthcheck.google.persistence import GoogleSourceRepository
from healthcheck.google.storage import ContentAddressedGooglePayloadStore

STREAM = "daily_sleep_temperature_derivations"
RUN = "google:refresh:daily_sleep_temperature_derivations:list:any"
CONTRACT = "google-skin-temperature-v1"
FIELD = "dailySleepTemperatureDerivations"
MAX_PAGE_BYTES = 256 * 1024
MAX_PAGES_READ = 512
MAX_BYTES_READ = 8 * 1024 * 1024


@dataclass(frozen=True)
class SkinTemperature:
    day: date | None = None
    delta: str | None = None
    unavailable: bool = False


def _unique_fields(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError("duplicate temperature field")
    return result


def page(body: bytes, start: date, stop: date) -> tuple[list[dict], str | None]:
    if len(body) > MAX_PAGE_BYTES:
        raise ValueError("temperature page too large")
    payload = json.loads(body, object_pairs_hook=_unique_fields)
    if not isinstance(payload, dict) or "error" in payload:
        raise ValueError("invalid temperature response")
    points = payload.get("dataPoints", [])
    token = payload.get("nextPageToken", "")
    if not isinstance(points, list) or len(points) > 25 or not isinstance(token, str):
        raise ValueError("invalid temperature envelope")
    for point in points:
        data = point.get(FIELD) if isinstance(point, dict) else None
        raw = data.get("date") if isinstance(data, dict) else None
        if not isinstance(raw, dict) or any(
            type(raw.get(k)) is not int for k in ("year", "month", "day")
        ):
            raise ValueError("missing temperature date")
        if not start <= _day(point) < stop:
            raise ValueError("temperature date outside request")
    return points, token.strip() or None


def _day(point: dict) -> date:
    raw = point[FIELD]["date"]
    return date(raw["year"], raw["month"], raw["day"])


def save_pages(
    session: Session,
    store: ContentAddressedGooglePayloadStore,
    identity: GoogleSourceIdentity,
    run_id: str,
    bodies: list[bytes],
    *,
    complete: bool,
) -> None:
    repos = repositories_for(session)
    source = GoogleSourceRepository(session).get_or_create(identity)
    status = "committed" if complete else "failed"
    batch = repos.ingest_batches.create(
        acquisition_source_id=source.acquisition_source_id,
        batch_kind="provider_sync",
        parser_name=STREAM,
        parser_version=CONTRACT,
        status=status,
    )
    for index, body in enumerate(bodies):
        stored = store.put(body)
        artifact = repos.raw_artifacts.get_or_create(
            content_hash=stored.content_hash,
            kind="google_payload",
            media_type="application/json",
            byte_size=stored.byte_size,
            relative_storage_path=stored.relative_storage_path,
        )
        repos.ingest_events.get_or_create(
            ingest_batch_id=batch.id,
            acquisition_source_id=source.acquisition_source_id,
            raw_artifact_id=artifact.id,
            provider_stream=STREAM,
            external_record_id=run_id,
            semantic_fingerprint=_receipt(run_id, source.id, index, stored.content_hash),
            status=status,
        )
    repos.ingest_batches.update(
        batch.id,
        received_count=len(bodies),
        committed_count=len(bodies) if complete else 0,
        failed_count=0 if complete else len(bodies),
        completed=True,
    )


def _receipt(run_id: str, source_id: str, index: int, digest: str) -> str:
    key = f"{CONTRACT}:{run_id}:{source_id}:{index}:{digest}"
    return f"{index:02d}:" + hashlib.sha256(key.encode()).hexdigest()


def _sample(point: dict) -> tuple[str, Decimal, Decimal] | None:
    data = point[FIELD]
    values = [data.get(k) for k in ("nightlyTemperatureCelsius", "baselineTemperatureCelsius")]
    if any(type(v) not in (float, int) or not math.isfinite(v) for v in values):
        return None
    provenance = json.dumps(point.get("dataSource"), sort_keys=True)
    return provenance, Decimal(str(values[0])), Decimal(str(values[1]))


def read_temperature(session: Session, root: Path, start: date, end: date) -> SkinTemperature:
    """Resolve only complete acquisitions. Equal-time disagreement has no winner."""
    store = ContentAddressedGooglePayloadStore(root / "artifacts")
    statement = (
        select(SyncRun, IngestBatch, IngestEvent, RawArtifact, GoogleSource.id)
        .select_from(IngestEvent)
        .join(IngestBatch, IngestBatch.id == IngestEvent.ingest_batch_id)
        .join(SyncRun, SyncRun.id == IngestEvent.external_record_id)
        .join(RawArtifact, RawArtifact.id == IngestEvent.raw_artifact_id)
        .join(GoogleSource, GoogleSource.acquisition_source_id == IngestEvent.acquisition_source_id)
        .where(
            IngestEvent.provider_stream == STREAM,
            IngestEvent.status == "committed",
            IngestBatch.parser_name == STREAM,
            IngestBatch.parser_version == CONTRACT,
            IngestBatch.acquisition_source_id == IngestEvent.acquisition_source_id,
            IngestBatch.status == "committed",
            GoogleSource.provider_id == SyncRun.provider_id,
            GoogleSource.provider_code == GOOGLE_PROVIDER_CODE,
            GoogleSource.source_instance_id == "unattributed",
            SyncRun.stream_code == RUN,
            SyncRun.status == "succeeded",
            SyncRun.requested_end > datetime.combine(start, datetime.min.time()),
            SyncRun.requested_start <= datetime.combine(end, datetime.min.time()),
        )
        .order_by(
            SyncRun.requested_end.desc(),
            SyncRun.started_at.desc(),
            SyncRun.id,
            IngestEvent.semantic_fingerprint,
        )
        .limit(MAX_PAGES_READ + 1)
    )
    latest = None
    samples = set()
    remaining = MAX_BYTES_READ
    previous_run = None
    next_page = 0
    pages = 0
    try:
        for count, (run, batch, event, artifact, source_id) in enumerate(
            session.execute(statement)
        ):
            if run.id != previous_run:
                if next_page != pages:
                    return SkinTemperature(unavailable=True)
                if latest and run.requested_end.date() <= latest[0]:
                    break
                previous_run, next_page, pages = run.id, 0, batch.committed_count
            remaining -= artifact.byte_size
            if count >= MAX_PAGES_READ or remaining < 0 or artifact.byte_size > MAX_PAGE_BYTES:
                return SkinTemperature(unavailable=True)
            digest = artifact.content_hash
            if artifact.relative_storage_path != f"google/payloads/{digest[:2]}/{digest}.json":
                return SkinTemperature(unavailable=True)
            body = store.read(artifact.relative_storage_path, max_bytes=artifact.byte_size)
            if len(body) != artifact.byte_size or hashlib.sha256(body).hexdigest() != digest:
                return SkinTemperature(unavailable=True)
            if event.semantic_fingerprint != _receipt(run.id, source_id, next_page, digest):
                return SkinTemperature(unavailable=True)
            points, token = page(body, run.requested_start.date(), run.requested_end.date())
            next_page += 1
            if bool(token) != (next_page != pages):
                return SkinTemperature(unavailable=True)
            for point in points:
                day = _day(point)
                if not start <= day <= end:
                    continue
                key = day, run.started_at
                if latest is None or key > latest:
                    latest = key
                    samples.clear()
                if key == latest:
                    samples.add(_sample(point))
    except (ValueError, OSError, OverflowError, RecursionError):
        return SkinTemperature(unavailable=True)
    if next_page != pages:
        return SkinTemperature(unavailable=True)
    if latest is None:
        return SkinTemperature()
    if len(samples) != 1 or None in samples:
        return SkinTemperature(day=latest[0])
    _, nightly, baseline = samples.pop()
    delta = nightly - baseline
    if delta.adjusted() > 6:
        return SkinTemperature(day=latest[0])
    rounded = delta.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = f"{rounded:+.2f}".replace(".", ",") if delta else "0,00"
    if delta and not rounded:
        text = "от 0 до +0,01" if delta > 0 else "от -0,01 до 0"
    return SkinTemperature(latest[0], text)
