"""Synthetic persisted account sleep observations for source and period readers."""

from __future__ import annotations

import json
from datetime import date, timedelta

from healthcheck.garmin.normalization import normalize_garmin_payload
from healthcheck.garmin.persistence import GarminPersistenceRepository
from healthcheck.garmin.storage import ContentAddressedGarminPayloadStore
from healthcheck.google.contracts import (
    FAMILY_GOOGLE_WEARABLES,
)
from test_sleep_pairing import (
    GARMIN_SLEEP_FIXTURE,
    _google_identity,
    _google_payload,
    _persist_google,
)

START = date(2099, 1, 2)
ROLE_VALUES = {"null": None, "invalid": "unknown", "false": False, "true": True}


def _garmin(session, paths, wake=START, *, attributed=False, seconds=28800):
    payload = json.loads(GARMIN_SLEEP_FIXTURE.read_text(encoding="utf-8"))
    payload["fixture_id"] = f"synthetic-account-sleep-{wake}"
    if not attributed:
        payload["device"] = {"attributed": False}
    payload["payload"]["dailySleepDTO"]["calendarDate"] = wake.isoformat()
    payload["payload"]["dailySleepDTO"]["sleepTimeSeconds"] = seconds
    payload["payload"].pop("levels")
    return GarminPersistenceRepository(
        session,
        payload_store=ContentAddressedGarminPayloadStore(paths.root / "garmin-artifacts"),
    ).persist_result(normalize_garmin_payload(payload), payload=json.dumps(payload).encode())


def _google(
    session,
    paths,
    wake=START,
    *,
    name=None,
    main="missing",
    nap="missing",
    family=FAMILY_GOOGLE_WEARABLES,
    source=None,
    minutes="410",
    manual="missing",
):
    payload = _google_payload(name=name or f"synthetic-account-night-{wake}", data_source=False)
    sleep = payload["dataPoints"][0]["sleep"]
    sleep["metadata"].pop("manuallyEdited")
    if manual != "missing":
        sleep["metadata"]["manuallyEdited"] = ROLE_VALUES[manual]
    for key, state in (("main", main), ("nap", nap)):
        sleep["metadata"].pop(key)
        if state != "missing":
            sleep["metadata"][key] = ROLE_VALUES[state]
    sleep["summary"]["minutesAsleep"] = minutes
    interval = sleep["interval"]
    interval["startTime"] = f"{wake - timedelta(days=1)}T22:00:00Z"
    interval["endTime"] = f"{wake}T05:00:00Z"
    interval["civilStartTime"]["date"] = wake.isoformat()
    interval["civilEndTime"]["date"] = wake.isoformat()
    sleep["updateTime"] = f"{wake}T08:04:00Z"
    identity = (
        _google_identity(family=family)
        if source is None
        else _google_identity(source_instance_id=source)
    )
    return _persist_google(session, paths, identity=identity, payload=payload, family=family)
