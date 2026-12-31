"""Private Test launcher helper. No task registration, keys or provider calls here."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

STREAMS = {"steps", "hrv", "heart_rate", "body_battery", "spo2"}


def _online():
    # Read Windows' existing connectivity assessment. Do not probe a remote host.
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    query = (
        "$ErrorActionPreference='Stop'; "
        "if (!(Get-NetConnectionProfile | Where-Object {"
        "$_.IPv4Connectivity -eq 'Internet' -or $_.IPv6Connectivity -eq 'Internet'"
        "})) {exit 1}"
    )
    try:
        return subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", query],
            capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@contextmanager
def _exclusive(path):
    import msvcrt

    # Serialize the decision, child and log. Closing the handle releases the byte lock.
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
        else:
            yield True


def _eligible(row, start, now):
    if row.get("mode") != "scheduled" or row.get("status") not in ("failed", "partial"):
        return False
    began, finished = (datetime.fromisoformat(row[k]) for k in ("started", "finished"))
    if not start <= began <= finished <= now - timedelta(minutes=1):
        return False
    streams = row["streams"]
    if set(streams) != STREAMS or any(v.get("rejected_days") for v in streams.values()):
        return False
    if "daily" in row:
        daily = row["daily"]
        if daily.get("status") == "partial":
            # Missing optional fields cannot prevent recovery of a different stream.
            gaps = daily.get("gaps")
            if not gaps or any(not g or set(g) - {"missing", "null"} for g in gaps.values()):
                return False
        elif daily.get("status") not in ("ok", "skipped"):
            return False
    errors = {item["error"] for item in (row, *streams.values()) if "error" in item}
    return bool(errors) and errors <= {"network", "timeout"}


def _pending(log, start, now, invoke):
    try:
        last = json.loads(log.read_bytes().splitlines()[-1])
        if not _eligible(last, start, now) or not _online():
            return False
        # An unlogged manual import may have resolved the failure already.
        saved = invoke("status")
        return (
            saved["status"] == "saved" and set(saved["streams"]) == STREAMS
            and saved.get("daily", {}).get("status") != "error"
            and all(saved["streams"][k]["last_success_at"] == last["streams"][k]["last_success_at"]
                    for k in STREAMS)
        )
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return False


def run(log, mode, start, end, now, invoke):
    """The host supplies its fixed week, clock and sanitized import/status callback."""
    if mode not in ("scheduled", "check", "repeat", "recovery"):
        return 1
    with _exclusive(log.with_suffix(".lock")) as acquired:
        if not acquired or not start <= now() < end:
            return 0
        # Consume this log position *before* import, even if the child or log write fails.
        # A subsequent scheduled attempt may open a new opportunity by appending a row.
        marker = log.with_suffix(".consumed")
        size = log.stat().st_size if log.exists() else 0
        if mode == "recovery":
            if not size or (marker.exists() and marker.read_text() == str(size)):
                return 0
            if not _pending(log, start, now(), invoke):
                return 0
        began = now()
        if not start <= began < end:
            return 0
        marker.write_text(str(size), encoding="ascii")
        t0 = time.monotonic()
        row = invoke("import")
        row.update(mode=mode, started=began.isoformat(), finished=now().isoformat(),
                   elapsed_ms=round((time.monotonic() - t0) * 1000))
        line = json.dumps(row, allow_nan=False).encode("utf-8") + b"\n"
        with log.open("a+b") as handle:
            if size:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in (b"\n", b"\r"):
                    line = b"\n" + line
            handle.write(line)
        return {"ok": 0, "partial": 2, "expired": 0}.get(row["status"], 1)
