"""Explicit Personal API access. No SDK key discovery, token cache or automatic sync."""

import base64
import getpass
import http.client
import json
import math
import os
import re
import secrets
import ssl
import sys
import warnings
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import monotonic, sleep, time

from healthcheck.garmin.auth import WindowsUserScopedTokenProtection, validate_external_tokenstore

HOST = "personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_PURPOSE = "garmin-personal-api-key-v1"
TOKEN_LIMIT = 16 * 1024
DATA_LIMIT = 1024 * 1024
REQUEST_SECONDS = 15


class PersonalError(Exception):
    """Only fixed stage and category codes cross the credential/HTTP boundary."""

    def __init__(self, stage: str, category: str):
        self.stage = stage
        self.category = category
        super().__init__(stage, category)


def _credential(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= TOKEN_LIMIT
        and all("!" <= char <= "~" for char in value)
    )


def _key_path(profile: Path) -> Path:
    return validate_external_tokenstore(profile / "garmin" / "auth" / "personal_key.json")


def set_key(profile: Path, *, replace: bool = False) -> None:
    """An explicit local action, separate from comparison. Encrypt before opening any file."""
    try:
        path = _key_path(profile)
        if path.exists() and not replace:
            raise PersonalError("key", "already_configured")
        if not sys.stdin.isatty():
            raise PersonalError("key", "interactive_input_required")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Garmin Personal API key: ")
        if not _credential(key):
            raise PersonalError("key", "invalid_key")
        protected = WindowsUserScopedTokenProtection().protect(
            json.dumps({"purpose": KEY_PURPOSE, "key": key})
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{secrets.token_hex(16)}.tmp")
        handle = temp.open("x", encoding="utf-8")
        try:
            with handle:
                handle.write(protected)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        return
    except PersonalError:
        raise
    except (Exception, KeyboardInterrupt):
        pass
    raise PersonalError("key", "protection_failed")


def _read_key(profile: Path) -> str:
    try:
        with _key_path(profile).open(encoding="utf-8") as handle:
            envelope = handle.read(65537)
        stored = json.loads(WindowsUserScopedTokenProtection().unprotect(envelope))
        if stored.get("purpose") == KEY_PURPOSE and _credential(stored.get("key")):
            return stored["key"]
    except FileNotFoundError:
        raise PersonalError("key", "not_configured") from None
    except Exception:
        pass
    raise PersonalError("key", "protected_key_unavailable")


@dataclass
class _Budget:
    requests: int = 0
    retries: int = 0
    stopped: str | None = None


_budget: ContextVar[_Budget | None] = ContextVar("personal_budget", default=None)


@contextmanager
def refresh_budget():
    """Share one extra request across the whole sequential run, including exchange."""
    budget = _Budget()
    marker = _budget.set(budget)
    try:
        yield budget
    finally:
        _budget.reset(marker)


def _request(stage: str, path: str, credential: str) -> bytes:
    budget = _budget.get()
    if budget is None:
        return _send(stage, path, credential)
    if budget.stopped:
        raise PersonalError(stage, budget.stopped)
    while True:
        budget.requests += 1
        try:
            return _send(stage, path, credential)
        except PersonalError as exc:
            if exc.category in {"key_refused", "token_refused", "rate_limited"}:
                budget.stopped = exc.category
            if budget.retries or exc.category not in {"network", "timeout", "server_error"}:
                raise
            budget.retries += 1
            sleep(1)


def _send(stage: str, path: str, credential: str) -> bytes:
    # HTTPSConnection neither discovers proxies/credentials nor follows redirects or retries.
    exchange = stage == "exchange"
    limit = TOKEN_LIMIT if exchange else DATA_LIMIT
    scheme = "ApiKey" if exchange else "Bearer"
    deadline = monotonic() + REQUEST_SECONDS
    failure = "network"
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        with closing(
            http.client.HTTPSConnection(HOST, timeout=REQUEST_SECONDS, context=context)
        ) as conn:
            conn.set_debuglevel(0)
            conn.request(
                "POST" if exchange else "GET",
                path,
                headers={
                    "Authorization": f"{scheme} {credential}",
                    "Accept": "*/*" if exchange else "application/json",
                },
            )
            with conn.getresponse() as response:
                status = response.status
                if status != 200:
                    if status in {401, 403}:
                        reason = "key_refused" if exchange else "token_refused"
                    elif status == 429:
                        reason = "rate_limited"
                    elif 300 <= status < 400:
                        reason = "redirect"
                    elif 500 <= status < 600:
                        reason = "server_error"
                    else:
                        reason = "incomplete" if 200 <= status < 300 else "http_error"
                    raise PersonalError(stage, reason)
                expected = response.length
                if expected is not None and expected > limit:
                    raise PersonalError(stage, "too_large")
                content = bytearray()
                while len(content) <= limit:
                    if monotonic() >= deadline:
                        raise PersonalError(stage, "timeout")
                    part = response.read1(limit + 1 - len(content))
                    if not part:
                        break
                    content.extend(part)
                if monotonic() >= deadline:
                    raise PersonalError(stage, "timeout")
                if len(content) > limit:
                    raise PersonalError(stage, "too_large")
                if not content or (expected is not None and len(content) != expected):
                    raise PersonalError(stage, "incomplete")
                return bytes(content)
    except PersonalError:
        raise
    except TimeoutError:
        failure = "timeout"
    except http.client.IncompleteRead:
        failure = "incomplete"
    except Exception:
        pass
    # Never propagate transport exceptions, their bodies, or exception chains to the caller.
    raise PersonalError(stage, failure)


def _valid_token(token: str, key: str) -> bool:
    """Check the reference client's JWT shape and expiry, never infer identity from claims."""
    if key in token or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
        return False
    try:
        header, claims = (
            json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            for part in token.split(".")[:2]
        )
        if not isinstance(header, dict) or not isinstance(claims, dict):
            return False
        expiry = claims.get("exp")
        return type(expiry) in (int, float) and math.isfinite(expiry) and expiry > time()
    except (ValueError, OverflowError, RecursionError):
        return False


def exchange_key(profile: Path) -> str:
    if os.environ.get("GARMIN_PERSONAL_API_BASE_URL", f"https://{HOST}") != f"https://{HOST}":
        raise PersonalError("exchange", "unexpected_host")
    key = _read_key(profile)
    raw = _request("exchange", TOKEN_PATH, key)
    token = raw.strip().decode("ascii", errors="replace")
    if not _valid_token(token, key):
        raise PersonalError("exchange", "invalid_token")
    return token


def fetch_steps(method: str, start: date, end: date, token: str) -> bytes:
    if method == "steps":
        path = f"/usersummary-service/stats/steps/daily/{start}/{end}"
    elif method == "summaries":
        path = f"/usersummary-service/v2/dailysummaries?startDate={start}&endDate={end}"
    else:
        raise ValueError("unsupported Personal API method")
    return _request(method, path, token)
