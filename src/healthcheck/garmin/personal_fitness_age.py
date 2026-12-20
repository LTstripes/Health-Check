"""Refresh the last Garmin Personal Fitness Age shown on /brief."""

import hashlib
import json
import re
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from healthcheck.config import Settings
from healthcheck.external_runtime_lock import ExternalRuntimeOperationLock
from healthcheck.garmin import personal_api as api
from healthcheck.garmin.auth import validate_external_tokenstore
from healthcheck.garmin.completed_steps_read import DISPLAY_ZONE
from healthcheck.garmin.observed_steps import _reject_constant, _unique_object
from healthcheck.garmin.personal_api import PersonalError
from healthcheck.garmin.personal_steps import _Parser
from healthcheck.runtime import RuntimePaths, resolve_runtime_paths

SOURCE = "garmin-personal-fitness-age-v1"
CACHE = "garmin/personal_fitness_age.json"
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?", re.ASCII)


@dataclass(frozen=True)
class FitnessAge:
    years: float
    last_updated: str

    @property
    def wall_time(self) -> datetime:
        return datetime.fromisoformat(self.last_updated)


def _today() -> date:
    return datetime.now(ZoneInfo(DISPLAY_ZONE)).date()


def _decode(raw: bytes):
    return json.loads(
        raw.decode(), object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )


def _estimate(row: dict, as_of: date) -> FitnessAge:
    years, stamp = row.get("fitnessAge"), row.get("lastUpdated")
    if (type(years) not in (int, float) or not 0 < years < 2**31
            or not isinstance(stamp, str) or not STAMP.fullmatch(stamp)):
        raise ValueError
    age = FitnessAge(years, stamp)
    if not 0 <= (as_of - age.wall_time.date()).days < 28:
        raise ValueError
    return age


def _latest(raw: bytes, as_of: date) -> FitnessAge:
    """Validate the whole reply. A bad row may be newer than any usable one."""
    try:
        rows = _decode(raw)
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list) or not rows:
            raise ValueError
        estimates = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("invalidReason") is not None:
                raise ValueError
            components = row.get("components")
            if not isinstance(components, dict) or not components:
                raise ValueError
            for component in components.values():
                if (not isinstance(component, dict) or component.get("stale") is not False
                        or component.get("staleInputs") not in (None, [])):
                    raise ValueError
            estimate = _estimate(row, as_of)
            if estimates.setdefault(estimate.wall_time, estimate).years != estimate.years:
                raise PersonalError("fitness_age", "conflict")
        return estimates[max(estimates)]
    except (ValueError, RecursionError):
        raise PersonalError("fitness_age", "invalid_response") from None


def _binding(profile: Path) -> str:
    # Hash only the protected envelope. Rendering the dashboard never decrypts the key.
    try:
        path = api._key_path(profile)
        if path != profile / "garmin/auth/personal_key.json":
            raise ValueError
        with path.open("rb") as handle:
            envelope = handle.read(65537)
        if not 0 < len(envelope) <= 65536:
            raise ValueError
        return hashlib.sha256(envelope).hexdigest()
    except FileNotFoundError:
        raise PersonalError("key", "not_configured") from None
    except (OSError, ValueError):
        raise PersonalError("key", "protected_key_unavailable") from None


def _cached(profile: Path, today: date) -> tuple[str, FitnessAge] | None:
    path = profile / CACHE
    try:
        if validate_external_tokenstore(path) != path:
            raise ValueError
        with path.open("rb") as handle:
            raw = handle.read(1025)
        if len(raw) > 1024:
            raise ValueError
        row = _decode(raw)
        fields = {"source", "as_of", "key_envelope_sha256", "fitnessAge", "lastUpdated"}
        if not isinstance(row, dict) or set(row) != fields or row["source"] != SOURCE:
            raise ValueError
        digest = row["key_envelope_sha256"]
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
        as_of = date.fromisoformat(row["as_of"])
        if as_of.isoformat() != row["as_of"] or as_of > today:
            raise ValueError
        return digest, _estimate(row, as_of)
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, RecursionError):
        raise PersonalError("cache", "invalid_snapshot") from None


def read_fitness_age(profile: Path) -> FitnessAge | None:
    """A separate last-known value, never evidence for the selected period or Connect source."""
    try:
        saved = _cached(profile, _today())
        if saved and saved[0] == _binding(profile):
            return saved[1]
    except (OSError, PersonalError):
        pass
    return None


def _check_binding(profile: Path, digest: str) -> None:
    if _binding(profile) != digest:
        raise PersonalError("key", "changed")


def refresh(paths: RuntimePaths) -> str:
    return _refresh(
        paths.root, _today(), ExternalRuntimeOperationLock(paths, allow_reentrant=False)
    )


def refresh_for_owner(paths: RuntimePaths, *, explicit_date: date | None) -> str | None:
    """Best effort only. The caller holds OwnerRefreshLock for this profile."""
    try:
        today = _today()
        if explicit_date is not None and explicit_date != today:
            return None
        if not api._key_path(paths.root).exists():
            return None
        return _refresh(paths.root, today, nullcontext())
    except Exception:
        # Keep local errors and provider replies out of the operational report.
        return "failed"


def _refresh(profile: Path, as_of: date, publication_lock: AbstractContextManager) -> str:
    digest = _binding(profile)
    token = api.exchange_key(profile)
    _check_binding(profile, digest)
    route = f"/fitnessage-service/fitnessage/v2/{as_of}?fullHistoryScan=false"
    age = _latest(api._request("fitness_age", route, token), as_of)
    # Competing requests may finish out of order. Compare inside the publication lock.
    with publication_lock:
        _check_binding(profile, digest)
        old = _cached(profile, as_of)
        if old and old[0] == digest:
            previous = old[1]
            if age.wall_time < previous.wall_time:
                raise PersonalError("fitness_age", "older")
            if age.wall_time == previous.wall_time:
                if age.years != previous.years:
                    raise PersonalError("fitness_age", "conflict")
                return "unchanged"
        path = profile / CACHE
        row = {
            "source": SOURCE, "as_of": as_of.isoformat(), "key_envelope_sha256": digest,
            "fitnessAge": age.years, "lastUpdated": age.last_updated,
        }
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(row, handle, allow_nan=False)
            _check_binding(profile, digest)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return "updated"


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", type=Path, help="Local Health-Check data directory")
    parser.add_argument("action", nargs="?", choices=["refresh"])
    args = parser.parse_args(argv)
    if args.action is None:
        parser.print_help()
        return 0
    try:
        settings = Settings(data_dir=args.profile) if args.profile else Settings()
        print(json.dumps({"status": refresh(resolve_runtime_paths(settings))}))
        return 0
    except PersonalError as exc:
        print(json.dumps({"stage": exc.stage, "error": exc.category}))
    except Exception:
        print('{"stage": "fitness_age", "error": "unavailable"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
